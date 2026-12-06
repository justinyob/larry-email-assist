"""Draft ratings for `assistant eval rate` (docs/PLAN.md, eval section: draft quality).

Ratings live in `data/evalset/draft_ratings.jsonl`, outside git, append-only; the last line for
a key wins. A rating is for one version of a draft's text: the key is the draft id and a hash
of the text, so a refreshed draft can be rated again. Ratings keep ids, the model, the prompt
and the score, never the draft text.

Rating is blind: the model name is stored with the score but not shown while you rate.
"""

from __future__ import annotations

import hashlib
import random
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from assistant.db.store import Draft, Store
from assistant.evals.label import render_message

RATINGS_FILE = "draft_ratings.jsonl"
SCORES = (1, 2, 3, 4, 5)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class DraftRating(BaseModel):
    draft_id: int
    text_sha256: str
    task_ids: list[int] = Field(default_factory=list)
    model: str
    prompt: str | None = None
    score: int = Field(ge=1, le=5)
    rated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    @property
    def key(self) -> str:
        return rating_key(self.draft_id, self.text_sha256)


def rating_key(draft_id: int, text_sha256: str) -> str:
    return f"{draft_id}:{text_sha256}"


def ratings_path(evalset_dir: Path) -> Path:
    return evalset_dir / RATINGS_FILE


def load_ratings(path: Path) -> dict[str, DraftRating]:
    ratings: dict[str, DraftRating] = {}
    if not path.is_file():
        return ratings
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rating = DraftRating.model_validate_json(line)
            ratings[rating.key] = rating
    return ratings


def append_rating(path: Path, rating: DraftRating) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(rating.model_dump_json() + "\n")


def rating_for(draft: Draft, score: int) -> DraftRating:
    return DraftRating(
        draft_id=draft.id,
        text_sha256=text_hash(draft.body_text),
        task_ids=list(draft.task_ids),
        model=draft.model,
        prompt=draft.prompt,
        score=score,
    )


def rating_candidates(
    store: Store, rated: set[str], count: int, *, seed: int | None = None
) -> list[Draft]:
    """A random sample of draft texts not rated yet."""
    pending = [
        d
        for d in store.drafts_for_rating()
        if rating_key(d.id, text_hash(d.body_text)) not in rated
    ]
    random.Random(seed).shuffle(pending)  # noqa: S311 - sampling, not security
    return pending[:count]


def render_draft_case(store: Store, draft: Draft) -> str:
    """Tasks, thread and draft text, as shown to you on the work machine. No model name."""
    lines: list[str] = []
    for task_id in draft.task_ids:
        task = store.get_task(task_id)
        if task is None:
            continue
        lines.append(f"TASK #{task.id}: {task.title}  ({task.kind})")
        if task.question_text:
            lines.append(f"  Question: {task.question_text}")
        if task.detail:
            lines.append(f"  Detail:   {task.detail}")
    lines += ["", "THREAD (last 3 messages) " + "-" * 53]
    if draft.conversation_id is not None:
        for message in store.conversation_tail(draft.conversation_id, 3):
            lines += [render_message(message), "-" * 78]
    lines += ["", "DRAFT " + "-" * 72, draft.body_text, ""]
    if draft.open_questions:
        lines.append("Open questions:")
        lines += [f"  - {q}" for q in draft.open_questions]
    return "\n".join(lines)
