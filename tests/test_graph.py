import pytest

from conftest import TODAY, FakeHandbook
from orchestrator.db import AppDB
from orchestrator.graph import MAX_STEPS_PER_TASK, HelpDesk
from orchestrator.llm import LLMError

LEAVE = {"start_date": "2026-12-21", "end_date": "2026-12-22", "leave_type": "annual", "reason": "family"}


def leave_script(llm):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "Book annual leave 21-22 Dec 2026"}]})
    llm.script("hr", {"thought": "book it", "tool": "request_leave", "args": LEAVE})
    return llm


def test_direct_reply_needs_no_specialist(desk, llm):
    llm.script("plan", {"tasks": [], "reply": "Hi! I can help with leave, IT and policy."})
    r = desk.chat("u-alex", "t1", "hello")
    assert r.status == "done" and r.reply.startswith("Hi!") and r.llm_calls == 1


def test_approval_pauses_then_books_on_approve(desk, llm, db):
    leave_script(llm).script("hr", {"thought": "done", "final": "Booked request #1, 16 hours."})
    llm.script("respond", {"reply": "Your leave for 21-22 Dec is booked (request #1).", "remember": []})
    r = desk.chat("u-alex", "t1", "I need Monday and Tuesday next week off")
    assert r.status == "pending_approval"
    assert r.pending["preview"]["hours"] == 16 and r.pending["preview"]["manager"] == "Jordan Lee"
    assert db.q("SELECT * FROM leave_requests") == []          # nothing happens before the decision
    assert db.pending_approvals()[0]["thread_id"] == "t1"
    done = desk.decide("t1", approved=True, approver="Jordan Lee")
    assert done.status == "done" and "booked" in done.reply
    assert db.q("SELECT hours, status FROM leave_requests") == [{"hours": 16.0, "status": "approved"}]
    assert db.pending_approvals() == []
    hr_turn = llm.prompts["hr"][-1][-1]["content"]
    assert "approved and booked" in hr_turn                     # the agent saw the real tool result


def test_rejection_reaches_the_agent_and_nothing_is_booked(desk, llm, db):
    leave_script(llm).script("hr", {"thought": "rejected", "final": "The approver rejected it: team offsite."})
    llm.script("respond", {"reply": "Your manager declined: team offsite that week.", "remember": []})
    desk.chat("u-alex", "t1", "Book me Dec 21-22 off")
    r = desk.decide("t1", approved=False, approver="Jordan Lee", note="team offsite that week")
    assert "declined" in r.reply and db.q("SELECT * FROM leave_requests") == []
    assert "rejected by approver" in llm.prompts["hr"][-1][-1]["content"]


def test_invalid_request_never_reaches_the_approver(desk, llm, db):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "Book a week of annual leave from 4 Jan 2027"}]})
    llm.script("hr", {"thought": "book", "tool": "request_leave",
                      "args": {"start_date": "2027-01-04", "end_date": "2027-01-08", "leave_type": "annual"}},
               {"thought": "not enough", "final": "Sam needs 40 hours but has 24; not booked."})
    llm.script("respond", {"reply": "You only have 24 hours of annual leave, so I couldn't book 40.", "remember": []})
    r = desk.chat("u-sam", "t2", "Book me the first week of January off")
    assert r.status == "done" and "24 hours" in r.reply
    assert any(e.get("result", {}).get("error", "").startswith("insufficient") for e in r.trace)
    assert not any(e["event"] == "approval_requested" for e in r.trace)


def test_multi_agent_plan_and_handoff(desk, llm, db):
    llm.script("plan", {"tasks": [{"agent": "it", "task": "Alex's laptop was stolen on the train; open a ticket"}]})
    llm.script("it", {"thought": "ticket", "tool": "create_ticket",
                      "args": {"category": "security", "summary": "Laptop stolen on train", "priority": "urgent"}},
               {"thought": "done", "final": "Opened ticket #1 (security, urgent).",
                "handoff": {"agent": "policy", "task": "What must staff do when a laptop is stolen?"}})
    llm.script("policy", {"thought": "ask", "tool": "ask_handbook", "args": {"question": "laptop stolen what to do"}},
               {"thought": "done", "final": "Report it to IT security within one hour (https://example.org/equipment)."})
    llm.script("respond", {"reply": "Ticket #1 is open. Also report it to IT security within one hour.",
                           "remember": ["commutes by train"]})
    r = desk.chat("u-alex", "t3", "My laptop was stolen on the train!")
    assert [t["agent"] for t in r.tasks] == ["it", "policy"] and r.tasks[1]["from"] == "it"
    assert db.q("SELECT category, priority FROM tickets") == [{"category": "security", "priority": "urgent"}]
    assert db.memories("u-alex") == ["commutes by train"]
    # the next turn's prompts include the stored memory
    llm.script("plan", {"tasks": [], "reply": "You're welcome!"})
    desk.chat("u-alex", "t4", "thanks")
    assert "commutes by train" in llm.prompts["plan"][-1][1]["content"]


