"""`assistant eval run`: triage recall and precision, or resolver verdict accuracy, on your labels.

Measures the pipeline as it runs for real: prefilter first, then the triage model, so a rule
that skips a real ask counts as a miss. Uses the client's normal retry, and reports both
schema-valid output after retry and first-attempt validity.

The terminal report carries only metrics and message ids, never mail content, so it is safe to
share. Per-message detail goes to `data/evals/`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from assistant.db.store import Store
from assistant.evals.label import ResolveLabel, TriageLabel
from assistant.evals.metrics import (
    EvalCase,
    ResolveCase,
    ResolveMetrics,
    TriageMetrics,
    resolve_metrics,
    triage_metrics,
)
from assistant.llm.client import LLMCallFailed, LLMClient
from assistant.llm.prompting import load_prompt
from assistant.llm.schemas import RESOLVE, TRIAGE, ResolveInput, TriageInput
from assistant.pipeline.extract import message_input
from assistant.pipeline.prefilter import Owner, prefilter


@dataclass(frozen=True, slots=True)
class EvalReport:
    model: str
    prompt_version: str
    metrics: TriageMetrics
    cases: list[EvalCase]
    not_found: int
    started_at: str


def run_triage_eval(
    store: Store,
    llm: LLMClient,
    owner: Owner,
    patterns: Sequence[re.Pattern[str]],
    labels: Sequence[TriageLabel],
    *,
    progress: Callable[[int, int], None] | None = None,
) -> EvalReport:
    started = datetime.now(UTC).isoformat(timespec="seconds")
    cases: list[EvalCase] = []
    not_found = 0
    model = "unknown"
    llm.ensure_healthy()
    for n, label in enumerate(labels, start=1):
        if progress is not None:
            progress(n, len(labels))
        blind = label.shown_prediction is None
        row = store.get_message(label.message_id)
        if row is None or row.direction != "in":
            not_found += 1
            continue
        decision = prefilter(row, owner, patterns)
        if decision is not None:
            source = f"prefilter:{decision.rule}"
            cases.append(
                EvalCase(label.message_id, label.category, decision.category, source, blind=blind)
            )
            continue
        try:
            result = llm.run(TRIAGE, TriageInput(message=message_input(row)), ref_id="eval")
        except LLMCallFailed:
            cases.append(EvalCase(label.message_id, label.category, None, "failed", blind=blind))
            continue
        model = result.model
        cases.append(
            EvalCase(
                label.message_id,
                label.category,
                result.output.category,
                "model",
                latency_ms=result.latency_ms,
                attempts=result.attempts,
                blind=blind,
            )
        )
    return EvalReport(
        model=model,
        prompt_version=load_prompt("triage").id,
        metrics=triage_metrics(cases),
        cases=cases,
        not_found=not_found,
        started_at=started,
    )


def write_report(report: EvalReport, evals_dir: Path) -> Path:
    evals_dir.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.replace(":", "").replace("-", "").replace("+0000", "Z")
    path = evals_dir / f"triage-{stamp}.json"
    m = report.metrics
    payload = {
        "stage": "triage",
        "model": report.model,
        "prompt_version": report.prompt_version,
        "started_at": report.started_at,
        "not_found": report.not_found,
        "metrics": {
            "cases": m.cases,
            "positives": m.positives,
            "recall": m.recall,
            "precision": m.precision,
            "model_cases": m.model_cases,
            "schema_valid": m.schema_valid,
            "first_attempt_valid": m.first_attempt_valid,
            "median_latency_s": m.median_latency_s,
            "confusion": {k: dict(v) for k, v in m.confusion.items()},
            "passed": m.passed,
        },
        "cases": [asdict(c) for c in report.cases],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


# -- resolve -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResolveEvalReport:
    model: str
    prompt_version: str
    metrics: ResolveMetrics
    cases: list[ResolveCase]
    not_found: int
    started_at: str


def run_resolve_eval(
    store: Store,
    llm: LLMClient,
    labels: Sequence[ResolveLabel],
    *,
    progress: Callable[[int, int], None] | None = None,
) -> ResolveEvalReport:
    """Judge every labelled (task, reply) pair with the current resolve prompt.

    The task comes from the label's snapshot; the reply and the request from the database. A
    label whose reply is no longer stored counts as not found.
    """
    started = datetime.now(UTC).isoformat(timespec="seconds")
    cases: list[ResolveCase] = []
    not_found = 0
    model = "unknown"
    llm.ensure_healthy()
    for n, label in enumerate(labels, start=1):
        if progress is not None:
            progress(n, len(labels))
        reply = store.get_message(label.message_id)
        if reply is None or reply.direction != "out":
            not_found += 1
            continue
        request = store.get_message(label.request_message_id) if label.request_message_id else None
        payload = ResolveInput(
            task=label.task,
            request=None if request is None else message_input(request),
            reply=message_input(reply),
        )
        base = {
            "key": label.key,
            "message_id": label.message_id,
            "task_id": label.task_id,
            "label": label.verdict,
            "blind": label.shown_prediction is None,
            "from_reopen": label.source == "reopen",
        }
        try:
            result = llm.run(RESOLVE, payload, ref_id="eval")
        except LLMCallFailed:
            cases.append(ResolveCase(**base, predicted=None, source="failed"))
            continue
        model = result.model
        cases.append(
            ResolveCase(
                **base,
                predicted=result.output.resolved,
                source="model",
                latency_ms=result.latency_ms,
                attempts=result.attempts,
            )
        )
    return ResolveEvalReport(
        model=model,
        prompt_version=load_prompt("resolve").id,
        metrics=resolve_metrics(cases),
        cases=cases,
        not_found=not_found,
        started_at=started,
    )


def write_resolve_report(report: ResolveEvalReport, evals_dir: Path) -> Path:
    evals_dir.mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.replace(":", "").replace("-", "").replace("+0000", "Z")
    path = evals_dir / f"resolve-{stamp}.json"
    m = report.metrics
    payload = {
        "stage": "resolve",
        "model": report.model,
        "prompt_version": report.prompt_version,
        "started_at": report.started_at,
        "not_found": report.not_found,
        "metrics": {
            "cases": m.cases,
            "accuracy": m.accuracy,
            "schema_valid": m.schema_valid,
            "first_attempt_valid": m.first_attempt_valid,
            "median_latency_s": m.median_latency_s,
            "wrong_closures": m.wrong_closures,
            "missed_closures": m.missed_closures,
            "confusion": {k: dict(v) for k, v in m.confusion.items()},
            "passed": m.passed,
        },
        "cases": [asdict(c) for c in report.cases],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path
