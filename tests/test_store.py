"""One contract for both stores: AppDB (SQLite) and DynamoStore (DynamoDB, here on moto)."""
import threading

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from conftest import TODAY, FakeHandbook, ScriptedLLM
from orchestrator.api import create_app
from orchestrator.auth import DevAuth
from orchestrator.db import AppDB, InsufficientBalance, OverlappingLeave
from orchestrator.dynamo_store import DynamoStore
from orchestrator.graph import HelpDesk

REGION = "us-east-1"


def make_app_table(c, name="helpdesk-app"):
    """The same schema deploy/terraform/storage.tf creates."""
    c.create_table(
        TableName=name, BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("pk", "sk", "gsi1pk", "gsi1sk")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{"IndexName": "gsi1", "Projection": {"ProjectionType": "ALL"},
                                 "KeySchema": [{"AttributeName": "gsi1pk", "KeyType": "HASH"},
                                               {"AttributeName": "gsi1sk", "KeyType": "RANGE"}]}])
    return name


def make_checkpoint_table(c, name="helpdesk-checkpoints"):
    c.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                   AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"},
                                         {"AttributeName": "SK", "AttributeType": "S"}],
                   KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}])
    return name


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        yield boto3.client("dynamodb", region_name=REGION)


class AtomicCalls:
    """Real DynamoDB runs each call atomically; moto doesn't when threads overlap inside one. This makes single calls
    atomic and leaves the order of calls from different threads as random as it really is."""

    def __init__(self, client):
        self._client, self._lock = client, threading.Lock()

    def __getattr__(self, name):
        method = getattr(self._client, name)

        def call(**kw):
            with self._lock:
                return method(**kw)
        return call


@pytest.fixture(params=["sqlite", "dynamodb"])
def store(request):
    if request.param == "sqlite":
        yield AppDB()
        return
    request.getfixturevalue("aws")
    c = boto3.client("dynamodb", region_name=REGION)
    yield DynamoStore(make_app_table(c), client=AtomicCalls(c))


def test_people(store):
    assert store.user("u-alex")["manager_id"] == "u-jordan" and store.user("u-nobody") is None
    assert [u["id"] for u in store.users()] == ["u-alex", "u-casey", "u-jordan", "u-kim", "u-sam"]
    assert [u["id"] for u in store.reports("u-jordan")] == ["u-alex", "u-sam"]
    assert store.reports("u-alex") == []
    assert store.user("u-casey")["manager_id"] is None


def test_leave_booking_is_all_or_nothing(store):
    rid = store.book_leave("u-sam", "2026-12-21", "2026-12-21", "annual", 10.0)
    assert store.user("u-sam")["annual_leave_hours"] == 14
    assert store.leave_requests("u-sam") == [{"id": rid, "start_date": "2026-12-21", "end_date": "2026-12-21",
                                              "leave_type": "annual", "hours": 10.0, "status": "approved"}]
    assert store.overlapping_leave("u-sam", "2026-12-20", "2026-12-22") == rid
    assert store.overlapping_leave("u-sam", "2026-12-22", "2026-12-23") is None
    with pytest.raises(InsufficientBalance):
        store.book_leave("u-sam", "2027-01-04", "2027-01-05", "annual", 20.0)
    assert store.user("u-sam")["annual_leave_hours"] == 14 and len(store.leave_requests("u-sam")) == 1
    with pytest.raises(ValueError):
        store.book_leave("u-sam", "2027-01-04", "2027-01-04", "annual_leave_hours = 0; --", 1.0)


