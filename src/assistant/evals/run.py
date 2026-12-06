"""`assistant eval run`: triage recall and precision on your labelled messages.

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
from assistant.evals.label import TriageLabel
from assistant.evals.metrics import EvalCase, TriageMetrics, triage_metrics
from assistant.llm.client import LLMCallFailed, LLMClient
from assistant.llm.prompting import load_prompt
from assistant.llm.schemas import TRIAGE, TriageInput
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