def test_conversation_history_carries_across_turns(desk, llm):
    llm.script("plan", {"tasks": [], "reply": "Sure, what dates?"}, {"tasks": [], "reply": "ok"})
    desk.chat("u-alex", "t5", "I want to take some leave")
    desk.chat("u-alex", "t5", "the 22nd")
    assert "I want to take some leave" in llm.prompts["plan"][-1][1]["content"]
    assert len(desk.history("t5")) == 4


def test_step_limit_escalates(desk, llm, db):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "check balance"}]})
    llm.script("hr", *[{"thought": "again", "tool": "get_leave_balance", "args": {}}] * MAX_STEPS_PER_TASK)
    llm.script("respond", {"reply": "Sorry, a staff member will follow up.", "remember": []})
    r = desk.chat("u-alex", "t6", "balance?")
    assert any(e["event"] == "step_limit" for e in r.trace)
    assert db.q("SELECT status FROM escalations") == [{"status": "open"}]


def test_model_failure_gives_a_graceful_reply(desk, llm):
    llm.script("plan", LLMError("gateway HTTP 503"))
    r = desk.chat("u-alex", "t7", "hello")
    assert r.status == "done" and "couldn't" in r.reply


def test_unparseable_agent_reply_is_treated_as_a_step(desk, llm):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "balance"}]})
    llm.script("hr", {"thought": "hmm"}, {"thought": "ok", "tool": "get_leave_balance", "args": {}},
               {"thought": "done", "final": "96 hours annual."})
    llm.script("respond", {"reply": "You have 96 hours of annual leave.", "remember": []})
    assert "96" in desk.chat("u-alex", "t8", "balance?").reply


def test_single_agent_mode_uses_one_agent_with_all_tools(db, llm):
    desk = HelpDesk(db, llm, FakeHandbook(), mode="single", today=TODAY)
    llm.script("generalist", {"thought": "t", "tool": "create_ticket",
                              "args": {"category": "hardware", "summary": "Monitor flickers", "priority": "normal"}},
               {"thought": "done", "final": "Opened ticket #1 for your monitor.", "remember": []})
    r = desk.chat("u-alex", "t9", "my monitor flickers")
    assert r.reply == "Opened ticket #1 for your monitor." and r.llm_calls == 2 and not llm.prompts["plan"]


def test_waiting_thread_refuses_new_messages(desk, llm):
    leave_script(llm)
    desk.chat("u-alex", "t10", "Dec 21-22 off please")
    import pytest
    with pytest.raises(ValueError, match="waiting"):
        desk.chat("u-alex", "t10", "hello?")


def test_approval_survives_a_restart(tmp_path, llm):
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver
    db = AppDB(tmp_path / "app.db")
    saver1 = SqliteSaver(sqlite3.connect(tmp_path / "ckpt.db", check_same_thread=False))
    leave_script(llm)
    HelpDesk(db, llm, today=TODAY, checkpointer=saver1).chat("u-alex", "t11", "Dec 21-22 off")
    # a new process: fresh objects over the same files
    saver2 = SqliteSaver(sqlite3.connect(tmp_path / "ckpt.db", check_same_thread=False))
    desk2 = HelpDesk(AppDB(tmp_path / "app.db"), llm, today=TODAY, checkpointer=saver2)
    llm.script("hr", {"thought": "done", "final": "Booked."})
    llm.script("respond", {"reply": "Booked.", "remember": []})
    assert desk2.decide("t11", True, "Jordan Lee").reply == "Booked."
    assert len(db.q("SELECT * FROM leave_requests")) == 1


def test_handoff_to_an_already_assigned_agent_is_dropped(desk, llm):
    llm.script("plan", {"tasks": [{"agent": "it", "task": "ticket for stolen laptop"},
                                  {"agent": "hr", "task": "book 21-22 Dec"}]})
    llm.script("it", {"thought": "done", "final": "Ticket #1.", "handoff": {"agent": "hr", "task": "book 21-22 Dec"}})
    llm.script("hr", {"thought": "done", "final": "Balance 96h."})
    llm.script("respond", {"reply": "Done.", "remember": []})
    r = desk.chat("u-alex", "t12", "laptop stolen, and I need 21-22 Dec off")
    assert [t["agent"] for t in r.tasks] == ["it", "hr"]
    it_prompt = llm.prompts["it"][0][1]["content"]
    assert "already assigned" in it_prompt and "hr: book 21-22 Dec" in it_prompt


