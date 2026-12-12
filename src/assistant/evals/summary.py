"""Counts-only summary of health and evaluation (docs/PLAN.md, Phase 5a).

One model feeds the review page's Health and Eval pages and `/api/summary`, so all three show
the same numbers. It carries counts, ids, statuses, timestamps, stage names, model file names,
prompt versions and the LLM client's own error text (error types and field locations): never a
subject, body, address, task title, note or draft text. That is what lets Claude Code read
`/api/summary` on the work machine.

Sources:
- the database: queues, statuses, sent-draft overlap, dismissals, reopens, model calls;
- `data/evals/*.json` from `assistant eval run`: the latest metrics per stage (only the
  metrics block is read);
- `data/evalset/draft_ratings.jsonl` and `research_ratings.jsonl`: ratings from `eval rate`,
  `eval research` and the page alike.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from assistant.db.store import Store
from assistant.evals.metrics import (
    GOOD_DRAFT_SCORE,
    TARGET_DRAFT_GOOD_SHARE,
    TARGET_MEDIAN_S,
    TARGET_PRECISION,
    TARGET_RECALL,
    TARGET_RESOLVE_ACCURACY,
    TARGET_SCHEMA_VALID,
    draft_metrics,
)
from assistant.evals.rate import load_ratings, ratings_path
from assistant.evals.research import (
    MIN_PAIRS,
    compare,
    load_pair_ratings,
    load_pairs,
    pair_ratings_path,
    pairs_path,
)
from assistant.retention import last_purge

TARGET_EXTRACT_FOUND = 0.85
PRODUCTION_DAYS = 7  # window for schema validity and latency from live model calls
ERROR_HOURS = 24

# Sent-draft buckets by the share of the draft's words that survived in the reply.
AS_IS = 0.9
LIGHT = 0.5
Bucket = Literal["sent as is", "lightly edited", "rewritten", "not used"]
BUCKETS: tuple[Bucket, ...] = ("sent as is", "lightly edited", "rewritten", "not used")

# Model-call errors that mean the server was unreachable, not that its output was invalid.
_UNAVAILABLE_PREFIXES = ("transport error", "HTTP ")
# Model calls made by `eval run`, `eval research --generate`, `llm-check` and its benchmark.
_NOT_PRODUCTION = ("eval", "llm-check:", "bench:")


def week_of(timestamp: str) -> str:
    """ISO week of an ISO timestamp, such as 2026-W50."""
    year, week, _ = datetime.fromisoformat(timestamp).isocalendar()
    return f"{year}-W{week:02d}"


def bucket(status: str, overlap: float) -> Bucket:
    if status != "sent":
        return "not used"
    if overlap >= AS_IS:
        return "sent as is"
    if overlap >= LIGHT:
        return "lightly edited"
    return "rewritten"


def _group(model: str | None, prompt: str | None) -> str:
    return f"{model or 'unknown'}  {prompt or '-'}"


# -- models ----------------------------------------------------------------------------------


class Target(BaseModel):
    stage: str
    metric: str
    target: str  # e.g. ">= 0.95"
    value: float | None
    cases: int
    passed: bool | None  # None: not measured yet
    source: str  # where the value comes from (eval run date, model and prompt; or live calls)


class SyncInfo(BaseModel):
    folder: str
    last_sync_at: str | None


class ErrorCount(BaseModel):
    stage: str
    error: str
    count: int


class Health(BaseModel):
    llm_server_ok: bool
    writes_paused_since: str | None  # `assistant pause` (Phase 5c); None when writes are on
    retention_days: int | None  # None: not known to this caller; 0: keep everything
    last_purge_at: str | None
    last_purge: dict[str, int]  # counts of the last purge: messages, drafts, research_hits
    llm_server_url: str
    sync: list[SyncInfo]
    queues: dict[str, int]  # work waiting per pipeline stage
    triage: dict[str, int]
    resolve: dict[str, int]
    research: dict[str, int]
    tasks: dict[str, int]
    drafts: dict[str, int]
    todo: dict[str, int]  # tasks by To Do mirror state (Phase 5b); empty while sync is off
    todo_lists: list[SyncInfo]  # the To Do list(s) used, by id, with the last read
    errors_24h: list[ErrorCount]
    failed_calls_24h: int


class GroupRow(BaseModel):
    """One row of a by-week or by-model-and-prompt table."""

    key: str
    counts: dict[str, int] = Field(default_factory=dict)
    value: float | None = None  # the row's headline share or mean


class DraftQuality(BaseModel):
    ratings: int
    good_share: float | None
    mean_score: float | None
    scores: dict[str, int]
    by_week: list[GroupRow]
    by_model: list[GroupRow]


class SentDrafts(BaseModel):
    total: int
    buckets: dict[str, int]
    by_week: list[GroupRow]
    by_model: list[GroupRow]


class ResearchSummary(BaseModel):
    pairs_generated: int
    pairs_rated: int
    pairs_unrated: int
    mean_with: float | None
    mean_without: float | None
    good_with: float | None
    good_without: float | None
    wins: int
    ties: int
    losses: int
    enough: bool
    passed: bool
    by_week: list[GroupRow]
    by_model: list[GroupRow]


class Signals(BaseModel):
    tasks_created: int
    dismissed_by_hand: int
    dismissed_in_bulk: int  # clean-up, not counted as false positives
    reopened_after_checkoff: int
    hits: int
    hits_cited: int
    hits_clicked: int
    by_week: list[GroupRow]  # tasks created, dismissed by hand, reopened
    dismissals_by_model: list[GroupRow]  # extraction model and prompt
    reopens_by_model: list[GroupRow]  # resolver model and prompt


class EvalRun(BaseModel):
    stage: str
    started_at: str
    model: str
    prompt: str
    cases: int
    passed: bool | None
    metrics: dict[str, float | None]


class EvalSummary(BaseModel):
    targets: list[Target]
    draft_quality: DraftQuality
    sent_drafts: SentDrafts
    research: ResearchSummary
    signals: Signals
    eval_runs: list[EvalRun]  # every `eval run` report, newest first


class Summary(BaseModel):
    generated_at: str
    health: Health
    eval: EvalSummary


# -- eval run reports ------------------------------------------------------------------------


def eval_runs(evals_dir: Path) -> list[EvalRun]:
    """Metrics from every `assistant eval run` report, newest first. Reads the metrics block
    only; per-case detail is left alone."""
    runs: list[EvalRun] = []
    if not evals_dir.is_dir():
        return runs
    for path in evals_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("stage") not in ("triage", "resolve"):
            continue
        m = data.get("metrics") or {}
        numbers = {
            k: (float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None)
            for k, v in m.items()
            if k
            in (
                "recall",
                "precision",
                "accuracy",
                "schema_valid",
                "first_attempt_valid",
                "median_latency_s",
            )
        }
        runs.append(
            EvalRun(
                stage=str(data["stage"]),
                started_at=str(data.get("started_at", "")),
                model=str(data.get("model", "unknown")),
                prompt=str(data.get("prompt_version", "-")),
                cases=int(m.get("cases") or 0),
                passed=m.get("passed") if isinstance(m.get("passed"), bool) else None,
                metrics=numbers,
            )
        )
    runs.sort(key=lambda r: r.started_at, reverse=True)
    return runs


# -- targets ---------------------------------------------------------------------------------


def _target(
    stage: str,
    metric: str,
    target: float,
    value: float | None,
    cases: int,
    source: str,
    *,
    higher_is_better: bool = True,
) -> Target:
    sign = ">=" if higher_is_better else "<="
    if value is None or cases == 0:
        passed = None
    else:
        passed = value >= target if higher_is_better else value <= target
    return Target(
        stage=stage,
        metric=metric,
        target=f"{sign} {target:g}",
        value=value,
        cases=cases,
        passed=passed,
        source=source if passed is not None else "not measured yet",
    )


def _run_source(run: EvalRun) -> str:
    return f"eval run {run.started_at[:10]}, {run.model}, {run.prompt}"


def _production_calls(store: Store, since: str) -> dict[str, tuple[int, int, list[float]]]:
    """Per stage over live calls since `since`: (calls, valid after retry, seconds of valid
    attempts). A call is the attempts sharing a stage and ref id; calls where the server was
    unreachable and eval calls are left out."""
    attempts: dict[tuple[str, str], list[tuple[bool, str | None, int | None]]] = defaultdict(list)
    for rec in store.llm_calls_since(since):
        if rec.ref_id is None or rec.ref_id.startswith(_NOT_PRODUCTION):
            continue
        attempts[(rec.stage, rec.ref_id)].append((rec.ok, rec.error, rec.latency_ms))
    out: dict[str, tuple[int, int, list[float]]] = {}
    for (stage, _), tries in attempts.items():
        reached = [t for t in tries if t[0] or not (t[1] or "").startswith(_UNAVAILABLE_PREFIXES)]
        if not reached:
            continue
        calls, valid, seconds = out.get(stage, (0, 0, []))
        ok = [t for t in reached if t[0]]
        seconds = seconds + [t[2] / 1000 for t in ok if t[2] is not None]
        out[stage] = (calls + 1, valid + (1 if ok else 0), seconds)
    return out


def targets(
    runs: list[EvalRun],
    production: dict[str, tuple[int, int, list[float]]],
    draft: DraftQuality,
    research: ResearchSummary,
) -> list[Target]:
    """Every target in the plan's eval table, plus the Phase 4 research comparison."""
    rows: list[Target] = []
    triage = next((r for r in runs if r.stage == "triage"), None)
    if triage is not None:
        src = _run_source(triage)
        rows.append(
            _target(
                "triage",
                "recall (needs_reply + action_for_me)",
                TARGET_RECALL,
                triage.metrics.get("recall"),
                triage.cases,
                src,
            )
        )
        rows.append(
            _target(
                "triage",
                "precision (same classes)",
                TARGET_PRECISION,
                triage.metrics.get("precision"),
                triage.cases,
                src,
            )
        )
    else:
        rows.append(
            _target("triage", "recall (needs_reply + action_for_me)", TARGET_RECALL, None, 0, "")
        )
        rows.append(_target("triage", "precision (same classes)", TARGET_PRECISION, None, 0, ""))
    # No extract eval exists yet (docs/PLAN.md, Phase 5a notes).
    rows.append(_target("extract", "labelled tasks found", TARGET_EXTRACT_FOUND, None, 0, ""))
    resolve = next((r for r in runs if r.stage == "resolve"), None)
    rows.append(
        _target(
            "resolve",
            "verdict accuracy",
            TARGET_RESOLVE_ACCURACY,
            None if resolve is None else resolve.metrics.get("accuracy"),
            0 if resolve is None else resolve.cases,
            "" if resolve is None else _run_source(resolve),
        )
    )
    window = f"live calls, last {PRODUCTION_DAYS} days"
    stages = sorted(production) or ["(no calls)"]
    for stage in stages:
        calls, valid, _ = production.get(stage, (0, 0, []))
        rows.append(
            _target(
                stage,
                "schema-valid output (after retry)",
                TARGET_SCHEMA_VALID,
                valid / calls if calls else None,
                calls,
                window,
            )
        )
    for stage in stages:
        calls, _, seconds = production.get(stage, (0, 0, []))
        rows.append(
            _target(
                stage,
                "median seconds per model call",
                TARGET_MEDIAN_S,
                statistics.median(seconds) if seconds else None,
                len(seconds),
                window,
                higher_is_better=False,
            )
        )
    rows.append(
        _target(
            "draft",
            f"share rated {GOOD_DRAFT_SCORE} or 5",
            TARGET_DRAFT_GOOD_SHARE,
            draft.good_share,
            draft.ratings,
            "ratings (eval rate and the review page)",
        )
    )
    research_row = Target(
        stage="research",
        metric=f"mean score with research > without (at least {MIN_PAIRS} pairs)",
        target=f"> without, n >= {MIN_PAIRS}",
        value=(
            None
            if research.mean_with is None or research.mean_without is None
            else research.mean_with - research.mean_without
        ),
        cases=research.pairs_rated,
        passed=research.passed if research.enough else None,
        source=(
            "pair ratings (eval research and the review page); value is the difference"
            if research.enough
            else f"not enough pairs yet ({research.pairs_rated} of {MIN_PAIRS})"
        ),
    )
    rows.append(research_row)
    return rows


