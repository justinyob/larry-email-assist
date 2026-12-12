"""Command-line entry point: `assistant <command>`."""

from __future__ import annotations

import json
import logging
import random
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import httpx
import typer

from assistant import actions, schedtask, taskview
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
from assistant.evals.metrics import POSITIVE, draft_metrics, misses, triage_metrics
from assistant.evals.rate import (
    SCORES,
    append_rating,
    load_ratings,
    rating_candidates,
    rating_for,
    ratings_path,
    render_draft_case,
)
from assistant.evals.research import (
    MIN_PAIRS,
    PairRating,
    ResearchPair,
    append_pair,
    append_pair_rating,
    compare,
    load_pair_ratings,
    load_pairs,
    pair_ratings_path,
    pairs_path,
    render_pair,
    unrated_pairs,
)
from assistant.evals.run import (
    EvalReport,
    ResolveEvalReport,
    run_resolve_eval,
    run_triage_eval,
    write_report,
    write_resolve_report,
)
from assistant.graph.allowlist import ForbiddenGraphRequest, no_owned_drafts, no_owned_todo
from assistant.graph.auth import Authenticator, AuthError, build_token_cache, scopes_for
from assistant.graph.client import GraphClient, GraphError, GraphUser, get_me, never_paused
from assistant.graph.drafts import GraphDrafts
from assistant.graph.mail import GraphMailSource, GraphProtocolError
from assistant.graph.search import GraphSearch
from assistant.graph.todo import GraphTodo
from assistant.llm.check import BenchReport, CheckReport, run_bench, run_llm_check
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import STAGES, Category, Stage, Verdict
from assistant.llm.smoke import SMOKE_IDENTITY
from assistant.mailbox import DeltaReset
from assistant.pipeline.draft import DraftProcessor
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.research import ResearchProcessor
from assistant.pipeline.resolve import ResolveProcessor
from assistant.pipeline.runner import CycleResult, Runner
from assistant.pipeline.sync import sync_all
from assistant.pipeline.todo import TodoProcessor, TodoRunResult
from assistant.pipeline.triage import TriageProcessor
from assistant.retention import EvalSetUnreadable, Retention
from assistant.retention import purge as purge_mail_text
from assistant.runlock import AlreadyRunning, RunLock
from assistant.service import (
    ChildSpec,
    Supervisor,
    assistant_children,
    configure_service_logging,
)
from assistant.winjob import KillOnCloseJob

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Local email assistant: sync mail, triage it into tasks and draft replies on a local "
    "model.",
)
eval_app = typer.Typer(
    no_args_is_help=True, help="Label your mail, rate drafts, and measure triage and check-off."
)
app.add_typer(eval_app, name="eval")
service_app = typer.Typer(
    no_args_is_help=True,
    help="Run llama-server, the poller and the review page unattended, started at your logon.",
)
app.add_typer(service_app, name="service")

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


