"""Triage, resolve and draft metrics and targets (docs/PLAN.md, eval section).

Recall and precision treat needs_reply and action_for_me as one positive class: confusing the
two still puts the message on your list, which is what the recall target protects.
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

POSITIVE = frozenset({"needs_reply", "action_for_me"})

TARGET_RECALL = 0.95
TARGET_PRECISION = 0.80
TARGET_SCHEMA_VALID = 1.0
TARGET_MEDIAN_S = 10.0
TARGET_RESOLVE_ACCURACY = 0.90
TARGET_DRAFT_GOOD_SHARE = 0.60  # share of drafts you rate 4 or 5 out of 5
GOOD_DRAFT_SCORE = 4


@dataclass(frozen=True, slots=True)
class EvalCase:
    message_id: str
    label: str
    predicted: str | None  # None when the model returned no valid output
    source: str  # "model", "prefilter:<rule>" or "failed"
    latency_ms: int | None = None
    attempts: int | None = None
    blind: bool = True  # labelled without seeing a prediction


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    value: float | None
    target: float
    higher_is_better: bool = True

    @property
    def passed(self) -> bool:
        if self.value is None:
            return False
        return self.value >= self.target if self.higher_is_better else self.value <= self.target


@dataclass(frozen=True, slots=True)
class TriageMetrics:
    cases: int
    positives: int
    recall: float | None
    precision: float | None
    model_cases: int
    schema_valid: float | None
    first_attempt_valid: float | None
    median_latency_s: float | None
    confusion: dict[str, Counter[str]] = field(default_factory=dict)

    def checks(self) -> list[Check]:
        return [
            Check("recall (needs_reply + action_for_me)", self.recall, TARGET_RECALL),
            Check("precision (same classes)", self.precision, TARGET_PRECISION),
            Check("schema-valid output", self.schema_valid, TARGET_SCHEMA_VALID),
            Check(
                "median triage seconds per model call",
                self.median_latency_s,
                TARGET_MEDIAN_S,
                higher_is_better=False,
            ),
        ]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks())


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def triage_metrics(cases: Sequence[EvalCase]) -> TriageMetrics:
    true_pos = sum(1 for c in cases if c.label in POSITIVE and c.predicted in POSITIVE)
    positives = sum(1 for c in cases if c.label in POSITIVE)
    predicted_pos = sum(1 for c in cases if c.predicted in POSITIVE)
    model = [c for c in cases if c.source in ("model", "failed")]
    valid = [c for c in model if c.source == "model"]
    first = [c for c in valid if c.attempts == 1]
    latencies = [c.latency_ms / 1000 for c in valid if c.latency_ms is not None]
    confusion: dict[str, Counter[str]] = {}
    for c in cases:
        confusion.setdefault(c.label, Counter())[c.predicted or "(invalid)"] += 1
    return TriageMetrics(
        cases=len(cases),
        positives=positives,
        recall=_ratio(true_pos, positives),
        precision=_ratio(true_pos, predicted_pos),
        model_cases=len(model),
        schema_valid=_ratio(len(valid), len(model)) if model else 1.0,
        first_attempt_valid=_ratio(len(first), len(model)) if model else 1.0,
        median_latency_s=statistics.median(latencies) if latencies else None,
        confusion=confusion,
    )


def misses(cases: Sequence[EvalCase]) -> list[EvalCase]:
    """Labelled actionable messages that did not come out actionable."""
    return [c for c in cases if c.label in POSITIVE and c.predicted not in POSITIVE]


# -- resolve -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolveCase:
    key: str
    message_id: str
    task_id: int
    label: str
    predicted: str | None  # None when the model returned no valid output
    source: str  # "model" or "failed"
    latency_ms: int | None = None
    attempts: int | None = None
    blind: bool = True
    from_reopen: bool = False


@dataclass(frozen=True, slots=True)
class ResolveMetrics:
    cases: int
    accuracy: float | None
    schema_valid: float | None
    first_attempt_valid: float | None
    median_latency_s: float | None
    # A task closed although something was still owed: the costly error (a missed request).
    wrong_closures: int
    # A task left open although the reply resolved it: costs one click.
    missed_closures: int
    confusion: dict[str, Counter[str]] = field(default_factory=dict)

    def checks(self) -> list[Check]:
        return [
            Check("verdict accuracy", self.accuracy, TARGET_RESOLVE_ACCURACY),
            Check("schema-valid output", self.schema_valid, TARGET_SCHEMA_VALID),
            Check(
                "median resolve seconds per model call",
                self.median_latency_s,
                TARGET_MEDIAN_S,
                higher_is_better=False,
            ),
        ]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks())


def resolve_metrics(cases: Sequence[ResolveCase]) -> ResolveMetrics:
    valid = [c for c in cases if c.source == "model"]
    first = [c for c in valid if c.attempts == 1]
    latencies = [c.latency_ms / 1000 for c in valid if c.latency_ms is not None]
    confusion: dict[str, Counter[str]] = {}
    for c in cases:
        confusion.setdefault(c.label, Counter())[c.predicted or "(invalid)"] += 1
    return ResolveMetrics(
        cases=len(cases),
        accuracy=_ratio(sum(1 for c in cases if c.predicted == c.label), len(cases)),
        schema_valid=_ratio(len(valid), len(cases)),
        first_attempt_valid=_ratio(len(first), len(cases)),
        median_latency_s=statistics.median(latencies) if latencies else None,
        wrong_closures=sum(1 for c in cases if c.predicted == "yes" and c.label != "yes"),
        missed_closures=sum(1 for c in cases if c.label == "yes" and c.predicted != "yes"),
        confusion=confusion,
    )


# -- drafts ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DraftGroup:
    name: str  # model, or model + prompt
    ratings: int
    good: int

    @property
    def good_share(self) -> float | None:
        return _ratio(self.good, self.ratings)


@dataclass(frozen=True, slots=True)
class DraftMetrics:
    ratings: int
    good: int
    mean_score: float | None
    scores: Counter[int]
    groups: list[DraftGroup]

    @property
    def good_share(self) -> float | None:
        return _ratio(self.good, self.ratings)

    def checks(self) -> list[Check]:
        return [Check("drafts rated 4 or 5", self.good_share, TARGET_DRAFT_GOOD_SHARE)]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks())


def draft_metrics(rated: Sequence[tuple[int, str]]) -> DraftMetrics:
    """`rated` is (score, group) per rating; groups are model and prompt, compared after the
    fact (the rating itself is blind)."""
    groups: dict[str, list[int]] = {}
    for score, group in rated:
        groups.setdefault(group, []).append(score)
    scores = [score for score, _ in rated]
    return DraftMetrics(
        ratings=len(scores),
        good=sum(1 for s in scores if s >= GOOD_DRAFT_SCORE),
        mean_score=statistics.mean(scores) if scores else None,
        scores=Counter(scores),
        groups=[
            DraftGroup(name, len(v), sum(1 for s in v if s >= GOOD_DRAFT_SCORE))
            for name, v in sorted(groups.items())
        ],
    )
