"""`assistant llm-check`: schema-validity smoke test and throughput benchmark.

The check disables the client's retry (retries=0), so a first-attempt failure counts. Runs cycle
through each stage's five synthetic inputs at the stage's real temperature with a per-run seed,
so 20 runs exercise varied inputs instead of repeating one greedy decode.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass, field

from assistant.llm.client import BenchResult, LLMCallFailed, LLMClient
from assistant.llm.schemas import STAGE_SPECS, Stage
from assistant.llm.smoke import SMOKE_INPUTS, bench_prompt


@dataclass(slots=True)
class StageReport:
    stage: Stage
    runs: int = 0
    ok: int = 0
    latencies_ms: list[int] = field(default_factory=list)
    completion_tokens: list[int] = field(default_factory=list)
    failures: Counter[str] = field(default_factory=Counter)

    @property
    def failed(self) -> int:
        return self.runs - self.ok

    @property
    def median_latency_ms(self) -> int | None:
        return int(statistics.median(self.latencies_ms)) if self.latencies_ms else None

    @property
    def median_completion_tokens(self) -> int | None:
        return int(statistics.median(self.completion_tokens)) if self.completion_tokens else None


@dataclass(slots=True)
class CheckReport:
    model: str = "unknown"
    stages: list[StageReport] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(s.failed == 0 and s.runs > 0 for s in self.stages)


def run_llm_check(client: LLMClient, stages: list[Stage], runs: int) -> CheckReport:
    """Run each stage `runs` times. Raises LLMUnavailable if the server goes away."""
    report = CheckReport()
    for stage in stages:
        spec = STAGE_SPECS[stage]
        inputs = SMOKE_INPUTS[stage]
        stage_report = StageReport(stage=stage)
        report.stages.append(stage_report)
        for i in range(runs):
            stage_report.runs += 1
            try:
                result = client.run(
                    spec,
                    inputs[i % len(inputs)],
                    ref_id=f"llm-check:{stage}:{i}",
                    retries=0,
                    seed=i,
                )
            except LLMCallFailed as exc:
                stage_report.failures[exc.reason] += 1
                continue
            stage_report.ok += 1
            report.model = result.model
            stage_report.latencies_ms.append(result.latency_ms)
            if result.completion_tokens is not None:
                stage_report.completion_tokens.append(result.completion_tokens)
    return report


@dataclass(frozen=True, slots=True)
class BenchReport:
    model: str
    target_prompt_tokens: int
    runs: list[BenchResult]

    def _median(self, values: list[float | int | None]) -> float | None:
        present = [float(v) for v in values if v is not None]
        return statistics.median(present) if present else None

    @property
    def prompt_tokens(self) -> float | None:
        return self._median([r.timings.prompt_n for r in self.runs])

    @property
    def prompt_tps(self) -> float | None:
        return self._median([r.timings.prompt_per_second for r in self.runs])

    @property
    def generated_tokens(self) -> float | None:
        return self._median([r.timings.predicted_n for r in self.runs])

    @property
    def generation_tps(self) -> float | None:
        return self._median([r.timings.predicted_per_second for r in self.runs])


def size_bench_prompt(client: LLMClient, target_tokens: int) -> str:
    """Grow the synthetic prompt until /tokenize reports at least `target_tokens`."""
    per_paragraph = max(
        1, client.tokenize_count(bench_prompt(2)) - client.tokenize_count(bench_prompt(1))
    )
    paragraphs = max(1, target_tokens // per_paragraph)
    text = bench_prompt(paragraphs)
    while client.tokenize_count(text) < target_tokens:
        paragraphs += 1
        text = bench_prompt(paragraphs)
    return text


def run_bench(
    client: LLMClient, *, target_tokens: int = 2000, runs: int = 3, max_tokens: int = 256
) -> BenchReport:
    prompt = size_bench_prompt(client, target_tokens)
    results = [
        client.bench(prompt, max_tokens=max_tokens, ref_id=f"bench:{i}") for i in range(runs)
    ]
    return BenchReport(model=results[-1].model, target_prompt_tokens=target_tokens, runs=results)
