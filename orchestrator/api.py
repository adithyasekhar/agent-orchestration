"""HTTP API. Every route except /healthz needs `Authorization: Bearer <token>`; who the caller is comes from the
token (see auth.py), never from the request body.

    POST /chat                       {message, thread_id?}           -> reply, or a pending approval
    GET  /me                         the caller's balances, requests, tickets and memories
    GET  /approvals                  requests waiting for the caller's decision (their direct reports' requests)
    POST /approvals/{thread_id}      {approved, note}                -> resumes the run; only the employee's manager
    GET  /threads/{thread_id}        conversation history; only the employee whose conversation it is
    GET  /users/{id}                 the caller, or one of the caller's direct reports
    POST /dev/token                  {user_id} -> a token; only when AUTH_MODE=dev (local runs and the demo UI)

Conversations and records that aren't the caller's answer 404, as if they didn't exist, so ids can't be probed.
"""
import contextlib
import datetime as dt
import logging
import os
import secrets
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import auth as authmod
from . import notify as notifymod
from .graph import HelpDesk

log = logging.getLogger("helpdesk.api")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    thread_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{6,64}$")
    user_id: str | None = None  # accepted for older clients; must match the token if sent


class DecisionIn(BaseModel):
    approved: bool
    note: str = Field(default="", max_length=1000)


class DevTokenIn(BaseModel):
    user_id: str


def build_desk() -> HelpDesk:
    from .llm import GatewayLLM
    from .tools import HandbookClient

    today = dt.date.fromisoformat(os.environ["TODAY"]) if os.environ.get("TODAY") else None
    db, saver = build_storage()
    return HelpDesk(db, GatewayLLM(), HandbookClient(), checkpointer=saver,
                    mode=os.environ.get("MODE", "supervisor"), route=os.environ.get("ROUTE", "smart"), today=today)


def build_storage():
    """SQLite files in DATA_DIR locally; DynamoDB (app table + LangGraph checkpoint table) when APP_TABLE is set."""
    if os.environ.get("APP_TABLE"):
        from langgraph_checkpoint_aws import DynamoDBSaver

        from .dynamo_store import DynamoStore

        bucket = os.environ.get("CHECKPOINT_BUCKET")
        saver = DynamoDBSaver(
            table_name=os.environ["CHECKPOINT_TABLE"], ttl_seconds=int(os.environ.get("CHECKPOINT_TTL_S", 30 * 86400)),
            s3_offload_config={"bucket_name": bucket, "key_prefix": "checkpoints"} if bucket else None,
            consistent_read=True)  # an approval may resume on a different Lambda instance than the one that paused
        return DynamoStore(os.environ["APP_TABLE"]), saver
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    from .db import AppDB

    data = Path(os.environ.get("DATA_DIR", "data"))
    data.mkdir(parents=True, exist_ok=True)
    return AppDB(data / "app.db"), SqliteSaver(sqlite3.connect(data / "checkpoints.db", check_same_thread=False))


