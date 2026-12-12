"""CLI commands, the llm-check runner and configuration."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from assistant import cli
from assistant.config import Settings, find_unknown_settings
from assistant.db.store import Store
from assistant.graph.auth import Authenticator
from assistant.llm.smoke import SMOKE_INPUTS
from tests.conftest import load_fixture

BASE = "http://127.0.0.1:8080"
runner = CliRunner()

VALID_OUTPUT: dict[str, dict[str, Any]] = {
    "triage": {"category": "needs_reply", "addressed_to_me": True, "reason": "Asks for figures."},
    "extract": {"tasks": []},
    "resolve": {"resolved": "yes", "note": "Answered."},
    "plan_research": {"queries": [{"entity": "file", "text": "onboarding guide"}]},
    "draft": {
        "body": "Hi Alex, [CONFIRM: figures].",
        "open_questions": ["figures"],
        "sources_used": [],
    },
}


def chat_reply(request: httpx.Request) -> httpx.Response:
    stage = json.loads(request.content)["response_format"]["json_schema"]["name"]
    body = load_fixture("llm_chat_triage_ok.json")
    body["choices"][0]["message"]["content"] = json.dumps(VALID_OUTPUT[stage])
    return httpx.Response(200, json=body)


# -- llm-check -------------------------------------------------------------------------------


@respx.mock
def test_llm_check_passes_and_records(tmp_path: Path) -> None:
    respx.get(f"{BASE}/health").mock(return_value=httpx.Response(200, json={"status": "ok"}))
    route = respx.post(f"{BASE}/v1/chat/completions").mock(side_effect=chat_reply)
    result = runner.invoke(cli.app, ["llm-check", "--runs", "20"])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output
    for stage in VALID_OUTPUT:
        assert re.search(rf"^{stage}\s+20/20\s+0\b", result.output, re.M), stage
    assert route.call_count == 100

    store = Store.open(tmp_path / "data" / "assistant.db")
    assert len(store.recent_llm_calls(limit=500)) == 100
    store.close()


@respx.mock
def test_llm_check_cycles_inputs_and_disables_retry() -> None:
    respx.get(f"{BASE}/health").mock(return_value=httpx.Response(200))
    seen: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        user = json.loads(request.content)["messages"][1]["content"]
        seen.append(re.search(r'"message_id": "([^"]+)"', user).group(1))
        body = load_fixture("llm_chat_triage_ok.json")
        body["choices"][0]["message"]["content"] = "not json"  # every attempt fails
        return httpx.Response(200, json=body)

    respx.post(f"{BASE}/v1/chat/completions").mock(side_effect=reply)
    result = runner.invoke(
        cli.app, ["llm-check", "--runs", "10", "--stage", "triage", "--no-record"]
    )
    assert result.exit_code == 1
    assert "FAIL" in result.output
    assert re.search(r"^triage\s+0/10\s+10\b", result.output, re.M)
    assert len(seen) == 10  # one call per run: no retries
    assert len(set(seen)) == len(SMOKE_INPUTS["triage"])


@respx.mock
def test_llm_check_server_down_exits_2() -> None:
    respx.get(f"{BASE}/health").mock(side_effect=httpx.ConnectError("refused"))
    result = runner.invoke(cli.app, ["llm-check", "--no-record"])
    assert result.exit_code == 2


def test_llm_check_unknown_stage() -> None:
    result = runner.invoke(cli.app, ["llm-check", "--stage", "summarise", "--no-record"])
    assert result.exit_code == 2


@respx.mock
def test_llm_check_bench_reports_tokens_per_second() -> None:
    respx.get(f"{BASE}/health").mock(return_value=httpx.Response(200))

    def tokenize(request: httpx.Request) -> httpx.Response:
        content = json.loads(request.content)["content"]
        return httpx.Response(200, json={"tokens": list(range(len(content) // 4))})

    respx.post(f"{BASE}/tokenize").mock(side_effect=tokenize)
    route = respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=load_fixture("llm_chat_triage_ok.json"))
    )
    result = runner.invoke(
        cli.app, ["llm-check", "--bench-only", "--bench-runs", "2", "--no-record"]
    )
    assert result.exit_code == 0, result.output
    assert "1491.9 tok/s" in result.output
    assert "25.0 tok/s" in result.output
    sent = json.loads(route.calls.last.request.content)["messages"][0]["content"]
    assert len(sent) // 4 >= 2000  # sized to at least the 2,000-token target


# -- whoami ----------------------------------------------------------------------------------


@respx.mock
def test_whoami_prints_name_and_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_TENANT_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("ASSISTANT_CLIENT_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setattr(cli, "build_token_cache", lambda path, allow_plaintext: None)
    monkeypatch.setattr(Authenticator, "token", lambda self, **kw: "synthetic-token")
    monkeypatch.setattr(Authenticator, "token_silent", lambda self: "synthetic-token")
    monkeypatch.setattr(
        Authenticator,
        "__init__",
        lambda self, tenant_id, client_id, token_cache=None, scopes=(): None,
    )
    respx.get("https://graph.microsoft.com/v1.0/me").mock(
        return_value=httpx.Response(200, json=load_fixture("graph_me.json"))
    )
    result = runner.invoke(cli.app, ["whoami"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "Jordan Sample <jordan.sample@example.com>"


def test_whoami_without_app_registration_explains() -> None:
    result = runner.invoke(cli.app, ["whoami"])
    assert result.exit_code == 1
    assert "ASSISTANT_TENANT_ID" in result.output


# -- config ----------------------------------------------------------------------------------


def test_settings_defaults_and_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings()
    assert s.llm_base_url == "http://127.0.0.1:8080"
    assert s.poll_interval_s == 120
    assert s.allow_plaintext_token_cache is False
    monkeypatch.setenv("ASSISTANT_LLM_BASE_URL", "http://localhost:8080/")
    assert Settings().llm_base_url == "http://localhost:8080"
    monkeypatch.setenv("ASSISTANT_LLM_BASE_URL", "http://192.168.1.20:8080")
    with pytest.raises(ValueError, match="loopback"):
        Settings()


def test_chat_template_kwargs_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS", '{"enable_thinking": false}')
    assert Settings().llm_chat_template_kwargs == {"enable_thinking": False}


def test_non_loopback_llm_url_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_LLM_BASE_URL", "https://api.example.com")
    result = runner.invoke(cli.app, ["llm-check", "--no-record"])
    assert result.exit_code == 2


# The working directory is tmp_path (see conftest), so these .env files are synthetic and local.
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('{"reasoning_effort": "low"}', {"reasoning_effort": "low"}),
        ("'{\"enable_thinking\": false}'", {"enable_thinking": False}),
        ('{"reasoning_effort": "low"}  # gpt-oss', {"reasoning_effort": "low"}),
        ("", {}),
        ("{}", {}),
    ],
)
def test_chat_template_kwargs_from_dotenv(tmp_path: Path, line: str, expected: dict) -> None:
    (tmp_path / ".env").write_text(f"ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={line}\n", encoding="utf-8")
    assert Settings().llm_chat_template_kwargs == expected


@pytest.mark.parametrize(
    ("line", "hint"),
    [
        ("{“reasoning_effort”: “low”}", "curly quotes"),
        ("{'reasoning_effort': 'low'}", "single quotes"),
        ('["low"]', "JSON object"),
        ("reasoning_effort=low", "JSON object"),
    ],
)
def test_bad_chat_template_kwargs_explains(tmp_path: Path, line: str, hint: str) -> None:
    (tmp_path / ".env").write_text(f"ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={line}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=hint):
        Settings()
    result = runner.invoke(cli.app, ["llm-check", "--no-record"])
    assert result.exit_code == 2
    assert hint in result.output


# -- unknown-setting warnings ----------------------------------------------------------------


def test_unknown_dotenv_key_is_reported_with_suggestion(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        'ASSISTANT_LLM_CHAT_TEMPLATE_KWARG={"enable_thinking": false}\n'
        "ASSISTANT_TENANT_ID=t\n"
        "assistant_client_id=c\n"  # lower case is accepted by the loader, so not unknown
        "LLAMA_MODEL_PATH=models/x.gguf\n"  # informational key from .env.example
        "ASISTANT_DATA_DIR=data\n",  # typo in the prefix
        encoding="utf-8",
    )
    unknown = find_unknown_settings(environ={})
    assert [(u.key, u.source) for u in unknown] == [
        ("ASISTANT_DATA_DIR", ".env"),
        ("ASSISTANT_LLM_CHAT_TEMPLATE_KWARG", ".env"),
    ]
    by_key = {u.key: u.suggestion for u in unknown}
    assert by_key["ASSISTANT_LLM_CHAT_TEMPLATE_KWARG"] == "ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS"
    assert by_key["ASISTANT_DATA_DIR"] == "ASSISTANT_DATA_DIR"


def test_unknown_environment_variable_is_reported() -> None:
    unknown = find_unknown_settings(
        environ={"ASSISTANT_LLM_EXTRA_TOKENS": "1024", "ASSISTANT_DATA_DIR": "d", "PATH": "/bin"}
    )
    assert [(u.key, u.source, u.suggestion) for u in unknown] == [
        ("ASSISTANT_LLM_EXTRA_TOKENS", "environment", "ASSISTANT_LLM_EXTRA_MAX_TOKENS")
    ]


def test_every_env_example_key_is_known() -> None:
    example = Path(__file__).resolve().parents[1] / ".env.example"
    assert find_unknown_settings(env_file=example, environ={}) == []


def test_cli_warns_and_llm_check_shows_options(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        'ASSISTANT_LLM_CHAT_TEMPLATE_KWARG={"enable_thinking": false}\n', encoding="utf-8"
    )
    with respx.mock:
        respx.get(f"{BASE}/health").mock(side_effect=httpx.ConnectError("refused"))
        result = runner.invoke(cli.app, ["llm-check", "--no-record"])
    assert "Warning: ASSISTANT_LLM_CHAT_TEMPLATE_KWARG (in .env) is not a known setting" in (
        result.output
    )
    assert "Did you mean ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS?" in result.output
    assert "chat_template_kwargs: (none); extra max tokens: 0" in result.output


def test_llm_check_shows_configured_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS", '{"enable_thinking": false}')
    with respx.mock:
        respx.get(f"{BASE}/health").mock(side_effect=httpx.ConnectError("refused"))
        result = runner.invoke(cli.app, ["llm-check", "--no-record"])
    assert 'chat_template_kwargs: {"enable_thinking": false}; extra max tokens: 0' in result.output
    assert "Warning" not in result.output


def test_phase1_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings()
    assert (s.backfill_days, s.user_aliases, s.delta_select_unique_body) == (14, [], True)
    assert s.automated_sender_patterns == []  # model judges all mail (triage eval, 2026-12-06)
    monkeypatch.setenv("ASSISTANT_USER_ALIASES", " j.sample@example.com, ,jordan@example.org ")
    monkeypatch.setenv("ASSISTANT_BACKFILL_DAYS", "30")
    s = Settings()
    assert s.user_aliases == ["j.sample@example.com", "jordan@example.org"]
    assert s.backfill_days == 30
    monkeypatch.setenv("ASSISTANT_AUTOMATED_SENDER_PATTERNS", "^noreply@")
    with pytest.raises(ValueError, match="JSON list"):
        Settings()