# -- draft quality, sent drafts, research ----------------------------------------------------


def _rows(groups: dict[str, list[Any]], fn: Callable[[list[Any]], GroupRow]) -> list[GroupRow]:
    return [fn(items).model_copy(update={"key": key}) for key, items in sorted(groups.items())]


def draft_quality(evalset_dir: Path) -> DraftQuality:
    ratings = list(load_ratings(ratings_path(evalset_dir)).values())
    m = draft_metrics([(r.score, _group(r.model, r.prompt)) for r in ratings])

    def row(scores: list[int]) -> GroupRow:
        good = sum(1 for s in scores if s >= GOOD_DRAFT_SCORE)
        return GroupRow(
            key="",
            counts={"rated": len(scores), "good": good},
            value=good / len(scores) if scores else None,
        )

    by_week: dict[str, list[int]] = defaultdict(list)
    by_model: dict[str, list[int]] = defaultdict(list)
    for r in ratings:
        by_week[week_of(r.rated_at)].append(r.score)
        by_model[_group(r.model, r.prompt)].append(r.score)
    return DraftQuality(
        ratings=m.ratings,
        good_share=m.good_share,
        mean_score=m.mean_score,
        scores={str(s): m.scores.get(s, 0) for s in (1, 2, 3, 4, 5)},
        by_week=_rows(by_week, row),
        by_model=_rows(by_model, row),
    )


