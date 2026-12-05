"""Read-only mail access through Microsoft Graph delta queries (`Mail.Read`).

Checked against Microsoft Learn (message-delta, delta-query-messages, delta-query-overview,
mailFolder, outlook-immutable-id, outlook-create-send-messages) on 2026-12-05:

- `GET /me/mailFolders/{id}/messages/delta` supports `$select`, and `$filter` only as
  `receivedDateTime ge|gt {value}` (a filtered first sync returns at most 5,000 messages).
  Page size is set with `Prefer: odata.maxpagesize`.
- Pages carry `@odata.nextLink` ($skiptoken); the last page of a round carries
  `@odata.deltaLink` ($deltatoken). Both are opaque and are followed verbatim.
- Deleted messages, and messages moved out of the folder, come back as `@removed` items.
- Changed messages carry "at least the updated properties", so parsing keeps absent fields
  as None.
- An expired state token gives 410 Gone or an error such as `syncStateNotFound`; the fix is
  a full resync (`DeltaReset`).
- `Prefer: IdType="ImmutableId"` works on delta; `Prefer: outlook.body-content-type="text"`
  returns `body` and `uniqueBody` as text.
- Well-known names (`inbox`, `sentitems`) are documented for mailFolder URLs but not shown in
  a delta path, so the folder id is looked up first.

Not documented, and handled defensively: `uniqueBody` inside a delta `$select` (optional, with
a per-message fetch when absent), and several Prefer values in one header (sent comma-separated
as RFC 7240 allows; an HTML body is converted to text if the preference was not applied).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from assistant.graph.allowlist import ForbiddenGraphRequest
from assistant.graph.client import GraphClient, GraphError
from assistant.mailbox import DeltaPage, DeltaReset, EmailAddress, Folder, MailMessage, MessageKind

log = logging.getLogger(__name__)

PAGE_SIZE = 50
BASE_FIELDS: tuple[str, ...] = (
    "id",
    "internetMessageId",
    "conversationId",
    "from",
    "sender",
    "toRecipients",
    "ccRecipients",
    "subject",
    "receivedDateTime",
    "body",
    "webLink",
)
RESET_CODES = frozenset({"syncstatenotfound", "resyncrequired", "syncstateinvalid"})

_ODATA_KINDS: dict[str, MessageKind] = {
    "#microsoft.graph.message": "message",
    "#microsoft.graph.eventMessageRequest": "meeting_request",
    "#microsoft.graph.eventMessageResponse": "meeting_response",
}
_MEETING_TYPES: dict[str, MessageKind] = {
    "meetingRequest": "meeting_request",
    "meetingCancelled": "meeting_cancel",
    "meetingAccepted": "meeting_response",
    "meetingTenativelyAccepted": "meeting_response",  # sic, as documented
    "meetingTentativelyAccepted": "meeting_response",
    "meetingDeclined": "meeting_response",
}


def prefer_header(*, page_size: int | None = None) -> str:
    values = ['IdType="ImmutableId"', 'outlook.body-content-type="text"']
    if page_size is not None:
        values.append(f"odata.maxpagesize={page_size}")
    return ", ".join(values)


class _TextExtractor(HTMLParser):
    _BREAKS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "table"})
    _SKIP = frozenset({"script", "style", "head"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skipping:
            self._skipping -= 1
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _body_text(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    content = value.get("content") or ""
    if str(value.get("contentType", "text")).lower() == "html":
        return html_to_text(content)
    return str(content)


def _address(value: Any) -> EmailAddress | None:
    if not isinstance(value, dict) or not isinstance(value.get("emailAddress"), dict):
        return None
    inner = value["emailAddress"]
    return EmailAddress(name=inner.get("name") or "", address=inner.get("address") or "")


def _addresses(value: Any) -> list[EmailAddress]:
    if not isinstance(value, list):
        return []
    return [a for a in (_address(v) for v in value) if a is not None]


def _kind(item: dict[str, Any]) -> MessageKind | None:
    odata_type = item.get("@odata.type")
    meeting_type = item.get("meetingMessageType")
    if odata_type == "#microsoft.graph.eventMessage":
        return "meeting_cancel" if meeting_type == "meetingCancelled" else "meeting_request"
    if isinstance(odata_type, str):
        return _ODATA_KINDS.get(odata_type, "other")
    if isinstance(meeting_type, str):
        return _MEETING_TYPES.get(meeting_type)
    return None


def parse_message(item: dict[str, Any]) -> MailMessage:
    """A Graph message (possibly partial) as a MailMessage; absent fields stay None."""
    sender_key = "from" if "from" in item else "sender" if "sender" in item else None
    received = item.get("receivedDateTime")
    return MailMessage(
        id=item["id"],
        internet_message_id=item.get("internetMessageId"),
        conversation_id=item.get("conversationId"),
        kind=_kind(item),
        sender=_address(item[sender_key]) if sender_key else None,
        to=_addresses(item["toRecipients"]) if "toRecipients" in item else None,
        cc=_addresses(item["ccRecipients"]) if "ccRecipients" in item else None,
        subject=item.get("subject"),
        received_at=datetime.fromisoformat(received) if isinstance(received, str) else None,
        body_text=_body_text(item.get("body")),
        unique_body_text=_body_text(item.get("uniqueBody")),
        web_link=item.get("webLink"),
    )


def parse_delta_page(data: dict[str, Any]) -> DeltaPage:
    messages: list[MailMessage] = []
    removed: list[str] = []
    for item in data.get("value", []):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if "@removed" in item:
            removed.append(item["id"])
        else:
            messages.append(parse_message(item))
    next_link = data.get("@odata.nextLink")
    delta_link = data.get("@odata.deltaLink")
    if not next_link and not delta_link:
        raise GraphProtocolError("delta page has neither @odata.nextLink nor @odata.deltaLink")
    return DeltaPage(messages, removed, next_link=next_link, delta_link=delta_link)


class GraphProtocolError(Exception):
    """Graph returned a response this client does not understand."""


def is_reset_error(exc: GraphError) -> bool:
    return exc.status == 410 or (exc.code or "").lower() in RESET_CODES


def _utc_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class GraphMailSource:
    """`MailSource` over Graph. Read-only: every request is a GET on an allow-listed path."""

    def __init__(
        self,
        graph: GraphClient,
        *,
        page_size: int = PAGE_SIZE,
        select_unique_body: bool = True,
    ) -> None:
        self._graph = graph
        self._page_size = page_size
        self._delta_fields = (*BASE_FIELDS, "uniqueBody") if select_unique_body else BASE_FIELDS
        self._folder_ids: dict[Folder, str] = {}

    def folder_id(self, folder: Folder) -> str:
        if folder not in self._folder_ids:
            data = self._graph.get_json(f"/me/mailFolders/{folder}", params={"$select": "id"})
            self._folder_ids[folder] = str(data["id"])
        return self._folder_ids[folder]

    def delta_pages(
        self, folder: Folder, delta_link: str | None, since: datetime
    ) -> Iterator[DeltaPage]:
        headers = {"Prefer": prefer_header(page_size=self._page_size)}
        url: str
        params: dict[str, str] | None
        if delta_link:
            url, params = delta_link, None
        else:
            url = f"/me/mailFolders/{self.folder_id(folder)}/messages/delta"
            params = {
                "$select": ",".join(self._delta_fields),
                "$filter": f"receivedDateTime ge {_utc_z(since)}",
            }
        while True:
            try:
                data = self._graph.get_json(url, params=params, headers=headers)
            except GraphError as exc:
                if params is None and is_reset_error(exc):  # following a stored or next link
                    raise DeltaReset(str(exc)) from exc
                raise
            page = parse_delta_page(data)
            yield page
            if page.delta_link:
                return
            url, params = str(page.next_link), None

    def _get_message(self, message_id: str, fields: str) -> dict[str, Any] | None:
        try:
            return self._graph.get_json(
                f"/me/messages/{message_id}",
                params={"$select": fields},
                headers={"Prefer": prefer_header()},
            )
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise
        except ForbiddenGraphRequest:
            # An id the allow-list cannot place in a path. Nothing was sent; skip it.
            log.warning("Skipping message with an id the allow-list refuses: %r", message_id)
            return None

    def fetch_message(self, message_id: str) -> MailMessage | None:
        data = self._get_message(message_id, ",".join((*BASE_FIELDS, "uniqueBody")))
        if data is None:
            return None
        msg = parse_message(data)
        if msg.unique_body_text is None:
            msg = msg.model_copy(update={"unique_body_text": ""})
        return msg

    def fetch_unique_body(self, message_id: str) -> str | None:
        data = self._get_message(message_id, "uniqueBody")
        if data is None:
            return None
        return _body_text(data.get("uniqueBody")) or ""
