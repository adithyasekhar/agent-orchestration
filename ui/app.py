"""Streamlit front end for the help desk API: employee chat, the approver's queue, and the records agents act on.

    streamlit run ui/app.py        (API_URL defaults to http://127.0.0.1:8100)

Needs the API running with AUTH_MODE=dev: the sidebar's "Signed in as" picker gets a token for that employee from
POST /dev/token, and every call carries it, so each person sees only their own chats and their team's approvals.
"""
from __future__ import annotations

import json
import os

import httpx
import pandas as pd
import streamlit as st

API = os.environ.get("API_URL", "http://127.0.0.1:8100").rstrip("/")
http = httpx.Client(base_url=API, timeout=300)
DEMO_USERS = {"u-alex": "Alex Rivera", "u-sam": "Sam Patel", "u-kim": "Kim Nguyen",
              "u-jordan": "Jordan Lee (manager)", "u-casey": "Casey Moore (manager)"}

st.set_page_config(page_title="Help desk agents", layout="wide")


def api(method: str, path: str, **kw):
    token = st.session_state.get("token")
    try:
        r = http.request(method, path, headers={"Authorization": f"Bearer {token}"} if token else {}, **kw)
    except httpx.TransportError:
        st.error(f"Can't reach the help desk API at {API}.")
        st.stop()
    if r.status_code >= 400:
        st.error(f"{r.status_code}: {r.json().get('detail', r.text)}")
        return None
    return r.json()


# user_id -> {"thread": id | None, "turns": {assistant message number: turn result}}. The conversation itself is
# always read back from the API, so a reply is never lost if the page reruns while a request is in flight.
chats = st.session_state.setdefault("chats", {})


def thread_info(thread) -> dict:
    return (api("GET", f"/threads/{thread}") or {}) if thread else {}


def history(thread):
    return thread_info(thread).get("messages", [])


def remember_turn(chat: dict, result: dict):
    n = sum(1 for m in history(chat["thread"]) if m["role"] == "assistant")
    if n:
        chat["turns"][n - 1] = result


def describe_pending(p: dict) -> str:
    pv = p["preview"]
    if p["tool"] == "request_leave":
        return (f"{pv['leave_type'].title()} leave {pv['start_date']} to {pv['end_date']}: {pv['hours']:g} hours "
                f"({len(pv['working_days'])} working day{'s' if len(pv['working_days']) != 1 else ''}). "
                f"Balance after: {pv['balance_after']:g} h.")
    if p["tool"] == "request_equipment":
        return f"{pv['description']}. Reason: {pv['justification']}"
    return json.dumps(pv)


def show_trace(t: dict):
    plan = [e for e in t["trace"] if e.get("event") == "plan"]
    tools = [e for e in t["trace"] if e.get("event") in ("tool", "approval_requested")]
    st.caption(f"{t['llm_calls']} model calls · ${t['cost_usd']:.4f} · {t['latency_ms'] / 1000:.1f} s")
    if plan and isinstance(plan[0]["detail"], list):
        st.markdown("**Plan**  \n" + "  \n".join(f"`{x['agent']}` {x['task']}" for x in plan[0]["detail"]))
    handoffs = [x for x in t.get("tasks", []) if x.get("from")]
    for h in handoffs:
        st.markdown(f"**Handoff** `{h['from']}` → `{h['agent']}`: {h['task']}")
    if tools:
        st.dataframe(pd.DataFrame([{
            "agent": e.get("agent"), "tool": e.get("tool"),
            "args": json.dumps(e.get("args") or {}, default=str)[:120],
            "result": ("waiting for approval" if e["event"] == "approval_requested"
                       else json.dumps(e.get("result"), default=str)[:160])} for e in tools]),
            hide_index=True, use_container_width=True)


# ---------------------------------------------------------------- sidebar
uid = st.sidebar.selectbox("Signed in as", list(DEMO_USERS), format_func=DEMO_USERS.get)
if st.session_state.get("token_for") != uid:
    st.session_state.token = None
    tok = api("POST", "/dev/token", json={"user_id": uid})
    if not tok:
        st.error("The API doesn't issue demo tokens: start it with AUTH_MODE=dev.")
        st.stop()
    st.session_state.token, st.session_state.token_for = tok["access_token"], uid
