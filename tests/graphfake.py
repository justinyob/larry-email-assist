"""A fake Microsoft Graph for the Phase 1 tests, served through respx.

Answers only the GET paths the sync needs, from the synthetic fixtures in tests/fixtures/delta/.
Any non-GET request fails the test: the sync is read-only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import respx

from tests.conftest import FIXTURES, load_fixture

INBOX_ID = "AAMkSyntheticInbox0="
SENT_ID = "AAMkSyntheticSent00="
FOLDER_IDS = {"inbox": INBOX_ID, "sentitems": SENT_ID}
ME = {
    "displayName": "Jordan Sample",
    "mail": "jordan.sample@example.com",
    "userPrincipalName": "jordan.sample@example.onmicrosoft.com",
}

_AGO = re.compile(r"^@(days|hours)_ago:(\d+)$")

# Page key -> fixture file. Keys: (folder, token) where token is "initial" or a state token.
DEFAULT_PAGES: dict[tuple[str, str], str] = {
    ("inbox", "initial"): "delta/inbox_page1.json",
    ("inbox", "inbox-page-2"): "delta/inbox_page2.json",
    ("inbox", "inbox-round-1"): "delta/inbox_round2.json",
    ("sentitems", "initial"): "delta/sentitems_page1.json",
}
DEFAULT_MESSAGES: dict[str, str] = {
    "msg-in-old": "delta/message_old.json",
}
DEFAULT_UNIQUE_BODIES: dict[str, str] = {
    "msg-in-004": "delta/unique_body_004.json",
}

Override = Callable[[httpx.Request], httpx.Response | None]


def relative_dates(value: Any, now: datetime) -> Any:
    if isinstance(value, dict):
        return {k: relative_dates(v, now) for k, v in value.items()}
    if isinstance(value, list):
        return [relative_dates(v, now) for v in value]
    if isinstance(value, str) and (m := _AGO.match(value)):
        stamp = now - timedelta(**{m.group(1): int(m.group(2))})
        return stamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value


class FakeGraph:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(UTC).replace(microsecond=0)
        self.pages = dict(DEFAULT_PAGES)
        self.messages = dict(DEFAULT_MESSAGES)
        self.unique_bodies = dict(DEFAULT_UNIQUE_BODIES)
        self.requests: list[httpx.Request] = []
        # Called first for every request; return a response to override the default.
        self.overrides: list[Override] = []

    def fixture(self, name: str) -> Any:
        return relative_dates(load_fixture(name), self.now)

    def install(self, router: respx.Router | None = None) -> respx.Route:
        target = router if router is not None else respx
        return target.route(host="graph.microsoft.com").mock(side_effect=self.handle)

    # -- dispatch ----------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", f"sync must be read-only, got {request.method}"
        self.requests.append(request)
        for override in self.overrides:
            response = override(request)
            if response is not None:
                return response
        path = request.url.path
        params = request.url.params
        if path == "/v1.0/me":
            return httpx.Response(200, json=ME)
        if m := re.fullmatch(r"/v1\.0/me/mailFolders/(inbox|sentitems)", path):
            return httpx.Response(200, json={"id": FOLDER_IDS[m.group(1)]})
        if "/messages/delta" in path:
            return self._delta(path, params)
        if m := re.fullmatch(r"/v1\.0/me/messages/([^/]+)", path):
            return self._message(m.group(1), params.get("$select", ""))
        return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})

    def _folder(self, path: str) -> str:
        for folder, folder_id in FOLDER_IDS.items():
            if folder_id in path:
                return folder
        raise AssertionError(f"unknown folder in {path}")

    def _delta(self, path: str, params: httpx.QueryParams) -> httpx.Response:
        folder = self._folder(path)
        token = params.get("$skiptoken") or params.get("$deltatoken") or "initial"
        name = self.pages.get((folder, token))
        if name is None:
            if token == "initial":
                raise AssertionError(f"no initial page for {folder}")
            # A round with no changes: same link back.
            link = (
                f"https://graph.microsoft.com/v1.0/me/mailfolders('{FOLDER_IDS[folder]}')"
                f"/messages/delta?$deltatoken={token}"
            )
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": link})
        return httpx.Response(200, json=self.fixture(name))

    def _message(self, message_id: str, select: str) -> httpx.Response:
        if select == "uniqueBody" and message_id in self.unique_bodies:
            return httpx.Response(200, json=self.fixture(self.unique_bodies[message_id]))
        if message_id in self.messages:
            return httpx.Response(200, json=self.fixture(self.messages[message_id]))
        return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})

    # -- inspection --------------------------------------------------------------------------

    def delta_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if "/messages/delta" in r.url.path]


def fail_once(predicate: Callable[[httpx.Request], bool], response: httpx.Response) -> Override:
    """An override that answers the first matching request with `response`."""
    fired = False

    def override(request: httpx.Request) -> httpx.Response | None:
        nonlocal fired
        if not fired and predicate(request):
            fired = True
            return response
        return None

    return override


def token_is(token: str) -> Callable[[httpx.Request], bool]:
    def match(request: httpx.Request) -> bool:
        params = request.url.params
        return token in (params.get("$skiptoken"), params.get("$deltatoken"))

    return match


def error_response(status: int, fixture: str | None = None, **headers: str) -> httpx.Response:
    body = json.loads((FIXTURES / fixture).read_text()) if fixture else {"error": {"code": "x"}}
    return httpx.Response(status, json=body, headers=headers)