QUIET_LOGGERS = ("httpx", "httpcore", "msal", "urllib3", "uvicorn.access")


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="INFO logging.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # At INFO these libraries log every request URL (message ids, delta and search links) and
    # sign-in details. The tool's own INFO lines carry ids, counts and error types only.
    for noisy in QUIET_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)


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
        auth = Authenticator(
            tenant_id,
            client_id,
            token_cache=cache,
            scopes=scopes_for(settings.research_sources, todo=settings.todo_sync),
        )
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
def _session(
    settings: Settings, *, device_code: bool, store: Store | None = None
) -> Iterator[Session]:
    """Sign in (interactively if the cache lacks a token or consent) and read /me.

    With a store, the Graph client may PATCH the drafts recorded in it (and no others).
    """
    tenant_id, client_id = settings.require_graph_app()
    cache = build_token_cache(
        settings.token_cache_path, allow_plaintext=settings.allow_plaintext_token_cache
    )
    auth = Authenticator(
        tenant_id,
        client_id,
        token_cache=cache,
        scopes=scopes_for(settings.research_sources, todo=settings.todo_sync),
    )
    auth.token(interactive=True, device_code=device_code, echo=typer.echo)
    graph = GraphClient(
        auth.token_silent,
        is_owned_draft=store.owns_draft if store is not None else no_owned_drafts,
        is_owned_todo=store.owns_todo if store is not None else no_owned_todo,
        writes_paused=store.writes_paused if store is not None else never_paused,
    )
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
        with _session(settings, device_code=device_code, store=store) as session:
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
        f"[{stamp}] {'PAUSED (writes held); ' if result.writes_paused else ''}"
        f"sync: {new} new, {removed} removed"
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
    rs = result.research
    if rs is not None:
        line += (
            f"; research: {rs.planned} task(s), {rs.skipped} without lookup, "
            f"{rs.searches} search(es), {rs.hits} hit(s)"
        )
        if rs.errors:
            line += f", {rs.errors} error(s)"
        if rs.search_errors:
            codes = ", ".join(sorted(rs.search_error_codes))
            line += f", {rs.search_errors} search(es) refused ({codes})"
        if rs.requeued:
            line += f", {rs.requeued} re-queued"
        if rs.graph_error:
            line += f" (stopped: {rs.graph_error})"
    d = result.drafts
    if d is not None:
        line += f"; drafts: {d.created} new, {d.refreshed} refreshed, {d.pushed} to Outlook"
        for count, label in (
            (d.adopted, "recovered"),
            (d.edited, "edited by you"),
            (d.abandoned, "deleted by you"),
            (d.errors, "error(s)"),
            (d.requeued, "re-queued"),
        ):
            if count:
                line += f", {count} {label}"
        if d.graph_error:
            line += f" (Outlook unreachable: {d.graph_error})"
    line += _todo_line(result.todo_pull, result.todo_push)
    if (p := result.purged) is not None:
        line += (
            f"; purged: {p.messages} message(s), {p.drafts} draft(s), "
            f"{p.research_hits} research hit(s)"
        )
    if t.paused or r.paused or (d is not None and d.paused) or (rs is not None and rs.paused):
        line += "; PAUSED: llama-server not ready, messages stay pending"
    typer.echo(line)


def _todo_line(pull: TodoRunResult | None, push: TodoRunResult | None) -> str:
    """The To Do part of the `run` line: counts and error types only."""
    if pull is None or push is None:
        return ""
    if pull.list_missing or push.list_missing:
        return "; To Do: list not found (create it in To Do, named as ASSISTANT_TODO_LIST)"
    line = (
        f"; To Do: {push.created} new, {push.updated} updated, "
        f"{pull.completed_here} completed there"
    )
    for count, label in (
        (pull.reopened_here, "reopened there"),
        (pull.removed + push.removed, "deleted there"),
        (pull.adopted, "recovered"),
        (push.errors, "error(s)"),
        (push.requeued, "re-queued"),
    ):
        if count:
            line += f", {count} {label}"
    for step, res in (("read", pull), ("write", push)):
        if res.graph_error:
            line += f" ({step} stopped: {res.graph_error})"
    return line