def _bucket_row(items: list[Bucket]) -> GroupRow:
    counts = Counter(items)
    return GroupRow(
        key="",
        counts={b: counts.get(b, 0) for b in BUCKETS},
        value=counts.get("sent as is", 0) / len(items) if items else None,
    )


def sent_drafts(store: Store) -> SentDrafts:
    ended = store.ended_drafts()
    buckets = [bucket(d.status, d.overlap) for d in ended]
    by_week: dict[str, list[Bucket]] = defaultdict(list)
    by_model: dict[str, list[Bucket]] = defaultdict(list)
    for d, b in zip(ended, buckets, strict=True):
        by_week[week_of(d.ended_at)].append(b)
        by_model[_group(d.model, d.prompt)].append(b)
    counts = Counter(buckets)
    return SentDrafts(
        total=len(ended),
        buckets={b: counts.get(b, 0) for b in BUCKETS},
        by_week=_rows(by_week, _bucket_row),
        by_model=_rows(by_model, _bucket_row),
    )


def research_summary(evalset_dir: Path) -> ResearchSummary:
    pairs = load_pairs(pairs_path(evalset_dir))
    ratings = load_pair_ratings(pair_ratings_path(evalset_dir))
    c = compare(list(ratings.values()))
    pair_group = {p.pair_id: _group(p.model, p.prompt) for p in pairs}

    def row(items: list[tuple[int, int]]) -> GroupRow:
        n = len(items)
        return GroupRow(
            key="",
            counts={
                "rated": n,
                "better": sum(1 for w, wo in items if w > wo),
                "same": sum(1 for w, wo in items if w == wo),
                "worse": sum(1 for w, wo in items if w < wo),
            },
            value=(sum(w - wo for w, wo in items) / n) if n else None,
        )

    by_week: dict[str, list[tuple[int, int]]] = defaultdict(list)
    by_model: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for r in ratings.values():
        by_week[week_of(r.rated_at)].append((r.score_with, r.score_without))
        by_model[pair_group.get(r.pair_id, _group(None, None))].append(
            (r.score_with, r.score_without)
        )
    return ResearchSummary(
        pairs_generated=len(pairs),
        pairs_rated=c.pairs,
        pairs_unrated=sum(1 for p in pairs if p.pair_id not in ratings),
        mean_with=c.mean_with,
        mean_without=c.mean_without,
        good_with=c.good_with,
        good_without=c.good_without,
        wins=c.wins,
        ties=c.ties,
        losses=c.losses,
        enough=c.enough,
        passed=c.passed,
        by_week=_rows(by_week, row),
        by_model=_rows(by_model, row),
    )


