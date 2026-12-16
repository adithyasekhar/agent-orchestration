"""Application database (SQLite): a small mock HR/IT system the agents act on, plus memories, escalations and runs.

The mock system is deliberately realistic in shape (leave balances in hours, an equipment catalogue, tickets) so the
agents' actions can be checked against database state in tests and evaluations."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT, schedule TEXT, annual_leave_hours REAL,
                                  sick_leave_hours REAL, manager TEXT);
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
CREATE TABLE IF NOT EXISTS runs (thread_id TEXT PRIMARY KEY, user_id TEXT, status TEXT, pending TEXT, updated REAL);
"""

CATALOG = {
    "laptop": "MacBook Pro 14-inch (standard developer laptop)",
    "monitor": "27-inch 4K monitor",
    "keyboard": "Wireless keyboard",
    "mouse": "Wireless mouse",
    "headset": "Noise-cancelling headset",
    "docking station": "USB-C docking station",
}

SEED_USERS = [
    ("u-alex", "Alex Rivera", "standard 5x8", 96.0, 40.0, "Jordan Lee"),
    ("u-sam", "Sam Patel", "compressed 4x10", 24.0, 16.0, "Jordan Lee"),
    ("u-kim", "Kim Nguyen", "part-time 3x8", 52.0, 20.0, "Casey Moore"),
]


class AppDB:
    def __init__(self, path: str | Path = ":memory:"):
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.executemany("INSERT OR IGNORE INTO users VALUES (?,?,?,?,?,?)", SEED_USERS)
            self.conn.commit()

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid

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

    # --- runs (for the approvals queue)
    def set_run(self, thread_id: str, user_id: str, status: str, pending: dict | None = None) -> None:
        self.x("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
               (thread_id, user_id, status, json.dumps(pending) if pending else None, time.time()))

    def pending_approvals(self) -> list[dict]:
        rows = self.q("SELECT * FROM runs WHERE status='pending_approval' ORDER BY updated")
        for r in rows:
            r["pending"] = json.loads(r["pending"]) if r["pending"] else None
        return rows
