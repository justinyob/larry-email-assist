"""Research across your mail, chats and files (docs/PLAN.md, Phase 4).

For each draftable reply task not researched yet, before it is drafted:

1. The research planner reads the task and the thread and returns up to three queries, or none
   when the answer needs no lookup. No queries means no search calls (`skipped`).
2. Each query is one Graph search on its source (message, chat or file); queries for a source
   that is not enabled are dropped. The top five hits per query are kept.
3. Hits from the task's own thread are dropped, and hits are deduped by source id.
4. The top two mail hits get their full body fetched; files and chats keep snippets only.
5. The hits and the task's research status are stored in one transaction, so a crash or a
   replay never stores them twice. The draft stage reads them from there.

Failure handling mirrors the other stages: llama-server down pauses the stage (the task stays
queued); invalid model output marks the task `error` until `run --retry-errors`. A Graph error
that will not go away by itself (4xx, e.g. 403 when a source lacks consent) drops that query
and is counted; any other Graph or network error stops the stage, and the task is retried next
cycle.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx

from assistant.db.store import NewResearchHit, Store, TaskRow
from assistant.graph.client import GraphError
from assistant.graph.search import GraphSearch, SearchHit, SourceType
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import PLAN_RESEARCH, PlanResearchInput, ResearchQuery
from assistant.mailbox import MailSource
from assistant.pipeline.extract import message_input, task_input

log = logging.getLogger(__name__)

THREAD_CONTEXT = 3
HITS_PER_QUERY = 5  # kept per query (docs/PLAN.md)
SEARCH_SIZE = 10  # asked for per query, so dropping own-thread hits still leaves five
FULL_BODY_HITS = 2  # top mail hits whose full body is fetched
FULL_BODY_CHARS = 4000


@dataclass(slots=True)
class ResearchRunResult:
    planned: int = 0  # tasks the planner looked at
    skipped: int = 0  # of those, no lookup needed
    searches: int = 0  # Graph search calls made
    hits: int = 0  # hits stored
    errors: int = 0  # invalid planner output
    search_errors: int = 0  # queries dropped on a 4xx from Graph
    requeued: int = 0
    paused: bool = False
    graph_error: str | None = None
    search_error_codes: set[str] = field(default_factory=set)


class _StopStage(Exception):
    """Graph or the network failed in a way the next cycle may not see again."""


def _final(exc: GraphError) -> bool:
    return 400 <= exc.status < 500 and exc.status != 429


class ResearchProcessor:
    def __init__(
        self,
        store: Store,
        llm: LLMClient,
        search: GraphSearch,
        mail: MailSource,
        *,
        sources: Sequence[SourceType],
    ) -> None:
        self._store = store
        self._llm = llm
        self._search = search
        self._mail = mail
        self._sources = frozenset(sources)

    def run(self, *, retry_errors: bool = False) -> ResearchRunResult:
        result = ResearchRunResult()
        if retry_errors:
            result.requeued = self._store.requeue_research_errors()
        queue = self._store.research_queue()
        if not queue:
            return result
        try:
            self._llm.ensure_healthy()
        except LLMUnavailable as exc:
            log.warning("research paused: %s", exc)
            result.paused = True
            return result
        for task in queue:
            try:
                if not self._research(task, result):
                    break
            except _StopStage as exc:
                result.graph_error = str(exc)
                log.warning("research stopped for this cycle: %s", exc)
                break
        return result

    def _plan(self, task: TaskRow) -> list[ResearchQuery]:
        payload = PlanResearchInput(
            task=task_input(task),
            thread=[
                message_input(m)
                for m in self._store.conversation_tail(task.conversation_id, THREAD_CONTEXT)
            ],
        )
        out = self._llm.run(PLAN_RESEARCH, payload, ref_id=f"task:{task.id}")
        seen: set[tuple[str, str]] = set()
        queries: list[ResearchQuery] = []
        for query in out.output.queries:
            key = (query.entity, " ".join(query.text.lower().split()))
            if query.entity in self._sources and key not in seen:
                seen.add(key)
                queries.append(query)
        return queries

    def _research(self, task: TaskRow, result: ResearchRunResult) -> bool:
        """Research one task. Returns False to stop the stage (llama-server down)."""
        try:
            queries = self._plan(task)
        except LLMUnavailable as exc:
            log.warning("research paused mid-batch: %s", exc)
            result.paused = True
            return False
        except LLMCallFailed as exc:
            self._store.commit_research(task.id, "error")
            result.errors += 1
            log.warning("research planner error for task %d: %s", task.id, exc.reason)
            return True
        result.planned += 1
        if not queries:
            self._store.commit_research(task.id, "skipped")
            result.skipped += 1
            return True

        own = self._store.conversation_message_ids(task.conversation_id)
        found: list[tuple[SearchHit, str]] = []
        seen: set[tuple[str, str]] = set()
        for query in queries:
            kept = 0
            for hit in self._run_query(query, result):
                key = (hit.source_type, hit.source_id)
                if key in seen or self._in_own_thread(hit, task, own):
                    continue
                seen.add(key)
                found.append((hit, query.text))
                kept += 1
                if kept >= HITS_PER_QUERY:
                    break

        stored = self._with_bodies(found, task, own)
        if self._store.commit_research(task.id, "done", stored):
            result.hits += len(stored)
        return True

    def _run_query(self, query: ResearchQuery, result: ResearchRunResult) -> list[SearchHit]:
        try:
            result.searches += 1
            return self._search.search(query.entity, query.text, size=SEARCH_SIZE)
        except GraphError as exc:
            if not _final(exc):
                raise _StopStage(f"search: HTTP {exc.status}") from exc
            result.search_errors += 1
            result.search_error_codes.add(f"{query.entity}: HTTP {exc.status}")
            log.warning("search on %s failed with HTTP %d; query dropped", query.entity, exc.status)
            return []
        except httpx.TransportError as exc:
            raise _StopStage(f"search: {type(exc).__name__}") from exc

    @staticmethod
    def _in_own_thread(hit: SearchHit, task: TaskRow, own: set[str]) -> bool:
        if hit.source_type != "message":
            return False
        return hit.conversation_id == task.conversation_id or hit.source_id in own

    def _with_bodies(
        self, found: list[tuple[SearchHit, str]], task: TaskRow, own: set[str]
    ) -> list[NewResearchHit]:
        """The hits to store, with full bodies for the top mail hits. A fetched message that
        turns out to be in the task's own thread is dropped."""
        stored: list[NewResearchHit] = []
        fetched = 0
        for hit, query_text in found:
            body: str | None = None
            if hit.source_type == "message" and fetched < FULL_BODY_HITS:
                try:
                    message = self._mail.fetch_message(hit.source_id)
                except GraphError as exc:
                    if not _final(exc):
                        raise _StopStage(f"message fetch: HTTP {exc.status}") from exc
                    message = None
                except httpx.TransportError as exc:
                    raise _StopStage(f"message fetch: {type(exc).__name__}") from exc
                if message is not None and (
                    message.conversation_id == task.conversation_id or message.id in own
                ):
                    continue  # the task's own thread after all: not a top hit
                fetched += 1
                if message is not None:
                    text = (message.body_text or "").strip()
                    body = text[:FULL_BODY_CHARS] if text else None
            stored.append(
                NewResearchHit(
                    source_type=hit.source_type,
                    source_id=hit.source_id,
                    title=hit.title,
                    snippet=hit.snippet,
                    author=hit.author,
                    hit_date=hit.date,
                    web_url=hit.web_url,
                    query_text=query_text,
                    body_text=body,
                )
            )
        return stored
