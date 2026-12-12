"""Research (Phase 4): planning, search per source, own-thread and duplicate filtering, full
bodies for the top mail hits, failures, and the hits reaching the draft."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import respx

from assistant.config import Settings, UserIdentity
from assistant.db.store import NewTask, ResearchHitRow, Store, TaskRow
from assistant.graph.auth import scopes_for
from assistant.graph.client import GraphClient
from assistant.graph.mail import GraphMailSource
from assistant.graph.search import (
    GraphSearch,
    clean_summary,
    parse_hit,
    rest_id,
    search_body,
)
from assistant.llm.client import LLMClient
from assistant.pipeline.draft import DraftProcessor, number_hits
from assistant.pipeline.research import ResearchProcessor, ResearchRunResult
from tests.builders import ME, mail, store_mail
from tests.graphfake import FakeGraph
from tests.llmfake import BASE, FakeModel

IDENTITY = UserIdentity(name=ME.name, email=ME.address, role="Operations manager")
CONV = "conv-R"
BUDGET = "Confirm the Acme budget"
CHAT_QUERY = {"entity": "chat", "text": "acme budget"}
MAIL_QUERY = {"entity": "message", "text": "acme budget"}
FILE_QUERY = {"entity": "file", "text": "acme budget"}


@dataclass
class Env:
    store: Store
    graph: FakeGraph
    model: FakeModel

    def graph_client(self) -> GraphClient:
        return GraphClient(
            lambda: "synthetic-token",
            http=httpx.Client(),
            is_owned_draft=self.store.owns_draft,
            sleep=lambda s: None,
        )

    def llm(self) -> LLMClient:
        return LLMClient(BASE, IDENTITY, recorder=self.store, http=httpx.Client())

    def research(
        self, sources: tuple[str, ...] = ("message", "chat", "file"), **kw: Any
    ) -> ResearchRunResult:
        graph = self.graph_client()
        processor = ResearchProcessor(
            self.store,
            self.llm(),
            GraphSearch(graph),
            GraphMailSource(graph),
            sources=sources,  # type: ignore[arg-type]
        )
        return processor.run(**kw)

    def draft(self, *, research: bool = True) -> None:
        DraftProcessor(self.store, self.llm(), outlook=None, research=research).run()

    def searches(self) -> list[tuple[str, str]]:
        return [
            (r["entityTypes"][0], r["query"]["queryString"]) for r in self.graph.search_requests()
        ]


@pytest.fixture
def env(store: Store) -> Iterator[Env]:
    graph, model = FakeGraph(), FakeModel()
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        model.install(router)
        yield Env(store, graph, model)


def reply_task(env: Env, title: str = BUDGET, *, conv: str = CONV) -> TaskRow:
    row = store_mail(
        env.store,
        mail(subject="Acme budget", body="What is the Acme budget?", conversation_id=conv),
    )
    env.store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(title, "", "reply", "Alex", None, None)],
    )
    (task,) = env.store.tasks_in_conversation(conv)
    return task


def hits(env: Env, task: TaskRow) -> list[ResearchHitRow]:
    return env.store.research_hits([task.id])


def message_json(message_id: str, conv: str, body: str) -> dict[str, Any]:
    return {
        "id": message_id,
        "conversationId": conv,
        "from": {"emailAddress": {"name": "Pat Kim", "address": "pat.kim@example.com"}},
        "subject": "Acme budget approved",
        "receivedDateTime": "2026-12-08T10:00:00Z",
        "body": {"contentType": "text", "content": body},
        "uniqueBody": {"contentType": "text", "content": body},
    }


# -- Done when ---------------------------------------------------------------------------------


def test_chat_answer_reaches_the_draft_which_lists_it_as_a_source(env: Env) -> None:
    """Phase 4 Done-when: a question answerable from a fixture chat produces a draft that uses
    it and lists the source, stored with a working link."""
    task = reply_task(env)
    env.model.research[BUDGET] = [CHAT_QUERY]
    env.model.sources[BUDGET] = [1]
    env.graph.searches[("chatMessage", "acme budget")] = "search/chat_budget.json"

    result = env.research()
    assert (result.planned, result.searches, result.hits) == (1, 1, 2)
    assert env.store.research_status(task.id) == "done"

    env.draft()
    (call,) = env.model.stage_calls("draft")
    first = call.payload["research_hits"][0]
    assert first["number"] == 1 and first["source_type"] == "chat"
    assert first["snippet"] == "...the Acme budget for Q1 is 40k, approved by finance"
    assert first["author"] == "Sam Lee"
    # The hit is data in the delimited user turn, never in the system prompt.
    assert "40k" not in call.system

    stored = hits(env, task)
    assert [h.used for h in stored] == [True, False]  # only the cited hit is marked
    assert stored[0].web_url.startswith("https://teams.example.com/")
    assert stored[0].source_id == "AAMkChatHit001+abc/def="
    assert stored[0].hit_date  # date kept for the draft and the review UI


def test_task_needing_no_lookup_makes_no_search_calls(env: Env) -> None:
    """Phase 4 Done-when: tasks that need no lookup make no search calls."""
    task = reply_task(env, "Agree a time for the call")
    result = env.research()
    assert (result.planned, result.skipped, result.searches) == (1, 1, 0)
    assert env.searches() == []
    assert env.store.research_status(task.id) == "skipped"
    env.draft()
    (call,) = env.model.stage_calls("draft")
    assert call.payload["research_hits"] == []


# -- search behaviour --------------------------------------------------------------------------


def test_mail_hits_skip_the_own_thread_and_the_top_two_get_full_bodies(env: Env) -> None:
    task = reply_task(env)
    env.model.research[BUDGET] = [MAIL_QUERY]
    env.graph.searches[("message", "acme budget")] = "search/message_budget.json"
    first, second = rest_id("AAMkBudgetMail/01="), "AAMkBudgetMail02="
    env.graph.message_json[first] = message_json(first, "conv-finance", "Approved at 40k.")
    env.graph.message_json[second] = message_json(second, "conv-kickoff", "Kickoff on Monday.")

    env.research()
    stored = hits(env, task)
    assert [h.source_id for h in stored] == [first, second, "AAMkBudgetMail03="]
    assert [h.body_text for h in stored] == ["Approved at 40k.", "Kickoff on Monday.", None]
    assert first == "AAMkBudgetMail-01="  # search's base64 id, in the URL-safe REST form
    fetched = [
        r.url.path
        for r in env.graph.requests
        if r.method == "GET" and "/me/messages/" in r.url.path
    ]
    assert fetched == [f"/v1.0/me/messages/{first}", f"/v1.0/me/messages/{second}"]
    (request,) = env.graph.search_requests()
    assert request["size"] <= 25 and "conversationId" in request["fields"]


def test_a_fetched_top_hit_from_the_own_thread_is_dropped(env: Env) -> None:
    """Search did not say which thread a hit is in; the full fetch shows it is the task's own."""
    task = reply_task(env)
    env.model.research[BUDGET] = [MAIL_QUERY]
    env.graph.searches[("message", "acme budget")] = "search/message_budget.json"
    first = rest_id("AAMkBudgetMail/01=")
    env.graph.message_json[first] = message_json(first, CONV, "Our own thread.")
    env.research()
    assert first not in {h.source_id for h in hits(env, task)}


