"""A fake Microsoft Graph for the pipeline tests, served through respx.

Answers the GET paths the sync needs, from the synthetic fixtures in tests/fixtures/delta/, and
the Phase 3 draft calls: createReplyAll, PATCH of a draft it created, GET of a draft, and the
Drafts folder listing, and Phase 4 search (`POST /search/query`, answered from `searches`).
Any other write fails the test, and so does a PATCH of anything that is
not one of its drafts (the allow-list should have refused it before sending).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import respx

from tests.conftest import FIXTURES, load_fixture

INBOX_ID = "AAMkSyntheticInbox0="
SENT_ID = "AAMkSyntheticSent00="
DRAFTS_ID = "AAMkSyntheticDrafts="
TRASH_ID = "AAMkSyntheticTrash0="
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
QUOTE_MARK = "divRplyFwdMsg"


TODO_LIST_ID = "AAMkTodoListAssistant="
TODO_ROOT = "https://graph.microsoft.com/v1.0/me/todo/lists"


@dataclass
class FakeTodoTask:
    """A To Do task as the fake service holds it. `version` orders changes for delta."""

    id: str
    list_id: str
    payload: dict[str, Any]
    status: str = "notStarted"
    version: int = 0
    deleted: bool = False

    def json(self) -> dict[str, Any]:
        if self.deleted:
            return {"id": self.id, "@removed": {"reason": "deleted"}}
        data = {k: v for k, v in self.payload.items() if k != "linkedResources"}
        links = [
            {"id": f"lr-{self.id}-{i}", **link}
            for i, link in enumerate(self.payload.get("linkedResources", []))
        ]
        return {**data, "id": self.id, "status": self.status, "linkedResources": links}


@dataclass
class FakeDraft:
    id: str
    conversation_id: str
    reply_to: str
    categories: list[str]
    body_html: str
    change_key: str
    created: datetime = field(default_factory=lambda: datetime.now(UTC).replace(microsecond=0))
    is_draft: bool = True
    deleted: bool = False  # gone for good (404)
    trashed: bool = False  # deleted in Outlook: moved to Deleted Items, still found by id
    versions: int = 1

    def touch(self) -> None:
        self.versions += 1
        self.change_key = f"CK-{self.id}-{self.versions}"

    def json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conversationId": self.conversation_id,
            "categories": list(self.categories),
            "createdDateTime": self.created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "isDraft": self.is_draft,
            "changeKey": self.change_key,
            "parentFolderId": TRASH_ID
            if self.trashed
            else (DRAFTS_ID if self.is_draft else SENT_ID),
            "body": {"contentType": "html", "content": self.body_html},
        }


def quote_html(message_id: str) -> str:
    """What the fake's createReplyAll puts in the body: a synthetic native quote."""
    return (
        '<html><head><meta charset="utf-8"></head><body>'
        f'<div id="{QUOTE_MARK}">From: Alex Doe</div>'
        f"<blockquote>Original message {message_id}</blockquote></body></html>"
    )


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
        self.drafts: dict[str, FakeDraft] = {}
        # message id -> conversation id, for the drafts createReplyAll makes.
        self.conversations: dict[str, str] = {}
        # message id -> id createReplyAll gives its draft (else a generated one).
        self.draft_id_for: dict[str, str] = {}
        self.missing_messages: set[str] = set()  # createReplyAll on these returns 404
        # Called first for every request; return a response to override the default.
        self.overrides: list[Override] = []
        # (entityType, queryString) -> searchResponse fixture name, or a status code to fail.
        self.searches: dict[tuple[str, str], str | int] = {}
        # message id -> message JSON, for GET /me/messages/{id} (e.g. a mail search hit).
        self.message_json: dict[str, dict[str, Any]] = {}
        # Phase 5b To Do: list id -> name, tasks by id, a clock that orders their changes.
        self.todo_lists: dict[str, str] = {TODO_LIST_ID: "Assistant"}
        self.todo_tasks: dict[str, FakeTodoTask] = {}
        self.todo_clock = 0
        self.todo_page_size = 50
        self.todo_expired_tokens: set[str] = set()

    def fixture(self, name: str) -> Any:
        return relative_dates(load_fixture(name), self.now)

    def install(self, router: respx.Router | None = None) -> respx.Route:
        target = router if router is not None else respx
        return target.route(host="graph.microsoft.com").mock(side_effect=self.handle)

    # -- dispatch ----------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for override in self.overrides:
            response = override(request)
            if response is not None:
                return response
        path = request.url.path
        params = request.url.params
        if request.method != "GET":
            return self._write(request, path)
        if path == "/v1.0/me/mailFolders/drafts/messages":
            return self._list_drafts(params)
        if (m := re.fullmatch(r"/v1\.0/me/messages/([^/]+)", path)) and m.group(1) in self.drafts:
            return self._get_draft(m.group(1))
        if path.startswith("/v1.0/me/todo/"):
            return self._todo_get(path, params)
        if path == "/v1.0/me":
            return httpx.Response(200, json=ME)
        if path == "/v1.0/me/mailFolders/drafts":
            return httpx.Response(200, json={"id": DRAFTS_ID})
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
        if message_id in self.message_json:
            return httpx.Response(200, json=self.message_json[message_id])
        if select == "uniqueBody" and message_id in self.unique_bodies:
            return httpx.Response(200, json=self.fixture(self.unique_bodies[message_id]))
        if message_id in self.messages:
            return httpx.Response(200, json=self.fixture(self.messages[message_id]))
        return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})

    # -- drafts ------------------------------------------------------------------------------

    def _search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        (req,) = body["requests"]  # the service takes one searchRequest per call
        (entity,) = req["entityTypes"]  # message, chatMessage and driveItem never combine
        assert req["from"] == 0
        if entity == "message":
            assert req["size"] <= 25
        answer = self.searches.get((entity, req["query"]["queryString"]))
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": {"code": "Forbidden"}})
        if answer is None:
            return httpx.Response(200, json={"value": [{"searchTerms": [], "hitsContainers": []}]})
        return httpx.Response(200, json=self.fixture(answer))

    def search_requests(self) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)["requests"][0]
            for r in self.requests
            if r.url.path == "/v1.0/search/query"
        ]

    # -- To Do (Phase 5b) --------------------------------------------------------------------

    def _todo_tick(self, task: FakeTodoTask) -> None:
        self.todo_clock += 1
        task.version = self.todo_clock

    def _todo_get(self, path: str, params: httpx.QueryParams) -> httpx.Response:
        if path == "/v1.0/me/todo/lists":
            if params:  # the live service refused $select here with 400 (2026-12-12)
                return httpx.Response(400, json={"error": {"code": "invalidRequest"}})
            value = [
                {"id": i, "displayName": n, "wellknownListName": "none"}
                for i, n in self.todo_lists.items()
            ]
            return httpx.Response(200, json={"value": value})
        m = re.fullmatch(r"/v1\.0/me/todo/lists/([^/]+)/tasks/delta", path)
        assert m is not None, f"unexpected To Do read: {path}"
        list_id = m.group(1)
        if list_id not in self.todo_lists:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        token = params.get("$deltatoken")
        if token is not None and token in self.todo_expired_tokens:
            return httpx.Response(410, json={"error": {"code": "syncStateNotFound"}})
        if token is None and "$skiptoken" not in params:
            assert params.get("$expand") == "linkedResources", "externalId needs the expansion"
        # $skiptoken encodes "since,offset,until"; $deltatoken the clock it was issued at.
        if skip := params.get("$skiptoken"):
            since, offset, until = (int(x) for x in skip.split("."))
        else:
            since, offset, until = (int(token) if token else -1), 0, self.todo_clock
        changed = sorted(
            (
                t
                for t in self.todo_tasks.values()
                if t.list_id == list_id
                and since < t.version <= until
                and not (since < 0 and t.deleted)
            ),
            key=lambda t: t.version,
        )
        page = changed[offset : offset + self.todo_page_size]
        body: dict[str, Any] = {"value": [t.json() for t in page]}
        base = f"{TODO_ROOT}/{list_id}/tasks/delta"
        if offset + self.todo_page_size < len(changed):
            body["@odata.nextLink"] = (
                f"{base}?$skiptoken={since}.{offset + self.todo_page_size}.{until}"
            )
        else:
            body["@odata.deltaLink"] = f"{base}?$deltatoken={until}"
        return httpx.Response(200, json=body)

    def _todo_write(self, request: httpx.Request, path: str) -> httpx.Response | None:
        if request.method == "POST" and (
            m := re.fullmatch(r"/v1\.0/me/todo/lists/([^/]+)/tasks", path)
        ):
            body = json.loads(request.content)
            assert set(body) <= {"title", "body", "dueDateTime", "linkedResources"}, body
            assert body["body"]["contentType"] == "text"
            task = FakeTodoTask(
                id=f"AAkTodoTask{len(self.todo_tasks) + 1:03d}=", list_id=m.group(1), payload=body
            )
            self._todo_tick(task)
            self.todo_tasks[task.id] = task
            return httpx.Response(201, json=task.json())
        if request.method == "PATCH" and (
            m := re.fullmatch(r"/v1\.0/me/todo/lists/([^/]+)/tasks/([^/]+)", path)
        ):
            body = json.loads(request.content)
            assert set(body) == {"status"}, body
            task = self.todo_tasks.get(m.group(2))
            if task is None or task.deleted or task.list_id != m.group(1):
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            task.status = body["status"]
            self._todo_tick(task)
            return httpx.Response(200, json=task.json())
        return None

    def todo_set_status(self, todo_id: str, status: str) -> None:
        """You change a task's status in To Do (on your phone)."""
        task = self.todo_tasks[todo_id]
        task.status = status
        self._todo_tick(task)

    def todo_delete(self, todo_id: str) -> None:
        task = self.todo_tasks[todo_id]
        task.deleted = True
        self._todo_tick(task)

    def todo_writes(self) -> list[httpx.Request]:
        return [r for r in self.writes() if "/todo/" in r.url.path]

    def _write(self, request: httpx.Request, path: str) -> httpx.Response:
        if (
            path.startswith("/v1.0/me/todo/")
            and (response := self._todo_write(request, path)) is not None
        ):
            return response
        if request.method == "POST" and path == "/v1.0/search/query":
            return self._search(request)
        if request.method == "POST" and (
            m := re.fullmatch(r"/v1\.0/me/messages/([^/]+)/createReplyAll", path)
        ):
            body = json.loads(request.content or b"{}")
            assert "comment" not in body, "the text goes in by PATCH, never in comment"
            assert "body" not in body.get("message", {}), "body and comment are never sent"
            return self._create_reply_all(m.group(1), body.get("message", {}))
        if request.method == "PATCH" and (m := re.fullmatch(r"/v1\.0/me/messages/([^/]+)", path)):
            draft = self.drafts.get(m.group(1))
            assert draft is not None, f"PATCH of a message this fake did not create: {path}"
            if draft.deleted:
                return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
            assert draft.is_draft, "PATCH of a sent message"
            body = json.loads(request.content)
            assert set(body) <= {"body", "categories"}, body
            if "body" in body:
                assert body["body"]["contentType"] == "html"
                draft.body_html = body["body"]["content"]
            if "categories" in body:
                draft.categories = list(body["categories"])
            draft.touch()
            return httpx.Response(200, json=draft.json())
        raise AssertionError(f"unexpected Graph write: {request.method} {path}")

    def _create_reply_all(self, message_id: str, message: dict[str, Any]) -> httpx.Response:
        if message_id in self.missing_messages:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        generated = f"AAMkSynthDraft{len(self.drafts) + 1:03d}="
        draft_id = self.draft_id_for.get(message_id, generated)
        draft = FakeDraft(
            id=draft_id,
            conversation_id=self.conversations.get(message_id, f"conv-of-{message_id}"),
            reply_to=message_id,
            categories=list(message.get("categories", [])),
            body_html=quote_html(message_id),
            change_key=f"CK-{draft_id}-1",
        )
        self.drafts[draft_id] = draft
        return httpx.Response(201, json=draft.json())

    def _get_draft(self, draft_id: str) -> httpx.Response:
        draft = self.drafts[draft_id]
        if draft.deleted:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        return httpx.Response(200, json=draft.json())

    def _list_drafts(self, params: httpx.QueryParams) -> httpx.Response:
        assert "$filter" not in params, "filters on conversationId/categories are undocumented"
        live = sorted(
            (d for d in self.drafts.values() if not d.deleted and not d.trashed and d.is_draft),
            key=lambda d: d.created,
            reverse=True,
        )
        return httpx.Response(200, json={"value": [d.json() for d in live]})

    def add_user_draft(self, conversation_id: str, *, categories: list[str] | None = None) -> str:
        """A draft you wrote yourself (not via the tool)."""
        draft_id = f"AAMkUserDraft{len(self.drafts) + 1:03d}="
        self.drafts[draft_id] = FakeDraft(
            id=draft_id,
            conversation_id=conversation_id,
            reply_to="",
            categories=categories or [],
            body_html="<html><body>my own words</body></html>",
            change_key=f"CK-{draft_id}-1",
        )
        return draft_id

    # -- inspection --------------------------------------------------------------------------

    def delta_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if "/messages/delta" in r.url.path]

    def writes(self, method: str | None = None) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.method != "GET" and (method is None or r.method == method)
        ]

    def posts(self) -> list[httpx.Request]:
        return self.writes("POST")

    def patches(self) -> list[httpx.Request]:
        return self.writes("PATCH")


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
    body = (
        json.loads((FIXTURES / fixture).read_text(encoding="utf-8"))
        if fixture
        else {"error": {"code": "x"}}
    )
    return httpx.Response(status, json=body, headers=headers)
