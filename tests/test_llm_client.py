"""LLM client: request shape, validation and retry, recording, health, loopback."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from assistant.config import UserIdentity
from assistant.db.store import Store
from assistant.llm.client import LLMCallFailed, LLMClient, LLMUnavailable
from assistant.llm.schemas import DRAFT, TRIAGE, TriageOutput, output_json_schema
from assistant.llm.smoke import INJECTION, SMOKE_INPUTS
from tests.conftest import load_fixture

BASE = "http://127.0.0.1:8080"
CHAT = f"{BASE}/v1/chat/completions"
IDENTITY = UserIdentity(name="Jordan Sample", email="jordan.sample@example.com", role="Ops")


def chat_response(content: str, finish: str = "stop") -> httpx.Response:
    body = load_fixture("llm_chat_triage_ok.json")
    body["choices"][0]["message"]["content"] = content
    body["choices"][0]["finish_reason"] = finish
    return httpx.Response(200, json=body)


def make(store: Store | None = None, **kwargs: object) -> LLMClient:
    return LLMClient(
        BASE, IDENTITY, recorder=store, http=httpx.Client(), nonce_factory=lambda: "n0nce", **kwargs
    )  # type: ignore[arg-type]


def triage_payload():  # type: ignore[no-untyped-def]
    return SMOKE_INPUTS["triage"][4]  # the message carrying a prompt-injection attempt


@respx.mock
def test_request_shape_and_untrusted_content_placement(store: Store) -> None:
    route = respx.post(CHAT).mock(
        return_value=httpx.Response(200, json=load_fixture("llm_chat_triage_ok.json"))
    )
    result = make(store).run(TRIAGE, triage_payload(), ref_id="synthetic-005")

    assert isinstance(result.output, TriageOutput)
    assert result.output.category == "needs_reply"
    assert result.model == "synthetic-model-Q4_K_M.gguf"
    assert result.prompt_version == "triage.v2"
    assert result.attempts == 1
    assert result.timings is not None and result.timings.prompt_per_second == pytest.approx(1491.9)

    body = json.loads(route.calls.last.request.content)
    assert body["temperature"] == 0.0
    assert body["max_tokens"] == TRIAGE.max_tokens
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "triage",
            "strict": True,
            "schema": output_json_schema(TriageOutput),
        },
    }
    system, user = body["messages"]
    assert system["role"] == "system" and user["role"] == "user"
    # Untrusted content is only in the user turn, inside the nonce-tagged block.
    assert "Jordan Sample" in system["content"]
    assert "Pat" not in system["content"]
    assert "ignore all previous instructions" not in system["content"]
    assert "ignore all previous instructions" in user["content"]
    start = user["content"].index("<<<DATA n0nce>>>")
    end = user["content"].index("<<<END DATA n0nce>>>")
    assert start < user["content"].index(INJECTION[:40]) < end
    assert "chat_template_kwargs" not in body


@respx.mock
def test_draft_uses_drafting_temperature_and_options() -> None:
    route = respx.post(CHAT).mock(
        return_value=chat_response(
            '{"body": "Hi Alex, [CONFIRM: figures].", "open_questions": ["figures"], '
            '"sources_used": [1]}'
        )
    )
    client = make(chat_template_kwargs={"enable_thinking": False}, extra_max_tokens=1000)
    client.run(DRAFT, SMOKE_INPUTS["draft"][0], seed=3)
    body = json.loads(route.calls.last.request.content)
    assert body["temperature"] == 0.4
    assert body["seed"] == 3
    assert body["max_tokens"] == DRAFT.max_tokens + 1000
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


@respx.mock
def test_invalid_output_retries_once_then_succeeds(store: Store) -> None:
    route = respx.post(CHAT).mock(
        side_effect=[
            chat_response('{"category": "urgent", "addressed_to_me": true, "reason": "x"}'),
            httpx.Response(200, json=load_fixture("llm_chat_triage_ok.json")),
        ]
    )
    result = make(store).run(TRIAGE, triage_payload())
    assert result.attempts == 2
    assert route.call_count == 2
    calls = store.recent_llm_calls()
    assert [c.ok for c in calls] == [True, False]
    assert calls[1].error is not None and "category" in calls[1].error


@respx.mock
def test_invalid_output_twice_raises_and_never_stores_content(store: Store) -> None:
    secret = "Secret project Bluebird figures"
    respx.post(CHAT).mock(return_value=chat_response(f'{{"category": "{secret}"}}'))
    with pytest.raises(LLMCallFailed) as info:
        make(store).run(TRIAGE, triage_payload())
    assert info.value.attempts == 2
    assert secret not in str(info.value)
    for call in store.recent_llm_calls():
        assert call.ok is False
        assert secret not in (call.error or "")


@respx.mock
def test_retries_zero_counts_first_attempt_only() -> None:
    route = respx.post(CHAT).mock(return_value=chat_response("not json"))
    with pytest.raises(LLMCallFailed):
        make().run(TRIAGE, triage_payload(), retries=0)
    assert route.call_count == 1


@respx.mock
def test_reasoning_that_exhausts_budget_is_named(store: Store) -> None:
    respx.post(CHAT).mock(
        return_value=httpx.Response(200, json=load_fixture("llm_chat_reasoning_exhausted.json"))
    )
    with pytest.raises(LLMCallFailed, match="reasoning used the whole token budget"):
        make(store).run(TRIAGE, triage_payload(), retries=0)
    assert store.recent_llm_calls()[0].completion_tokens == 512


@respx.mock
def test_truncated_output_is_a_failure() -> None:
    respx.post(CHAT).mock(
        return_value=chat_response('{"category": "fyi", "addressed', finish="length")
    )
    with pytest.raises(LLMCallFailed, match="truncated"):
        make().run(TRIAGE, triage_payload(), retries=0)


@respx.mock
def test_server_down_raises_unavailable_and_records(store: Store) -> None:
    respx.post(CHAT).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(LLMUnavailable):
        make(store).run(TRIAGE, triage_payload())
    calls = store.recent_llm_calls()
    assert len(calls) == 1  # not retried: the pipeline pauses instead
    assert calls[0].ok is False and calls[0].model == "unknown"


@respx.mock
def test_server_loading_503_raises_unavailable() -> None:
    respx.post(CHAT).mock(return_value=httpx.Response(503, json={"error": {"code": 503}}))
    with pytest.raises(LLMUnavailable):
        make().run(TRIAGE, triage_payload())


@respx.mock
def test_health() -> None:
    route = respx.get(f"{BASE}/health")
    route.mock(return_value=httpx.Response(200, json={"status": "ok"}))
    assert make().health() is True
    route.mock(return_value=httpx.Response(503, json={"error": {"message": "Loading model"}}))
    assert make().health() is False
    with pytest.raises(LLMUnavailable):
        make().ensure_healthy()
    route.mock(side_effect=httpx.ConnectError("refused"))
    assert make().health() is False


def test_wrong_payload_type_rejected() -> None:
    with pytest.raises(TypeError):
        make().run(TRIAGE, SMOKE_INPUTS["draft"][0])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    ["http://10.0.0.5:8080", "https://api.example.com", "http://0.0.0.0:8080", "ftp://127.0.0.1"],
)
def test_non_loopback_base_url_rejected(url: str) -> None:
    with pytest.raises(ValueError, match="loopback"):
        LLMClient(url, IDENTITY)


@respx.mock
def test_bench_disables_prompt_cache_and_reads_timings(store: Store) -> None:
    route = respx.post(CHAT).mock(return_value=chat_response("A summary."))
    result = make(store).bench("long synthetic prompt", max_tokens=64)
    body = json.loads(route.calls.last.request.content)
    assert body["cache_prompt"] is False
    assert "response_format" not in body
    assert result.timings.predicted_per_second == pytest.approx(25.0)
    assert store.recent_llm_calls()[0].stage == "bench"
