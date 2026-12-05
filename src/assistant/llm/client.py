"""The only path to the language model: llama-server's OpenAI-compatible API on loopback.

- `run()` sends one stage request with the stage's JSON Schema in `response_format`, validates the
  reply with the stage's pydantic model, and retries once on an invalid reply.
- Every attempt is recorded in `llm_calls` (stage, tokens, latency, ok, error) through a recorder.
- `health()` / `ensure_healthy()` check `/health` (200 ready, 503 loading); the pipeline calls
  `ensure_healthy()` before each batch and pauses while the server is down.
- Error strings never contain model output or input content, only error types and locations.

Verified against llama-server b13019: `response_format` {"type": "json_schema", "json_schema":
{"schema": ...}} constrains output; replies carry `usage`, `timings` and `model` (the GGUF path);
reasoning models return thinking in `message.reasoning_content` and apply the grammar after it,
so thinking can exhaust `max_tokens` and leave `content` empty. Per-request
`chat_template_kwargs` (e.g. {"enable_thinking": false} for Qwen3.5) controls that.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from assistant.config import UserIdentity, is_loopback_url
from assistant.db.store import LLMCallRecord
from assistant.llm.prompting import load_prompt, render_system, render_user
from assistant.llm.schemas import StageSpec, output_json_schema

log = logging.getLogger(__name__)


class LLMError(Exception):
    """Base class for language-model failures."""


class LLMUnavailable(LLMError):
    """llama-server is down or still loading. The caller should pause, not skip work."""


class LLMCallFailed(LLMError):
    """Every attempt returned output that was not valid for the stage schema."""

    def __init__(self, stage: str, attempts: int, reason: str) -> None:
        super().__init__(f"{stage}: {attempts} attempt(s) failed; last: {reason}")
        self.stage = stage
        self.attempts = attempts
        self.reason = reason


class Recorder(Protocol):
    def record_llm_call(self, rec: LLMCallRecord) -> int: ...


@dataclass(frozen=True, slots=True)
class Timings:
    prompt_n: int | None = None
    prompt_per_second: float | None = None
    predicted_n: int | None = None
    predicted_per_second: float | None = None
    cache_n: int | None = None

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> Timings | None:
        if not data:
            return None
        return cls(
            prompt_n=data.get("prompt_n"),
            prompt_per_second=data.get("prompt_per_second"),
            predicted_n=data.get("predicted_n"),
            predicted_per_second=data.get("predicted_per_second"),
            cache_n=data.get("cache_n"),
        )


@dataclass(frozen=True, slots=True)
class LLMResult[O: BaseModel]:
    output: O
    model: str
    prompt_version: str
    attempts: int
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    timings: Timings | None = None


@dataclass(frozen=True, slots=True)
class BenchResult:
    model: str
    latency_ms: int
    timings: Timings


@dataclass(slots=True)
class _Attempt:
    model: str = "unknown"
    content: str = ""
    error: str | None = None
    latency_ms: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    timings: Timings | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def summarize_validation_error(exc: ValidationError) -> str:
    """Error types and field locations only; never the offending values."""
    parts = [
        f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['type']}"
        for err in exc.errors(include_input=False, include_url=False, include_context=False)
    ]
    return ("invalid output: " + "; ".join(parts))[:500]


def _model_name(raw: object) -> str:
    return PurePath(raw).name if isinstance(raw, str) and raw else "unknown"


class LLMClient:
    def __init__(
        self,
        base_url: str,
        identity: UserIdentity,
        *,
        recorder: Recorder | None = None,
        http: httpx.Client | None = None,
        timeout_s: float = 300.0,
        chat_template_kwargs: Mapping[str, Any] | None = None,
        extra_max_tokens: int = 0,
        nonce_factory: Callable[[], str] = lambda: secrets.token_hex(8),
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if not is_loopback_url(base_url):
            raise ValueError(f"LLM base URL must be loopback, got {base_url!r}")
        self._base = base_url.rstrip("/")
        self._identity = identity
        self._recorder = recorder
        self._http = http or httpx.Client(timeout=httpx.Timeout(timeout_s, connect=5.0))
        self._chat_template_kwargs = dict(chat_template_kwargs or {})
        self._extra_max_tokens = extra_max_tokens
        self._nonce = nonce_factory
        self._clock = clock

    def close(self) -> None:
        self._http.close()

    # -- health ------------------------------------------------------------------------------

    def health(self) -> bool:
        try:
            response = self._http.get(f"{self._base}/health", timeout=5.0)
        except httpx.TransportError:
            return False
        return response.status_code == 200

    def ensure_healthy(self) -> None:
        if not self.health():
            raise LLMUnavailable(f"llama-server at {self._base} is not ready (/health)")

    # -- structured stage calls --------------------------------------------------------------

    def run[I: BaseModel, O: BaseModel](
        self,
        spec: StageSpec[I, O],
        payload: I,
        *,
        ref_id: str | None = None,
        retries: int = 1,
        temperature: float | None = None,
        seed: int | None = None,
    ) -> LLMResult[O]:
        """Run one stage. Raises LLMCallFailed after 1 + `retries` invalid replies, or
        LLMUnavailable if the server cannot be reached (not retried: the caller pauses)."""
        if not isinstance(payload, spec.input_model):
            raise TypeError(f"{spec.name} expects {spec.input_model.__name__}")
        prompt = load_prompt(spec.name)
        system = render_system(prompt, self._identity)
        schema = output_json_schema(spec.output_model)

        last_error = "no attempt made"
        for attempt in range(1, retries + 2):
            body: dict[str, Any] = {
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": render_user(payload, self._nonce())},
                ],
                "temperature": spec.temperature if temperature is None else temperature,
                "max_tokens": spec.max_tokens + self._extra_max_tokens,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": spec.name, "strict": True, "schema": schema},
                },
            }
            if seed is not None:
                body["seed"] = seed
            if self._chat_template_kwargs:
                body["chat_template_kwargs"] = self._chat_template_kwargs

            result = self._post_chat(body, stage=spec.name, ref_id=ref_id)
            output: O | None = None
            if result.error is None:
                try:
                    output = spec.output_model.model_validate_json(result.content)
                except ValidationError as exc:
                    result.error = summarize_validation_error(exc)
            self._record(spec.name, ref_id, result)
            if output is not None:
                return LLMResult(
                    output=output,
                    model=result.model,
                    prompt_version=prompt.id,
                    attempts=attempt,
                    latency_ms=result.latency_ms,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    timings=result.timings,
                )
            last_error = result.error or "unknown error"
            log.warning(
                "LLM %s ref=%s attempt %d failed: %s", spec.name, ref_id, attempt, last_error
            )
        raise LLMCallFailed(spec.name, retries + 1, last_error)

    # -- benchmarking ------------------------------------------------------------------------

    def tokenize_count(self, text: str) -> int:
        try:
            response = self._http.post(f"{self._base}/tokenize", json={"content": text})
        except httpx.TransportError as exc:
            raise LLMUnavailable(str(exc)) from exc
        response.raise_for_status()
        return len(response.json()["tokens"])

    def bench(
        self, prompt_text: str, *, max_tokens: int = 256, ref_id: str = "bench"
    ) -> BenchResult:
        """One unconstrained completion with the prompt cache off; returns server timings."""
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": prompt_text}],
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "cache_prompt": False,
        }
        if self._chat_template_kwargs:
            body["chat_template_kwargs"] = self._chat_template_kwargs
        result = self._post_chat(body, stage="bench", ref_id=ref_id, require_content=False)
        self._record("bench", ref_id, result)
        if result.error is not None or result.timings is None:
            raise LLMCallFailed("bench", 1, result.error or "no timings in response")
        return BenchResult(model=result.model, latency_ms=result.latency_ms, timings=result.timings)

    # -- internals ---------------------------------------------------------------------------

    def _post_chat(
        self, body: dict[str, Any], *, stage: str, ref_id: str | None, require_content: bool = True
    ) -> _Attempt:
        attempt = _Attempt()
        start = self._clock()
        try:
            response = self._http.post(f"{self._base}/v1/chat/completions", json=body)
        except httpx.TransportError as exc:
            attempt.latency_ms = int((self._clock() - start) * 1000)
            attempt.error = f"transport error: {type(exc).__name__}"
            self._record(stage, ref_id, attempt)
            raise LLMUnavailable(f"llama-server unreachable: {type(exc).__name__}") from exc
        attempt.latency_ms = int((self._clock() - start) * 1000)

        if response.status_code == 503:
            attempt.error = "HTTP 503 (server loading or unavailable)"
            self._record(stage, ref_id, attempt)
            raise LLMUnavailable("llama-server returned 503")
        if not response.is_success:
            attempt.error = f"HTTP {response.status_code}"
            return attempt

        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            attempt.error = "malformed response from server"
            return attempt

        attempt.raw = data
        attempt.model = _model_name(data.get("model"))
        usage = data.get("usage") or {}
        attempt.prompt_tokens = usage.get("prompt_tokens")
        attempt.completion_tokens = usage.get("completion_tokens")
        attempt.timings = Timings.from_json(data.get("timings"))
        attempt.content = message.get("content") or ""

        if require_content and choice.get("finish_reason") == "length":
            if not attempt.content and message.get("reasoning_content"):
                attempt.error = "finish_reason=length: reasoning used the whole token budget"
            else:
                attempt.error = "finish_reason=length: output truncated"
        elif require_content and not attempt.content.strip():
            attempt.error = "empty content"
        return attempt

    def _record(self, stage: str, ref_id: str | None, attempt: _Attempt) -> None:
        if self._recorder is None:
            return
        self._recorder.record_llm_call(
            LLMCallRecord(
                stage=stage,
                ref_id=ref_id,
                model=attempt.model,
                prompt_tokens=attempt.prompt_tokens,
                completion_tokens=attempt.completion_tokens,
                latency_ms=attempt.latency_ms,
                ok=attempt.error is None,
                error=attempt.error,
            )
        )
