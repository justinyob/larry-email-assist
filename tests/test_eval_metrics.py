"""Triage metric arithmetic."""

from __future__ import annotations

import pytest

from assistant.evals.metrics import EvalCase, misses, triage_metrics


def case(label: str, predicted: str | None, source: str = "model", **kw: object) -> EvalCase:
    return EvalCase("m", label, predicted, source, **kw)  # type: ignore[arg-type]


def test_recall_and_precision_treat_both_actionable_classes_as_one() -> None:
    cases = [
        case("needs_reply", "action_for_me", latency_ms=1000, attempts=1),  # hit
        case("action_for_me", "action_for_me", latency_ms=3000, attempts=2),  # hit
        case("needs_reply", "fyi", latency_ms=2000, attempts=1),  # miss
        case("needs_reply", "fyi", source="prefilter:cc_only"),  # miss by rule
        case("fyi", "needs_reply", latency_ms=5000, attempts=1),  # false positive
        case("automated", "automated", source="prefilter:automated"),
    ]
    m = triage_metrics(cases)
    assert m.positives == 4
    assert m.recall == pytest.approx(0.5)
    assert m.precision == pytest.approx(2 / 3)
    assert m.model_cases == 4
    assert m.schema_valid == 1.0
    assert m.first_attempt_valid == pytest.approx(0.75)
    assert m.median_latency_s == pytest.approx(2.5)
    assert m.confusion["needs_reply"] == {"action_for_me": 1, "fyi": 2}
    assert len(misses(cases)) == 2
    assert not m.passed


def test_failed_model_calls_count_against_schema_validity_and_recall() -> None:
    m = triage_metrics(
        [
            case("needs_reply", "needs_reply", latency_ms=900, attempts=1),
            case("needs_reply", None, source="failed"),
        ]
    )
    assert m.schema_valid == 0.5
    assert m.recall == 0.5
    assert m.confusion["needs_reply"]["(invalid)"] == 1


def test_all_targets_met_passes() -> None:
    cases = [case("needs_reply", "needs_reply", latency_ms=1200, attempts=1)] * 20 + [
        case("fyi", "fyi", latency_ms=800, attempts=1)
    ] * 5
    m = triage_metrics(cases)
    assert (m.recall, m.precision, m.schema_valid) == (1.0, 1.0, 1.0)
    assert m.passed


def test_no_positive_labels_means_recall_unknown_and_fails() -> None:
    m = triage_metrics([case("fyi", "fyi", latency_ms=1, attempts=1)])
    assert m.recall is None and not m.passed