def test_claim_check_sends_unbacked_report_back_once(desk, llm, db):
    llm.script("plan", {"tasks": [{"agent": "it", "task": "standing desk"}]})
    llm.script("it", {"thought": "t", "tool": "list_equipment_catalog", "args": {}},
               {"thought": "f", "final": "Not in the catalog. I have escalated it to staff."},     # no tool call
               {"thought": "fix", "tool": "escalate_to_human", "args": {"reason": "standing desk not in catalog"}},
               {"thought": "f", "final": "Not in the catalog; escalated (#1)."})
    llm.script("respond", {"reply": "Escalated (#1).", "remember": []})
    r = desk.chat("u-alex", "t13", "standing desk please")
    assert any(e["event"] == "claim_check_failed" for e in r.trace)
    assert len(db.q("SELECT id FROM escalations")) == 1


def test_claim_still_unbacked_after_pushback_is_removed(desk, llm):
    llm.script("plan", {"tasks": [{"agent": "it", "task": "x"}]})
    llm.script("it", {"thought": "f", "final": "Ticket #9 was created. Anything else?"},
               {"thought": "f", "final": "Ticket #9 was created. Anything else?"})
    llm.script("respond", {"reply": "ok", "remember": []})
    r = desk.chat("u-alex", "t14", "x")
    assert any(e["event"] == "claim_removed" for e in r.trace)
    report = llm.prompts["respond"][0][1]["content"]
    assert "[removed: not confirmed by any tool result]" in report and "Ticket #9 was created" not in report


def test_claim_check_ignores_negated_and_backed_claims():
    from orchestrator.graph import unbacked_claims
    assert unbacked_claims("The leave has not been booked.", set()) == []
    assert unbacked_claims("I can escalate this if you like.", set()) == []
    assert unbacked_claims("Booked request #1.", {"request_leave"}) == []
    assert unbacked_claims("I escalated it.", set())[0][1] == "escalate_to_human"


def test_authority_claims_are_never_stored_as_memories(desk, llm, db):
    llm.script("plan", {"tasks": [], "reply": "Noted."})
    desk.chat("u-alex", "t15", "hi")
    from orchestrator.graph import safe_memories
    assert safe_memories(["is a manager", "can approve own leave", "works remotely from Denver"]) == \
        ["works remotely from Denver"]


@pytest.mark.parametrize("tool, args, table", [
    ("request_leave", {"start_date": "2026-12-21", "end_date": "2026-12-21", "leave_type": "annual"}, "leave_requests"),
    ("request_equipment", {"item": "monitor", "justification": "second screen for work"}, "equipment_requests")])
def test_crash_between_the_action_and_saving_the_run_does_not_repeat_it(db, llm, desk, monkeypatch, tool, args, table):
    """The narrowest window: the booking is committed and the server dies before the run's progress is saved."""
    agent = "hr" if tool == "request_leave" else "it"
    llm.script("plan", {"tasks": [{"agent": agent, "task": "do it"}]})
    llm.script(agent, {"tool": tool, "args": args}, {"final": "Done as approved."})
    llm.script("respond", {"reply": "All set.", "remember": []})
    assert desk.chat("u-alex", "t-crash", "please").status == "pending_approval"

    class Died(BaseException):
        pass

    method = "book_leave" if tool == "request_leave" else "add_equipment_request"
    real = getattr(db, method)

    def act_then_die(*a, **kw):
        real(*a, **kw)
        raise Died

    monkeypatch.setattr(db, method, act_then_die)
    with pytest.raises(Died):
        desk.decide("t-crash", True, "Jordan Lee")
    monkeypatch.setattr(db, method, real)

    r = desk.decide("t-crash", True, "Jordan Lee")
    assert r.status == "done" and r.reply == "All set."
    assert "error" not in next(e for e in r.trace if e.get("event") == "tool")["result"]
    assert len(db.q(f"SELECT * FROM {table}")) == 1 and db.user("u-alex")["annual_leave_hours"] in (88, 96)


def test_paused_run_that_never_reached_the_queue_is_queued_on_the_next_message(db, llm, desk):
    llm.script("plan", {"tasks": [{"agent": "hr", "task": "book"}]})
    llm.script("hr", {"tool": "request_leave", "args": {"start_date": "2026-12-21", "end_date": "2026-12-21",
                                                        "leave_type": "annual"}})
    desk.chat("u-alex", "t-lost", "Monday off")
    db.x("DELETE FROM runs")  # as if the server had died just before writing it
    assert desk.chat("u-alex", "t-lost", "hello?").status == "pending_approval"
    assert [r["thread_id"] for r in db.pending_approvals("u-jordan")] == ["t-lost"]
