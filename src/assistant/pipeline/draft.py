"""Reply drafts (docs/PLAN.md, Phase 3).

One draft per conversation answers every open reply task in it (kind reply or both). Each run:

1. Refresh: a live draft whose thread has a newer inbound message, or an open reply task it
   does not cover yet, is rewritten in place. An Outlook draft is checked first: deleted by you
   means `abandoned` (its tasks are not drafted again unless you run `assistant redraft`);
   edited by you (changeKey differs from ours) means it is flagged and never touched again;
   sent means Phase 2 takes it from Sent Items. The quote stays on the message the draft was
   created on: the tool can't delete a draft to recreate it against the newest message.
2. New drafts: for each conversation with open reply tasks no live draft covers and that were
   never drafted (or a redraft was asked for), build the context (the tasks, the last three
   thread messages, recent sent replies as style examples), run the draft stage, and store the
   draft locally. Every `[CONFIRM: ...]` placeholder is added to the open questions if the
   model left it out.
3. Outlook (only with `drafts_to_outlook`): each new or local-only draft is written with
   createReplyAll (tagged with the draft category), then a PATCH puts our text above Outlook's
   own quote. The draft row is `creating` before the POST and stores the Outlook id as soon as
   it returns, so a crash never leaves two drafts: a `creating` row without an id first adopts
   a tagged, unknown draft in the conversation created since, and only creates one if there is
   none. An untagged draft is never adopted.

Research (Phase 4, only when it is on): a conversation whose draftable tasks still wait for
research is not drafted or refreshed this cycle. The stored hits of every task a draft covers
are passed to the model as a numbered list (deduped, about 2,500 tokens at most), and the hits
it cites in `sources_used` are marked used.

Failure handling mirrors the other stages: llama-server down pauses the model work (Outlook
writes of drafts already generated still go ahead); invalid model output records a `failed`
draft, or a refresh error, and waits for `run --retry-errors`. Graph errors that will not go
away (4xx) fail the draft; others leave it for the next cycle.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from assistant.db.store import ACTIVE_TASK_STATUSES, Draft, ResearchHitRow, Store, TaskRow
from assistant.graph.client import GraphError
from assistant.graph.drafts import GraphDrafts, OutlookDraft, compose_body
from assistant.llm.client import LLMCallFailed, LLMClient, LLMResult, LLMUnavailable
from assistant.llm.schemas import DRAFT, DraftInput, DraftOutput, ResearchHitInput
from assistant.pipeline.extract import message_input, task_input

log = logging.getLogger(__name__)

THREAD_CONTEXT = 3  # last messages of the thread passed to the model (docs/PLAN.md)
MAX_TASKS = 10  # DraftInput.tasks limit
STYLE_EXAMPLE_CHARS = 1500  # each style example is cut to this, to protect the 16K context
# A crashed createReplyAll is adopted only if the Outlook draft was created after the row went
# to `creating`, minus this allowance for clock differences between this machine and Exchange.
ADOPTION_SKEW = timedelta(minutes=10)
RESEARCH_CHARS = 10_000  # about 2,500 tokens of research context (docs/PLAN.md)
PLACEHOLDER = re.compile(r"\[CONFIRM:\s*([^\]]*?)\s*\]", re.IGNORECASE)


@dataclass(slots=True)
class DraftRunResult:
    created: int = 0  # new drafts generated (stored locally)
    refreshed: int = 0  # live drafts rewritten for a follow-up
    pushed: int = 0  # drafts written to Outlook
    adopted: int = 0  # of those, Outlook drafts found again after a crash
    edited: int = 0  # Outlook drafts you changed: flagged, left alone
    abandoned: int = 0  # Outlook drafts you deleted
    errors: int = 0
    requeued: int = 0
    paused: bool = False
    graph_error: str | None = None
    fresh: set[int] = field(default_factory=set)  # rows that went to `creating` this run


def enforce_placeholders(body: str, questions: list[str]) -> list[str]:
    """Open questions with every `[CONFIRM: ...]` in the body covered.

    A placeholder counts as listed when its text appears in a question (case ignored); any
    other is appended as its own question. The schema can't enforce this, so code does.
    """
    result = [q.strip() for q in questions if q.strip()]
    lowered = [q.lower() for q in result]
    for match in PLACEHOLDER.finditer(body):
        text = match.group(1).strip()
        if not text or any(text.lower() in q for q in lowered):
            continue
        result.append(text)
        lowered.append(text.lower())
    return result


def number_hits(
    rows: list[ResearchHitRow], *, budget: int = RESEARCH_CHARS
) -> tuple[list[ResearchHitInput], dict[int, list[int]]]:
    """Number stored hits for the draft stage: deduped by source (a hit found for two tasks
    is one entry), in task then rank order, until the text budget is spent. Mail hits with a
    full body pass it as the snippet. Returns the inputs and each number's stored hit ids."""
    inputs: list[ResearchHitInput] = []
    ids: dict[int, list[int]] = {}
    by_key: dict[tuple[str, str], int] = {}
    spent = 0
    for row in rows:
        key = (row.source_type, row.source_id)
        if key in by_key:
            ids[by_key[key]].append(row.id)
            continue
        text = row.body_text or row.snippet
        cost = len(text) + len(row.title) + len(row.author) + len(row.web_url) + 40
        if spent + cost > budget:
            if inputs:
                continue  # a shorter hit later may still fit
            text = text[: max(0, budget - cost + len(text))]
            cost = budget
        spent += cost
        number = len(inputs) + 1
        by_key[key] = number
        ids[number] = [row.id]
        inputs.append(
            ResearchHitInput(
                number=number,
                source_type=row.source_type,
                title=row.title,
                snippet=text,
                author=row.author,
                date=row.hit_date,
                web_url=row.web_url,
            )
        )
    return inputs, ids


