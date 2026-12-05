"""Graph client: retries, Retry-After, error mapping, /me."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx

from assistant.graph.client import GraphClient, GraphError, get_me, parse_retry_after
from tests.conftest import load_fixture

ME_URL = "https://graph.microsoft.com/v1.0/me"
MSG = "AAMkAGI2THVSAAA="
CREATE_REPLY = f"https://graph.microsoft.com/v1.0/me/messages/{MSG}/createReply"


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_client(sleep: Sleeps, **kwargs: object) -> GraphClient:
    return GraphClient(lambda: "synthetic-token", http=httpx.Client(), sleep=sleep, **kwargs)  # type: ignore[arg-type]


def test_parse_retry_after_seconds_and_http_date() -> None:
    assert parse_retry_after("10") == 10.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    now = datetime(2026, 11, 2, 9, 30, 0, tzinfo=UTC)
    assert parse_retry_after("Mon, 02 Nov 2026 09:30:30 GMT", now=now) == 30.0
    assert parse_retry_after("Mon, 02 Nov 2026 09:29:00 GMT", now=now) == 0.0


@respx.mock
def test_get_me_sends_select_and_bearer_token() -> None:
    route = respx.get(ME_URL).mock(
        return_value=httpx.Response(200, json=load_fixture("graph_me.json"))
    )
    me = get_me(make_client(Sleeps()))
    assert me.display_name == "Jordan Sample"
    assert me.address == "jordan.sample@example.com"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer synthetic-token"
    assert request.url.params["$select"] == "displayName,mail,userPrincipalName"


@respx.mock
def test_get_me_falls_back_to_upn_when_mail_empty() -> None:
    body = load_fixture("graph_me.json") | {"mail": None}
    respx.get(ME_URL).mock(return_value=httpx.Response(200, json=body))
    assert get_me(make_client(Sleeps())).address == "jordan.sample@example.onmicrosoft.com"


@respx.mock
def test_429_honours_retry_after_then_succeeds() -> None:
    throttled = httpx.Response(
        429, headers={"Retry-After": "7"}, json=load_fixture("graph_throttled.json")
    )
    route = respx.get(ME_URL).mock(
        side_effect=[throttled, throttled, httpx.Response(200, json={"displayName": "x"})]
    )
    sleeps = Sleeps()
    response = make_client(sleeps).request("GET", "/me")
    assert response.status_code == 200
    assert route.call_count == 3
    assert sleeps.calls == [7.0, 7.0]


@respx.mock
def test_429_on_post_is_retried_because_request_was_not_processed() -> None:
    route = respx.post(CREATE_REPLY).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(201, json={}),
        ]
    )
    sleeps = Sleeps()
    assert make_client(sleeps).request("POST", f"/me/messages/{MSG}/createReply").status_code == 201
    assert route.call_count == 2


@respx.mock
def test_503_without_retry_after_uses_exponential_backoff_for_get() -> None:
    route = respx.get(ME_URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(504),
            httpx.Response(503),
            httpx.Response(200, json={}),
        ]
    )
    sleeps = Sleeps()
    make_client(sleeps).request("GET", "/me")
    assert route.call_count == 4
    assert sleeps.calls == [1.0, 2.0, 4.0]


@respx.mock
def test_503_on_create_reply_is_not_retried() -> None:
    """A 503 does not prove the draft was not created; retrying could duplicate it."""
    route = respx.post(CREATE_REPLY).mock(return_value=httpx.Response(503))
    sleeps = Sleeps()
    with pytest.raises(GraphError) as info:
        make_client(sleeps).request("POST", f"/me/messages/{MSG}/createReply")
    assert info.value.status == 503
    assert route.call_count == 1
    assert sleeps.calls == []


@respx.mock
def test_503_on_search_post_is_retried() -> None:
    route = respx.post("https://graph.microsoft.com/v1.0/search/query").mock(
        side_effect=[
            httpx.Response(503, headers={"Retry-After": "2"}),
            httpx.Response(200, json={}),
        ]
    )
    sleeps = Sleeps()
    make_client(sleeps).request("POST", "/search/query", json={"requests": []})
    assert route.call_count == 2
    assert sleeps.calls == [2.0]


@respx.mock
def test_retry_cap_and_max_wait() -> None:
    route = respx.get(ME_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "9999"})
    )
    sleeps = Sleeps()
    with pytest.raises(GraphError) as info:
        make_client(sleeps, max_retries=2, max_wait_s=60.0).request("GET", "/me")
    assert info.value.status == 429
    assert info.value.code is None
    assert route.call_count == 3
    assert sleeps.calls == [60.0, 60.0]


@respx.mock
def test_error_carries_graph_code_and_request_id() -> None:
    respx.get(ME_URL).mock(
        return_value=httpx.Response(
            403,
            headers={"request-id": "req-123"},
            json={"error": {"code": "Authorization_RequestDenied", "message": "denied"}},
        )
    )
    with pytest.raises(GraphError) as info:
        make_client(Sleeps()).request("GET", "/me")
    assert info.value.code == "Authorization_RequestDenied"
    assert info.value.request_id == "req-123"


@respx.mock
def test_transport_error_retried_for_get_only() -> None:
    respx.get(ME_URL).mock(side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json={})])
    sleeps = Sleeps()
    assert make_client(sleeps).request("GET", "/me").status_code == 200

    respx.post(CREATE_REPLY).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(httpx.ReadTimeout):
        make_client(Sleeps()).request("POST", f"/me/messages/{MSG}/createReply")


def test_no_redirects_followed_by_default() -> None:
    client = GraphClient(lambda: "t")
    assert client._http.follow_redirects is False
    client.close()
