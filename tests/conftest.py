import datetime as dt
from collections import defaultdict, deque

import pytest

from orchestrator.db import AppDB
from orchestrator.graph import HelpDesk
from orchestrator.llm import LLMError, Reply

TODAY = dt.date(2026, 12, 16)  # a Wednesday

ROLE_MARKERS = [("coordinator of a staff help desk", "plan"), ("You write the help desk's reply", "respond"),
                ("HR specialist", "hr"), ("IT specialist", "it"), ("policy specialist", "policy"),
                ("You handle every request yourself", "generalist")]


class ScriptedLLM:
    """Plays back queued JSON replies per role, and records every prompt it was sent."""

    def __init__(self):
        self.queues = defaultdict(deque)
        self.prompts = defaultdict(list)

    def script(self, role, *replies):
        self.queues[role].extend(replies)
        return self

    def chat_json(self, route, messages, max_tokens=700):
        system = messages[0]["content"]
        role = next(r for marker, r in ROLE_MARKERS if marker in system)
        self.prompts[role].append(messages)
        if not self.queues[role]:
            raise AssertionError(f"no scripted reply left for {role}")
        nxt = self.queues[role].popleft()
        if isinstance(nxt, Exception):
            raise nxt
        return Reply(nxt, "", "fake/model", 0.001, 5.0)


class FakeHandbook:
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.questions = []

    def ask(self, question):
        self.questions.append(question)
        for key, ans in self.answers.items():
            if key in question.lower():
                return {"found": True, "answer": ans, "sources": [{"n": 1, "page": "Equipment", "section": "Lost",
                                                                   "url": "https://example.org/equipment"}]}
        return {"found": False, "reason": "low_relevance"}


@pytest.fixture
def db():
    return AppDB()


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def desk(db, llm):
    return HelpDesk(db, llm, FakeHandbook({"stolen": "Report it to IT security within one hour [1]."}), today=TODAY)
