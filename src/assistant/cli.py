"""Command-line entry point: `assistant <command>`."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal

import httpx
import typer

from assistant.config import (
    ConfigError,
    Settings,
    UserIdentity,
    find_unknown_settings,
    load_settings,
)
from assistant.db.store import (
    ACTIVE_TASK_STATUSES,
    Store,
    TaskNotFound,
    TaskStateError,
    TaskStatus,
)
from assistant.evals.label import (
    CATEGORIES,
    VERDICTS,
    ResolveCandidate,
    StoredPrediction,
    TriageLabel,
    append_label,
    append_resolve_label,
    candidates,
    labels_path,
    load_labels,
    load_resolve_labels,
    render_message,
    render_resolve_case,
    resolve_candidates,
    resolve_label_for,
    resolve_labels_path,
    stored_prediction,
)
from assistant.evals.metrics import POSITIVE, misses, triage_metrics
from assistant.evals.run import (
    EvalReport,
    ResolveEvalReport,
    run_resolve_eval,
    run_triage_eval,
    write_report,
    write_resolve_report,
)
from assistant.graph.allowlist import ForbiddenGraphRequest
from assistant.graph.auth import Authenticator, AuthError, build_token_cache
from assistant.graph.client import GraphClient, GraphError, GraphUser, get_me
from assistant.graph.mail import GraphMailSource, GraphProtocolError
from assistant.llm.check import BenchReport, CheckReport, run_bench, run_llm_check
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import STAGES, Category, Stage, Verdict
from assistant.llm.smoke import SMOKE_IDENTITY
from assistant.mailbox import DeltaReset
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.resolve import ResolveProcessor
from assistant.pipeline.runner import CycleResult, Runner
from assistant.pipeline.sync import sync_all
from assistant.pipeline.triage import TriageProcessor

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Local email assistant: sync mail, triage it into tasks on a local model.",
)
eval_app = typer.Typer(
    no_args_is_help=True, help="Label your mail and measure triage and check-off."
)
app.add_typer(eval_app, name="eval")

# Errors that stop a command with a message instead of a traceback.
GRAPH_ERRORS = (
    ConfigError,
    AuthError,
    GraphError,
    GraphProtocolError,
    ForbiddenGraphRequest,
    DeltaReset,
    httpx.TransportError,
)


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="INFO logging.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _settings() -> Settings:
    for unknown in find_unknown_settings():
        hint = f" Did you mean {unknown.suggestion}?" if unknown.suggestion else ""
        typer.secho(
            f"Warning: {unknown.key} (in {unknown.source}) is not a known setting and is "
            f"ignored.{hint}",
            fg="yellow",
            err=True,
        )
    try:
        return load_settings()
    except ValueError as exc:
        typer.secho(f"Configuration error: {exc}", fg="red", err=True)
        raise typer.Exit(2) from exc


@app.command()
def whoami(
    device_code: Annotated[
        bool, typer.Option("--device-code", help="Sign in with a device code instead of a browser.")
    ] = False,
) -> None:
    """Sign in (if needed) and print your display name and address from Microsoft Graph."""
    settings = _settings()
    try:
        tenant_id, client_id = settings.require_graph_app()
        cache = build_token_cache(
            settings.token_cache_path, allow_plaintext=settings.allow_plaintext_token_cache
        )
        auth = Authenticator(tenant_id, client_id, token_cache=cache)
        auth.token(interactive=True, device_code=device_code, echo=typer.echo)
        graph = GraphClient(auth.token_silent)
        try:
            me = get_me(graph)
        finally:
            graph.close()
    except (ConfigError, AuthError, GraphError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"{me.display_name or '(no display name)'} <{me.address or 'no address'}>")


def _fmt(value: float | int | None, spec: str = ".0f") -> str:
    return "-" if value is None else format(value, spec)


def _print_check(report: CheckReport, runs: int) -> None:
    typer.echo(f"model: {report.model}")
    typer.echo(f"{'stage':<15}{'ok':>6}{'failed':>8}{'median ms':>11}{'median out tok':>16}")
    for s in report.stages:
        typer.echo(
            f"{s.stage:<15}{s.ok:>3}/{s.runs:<2}{s.failed:>8}"
            f"{_fmt(s.median_latency_ms):>11}{_fmt(s.median_completion_tokens):>16}"
        )
        for reason, count in s.failures.most_common():
            typer.echo(f"    {count} x {reason}")
    verdict = "PASS" if report.passed else "FAIL"
    typer.secho(
        f"{verdict}: {runs} runs per stage, first attempt only (no retries)",
        fg="green" if report.passed else "red",
    )


def _print_bench(bench: BenchReport) -> None:
    typer.echo(f"\nbench: model {bench.model}, {len(bench.runs)} runs, prompt cache off")
    typer.echo(
        f"  prompt processing: {_fmt(bench.prompt_tps, '.1f')} tok/s "
        f"over {_fmt(bench.prompt_tokens)} prompt tokens"
    )
    typer.echo(
        f"  generation:        {_fmt(bench.generation_tps, '.1f')} tok/s "
        f"over {_fmt(bench.generated_tokens)} generated tokens"
    )


@app.command("llm-check")
def llm_check(
    runs: Annotated[int, typer.Option(min=1, help="Runs per stage.")] = 20,
    stage: Annotated[
        list[str] | None,
        typer.Option(help=f"Stage to check (repeatable). Default: all of {', '.join(STAGES)}."),
    ] = None,
    bench: Annotated[
        bool, typer.Option("--bench", help="Also measure prompt and generation tokens/second.")
    ] = False,
    bench_only: Annotated[
        bool, typer.Option("--bench-only", help="Skip the schema check; only benchmark.")
    ] = False,
    bench_tokens: Annotated[int, typer.Option(min=100, help="Bench prompt size.")] = 2000,
    bench_runs: Annotated[int, typer.Option(min=1)] = 3,
    record: Annotated[bool, typer.Option(help="Record calls in llm_calls.")] = True,
) -> None:
    """Check every stage schema against the local model on synthetic input."""
    settings = _settings()
    stages: list[Stage] = []
    for name in stage or list(STAGES):
        if name not in STAGES:
            typer.secho(
                f"Unknown stage {name!r}; choose from {', '.join(STAGES)}", fg="red", err=True
            )
            raise typer.Exit(2)
        stages.append(name)  # type: ignore[arg-type]  # validated just above

    store = Store.open(settings.db_path) if record else None
    client = LLMClient(
        settings.llm_base_url,
        SMOKE_IDENTITY,
        recorder=store,
        timeout_s=settings.llm_timeout_s,
        chat_template_kwargs=settings.llm_chat_template_kwargs,
        extra_max_tokens=settings.llm_extra_max_tokens,
    )
    kwargs = settings.llm_chat_template_kwargs
    typer.echo(
        f"chat_template_kwargs: {json.dumps(kwargs) if kwargs else '(none)'}; "
        f"extra max tokens: {settings.llm_extra_max_tokens}"
    )
    try:
        client.ensure_healthy()
        passed = True
        if not bench_only:
            report = run_llm_check(client, stages, runs)
            _print_check(report, runs)
            passed = report.passed
        if bench or bench_only:
            _print_bench(run_bench(client, target_tokens=bench_tokens, runs=bench_runs))
    except LLMUnavailable as exc:
        typer.secho(f"{exc}. Start llama-server first (see README).", fg="red", err=True)
        raise typer.Exit(2) from exc
    except LLMCallFailed as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        client.close()
        if store is not None:
            store.close()
    if not passed:
        raise typer.Exit(1)


# -- Phase 1 and 2: sync, run, tasks, done, dismiss, reopen ----------------------------------


@dataclass(frozen=True, slots=True)
class Session:
    graph: GraphClient
    source: GraphMailSource
    me: GraphUser
    owner: Owner
    identity: UserIdentity


def _owner(settings: Settings, me: GraphUser) -> Owner:
    return Owner.build(
        addresses=[me.mail, me.user_principal_name, settings.user_email, *settings.user_aliases],
        names=[settings.user_name, me.display_name],
    )


def _identity(settings: Settings, me: GraphUser) -> UserIdentity:
    """For the fixed system prompt: configuration first, then your own /me profile."""
    return UserIdentity(
        name=settings.user_name or me.display_name or "the mailbox owner",
        email=settings.user_email or me.address or "unknown",
        role=settings.user_role or "unspecified",
    )


@contextmanager
def _session(settings: Settings, *, device_code: bool) -> Iterator[Session]:
    """Sign in (interactively if the cache lacks a token or consent) and read /me."""
    tenant_id, client_id = settings.require_graph_app()
    cache = build_token_cache(
        settings.token_cache_path, allow_plaintext=settings.allow_plaintext_token_cache
    )
    auth = Authenticator(tenant_id, client_id, token_cache=cache)
    auth.token(interactive=True, device_code=device_code, echo=typer.echo)
    graph = GraphClient(auth.token_silent)
    try:
        me = get_me(graph)
        yield Session(
            graph=graph,
            source=GraphMailSource(graph, select_unique_body=settings.delta_select_unique_body),
            me=me,
            owner=_owner(settings, me),
            identity=_identity(settings, me),
        )
    finally:
        graph.close()


def _fail(exc: Exception, code: int = 1) -> typer.Exit:
    typer.secho(str(exc) or type(exc).__name__, fg="red", err=True)
    return typer.Exit(code)


class PrefilterRuleName(StrEnum):
    automated = "automated"
    cc_only = "cc_only"
    meeting = "meeting"


DeviceCode = Annotated[
    bool, typer.Option("--device-code", help="Sign in with a device code instead of a browser.")
]


@app.command()
def sync(device_code: DeviceCode = False) -> None:
    """Fetch new mail from Inbox and Sent Items once. No model calls."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        with _session(settings, device_code=device_code) as session:
            since = datetime.now(UTC) - timedelta(days=settings.backfill_days)
            results = sync_all(store, session.source, session.owner, since=since)
        pending = store.triage_status_counts().get("pending", 0)
    except GRAPH_ERRORS as exc:
        raise _fail(exc) from exc
    finally:
        store.close()
    for r in results:
        extra = ", resynced (delta state had expired)" if r.reset else ""
        if r.ignored_old:
            extra += f", {r.ignored_old} older than the backfill window ignored"
        typer.echo(
            f"{r.folder:<10} {r.pages} page(s): {r.inserted} new, {r.updated} updated, "
            f"{r.removed} removed{extra}"
        )
    typer.echo(f"{pending} inbound message(s) waiting for triage.")


