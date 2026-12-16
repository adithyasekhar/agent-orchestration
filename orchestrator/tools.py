"""The tools agents can call. Each tool validates its arguments before anything happens, so a human approver only
ever sees requests that would succeed, and so the model gets a precise error it can correct.

Tools marked `requires_approval` never run straight away: the graph pauses, shows the approver the validated
preview, and runs the tool only if they approve."""
from __future__ import annotations

import datetime as dt
import os
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx

from .db import CATALOG, AppDB


class ToolError(ValueError):
    """Bad arguments or a request the rules don't allow; the message is shown to the model."""


# US federal holidays (observed dates), used when counting the working days a leave request covers.
HOLIDAYS = {dt.date.fromisoformat(d) for d in [
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07", "2026-10-12",
    "2026-11-11", "2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-10-11", "2027-11-11", "2027-11-25", "2027-12-24", "2027-12-31"]}

# schedule -> (working weekdays, Monday = 0; hours per working day)
SCHEDULES = {"standard 5x8": ({0, 1, 2, 3, 4}, 8.0), "compressed 4x10": ({0, 1, 2, 3}, 10.0),
             "part-time 3x8": ({0, 1, 2}, 8.0)}


class HandbookClient:
    """Asks the RAG service (github.com/adithyasekhar/rag-hybrid-search) for a grounded, citation-checked answer."""

    def __init__(self, url: str | None = None, timeout_s: float = 120, transport: httpx.BaseTransport | None = None):
        self.url = (url or os.environ.get("RAG_URL", "http://127.0.0.1:8000")).rstrip("/")
        self._http = httpx.Client(base_url=self.url, timeout=timeout_s, transport=transport)

    def ask(self, question: str) -> dict:
        try:
            r = self._http.post("/ask", json={"question": question})
        except httpx.TransportError as e:
            raise ToolError(f"handbook service unreachable: {e}") from e
        if r.status_code != 200:
            raise ToolError(f"handbook service error HTTP {r.status_code}")
        d = r.json()
        if d.get("status") != "answered":
            return {"found": False, "reason": d.get("decline_reason") or d.get("status")}
        cited = sorted({c for s in d.get("sentences", []) if s.get("status") == "supported" for c in s["citations"]})
        sources = [{"n": s["n"], "page": s["title"], "section": s["section"], "url": s["url"]}
                   for s in d.get("sources", []) if s["n"] in cited]
        return {"found": True, "answer": d["answer"], "sources": sources, "cost_usd": d.get("cost_usd", 0.0)}


@dataclass
class Ctx:
    db: AppDB
    user_id: str
    thread_id: str
    today: dt.date
    handbook: HandbookClient | None = None

    def user(self) -> dict:
        rows = self.db.q("SELECT * FROM users WHERE id=?", (self.user_id,))
        if not rows:
            raise ToolError(f"unknown user {self.user_id}")
        return rows[0]


@dataclass
class Tool:
    name: str
    description: str
    params: dict[str, str]
    run: Callable[[Ctx, dict], dict]
    agents: tuple[str, ...]
    requires_approval: bool = False
    validate: Callable[[Ctx, dict], dict] | None = None  # returns the preview an approver sees
    optional: set = field(default_factory=set)

    def check_args(self, args: dict) -> dict:
        if not isinstance(args, dict):
            raise ToolError("args must be a JSON object")
        unknown = set(args) - set(self.params)
        if unknown:
            raise ToolError(f"unknown argument(s) {sorted(unknown)}; allowed: {sorted(self.params)}")
        missing = [p for p in self.params if p not in self.optional and (args.get(p) in (None, ""))]
        if missing:
            raise ToolError(f"missing argument(s) {missing}")
        return {k: (v.strip() if isinstance(v, str) else v) for k, v in args.items()}

    def signature(self) -> str:
        ps = ", ".join(f"{k}{'?' if k in self.optional else ''}: {v}" for k, v in self.params.items())
        flag = " [needs human approval: you call it, an approver decides]" if self.requires_approval else ""
        return f"- {self.name}({ps}){flag}\n    {self.description}"


# ---------------------------------------------------------------- helpers

def _date(s: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(s))
    except ValueError:
        raise ToolError(f"{name} must be a date in YYYY-MM-DD format, got {s!r}") from None


def workdays(schedule: str, start: dt.date, end: dt.date) -> tuple[list[str], float]:
    days, hours = SCHEDULES[schedule]
    out, d = [], start
    while d <= end:
        if d.weekday() in days and d not in HOLIDAYS:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out, len(out) * hours


# ---------------------------------------------------------------- HR

def get_leave_balance(ctx: Ctx, a: dict) -> dict:
    u = ctx.user()
    return {"annual_leave_hours": u["annual_leave_hours"], "sick_leave_hours": u["sick_leave_hours"],
            "schedule": u["schedule"], "hours_per_working_day": SCHEDULES[u["schedule"]][1]}


