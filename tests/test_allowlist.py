"""The Graph write allow-list: forbidden paths are refused before any request is sent."""

from __future__ import annotations

import httpx
import pytest
import respx

from assistant.graph.allowlist import (
    GRAPH_ROOT,
    RULES,
    ForbiddenGraphRequest,
    check_request,
)
from assistant.graph.client import GraphClient

MSG = "AAMkAGI2THVSAAA="
LIST = "AAMkADIyAAAhrbPWAAA="
TASK = "AAkALgAAAAAAHYQDEapmEc2byACqAC-EWg0AsUnr9F1aBEuAAA="
OWNED_DRAFT = "AAMkAGownedDraft="
OTHER_LIST = "AAMkADIyAAAotherLst="
OTHER_TASK = "AAkALgAAAAotherTask="

# Every request the Done-when checklist names, plus variants that a naive check would miss.
FORBIDDEN: list[tuple[str, str]] = [
    # Done-when: sendMail, send, delete, move, forward.
    ("POST", "/me/sendMail"),
    ("POST", f"/me/messages/{MSG}/send"),
    ("DELETE", f"/me/messages/{MSG}"),
    ("POST", f"/me/messages/{MSG}/move"),
    ("POST", f"/me/messages/{MSG}/forward"),
    # Other sends and copies (CLAUDE.md): reply/replyAll send immediately, unlike createReply.
    ("POST", f"/me/messages/{MSG}/reply"),
    ("POST", f"/me/messages/{MSG}/replyAll"),
    ("POST", f"/me/messages/{MSG}/createForward"),
    ("POST", f"/me/messages/{MSG}/copy"),
    ("POST", f"/me/messages/{MSG}/permanentDelete"),
    ("POST", f"/me/mailFolders/inbox/messages/{MSG}/send"),
    ("POST", f"/me/mailFolders/inbox/messages/{MSG}/move"),
    ("DELETE", f"/me/todo/lists/{LIST}/tasks/{TASK}"),
    ("DELETE", f"/me/todo/lists/{LIST}"),
    # Other users' mailboxes.
    ("POST", "/users/someone@example.com/sendMail"),
    ("POST", f"/users/someone@example.com/messages/{MSG}/createReply"),
    # Case variants: Graph paths are case-insensitive.
    ("POST", "/me/SENDMAIL"),
    ("POST", "/ME/sendmail"),
    ("POST", f"/me/messages/{MSG}/SEND"),
    ("POST", f"/me/messages/{MSG}/Forward"),
    # Namespaced action names and OData key syntax.
    ("POST", f"/me/messages/{MSG}/microsoft.graph.send"),
    ("POST", f"/me/messages('{MSG}')/send"),
    ("POST", f"/me/messages('{MSG}')/createReply"),
    # Path tricks.
    ("POST", f"/me/messages/{MSG}/createReply/../send"),
    ("POST", f"/me/messages/{MSG}/./send"),
    ("POST", "/me//sendMail"),
    ("POST", f"/me/messages/{MSG}%2Fsend"),
    ("POST", f"/me/messages/{MSG}%2fsend"),
    ("POST", "/me/%73endMail"),  # percent-encoded 's'
    ("POST", "/me/%2573endMail"),  # double-encoded
    ("POST", f"/me/messages/{MSG}\\send"),
    ("POST", f"/me/messages/{MSG}/createReply?x=/send"),  # query on a write
    ("POST", f"/me/messages/{MSG}/createReply#frag"),
    # Batch could smuggle any request.
    ("POST", "/$batch"),
    ("POST", "https://graph.microsoft.com/v1.0/$batch"),
    # Wrong host, scheme or API version.
    ("GET", "https://graph.microsoft.com.evil.example/v1.0/me"),
    ("GET", "https://evil.example/v1.0/me"),
    ("GET", "http://graph.microsoft.com/v1.0/me"),
    ("GET", "https://graph.microsoft.com/beta/me"),
    ("POST", f"https://graph.microsoft.com/beta/me/messages/{MSG}/createReply"),
    ("GET", "https://graph.microsoft.com:8443/v1.0/me"),
    ("GET", "//evil.example/v1.0/me"),
    # PATCH on a message this tool did not create.
    ("PATCH", f"/me/messages/{MSG}"),
    # The folder listing is read-only.
    ("POST", "/me/mailFolders/drafts/messages"),
    ("PATCH", "/me/mailFolders/drafts/messages"),
    # Methods never allowed.
    ("PUT", f"/me/messages/{OWNED_DRAFT}"),
    ("DELETE", f"/me/messages/{OWNED_DRAFT}"),
    # Writes that are not on the CLAUDE.md list (yet).
    ("POST", "/me/messages"),
    ("POST", "/me/todo/lists"),
    ("PATCH", f"/me/todo/lists/{LIST}"),
    # To Do writes outside this tool's list, or on a task it did not create (Phase 5b).
    ("POST", f"/me/todo/lists/{OTHER_LIST}/tasks"),
    ("PATCH", f"/me/todo/lists/{OTHER_LIST}/tasks/{TASK}"),
    ("PATCH", f"/me/todo/lists/{LIST}/tasks/{OTHER_TASK}"),
    ("POST", f"/me/todo/lists/{LIST}/tasks/{TASK}/linkedResources"),
    ("POST", f"/me/todo/lists/{LIST}/tasks/delta"),
    ("PATCH", "/me/mailboxSettings"),
    ("POST", "/me/events"),
    ("POST", f"/me/messages/{MSG}/attachments"),
]

