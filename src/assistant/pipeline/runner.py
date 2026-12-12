"""The polling loop: sync, then To Do changes (Phase 5b, when on), then triage and extraction,
then check-off from Sent Items, then research (Phase 4, when on), then reply drafts, then To Do
writes, then sleep (default 120 s).

Triage runs before resolution, so a request and your reply that arrive in the same cycle are
matched in that cycle. Check-off runs before drafting, so a task your reply just closed is not
drafted, and a follow-up is triaged (its new tasks known) before the draft is refreshed.
Research runs right before drafting, so a new task is researched and drafted in one cycle.
To Do is read first, so a task you completed on your phone is closed before it is drafted, and
written last, so tasks made and closed in this cycle reach To Do in it.

A sync failure (Graph error, network) is logged and the cycle still processes what is already
queued. A llama-server outage pauses processing; sync keeps running. Sign-in problems and
allow-list refusals are not caught: they need a person.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from assistant.db.store import PurgeCounts, Store
from assistant.graph.client import GraphError
from assistant.graph.mail import GraphProtocolError
from assistant.mailbox import DeltaReset, MailSource
from assistant.pipeline.draft import DraftProcessor, DraftRunResult
from assistant.pipeline.prefilter import Owner
from assistant.pipeline.research import ResearchProcessor, ResearchRunResult
from assistant.pipeline.resolve import ResolveProcessor, ResolveRunResult
from assistant.pipeline.sync import FolderSyncResult, sync_all
from assistant.pipeline.todo import TodoProcessor, TodoRunResult
from assistant.pipeline.triage import TriageProcessor, TriageRunResult
from assistant.retention import Retention

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CycleResult:
    sync: list[FolderSyncResult]
    sync_error: str | None
    triage: TriageRunResult
    resolve: ResolveRunResult
    drafts: DraftRunResult | None = None  # None when no drafting stage is configured
    research: ResearchRunResult | None = None  # None when research is off
    todo_pull: TodoRunResult | None = None  # None when To Do sync is off
    todo_push: TodoRunResult | None = None
    writes_paused: bool = False  # `assistant pause`: no Outlook or To Do writes this cycle
    purged: PurgeCounts | None = None  # the daily retention purge, when it ran this cycle


class Runner:
    def __init__(
        self,
        *,
        store: Store,
        source: MailSource,
        processor: TriageProcessor,
        resolver: ResolveProcessor,
        owner: Owner,
        drafter: DraftProcessor | None = None,
        researcher: ResearchProcessor | None = None,
        todo: TodoProcessor | None = None,
        retention: Retention | None = None,
        backfill_days: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._store = store
        self._source = source
        self._processor = processor
        self._resolver = resolver
        self._drafter = drafter
        self._researcher = researcher
        self._todo = todo
        self._retention = retention
        self._owner = owner
        self._backfill = timedelta(days=backfill_days)
        self._clock = clock
        self._sleep = sleep

    def cycle(self, *, retry_errors: bool = False, requeue_rule: str | None = None) -> CycleResult:
        since = self._clock() - self._backfill
        synced: list[FolderSyncResult] = []
        sync_error: str | None = None
        try:
            synced = sync_all(self._store, self._source, self._owner, since=since)
        except (GraphError, GraphProtocolError, DeltaReset, httpx.TransportError) as exc:
            sync_error = f"{type(exc).__name__}: {exc}"
            log.warning("sync failed: %s", sync_error)
        todo_pull = None if self._todo is None else self._todo.pull()
        triage = self._processor.run(retry_errors=retry_errors, requeue_rule=requeue_rule)
        resolve = self._resolver.run(retry_errors=retry_errors)
        research = (
            None if self._researcher is None else self._researcher.run(retry_errors=retry_errors)
        )
        # Checked here, after the model work, so a pause during a long cycle still holds this
        # cycle's writes; the Graph client also refuses any write while paused.
        paused = self._store.writes_paused()
        drafts = (
            None
            if self._drafter is None
            else self._drafter.run(retry_errors=retry_errors, writes=not paused)
        )
        todo_push = (
            None if self._todo is None or paused else self._todo.push(retry_errors=retry_errors)
        )
        return CycleResult(
            synced,
            sync_error,
            triage,
            resolve,
            drafts,
            research,
            todo_pull,
            todo_push,
            writes_paused=paused,
            purged=None if self._retention is None else self._retention.maybe_run(),
        )

    def run(
        self,
        interval_s: float,
        *,
        max_cycles: int | None = None,
        retry_errors: bool = False,
        requeue_rule: str | None = None,
        on_cycle: Callable[[CycleResult], None] | None = None,
    ) -> None:
        cycles = 0
        while True:
            first = cycles == 0
            result = self.cycle(
                retry_errors=retry_errors and first, requeue_rule=requeue_rule if first else None
            )
            cycles += 1
            if on_cycle is not None:
                on_cycle(result)
            if max_cycles is not None and cycles >= max_cycles:
                return
            self._sleep(interval_s)