@app.command()
def run(
    once: Annotated[bool, typer.Option("--once", help="One cycle, then exit.")] = False,
    retry_errors: Annotated[
        bool,
        typer.Option(
            "--retry-errors",
            help=(
                "Re-queue messages whose triage or check-off failed, and drafts and research "
                "that failed."
            ),
        ),
    ] = False,
    requeue_rule: Annotated[
        PrefilterRuleName | None,
        typer.Option(
            "--requeue-rule",
            help="Re-triage messages this prefilter rule skipped (e.g. after narrowing it).",
        ),
    ] = None,
    push_limit: Annotated[
        int | None,
        typer.Option(
            "--push-limit",
            min=0,
            help="Write at most N drafts to Outlook per cycle (e.g. 1 to check the first one).",
        ),
    ] = None,
    device_code: DeviceCode = False,
) -> None:
    """Sync, triage, extract tasks, check off answered ones and draft replies, every poll
    interval."""
    settings = _settings()
    lock = RunLock(settings.run_lock_path)
    try:
        lock.acquire()
    except AlreadyRunning:
        typer.secho(
            "Another `assistant run` is already polling (the service, or another window). "
            "Stop it first.",
            fg="red",
            err=True,
        )
        raise typer.Exit(1) from None
    store = Store.open(settings.db_path)
    try:
        with _session(settings, device_code=device_code, store=store) as session:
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
                drafter = DraftProcessor(
                    store,
                    llm,
                    outlook=GraphDrafts(session.graph) if settings.drafts_to_outlook else None,
                    category=settings.draft_category,
                    style_examples=settings.style_examples,
                    push_limit=push_limit,
                    research=bool(settings.research_sources),
                )
                researcher = (
                    ResearchProcessor(
                        store,
                        llm,
                        GraphSearch(session.graph),
                        session.source,
                        sources=settings.research_sources,
                    )
                    if settings.research_sources
                    else None
                )
                runner_ = Runner(
                    store=store,
                    source=session.source,
                    processor=processor,
                    resolver=ResolveProcessor(store, llm),
                    drafter=drafter,
                    researcher=researcher,
                    retention=Retention(store, settings.evalset_dir, settings.retention_days),
                    todo=(
                        TodoProcessor(store, GraphTodo(session.graph), settings.todo_list)
                        if settings.todo_sync
                        else None
                    ),
                    owner=session.owner,
                    backfill_days=settings.backfill_days,
                )
                typer.echo(
                    f"Drafts: Outlook Drafts folder, category {settings.draft_category!r}."
                    if settings.drafts_to_outlook
                    else "Drafts: local only (ASSISTANT_DRAFTS_TO_OUTLOOK=false)."
                )
                typer.echo(
                    f"Research: {', '.join(settings.research_sources)}."
                    if settings.research_sources
                    else "Research: off (ASSISTANT_RESEARCH_SOURCES is empty)."
                )
                typer.echo(
                    f"To Do: list {settings.todo_list!r}."
                    if settings.todo_sync
                    else "To Do: off (ASSISTANT_TODO_SYNC=false)."
                )
                if (since := store.writes_paused_since()) is not None:
                    typer.echo(f"Writes paused since {since} (`assistant resume` to resume).")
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
        lock.release()