ALLOWED: list[tuple[str, str]] = [
    ("GET", "/me"),
    ("GET", "/me?$select=displayName,mail,userPrincipalName"),
    ("GET", "https://graph.microsoft.com/v1.0/me"),
    ("GET", f"/me/messages/{MSG}"),
    ("GET", "/me/mailFolders/inbox/messages/delta"),
    (
        "GET",
        "https://graph.microsoft.com/v1.0/me/mailFolders('inbox')/messages/delta?$skiptoken=abc",
    ),
    # Verbatim link shapes from Microsoft Learn (delta-query-messages), checked 2026-12-05.
    (
        "GET",
        "https://graph.microsoft.com/v1.0/me/mailfolders('AQMkADNkNAAAgEMAAAA')/messages/delta"
        "?$skiptoken=GwcBoTmPuoTQWfcsAbkYM",
    ),
    (
        "GET",
        "https://graph.microsoft.com/v1.0/me/mailfolders('AQMkADNkNAAAgEMAAAA')/messages/delta"
        "?$deltatoken=GwcBoTmPuoGNlgXgF1nyUNMXY",
    ),
    ("GET", "/me/mailFolders/inbox?$select=id"),
    ("GET", "/me/mailFolders/sentitems?$select=id"),
    ("GET", f"/me/messages/{MSG}?$select=uniqueBody"),
    # Phase 3: the Drafts folder listing (crash recovery) and draft reads.
    ("GET", "/me/mailFolders/drafts/messages?$select=id,categories&$top=50"),
    ("GET", f"/me/messages/{OWNED_DRAFT}?$select=id,isDraft,changeKey"),
    ("POST", "/search/query"),
    ("POST", f"/me/messages/{MSG}/createReply"),
    ("POST", f"/me/messages/{MSG}/createReplyAll"),
    ("POST", f"/me/messages/{MSG}/createreply"),
    ("PATCH", f"/me/messages/{OWNED_DRAFT}"),
    ("POST", f"/me/todo/lists/{LIST}/tasks"),
    ("PATCH", f"/me/todo/lists/{LIST}/tasks/{TASK}"),
    # Phase 5b reads, with link shapes from Microsoft Learn (todotask-delta), checked 2026-12-12.
    ("GET", "/me/todo/lists?$select=id,displayName"),
    ("GET", f"/me/todo/lists/{LIST}/tasks/delta?$select=id,status&$expand=linkedResources"),
    (
        "GET",
        "https://graph.microsoft.com/v1.0/me/todo/lists/gDbc8U7HGwADDZocJgAAAA==/tasks/delta"
        "?$deltatoken=w0vf2jHg2mBXU-I2AK0FSWl0dopNtG8u5YoM",
    ),
]


def owned(draft_id: str) -> bool:
    return draft_id == OWNED_DRAFT


def owned_todo(list_id: str, task_id: str | None) -> bool:
    return list_id == LIST and task_id in (None, TASK)


@pytest.mark.parametrize(("method", "url"), FORBIDDEN)
def test_forbidden_requests_are_refused(method: str, url: str) -> None:
    with pytest.raises(ForbiddenGraphRequest):
        check_request(method, url, is_owned_draft=owned, is_owned_todo=owned_todo)


@pytest.mark.parametrize(("method", "url"), ALLOWED)
def test_allowed_requests_pass(method: str, url: str) -> None:
    checked = check_request(method, url, is_owned_draft=owned, is_owned_todo=owned_todo)
    assert checked.url.startswith(GRAPH_ROOT + "/")


def test_patch_owned_draft_requires_ownership_callback() -> None:
    with pytest.raises(ForbiddenGraphRequest, match="draft this tool created"):
        check_request("PATCH", f"/me/messages/{OWNED_DRAFT}")  # default: owns nothing


def test_write_rules_are_exactly_the_claude_md_list() -> None:
    """Fails if anyone adds a write rule without updating this list deliberately."""
    writes = {(r.method, r.pattern.pattern) for r in RULES if r.is_write}
    names = sorted(r.name for r in RULES if r.is_write)
    assert names == sorted(
        [
            "createReply",
            "createReplyAll",
            "update own draft",
            "To Do task create",
            "To Do task update",
        ]
    )
    assert len(writes) == 5
    assert all(r.method != "GET" for r in RULES if r.is_write)
    # The only non-GET read is search.
    assert [r.name for r in RULES if not r.is_write and r.method != "GET"] == [
        "search query (read)"
    ]


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "/me/sendMail"),
        ("POST", f"/me/messages/{MSG}/send"),
        ("DELETE", f"/me/messages/{MSG}"),
        ("POST", f"/me/messages/{MSG}/move"),
        ("POST", f"/me/messages/{MSG}/forward"),
    ],
)
def test_graph_client_refuses_before_sending_or_fetching_a_token(method: str, url: str) -> None:
    tokens_requested = 0

    def token() -> str:
        nonlocal tokens_requested
        tokens_requested += 1
        return "synthetic-token"

    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(202))
        client = GraphClient(token, http=httpx.Client())
        with pytest.raises(ForbiddenGraphRequest):
            client.request(method, url)
        assert route.call_count == 0
        assert len(router.calls) == 0
    assert tokens_requested == 0
