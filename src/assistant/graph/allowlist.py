"""Method + path allow-list for every Microsoft Graph request.

`check_request` runs before any token is fetched or any byte is sent. A request is allowed only if:

1. the URL is on https://graph.microsoft.com/v1.0 (or is a path relative to it),
2. the path has no encoded separators, dot segments, empty segments or double encoding,
3. no path segment names a forbidden action (send, reply, forward, move, copy, ...), and
4. it fully matches one of RULES.

Writes allowed by CLAUDE.md: createReply, createReplyAll, PATCH on a draft this tool created,
To Do task create and update. The To Do writes are narrowed further (Phase 5b): a task may be
created only in the list this tool syncs, and updated only if this tool created it there.
`POST /search/query` is a read that happens to use POST.
DELETE is never allowed. Adding a write rule must also update the expected set in
tests/test_allowlist.py, which fails otherwise.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, urlsplit

GRAPH_HOST = "graph.microsoft.com"
API_VERSION = "v1.0"
GRAPH_ROOT = f"https://{GRAPH_HOST}/{API_VERSION}"

Method = Literal["GET", "POST", "PATCH"]
DraftOwnership = Callable[[str], bool]
# (list id, task id or None for a create) -> whether this tool may write there.
TodoOwnership = Callable[[str, str | None], bool]

# Graph ids are URL-safe base64: letters, digits, '-', '_' and '=' padding. Never '.', '/', '%'.
_ID = r"[A-Za-z0-9_\-=]+"

# Segment names that send, destroy or relocate mail, or smuggle other requests. Checked on every
# segment (case-insensitive, with any 'microsoft.graph.' prefix and OData key suffix stripped)
# before rule matching, so a wrongly added rule still cannot reach them.
FORBIDDEN_SEGMENTS = frozenset(
    {
        "send",
        "sendmail",
        "reply",
        "replyall",
        "forward",
        "createforward",
        "move",
        "copy",
        "delete",
        "permanentdelete",
        "$batch",
    }
)


class ForbiddenGraphRequest(Exception):
    """A Graph request was refused by the allow-list. Nothing was sent."""

    def __init__(self, method: str, url: str, reason: str) -> None:
        super().__init__(f"Refused {method} {url}: {reason}")
        self.method = method
        self.url = url
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Rule:
    method: Method
    pattern: re.Pattern[str]
    name: str
    is_write: bool
    owned_draft: bool = False  # PATCH allowed only if the 'draft_id' group is a draft we created
    owned_todo: bool = False  # only in our list ('list_id'), and on a task we made ('task_id')


def _rule(
    method: Method,
    path: str,
    name: str,
    *,
    write: bool,
    owned_draft: bool = False,
    owned_todo: bool = False,
) -> Rule:
    return Rule(method, re.compile(path, re.IGNORECASE), name, write, owned_draft, owned_todo)


RULES: tuple[Rule, ...] = (
    # Reads.
    _rule("GET", r"/me", "get signed-in user", write=False),
    _rule("GET", rf"/me/mailFolders/{_ID}", "get mail folder", write=False),
    # Delta and next links use OData key syntax, mailFolders('<id>'), in Graph's own examples.
    # Verify the exact link format against Microsoft Learn in Phase 1.
    _rule(
        "GET",
        rf"/me/mailFolders(?:/{_ID}|\('{_ID}'\))/messages/delta",
        "mail folder delta",
        write=False,
    ),
    # Messages in one folder (Phase 3: tagged drafts in Drafts, after a crash). Next links may
    # use OData key syntax, like delta links.
    _rule(
        "GET",
        rf"/me/mailFolders(?:/{_ID}|\('{_ID}'\))/messages",
        "list folder messages",
        write=False,
    ),
    _rule("GET", rf"/me/messages/{_ID}", "get message", write=False),
    _rule("POST", r"/search/query", "search query (read)", write=False),
    # Phase 5b: find the To Do list by name, and read changes in it (completions on a phone).
    _rule("GET", r"/me/todo/lists", "list To Do lists", write=False),
    _rule("GET", rf"/me/todo/lists/{_ID}/tasks/delta", "To Do task delta", write=False),
    # Writes (CLAUDE.md allow-list).
    _rule("POST", rf"/me/messages/{_ID}/createReply", "createReply", write=True),
    _rule("POST", rf"/me/messages/{_ID}/createReplyAll", "createReplyAll", write=True),
    _rule(
        "PATCH",
        rf"/me/messages/(?P<draft_id>{_ID})",
        "update own draft",
        write=True,
        owned_draft=True,
    ),
    _rule(
        "POST",
        rf"/me/todo/lists/(?P<list_id>{_ID})/tasks",
        "To Do task create",
        write=True,
        owned_todo=True,
    ),
    _rule(
        "PATCH",
        rf"/me/todo/lists/(?P<list_id>{_ID})/tasks/(?P<task_id>{_ID})",
        "To Do task update",
        write=True,
        owned_todo=True,
    ),
)


@dataclass(frozen=True, slots=True)
class CheckedRequest:
    method: Method
    url: str  # absolute URL to send
    path: str  # decoded path, relative to GRAPH_ROOT
    rule: Rule


def no_owned_drafts(_draft_id: str) -> bool:
    """Default ownership check: owns nothing. The CLI passes `Store.owns_draft` instead."""
    return False


def no_owned_todo(_list_id: str, _task_id: str | None) -> bool:
    """Default To Do ownership check: owns nothing. The CLI passes `Store.owns_todo`."""
    return False


def _segment_name(segment: str) -> str:
    name = segment.lower()
    name = name.split("(", 1)[0]  # strip OData key syntax: messages('id') -> messages
    return name.removeprefix("microsoft.graph.")


def check_request(
    method: str,
    url: str,
    *,
    is_owned_draft: DraftOwnership = no_owned_drafts,
    is_owned_todo: TodoOwnership = no_owned_todo,
) -> CheckedRequest:
    """Return the request to send, or raise ForbiddenGraphRequest. Never does I/O."""

    def refuse(reason: str) -> ForbiddenGraphRequest:
        return ForbiddenGraphRequest(method, url, reason)

    verb = method.upper()
    if verb not in ("GET", "POST", "PATCH"):
        raise refuse(f"method {verb} is never allowed")

    if any(ch in url for ch in "\\\r\n\t ") or any(ord(ch) < 0x20 for ch in url):
        raise refuse("URL contains whitespace, control characters or backslashes")

    parts = urlsplit(url)
    if parts.fragment:
        raise refuse("URL fragments are not allowed")
    raw_path = parts.path
    if parts.scheme or parts.netloc:
        if parts.scheme != "https" or parts.netloc.lower() != GRAPH_HOST:
            raise refuse(f"host must be https://{GRAPH_HOST}")
        prefix = f"/{API_VERSION}/"
        if not raw_path.startswith(prefix):
            raise refuse(f"only the {API_VERSION} API is allowed")
        raw_path = raw_path[len(prefix) - 1 :]
    elif not raw_path.startswith("/"):
        raw_path = "/" + raw_path

    lowered = raw_path.lower()
    if "%2f" in lowered or "%5c" in lowered:
        raise refuse("encoded path separators are not allowed")
    path = unquote(raw_path)
    if "%" in path:
        raise refuse("double-encoded path")
    segments = path.split("/")[1:]
    if any(seg in ("", ".", "..") for seg in segments):
        raise refuse("empty or dot path segments are not allowed")

    for seg in segments:
        if _segment_name(seg) in FORBIDDEN_SEGMENTS:
            raise refuse(f"'{seg}' is a forbidden action")

    if verb != "GET" and parts.query:
        raise refuse("query strings are only allowed on GET")

    for rule in RULES:
        if rule.method != verb:
            continue
        match = rule.pattern.fullmatch(path)
        if match is None:
            continue
        if rule.owned_draft and not is_owned_draft(match.group("draft_id")):
            raise refuse("PATCH is allowed only on a draft this tool created")
        if rule.owned_todo:
            groups = match.groupdict()
            if not is_owned_todo(groups["list_id"], groups.get("task_id")):
                raise refuse("To Do writes are allowed only on this tool's list and tasks")
        query = f"?{parts.query}" if parts.query else ""
        return CheckedRequest(
            method=verb,  # type: ignore[arg-type]  # narrowed by the check above
            url=f"{GRAPH_ROOT}{raw_path}{query}",
            path=path,
            rule=rule,
        )

    raise refuse("no allow-list rule matches")
