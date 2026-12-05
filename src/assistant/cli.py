"""Command-line entry point: `assistant <command>`."""

from __future__ import annotations

import json
import logging
from typing import Annotated

import typer

from assistant.config import ConfigError, Settings, find_unknown_settings, load_settings
from assistant.db.store import Store
from assistant.graph.auth import Authenticator, AuthError, build_token_cache
from assistant.graph.client import GraphClient, GraphError, get_me
from assistant.llm.check import BenchReport, CheckReport, run_bench, run_llm_check
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import STAGES, Stage
from assistant.llm.smoke import SMOKE_IDENTITY

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Local email assistant (Phase 0: whoami, llm-check).",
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