# -- signals from normal use -----------------------------------------------------------------


def signals(store: Store) -> Signals:
    outcomes = store.task_outcomes()
    reopens = store.reopened_resolutions()
    hits, cited, clicked = store.hit_click_counts()
    weeks: dict[str, Counter[str]] = defaultdict(Counter)
    dismiss_model: dict[str, Counter[str]] = defaultdict(Counter)
    for t in outcomes:
        weeks[week_of(t.created_at)]["created"] += 1
        group = _group(t.model, t.prompt)
        dismiss_model[group]["created"] += 1
        if t.status == "dismissed" and t.closed_via == "hand" and t.closed_at:
            weeks[week_of(t.closed_at)]["dismissed by hand"] += 1
            dismiss_model[group]["dismissed by hand"] += 1
    reopen_model: Counter[str] = Counter()
    for reopened_at, model, prompt in reopens:
        weeks[week_of(reopened_at)]["reopened"] += 1
        reopen_model[_group(model, prompt)] += 1

    def share(c: Counter[str]) -> float | None:
        return c["dismissed by hand"] / c["created"] if c["created"] else None

    keys = ("created", "dismissed by hand", "reopened")
    return Signals(
        tasks_created=len(outcomes),
        dismissed_by_hand=sum(
            1 for t in outcomes if t.status == "dismissed" and t.closed_via == "hand"
        ),
        dismissed_in_bulk=sum(
            1 for t in outcomes if t.status == "dismissed" and t.closed_via == "bulk"
        ),
        reopened_after_checkoff=len(reopens),
        hits=hits,
        hits_cited=cited,
        hits_clicked=clicked,
        by_week=[
            GroupRow(key=w, counts={k: c.get(k, 0) for k in keys}, value=share(c))
            for w, c in sorted(weeks.items())
        ],
        dismissals_by_model=[
            GroupRow(
                key=g,
                counts={"created": c["created"], "dismissed by hand": c["dismissed by hand"]},
                value=share(c),
            )
            for g, c in sorted(dismiss_model.items())
        ],
        reopens_by_model=[
            GroupRow(key=g, counts={"reopened": n}) for g, n in sorted(reopen_model.items())
        ],
    )