def test_hits_are_deduped_across_queries(env: Env) -> None:
    task = reply_task(env)
    env.model.research[BUDGET] = [CHAT_QUERY, {"entity": "chat", "text": "Acme Q1 budget"}]
    env.graph.searches[("chatMessage", "acme budget")] = "search/chat_budget.json"
    env.graph.searches[("chatMessage", "Acme Q1 budget")] = "search/chat_budget.json"
    result = env.research()
    assert result.searches == 2
    assert len(hits(env, task)) == 2


def test_queries_for_sources_not_turned_on_are_dropped(env: Env) -> None:
    task = reply_task(env)
    env.model.research[BUDGET] = [CHAT_QUERY, FILE_QUERY]
    result = env.research(sources=("message",))
    assert env.searches() == []
    assert result.skipped == 1
    assert env.store.research_status(task.id) == "skipped"


def test_refused_search_is_counted_and_other_sources_still_searched(env: Env) -> None:
    """A source without consent answers 403: that query is dropped, the rest go on."""
    task = reply_task(env)
    env.model.research[BUDGET] = [CHAT_QUERY, FILE_QUERY]
    env.graph.searches[("chatMessage", "acme budget")] = 403
    env.graph.searches[("driveItem", "acme budget")] = "search/file_budget.json"
    result = env.research()
    assert (result.search_errors, result.hits) == (1, 1)
    assert result.search_error_codes == {"chat: HTTP 403"}
    (stored,) = hits(env, task)
    assert stored.title == "Acme budget FY27.xlsx"
    assert stored.snippet == "Acme Budget FY27 & forecast"
    assert stored.author == "Sam Lee"
    assert env.store.research_status(task.id) == "done"


def test_server_errors_stop_the_stage_and_the_task_is_retried_next_cycle(env: Env) -> None:
    task = reply_task(env)
    env.model.research[BUDGET] = [FILE_QUERY]
    env.graph.searches[("driveItem", "acme budget")] = 503
    result = env.research()
    assert result.graph_error == "search: HTTP 503"
    assert env.store.research_status(task.id) is None
    assert hits(env, task) == []

    env.graph.searches[("driveItem", "acme budget")] = "search/file_budget.json"
    assert env.research().hits == 1
    assert env.store.research_status(task.id) == "done"