def test_two_approvals_racing_for_one_balance(store):
    """Sam has 24 h. Two 16 h bookings at once: exactly one may succeed, and the balance never goes negative."""
    results = []

    def book(day):
        try:
            results.append(store.book_leave("u-sam", day, day, "annual", 16.0))
        except InsufficientBalance:
            results.append("refused")

    ts = [threading.Thread(target=book, args=(d,)) for d in ("2027-01-04", "2027-01-11")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(map(str, results)).count("refused") == 1
    assert store.user("u-sam")["annual_leave_hours"] == 8 and len(store.leave_requests("u-sam")) == 1


def test_records(store):
    t = store.create_ticket("u-kim", "security", "laptop stolen", "urgent")
    assert store.ticket("u-kim", t)["priority"] == "urgent" and store.ticket("u-alex", t) is None
    assert [x["id"] for x in store.tickets("u-kim")] == [t]
    e = store.add_equipment_request("u-kim", "monitor", "second screen for design work")
    assert store.approved_equipment("u-kim", "monitor") == e and store.approved_equipment("u-kim", "mouse") is None
    assert store.equipment_requests("u-kim") == [{"id": e, "item": "monitor", "status": "approved"}]
    x = store.add_escalation("u-kim", "th-1", "out of scope", "a standing desk")
    assert store.escalations("u-kim") == [{"id": x, "reason": "out of scope", "status": "open"}]
    assert store.tickets("u-alex") == [] and store.escalations("u-alex") == []


def test_memories(store):
    assert store.add_memory("u-alex", "prefers email ") and not store.add_memory("u-alex", "prefers email")
    store.add_memory("u-alex", "works from Denver")
    assert store.memories("u-alex") == ["prefers email", "works from Denver"]
    assert store.memories("u-alex", limit=1) == ["works from Denver"] and store.memories("u-sam") == []


def test_runs_and_the_approvals_queue(store):
    pending = {"tool": "request_leave", "preview": {"hours": 8}}
    store.set_run("th-a", "u-alex", "pending_approval", pending)
    store.set_run("th-k", "u-kim", "pending_approval", pending)
    store.set_run("th-s", "u-sam", "done")
    assert store.run("th-a")["approver_id"] == "u-jordan" and store.run("th-a")["pending"] == pending
    assert [r["thread_id"] for r in store.pending_approvals("u-jordan")] == ["th-a"]
    assert [r["thread_id"] for r in store.pending_approvals("u-casey")] == ["th-k"]
    assert {r["thread_id"] for r in store.pending_approvals()} == {"th-a", "th-k"}

    store.set_run("th-a", "u-alex", "done")
    assert store.run("th-a")["approver_id"] == "u-jordan" and store.pending_approvals("u-jordan") == []
    assert store.run("missing") is None

def test_leases(store):
    mine = store.acquire("th-a", 60)
    assert mine and store.acquire("th-a", 60) is None and store.acquire("th-b", 60)
    store.release("th-a", "not-my-token")
    assert store.acquire("th-a", 60) is None
    store.release("th-a", mine)
    expired = store.acquire("th-a", -1)  # its holder died; the lease ran out
    assert expired and (new := store.acquire("th-a", 60))
    store.release("th-a", expired)  # the old holder comes back late: it can't free the new one's lease
    assert store.acquire("th-a", 60) is None
    store.release("th-a", new)


def test_the_same_day_cannot_be_booked_twice(store):
    first = store.book_leave("u-alex", "2026-12-21", "2026-12-22", "annual", 16.0)
    with pytest.raises(OverlappingLeave, match=f"#{first}"):
        store.book_leave("u-alex", "2026-12-22", "2026-12-23", "annual", 16.0)
    assert store.user("u-alex")["annual_leave_hours"] == 80 and len(store.leave_requests("u-alex")) == 1


def test_many_approvals_racing_for_the_same_day(store):
    gate, results = threading.Barrier(6), []

    def book():
        gate.wait()
        try:
            results.append(store.book_leave("u-alex", "2026-12-21", "2026-12-21", "annual", 8.0))
        except OverlappingLeave:
            results.append("refused")

    ts = [threading.Thread(target=book) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(results) == 6 and results.count("refused") == 5
    assert store.user("u-alex")["annual_leave_hours"] == 88 and len(store.leave_requests("u-alex")) == 1


def test_an_action_is_recorded_with_its_id(store):
    a = store.book_leave("u-alex", "2026-12-21", "2026-12-21", "annual", 8.0, "act-1")
    b = store.add_equipment_request("u-alex", "monitor", "second screen", "act-2")
    assert store.done_action("u-alex", "act-1") == a and store.done_action("u-alex", "act-2") == b
    assert store.done_action("u-alex", "act-3") is None


def test_full_approval_flow_on_aws_storage(aws):
    """Chat, pause for approval, resume as the manager: app data and LangGraph checkpoints both in DynamoDB."""
    from langgraph_checkpoint_aws import DynamoDBSaver

    db = DynamoStore(make_app_table(aws), client=aws)
    saver = DynamoDBSaver(table_name=make_checkpoint_table(aws), region_name=REGION, consistent_read=True)
    llm, auth = ScriptedLLM(), DevAuth(secret="t" * 32)
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "book 21 Dec"}]})
    llm.script("hr", {"thought": "b", "tool": "request_leave",
                      "args": {"start_date": "2026-12-21", "end_date": "2026-12-21", "leave_type": "annual"}},
               {"thought": "d", "final": "Booked"})
    llm.script("respond", {"reply": "Booked for the 21st.", "remember": ["prefers mornings off"]})

    def app():  # a fresh app and graph per request, as separate Lambda instances would be
        return TestClient(create_app(HelpDesk(db, llm, FakeHandbook(), checkpointer=saver, today=TODAY), auth=auth))

    hdr = lambda uid: {"Authorization": f"Bearer {auth.issue(uid)}"}  # noqa: E731
    r = app().post("/chat", json={"message": "Monday off please"}, headers=hdr("u-alex")).json()
    assert r["status"] == "pending_approval"
    assert [q["thread_id"] for q in app().get("/approvals", headers=hdr("u-jordan")).json()] == [r["thread_id"]]
    done = app().post(f"/approvals/{r['thread_id']}", json={"approved": True}, headers=hdr("u-jordan")).json()
    assert done["status"] == "done" and done["reply"] == "Booked for the 21st."
    assert db.user("u-alex")["annual_leave_hours"] == 88 and db.memories("u-alex") == ["prefers mornings off"]
    hist = app().get(f"/threads/{r['thread_id']}", headers=hdr("u-alex")).json()
    assert hist["status"] == "done" and [m["role"] for m in hist["messages"]] == ["user", "assistant"]
