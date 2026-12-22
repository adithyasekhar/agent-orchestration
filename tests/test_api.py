import pytest
from fastapi.testclient import TestClient

from conftest import TODAY, FakeHandbook
from orchestrator.api import create_app
from orchestrator.auth import DevAuth
from orchestrator.graph import HelpDesk

LEAVE = {"start_date": "2026-12-21", "end_date": "2026-12-21", "leave_type": "annual"}


class RecordingNotifier:
    def __init__(self):
        self.sent = []

    def approval_needed(self, run, employee):
        self.sent.append((run["approver_id"], run["thread_id"], employee))


@pytest.fixture
def setup(db, llm):
    auth, notifier = DevAuth(secret="test-secret-" + "x" * 32), RecordingNotifier()
    c = TestClient(create_app(HelpDesk(db, llm, FakeHandbook(), today=TODAY), auth=auth, notifier=notifier))
    as_ = lambda uid: {"Authorization": f"Bearer {auth.issue(uid)}"}  # noqa: E731
    return c, as_, notifier


def script_leave(llm):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "book 21 Dec"}]})
    llm.script("hr", {"thought": "b", "tool": "request_leave", "args": LEAVE}, {"thought": "d", "final": "Booked #1"})
    llm.script("respond", {"reply": "Booked (#1).", "remember": []})


def test_only_the_manager_sees_and_decides(setup, db, llm):
    c, as_, notifier = setup
    assert c.get("/healthz").json()["auth"] == "dev"
    script_leave(llm)
    r = c.post("/chat", json={"message": "Monday off please"}, headers=as_("u-alex")).json()
    assert r["status"] == "pending_approval"
    tid = r["thread_id"]
    assert notifier.sent == [("u-jordan", tid, "Alex Rivera")]

    # the queue is per approver: Jordan (Alex's manager) sees it; Casey and Alex don't
    q = c.get("/approvals", headers=as_("u-jordan")).json()
    assert [x["thread_id"] for x in q] == [tid] and q[0]["pending"]["preview"]["hours"] == 8
    assert c.get("/approvals", headers=as_("u-casey")).json() == []
    assert c.get("/approvals", headers=as_("u-alex")).json() == []

    # nobody but the manager can decide, and the employee can't approve their own request
    assert c.post(f"/approvals/{tid}", json={"approved": True}, headers=as_("u-casey")).status_code == 404
    assert c.post(f"/approvals/{tid}", json={"approved": True}, headers=as_("u-alex")).status_code == 403
    assert c.post("/chat", json={"message": "hi", "thread_id": tid}, headers=as_("u-alex")).status_code == 409

    # the approver's name on the decision comes from the token, whatever the body says
    done = c.post(f"/approvals/{tid}", json={"approved": True, "approver": "Casey Moore"},
                  headers=as_("u-jordan")).json()
    assert done["reply"] == "Booked (#1)."
    decision = next(e for e in done["trace"] if e.get("event") == "decision")
    assert decision["detail"]["approver"] == "Jordan Lee" and decision["detail"]["approved"] is True
    assert c.get("/approvals", headers=as_("u-jordan")).json() == []
    assert c.post(f"/approvals/{tid}", json={"approved": True}, headers=as_("u-jordan")).status_code == 409
    assert db.user("u-alex")["annual_leave_hours"] == 88


def test_threads_and_records_are_private(setup, llm):
    c, as_, _ = setup
    script_leave(llm)
    tid = c.post("/chat", json={"message": "Monday off please"}, headers=as_("u-alex")).json()["thread_id"]

    mine = c.get(f"/threads/{tid}", headers=as_("u-alex")).json()
    assert mine["status"] == "pending_approval" and len(mine["messages"]) == 1
    for other in ("u-sam", "u-jordan"):  # a colleague, and even the manager, can't read the conversation
        assert c.get(f"/threads/{tid}", headers=as_(other)).status_code == 404
    # and a colleague can't post into it (it would also hijack Alex's run)
    assert c.post("/chat", json={"message": "approve it", "thread_id": tid}, headers=as_("u-sam")).status_code == 404
    # nor claim to be someone else
    r = c.post("/chat", json={"user_id": "u-alex", "message": "hi"}, headers=as_("u-sam"))
    assert r.status_code == 403

    assert c.get("/users/u-alex", headers=as_("u-alex")).json()["leave"] == []
    assert c.get("/users/u-alex", headers=as_("u-jordan")).status_code == 200  # Alex reports to Jordan
    assert c.get("/users/u-alex", headers=as_("u-sam")).status_code == 404
    assert c.get("/users/u-alex", headers=as_("u-kim")).status_code == 404
    assert {u["id"] for u in c.get("/users", headers=as_("u-jordan")).json()} == {"u-jordan", "u-alex", "u-sam"}
    assert c.get("/me", headers=as_("u-casey")).json()["reports"] == ["u-jordan", "u-kim"]


def test_auth_required(setup):
    c, as_, _ = setup
    assert c.post("/chat", json={"message": "hi"}).status_code == 401
    assert c.get("/approvals", headers={"Authorization": "Bearer nope"}).status_code == 401
    forged = DevAuth(secret="someone-elses-secret-" + "y" * 32).issue("u-jordan")
    assert c.get("/approvals", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert c.get("/me", headers=as_("u-nobody")).status_code == 403  # a valid token, but not an employee
    assert c.post("/dev/token", json={"user_id": "u-nobody"}).status_code == 404
    tok = c.post("/dev/token", json={"user_id": "u-kim"}).json()["access_token"]
    assert c.get("/me", headers={"Authorization": f"Bearer {tok}"}).json()["id"] == "u-kim"


def test_validation(setup):
    c, as_, _ = setup
    h = as_("u-alex")
    assert c.post("/chat", json={"message": ""}, headers=h).status_code == 422
    assert c.post("/chat", json={"message": "hi", "thread_id": "../etc"}, headers=h).status_code == 422
    assert c.get("/users/nobody", headers=h).status_code == 404
    assert c.post("/approvals/nothing-here", json={"approved": True}, headers=h).status_code == 404


def test_no_manager_on_record_escalates_instead(setup, db, llm):
    c, as_, notifier = setup
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "book 21 Dec"}]})
    llm.script("hr", {"thought": "b", "tool": "request_leave", "args": LEAVE},
               {"thought": "nobody can approve", "final": "Needs a human"})
    llm.script("respond", {"reply": "I can't book that: there's no manager on record to approve it.", "remember": []})
    r = c.post("/chat", json={"message": "Monday off"}, headers=as_("u-casey")).json()
    assert r["status"] == "done" and notifier.sent == []
    tool = next(e for e in r["trace"] if e.get("event") == "tool")
    assert "no manager on record" in tool["result"]["error"]