def test_replay_does_not_research_a_task_twice(env: Env) -> None:
    task = reply_task(env)
    env.model.research[BUDGET] = [CHAT_QUERY]
    env.graph.searches[("chatMessage", "acme budget")] = "search/chat_budget.json"
    env.research()
    second = env.research()
    assert second.planned == 0
    assert len(env.model.stage_calls("plan_research")) == 1
    assert len(hits(env, task)) == 2


# -- failures and ordering with drafts ---------------------------------------------------------


def test_drafting_waits_for_research(env: Env) -> None:
    task = reply_task(env)
    env.draft()  # research is on but has not run yet
    assert env.model.stage_calls("draft") == []
    assert env.store.research_pending(task.conversation_id)

    env.draft(research=False)  # with research off, nothing waits
    assert len(env.model.stage_calls("draft")) == 1


def test_llama_server_down_pauses_research_and_the_draft(env: Env) -> None:
    task = reply_task(env)
    env.model.healthy = False
    result = env.research()
    assert result.paused and result.planned == 0
    assert env.store.research_status(task.id) is None
    assert env.model.stage_calls("plan_research") == []


def test_invalid_planner_output_is_an_error_until_retry(env: Env) -> None:
    task = reply_task(env)
    env.model.invalid = {"plan_research"}
    result = env.research()
    assert result.errors == 1
    assert env.store.research_status(task.id) == "error"
    # An error does not hold the draft back: it is written without research.
    assert not env.store.research_pending(task.conversation_id)

    env.model.invalid = set()
    retried = env.research(retry_errors=True)
    assert retried.requeued == 1 and retried.planned == 1
    assert env.store.research_status(task.id) == "skipped"


# -- units -------------------------------------------------------------------------------------


def _row(n: int, key: str, text: str, *, task_id: int = 1, body: str | None = None) -> Any:
    return ResearchHitRow(
        id=n,
        task_id=task_id,
        source_type="chat",
        source_id=key,
        title="",
        snippet=text,
        author="",
        hit_date="",
        web_url="",
        rank=n,
        used=False,
        body_text=body,
    )


def test_number_hits_dedupes_across_tasks_and_keeps_to_the_budget() -> None:
    rows = [
        _row(1, "a", "x" * 100),
        _row(2, "b", "y" * 100),
        _row(3, "a", "x" * 100, task_id=2),  # same source found for a second task
        _row(4, "c", "z" * 1000),  # over budget: left out
        _row(5, "d", "short", body="full body text"),
    ]
    inputs, ids = number_hits(rows, budget=400)
    assert [i.number for i in inputs] == [1, 2, 3]
    assert ids == {1: [1, 3], 2: [2], 3: [5]}
    assert inputs[2].snippet == "full body text"  # a fetched mail body replaces the snippet


def test_search_request_shape_per_source() -> None:
    message = search_body("message", "acme", 40)["requests"][0]
    assert message["entityTypes"] == ["message"] and message["size"] == 25
    assert message["from"] == 0 and "fields" in message
    chat = search_body("chat", "acme", 10)["requests"][0]
    assert chat["entityTypes"] == ["chatMessage"] and "fields" not in chat
    assert search_body("file", "acme", 10)["requests"][0]["entityTypes"] == ["driveItem"]


def test_summary_markup_is_removed() -> None:
    assert clean_summary("<c0>Acme</c0>  budget<ddd/> &amp; more") == "Acme budget & more"
    assert len(clean_summary("w " * 1000)) == 500


def test_hit_without_an_id_is_ignored() -> None:
    assert parse_hit("chat", {"summary": "x", "resource": {}}) is None


def test_research_sources_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_RESEARCH_SOURCES", "message, Chat,chat")
    assert Settings(_env_file=None).research_sources == ["message", "chat"]  # type: ignore[call-arg]
    monkeypatch.setenv("ASSISTANT_RESEARCH_SOURCES", "teams")
    with pytest.raises(ValueError, match="unknown source"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.delenv("ASSISTANT_RESEARCH_SOURCES")
    assert Settings(_env_file=None).research_sources == []  # type: ignore[call-arg]


def test_scopes_follow_the_research_sources() -> None:
    base = scopes_for()
    assert scopes_for(["message"]) == base  # mail search is covered by Mail.Read
    assert scopes_for(["chat", "file"]) == (
        *base,
        "Chat.Read",
        "ChannelMessage.Read.All",
        "Files.Read.All",
    )
    assert not any("send" in s.lower() for s in scopes_for(["message", "chat", "file"]))
