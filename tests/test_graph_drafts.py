"""graph/drafts.py: body composition, draft reads, and the Drafts-folder listing."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx

from assistant.graph.allowlist import check_request
from assistant.graph.client import GraphClient, GraphError
from assistant.graph.drafts import (
    LIST_MAX_PAGES,
    GraphDrafts,
    compose_body,
    text_to_html,
)

ROOT = "https://graph.microsoft.com/v1.0"
LIST = f"{ROOT}/me/mailFolders/drafts/messages"


def client() -> GraphDrafts:
    return GraphDrafts(GraphClient(lambda: "t", http=httpx.Client(), sleep=lambda s: None))


def item(n: int, created: str, conv: str = "conv-1", cats: list[str] | None = None) -> dict:  # type: ignore[type-arg]
    return {
        "id": f"AAMkD{n:03d}=",
        "conversationId": conv,
        "categories": ["AI draft"] if cats is None else cats,
        "createdDateTime": created,
        "isDraft": True,
    }


def test_text_to_html_escapes_and_keeps_paragraphs() -> None:
    html = text_to_html("Hi <b>Alex</b>,\n\nLine one\nline two & more\n\n\n")
    assert html == (
        '<div class="assistant-draft-text"><p>Hi &lt;b&gt;Alex&lt;/b&gt;,</p>'
        "<p>Line one<br>line two &amp; more</p></div>"
    )


def test_compose_body_inserts_after_body_tag_or_in_front() -> None:
    quote = '<html><body dir="ltr"><blockquote>old</blockquote></body></html>'
    assert compose_body("New", quote) == (
        '<html><body dir="ltr"><div class="assistant-draft-text"><p>New</p></div>'
        "<blockquote>old</blockquote></body></html>"
    )
    assert compose_body("New", "<blockquote>old</blockquote>").endswith(
        "</div><blockquote>old</blockquote>"
    )


@respx.mock
def test_create_reply_all_accepts_201_and_text_bodies() -> None:
    respx.post(f"{ROOT}/me/messages/AAMkM1=/createReplyAll").mock(
        return_value=httpx.Response(
            201,
            json={
                "id": "AAMkD1=",
                "changeKey": "CK1",
                "body": {"contentType": "text", "content": "a<b"},
            },
        )
    )
    draft = client().create_reply_all("AAMkM1=", "AI draft")
    assert (draft.id, draft.change_key) == ("AAMkD1=", "CK1")
    assert draft.body_html == '<div style="white-space: pre-wrap">a&lt;b</div>'


@respx.mock
def test_get_draft_states() -> None:
    url = f"{ROOT}/me/messages/AAMkD1="
    respx.get(url).mock(
        side_effect=[
            httpx.Response(200, json={"id": "AAMkD1=", "isDraft": True, "changeKey": "CK"}),
            httpx.Response(200, json={"id": "AAMkD1=", "isDraft": False, "changeKey": "CK2"}),
            httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}}),
            httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}}),
        ]
    )
    drafts = client()
    first = drafts.get_draft("AAMkD1=")
    assert first is not None and (first.is_draft, first.change_key) == (True, "CK")
    sent = drafts.get_draft("AAMkD1=")
    assert sent is not None and sent.is_draft is False
    assert drafts.get_draft("AAMkD1=") is None
    with pytest.raises(GraphError):
        drafts.get_draft("AAMkD1=")
    assert respx.calls[0].request.url.params["$select"] == "id,isDraft,changeKey,parentFolderId"


@respx.mock
def test_an_unsent_draft_outside_drafts_counts_as_deleted() -> None:
    """Deleted drafts are still found by immutable id: in Deleted Items, then in Recoverable
    Items (seen on the work machine, 2026-12-12). A sent one is left to Phase 2."""
    folder = respx.get(f"{ROOT}/me/mailFolders/drafts").mock(
        return_value=httpx.Response(200, json={"id": "AAMkDrafts="})
    )
    draft = {"id": "AAMkD1=", "isDraft": True, "changeKey": "CK"}
    respx.get(f"{ROOT}/me/messages/AAMkD1=").mock(
        side_effect=[
            httpx.Response(200, json=draft | {"parentFolderId": "AAMkTrash="}),
            httpx.Response(200, json=draft | {"parentFolderId": "AAMkRecoverable="}),
            httpx.Response(200, json=draft | {"parentFolderId": "AAMkDrafts="}),
            httpx.Response(200, json=draft | {"isDraft": False, "parentFolderId": "AAMkSent="}),
            httpx.Response(200, json=draft | {"parentFolderId": "AAMkTrash=", "body": {}}),
        ]
    )
    drafts = client()
    assert drafts.get_draft("AAMkD1=") is None  # Deleted Items
    assert drafts.get_draft("AAMkD1=") is None  # Recoverable Items
    assert drafts.get_draft("AAMkD1=") is not None  # still in Drafts
    sent = drafts.get_draft("AAMkD1=")
    assert sent is not None and sent.is_draft is False
    assert drafts.read_draft("AAMkD1=") is None  # never adopted after a crash either
    assert folder.call_count == 1  # the folder id is read once


@respx.mock
def test_update_body_reads_back_a_missing_change_key() -> None:
    owned = GraphDrafts(
        GraphClient(lambda: "t", http=httpx.Client(), is_owned_draft=lambda i: i == "AAMkD1=")
    )
    respx.patch(f"{ROOT}/me/messages/AAMkD1=").mock(return_value=httpx.Response(200, json={}))
    respx.get(f"{ROOT}/me/messages/AAMkD1=").mock(
        return_value=httpx.Response(200, json={"isDraft": True, "changeKey": "CK9"})
    )
    assert owned.update_body("AAMkD1=", "<p>x</p>", ["AI draft"]) == "CK9"


@respx.mock
def test_find_tagged_drafts_filters_client_side_and_stops_at_since() -> None:
    since = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    next_link = f"{LIST}?$skip=3"
    route = respx.get(LIST).mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "value": [
                        item(1, "2026-11-20T12:30:00Z"),  # match
                        item(2, "2026-11-20T12:20:00Z", conv="conv-2"),  # other thread
                        item(3, "2026-11-20T12:10:00Z", cats=[]),  # untagged: yours
                    ],
                    "@odata.nextLink": next_link,
                },
            ),
            httpx.Response(
                200,
                json={
                    "value": [
                        item(4, "2026-11-20T12:05:00Z"),  # match
                        item(5, "2026-11-20T11:00:00Z"),  # before since: stop here
                    ],
                    "@odata.nextLink": f"{LIST}?$skip=5",
                },
            ),
        ]
    )
    found = client().find_tagged_drafts("conv-1", "AI draft", since)
    assert [d.id for d in found] == ["AAMkD004=", "AAMkD001="]  # oldest first
    assert route.call_count == 2
    first = route.calls[0].request.url.params
    assert "$filter" not in first
    assert first["$orderby"] == "createdDateTime desc" and first["$top"] == "50"
    assert str(route.calls[1].request.url) == next_link  # followed verbatim


@respx.mock
def test_find_tagged_drafts_caps_pages_when_order_is_not_applied() -> None:
    since = datetime(2026, 11, 20, tzinfo=UTC)
    respx.get(url__startswith=LIST).mock(
        return_value=httpx.Response(
            200,
            json={"value": [item(1, "2026-11-21T00:00:00Z")], "@odata.nextLink": f"{LIST}?$skip=1"},
        )
    )
    client().find_tagged_drafts("conv-1", "AI draft", since)
    assert len(respx.calls) == LIST_MAX_PAGES


def test_listing_next_links_pass_the_allow_list() -> None:
    for url in (
        f"{LIST}?$skip=50",
        f"{ROOT}/me/mailFolders('AQMkADrafts')/messages?$skip=50&$top=50",
        "/me/mailFolders/drafts/messages",
    ):
        assert check_request("GET", url).rule.name == "list folder messages"