# -- health ----------------------------------------------------------------------------------


def health(
    store: Store,
    llm_server_ok: bool,
    llm_server_url: str,
    now: datetime,
    retention_days: int | None = None,
) -> Health:
    purged = last_purge(store)
    since = (now - timedelta(hours=ERROR_HOURS)).isoformat(timespec="seconds")
    errors = [ErrorCount(stage=s, error=e, count=n) for s, e, n in store.llm_errors_since(since)]
    triage = store.count_by("messages", "triage_status")
    resolve = store.count_by("messages", "resolve_status")
    resolve.pop("none", None)  # inbound mail has no resolve status
    return Health(
        llm_server_ok=llm_server_ok,
        writes_paused_since=store.writes_paused_since(),
        retention_days=retention_days,
        last_purge_at=None if purged is None else purged.at,
        last_purge={} if purged is None else purged.counts._asdict(),
        llm_server_url=llm_server_url,
        sync=[
            SyncInfo(folder=s.folder, last_sync_at=s.last_sync_at) for s in store.all_sync_states()
        ],
        queues={
            "triage": triage.get("pending", 0),
            "check-off": resolve.get("pending", 0),
            "research": len(store.research_queue()),
            "drafts to write": len(store.draft_queue()),
            "drafts to send to Outlook": len(store.drafts_to_push()),
        },
        triage=triage,
        resolve=resolve,
        research=store.count_by("tasks", "research_status"),
        tasks=store.count_by("tasks", "status"),
        drafts=store.count_by("drafts", "status"),
        todo={k: v for k, v in store.count_by("tasks", "todo_state").items() if k != "none"},
        todo_lists=[
            SyncInfo(folder=list_id, last_sync_at=synced)
            for list_id, _name, synced in store.todo_lists()
        ],
        errors_24h=errors,
        failed_calls_24h=sum(e.count for e in errors),
    )


# -- all of it -------------------------------------------------------------------------------


def eval_summary(store: Store, evals_dir: Path, evalset_dir: Path, now: datetime) -> EvalSummary:
    runs = eval_runs(evals_dir)
    since = (now - timedelta(days=PRODUCTION_DAYS)).isoformat(timespec="seconds")
    quality = draft_quality(evalset_dir)
    research = research_summary(evalset_dir)
    return EvalSummary(
        targets=targets(runs, _production_calls(store, since), quality, research),
        draft_quality=quality,
        sent_drafts=sent_drafts(store),
        research=research,
        signals=signals(store),
        eval_runs=runs,
    )


def build_summary(
    store: Store,
    *,
    evals_dir: Path,
    evalset_dir: Path,
    llm_server_ok: bool,
    llm_server_url: str,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> Summary:
    now = now or datetime.now(UTC)
    return Summary(
        generated_at=now.isoformat(timespec="seconds"),
        health=health(store, llm_server_ok, llm_server_url, now, retention_days),
        eval=eval_summary(store, evals_dir, evalset_dir, now),
    )
