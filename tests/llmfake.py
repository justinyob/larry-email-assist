"""A fake llama-server for pipeline tests, served through respx.

Decides triage by message subject, returns scripted extraction results, judges resolution by
task title and writes drafts keyed by the first task's title, so tests control the model's
answers. Records every stage call with its decoded DATA payload for assertions.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import respx

from tests.conftest import load_fixture

BASE = "http://127.0.0.1:8080"
_DATA = re.compile(r"<<<DATA (\w+)>>>\n(.*)\n<<<END DATA \1>>>", re.S)


@dataclass
class Call:
    stage: str
    payload: dict[str, Any]
    system: str


@dataclass
class FakeModel:
    # Subject -> triage category. Unknown subjects are "fyi".
    categories: dict[str, str] = field(default_factory=dict)
    # Subject -> extracted tasks (dicts in ExtractedTask shape, missing keys filled in).
    tasks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Task title -> (verdict, note) for the resolve stage. Unknown titles are "no".
    verdicts: dict[str, tuple[str, str]] = field(default_factory=dict)
    # First task title -> (body, open_questions) for the draft stage. Unknown titles get a body
    # naming every task, plus a counter so each draft text differs.
    drafts: dict[str, tuple[str, list[str]]] = field(default_factory=dict)
    draft_count: int = 0
    # Task title -> research queries ({"entity": ..., "text": ...}). Unknown titles: none.
    research: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    # First task title -> sources_used numbers the draft stage returns.
    sources: dict[str, list[int]] = field(default_factory=dict)
    # Stages whose every reply is invalid JSON.
    invalid: set[str] = field(default_factory=set)
    # Stages where the server drops the connection.
    unreachable: set[str] = field(default_factory=set)
    healthy: bool = True
    calls: list[Call] = field(default_factory=list)
    health_checks: int = 0

    def install(self, router: respx.Router | None = None) -> None:
        target = router if router is not None else respx
        target.get(f"{BASE}/health").mock(side_effect=self._health)
        target.post(f"{BASE}/v1/chat/completions").mock(side_effect=self._chat)

    def stage_calls(self, stage: str) -> list[Call]:
        return [c for c in self.calls if c.stage == stage]

    def _health(self, request: httpx.Request) -> httpx.Response:
        self.health_checks += 1
        if self.healthy:
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(503, json={"error": {"message": "Loading model"}})

    def _chat(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        stage = body["response_format"]["json_schema"]["name"]
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        match = _DATA.search(user)
        assert match is not None, "untrusted content must be inside DATA markers"
        payload = json.loads(match.group(2))
        self.calls.append(Call(stage, payload, system))
        if stage in self.unreachable:
            raise httpx.ConnectError("connection refused")
        if stage in self.invalid:
            content = "not json"
        elif stage == "resolve":
            verdict, note = self.verdicts.get(payload["task"]["title"], ("no", "Not addressed."))
            content = json.dumps({"resolved": verdict, "note": note})
        elif stage == "triage":
            category = self.categories.get(payload["message"]["subject"], "fyi")
            content = json.dumps(
                {"category": category, "addressed_to_me": True, "reason": "Synthetic reason."}
            )
        elif stage == "extract":
            tasks = [
                {
                    "detail": "",
                    "kind": "reply",
                    "requester": "",
                    "due_date": None,
                    "question_text": None,
                }
                | t
                for t in self.tasks.get(payload["message"]["subject"], [])
            ]
            content = json.dumps({"tasks": tasks})
        elif stage == "draft":
            self.draft_count += 1
            titles = [t["title"] for t in payload["tasks"]]
            body, questions = self.drafts.get(
                titles[0], (f"Draft {self.draft_count}: " + "; ".join(titles) + ".", [])
            )
            content = json.dumps(
                {
                    "body": body,
                    "open_questions": questions,
                    "sources_used": self.sources.get(titles[0], []),
                }
            )
        elif stage == "plan_research":
            content = json.dumps({"queries": self.research.get(payload["task"]["title"], [])})
        else:
            raise AssertionError(f"unexpected stage {stage}")
        reply = load_fixture("llm_chat_triage_ok.json")
        reply["choices"][0]["message"]["content"] = content
        return httpx.Response(200, json=reply)
