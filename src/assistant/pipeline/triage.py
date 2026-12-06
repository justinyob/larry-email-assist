"""Triage and extraction over the pending queue in `messages`.

Per message: prefilter, then (if needed) the triage model, then extraction for needs_reply and
action_for_me. Model calls happen first; the triage result and its tasks are then written in
one transaction (`Store.commit_triage`), guarded on the message still being pending. A crash at
any point leaves the message pending with no tasks, and the next run redoes it.

Failure handling:
- llama-server down (`LLMUnavailable`): stop the batch, leave messages pending (paused).
- Invalid output after the client's retry (`LLMCallFailed`): status `error`. Errors are not
  retried automatically, so a run with no new mail makes no model calls; `run --retry-errors`
  re-queues them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from assistant.db.store import MessageRow, NewTask, Store
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import EXTRACT, TRIAGE, TriageInput
from assistant.pipeline.extract import (
    build_extract_input,
    fallback_task,
    message_input,
    tasks_from_output,
)
from assistant.pipeline.prefilter import Owner, prefilter

log = logging.getLogger(__name__)

ACTIONABLE = frozenset({"needs_reply", "action_for_me"})


@dataclass(slots=True)
class TriageRunResult:
    prefiltered: int = 0
    triaged: int = 0
    tasks_created: int = 0
    errors: int = 0
    requeued: int = 0
    paused: bool = False


class TriageProcessor:
    def __init__(
        self,
        store: Store,
        llm: LLMClient,
        owner: Owner,
        patterns: Sequence[re.Pattern[str]],
    ) -> None:
        self._store = store
        self._llm = llm
        self._owner = owner
        self._patterns = patterns

    def run(
        self,
        *,
        retry_errors: bool = False,
        requeue_rule: str | None = None,
        limit: int | None = None,
    ) -> TriageRunResult:
        result = TriageRunResult()
        if retry_errors:
            result.requeued += self._store.requeue_errors()
        if requeue_rule:
            result.requeued += self._store.requeue_prefiltered(requeue_rule)

        needs_model: list[MessageRow] = []
        for row in self._store.pending_triage(limit):
            if row.removed:
                # Deleted or moved out of the folder before triage: you already acted on it.
                self._store.commit_triage(
                    row.id, status="skipped", category=None, triage_json={"skipped": "removed"}
                )
                result.prefiltered += 1
                continue
            decision = prefilter(row, self._owner, self._patterns)
            if decision is not None:
                self._store.commit_triage(
                    row.id,
                    status="skipped",
                    category=decision.category,
                    triage_json={"prefilter": decision.rule},
                )
                result.prefiltered += 1
            else:
                needs_model.append(row)

        if not needs_model:
            return result
        try:
            self._llm.ensure_healthy()
        except LLMUnavailable as exc:
            log.warning("triage paused: %s; %d message(s) stay pending", exc, len(needs_model))
            result.paused = True
            return result

        for row in needs_model:
            try:
                created = self._process(row)
            except LLMUnavailable as exc:
                log.warning("triage paused mid-batch: %s", exc)
                result.paused = True
                break
            if created is None:
                result.errors += 1
            else:
                result.triaged += 1
                result.tasks_created += created
        return result

    def _process(self, row: MessageRow) -> int | None:
        """Triage (and maybe extract) one message. Returns tasks created, or None on error."""
        info: dict[str, Any] = {}
        category: str | None = None
        try:
            triage = self._llm.run(TRIAGE, TriageInput(message=message_input(row)), ref_id=row.id)
            category = triage.output.category
            info["triage"] = {
                "prompt": triage.prompt_version,
                "model": triage.model,
                "category": category,
                "addressed_to_me": triage.output.addressed_to_me,
                "reason": triage.output.reason,
            }
            tasks: list[NewTask] = []
            if category in ACTIONABLE:
                open_tasks = self._store.tasks_in_conversation(row.conversation_id)
                extract = self._llm.run(
                    EXTRACT, build_extract_input(self._store, row, open_tasks), ref_id=row.id
                )
                tasks = tasks_from_output(extract.output, row, open_tasks)
                fallback = not tasks and not open_tasks
                if fallback:
                    tasks = [fallback_task(row, category)]
                info["extract"] = {
                    "prompt": extract.prompt_version,
                    "model": extract.model,
                    "tasks": len(tasks),
                    "fallback": fallback,
                }
        except LLMCallFailed as exc:
            info["error"] = {"stage": exc.stage, "reason": exc.reason}
            self._store.commit_triage(row.id, status="error", category=category, triage_json=info)
            log.warning("triage error for message %s at %s: %s", row.id, exc.stage, exc.reason)
            return None

        if not self._store.commit_triage(
            row.id, status="done", category=category, triage_json=info, tasks=tasks
        ):
            log.info("message %s was processed elsewhere; result discarded", row.id)
            return 0
        return len(tasks)
