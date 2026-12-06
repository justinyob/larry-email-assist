"""Triage labels: storage and candidate selection for `assistant eval label`.

Labels live in `data/evalset/triage_labels.jsonl`, outside git. The file is append-only; the
last line for a message wins, so relabelling is just labelling again.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from assistant.db.store import MessageRow, Store
from assistant.llm.schemas import Category

LABELS_FILE = "triage_labels.jsonl"
CATEGORIES: tuple[Category, ...] = ("needs_reply", "action_for_me", "fyi", "automated", "meeting")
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
