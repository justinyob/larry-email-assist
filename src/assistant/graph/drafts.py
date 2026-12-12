"""Reply drafts in Outlook through Microsoft Graph (`Mail.ReadWrite`, Phase 3).

The only writes are createReplyAll and a PATCH of a draft this tool created; the allow-list
enforces both (the PATCH asks `Store.owns_draft`). Nothing here sends, deletes or moves mail.

Checked against Microsoft Learn (message-createreply, message-createreplyall, message-update,
outlook-immutable-id) on 2026-12-06:

- `POST /me/messages/{id}/createReplyAll` needs `Mail.ReadWrite` and no request body. A
  `message` parameter may carry writable properties (used here for `categories`). Giving both
  `comment` and `message.body` is a 400. The text says `201 Created`, the examples show
  `200 OK`, so any 2xx is accepted. Reply-all goes to the sender and all recipients (replyTo
  plus toRecipients when replyTo is set).
- Not documented: which folder the draft lands in, where a `comment` would sit relative to the
  quote, and whether you are added as a recipient. So no `comment` is used: the text goes into
  the body with a PATCH, above the quote createReplyAll produced (see `compose_body`).
- `PATCH /me/messages/{id}` (`Mail.ReadWrite`) can change `body` only while `isDraft` is true;
  `categories` on any message. Returns `200 OK` with the message. Whether `body` is merged or
  replaced is not documented, so every PATCH sends the whole body.
- An immutable id survives moves inside the mailbox, so a sent draft keeps its id in Sent Items
  (Phase 2 relies on this). `Prefer: IdType="ImmutableId"` is sent on every call here.

Checked on 2026-12-06 (mailfolder-list-messages, user-list-messages, mailFolder, message,
filter-query-parameter), for finding a draft again after a crash:

- `GET /me/mailFolders/{id}/messages`; the well-known name `drafts` may stand for the id.
  `$top` sets the page size (1 to 1000, default 10); `@odata.nextLink` is followed verbatim.
- Filtering messages on `conversationId` or `categories/any(...)` is not documented, so no
  `$filter` is sent: the listing is ordered by `createdDateTime` descending (no `$filter` means
  the "$orderby properties must be in $filter" rule does not apply), and conversation,
  category and age are checked here. Paging stops at the first page that reaches past `since`,
  with a page cap in case the order is not applied.

Found on the work machine on 2026-12-12: a GET by immutable id still finds a deleted draft,
with `isDraft` true. Deleting it in Outlook moves it to Deleted Items; deleting it from there
(or a Graph DELETE) moves it to Recoverable Items (`recoverableitemsdeletions`). So
`parentFolderId` is read with every check and compared with the id of the well-known folder
`drafts`, read the same way (`GET /me/mailFolders/drafts`): an unsent draft anywhere else
counts as deleted. A sent draft (`isDraft` false) is judged by Phase 2, wherever it is.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from assistant.graph.client import GraphClient, GraphError

log = logging.getLogger(__name__)

IMMUTABLE_IDS = {"Prefer": 'IdType="ImmutableId"'}
HTML_BODY = {"Prefer": 'IdType="ImmutableId", outlook.body-content-type="html"'}
LIST_PAGE_SIZE = 50
LIST_MAX_PAGES = 10
DRAFT_TEXT_CLASS = "assistant-draft-text"

_BODY_OPEN = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")


@dataclass(frozen=True, slots=True)
class OutlookDraft:
    """A draft as createReplyAll (or a re-read) returns it: id, body HTML and version."""

    id: str
    body_html: str
    change_key: str | None


@dataclass(frozen=True, slots=True)
class DraftState:
    is_draft: bool
    change_key: str | None


@dataclass(frozen=True, slots=True)
class TaggedDraft:
    id: str
    created_at: datetime


def text_to_html(text: str) -> str:
    """Our draft text as HTML: escaped, one <p> per paragraph, line breaks kept."""
    paragraphs = [p for p in _PARAGRAPH_BREAK.split(text.strip()) if p.strip()]
    inner = "".join(
        "<p>" + html.escape(p.strip()).replace("\n", "<br>") + "</p>" for p in paragraphs
    )
    return f'<div class="{DRAFT_TEXT_CLASS}">{inner}</div>'


def compose_body(text: str, quoted_html: str) -> str:
    """The full draft body: our text, then the quote exactly as createReplyAll returned it.

    The text goes right after the opening <body> tag when there is one, else in front. The
    stored quote is never parsed or changed, so every refresh keeps Outlook's own quote.
    """
    block = text_to_html(text)
    match = _BODY_OPEN.search(quoted_html)
    if match is None:
        return block + quoted_html
    return quoted_html[: match.end()] + block + quoted_html[match.end() :]


def _body_html(data: dict[str, Any]) -> str:
    body = data.get("body")
    if not isinstance(body, dict):
        return ""
    content = str(body.get("content") or "")
    if str(body.get("contentType", "html")).lower() == "text":
        return f'<div style="white-space: pre-wrap">{html.escape(content)}</div>'
    return content


def _change_key(data: dict[str, Any]) -> str | None:
    value = data.get("changeKey")
    return value if isinstance(value, str) else None


class GraphDrafts:
    """Outlook draft operations for the drafting stage."""

    def __init__(self, graph: GraphClient) -> None:
        self._graph = graph
        self._drafts_id: str | None = None  # Drafts folder id, read once

    def create_reply_all(self, message_id: str, category: str) -> OutlookDraft:
        """createReplyAll on `message_id`, tagged with `category`. Not idempotent: the caller
        records a `creating` draft first and adopts an orphan after a crash."""
        data = self._graph.request(
            "POST",
            f"/me/messages/{message_id}/createReplyAll",
            json={"message": {"categories": [category]}},
            headers=HTML_BODY,
        ).json()
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise TypeError("createReplyAll returned no message id")
        return OutlookDraft(id=data["id"], body_html=_body_html(data), change_key=_change_key(data))

    def _drafts_folder_id(self) -> str:
        if self._drafts_id is None:
            data = self._graph.get_json(
                "/me/mailFolders/drafts", params={"$select": "id"}, headers=IMMUTABLE_IDS
            )
            self._drafts_id = str(data["id"])
        return self._drafts_id

    def _deleted(self, data: dict[str, Any]) -> bool:
        """An unsent draft that is no longer in Drafts: deleted (or moved away) by you."""
        folder = data.get("parentFolderId")
        return (
            bool(data.get("isDraft"))
            and isinstance(folder, str)
            and folder != self._drafts_folder_id()
        )

    def get_draft(self, draft_id: str) -> DraftState | None:
        """Whether the draft is still a draft and its version, or None if it is gone: not
        found (404), or an unsent draft outside Drafts (deleted in Outlook or by Graph)."""
        try:
            data = self._graph.get_json(
                f"/me/messages/{draft_id}",
                params={"$select": "id,isDraft,changeKey,parentFolderId"},
                headers=IMMUTABLE_IDS,
            )
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise
        if self._deleted(data):
            return None
        return DraftState(is_draft=bool(data.get("isDraft")), change_key=_change_key(data))

    def read_draft(self, draft_id: str) -> OutlookDraft | None:
        """A draft's body HTML and version (to adopt an orphan), or None if it is gone."""
        try:
            data = self._graph.get_json(
                f"/me/messages/{draft_id}",
                params={"$select": "id,body,changeKey,isDraft,parentFolderId"},
                headers=HTML_BODY,
            )
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise
        if not data.get("isDraft") or self._deleted(data):
            return None
        return OutlookDraft(id=draft_id, body_html=_body_html(data), change_key=_change_key(data))

    def update_body(self, draft_id: str, body_html: str, categories: list[str]) -> str | None:
        """Replace the draft's whole body (and re-tag it). Returns the new changeKey."""
        data = self._graph.request(
            "PATCH",
            f"/me/messages/{draft_id}",
            json={
                "body": {"contentType": "html", "content": body_html},
                "categories": categories,
            },
            headers=IMMUTABLE_IDS,
        ).json()
        key = _change_key(data) if isinstance(data, dict) else None
        if key is None:  # not promised by the docs: read it back
            state = self.get_draft(draft_id)
            key = state.change_key if state else None
        return key

    def find_tagged_drafts(
        self, conversation_id: str, category: str, since: datetime
    ) -> list[TaggedDraft]:
        """Drafts in the Drafts folder in this conversation, tagged `category`, created at or
        after `since`, oldest first. Untagged drafts are never returned: they may be yours."""
        url: str = "/me/mailFolders/drafts/messages"
        params: dict[str, str] | None = {
            "$select": "id,conversationId,categories,createdDateTime,isDraft",
            "$orderby": "createdDateTime desc",
            "$top": str(LIST_PAGE_SIZE),
        }
        found: list[TaggedDraft] = []
        for _ in range(LIST_MAX_PAGES):
            data = self._graph.get_json(url, params=params, headers=IMMUTABLE_IDS)
            reached_since = False
            for item in data.get("value", []):
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    continue
                created_raw = item.get("createdDateTime")
                if not isinstance(created_raw, str):
                    continue
                created = datetime.fromisoformat(created_raw)
                if created < since:
                    reached_since = True
                    continue
                categories = item.get("categories") or []
                if (
                    item.get("conversationId") == conversation_id
                    and item.get("isDraft", True)
                    and category in categories
                ):
                    found.append(TaggedDraft(id=item["id"], created_at=created))
            next_link = data.get("@odata.nextLink")
            if reached_since or not isinstance(next_link, str):
                break
            url, params = next_link, None
        else:
            log.warning("draft listing stopped after %d pages", LIST_MAX_PAGES)
        return sorted(found, key=lambda d: d.created_at)
