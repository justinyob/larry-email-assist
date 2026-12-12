"""Does research make drafts better? (docs/PLAN.md, Phase 4 Done-when: drafts with research score
higher on the eval set than drafts without, on the same threads.)

`assistant eval research --generate N` drafts up to N conversations that have research hits
twice, with and without the hits, everything else equal (tasks, thread, style examples), and
stores both texts in `data/evalset/research_pairs.jsonl`. Nothing goes to Outlook.

`assistant eval research` shows each unrated pair blind, as A and B in a random order, for a
1-5 score each; scores go to `research_ratings.jsonl` (ids and scores only). `--summary` prints
the comparison. Files under data/ stay out of git; the pair file holds draft text.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from assistant.db.store import Store
from assistant.evals.label import render_message

PAIRS_FILE = "research_pairs.jsonl"
RATINGS_FILE = "research_ratings.jsonl"
MIN_PAIRS = 10  # rated pairs needed before the comparison counts
GOOD = 4  # a score this high or higher is "good"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ResearchPair(BaseModel):
    pair_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    conversation_id: str
    task_ids: list[int]
    hits: int  # research hits passed to the "with" draft
    cited: int  # of those, cited in its sources_used
    with_text: str
    without_text: str
    with_questions: list[str] = Field(default_factory=list)
    without_questions: list[str] = Field(default_factory=list)
    model: str
    prompt: str | None = None
    created_at: str = Field(default_factory=_now)


class PairRating(BaseModel):
    pair_id: str
    score_with: int = Field(ge=1, le=5)
    score_without: int = Field(ge=1, le=5)
    with_shown_first: bool
    rated_at: str = Field(default_factory=_now)


def pairs_path(evalset_dir: Path) -> Path:
    return evalset_dir / PAIRS_FILE


def pair_ratings_path(evalset_dir: Path) -> Path:
    return evalset_dir / RATINGS_FILE


def _append(path: Path, model: BaseModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(model.model_dump_json() + "\n")


def append_pair(path: Path, pair: ResearchPair) -> None:
    _append(path, pair)


def append_pair_rating(path: Path, rating: PairRating) -> None:
    _append(path, rating)


def load_pairs(path: Path) -> list[ResearchPair]:
    if not path.is_file():
        return []
    return [
        ResearchPair.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_pair_ratings(path: Path) -> dict[str, PairRating]:
    """Last rating per pair wins."""
    ratings: dict[str, PairRating] = {}
    if not path.is_file():
        return ratings
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rating = PairRating.model_validate_json(line)
            ratings[rating.pair_id] = rating
    return ratings


def unrated_pairs(
    pairs: list[ResearchPair], rated: set[str], count: int, *, seed: int | None = None
) -> list[ResearchPair]:
    pending = [p for p in pairs if p.pair_id not in rated]
    random.Random(seed).shuffle(pending)  # noqa: S311 - sampling, not security
    return pending[:count]


def render_pair(store: Store, pair: ResearchPair, first: str, second: str) -> str:
    """Tasks, thread and the two drafts as A and B. No hits, model or which is which."""
    lines: list[str] = []
    for task_id in pair.task_ids:
        task = store.get_task(task_id)
        if task is None:
            continue
        lines.append(f"TASK #{task.id}: {task.title}  ({task.kind})")
        if task.question_text:
            lines.append(f"  Question: {task.question_text}")
    lines += ["", "THREAD (last 3 messages) " + "-" * 53]
    for message in store.conversation_tail(pair.conversation_id, 3):
        lines += [render_message(message), "-" * 78]
    lines += ["", "DRAFT A " + "-" * 70, first, "", "DRAFT B " + "-" * 70, second, ""]
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ResearchComparison:
    pairs: int
    mean_with: float | None
    mean_without: float | None
    good_with: float | None  # share rated 4 or 5
    good_without: float | None
    wins: int  # research scored higher
    ties: int
    losses: int

    @property
    def enough(self) -> bool:
        return self.pairs >= MIN_PAIRS

    @property
    def passed(self) -> bool:
        return (
            self.enough
            and self.mean_with is not None
            and self.mean_without is not None
            and self.mean_with > self.mean_without
        )


def compare(ratings: list[PairRating]) -> ResearchComparison:
    n = len(ratings)
    if n == 0:
        return ResearchComparison(0, None, None, None, None, 0, 0, 0)
    return ResearchComparison(
        pairs=n,
        mean_with=sum(r.score_with for r in ratings) / n,
        mean_without=sum(r.score_without for r in ratings) / n,
        good_with=sum(r.score_with >= GOOD for r in ratings) / n,
        good_without=sum(r.score_without >= GOOD for r in ratings) / n,
        wins=sum(r.score_with > r.score_without for r in ratings),
        ties=sum(r.score_with == r.score_without for r in ratings),
        losses=sum(r.score_with < r.score_without for r in ratings),
    )
