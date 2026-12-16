"""HTTP API.

    POST /chat                       {user_id, message, thread_id?}  -> reply, or a pending approval
    GET  /approvals                  runs waiting for a human decision (the approver's queue)
    POST /approvals/{thread_id}      {approved, approver, note}      -> resumes the run
    GET  /threads/{thread_id}        conversation history
    GET  /users, /users/{id}         seed users; balances, requests, tickets and memories
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import uuid
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .db import AppDB
from .graph import HelpDesk


class ChatIn(BaseModel):
    user_id: str
    message: str = Field(min_length=1, max_length=4000)
    thread_id: str | None = None


class DecisionIn(BaseModel):
    approved: bool
    approver: str = Field(min_length=1, max_length=100)
    note: str = ""


def build_desk() -> HelpDesk:
    from langgraph.checkpoint.sqlite import SqliteSaver
    from .llm import GatewayLLM
    from .tools import HandbookClient
    data = Path(os.environ.get("DATA_DIR", "data"))
    data.mkdir(parents=True, exist_ok=True)
    saver = SqliteSaver(sqlite3.connect(data / "checkpoints.db", check_same_thread=False))
    today = dt.date.fromisoformat(os.environ["TODAY"]) if os.environ.get("TODAY") else None
    return HelpDesk(AppDB(data / "app.db"), GatewayLLM(), HandbookClient(), checkpointer=saver,
                    mode=os.environ.get("MODE", "supervisor"), route=os.environ.get("ROUTE", "smart"), today=today)


def create_app(desk: HelpDesk | None = None) -> FastAPI:
    desk = desk or build_desk()
    db = desk.db
    app = FastAPI(title="Agent orchestration help desk", version="1.0.0")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "mode": desk.mode, "today": desk.today.isoformat()}

    @app.post("/chat")
    def chat(body: ChatIn):
        if not db.q("SELECT id FROM users WHERE id=?", (body.user_id,)):
            raise HTTPException(404, "unknown user")
        tid = body.thread_id or uuid.uuid4().hex[:12]
        try:
            return asdict(desk.chat(body.user_id, tid, body.message))
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/approvals")
    def approvals():
        return db.pending_approvals()

    @app.post("/approvals/{thread_id}")
    def decide(thread_id: str, body: DecisionIn):
        try:
            return asdict(desk.decide(thread_id, body.approved, body.approver, body.note))
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/threads/{thread_id}")
    def thread(thread_id: str):
        return {"thread_id": thread_id, "messages": desk.history(thread_id)}

    @app.get("/users")
    def users():
        return db.q("SELECT * FROM users ORDER BY id")

    @app.get("/users/{user_id}")
    def user(user_id: str):
        rows = db.q("SELECT * FROM users WHERE id=?", (user_id,))
        if not rows:
            raise HTTPException(404, "unknown user")
        q = lambda sql: db.q(sql, (user_id,))  # noqa: E731
        return {**rows[0], "memories": db.memories(user_id),
                "leave": q("SELECT id, start_date, end_date, leave_type, hours, status FROM leave_requests "
                           "WHERE user_id=? ORDER BY id DESC"),
                "equipment": q("SELECT id, item, status FROM equipment_requests WHERE user_id=? ORDER BY id DESC"),
                "tickets": q("SELECT id, category, priority, summary, status FROM tickets WHERE user_id=? "
                             "ORDER BY id DESC"),
                "escalations": q("SELECT id, reason, status FROM escalations WHERE user_id=? ORDER BY id DESC")}

    return app
