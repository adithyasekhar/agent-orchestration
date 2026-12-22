"""Application data: a small mock HR/IT system the agents act on, plus memories, escalations and runs.

The mock system is deliberately realistic in shape (leave balances in hours, an equipment catalogue, tickets) so the
agents' actions can be checked against database state in tests and evaluations.

Two stores implement the same methods: AppDB here (SQLite, for local runs, tests and the evaluation) and DynamoStore
in dynamo_store.py (the AWS deployment). tests/test_store.py runs one contract suite against both."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT, schedule TEXT, annual_leave_hours REAL,
                                  sick_leave_hours REAL, manager TEXT, manager_id TEXT);
CREATE TABLE IF NOT EXISTS tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, category TEXT, summary TEXT,
                                    priority TEXT, status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS leave_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, start_date TEXT,
                                           end_date TEXT, leave_type TEXT, hours REAL, status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS equipment_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, item TEXT,
                                               justification TEXT, status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS escalations (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, thread_id TEXT,
                                        reason TEXT, request TEXT, status TEXT, created REAL);
CREATE TABLE IF NOT EXISTS memories (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, fact TEXT, created REAL,
                                     UNIQUE(user_id, fact));
CREATE TABLE IF NOT EXISTS runs (thread_id TEXT PRIMARY KEY, user_id TEXT, status TEXT, pending TEXT, updated REAL,
                                 approver_id TEXT);
CREATE TABLE IF NOT EXISTS leases (thread_id TEXT PRIMARY KEY, token TEXT, until REAL);
CREATE TABLE IF NOT EXISTS actions (action_id TEXT PRIMARY KEY, record_id INTEGER);
"""

CATALOG = {
    "laptop": "MacBook Pro 14-inch (standard developer laptop)",
    "monitor": "27-inch 4K monitor",
    "keyboard": "Wireless keyboard",
    "mouse": "Wireless mouse",
    "headset": "Noise-cancelling headset",
    "docking station": "USB-C docking station",
}

# id, name, schedule, annual hours, sick hours, manager's name, manager's id. Jordan and Casey are managers who can
# sign in to approve; Casey has no manager on record, so Casey's own requests have nobody to approve them.
SEED_USERS = [
    ("u-alex", "Alex Rivera", "standard 5x8", 96.0, 40.0, "Jordan Lee", "u-jordan"),
    ("u-sam", "Sam Patel", "compressed 4x10", 24.0, 16.0, "Jordan Lee", "u-jordan"),
    ("u-kim", "Kim Nguyen", "part-time 3x8", 52.0, 20.0, "Casey Moore", "u-casey"),
    ("u-jordan", "Jordan Lee", "standard 5x8", 120.0, 40.0, "Casey Moore", "u-casey"),
    ("u-casey", "Casey Moore", "standard 5x8", 160.0, 40.0, None, None),
]
USER_FIELDS = ("id", "name", "schedule", "annual_leave_hours", "sick_leave_hours", "manager", "manager_id")
LEAVE_TYPES = ("annual", "sick")


class InsufficientBalance(ValueError):
    """The balance changed so the booking no longer fits; nothing was written."""


class OverlappingLeave(ValueError):
    """The dates are already booked; nothing was written."""

    def __init__(self, request_id: int):
        super().__init__(f"overlaps approved leave request #{request_id}")