def _print_cycle(result: CycleResult) -> None:
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    new = sum(r.inserted for r in result.sync)
    removed = sum(r.removed for r in result.sync)
    t = result.triage
    line = (
        f"[{stamp}] sync: {new} new, {removed} removed"
        f"{' (FAILED: ' + result.sync_error + ')' if result.sync_error else ''}; "
        f"triage: {t.triaged} by model, {t.prefiltered} by rule, {t.tasks_created} task(s)"
    )
    if t.errors:
        line += f", {t.errors} error(s)"
    if t.requeued:
        line += f", {t.requeued} re-queued"
    r = result.resolve
    line += (
        f"; check-off: {r.checked} sent repl(ies), {r.judged} by model, {r.closed} closed, "
        f"{r.partial} partial"
    )
    if r.errors:
        line += f", {r.errors} error(s)"
    if r.requeued:
        line += f", {r.requeued} re-queued"
    if t.paused or r.paused:
        line += "; PAUSED: llama-server not ready, messages stay pending"
    typer.echo(line)


@app.command()
def run(
    once: Annotated[bool, typer.Option("--once", help="One cycle, then exit.")] = False,
    retry_errors: Annotated[
        bool,
        typer.Option("--retry-errors", help="Re-queue messages whose triage or check-off failed."),
    ] = False,
    requeue_rule: Annotated[
        PrefilterRuleName | None,
        typer.Option(
            "--requeue-rule",
            help="Re-triage messages this prefilter rule skipped (e.g. after narrowing it).",
        ),
    ] = None,
    device_code: DeviceCode = False,
) -> None:
    """Sync, triage, extract tasks and check off answered ones, every poll interval."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        with _session(settings, device_code=device_code) as session:
            llm = LLMClient(
                settings.llm_base_url,
                session.identity,
                recorder=store,
                timeout_s=settings.llm_timeout_s,
                chat_template_kwargs=settings.llm_chat_template_kwargs,
                extra_max_tokens=settings.llm_extra_max_tokens,
            )
            try:
                processor = TriageProcessor(
                    store, llm, session.owner, compile_patterns(settings.automated_sender_patterns)
                )
                runner_ = Runner(
                    store=store,
                    source=session.source,
                    processor=processor,
                    resolver=ResolveProcessor(store, llm),
                    owner=session.owner,
                    backfill_days=settings.backfill_days,
                )
                if not once:
                    typer.echo(f"Polling every {settings.poll_interval_s} s. Ctrl+C to stop.")
                runner_.run(
                    settings.poll_interval_s,
                    max_cycles=1 if once else None,
                    retry_errors=retry_errors,
                    requeue_rule=requeue_rule.value if requeue_rule else None,
                    on_cycle=_print_cycle,
                )
            finally:
                llm.close()
    except KeyboardInterrupt:
        typer.echo("Stopped.")
    except GRAPH_ERRORS as exc:
        raise _fail(exc) from exc
    finally:
        store.close()


def _age(received_at: datetime, now: datetime) -> str:
    minutes = max(0, int((now - received_at).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // (60 * 24)}d"


@app.command()
def tasks(
    include_closed: Annotated[
        bool, typer.Option("--all", help="Include done and dismissed tasks.")
    ] = False,
) -> None:
    """List open tasks: requester, subject, age, stale flag, latest note and a link."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        statuses: tuple[TaskStatus, ...] = (
            ("open", "drafted", "done", "dismissed") if include_closed else ACTIVE_TASK_STATUSES
        )
        items = store.list_tasks(statuses)
        counts = store.triage_status_counts()
        resolve_counts = store.resolve_status_counts()
    finally:
        store.close()
    now = datetime.now(UTC)
    stale_after = timedelta(days=settings.stale_task_days)
    if not items:
        typer.echo("No open tasks." if not include_closed else "No tasks.")
    for item in items:
        t = item.task
        flags = "" if t.status == "open" else f" [{t.status}]"
        if t.status in ACTIVE_TASK_STATUSES and now - item.received_at >= stale_after:
            flags += " [stale]"
        due = f"  due {t.due_date}" if t.due_date else ""
        typer.echo(f"#{t.id:<5}{_age(item.received_at, now):>5}  {t.title}{flags}{due}")
        typer.echo(f"       from: {t.requester or '-'}")
        typer.echo(f"       re:   {item.subject or '(no subject)'}")
        if t.resolution_note:
            typer.echo(f"       note: {t.resolution_note.splitlines()[-1]}")
        if item.web_link:
            typer.echo(f"       {item.web_link}")
    if resolve_counts.get("error"):
        typer.secho(
            f"{resolve_counts['error']} sent repl(ies) failed check-off. Retry with "
            "`assistant run --once --retry-errors`.",
            fg="yellow",
        )
    if counts.get("error"):
        typer.secho(
            f"{counts['error']} message(s) failed triage. Retry with "
            "`assistant run --once --retry-errors`.",
            fg="yellow",
        )
    if counts.get("pending"):
        typer.echo(f"{counts['pending']} message(s) waiting for triage.")


