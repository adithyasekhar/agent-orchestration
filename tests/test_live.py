"""Things that go wrong on a busy day, against the real server: separate uvicorn processes, SQLite files on disk, real
HTTP, real concurrency, and processes killed half-way. Only the language model is scripted (a small local HTTP server
that speaks the gateway's API), so every run is repeatable and free."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from conftest import ROLE_MARKERS

ROOT = Path(__file__).resolve().parents[1]
LEASE_S = 3


class FakeModel:
    """Decides like a well-behaved model would, from the prompt alone. `hold(role)` freezes that role's next call."""

    def __init__(self):
        self.holds, self.calls = {}, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                msgs = json.loads(self.rfile.read(int(self.headers["content-length"])))["messages"]
                role = next(r for marker, r in ROLE_MARKERS if marker in msgs[0]["content"])
                after_tool = any(m["content"].startswith("Tool result:") for m in msgs)
                step = f"{role}-after-tool" if after_tool else role
                fake.calls.append(step)
                if step in fake.holds:
                    reached, go = fake.holds.pop(step)
                    reached.set()
                    go.wait(30)
                body = json.dumps({"choices": [{"message": {"content": json.dumps(fake.reply(step, msgs))}}],
                                   "x_gateway": {"served_by": "fake/model", "cost_usd": 0.0}}).encode()
                try:
                    self.send_response(200)
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the caller was killed while waiting

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def hold(self, step):
        self.holds[step] = (threading.Event(), threading.Event())
        return self.holds[step]

    @staticmethod
    def reply(step, msgs):
        text = msgs[1]["content"]
        if step == "plan":
            latest = text.split("Latest message:\n")[1]
            return {"tasks": [{"agent": "it" if "broken" in latest or "monitor" in latest else "hr", "task": latest}]}
        if step == "hr":
            return {"tool": "request_leave", "args": {"start_date": "2026-12-21", "end_date": "2026-12-21",
                                                      "leave_type": "annual"}}
        if step == "it" and "monitor" in text:
            return {"tool": "request_equipment", "args": {"item": "monitor", "justification": "second screen for work"}}
        if step == "it":
            return {"tool": "create_ticket", "args": {"category": "hardware", "summary": text[:80], "priority": "high"}}
        if step == "respond":
            return {"reply": "report: " + text.split("report: ")[-1], "remember": []}
        return {"final": msgs[-1]["content"]}  # *-after-tool: report exactly what the tool said


class Server:
    def __init__(self, data, model):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if k not in ("APP_TABLE", "AWS_LAMBDA_FUNCTION_NAME")}
        env.update(AUTH_MODE="dev", DEV_AUTH_SECRET="live-test-secret-" + "x" * 32, DATA_DIR=str(data),
                   GATEWAY_URL=model.url, GATEWAY_API_KEY="k", TODAY="2026-12-16", TURN_LEASE_S=str(LEASE_S))
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "orchestrator.api:create_app",
                                      "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=env)
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)

    def wait(self):
        for _ in range(150):
            try:
                self.http.get("/healthz")
                return self
            except httpx.TransportError:
                time.sleep(0.1)
        raise RuntimeError("the server did not start")

    def as_(self, uid):
        tok = self.http.post("/dev/token", json={"user_id": uid}).json()["access_token"]
        return {"Authorization": f"Bearer {tok}"}

    def chat(self, uid, message, thread_id=None):
        return self.http.post("/chat", json={"message": message, "thread_id": thread_id}, headers=self.as_(uid))

    def approve(self, uid, thread_id):
        return self.http.post(f"/approvals/{thread_id}", json={"approved": True}, headers=self.as_(uid))

    def me(self, uid):
        return self.http.get("/me", headers=self.as_(uid)).json()

    def kill(self):
        self.proc.kill()  # no warning and no clean-up, like a crash or a power cut
        self.proc.wait(10)


@pytest.fixture
def model():
    m = FakeModel()
    yield m
    m.httpd.shutdown()


