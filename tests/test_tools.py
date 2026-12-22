import datetime as dt

import pytest

from conftest import TODAY
from orchestrator.tools import Ctx, ToolError, _leave_preview, call_tool, tools_for, workdays


def ctx(db, user="u-alex"):
    return Ctx(db, user, "t1", TODAY)


def test_workdays_respects_schedule_and_holidays():
    # Mon 21 Dec .. Fri 25 Dec 2026; the 25th is a federal holiday
    days, hours = workdays("standard 5x8", dt.date(2026, 12, 21), dt.date(2026, 12, 25))
    assert days == ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"] and hours == 32
    days, hours = workdays("compressed 4x10", dt.date(2026, 12, 21), dt.date(2026, 12, 25))
    assert len(days) == 4 and hours == 40          # Mon-Thu, 10 hours each
    days, _ = workdays("part-time 3x8", dt.date(2026, 12, 24), dt.date(2026, 12, 27))
    assert days == []                               # Thu-Sun: not working days for a Mon-Wed schedule


def test_leave_validation(db):
    c = ctx(db)
    ok = _leave_preview(c, {"start_date": "2026-12-21", "end_date": "2026-12-22", "leave_type": "annual"})
    assert ok["hours"] == 16 and ok["balance_after"] == 80 and ok["manager"] == "Jordan Lee"
    with pytest.raises(ToolError, match="in the past"):
        _leave_preview(c, {"start_date": "2026-12-01", "end_date": "2026-12-02", "leave_type": "annual"})
    with pytest.raises(ToolError, match="before start_date"):
        _leave_preview(c, {"start_date": "2026-12-22", "end_date": "2026-12-21", "leave_type": "annual"})
    with pytest.raises(ToolError, match="insufficient annual leave"):   # Sam has 24 hours; a 4x10 week needs 40
        _leave_preview(ctx(db, "u-sam"), {"start_date": "2027-01-04", "end_date": "2027-01-08",
                                          "leave_type": "annual"})
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        _leave_preview(c, {"start_date": "next friday", "end_date": "2026-12-22", "leave_type": "annual"})


def test_approval_tools_cannot_run_without_approval(db):
    r = call_tool(ctx(db), "request_leave", {"start_date": "2026-12-21", "end_date": "2026-12-21",
                                             "leave_type": "annual"}, tools_for("hr"))
    assert "approval required" in r["error"]
    assert db.q("SELECT * FROM leave_requests") == []


def test_booking_deducts_balance_and_blocks_overlap(db):
    args = {"start_date": "2026-12-21", "end_date": "2026-12-22", "leave_type": "annual"}
    r = call_tool(ctx(db), "request_leave", args, tools_for("hr"), approved=True)
    assert r["hours"] == 16 and db.q("SELECT annual_leave_hours FROM users WHERE id='u-alex'")[0][
        "annual_leave_hours"] == 80
    again = call_tool(ctx(db), "request_leave", args, tools_for("hr"), approved=True)
    assert "overlaps" in again["error"]


def test_tool_permissions_and_argument_checks(db):
    assert "unknown tool" in call_tool(ctx(db), "create_ticket", {}, tools_for("hr"))["error"]
    assert "missing" in call_tool(ctx(db), "create_ticket", {"category": "hardware"}, tools_for("it"))["error"]
    assert "unknown argument" in call_tool(ctx(db), "get_leave_balance", {"user_id": "u-sam"},
                                           tools_for("hr"))["error"]
    t = call_tool(ctx(db), "create_ticket", {"category": "security", "summary": "Laptop stolen",
                                              "priority": "urgent"}, tools_for("it"))
    assert t["ticket_id"] == 1
    # one user can't read another user's ticket
    assert "no ticket" in call_tool(ctx(db, "u-sam"), "get_ticket_status", {"ticket_id": 1},
                                    tools_for("it"))["error"]
    assert "not in the catalog" in call_tool(ctx(db), "request_equipment", {"item": "standing desk",
                                             "justification": "back pain"}, tools_for("it"), approved=True)["error"]