def _close(task_id: int, status: Literal["done", "dismissed"], note: str) -> None:
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        task = store.close_task(task_id, status, note)
    except (TaskNotFound, TaskStateError) as exc:
        message = f"No task #{task_id}." if isinstance(exc, TaskNotFound) else str(exc)
        typer.secho(message, fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        store.close()
    typer.echo(f"#{task.id} {status}: {task.title}")


TaskId = Annotated[int, typer.Argument(help="Task number from `assistant tasks`.")]


@app.command()
def done(task_id: TaskId) -> None:
    """Mark a task done by hand."""
    _close(task_id, "done", "closed by hand")


@app.command()
def dismiss(task_id: TaskId) -> None:
    """Mark a task as not a real task."""
    _close(task_id, "dismissed", "dismissed by hand")


class ReopenVerdict(StrEnum):
    partial = "partial"
    no = "no"


@app.command()
def reopen(
    task_id: TaskId,
    verdict: Annotated[
        ReopenVerdict,
        typer.Option(
            help="What the reply that closed it really was, for the eval set: partial (it "
            "addressed the task but something is still owed) or no (it did not address it)."
        ),
    ] = ReopenVerdict.partial,
) -> None:
    """Reopen a task closed by mistake.

    If a sent reply closed it automatically, the case is added to the resolve eval set
    (data/evalset/) with the verdict you give.
    """
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        task, resolution = store.reopen_task(task_id)
    except (TaskNotFound, TaskStateError) as exc:
        message = f"No task #{task_id}." if isinstance(exc, TaskNotFound) else str(exc)
        typer.secho(message, fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        store.close()
    typer.echo(f"#{task.id} reopened: {task.title}")
    if resolution is not None:
        path = resolve_labels_path(settings.evalset_dir)
        append_resolve_label(
            path,
            resolve_label_for(
                task,
                resolution.message_id,
                verdict.value,  # type: ignore[arg-type]  # partial | no
                shown_prediction=resolution.verdict,
                source="reopen",
            ),
        )
        typer.echo(f"Logged for the resolve eval as {verdict.value} (was {resolution.verdict}).")


# -- eval ------------------------------------------------------------------------------------

_MENU = "  ".join(f"{n} {c}" for n, c in enumerate(CATEGORIES, start=1)) + "  s skip  q quit"
_VERDICT_MENU = "  ".join(f"{n} {v}" for n, v in enumerate(VERDICTS, start=1)) + "  s skip  q quit"


class EvalStage(StrEnum):
    triage = "triage"
    resolve = "resolve"


StageOption = Annotated[
    EvalStage,
    typer.Option(
        help="triage: inbound categories and tasks. resolve: whether your sent replies "
        "resolved their tasks."
    ),
]


Choice = Category | Literal["s", "q"]


def _ask_category() -> Choice:
    typer.echo(_MENU)
    while True:
        choice = typer.prompt("Category").strip().lower()
        if choice in {"s", "q"}:
            return choice  # type: ignore[return-value]
        if choice.isdigit() and 1 <= int(choice) <= len(CATEGORIES):
            return CATEGORIES[int(choice) - 1]
        typer.echo(f"Choose 1-{len(CATEGORIES)}, s or q.")


def _ask_tasks() -> list[str]:
    typer.echo("Expected tasks, one per line; blank line to finish.")
    tasks: list[str] = []
    while title := typer.prompt("Task", default="", show_default=False).strip():
        tasks.append(title)
    return tasks


def _label_blind() -> tuple[Category, list[str]] | Literal["s", "q"]:
    category = _ask_category()
    if category in ("s", "q"):
        return category  # type: ignore[return-value]
    return category, _ask_tasks() if category in POSITIVE else []  # type: ignore[return-value]


def _label_review(pred: StoredPrediction) -> tuple[Category, list[str]] | Literal["s", "q"]:
    typer.echo(f"Predicted: {pred.category}  (by {pred.source})")
    for title in pred.tasks:
        typer.echo(f"  task: {title}")
    typer.echo("Enter or y: correct   n: wrong   s: skip   q: quit")
    while (
        answer := typer.prompt("Correct?", default="y", show_default=False).strip().lower()
    ) not in {
        "y",
        "n",
        "s",
        "q",
    }:
        typer.echo("Answer y, n, s or q.")
    if answer in ("s", "q"):
        return answer  # type: ignore[return-value]
    if answer == "n":
        return _label_blind()
    if pred.category not in POSITIVE:
        return pred.category, []
    if pred.tasks and typer.confirm("Tasks right?", default=True):
        return pred.category, list(pred.tasks)
    return pred.category, _ask_tasks()


@eval_app.command("label")
def eval_label(
    count: Annotated[int, typer.Option(min=1, help="Messages to label this session.")] = 20,
    message_id: Annotated[
        str | None, typer.Option("--message-id", help="Label (or relabel) one message.")
    ] = None,
    seed: Annotated[int | None, typer.Option(help="Sampling seed.")] = None,
    blind: Annotated[
        bool, typer.Option("--blind", help="Hide the stored prediction; choose every answer.")
    ] = False,
    stage: StageOption = EvalStage.triage,
) -> None:
    """Show stored messages and record the right answer for each.

    triage (default): an inbound message; record its category and expected tasks.
    resolve: a task, its request and the reply you sent; record whether the reply resolved it.

    By default the stored prediction is shown and Enter confirms it. Seeing it first can bias
    you toward agreeing, so do some sessions with --blind; `eval run` reports both.
    """
    settings = _settings()
    if stage is EvalStage.resolve:
        if message_id:
            typer.secho("--message-id applies to --stage triage only.", fg="red", err=True)
            raise typer.Exit(2)
        _eval_label_resolve(settings, count, seed, blind)
        return
    path = labels_path(settings.evalset_dir)
    labels = load_labels(path)
    store = Store.open(settings.db_path)
    try:
        if message_id:
            row = store.get_message(message_id)
            rows = [row] if row is not None else []
        else:
            rows = candidates(store, set(labels), count, seed=seed)
        predictions = {} if blind else {r.id: stored_prediction(store, r) for r in rows}
    finally:
        store.close()
    typer.echo(f"{len(labels)} message(s) labelled so far; {len(rows)} to show.")
    if not blind:
        typer.secho(
            "Predictions are shown. Check each one: agreeing too readily inflates recall. "
            "Use --blind for some sessions.",
            fg="yellow",
        )
    added = 0
    for row in rows:
        typer.echo("=" * 78)
        typer.echo(render_message(row))
        typer.echo("-" * 78)
        pred = predictions.get(row.id)
        outcome = _label_review(pred) if pred is not None else _label_blind()
        if outcome == "q":
            break
        if outcome == "s":
            continue
        category, expected = outcome  # type: ignore[misc]
        append_label(
            path,
            TriageLabel(
                message_id=row.id,
                category=category,
                expected_tasks=expected,
                shown_prediction=pred.category if pred is not None else None,
            ),
        )
        added += 1
    typer.echo(f"Saved {added} label(s) to {path}.")


def _ask_verdict() -> Verdict | Literal["s", "q"]:
    typer.echo(_VERDICT_MENU)
    while True:
        choice = typer.prompt("Resolved?").strip().lower()
        if choice in {"s", "q"}:
            return choice  # type: ignore[return-value]
        if choice.isdigit() and 1 <= int(choice) <= len(VERDICTS):
            return VERDICTS[int(choice) - 1]
        typer.echo(f"Choose 1-{len(VERDICTS)}, s or q.")


def _review_verdict(case: ResolveCandidate) -> Verdict | Literal["s", "q"]:
    typer.echo(f"Predicted: {case.resolution.verdict}  ({case.resolution.note or 'no note'})")
    typer.echo("Enter or y: correct   n: wrong   s: skip   q: quit")
    while (
        answer := typer.prompt("Correct?", default="y", show_default=False).strip().lower()
    ) not in {"y", "n", "s", "q"}:
        typer.echo("Answer y, n, s or q.")
    if answer in ("s", "q"):
        return answer  # type: ignore[return-value]
    if answer == "n":
        return _ask_verdict()
    return case.resolution.verdict


def _eval_label_resolve(settings: Settings, count: int, seed: int | None, blind: bool) -> None:
    path = resolve_labels_path(settings.evalset_dir)
    labels = load_resolve_labels(path)
    store = Store.open(settings.db_path)
    try:
        cases = resolve_candidates(store, set(labels), count, seed=seed)
    finally:
        store.close()
    typer.echo(f"{len(labels)} reply(ies) labelled so far; {len(cases)} to show.")
    if not cases:
        typer.echo("Nothing to label yet: `assistant run` has not judged any sent replies.")
        return
    if not blind:
        typer.secho(
            "Predictions are shown. Check each one: agreeing too readily inflates accuracy. "
            "Use --blind for some sessions.",
            fg="yellow",
        )
    added = 0
    for case in cases:
        typer.echo("=" * 78)
        typer.echo(render_resolve_case(case))
        typer.echo("-" * 78)
        outcome = _ask_verdict() if blind else _review_verdict(case)
        if outcome == "q":
            break
        if outcome == "s":
            continue
        append_resolve_label(
            path,
            resolve_label_for(
                case.task,
                case.reply.id,
                outcome,
                shown_prediction=None if blind else case.resolution.verdict,
            ),
        )
        added += 1
    typer.echo(f"Saved {added} label(s) to {path}.")


def _print_resolve_eval(report: ResolveEvalReport, saved: str) -> None:
    m = report.metrics
    typer.echo(f"model: {report.model}   prompt: {report.prompt_version}")
    reopened = sum(1 for c in report.cases if c.from_reopen)
    typer.echo(
        f"cases: {m.cases} ({reopened} from reopens); labels without a stored sent reply: "
        f"{report.not_found}"
    )
    for check in m.checks():
        value = "-" if check.value is None else f"{check.value:.3f}"
        op = ">=" if check.higher_is_better else "<="
        verdict = "PASS" if check.passed else "FAIL"
        typer.secho(
            f"  {verdict}  {check.name:<40}{value:>8}  (target {op} {check.target:g})",
            fg="green" if check.passed else "red",
        )
    first = "-" if m.first_attempt_valid is None else f"{m.first_attempt_valid:.3f}"
    typer.echo(f"  first-attempt schema-valid: {first}")
    typer.echo(
        f"wrong closures (closed, but something was still owed): {m.wrong_closures}; "
        f"missed closures (left open, but resolved): {m.missed_closures}"
    )
    typer.echo("confusion (label -> predicted):")
    for label in VERDICTS:
        if label in m.confusion:
            row = ", ".join(f"{p} {n}" for p, n in sorted(m.confusion[label].items()))
            typer.echo(f"  {label:<8} {row}")
    blind = [c for c in report.cases if c.blind]
    if len(blind) < len(report.cases):
        correct = sum(1 for c in blind if c.predicted == c.label)
        accuracy = f"{correct / len(blind):.3f}" if blind else "-"
        typer.echo(
            f"labels: {len(report.cases) - len(blind)} confirmed against a shown prediction, "
            f"{len(blind)} blind; accuracy on blind labels only: {accuracy}"
        )
    typer.echo(f"report: {saved}")


def _print_eval(report: EvalReport, saved: str) -> None:
    m = report.metrics
    typer.echo(f"model: {report.model}   prompt: {report.prompt_version}")
    typer.echo(
        f"cases: {m.cases} ({m.positives} needs_reply/action_for_me, {m.model_cases} sent to "
        f"the model); labels without a stored inbound message: {report.not_found}"
    )
    for check in m.checks():
        value = "-" if check.value is None else f"{check.value:.3f}"
        op = ">=" if check.higher_is_better else "<="
        verdict = "PASS" if check.passed else "FAIL"
        typer.secho(
            f"  {verdict}  {check.name:<40}{value:>8}  (target {op} {check.target:g})",
            fg="green" if check.passed else "red",
        )
    first = "-" if m.first_attempt_valid is None else f"{m.first_attempt_valid:.3f}"
    typer.echo(f"  first-attempt schema-valid: {first}")
    typer.echo("confusion (label -> predicted):")
    for label in CATEGORIES:
        if label in m.confusion:
            row = ", ".join(f"{p} {n}" for p, n in sorted(m.confusion[label].items()))
            typer.echo(f"  {label:<14} {row}")
    missed = misses(report.cases)
    typer.echo(f"missed asks: {len(missed)} (message ids in the report file)")
    blind = [c for c in report.cases if c.blind]
    if len(blind) < len(report.cases):
        b = triage_metrics(blind)
        recall = "-" if b.recall is None else f"{b.recall:.3f}"
        typer.echo(
            f"labels: {len(report.cases) - len(blind)} confirmed against a shown prediction, "
            f"{len(blind)} blind; recall on blind labels only: {recall} "
            f"({b.positives} needs_reply/action_for_me)"
        )
    typer.echo(f"report: {saved}")


@eval_app.command("run")
def eval_run(
    limit: Annotated[int | None, typer.Option(min=1, help="Evaluate at most N labels.")] = None,
    device_code: DeviceCode = False,
    stage: StageOption = EvalStage.triage,
) -> None:
    """Run the pipeline on every label and compare with your answers.

    triage (default): prefilter + triage model on each labelled message.
    resolve: the resolve model on each labelled (task, sent reply) pair.

    Prints metrics and counts only, never mail content, so the output is safe to share.
    """
    settings = _settings()
    if stage is EvalStage.resolve:
        _eval_run_resolve(settings, limit, device_code)
        return
    labels = list(load_labels(labels_path(settings.evalset_dir)).values())[:limit]
    if not labels:
        typer.secho("No labels yet. Run `assistant eval label` first.", fg="red", err=True)
        raise typer.Exit(2)
    store = Store.open(settings.db_path)
    try:
        with _session(settings, device_code=device_code) as session:
            llm = LLMClient(
                settings.llm_base_url,
                session.identity,
                timeout_s=settings.llm_timeout_s,
                chat_template_kwargs=settings.llm_chat_template_kwargs,
                extra_max_tokens=settings.llm_extra_max_tokens,
            )
            try:
                report = run_triage_eval(
                    store,
                    llm,
                    session.owner,
                    compile_patterns(settings.automated_sender_patterns),
                    labels,
                )
            finally:
                llm.close()
    except LLMUnavailable as exc:
        raise _fail(Exception(f"{exc}. Start llama-server first."), 2) from exc
    except GRAPH_ERRORS as exc:
        raise _fail(exc) from exc
    finally:
        store.close()
    saved = write_report(report, settings.evals_dir)
    _print_eval(report, str(saved))
    if not report.metrics.passed:
        raise typer.Exit(1)


def _eval_run_resolve(settings: Settings, limit: int | None, device_code: bool) -> None:
    labels = list(load_resolve_labels(resolve_labels_path(settings.evalset_dir)).values())[:limit]
    if not labels:
        typer.secho(
            "No resolve labels yet. Run `assistant eval label --stage resolve` first.",
            fg="red",
            err=True,
        )
        raise typer.Exit(2)
    store = Store.open(settings.db_path)
    try:
        with _session(settings, device_code=device_code) as session:
            llm = LLMClient(
                settings.llm_base_url,
                session.identity,
                timeout_s=settings.llm_timeout_s,
                chat_template_kwargs=settings.llm_chat_template_kwargs,
                extra_max_tokens=settings.llm_extra_max_tokens,
            )
            try:
                report = run_resolve_eval(store, llm, labels)
            finally:
                llm.close()
    except LLMUnavailable as exc:
        raise _fail(Exception(f"{exc}. Start llama-server first."), 2) from exc
    except GRAPH_ERRORS as exc:
        raise _fail(exc) from exc
    finally:
        store.close()
    saved = write_resolve_report(report, settings.evals_dir)
    _print_resolve_eval(report, str(saved))
    if not report.metrics.passed:
        raise typer.Exit(1)