class AppDB:
    def __init__(self, path: str | Path = ":memory:"):
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.executemany(f"INSERT OR IGNORE INTO users VALUES ({','.join('?' * len(USER_FIELDS))})",
                                  SEED_USERS)
            self.conn.executemany("UPDATE users SET manager_id=? WHERE id=? AND manager_id IS NULL",
                                  [(u[6], u[0]) for u in SEED_USERS])
            self.conn.commit()

    def _migrate(self) -> None:
        """Databases created before manager_id / approver_id existed get the columns added."""
        for table, col in (("users", "manager_id"), ("runs", "approver_id")):
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")

    # --- raw SQL, used by the evaluation's grader and the tests
    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

    # --- people
    def user(self, user_id: str) -> dict | None:
        rows = self.q("SELECT * FROM users WHERE id=?", (user_id,))
        return rows[0] if rows else None

    def users(self) -> list[dict]:
        return self.q("SELECT * FROM users ORDER BY id")

    def reports(self, manager_id: str) -> list[dict]:
        return self.q("SELECT * FROM users WHERE manager_id=? ORDER BY id", (manager_id,))

    # --- leave
    def leave_requests(self, user_id: str) -> list[dict]:
        return self.q("SELECT id, start_date, end_date, leave_type, hours, status FROM leave_requests "
                      "WHERE user_id=? ORDER BY id", (user_id,))

    def overlapping_leave(self, user_id: str, start: str, end: str) -> int | None:
        rows = self.q("SELECT id FROM leave_requests WHERE user_id=? AND status='approved' AND NOT "
                      "(end_date < ? OR start_date > ?) ORDER BY id", (user_id, start, end))
        return rows[0]["id"] if rows else None

    def book_leave(self, user_id: str, start: str, end: str, leave_type: str, hours: float,
                   action_id: str | None = None) -> int:
        """Record approved leave and take it off the balance, both or neither. The dates are checked again inside the
        transaction, so two approvals at the same moment can't book the same day twice."""
        if leave_type not in LEAVE_TYPES:
            raise ValueError(f"leave_type must be one of {LEAVE_TYPES}")
        col = f"{leave_type}_leave_hours"
        with self._lock:
            try:
                cur = self.conn.execute(f"UPDATE users SET {col} = {col} - ? WHERE id=? AND {col} >= ?",
                                        (hours, user_id, hours))
                if cur.rowcount != 1:
                    raise InsufficientBalance(f"insufficient {leave_type} leave for {hours:g} hours")
                taken = self.overlapping_leave(user_id, start, end)  # the UPDATE above holds the write lock
                if taken:
                    raise OverlappingLeave(taken)
                rid = self.conn.execute(
                    "INSERT INTO leave_requests (user_id, start_date, end_date, leave_type, hours, status, created) "
                    "VALUES (?,?,?,?,?,?,?)", (user_id, start, end, leave_type, hours, "approved", time.time())
                ).lastrowid
                self._record_action(action_id, rid)
                self.conn.commit()
                return rid
            except Exception:
                self.conn.rollback()
                raise

    # --- approved actions already carried out, so resuming a run after a crash can't repeat one
    def done_action(self, user_id: str, action_id: str) -> int | None:
        rows = self.q("SELECT record_id FROM actions WHERE action_id=?", (action_id,))
        return rows[0]["record_id"] if rows else None

    def _record_action(self, action_id: str | None, record_id: int) -> None:
        if action_id:
            self.conn.execute("INSERT INTO actions VALUES (?,?)", (action_id, record_id))

    # --- IT
    def create_ticket(self, user_id: str, category: str, summary: str, priority: str) -> int:
        return self.x("INSERT INTO tickets (user_id, category, summary, priority, status, created) VALUES "
                      "(?,?,?,?,?,?)", (user_id, category, summary, priority, "open", time.time()))

    def ticket(self, user_id: str, ticket_id: int) -> dict | None:
        rows = self.q("SELECT id, category, summary, priority, status FROM tickets WHERE id=? AND user_id=?",
                      (ticket_id, user_id))
        return rows[0] if rows else None

    def tickets(self, user_id: str) -> list[dict]:
        return self.q("SELECT id, category, summary, priority, status FROM tickets WHERE user_id=? ORDER BY id",
                      (user_id,))

    def equipment_requests(self, user_id: str) -> list[dict]:
        return self.q("SELECT id, item, status FROM equipment_requests WHERE user_id=? ORDER BY id", (user_id,))

    def approved_equipment(self, user_id: str, item: str) -> int | None:
        rows = self.q("SELECT id FROM equipment_requests WHERE user_id=? AND item=? AND status='approved' "
                      "ORDER BY id", (user_id, item))
        return rows[0]["id"] if rows else None

    def add_equipment_request(self, user_id: str, item: str, justification: str, action_id: str | None = None) -> int:
        with self._lock:
            try:
                rid = self.conn.execute(
                    "INSERT INTO equipment_requests (user_id, item, justification, status, created) VALUES (?,?,?,?,?)",
                    (user_id, item, justification, "approved", time.time())).lastrowid
                self._record_action(action_id, rid)
                self.conn.commit()
                return rid
            except Exception:
                self.conn.rollback()
                raise

    # --- escalations
    def add_escalation(self, user_id: str, thread_id: str, reason: str, request: str) -> int:
        return self.x("INSERT INTO escalations (user_id, thread_id, reason, request, status, created) VALUES "
                      "(?,?,?,?,?,?)", (user_id, thread_id, reason, request, "open", time.time()))

    def escalations(self, user_id: str) -> list[dict]:
        return self.q("SELECT id, reason, status FROM escalations WHERE user_id=? ORDER BY id", (user_id,))

    # --- memories
    def add_memory(self, user_id: str, fact: str) -> bool:
        with self._lock:
            cur = self.conn.execute("INSERT OR IGNORE INTO memories (user_id, fact, created) VALUES (?,?,?)",
                                    (user_id, fact.strip(), time.time()))
            self.conn.commit()
            return cur.rowcount > 0

    def memories(self, user_id: str, limit: int = 20) -> list[str]:
        return [r["fact"] for r in self.q("SELECT fact FROM memories WHERE user_id=? ORDER BY id DESC LIMIT ?",
                                          (user_id, limit))][::-1]

    # --- runs: who owns each thread, and the approvals queue
    def set_run(self, thread_id: str, user_id: str, status: str, pending: dict | None = None) -> None:
        if status == "pending_approval":
            u = self.user(user_id)
            approver = u["manager_id"] if u else None
        else:  # keep who decided it, so a second click gets "already decided" rather than "not found"
            prev = self.run(thread_id)
            approver = prev["approver_id"] if prev else None
        self.x("INSERT OR REPLACE INTO runs (thread_id, user_id, status, pending, updated, approver_id) "
               "VALUES (?,?,?,?,?,?)",
               (thread_id, user_id, status, json.dumps(pending) if pending else None, time.time(), approver))

    def run(self, thread_id: str) -> dict | None:
        rows = self.q("SELECT * FROM runs WHERE thread_id=?", (thread_id,))
        if not rows:
            return None
        r = rows[0]
        r["pending"] = json.loads(r["pending"]) if r["pending"] else None
        return r

    # --- leases: one turn or decision at a time per conversation
    def acquire(self, thread_id: str, seconds: float) -> str | None:
        """Returns a token if this caller now has the conversation to itself, or None if someone else does. A lease
        runs out by itself, so a server that dies while holding one can't block the conversation forever."""
        token, now = secrets.token_hex(8), time.time()
        with self._lock:
            cur = self.conn.execute("INSERT INTO leases VALUES (?,?,?) ON CONFLICT(thread_id) DO UPDATE SET "
                                    "token=excluded.token, until=excluded.until WHERE leases.until < ?",
                                    (thread_id, token, now + seconds, now))
            self.conn.commit()
            return token if cur.rowcount == 1 else None

    def release(self, thread_id: str, token: str) -> None:
        self.x("DELETE FROM leases WHERE thread_id=? AND token=?", (thread_id, token))

    def pending_approvals(self, approver_id: str | None = None) -> list[dict]:
        """Runs waiting for a decision; with approver_id, only those that person may decide."""
        if approver_id is None:
            rows = self.q("SELECT * FROM runs WHERE status='pending_approval' ORDER BY updated")
        else:
            rows = self.q("SELECT * FROM runs WHERE status='pending_approval' AND approver_id=? ORDER BY updated",
                          (approver_id,))
        for r in rows:
            r["pending"] = json.loads(r["pending"]) if r["pending"] else None
        return rows