me = api("GET", "/me")
chat = chats.setdefault(uid, {"thread": None, "turns": {}})
st.sidebar.caption(f"{me['schedule']} schedule · manager: {me['manager']}")
c1, c2 = st.sidebar.columns(2)
c1.metric("Annual leave", f"{me['annual_leave_hours']:g} h")
c2.metric("Sick leave", f"{me['sick_leave_hours']:g} h")
if me["memories"]:
    st.sidebar.markdown("**Remembered about you**")
    for m in me["memories"]:
        st.sidebar.markdown(f"- {m}")
if st.sidebar.button("New conversation", use_container_width=True):
    chats[uid] = {"thread": None, "turns": {}}
    st.rerun()

queue = api("GET", "/approvals") or []
tab_chat, tab_appr, tab_rec = st.tabs(["Chat", f"Team approvals ({len(queue)})", "Records"])

# ---------------------------------------------------------------- chat
with tab_chat:
    st.subheader(f"Help desk · {me['name']}")
    info = thread_info(chat["thread"])
    msgs = info.get("messages", [])
    if not msgs:
        st.caption("Try: “My laptop was stolen and I need Monday off to file a police report.” · "
                   "“How do I get reimbursed for a work trip?” · “Order me a headset.”")
    k = 0
    for m in msgs:
        with st.chat_message(m["role"]):
            st.markdown(m["content"])
            if m["role"] == "assistant":
                if chat["turns"].get(k):
                    with st.expander("What the agents did"):
                        show_trace(chat["turns"][k])
                k += 1
    waiting = info if info.get("status") in ("pending_approval", "deciding") and info.get("pending") else None
    if waiting:
        with st.chat_message("assistant"):
            st.info(f"Sent to {waiting['pending']['preview'].get('manager', 'an approver')} for approval: "
                    f"{describe_pending(waiting['pending'])} I'll finish as soon as they decide.")
    if prompt := st.chat_input("Message the help desk", disabled=bool(waiting)):
        with st.chat_message("user"):
            st.markdown(prompt)
        with st.spinner("Agents working…"):
            r = api("POST", "/chat", json={"message": prompt, "thread_id": chat["thread"]})
        if r:
            chat["thread"] = r["thread_id"]
            if r["status"] == "done":
                remember_turn(chat, r)
        st.rerun()

# ---------------------------------------------------------------- approvals
with tab_appr:
    st.subheader("Requests from your team")
    if not me["reports"]:
        st.caption(f"{me['name']} has no direct reports, so there is nothing to approve. Sign in as Jordan Lee or "
                   "Casey Moore to approve requests.")
    elif not queue:
        st.caption("Nothing is waiting for your decision.")
    for q in queue:
        p = q["pending"]
        pv = p["preview"]
        with st.container(border=True):
            st.markdown(f"**{pv.get('employee', q['user_id'])}** · `{p['tool']}` requested by the `{p['agent']}` agent")
            st.write(describe_pending(p))
            if pv.get("warning"):
                st.warning(pv["warning"])
            note = st.text_input("Note to the employee (optional)", key=f"note-{q['thread_id']}")
            a, b, _ = st.columns([1, 1, 4])
            for col, ok, label in ((a, True, "Approve"), (b, False, "Reject")):
                if col.button(label, key=f"{label}-{q['thread_id']}", type="primary" if ok else "secondary"):
                    with st.spinner("Resuming the agents…"):
                        r = api("POST", f"/approvals/{q['thread_id']}",
                                json={"approved": ok, "note": note})
                    if r:  # keep the trace for whichever chat was waiting (the reply itself is on the server)
                        for c in chats.values():
                            if c["thread"] == q["thread_id"]:
                                remember_turn(c, r)
                    st.rerun()

# ---------------------------------------------------------------- records
with tab_rec:
    st.subheader(f"Records for {me['name']}")
    for key, title in (("leave", "Leave"), ("tickets", "IT tickets"), ("equipment", "Equipment"),
                       ("escalations", "Escalations to staff")):
        st.markdown(f"**{title}**")
        if me[key]:
            st.dataframe(pd.DataFrame(me[key]), hide_index=True, use_container_width=True)
        else:
            st.caption("None yet.")
