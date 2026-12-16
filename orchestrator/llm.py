"""LLM access through the LLM gateway (github.com/adithyasekhar/llm-gateway), plus a JSON-reply helper.

The gateway speaks the OpenAI chat format without native tool calling, so agents reply in JSON that this module
parses and validates; a malformed reply gets one retry with the parse error fed back to the model."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

import httpx


class LLMError(RuntimeError):
    pass


@dataclass
class Reply:
    data: dict
    text: str
    served_by: str
    cost_usd: float
    latency_ms: float


def parse_json_object(text: str) -> dict:
    """First top-level JSON object in the text (models sometimes wrap it in prose or code fences)."""
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    raise ValueError("no JSON object found")


class GatewayLLM:
    def __init__(self, url: str | None = None, api_key: str | None = None, timeout_s: float = 240,
                 transport: httpx.BaseTransport | None = None):
        self.url = (url or os.environ.get("GATEWAY_URL", "http://127.0.0.1:8080")).rstrip("/")
        self._http = httpx.Client(base_url=self.url, timeout=timeout_s, transport=transport, headers={
            "Authorization": f"Bearer {api_key or os.environ.get('GATEWAY_API_KEY', '')}"})

    def chat(self, route: str, messages: list[dict], max_tokens: int = 700) -> tuple[str, str, float, float]:
        try:
            r = self._http.post("/v1/chat/completions", json={"model": route, "messages": messages,
                                                              "max_tokens": max_tokens, "temperature": 0})
        except httpx.TransportError as e:
            raise LLMError(f"gateway unreachable: {e}") from e
        if r.status_code != 200:
            raise LLMError(f"gateway HTTP {r.status_code}: {r.text[:300]}")
        d = r.json()
        g = d.get("x_gateway", {})
        latency = sum(a.get("latency_ms") or 0 for a in g.get("attempts", []))
        return (d["choices"][0]["message"]["content"] or "", g.get("served_by", ""), float(g.get("cost_usd") or 0),
                latency)

    def chat_json(self, route: str, messages: list[dict], max_tokens: int = 700) -> Reply:
        text, served, cost, lat = self.chat(route, messages, max_tokens)
        try:
            return Reply(parse_json_object(text), text, served, cost, lat)
        except ValueError:
            retry = messages + [{"role": "assistant", "content": text},
                                {"role": "user", "content": "That was not a valid JSON object. Reply again with "
                                                            "only the JSON object, nothing else."}]
            text2, served2, cost2, lat2 = self.chat(route, retry, max_tokens)
            try:
                return Reply(parse_json_object(text2), text2, served2, cost + cost2, lat + lat2)
            except ValueError as e:
                raise LLMError(f"model did not return JSON: {text2[:200]!r}") from e