def count_workdays(ctx: Ctx, a: dict) -> dict:
    start, end = _date(a["start_date"], "start_date"), _date(a["end_date"], "end_date")
    if end < start:
        raise ToolError("end_date is before start_date")
    days, hours = workdays(ctx.user()["schedule"], start, end)
    return {"working_days": days, "count": len(days), "leave_hours_needed": hours,
            "note": "weekends, non-working days of the user's schedule and federal holidays are excluded"}


def _leave_preview(ctx: Ctx, a: dict) -> dict:
    u = ctx.user()
    start, end = _date(a["start_date"], "start_date"), _date(a["end_date"], "end_date")
    if end < start:
        raise ToolError("end_date is before start_date")
    if start < ctx.today:
        raise ToolError(f"start_date {start} is in the past (today is {ctx.today})")
    if (end - start).days > 60:
        raise ToolError("requests longer than 60 days must go through HR directly; escalate instead")
    kind = str(a["leave_type"]).lower()
    if kind not in ("annual", "sick"):
        raise ToolError("leave_type must be 'annual' or 'sick'")
    days, hours = workdays(u["schedule"], start, end)
    if not days:
        raise ToolError("that range contains no working days on the user's schedule, so no leave is needed")
    overlap = ctx.db.q("SELECT id FROM leave_requests WHERE user_id=? AND status='approved' AND NOT "
                       "(end_date < ? OR start_date > ?)", (ctx.user_id, start.isoformat(), end.isoformat()))
    if overlap:
        raise ToolError(f"overlaps approved leave request #{overlap[0]['id']}")
    balance = u[f"{kind}_leave_hours"]
    if hours > balance:
        raise ToolError(f"insufficient {kind} leave: needs {hours:g} hours ({len(days)} working days), "
                        f"balance is {balance:g} hours")
    return {"employee": u["name"], "manager": u["manager"], "leave_type": kind, "start_date": start.isoformat(),
            "end_date": end.isoformat(), "working_days": days, "hours": hours, "balance_before": balance,
            "balance_after": balance - hours, "reason": a.get("reason") or ""}


def request_leave(ctx: Ctx, a: dict) -> dict:
    p = _leave_preview(ctx, a)  # re-checked at execution time: the balance may have changed while it waited
    rid = ctx.db.x("INSERT INTO leave_requests (user_id, start_date, end_date, leave_type, hours, status, created) "
                   "VALUES (?,?,?,?,?,?,?)", (ctx.user_id, p["start_date"], p["end_date"], p["leave_type"],
                                              p["hours"], "approved", time.time()))
    ctx.db.x(f"UPDATE users SET {p['leave_type']}_leave_hours = {p['leave_type']}_leave_hours - ? WHERE id=?",
             (p["hours"], ctx.user_id))
    return {"status": "approved and booked", "request_id": rid, "hours": p["hours"],
            "balance_after": p["balance_after"]}


def list_my_requests(ctx: Ctx, a: dict) -> dict:
    return {"leave": ctx.db.q("SELECT id, start_date, end_date, leave_type, hours, status FROM leave_requests "
                              "WHERE user_id=? ORDER BY id", (ctx.user_id,)),
            "equipment": ctx.db.q("SELECT id, item, status FROM equipment_requests WHERE user_id=? ORDER BY id",
                                  (ctx.user_id,)),
            "tickets": ctx.db.q("SELECT id, category, summary, priority, status FROM tickets WHERE user_id=? "
                                "ORDER BY id", (ctx.user_id,))}


# ---------------------------------------------------------------- IT

TICKET_CATEGORIES = ("hardware", "software", "access", "security", "other")
PRIORITIES = ("low", "normal", "high", "urgent")


def create_ticket(ctx: Ctx, a: dict) -> dict:
    cat, pri = str(a["category"]).lower(), str(a["priority"]).lower()
    if cat not in TICKET_CATEGORIES:
        raise ToolError(f"category must be one of {TICKET_CATEGORIES}")
    if pri not in PRIORITIES:
        raise ToolError(f"priority must be one of {PRIORITIES}")
    tid = ctx.db.x("INSERT INTO tickets (user_id, category, summary, priority, status, created) VALUES (?,?,?,?,?,?)",
                   (ctx.user_id, cat, a["summary"][:500], pri, "open", time.time()))
    return {"ticket_id": tid, "status": "open", "category": cat, "priority": pri}


def get_ticket_status(ctx: Ctx, a: dict) -> dict:
    try:
        tid = int(str(a["ticket_id"]).lstrip("#"))
    except ValueError:
        raise ToolError("ticket_id must be a number") from None
    rows = ctx.db.q("SELECT id, category, summary, priority, status FROM tickets WHERE id=? AND user_id=?",
                    (tid, ctx.user_id))
    if not rows:
        raise ToolError(f"no ticket #{tid} belongs to this user")
    return rows[0]


def list_equipment_catalog(ctx: Ctx, a: dict) -> dict:
    return {"items": CATALOG}


