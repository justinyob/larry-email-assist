"""Check-off from Sent Items (docs/PLAN.md, Phase 2).

For each outbound message on the resolve queue, oldest first:

1. Rules, no model call: only the Sent Items copy counts (your mail can also land in Inbox),
   and meeting responses are skipped. Both are marked `skipped`.
2. Find open or drafted tasks in the same conversation whose request arrived before the reply
   was sent and that this reply has not been judged against. None: `skipped`, no model call.
3. For each match, the resolver judges the task against the reply: yes closes the task, partial
   appends a note, no changes nothing. Each verdict and its draft updates are committed in one
   transaction, guarded on the (task, reply) pair, so a crash or a re-queue never repeats one.
4. When every match is judged, the message is `done`.

Only a `yes` verdict closes a task, for every task kind: silence never closes one, and a
promise to act is `partial` (resolve.v2 prompt).

Drafts (Phase 3) cover every reply task in a conversation through `draft_tasks`. A sent draft
is matched by its immutable id or its text; a draft is abandoned only once no task it covers
is still active, and tasks left without a live draft go back from drafted to open. How much
of a draft's text survived in the reply is stored with it (Phase 5a's sent-draft signal). A
reply that is one of our drafts, sent after its tasks were closed by hand, is matched by id
with no model call.

Failure handling mirrors triage: llama-server down pauses the batch and leaves messages
pending; invalid output after the client's retry marks the message `error` (retried with
`run --retry-errors`). Pairs judged before the error stay judged.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from assistant.db.store import DraftRow, DraftUpdate, MessageRow, Store, TaskRow, Verdict
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import RESOLVE, ResolveInput
from assistant.mailbox import MEETING_KINDS
from assistant.pipeline.extract import message_input, task_input

log = logging.getLogger(__name__)

# Share of a draft's words that must survive, in order, in the sent text for the draft to count
# as sent when the ids differ. Drafts are edited before sending (placeholders filled, lines
# trimmed), so this is well below 1.
DRAFT_OVERLAP_THRESHOLD = 0.6


@dataclass(slots=True)
class ResolveRunResult:
    checked: int = 0  # outbound messages finished (done or skipped)
    skipped: int = 0  # of those, finished without a model call
    judged: int = 0  # verdicts from the model
    closed: int = 0
    partial: int = 0
    errors: int = 0
    requeued: int = 0
    paused: bool = False


def skip_reason(reply: MessageRow) -> str | None:
    """Why an outbound message needs no resolution at all, or None."""
    if reply.folder != "sentitems":
        return "not_sent_items"  # a copy of your own mail in Inbox; the Sent Items copy counts
    if reply.kind in MEETING_KINDS:
        return "meeting"  # accepting or declining an invite answers no task
    return None


def _words(text: str) -> list[str]:
    return text.lower().split()


def draft_overlap(draft: str, sent: str) -> float:
    """Share of the draft's words found, in order, in the sent text (0 to 1)."""
    draft_words = _words(draft)
    if not draft_words:
        return 0.0
    matcher = SequenceMatcher(None, draft_words, _words(sent), autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(draft_words)


def draft_updates(
    drafts: Sequence[DraftRow], reply: MessageRow, verdict: Verdict
) -> list[DraftUpdate]:
    """What happens to a task's live drafts when this reply went out.

    - Sent: the reply is the draft itself (an immutable id survives the move from Drafts to Sent
      Items), or its text overlaps the draft.
    - Abandoned: the reply closed the task without using the draft.
    - Otherwise the draft stays live for the work still owed.
    """
    updates: list[DraftUpdate] = []
    for draft in drafts:
        same_item = draft.graph_draft_id is not None and draft.graph_draft_id == reply.id
        overlap = draft_overlap(draft.body_text, reply.text_for_model)
        if same_item or overlap >= DRAFT_OVERLAP_THRESHOLD:
            updates.append(DraftUpdate(draft.id, "sent", overlap))
        elif verdict == "yes":
            updates.append(DraftUpdate(draft.id, "abandoned", overlap))
    return updates


def match_sent_draft(store: Store, reply: MessageRow) -> bool:
    """If the reply is one of our drafts that is still live (its tasks were closed by hand, so
    no verdict touched it), mark it sent with its overlap. No model call. True if marked."""
    if reply.folder != "sentitems":
        return False
    draft = store.live_draft_by_graph_id(reply.id)
    if draft is None:
        return False
    return store.mark_draft_sent(draft.id, draft_overlap(draft.body_text, reply.text_for_model))


class ResolveProcessor:
    def __init__(self, store: Store, llm: LLMClient) -> None:
        self._store = store
        self._llm = llm

    def run(self, *, retry_errors: bool = False, limit: int | None = None) -> ResolveRunResult:
        result = ResolveRunResult()
        if retry_errors:
            result.requeued += self._store.requeue_resolve_errors()

        needs_model: list[MessageRow] = []
        for reply in self._store.pending_resolve(limit):
            if skip_reason(reply) is not None or not self._store.resolve_candidates(reply):
                match_sent_draft(self._store, reply)
                self._store.finish_resolve(reply.id, "skipped")
                result.checked += 1
                result.skipped += 1
            else:
                needs_model.append(reply)

        if not needs_model:
            return result
        try:
            self._llm.ensure_healthy()
        except LLMUnavailable as exc:
            log.warning("resolve paused: %s; %d reply(ies) stay pending", exc, len(needs_model))
            result.paused = True
            return result

        for reply in needs_model:
            try:
                self._process(reply, result)
            except LLMUnavailable as exc:
                log.warning("resolve paused mid-batch: %s", exc)
                result.paused = True
                break
        return result

    def _process(self, reply: MessageRow, result: ResolveRunResult) -> None:
        # Recomputed here, not reused from the first pass: an earlier reply in the same batch
        # may have closed a task since.
        tasks = self._store.resolve_candidates(reply)
        if not tasks:
            match_sent_draft(self._store, reply)
            self._store.finish_resolve(reply.id, "skipped")
            result.checked += 1
            result.skipped += 1
            return
        for task in tasks:
            try:
                self._judge(reply, task, result)
            except LLMCallFailed as exc:
                self._store.finish_resolve(reply.id, "error")
                result.errors += 1
                log.warning(
                    "resolve error for message %s task %d: %s", reply.id, task.id, exc.reason
                )
                return
        match_sent_draft(self._store, reply)  # one not covering these tasks
        self._store.finish_resolve(reply.id, "done")
        result.checked += 1

    def _judge(self, reply: MessageRow, task: TaskRow, result: ResolveRunResult) -> None:
        source = self._store.get_message(task.source_message_id)
        payload = ResolveInput(
            task=task_input(task),
            request=None if source is None else message_input(source),
            reply=message_input(reply),
        )
        out = self._llm.run(RESOLVE, payload, ref_id=f"{reply.id}#task-{task.id}")
        verdict = out.output.resolved
        outcome = self._store.commit_resolution(
            task_id=task.id,
            message_id=reply.id,
            verdict=verdict,
            note=out.output.note,
            prompt=out.prompt_version,
            model=out.model,
            note_date=reply.received_at.date().isoformat(),
            draft_updates=draft_updates(self._store.live_drafts(task.id), reply, verdict),
        )
        result.judged += 1
        if outcome == "closed":
            result.closed += 1
        elif outcome == "noted":
            result.partial += 1
        log.info("resolve message %s task %d: %s (%s)", reply.id, task.id, verdict, outcome)