@pytest.fixture
def start(tmp_path, model):
    servers = []

    def _start(n=1):
        new = [Server(tmp_path, model) for _ in range(n)]
        servers.extend(new)
        [s.wait() for s in new]
        return new if n > 1 else new[0]
    yield _start
    for s in servers:
        s.kill()


def together(*calls):
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(c) for c in calls]]


def test_two_requests_for_the_same_day_approved_at_the_same_moment(start):
    """Alex asks twice, from two chats. Jordan approves both, on two servers. One day off, not two."""
    a, b = start(2)
    t1, t2 = (s.chat("u-alex", "Monday off please").json()["thread_id"] for s in (a, b))
    together(lambda: a.approve("u-jordan", t1), lambda: b.approve("u-jordan", t2))
    me = a.me("u-alex")
    assert len(me["leave"]) == 1 and me["annual_leave_hours"] == 88


def test_server_dies_in_the_middle_of_an_approval(start, model):
    """The leave is booked, then the server is killed before it can answer. The manager must be able to finish the
    decision on the new server, and the leave must be booked once."""
    s = start()
    tid = s.chat("u-alex", "Monday off please").json()["thread_id"]
    reached, go = model.hold("hr-after-tool")
    clicked = threading.Thread(target=lambda: pytest.raises(httpx.TransportError, s.approve, "u-jordan", tid))
    clicked.start()
    assert reached.wait(20)
    s.kill()
    go.set()
    clicked.join(20)

    s = start()
    assert [r["thread_id"] for r in s.http.get("/approvals", headers=s.as_("u-jordan")).json()] == [tid]
    time.sleep(LEASE_S)
    done = s.approve("u-jordan", tid)
    assert done.status_code == 200 and "approved and booked" in done.json()["reply"]
    me = s.me("u-alex")
    assert len(me["leave"]) == 1 and me["annual_leave_hours"] == 88
    assert s.approve("u-jordan", tid).status_code == 409


def test_pending_approval_survives_a_restart(start):
    s = start()
    tid = s.chat("u-alex", "Monday off please").json()["thread_id"]
    s.kill()
    s = start()
    assert s.approve("u-jordan", tid).json()["status"] == "done"
    assert s.me("u-alex")["annual_leave_hours"] == 88


def test_impatient_user_sends_the_message_twice(start, model):
    """The reply is slow, so Kim presses send again: one ticket, and a clear answer to the second press."""
    s = start()
    reached, go = model.hold("plan")
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(s.chat, "u-kim", "my laptop is broken", "kim-thread-1")
        assert reached.wait(20)
        second = s.chat("u-kim", "my laptop is broken", "kim-thread-1")
        go.set()
        first = first.result()
    assert second.status_code == 409 and "previous message" in second.json()["detail"]
    assert first.status_code == 200 and len(s.me("u-kim")["tickets"]) == 1
    assert s.chat("u-kim", "my mouse is broken", "kim-thread-1").status_code == 200  # and the chat still works


def test_manager_clicks_approve_ten_times(start):
    a, b = start(2)
    tid = a.chat("u-alex", "I need a monitor").json()["thread_id"]
    codes = [r.status_code for r in together(*[lambda s=s: s.approve("u-jordan", tid) for s in [a, b] * 5])]
    assert sorted(codes) == [200] + [409] * 9
    assert len(a.me("u-alex")["equipment"]) == 1


def test_monday_morning_rush(start):
    """40 people-turns at once on two servers: everyone gets their own answer and nothing is lost or mixed up."""
    a, b = start(2)
    users = ["u-alex", "u-sam", "u-kim", "u-jordan", "u-casey"]
    jobs = [(u, n) for u in users for n in range(8)]
    out = together(*[lambda u=u, n=n: (a if n % 2 else b).chat(u, f"item {n} of {u} is broken") for u, n in jobs])
    assert [r.status_code for r in out] == [200] * 40
    for u in users:
        assert sorted(t["summary"].split("item ")[1].split(" is")[0] for t in a.me(u)["tickets"]) == \
            [f"{n} of {u}" for n in range(8)]
