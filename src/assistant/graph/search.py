"""Microsoft Search over your own mail, Teams chats and files (docs/PLAN.md, Phase 4).

One `POST /search/query` per entity type, checked against Microsoft Learn on 2026-12-12:

- The body holds one searchRequest (the service accepts only one per call), with
  `entityTypes`, `query.queryString`, `from` and `size`. `region` is for application
  permissions only and is left out.
- `message`, `chatMessage` and `driveItem` cannot be combined in one request, so each source is
  its own call.
- For `message`, `from` must be 0 on the first page and `size` is at most 25. Results come
  newest first. `fields` narrows the returned properties; unknown fields are ignored silently,
  so `conversationId` and `webLink` are asked for and treated as optional.
- Permissions (delegated): message needs Mail.Read, chatMessage Chat.Read and
  ChannelMessage.Read.All (Graph's 403 asks for both; the docs list them as alternatives),
  driveItem
  Files.Read.All (or Sites.Read.All).
- `summary` marks matched words with `<c0>...</c0>` and elisions with `<ddd/>`; both are
  stripped here.
- Search ids for mail use standard base64 (`+`, `/`); the REST id of the same item uses the
  URL-safe form (`-`, `_`), which is the only form the allow-list lets into a path.

Every hit is untrusted content, delimited like mail before it reaches the model.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any, Final, Literal

from assistant.graph.client import GraphClient

SourceType = Literal["message", "chat", "file"]
ENTITY_TYPES: Final[dict[SourceType, str]] = {
    "message": "message",
    "chat": "chatMessage",
    "file": "driveItem",
}
MAX_MESSAGE_PAGE: Final = 25  # Graph's limit for message search
MESSAGE_FIELDS: Final = (
    "id",
    "subject",
    "from",
    "receivedDateTime",
    "webLink",
    "conversationId",
    "bodyPreview",
)
SNIPPET_CHARS: Final = 500

_HIGHLIGHT = re.compile(r"</?c0>|<ddd\s*/>", re.IGNORECASE)
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class SearchHit:
    source_type: SourceType
    source_id: str  # REST id for mail; the search id otherwise
    title: str
    snippet: str
    author: str
    date: str
    web_url: str
    conversation_id: str | None = None  # mail only, when Graph returns it


def rest_id(search_id: str) -> str:
    """The REST (URL-safe) form of a mail id returned by search."""
    return search_id.replace("/", "-").replace("+", "_")


def clean_summary(text: str) -> str:
    """Search summary without highlight markup, unescaped, one line, capped."""
    plain = _SPACES.sub(" ", html.unescape(_HIGHLIGHT.sub("", text))).strip()
    return plain if len(plain) <= SNIPPET_CHARS else plain[: SNIPPET_CHARS - 3] + "..."


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _email_name(identity: Any) -> str:
    """Name (else address) from {"emailAddress": {...}} or {"user": {"displayName": ...}}."""
    if not isinstance(identity, dict):
        return ""
    email = identity.get("emailAddress")
    if isinstance(email, dict):
        return _str(email.get("name")) or _str(email.get("address"))
    user = identity.get("user")
    if isinstance(user, dict):
        return _str(user.get("displayName")) or _str(user.get("email"))
    return ""


def parse_hit(source: SourceType, hit: dict[str, Any]) -> SearchHit | None:
    """One searchHit as a SearchHit, or None if it has no usable id."""
    resource = hit.get("resource")
    resource = resource if isinstance(resource, dict) else {}
    summary = clean_summary(_str(hit.get("summary")))
    if source == "message":
        raw_id = _str(resource.get("id")) or _str(hit.get("hitId"))
        if not raw_id:
            return None
        return SearchHit(
            source_type="message",
            source_id=rest_id(raw_id),
            title=_str(resource.get("subject")),
            snippet=summary or clean_summary(_str(resource.get("bodyPreview"))),
            author=_email_name(resource.get("from")) or _email_name(resource.get("sender")),
            date=_str(resource.get("receivedDateTime")) or _str(resource.get("sentDateTime")),
            web_url=_str(resource.get("webLink")),
            conversation_id=_str(resource.get("conversationId")) or None,
        )
    if source == "chat":
        raw_id = _str(hit.get("hitId")) or _str(resource.get("id"))
        if not raw_id:
            return None
        return SearchHit(
            source_type="chat",
            source_id=raw_id,
            title=_str(resource.get("subject")),
            snippet=summary,
            author=_email_name(resource.get("from")),
            date=_str(resource.get("createdDateTime")),
            web_url=_str(resource.get("webUrl")) or _str(resource.get("webLink")),
        )
    raw_id = _str(hit.get("hitId")) or _str(resource.get("id"))
    if not raw_id:
        return None
    return SearchHit(
        source_type="file",
        source_id=raw_id,
        title=_str(resource.get("name")),
        snippet=summary,
        author=_email_name(resource.get("lastModifiedBy"))
        or _email_name(resource.get("createdBy")),
        date=_str(resource.get("lastModifiedDateTime")),
        web_url=_str(resource.get("webUrl")),
    )


def search_body(source: SourceType, query: str, size: int) -> dict[str, Any]:
    request: dict[str, Any] = {
        "entityTypes": [ENTITY_TYPES[source]],
        "query": {"queryString": query},
        "from": 0,
        "size": min(size, MAX_MESSAGE_PAGE) if source == "message" else size,
    }
    if source == "message":
        request["fields"] = list(MESSAGE_FIELDS)
    return {"requests": [request]}


class GraphSearch:
    """Read-only: every request is `POST /search/query`, a read the allow-list permits."""

    def __init__(self, graph: GraphClient) -> None:
        self._graph = graph

    def search(self, source: SourceType, query: str, *, size: int) -> list[SearchHit]:
        """Hits in Graph's order. Raises GraphError (e.g. 403 without the permission)."""
        response = self._graph.request(
            "POST", "/search/query", json=search_body(source, query, size)
        )
        data = response.json()
        hits: list[SearchHit] = []
        for result in data.get("value", []) if isinstance(data, dict) else []:
            for container in result.get("hitsContainers", []) or []:
                for raw in container.get("hits", []) or []:
                    if isinstance(raw, dict) and (parsed := parse_hit(source, raw)) is not None:
                        hits.append(parsed)
        return hits[:size]