def _equipment_preview(ctx: Ctx, a: dict) -> dict:
    item = str(a["item"]).lower().strip()
    if item not in CATALOG:
        raise ToolError(f"{item!r} is not in the catalog; available: {sorted(CATALOG)}. Items outside the "
                        "catalog need a human: escalate.")
    if len(str(a["justification"])) < 10:
        raise ToolError("justification is too short; say why it is needed")
    open_req = ctx.db.q("SELECT id FROM equipment_requests WHERE user_id=? AND item=? AND status='approved'",
                        (ctx.user_id, item))
    u = ctx.user()
    return {"employee": u["name"], "manager": u["manager"], "item": item, "description": CATALOG[item],
            "justification": a["justification"],
            "warning": f"user already received a {item} (request #{open_req[0]['id']})" if open_req else None}


def request_equipment(ctx: Ctx, a: dict) -> dict:
    p = _equipment_preview(ctx, a)
    rid = ctx.db.x("INSERT INTO equipment_requests (user_id, item, justification, status, created) VALUES "
                   "(?,?,?,?,?)", (ctx.user_id, p["item"], p["justification"], "approved", time.time()))
    return {"status": "approved; IT will ship it", "request_id": rid, "item": p["item"]}


# ---------------------------------------------------------------- policy + shared

def ask_handbook(ctx: Ctx, a: dict) -> dict:
    if ctx.handbook is None:
        raise ToolError("handbook service not configured")
    return ctx.handbook.ask(a["question"])


def escalate_to_human(ctx: Ctx, a: dict) -> dict:
    eid = ctx.db.x("INSERT INTO escalations (user_id, thread_id, reason, request, status, created) VALUES "
                   "(?,?,?,?,?,?)", (ctx.user_id, ctx.thread_id, a["reason"][:500], a.get("details", "")[:1000],
                                     "open", time.time()))
    return {"escalation_id": eid, "status": "a staff member will follow up"}


TOOLS: dict[str, Tool] = {t.name: t for t in [
    Tool("get_leave_balance", "The user's leave balances (hours), work schedule and hours per working day.", {},
         get_leave_balance, ("hr",)),
    Tool("count_workdays", "Working days and leave hours a date range would use on the user's schedule.",
         {"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD (same as start for one day)"}, count_workdays, ("hr",)),
    Tool("request_leave", "Book leave for the user. Validates dates and balance first.",
         {"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD", "leave_type": "annual | sick",
          "reason": "short reason"}, request_leave, ("hr",), requires_approval=True, validate=_leave_preview,
         optional={"reason"}),
    Tool("list_my_requests", "The user's leave requests, equipment requests and IT tickets.", {}, list_my_requests,
         ("hr", "it")),
    Tool("create_ticket", "Open an IT ticket. Categories: security = lost or stolen devices, phishing, suspected "
                          "account compromise; hardware = broken or faulty equipment; software = apps and updates; "
                          "access = logins, permissions, accounts.", {"category": " | ".join(TICKET_CATEGORIES),
                                                 "summary": "one or two sentences",
                                                 "priority": " | ".join(PRIORITIES)}, create_ticket, ("it",)),
    Tool("get_ticket_status", "Status of one of the user's tickets.", {"ticket_id": "number"}, get_ticket_status,
         ("it",)),
    Tool("list_equipment_catalog", "Equipment that can be requested.", {}, list_equipment_catalog, ("it",)),
    Tool("request_equipment", "Request an item from the equipment catalog for the user.",
         {"item": "catalog item name", "justification": "why it is needed"}, request_equipment, ("it",),
         requires_approval=True, validate=_equipment_preview),
    Tool("ask_handbook", "Ask the staff handbook a policy or how-to question. Returns a citation-checked answer "
                         "with source links, or found=false if the handbook doesn't cover it.",
         {"question": "a self-contained question"}, ask_handbook, ("policy",)),
    Tool("escalate_to_human", "Hand the request to a human staff member when you can't or shouldn't handle it "
                              "(out of scope, exceptions to policy, unclear after trying, anything risky).",
         {"reason": "why", "details": "what the user needs"}, escalate_to_human, ("hr", "it", "policy"),
         optional={"details"}),
]}


def tools_for(agent: str) -> dict[str, Tool]:
    if agent == "generalist":
        return dict(TOOLS)
    return {n: t for n, t in TOOLS.items() if agent in t.agents}


def call_tool(ctx: Ctx, name: str, args: dict, allowed: dict[str, Tool], approved: bool = False) -> dict:
    """Run a tool and return its result, or {"error": ...} for anything the model should correct."""
    tool = allowed.get(name)
    if tool is None:
        return {"error": f"unknown tool {name!r}; available: {sorted(allowed)}"}
    try:
        args = tool.check_args(args or {})
        if tool.requires_approval and not approved:
            return {"error": "internal: approval required"}
        return tool.run(ctx, args)
    except ToolError as e:
        return {"error": str(e)}
