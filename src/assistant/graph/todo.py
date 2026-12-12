"""Microsoft To Do through Graph (`Tasks.ReadWrite`, Phase 5b).

The only writes are a task create in this tool's list and a status PATCH of a task this tool
created there; the allow-list enforces both (it asks `Store.owns_todo`). The list itself is
created by you in To Do: creating lists is not on CLAUDE.md's write list.

Checked against Microsoft Learn on 2026-12-12 (todo-list-lists, todotasklist-post-tasks,
todotask-update, todotask-delta, todotask, linkedresource):

- `GET /me/todo/lists` returns todoTaskList objects (`id`, `displayName`, ...); collections
  page with `@odata.nextLink`. It is called with no query options (see `find_list`).
- `POST /me/todo/lists/{list}/tasks` (201) takes a todoTask, including `linkedResources`
  inline (`webUrl`, `applicationName`, `displayName`, `externalId`). `webUrl` is optional.
- `PATCH /me/todo/lists/{list}/tasks/{task}` (200) sets `status` (`notStarted`, `inProgress`,
  `completed`, `waitingOnOthers`, `deferred`).
- `GET /me/todo/lists/{list}/tasks/delta` supports `$select` and `$expand`; query options go
  on the first request only, then `@odata.nextLink` / `@odata.deltaLink` are followed
  verbatim. `linkedResources` is a relationship, so it needs `$expand`.
- A task's id "changes when the item is moved from one list to another".

Not documented, handled defensively: whether deleted tasks come back as `@removed` items in a
todoTask delta (as in the delta overview); an expired delta token (treated like mail: 410 or
`syncStateNotFound` restarts the round).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from assistant.graph.client import GraphClient, GraphError
from assistant.graph.mail import GraphProtocolError, is_reset_error
from assistant.mailbox import DeltaReset

log = logging.getLogger(__name__)

APPLICATION_NAME = "Email assistant"
EXTERNAL_ID_PREFIX = "assistant-task-"
DELTA_FIELDS = "id,status,lastModifiedDateTime"
TITLE_MAX = 255
LIST_MAX_PAGES = 20


def external_id(task_id: int) -> str:
    return f"{EXTERNAL_ID_PREFIX}{task_id}"


def task_id_from_external(value: object) -> int | None:
    if isinstance(value, str) and value.startswith(EXTERNAL_ID_PREFIX):
        rest = value[len(EXTERNAL_ID_PREFIX) :]
        if rest.isdigit():
            return int(rest)
    return None


@dataclass(frozen=True, slots=True)
class NewTodoTask:
    """What goes to To Do for one local task. Title, body and link text come from mail."""

    task_id: int
    title: str
    body: str
    due_date: str | None  # YYYY-MM-DD
    web_url: str | None
    link_text: str

    def payload(self) -> dict[str, Any]:
        link: dict[str, Any] = {
            "applicationName": APPLICATION_NAME,
            "displayName": self.link_text[:TITLE_MAX] or "Open the email",
            "externalId": external_id(self.task_id),
        }
        if self.web_url and self.web_url.lower().startswith("https://"):
            link["webUrl"] = self.web_url
        data: dict[str, Any] = {
            "title": self.title[:TITLE_MAX] or "(untitled task)",
            "body": {"content": self.body, "contentType": "text"},
            "linkedResources": [link],
        }
        if self.due_date:
            # Noon UTC lands on the same calendar day in every time zone from UTC-11 to UTC+11,
            # so To Do shows the date the mail asked for wherever you are.
            data["dueDateTime"] = {"dateTime": f"{self.due_date}T12:00:00", "timeZone": "UTC"}
        return data


@dataclass(frozen=True, slots=True)
class TodoItem:
    """One entry of a delta page: a task's id and status, or its removal."""

    id: str
    status: str | None
    removed: bool
    local_task_id: int | None  # from our linkedResource's externalId, if it has one


@dataclass(slots=True)
class TodoPage:
    items: list[TodoItem] = field(default_factory=list)
    next_link: str | None = None
    delta_link: str | None = None


def parse_todo_page(data: dict[str, Any]) -> TodoPage:
    page = TodoPage(next_link=data.get("@odata.nextLink"), delta_link=data.get("@odata.deltaLink"))
    if not page.next_link and not page.delta_link:
        raise GraphProtocolError("To Do delta page has neither nextLink nor deltaLink")
    for raw in data.get("value", []):
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            continue
        local = None
        for link in raw.get("linkedResources") or []:
            if isinstance(link, dict) and (found := task_id_from_external(link.get("externalId"))):
                local = found
                break
        status = raw.get("status")
        page.items.append(
            TodoItem(
                id=raw["id"],
                status=status if isinstance(status, str) else None,
                removed="@removed" in raw,
                local_task_id=local,
            )
        )
    return page


class GraphTodo:
    def __init__(self, graph: GraphClient) -> None:
        self._graph = graph

    def find_list(self, display_name: str) -> str | None:
        """The id of the list with this name (case-insensitive), or None.

        No query options: the docs say only that "some" are supported, and `$select` was
        refused with 400 invalidRequest on the first live run (2026-12-12)."""
        url: str | None = "/me/todo/lists"
        params: dict[str, str] | None = None
        wanted = display_name.casefold()
        for _ in range(LIST_MAX_PAGES):
            if url is None:
                break
            data = self._graph.get_json(url, params=params)
            for item in data.get("value", []):
                if (
                    isinstance(item, dict)
                    and isinstance(item.get("displayName"), str)
                    and item["displayName"].casefold() == wanted
                    and isinstance(item.get("id"), str)
                ):
                    return str(item["id"])
            next_link = data.get("@odata.nextLink")
            url, params = (str(next_link), None) if next_link else (None, None)
        return None

    def create_task(self, list_id: str, task: NewTodoTask) -> tuple[str, str]:
        """Create the task. Returns its id and status. Not safe to repeat (no retry on 503)."""
        response = self._graph.request(
            "POST", f"/me/todo/lists/{list_id}/tasks", json=task.payload()
        )
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise GraphProtocolError("To Do create returned no task id")
        status = data.get("status")
        return data["id"], status if isinstance(status, str) else "notStarted"

    def set_status(self, list_id: str, todo_task_id: str, status: str) -> None:
        self._graph.request(
            "PATCH", f"/me/todo/lists/{list_id}/tasks/{todo_task_id}", json={"status": status}
        )

    def delta_pages(self, list_id: str, delta_link: str | None) -> Iterator[TodoPage]:
        """Pages of changes since `delta_link`, or every task in the list without one. Raises
        DeltaReset when a stored link has expired."""
        url: str
        params: dict[str, str] | None
        if delta_link:
            url, params = delta_link, None
        else:
            url = f"/me/todo/lists/{list_id}/tasks/delta"
            params = {"$select": DELTA_FIELDS, "$expand": "linkedResources"}
        while True:
            try:
                data = self._graph.get_json(url, params=params)
            except GraphError as exc:
                if params is None and is_reset_error(exc):
                    raise DeltaReset(str(exc)) from exc
                raise
            page = parse_todo_page(data)
            yield page
            if page.delta_link:
                return
            url, params = str(page.next_link), None
