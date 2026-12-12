"""httpx wrapper for Microsoft Graph.

Every request passes `allowlist.check_request` before a token is fetched or anything is sent.
Throttling (429) is retried for any method, honouring Retry-After. 503 and 504 are retried only
for requests that are safe to repeat: a 503 does not prove a POST was not processed, and a
repeated createReply would leave a duplicate draft.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from assistant.graph.allowlist import (
    CheckedRequest,
    DraftOwnership,
    TodoOwnership,
    check_request,
    no_owned_drafts,
    no_owned_todo,
)

log = logging.getLogger(__name__)

TokenProvider = Callable[[], str]

THROTTLE_STATUS = 429
TRANSIENT_STATUS = frozenset({503, 504})


class GraphError(Exception):
    """Graph returned an error response."""

    def __init__(
        self, status: int, code: str | None, request_id: str | None, method: str, path: str
    ) -> None:
        super().__init__(
            f"Graph {method} {path} failed: HTTP {status}"
            + (f" {code}" if code else "")
            + (f" (request-id {request_id})" if request_id else "")
        )
        self.status = status
        self.code = code
        self.request_id = request_id


class WritesPaused(GraphError):
    """`assistant pause` is on: a write was refused before it was sent (Phase 5c). Stages treat
    it like a temporary error, so the write is tried again after `assistant resume`."""

    def __init__(self, method: str, path: str) -> None:
        super().__init__(0, "writesPaused", None, method, path)


def never_paused() -> bool:
    return False


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date), or None."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta = (when - (now or datetime.now(UTC))).total_seconds()
    return max(0.0, delta)


def is_retry_safe(checked: CheckedRequest) -> bool:
    """Whether a request may be repeated after a 503/504 or a transport error."""
    if checked.method in ("GET", "PATCH"):  # PATCH sets fields to fixed values: idempotent
        return True
    return not checked.rule.is_write  # e.g. POST /search/query


class GraphClient:
    def __init__(
        self,
        token_provider: TokenProvider,
        *,
        http: httpx.Client | None = None,
        is_owned_draft: DraftOwnership = no_owned_drafts,
        is_owned_todo: TodoOwnership = no_owned_todo,
        writes_paused: Callable[[], bool] = never_paused,
        max_retries: int = 5,
        max_wait_s: float = 120.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token_provider = token_provider
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0), follow_redirects=False)
        self._is_owned_draft = is_owned_draft
        self._is_owned_todo = is_owned_todo
        self._writes_paused = writes_paused
        self._max_retries = max_retries
        self._max_wait_s = max_wait_s
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        wait = retry_after if retry_after is not None else float(2**attempt)
        return min(wait, self._max_wait_s)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send one allow-listed request with retries. Raises ForbiddenGraphRequest or GraphError.

        Query parameters must be part of `url` or `params`; `params` are only allowed on GET,
        which the allow-list enforces because they are merged into the URL before the check.
        """
        if params:
            url = str(httpx.URL(url).copy_merge_params(dict(params)))
        checked = check_request(
            method, url, is_owned_draft=self._is_owned_draft, is_owned_todo=self._is_owned_todo
        )
        if checked.rule.is_write and self._writes_paused():
            log.warning("Graph %s refused: writes are paused", checked.rule.name)
            raise WritesPaused(checked.method, checked.rule.name)

        attempt = 0
        while True:
            req_headers = {"Authorization": f"Bearer {self._token_provider()}"}
            if headers:
                req_headers.update(headers)
            try:
                response = self._http.request(
                    checked.method, checked.url, json=json, headers=req_headers
                )
            except httpx.TransportError as exc:
                if attempt >= self._max_retries or not is_retry_safe(checked):
                    raise
                wait = self._backoff(attempt, None)
                log.warning(
                    "Graph %s %s transport error %s; retry in %.1fs",
                    checked.method,
                    checked.rule.name,
                    type(exc).__name__,
                    wait,
                )
                self._sleep(wait)
                attempt += 1
                continue

            status = response.status_code
            retryable = status == THROTTLE_STATUS or (
                status in TRANSIENT_STATUS and is_retry_safe(checked)
            )
            if retryable and attempt < self._max_retries:
                wait = self._backoff(
                    attempt, parse_retry_after(response.headers.get("Retry-After"))
                )
                log.warning(
                    "Graph %s %s returned %d; retry %d in %.1fs",
                    checked.method,
                    checked.rule.name,
                    status,
                    attempt + 1,
                    wait,
                )
                self._sleep(wait)
                attempt += 1
                continue

            if response.is_success:
                return response
            raise _graph_error(response, checked)

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        data = self.request("GET", url, params=params, headers=headers).json()
        if not isinstance(data, dict):
            raise TypeError("expected a JSON object from Graph")
        return data


def _graph_error(response: httpx.Response, checked: CheckedRequest) -> GraphError:
    code: str | None = None
    try:
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get("error"), dict):
            raw = body["error"].get("code")
            code = raw if isinstance(raw, str) else None
    except ValueError:
        pass
    return GraphError(
        status=response.status_code,
        code=code,
        request_id=response.headers.get("request-id"),
        method=checked.method,
        path=checked.rule.name,
    )


class GraphUser(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    display_name: str | None = Field(default=None, alias="displayName")
    mail: str | None = None
    user_principal_name: str | None = Field(default=None, alias="userPrincipalName")

    @property
    def address(self) -> str | None:
        """Primary SMTP address; `mail` can be empty, so fall back to the UPN."""
        return self.mail or self.user_principal_name


def get_me(client: GraphClient) -> GraphUser:
    data = client.get_json("/me", params={"$select": "displayName,mail,userPrincipalName"})
    return GraphUser.model_validate(data)