def _final(exc: GraphError) -> bool:
    """A Graph error that repeating the request will not fix."""
    return 400 <= exc.status < 500 and exc.status != 429


def _describe(exc: GraphError) -> str:
    return f"HTTP {exc.status}" + (f" {exc.code}" if exc.code else "")


class DraftProcessor:
    def __init__(
        self,
        store: Store,
        llm: LLMClient,
        *,
        outlook: GraphDrafts | None,
        category: str = "AI draft",
        style_examples: int = 4,
        push_limit: int | None = None,
        research: bool = False,
    ) -> None:
        self._store = store
        # Phase 4: wait for research before drafting, and pass the hits to the model.
        self._research = research
        self._llm = llm
        self._outlook = outlook
        self._category = category
        self._style_count = style_examples
        # At most this many Outlook writes per run (e.g. 1 to check the first draft); a resumed
        # write counts too. None: no limit. Refreshes of drafts already in Outlook don't count.
        self._push_limit = push_limit
        self._model_ok: bool | None = None
        self._styles: list[str] | None = None

    def run(self, *, retry_errors: bool = False, writes: bool = True) -> DraftRunResult:
        """One pass. With `writes=False` (`assistant pause`) it works as with Outlook writes
        off: drafts are made locally and wait, and drafts already in Outlook are not
        refreshed; all of it goes out on the first run after `assistant resume`."""
        outlook = self._outlook
        if not writes:
            self._outlook = None
        try:
            return self._run(retry_errors=retry_errors)
        finally:
            self._outlook = outlook

    def _run(self, *, retry_errors: bool) -> DraftRunResult:
        result = DraftRunResult()
        self._model_ok = None
        self._styles = None
        if retry_errors:
            result.requeued += self._store.requeue_draft_errors()
        try:
            for draft in self._store.drafts_to_refresh():
                if not self._refresh(draft, result):
                    break
            if not result.paused:
                for conversation_id in self._store.draft_queue():
                    if not self._create(conversation_id, result):
                        break
            if self._outlook is not None:
                for attempts, draft in enumerate(self._store.drafts_to_push()):
                    if self._push_limit is not None and attempts >= self._push_limit:
                        break
                    self._push(self._outlook, draft, result)
        except httpx.TransportError as exc:
            result.graph_error = f"{type(exc).__name__}"
            log.warning("drafts: Graph unreachable (%s); drafts resume next cycle", exc)
        return result

    # -- model -------------------------------------------------------------------------------

    def _model_ready(self, result: DraftRunResult) -> bool:
        """Check /health once per run, and only when there is model work."""
        if self._model_ok is None:
            try:
                self._llm.ensure_healthy()
                self._model_ok = True
            except LLMUnavailable as exc:
                log.warning("drafts paused: %s", exc)
                self._model_ok = False
        if not self._model_ok:
            result.paused = True
        return self._model_ok

    def _style_examples(self) -> list[str]:
        if self._styles is None:
            self._styles = [
                text if len(text) <= STYLE_EXAMPLE_CHARS else text[:STYLE_EXAMPLE_CHARS] + " [...]"
                for text in self._store.style_examples(self._style_count)
            ]
        return self._styles

    def _hits(
        self, tasks: list[TaskRow], research: bool | None = None
    ) -> tuple[list[ResearchHitInput], dict[int, list[int]]]:
        """The numbered hits for these tasks, and each number's stored hit ids."""
        if not (self._research if research is None else research):
            return [], {}
        return number_hits(self._store.research_hits([t.id for t in tasks[:MAX_TASKS]]))

    def _waiting_for_research(self, conversation_id: str) -> bool:
        return self._research and self._store.research_pending(conversation_id)

    def generate(
        self, conversation_id: str, tasks: list[TaskRow], *, research: bool, ref_id: str
    ) -> tuple[LLMResult[DraftOutput], list[str], int]:
        """Draft without storing anything, with or without the stored research hits (for
        `eval research`). Returns the result, the open questions and how many hits it got.
        Raises LLMUnavailable or LLMCallFailed."""
        out, questions, _ = self._generate(conversation_id, tasks, ref_id, research=research)
        hits, _ = self._hits(tasks, research)
        return out, questions, len(hits)

    def _generate(
        self,
        conversation_id: str,
        tasks: list[TaskRow],
        ref_id: str,
        *,
        research: bool | None = None,
    ) -> tuple[LLMResult[DraftOutput], list[str], list[int]]:
        """Run the draft stage. Returns the result, the open questions and the ids of the
        research hits it cited. Raises LLMUnavailable or LLMCallFailed."""
        hits, by_number = self._hits(tasks, research)
        payload = DraftInput(
            tasks=[task_input(t) for t in tasks[:MAX_TASKS]],
            thread=[
                message_input(m)
                for m in self._store.conversation_tail(conversation_id, THREAD_CONTEXT)
            ],
            research_hits=hits,
            style_examples=self._style_examples(),
        )
        out = self._llm.run(DRAFT, payload, ref_id=ref_id)
        used = [hid for n in dict.fromkeys(out.output.sources_used) for hid in by_number.get(n, [])]
        return out, enforce_placeholders(out.output.body, list(out.output.open_questions)), used

    # -- new drafts --------------------------------------------------------------------------

    def _create(self, conversation_id: str, result: DraftRunResult) -> bool:
        """Draft one conversation. Returns False to stop model work (llama-server down)."""
        tasks = self._store.draftable_tasks(conversation_id)
        target = self._store.reply_target(conversation_id)
        if not tasks or target is None or self._waiting_for_research(conversation_id):
            return True
        if not self._model_ready(result):
            return False
        try:
            out, questions, used = self._generate(
                conversation_id, tasks, f"draft:{conversation_id}"
            )
        except LLMUnavailable as exc:
            log.warning("drafts paused mid-batch: %s", exc)
            result.paused = True
            return False
        except LLMCallFailed as exc:
            self._store.create_failed_draft(
                conversation_id=conversation_id,
                task_ids=[t.id for t in tasks],
                note=f"model output invalid: {exc.reason}",
            )
            result.errors += 1
            log.warning("draft error for conversation %s: %s", conversation_id, exc.reason)
            return True
        based_on = self._store.newest_inbound(conversation_id) or target
        draft_id = self._store.create_draft(
            conversation_id=conversation_id,
            task_ids=[t.id for t in tasks],
            body_text=out.output.body,
            open_questions=questions,
            model=out.model,
            prompt=out.prompt_version,
            reply_to_message_id=target.id,
            based_on_message_id=based_on.id,
            status="creating" if self._outlook is not None else "created",
        )
        if draft_id is None:
            log.info("conversation %s was drafted elsewhere; result discarded", conversation_id)
            return True
        self._store.mark_hits_used(used)
        result.created += 1
        result.fresh.add(draft_id)
        log.info("draft %d created for conversation %s", draft_id, conversation_id)
        return True

    # -- refresh -----------------------------------------------------------------------------

    def _cover_tasks(self, draft: Draft) -> list[TaskRow]:
        assert draft.conversation_id is not None  # noqa: S101 - drafts_to_refresh filters
        tasks: dict[int, TaskRow] = {}
        for task_id in draft.task_ids:
            task = self._store.get_task(task_id)
            if task is not None and task.status in ACTIVE_TASK_STATUSES:
                tasks[task.id] = task
        for task in self._store.draftable_tasks(draft.conversation_id):
            tasks.setdefault(task.id, task)
        return [tasks[k] for k in sorted(tasks)]

    def _writable(self, outlook: GraphDrafts, draft: Draft, result: DraftRunResult) -> bool:
        """Whether the Outlook draft may be overwritten: still ours, unedited and unsent."""
        assert draft.graph_draft_id is not None  # noqa: S101 - callers check
        state = outlook.get_draft(draft.graph_draft_id)
        if state is None:
            if self._store.abandon_draft(draft.id, "deleted in Outlook"):
                result.abandoned += 1
                log.info("draft %d was deleted in Outlook; marked abandoned", draft.id)
            return False
        if not state.is_draft:
            return False  # sent: Phase 2 marks it when the reply arrives in Sent Items
        if state.change_key != draft.change_key:
            if self._store.flag_edited(draft.id):
                result.edited += 1
                log.info("draft %d was edited in Outlook; it will not be updated", draft.id)
            return False
        return True

    def _refresh(self, draft: Draft, result: DraftRunResult) -> bool:
        """Rewrite one live draft. Returns False to stop model work (llama-server down)."""
        assert draft.conversation_id is not None  # noqa: S101 - drafts_to_refresh filters
        outlook = self._outlook
        if draft.in_outlook and outlook is None:
            return True  # Outlook writes are off; it is refreshed once they are back on
        tasks = self._cover_tasks(draft)
        if not tasks or self._waiting_for_research(draft.conversation_id):
            return True
        try:
            if (
                outlook is not None
                and draft.in_outlook
                and not self._writable(outlook, draft, result)
            ):
                return True
            if not self._model_ready(result):
                return False
            self._store.mark_stale(draft.id)
            try:
                out, questions, used = self._generate(
                    draft.conversation_id, tasks, f"draft-{draft.id}"
                )
            except LLMUnavailable as exc:
                log.warning("drafts paused mid-batch: %s", exc)
                result.paused = True
                return False
            except LLMCallFailed as exc:
                self._store.refresh_failed(draft.id, f"model output invalid: {exc.reason}")
                result.errors += 1
                log.warning("draft %d refresh error: %s", draft.id, exc.reason)
                return True
            # Checked again just before writing: the model call takes seconds, and your edits
            # in that time must not be overwritten.
            if (
                outlook is not None
                and draft.in_outlook
                and not self._writable(outlook, draft, result)
            ):
                return True
            if not self._store.save_draft_text(
                draft.id,
                body_text=out.output.body,
                open_questions=questions,
                model=out.model,
                prompt=out.prompt_version,
            ):
                return True
            change_key: str | None = None
            if outlook is not None and draft.graph_draft_id is not None:
                change_key = outlook.update_body(
                    draft.graph_draft_id,
                    compose_body(out.output.body, draft.quoted_html or ""),
                    [self._category],
                )
        except GraphError as exc:
            if exc.status == 404:
                if self._store.abandon_draft(draft.id, "deleted in Outlook"):
                    result.abandoned += 1
            elif _final(exc):
                self._store.refresh_failed(draft.id, f"Outlook update failed: {_describe(exc)}")
                result.errors += 1
            else:
                log.warning("draft %d refresh: Graph %s; retried next cycle", draft.id, exc)
            return True
        based_on = self._store.newest_inbound(draft.conversation_id)
        self._store.commit_refresh(
            draft.id,
            based_on_message_id=(
                based_on.id
                if based_on is not None
                else draft.based_on_message_id or draft.reply_to_message_id
            ),
            task_ids=[t.id for t in tasks],
            change_key=change_key,
        )
        self._store.mark_hits_used(used)
        result.refreshed += 1
        log.info("draft %d refreshed", draft.id)
        return True

    # -- Outlook -----------------------------------------------------------------------------

    def _push(self, outlook: GraphDrafts, draft: Draft, result: DraftRunResult) -> None:
        """Write one draft to Outlook: create (or adopt) it, then PATCH our text in."""
        step = ["creating the reply draft"]  # what failed, for the note on the draft
        try:
            if draft.graph_draft_id is None and draft.status != "creating":
                if not self._store.begin_push(draft.id):
                    return
                result.fresh.add(draft.id)
            if draft.graph_draft_id is None:
                found = self._attach(outlook, draft, result, step)
                if found is None:
                    return
                current = self._store.get_draft(draft.id)
                if current is None or current.graph_draft_id is None:
                    return
                draft = current
            assert draft.graph_draft_id is not None  # noqa: S101 - attached above
            step[0] = "writing the draft text"
            change_key = outlook.update_body(
                draft.graph_draft_id,
                compose_body(draft.body_text, draft.quoted_html or ""),
                [self._category],
            )
            if self._store.finish_push(draft.id, change_key):
                result.pushed += 1
                log.info("draft %d written to Outlook", draft.id)
        except GraphError as exc:
            if exc.status == 404 and draft.graph_draft_id is not None:
                if self._store.abandon_draft(draft.id, "deleted in Outlook"):
                    result.abandoned += 1
            elif _final(exc):
                self._store.fail_draft(draft.id, f"Outlook: {step[0]} failed: {_describe(exc)}")
                result.errors += 1
                log.warning("draft %d failed in Outlook: %s", draft.id, _describe(exc))
            else:
                log.warning("draft %d: Graph %s; retried next cycle", draft.id, exc)

    def _attach(
        self, outlook: GraphDrafts, draft: Draft, result: DraftRunResult, step: list[str]
    ) -> OutlookDraft | None:
        """Give a `creating` draft its Outlook draft: adopt the one a crashed run created, or
        create it. Records the id at once. Returns None if nothing was recorded."""
        assert draft.conversation_id is not None  # noqa: S101 - drafts_to_push filters
        got: OutlookDraft | None = None
        if draft.id not in result.fresh:  # a POST may have happened in an earlier run
            step[0] = "looking for a draft from an interrupted run"
            since = datetime.fromisoformat(draft.updated_at or draft.created_at) - ADOPTION_SKEW
            found = outlook.find_tagged_drafts(draft.conversation_id, self._category, since)
            known = self._store.known_graph_draft_ids(f.id for f in found)
            for orphan in found:
                if orphan.id not in known and (got := outlook.read_draft(orphan.id)):
                    result.adopted += 1
                    log.info("draft %d: adopted Outlook draft from an interrupted run", draft.id)
                    break
        if got is None:
            if draft.reply_to_message_id is None:
                self._store.fail_draft(draft.id, "no message to reply to")
                result.errors += 1
                return None
            step[0] = "creating the reply draft"
            got = outlook.create_reply_all(draft.reply_to_message_id, self._category)
        if not self._store.record_graph_draft(
            draft.id, graph_draft_id=got.id, quoted_html=got.body_html, change_key=got.change_key
        ):
            log.warning("draft %d changed while it was written to Outlook", draft.id)
            return None
        return got
