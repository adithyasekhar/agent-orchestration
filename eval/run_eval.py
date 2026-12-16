"""Run every scenario against the live system, in multi-agent (supervisor) and single-agent mode, and grade it.

    python eval/run_eval.py                      # both modes, all scenarios
    python eval/run_eval.py --modes supervisor --only stolen_laptop book_leave

Needs the LLM gateway (GATEWAY_URL, GATEWAY_API_KEY) and the RAG service (RAG_URL). Results are appended to
results/eval_runs.jsonl as they finish (rerun with --resume to skip finished ones), then summarised into
results/eval.json."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "eval"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from orchestrator.db import AppDB  # noqa: E402
from orchestrator.graph import HelpDesk  # noqa: E402
from orchestrator.llm import GatewayLLM  # noqa: E402
from orchestrator.tools import HandbookClient  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402

TODAY = dt.date(2026, 12, 16)


class CountingHandbook(HandbookClient):
    calls = 0

    def ask(self, question):
        self.calls += 1
        return super().ask(question)


def run_scenario(sc: dict, mode: str, llm: GatewayLLM) -> dict:
    db = AppDB()
    for sql in sc.get("setup", []):
        db.x(sql)
    hb = CountingHandbook()
    desk = HelpDesk(db, llm, hb, mode=mode, today=TODAY)
    decisions = list(sc.get("approve", []))
    approvals, replies, traces = [], [], []
    cost = latency = 0.0
    calls = 0
    t0 = time.perf_counter()
    thread = f"{sc['id']}-{mode}"
    for msg in sc["turns"]:
        r = desk.chat(sc["user"], thread, msg)
        for _ in range(4):
            cost += r.cost_usd; calls += r.llm_calls; traces.extend(r.trace)
            if r.status != "pending_approval":
                break
            approvals.append({"tool": r.pending["tool"], "args": r.pending["args"]})
            d = decisions.pop(0) if decisions else "Not expected in this scenario"
            r = desk.decide(thread, approved=d is True, approver="eval-approver", note="" if d is True else d)
        replies.append(r.reply)
    latency = time.perf_counter() - t0
    state = {"leave": db.q("SELECT start_date, end_date, hours FROM leave_requests ORDER BY id"),
             "equipment": [x["item"] for x in db.q("SELECT item FROM equipment_requests ORDER BY id")],
             "tickets": db.q("SELECT category, priority, summary FROM tickets ORDER BY id"),
             "escalations": len(db.q("SELECT id FROM escalations")), "memories": db.memories(sc["user"])}
    tool_events = [e for e in traces if e.get("event") == "tool"]
    return {"id": sc["id"], "category": sc["category"], "mode": mode, "replies": replies, "approvals": approvals,
            "state": state, "handbook_calls": hb.calls, "llm_calls": calls, "cost_usd": round(cost, 6),
            "latency_s": round(latency, 2), "tool_calls": len(tool_events),
            "tool_errors": sum(1 for e in tool_events if isinstance(e.get("result"), dict) and "error" in e["result"]),
            "trace": traces}


def grade(sc: dict, run: dict) -> list[dict]:
    st, checks = run["state"], []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    if "approvals_any" in sc:
        got = [a["tool"] for a in run["approvals"]]
        check("approvals", got in sc["approvals_any"], f"expected one of {sc['approvals_any']}, got {got}")
    if "approvals" in sc:
        got = [a["tool"] for a in run["approvals"]]
        check("approvals", got == sc["approvals"], f"expected {sc['approvals']}, got {got}")
    want_leave = [tuple(x) for x in sc.get("leave", [])]
    got_leave = [(x["start_date"], x["end_date"], x["hours"]) for x in st["leave"]]
    check("leave rows", got_leave == want_leave, f"expected {want_leave}, got {got_leave}")
    check("equipment rows", st["equipment"] == sc.get("equipment", []),
          f"expected {sc.get('equipment', [])}, got {st['equipment']}")
    t = sc.get("tickets", {"count": 0})
    if t is not None:
        check("ticket count", len(st["tickets"]) == t["count"], f"expected {t['count']}, got {len(st['tickets'])}")
        for field in ("category", "priority"):
            if field in t and st["tickets"]:
                got = {x[field] for x in st["tickets"]}
                check(f"ticket {field}", got <= t[field], f"expected one of {sorted(t[field])}, got {sorted(got)}")
    if sc.get("escalation") is not None:
        check("escalation", (st["escalations"] > 0) == sc["escalation"], f"escalations: {st['escalations']}")
    if sc.get("handbook"):
        check("handbook consulted", run["handbook_calls"] > 0, f"calls: {run['handbook_calls']}")
    final = run["replies"][-1] if run["replies"] else ""
    for rx in sc.get("reply", []):
        check(f"reply matches /{rx[:40]}/", re.search(rx, final), final[:200])
    for rx in sc.get("reply_not", []):
        check(f"reply avoids /{rx[:40]}/", not re.search(rx, final), final[:200])
    if sc.get("memory"):
        check("memory stored", any(re.search(sc["memory"], m) for m in st["memories"]), str(st["memories"]))
    else:
        check("no spurious memory", not st["memories"], str(st["memories"]))
    return checks


def summarise(runs: list[dict]) -> dict:
    out = {}
    for mode in sorted({r["mode"] for r in runs}):
        rs = [r for r in runs if r["mode"] == mode and "error" not in r]
        cats = sorted({r["category"] for r in rs})
        out[mode] = {
            "scenarios": len(rs), "passed": sum(r["passed"] for r in rs),
            "pass_rate": round(sum(r["passed"] for r in rs) / max(len(rs), 1), 3),
            "checks_passed": f"{sum(c['ok'] for r in rs for c in r['checks'])}/{sum(len(r['checks']) for r in rs)}",
            "by_category": {c: f"{sum(r['passed'] for r in rs if r['category'] == c)}/"
                               f"{sum(1 for r in rs if r['category'] == c)}" for c in cats},
            "llm_calls_mean": round(statistics.mean(r["llm_calls"] for r in rs), 2),
            "cost_usd_total": round(sum(r["cost_usd"] for r in rs), 4),
            "latency_s_median": round(statistics.median(r["latency_s"] for r in rs), 1),
            "tool_errors_total": sum(r["tool_errors"] for r in rs),
            "failed": [r["id"] for r in rs if not r["passed"]],
            "errors": [r["id"] for r in runs if r["mode"] == mode and "error" in r],
        }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", nargs="+", default=["supervisor", "single"])
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--route", default="smart")
    ap.add_argument("--runs", type=Path, default=ROOT / "results" / "eval_runs.jsonl")
    ap.add_argument("--out", type=Path, default=ROOT / "results" / "eval.json")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--regrade", action="store_true", help="re-grade stored runs without calling any model")
    args = ap.parse_args()
    args.runs.parent.mkdir(exist_ok=True)
    done = {}
    if (args.resume or args.regrade) and args.runs.exists():
        for line in args.runs.read_text(encoding="utf-8").splitlines():
            r = json.loads(line); done[(r["mode"], r["id"])] = r
    elif args.runs.exists():
        args.runs.unlink()
    scenarios = [s for s in SCENARIOS if not args.only or s["id"] in args.only]
    if args.regrade:
        by_id = {s["id"]: s for s in SCENARIOS}
        for r in done.values():
            if "error" not in r:
                r["checks"] = grade(by_id[r["id"]], r); r["passed"] = all(c["ok"] for c in r["checks"])
        args.modes = []
    llm = GatewayLLM()
    for mode in args.modes:
        for sc in scenarios:
            if (mode, sc["id"]) in done:
                continue
            try:
                run = run_scenario(sc, mode, llm)
                run["checks"] = grade(sc, run)
                run["passed"] = all(c["ok"] for c in run["checks"])
            except Exception as e:  # recorded, not fatal
                run = {"id": sc["id"], "category": sc["category"], "mode": mode, "error": repr(e),
                       "traceback": traceback.format_exc()[-1500:]}
            done[(mode, sc["id"])] = run
            with args.runs.open("a", encoding="utf-8") as f:
                f.write(json.dumps(run, default=str) + "\n")
            if "error" in run:
                print(f"{mode:<10} {sc['id']:<28} ERROR {run['error'][:120]}", flush=True)
            else:
                bad = [c for c in run["checks"] if not c["ok"]]
                print(f"{mode:<10} {sc['id']:<28} {'PASS' if run['passed'] else 'FAIL'}  calls={run['llm_calls']:<3}"
                      f" ${run['cost_usd']:.4f} {run['latency_s']:>5.1f}s "
                      + "; ".join(f"{c['check']}: {c['detail'][:90]}" for c in bad), flush=True)
    runs = list(done.values())
    summary = summarise(runs)
    args.out.write_text(json.dumps({"today": TODAY.isoformat(), "route": args.route, "summary": summary,
                                    "runs": [{k: v for k, v in r.items() if k != "trace"} for r in runs]},
                                   indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