@app.command()
def purge(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Only count what would be purged.")
    ] = False,
) -> None:
    """Empty mail text older than ASSISTANT_RETENTION_DAYS now (`assistant run` also does this
    once a day). Prints counts only. The eval set and threads with open work are kept."""
    settings = _settings()
    if settings.retention_days == 0:
        typer.echo("Retention is off (ASSISTANT_RETENTION_DAYS=0): nothing is purged.")
        return
    store = Store.open(settings.db_path)
    try:
        counts = purge_mail_text(
            store,
            settings.evalset_dir,
            settings.retention_days,
            datetime.now(UTC),
            dry_run=dry_run,
        )
    except EvalSetUnreadable as exc:
        typer.secho(f"Purge skipped: the eval set could not be read ({exc}).", fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        store.close()
    verb = "Would purge" if dry_run else "Purged"
    typer.echo(
        f"{verb} mail text older than {settings.retention_days} days: {counts.messages} "
        f"message(s), {counts.drafts} draft(s), {counts.research_hits} research hit(s)."
    )


@app.command()
def pause() -> None:
    """Stop every Microsoft 365 write at once (drafts into Outlook, To Do). Sync, triage,
    check-off and local drafts go on; their writes wait for `assistant resume`."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        since = store.pause_writes()
    finally:
        store.close()
    typer.echo(
        f"Writes paused (since {since}). Nothing is written to Outlook or To Do until "
        "`assistant resume`."
    )


@app.command()
def resume() -> None:
    """Resume Microsoft 365 writes after `assistant pause`; held writes go out next cycle."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        was = store.resume_writes()
    finally:
        store.close()
    typer.echo(
        "Writes resumed; held writes go out on the next cycle."
        if was
        else "Writes were not paused."
    )


@app.command()
def tasks(
    include_closed: Annotated[
        bool, typer.Option("--all", help="Include done and dismissed tasks.")
    ] = False,
) -> None:
    """List open tasks: requester, subject, age, stale flag, latest note, draft and a link."""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        statuses: tuple[TaskStatus, ...] = (
            ("open", "drafted", "done", "dismissed") if include_closed else ACTIVE_TASK_STATUSES
        )
        items = store.list_tasks(statuses)
        counts = store.triage_status_counts()
        resolve_counts = store.resolve_status_counts()
        drafts = store.latest_drafts_by_task()
        blocked = store.blocked_by_edited_draft()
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
        typer.echo(f"#{t.id:<5}{taskview.age(item.received_at, now):>5}  {t.title}{flags}{due}")
        typer.echo(f"       from: {t.requester or '-'}")
        typer.echo(f"       re:   {item.subject or '(no subject)'}")
        if t.resolution_note:
            typer.echo(f"       note: {t.resolution_note.splitlines()[-1]}")
        if t.id in blocked:
            typer.echo(
                f"       draft: waiting on your edited draft #{blocked[t.id]} in this thread; "
                f"send it, or delete it and run `assistant redraft {t.id}`"
            )
        elif t.id in drafts:
            typer.echo(f"       draft: {taskview.draft_state(drafts[t.id], t.id)}")
        if (todo := taskview.todo_state(t)) is not None:
            typer.echo(f"       todo: {todo}")
        if item.web_link:
            typer.echo(f"       {item.web_link}")
    failed_drafts = {
        d.id
        for item in items
        if item.task.status in ACTIVE_TASK_STATUSES
        and (d := drafts.get(item.task.id)) is not None
        and (d.status == "failed" or (d.is_live and d.note and not d.user_edited))
    }
    if failed_drafts:
        typer.secho(
            f"{len(failed_drafts)} draft(s) failed. Retry with "
            "`assistant run --once --retry-errors`.",
            fg="yellow",
        )
    waiting = [i.task.id for i in items if i.task.id in blocked]
    if waiting:
        typer.secho(
            f"{len(waiting)} task(s) get no draft while your edited draft in their thread "
            "stays unsent.",
            fg="yellow",
        )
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


def _close(task_ids: list[int], status: Literal["done", "dismissed"]) -> None:
    """Close each task; report the ones that can't be closed and exit 1 if there were any."""
    settings = _settings()
    store = Store.open(settings.db_path)
    failed = 0
    try:
        for task_id in task_ids:
            try:
                task = actions.close(store, task_id, status)
            except (TaskNotFound, TaskStateError) as exc:
                failed += 1
                message = f"No task #{task_id}." if isinstance(exc, TaskNotFound) else str(exc)
                typer.secho(message, fg="red", err=True)
                continue
            typer.echo(f"#{task.id} {status}: {task.title}")
    finally:
        store.close()
    if failed:
        raise typer.Exit(1)


TaskId = Annotated[int, typer.Argument(help="Task number from `assistant tasks`.")]
TaskIds = Annotated[list[int], typer.Argument(help="Task numbers from `assistant tasks`.")]


class TaskKindChoice(StrEnum):
    reply = "reply"
    action = "action"
    both = "both"


@app.command()
def done(task_ids: TaskIds) -> None:
    """Mark one or more tasks done by hand."""
    _close(task_ids, "done")


@app.command()
def dismiss(
    task_ids: Annotated[
        list[int] | None,
        typer.Argument(help="Task numbers from `assistant tasks`.", show_default=False),
    ] = None,
    before: Annotated[
        datetime | None,
        typer.Option(
            "--before",
            formats=["%Y-%m-%d"],
            help="Dismiss every open or drafted task from mail received before this date "
            "(YYYY-MM-DD, local time), e.g. to clear the backfill.",
        ),
    ] = None,
    kind: Annotated[
        list[TaskKindChoice] | None,
        typer.Option("--kind", help="With --before: only tasks of this kind (repeatable)."),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="With --before: don't ask first.")] = False,
) -> None:
    """Mark tasks as not real tasks: by number, or all from before a date (--before).

    Their local drafts are dropped, so they never reach Outlook. `assistant reopen <id>` brings
    one back.
    """
    if task_ids and before is not None:
        typer.secho("Give task numbers or --before, not both.", fg="red", err=True)
        raise typer.Exit(2)
    if before is None:
        if kind or yes:
            typer.secho("--kind and --yes go with --before.", fg="red", err=True)
            raise typer.Exit(2)
        if not task_ids:
            typer.secho("Give one or more task numbers, or --before DATE.", fg="red", err=True)
            raise typer.Exit(2)
        _close(task_ids, "dismissed")
        return

    day = before.date().isoformat()
    cutoff = before.astimezone()  # midnight, local time
    kinds = [k.value for k in kind] if kind else None
    of_kind = f" of kind {', '.join(kinds)}" if kinds else ""
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        ids = store.active_tasks_received_before(cutoff, kinds)
        if not ids:
            typer.echo(f"No open or drafted tasks{of_kind} from mail received before {day}.")
            return
        question = (
            f"Dismiss {len(ids)} open or drafted task(s){of_kind} from mail received before "
            f"{day}? Their local drafts are dropped."
        )
        if not yes and not typer.confirm(question, default=False):
            typer.echo("Nothing changed.")
            return
        closed = store.close_tasks(ids, "dismissed", f"dismissed in bulk: mail before {day}")
    finally:
        store.close()
    typer.echo(
        f"Dismissed {closed} task(s). `assistant tasks` lists the rest; "
        "`assistant reopen <id>` brings one back."
    )