def create_app(desk: HelpDesk | None = None, auth=None, notifier=None) -> FastAPI:
    if desk is None:
        from .secrets_env import load_env_secret

        logging.basicConfig(level=logging.INFO)
        load_env_secret()  # before GatewayLLM / HandbookClient read their keys from the environment
        desk = build_desk()
    auth = auth or authmod.from_env()
    notifier = notifier or notifymod.from_env()
    db = desk.db
    lease_s = float(os.environ.get("TURN_LEASE_S", 900))  # longer than any turn: Lambda's own limit is 900 s
    app = FastAPI(title="Agent orchestration help desk", version="2.0.0")

    def current_user(authorization: str | None = Header(default=None)) -> dict:
        try:
            ident = auth.verify(authmod.bearer(authorization))
        except authmod.AuthError as e:
            raise HTTPException(401, str(e), headers={"WWW-Authenticate": "Bearer"}) from e
        me = db.user(ident.employee_id)
        if not me:  # a valid sign-in that isn't an employee in the HR system
            raise HTTPException(403, "signed in, but not an employee in the help desk's records")
        return me

    Me = Annotated[dict, Depends(current_user)]

    def visible_user(me: dict, user_id: str) -> dict:
        u = db.user(user_id)
        if not u or (u["id"] != me["id"] and u.get("manager_id") != me["id"]):
            raise HTTPException(404, "unknown user")
        return u

    def own_thread(me: dict, thread_id: str) -> None:
        owner = desk.thread_owner(thread_id)
        if owner is not None and owner != me["id"]:
            raise HTTPException(404, "unknown conversation")

    def after_turn(result) -> dict:
        if result.status == "pending_approval":
            run = db.run(result.thread_id)
            if run and run.get("approver_id"):
                u = db.user(run["user_id"])
                notifier.approval_needed(run, u["name"] if u else run["user_id"])
        return asdict(result)

    @contextlib.contextmanager
    def exclusive(thread_id: str, busy: str):
        """One turn or decision at a time per conversation, across every server."""
        token = db.acquire(thread_id, lease_s)
        if not token:
            raise HTTPException(409, busy)
        try:
            yield
        finally:
            db.release(thread_id, token)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "mode": desk.mode, "today": desk.today.isoformat(), "auth": auth.mode}

    if auth.mode == "dev":
        @app.post("/dev/token")
        def dev_token(body: DevTokenIn):
            if not db.user(body.user_id):
                raise HTTPException(404, "unknown user")
            return {"access_token": auth.issue(body.user_id), "token_type": "bearer"}

    @app.get("/me")
    def me_(me: Me):
        return record(me)

    @app.post("/chat")
    def chat(body: ChatIn, me: Me):
        if body.user_id and body.user_id != me["id"]:
            raise HTTPException(403, "user_id does not match the signed-in user")
        tid = body.thread_id or secrets.token_urlsafe(16)
        own_thread(me, tid)
        with exclusive(tid, "still working on your previous message in this conversation"):
            own_thread(me, tid)  # again: a new conversation may have been claimed by someone else meanwhile
            try:
                return after_turn(desk.chat(me["id"], tid, body.message))
            except ValueError as e:
                raise HTTPException(409, str(e)) from e

    @app.get("/approvals")
    def approvals(me: Me):
        return db.pending_approvals(me["id"])

    @app.post("/approvals/{thread_id}")
    def decide(thread_id: str, body: DecisionIn, me: Me):
        run = db.run(thread_id)
        if not run or run.get("approver_id") != me["id"]:
            if run and run["user_id"] == me["id"]:
                raise HTTPException(403, "you can't approve your own request")
            raise HTTPException(404, "no request of yours to decide on this conversation")
        # The request stays in the queue until the decision has been carried out, so a crash can't lose it.
        with exclusive(thread_id, "this request is being decided right now"):
            if db.run(thread_id)["status"] != "pending_approval":
                raise HTTPException(409, "this request has already been decided")
            result = desk.decide(thread_id, body.approved, me["name"], body.note)
        log.info("decision thread=%s approver=%s approved=%s", thread_id, me["id"], body.approved)
        return after_turn(result)

    @app.get("/threads/{thread_id}")
    def thread(thread_id: str, me: Me):
        if desk.thread_owner(thread_id) != me["id"]:
            raise HTTPException(404, "unknown conversation")
        run = db.run(thread_id) or {}
        return {"thread_id": thread_id, "status": run.get("status"), "pending": run.get("pending"),
                "messages": desk.history(thread_id)}

    @app.get("/users")
    def users(me: Me):
        return [me, *db.reports(me["id"])]

    @app.get("/users/{user_id}")
    def user(user_id: str, me: Me):
        return record(visible_user(me, user_id))

    def record(u: dict) -> dict:
        uid = u["id"]
        desc = lambda rows: sorted(rows, key=lambda r: r["id"], reverse=True)  # noqa: E731
        return {**u, "memories": db.memories(uid), "leave": desc(db.leave_requests(uid)),
                "equipment": desc(db.equipment_requests(uid)), "tickets": desc(db.tickets(uid)),
                "escalations": desc(db.escalations(uid)), "reports": [r["id"] for r in db.reports(uid)]}

    return app
