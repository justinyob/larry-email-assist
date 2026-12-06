"""Eval labels: storage and candidate selection for `assistant eval label`.

Triage labels live in `data/evalset/triage_labels.jsonl` and resolve labels in
`data/evalset/resolve_labels.jsonl`, outside git. Both files are append-only; the last line for
a key wins, so relabelling is just labelling again.

A resolve label keeps a copy of the task as it was when labelled, so the eval still runs after
the database is rebuilt or the extractor words tasks differently. `assistant reopen` adds a
resolve label for every automatic closure you undo.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from assistant.db.store import MessageRow, ResolutionRow, Store, TaskRow
from assistant.llm.schemas import Category, TaskInput, Verdict
from assistant.pipeline.extract import task_input

LABELS_FILE = "triage_labels.jsonl"
RESOLVE_LABELS_FILE = "resolve_labels.jsonl"
CATEGORIES: tuple[Category, ...] = ("needs_reply", "action_for_me", "fyi", "automated", "meeting")
VERDICTS: tuple[Verdict, ...] = ("yes", "partial", "no")
PREVIEW_CHARS = 3000


class TriageLabel(BaseModel):
    message_id: str
    category: Category
    expected_tasks: list[str] = Field(default_factory=list)
    # The prediction you were shown while labelling; None means you labelled blind. Labels made
    # before this field existed were blind.
    shown_prediction: Category | None = None
    labelled_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )


@dataclass(frozen=True, slots=True)
class StoredPrediction:
    """What the pipeline already decided for a message, read from SQLite (no model call)."""

    category: Category
    source: str  # "model" or "rule (<name>)"
    tasks: list[str]


def stored_prediction(store: Store, row: MessageRow) -> StoredPrediction | None:
    """The stored triage result, or None if the message has no usable one yet."""
    if row.triage_status not in ("done", "skipped") or row.triage_category not in CATEGORIES:
        return None
    info = json.loads(row.triage_json or "{}")
    source = f"rule ({info['prefilter']})" if "prefilter" in info else "model"
    return StoredPrediction(
        category=row.triage_category,  # type: ignore[arg-type]  # checked against CATEGORIES
        source=source,
        tasks=[t.title for t in store.tasks_for_message(row.id)],
    )


def labels_path(evalset_dir: Path) -> Path:
    return evalset_dir / LABELS_FILE


def load_labels(path: Path) -> dict[str, TriageLabel]:
    labels: dict[str, TriageLabel] = {}
    if not path.is_file():
        return labels
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            label = TriageLabel.model_validate_json(line)
            labels[label.message_id] = label
    return labels


def append_label(path: Path, label: TriageLabel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(label.model_dump_json() + "\n")


def candidates(
    store: Store, labelled: set[str], count: int, *, seed: int | None = None
) -> list[MessageRow]:
    """A random sample of inbound messages not yet labelled."""
    rows = store.conn.execute(
        "SELECT id FROM messages WHERE direction = 'in' ORDER BY received_at"
    ).fetchall()
    ids = [r["id"] for r in rows if r["id"] not in labelled]
    random.Random(seed).shuffle(ids)  # noqa: S311 - sampling, not security
    found = (store.get_message(i) for i in ids[:count])
    return [m for m in found if m is not None]


def render_message(row: MessageRow) -> str:
    """The message as shown to you in the terminal on the work machine."""

    def people(values: list) -> str:  # type: ignore[type-arg]
        return ", ".join(v.display() for v in values) or "-"

    body = row.text_for_model
    if len(body) > PREVIEW_CHARS:
        body = body[:PREVIEW_CHARS] + "\n[... truncated]"
    return "\n".join(
        [
            f"From:     {row.sender.display() if row.sender else '-'}",
            f"To:       {people(row.to)}",
            f"Cc:       {people(row.cc)}",
            f"Date:     {row.received_at:%Y-%m-%d %H:%M} UTC",
            f"Subject:  {row.subject or ''}",
            f"Kind:     {row.kind}",
            "",
            body,
        ]
    )


# -- resolve labels ----------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ResolveLabel(BaseModel):
    message_id: str  # the sent reply
    task_id: int  # local task id when labelled; informational, the snapshot is what is evaluated
    task: TaskInput  # the task as it was when labelled
    request_message_id: str | None = None  # the message the task came from
    verdict: Verdict
    # The verdict you were shown while labelling; None means you labelled blind.
    shown_prediction: Verdict | None = None
    source: Literal["label", "reopen"] = "label"
    labelled_at: str = Field(default_factory=_now_iso)

    @property
    def key(self) -> str:
        return resolve_key(self.message_id, self.task_id)


def resolve_key(message_id: str, task_id: int) -> str:
    return f"{message_id}#task-{task_id}"


def resolve_labels_path(evalset_dir: Path) -> Path:
    return evalset_dir / RESOLVE_LABELS_FILE


def load_resolve_labels(path: Path) -> dict[str, ResolveLabel]:
    labels: dict[str, ResolveLabel] = {}
    if not path.is_file():
        return labels
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            label = ResolveLabel.model_validate_json(line)
            labels[label.key] = label
    return labels


def append_resolve_label(path: Path, label: ResolveLabel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(label.model_dump_json() + "\n")


def resolve_label_for(
    task: TaskRow,
    message_id: str,
    verdict: Verdict,
    *,
    shown_prediction: Verdict | None,
    source: Literal["label", "reopen"] = "label",
) -> ResolveLabel:
    return ResolveLabel(
        message_id=message_id,
        task_id=task.id,
        task=task_input(task),
        request_message_id=task.source_message_id,
        verdict=verdict,
        shown_prediction=shown_prediction,
        source=source,
    )


@dataclass(frozen=True, slots=True)
class ResolveCandidate:
    """A (task, sent reply) pair the resolver already judged, for labelling."""

    resolution: ResolutionRow
    task: TaskRow
    reply: MessageRow
    request: MessageRow | None


def resolve_candidates(
    store: Store, labelled: set[str], count: int, *, seed: int | None = None
) -> list[ResolveCandidate]:
    """A random sample of judged pairs not yet labelled."""
    pending = [
        r for r in store.resolutions() if resolve_key(r.message_id, r.task_id) not in labelled
    ]
    random.Random(seed).shuffle(pending)  # noqa: S311 - sampling, not security
    found: list[ResolveCandidate] = []
    for resolution in pending:
        if len(found) >= count:
            break
        task = store.get_task(resolution.task_id)
        reply = store.get_message(resolution.message_id)
        if task is None or reply is None:
            continue
        found.append(
            ResolveCandidate(resolution, task, reply, store.get_message(task.source_message_id))
        )
    return found


def render_resolve_case(case: ResolveCandidate) -> str:
    """The task, its request and your reply, as shown to you on the work machine."""
    t = case.task
    lines = [
        f"TASK:     {t.title}  ({t.kind})",
        f"Detail:   {t.detail or '-'}",
        f"Question: {t.question_text or '-'}",
        f"Due:      {t.due_date or '-'}",
        "",
        "REQUEST " + "-" * 70,
        render_message(case.request) if case.request is not None else "(not stored)",
        "",
        "YOUR REPLY " + "-" * 67,
        render_message(case.reply),
    ]
    return "\n".join(lines)
