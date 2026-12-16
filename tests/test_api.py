from fastapi.testclient import TestClient

from orchestrator.api import create_app
from orchestrator.graph import HelpDesk

from conftest import TODAY, FakeHandbook

LEAVE = {"start_date": "2026-12-21", "end_date": "2026-12-21", "leave_type": "annual"}


def test_chat_approval_queue_and_decision(db, llm):
    c = TestClient(create_app(HelpDesk(db, llm, FakeHandbook(), today=TODAY)))
    assert c.get("/healthz").json()["mode"] == "supervisor"
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "book 21 Dec"}]})
    llm.script("hr", {"thought": "b", "tool": "request_leave", "args": LEAVE}, {"thought": "d", "final": "Booked #1"})
    llm.script("respond", {"reply": "Booked (#1).", "remember": []})
    r = c.post("/chat", json={"user_id": "u-alex", "message": "Monday off please"}).json()
    assert r["status"] == "pending_approval"
    tid = r["thread_id"]
    queue = c.get("/approvals").json()
    assert queue[0]["thread_id"] == tid and queue[0]["pending"]["preview"]["hours"] == 8
    assert c.post("/chat", json={"user_id": "u-alex", "message": "hi", "thread_id": tid}).status_code == 409
    done = c.post(f"/approvals/{tid}", json={"approved": True, "approver": "Jordan Lee"}).json()
    assert done["reply"] == "Booked (#1)." and c.get("/approvals").json() == []
    assert c.post(f"/approvals/{tid}", json={"approved": True, "approver": "x"}).status_code == 409
    u = c.get("/users/u-alex").json()
    assert u["annual_leave_hours"] == 88 and u["leave"][0]["hours"] == 8
    assert len(c.get(f"/threads/{tid}").json()["messages"]) == 2


def test_validation(db, llm):
    c = TestClient(create_app(HelpDesk(db, llm, FakeHandbook(), today=TODAY)))
    assert c.post("/chat", json={"user_id": "nobody", "message": "hi"}).status_code == 404
    assert c.post("/chat", json={"user_id": "u-alex", "message": ""}).status_code == 422
    assert c.get("/users/nobody").status_code == 404