@app.command()
def redraft(task_id: TaskId) -> None:
    """Ask for a new reply draft for a task, on the next `run`.

    For a task whose draft you deleted in Outlook, or that was never drafted again after a
    send, this drafts it anew. If the task's draft is live, it is refreshed in place instead;
    a draft you edited in Outlook is never overwritten (delete it there first).
    """
    settings = _settings()
    store = Store.open(settings.db_path)
    try:
        task, live = actions.redraft(store, task_id)
    except (TaskNotFound, TaskStateError) as exc:
        message = f"No task #{task_id}." if isinstance(exc, TaskNotFound) else str(exc)
        typer.secho(message, fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        store.close()
    if live is None:
        typer.echo(f"#{task.id} will get a new draft on the next run: {task.title}")
    elif live.in_outlook:
        typer.echo(
            f"#{task.id}: draft #{live.id} is refreshed on the next run. If you edited it in "
            "Outlook it is left alone; delete it there for a new one."
        )
    else:
        typer.echo(f"#{task.id}: draft #{live.id} is rewritten on the next run.")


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
        done = actions.reopen(store, settings.evalset_dir, task_id, verdict.value)
    except (TaskNotFound, TaskStateError) as exc:
        message = f"No task #{task_id}." if isinstance(exc, TaskNotFound) else str(exc)
        typer.secho(message, fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        store.close()
    typer.echo(f"#{done.task.id} reopened: {done.task.title}")
    if done.logged is not None:
        typer.echo(f"Logged for the resolve eval as {done.logged} (was {done.was}).")


# -- review page (Phase 5a) ------------------------------------------------------------------

WEB_HOST = "127.0.0.1"  # never another address: the page shows mail


@app.command()
def web(
    port: Annotated[
        int | None,
        typer.Option(min=1024, max=65535, help="Port on 127.0.0.1 (default ASSISTANT_WEB_PORT)."),
    ] = None,
) -> None:
    """Serve the review page on http://127.0.0.1:<port> until Ctrl+C.

    Tasks with their threads, drafts and sources; done, dismiss, reopen and redraft; one-click
    draft ratings and research comparisons; health and eval pages. It listens on 127.0.0.1
    only, refuses other host names and cross-site posts, and runs alongside `assistant run`.
    """
    import uvicorn

    from assistant.web.app import create_app

    settings = _settings()
    chosen = port or settings.web_port
    Store.open(settings.db_path).close()  # apply any schema migration before serving
    typer.echo(f"Review page: http://{WEB_HOST}:{chosen}/  (Ctrl+C to stop)")
    uvicorn.run(
        create_app(settings, port=chosen),
        host=WEB_HOST,
        port=chosen,
        proxy_headers=False,
        server_header=False,
        log_level="warning",
    )


# -- service (Phase 5c) ---------------------------------------------------------------------


def _windows_only() -> None:
    if sys.platform != "win32":
        typer.secho("The service uses Windows Task Scheduler; run it on Windows.", fg="red")
        raise typer.Exit(1)


@service_app.command("run")
def service_run() -> None:
    """Start llama-server (if configured), then the poller and the review page, and keep them
    running until stopped. The scheduled task runs this with no window; logs: data/logs/."""
    settings = _settings()
    configure_service_logging(settings.logs_dir)
    probe = httpx.Client(timeout=5.0)

    def llama_healthy() -> bool:
        try:
            return probe.get(f"{settings.llm_base_url.rstrip('/')}/health").status_code == 200
        except httpx.TransportError:
            return False

    job = KillOnCloseJob() if sys.platform == "win32" else None
    supervisor = Supervisor(
        assistant_children(),
        settings.logs_dir,
        llama=(
            ChildSpec("llama-server", settings.llama_server_command)
            if settings.llama_server_command
            else None
        ),
        llama_healthy=llama_healthy,
        job=job,
    )
    stop = threading.Event()
    typer.echo(f"Service running; logs in {settings.logs_dir}. Ctrl+C to stop.")
    try:
        supervisor.run(stop)
    except KeyboardInterrupt:
        stop.set()
    finally:
        probe.close()


@service_app.command("install")
def service_install(
    print_only: Annotated[
        bool, typer.Option("--print", help="Print the task definition; install nothing.")
    ] = False,
) -> None:
    """Create the scheduled task that runs `assistant service run` at your logon, as you."""
    settings = _settings()
    try:
        xml = schedtask.task_xml(
            user=schedtask.current_user(),
            pythonw=schedtask.windowless_python(),
            workdir=Path.cwd(),
        )
    except schedtask.ServiceError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    if print_only:
        typer.echo(xml)
        return
    _windows_only()
    if not settings.llama_server_command:
        typer.echo(
            "Note: ASSISTANT_LLAMA_SERVER_COMMAND is empty, so llama-server is not started "
            "for you; start it yourself after logon."
        )
    try:
        schedtask.install(settings.data_dir / "service-task.xml", xml)
    except schedtask.ServiceError as exc:
        typer.secho(f"Could not create the task: {exc}", fg="red", err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        f"Scheduled task {schedtask.TASK_NAME!r} created: it starts at your next logon. "
        "Start it now with `assistant service start`."
    )


@service_app.command("uninstall")
def service_uninstall() -> None:
    """Remove the scheduled task (stop it first with `assistant service stop`)."""
    _windows_only()
    _task_call(schedtask.uninstall, f"Scheduled task {schedtask.TASK_NAME!r} removed.")


@service_app.command("start")
def service_start() -> None:
    """Start the scheduled task now, without logging off and on."""
    _windows_only()
    _task_call(schedtask.start, "Started. Logs: data/logs/.")


@service_app.command("stop")
def service_stop() -> None:
    """Stop the scheduled task and everything it started (e.g. before `git pull`)."""
    _windows_only()
    _task_call(schedtask.stop, "Stopped.")


def _task_call(action: Callable[[], None], done_message: str) -> None:
    try:
        action()
    except schedtask.ServiceError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    typer.echo(done_message)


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


# -- eval rate (Phase 3) ---------------------------------------------------------------------


def _ask_score() -> int | Literal["s", "q"]:
    typer.echo("1 poor ... 5 send as is (after filling placeholders)   s skip   q quit")
    while True:
        choice = typer.prompt("Score").strip().lower()
        if choice in {"s", "q"}:
            return choice  # type: ignore[return-value]
        if choice.isdigit() and int(choice) in SCORES:
            return int(choice)
        typer.echo("Choose 1-5, s or q.")


def _print_draft_summary(settings: Settings) -> bool:
    ratings = list(load_ratings(ratings_path(settings.evalset_dir)).values())
    m = draft_metrics([(r.score, f"{r.model}  {r.prompt or '-'}") for r in ratings])
    typer.echo(f"ratings: {m.ratings}")
    if not ratings:
        return False
    for check in m.checks():
        value = "-" if check.value is None else f"{check.value:.3f}"
        verdict = "PASS" if check.passed else "FAIL"
        typer.secho(
            f"  {verdict}  {check.name:<40}{value:>8}  (target >= {check.target:g})",
            fg="green" if check.passed else "red",
        )
    mean = "-" if m.mean_score is None else f"{m.mean_score:.2f}"
    spread = ", ".join(f"{s}: {m.scores.get(s, 0)}" for s in SCORES)
    typer.echo(f"  mean score {mean}; scores {spread}")
    typer.echo("by model and prompt:")
    for g in m.groups:
        share = "-" if g.good_share is None else f"{g.good_share:.3f}"
        typer.echo(f"  {g.name}: {g.ratings} rated, {share} rated 4 or 5")
    return m.passed


@eval_app.command("rate")
def eval_rate(
    count: Annotated[int, typer.Option(min=1, help="Drafts to rate this session.")] = 10,
    seed: Annotated[int | None, typer.Option(help="Sampling seed.")] = None,
    summary: Annotated[
        bool, typer.Option("--summary", help="Only print the draft-quality metric.")
    ] = False,
) -> None:
    """Rate reply drafts 1-5, blind, then print the share rated 4 or 5 (target 0.60).

    Shows each draft's tasks, the last three thread messages and the draft text, without the
    model name. Scores go to data/evalset/draft_ratings.jsonl. A refreshed draft can be rated
    again. Exits non-zero when the target is not met.
    """
    settings = _settings()
    if not summary:
        path = ratings_path(settings.evalset_dir)
        ratings = load_ratings(path)
        store = Store.open(settings.db_path)
        try:
            cases = rating_candidates(store, set(ratings), count, seed=seed)
            typer.echo(f"{len(ratings)} draft(s) rated so far; {len(cases)} to show.")
            added = 0
            for draft in cases:
                typer.echo("=" * 78)
                typer.echo(render_draft_case(store, draft))
                typer.echo("-" * 78)
                score = _ask_score()
                if score == "q":
                    break
                if score == "s":
                    continue
                append_rating(path, rating_for(draft, score))
                added += 1
        finally:
            store.close()
        typer.echo(f"Saved {added} rating(s) to {path}.")
    if not _print_draft_summary(settings):
        raise typer.Exit(1)


# -- eval research (Phase 4) -----------------------------------------------------------------


def _print_research_summary(settings: Settings) -> bool:
    ratings = list(load_pair_ratings(pair_ratings_path(settings.evalset_dir)).values())
    pairs = load_pairs(pairs_path(settings.evalset_dir))
    c = compare(ratings)

    def fmt(value: float | None) -> str:
        return "-" if value is None else f"{value:.2f}"

    typer.echo(f"pairs: {len(pairs)} generated, {c.pairs} rated")
    if not c.pairs:
        return False
    typer.echo(f"  mean score   with research {fmt(c.mean_with)}   without {fmt(c.mean_without)}")
    typer.echo(f"  rated 4 or 5 with research {fmt(c.good_with)}   without {fmt(c.good_without)}")
    typer.echo(f"  research better {c.wins}, same {c.ties}, worse {c.losses}")
    if not c.enough:
        typer.secho(f"  not enough yet: rate at least {MIN_PAIRS} pairs", fg="yellow")
        return False
    verdict = "PASS" if c.passed else "FAIL"
    typer.secho(
        f"  {verdict}  drafts with research score higher than without",
        fg="green" if c.passed else "red",
    )
    return c.passed


def _generate_research_pairs(
    settings: Settings, count: int, seed: int | None, device_code: bool
) -> None:
    path = pairs_path(settings.evalset_dir)
    done = {p.conversation_id for p in load_pairs(path)}
    store = Store.open(settings.db_path)
    made = failed = 0
    try:
        candidates = [
            (conv, ids)
            for conv, ids in store.research_eval_conversations().items()
            if conv not in done
        ]
        random.Random(seed).shuffle(candidates)  # noqa: S311 - sampling, not security
        candidates = candidates[:count]
        typer.echo(f"{len(candidates)} conversation(s) with research to draft twice.")
        if not candidates:
            return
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
                llm.ensure_healthy()
                drafter = DraftProcessor(
                    store, llm, outlook=None, style_examples=settings.style_examples
                )
                for conv, ids in candidates:
                    tasks = [t for t in (store.get_task(i) for i in ids) if t is not None]
                    try:
                        with_out, with_q, hits = drafter.generate(
                            conv, tasks, research=True, ref_id=f"eval-research:{conv}:with"
                        )
                        without_out, without_q, _ = drafter.generate(
                            conv, tasks, research=False, ref_id=f"eval-research:{conv}:without"
                        )
                    except LLMCallFailed:
                        failed += 1
                        continue
                    append_pair(
                        path,
                        ResearchPair(
                            conversation_id=conv,
                            task_ids=[t.id for t in tasks],
                            hits=hits,
                            cited=len(set(with_out.output.sources_used)),
                            with_text=with_out.output.body,
                            without_text=without_out.output.body,
                            with_questions=with_q,
                            without_questions=without_q,
                            model=with_out.model,
                            prompt=with_out.prompt_version,
                        ),
                    )
                    made += 1
            finally:
                llm.close()
    except LLMUnavailable as exc:
        raise _fail(Exception(f"{exc}. Start llama-server first."), 2) from exc
    except GRAPH_ERRORS as exc:
        raise _fail(exc) from exc
    finally:
        store.close()
    typer.echo(f"Saved {made} pair(s) to {path}" + (f"; {failed} failed." if failed else "."))


@eval_app.command("research")
def eval_research(
    generate: Annotated[
        int | None,
        typer.Option(
            "--generate",
            min=1,
            help="Draft up to N researched conversations twice (with and without research). "
            "Prints counts only.",
        ),
    ] = None,
    count: Annotated[int, typer.Option(min=1, help="Pairs to rate this session.")] = 10,
    seed: Annotated[int | None, typer.Option(help="Sampling seed.")] = None,
    summary: Annotated[
        bool, typer.Option("--summary", help="Only print the comparison. Counts only.")
    ] = False,
    device_code: DeviceCode = False,
) -> None:
    """Compare drafts with and without research on the same threads (Phase 4).

    Without options: rate generated pairs blind, as drafts A and B in a random order, 1-5 each,
    then print the comparison. Exits non-zero until at least 10 pairs are rated and drafts with
    research score higher on average.
    """
    settings = _settings()
    if generate is not None:
        _generate_research_pairs(settings, generate, seed, device_code)
        return
    if not summary:
        rated_path = pair_ratings_path(settings.evalset_dir)
        rated = load_pair_ratings(rated_path)
        cases = unrated_pairs(
            load_pairs(pairs_path(settings.evalset_dir)), set(rated), count, seed=seed
        )
        typer.echo(f"{len(rated)} pair(s) rated so far; {len(cases)} to show.")
        store = Store.open(settings.db_path)
        added = 0
        try:
            for pair in cases:
                with_first = random.random() < 0.5  # noqa: S311 - blinding, not security
                first, second = (
                    (pair.with_text, pair.without_text)
                    if with_first
                    else (pair.without_text, pair.with_text)
                )
                typer.echo("=" * 78)
                typer.echo(render_pair(store, pair, first, second))
                typer.echo("Draft A:")
                score_a = _ask_score()
                if score_a == "q":
                    break
                if score_a == "s":
                    continue
                typer.echo("Draft B:")
                score_b = _ask_score()
                if score_b == "q":
                    break
                if score_b == "s":
                    continue
                score_with, score_without = (score_a, score_b) if with_first else (score_b, score_a)
                append_pair_rating(
                    rated_path,
                    PairRating(
                        pair_id=pair.pair_id,
                        score_with=score_with,
                        score_without=score_without,
                        with_shown_first=with_first,
                    ),
                )
                added += 1
        finally:
            store.close()
        typer.echo(f"Saved {added} rating(s) to {rated_path}.")
    if not _print_research_summary(settings):
        raise typer.Exit(1)
