"""Mirror tasks to Microsoft To Do (docs/PLAN.md, Phase 5b). Off unless ASSISTANT_TODO_SYNC.

Each `run` cycle calls `pull` right after mail sync and `push` at the end:

- pull reads the changes in the list since the last delta link. A task you completed in To Do
  is closed here as done; one you un-completed is reopened; one you deleted (or moved to
  another list) is left alone here and never recreated. A To Do task carrying our externalId
  whose create was cut short by a crash is adopted, so no second one is made.
- push creates a To Do task for each active task that has none (title, a short body, the due
  date and a link to the message), and sets the status of mirrored tasks closed or reopened
  here.

`todo_status` holds the status last pushed or seen, so a change made in To Do is told apart
from the tool's own: our PATCH comes back in the next delta with the status we already hold,
and nothing happens. Only tasks active when sync is on are mirrored; closed ones never go to
To Do.

Failures: the list missing (create it in To Do with the name in ASSISTANT_TODO_LIST) skips
both steps. A 4xx on one task marks it failed until `run --retry-errors`; any other Graph
error or a network error stops the step until the next cycle.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from assistant.db.store import (
    TODO_COMPLETED,
    TODO_NOT_STARTED,
    Store,
    TaskRow,
    TaskStateError,
)
from assistant.graph.client import GraphError
from assistant.graph.mail import GraphProtocolError
from assistant.graph.todo import GraphTodo, NewTodoTask
from assistant.mailbox import DeltaReset

log = logging.getLogger(__name__)

STOPPING_ERRORS = (GraphError, GraphProtocolError, httpx.TransportError)


@dataclass(slots=True)
class TodoRunResult:
    list_missing: bool = False
    completed_here: int = 0  # closed locally because you completed them in To Do
    reopened_here: int = 0
    removed: int = 0  # deleted or moved in To Do
    adopted: int = 0
    created: int = 0
    updated: int = 0  # status pushed to To Do
    errors: int = 0  # tasks marked failed
    requeued: int = 0
    graph_error: str | None = None


def todo_body(task: TaskRow) -> str:
    """A short body: who asked, the question and the detail. Mail text, never the full body."""
    lines = []
    if task.requester:
        lines.append(f"From: {task.requester}")
    if task.question_text:
        lines.append(f"Question: {task.question_text}")
    if task.detail:
        lines.append(task.detail)
    lines.append(f"Assistant task #{task.id}")
    return "\n".join(lines)


def _error_text(exc: Exception) -> str:
    if isinstance(exc, GraphError):
        return f"HTTP {exc.status}" + (f" {exc.code}" if exc.code else "")
    return type(exc).__name__


class TodoProcessor:
    def __init__(self, store: Store, todo: GraphTodo, list_name: str) -> None:
        self._store = store
        self._todo = todo
        self._list_name = list_name
        self._list_id: str | None = None
        # Whether this cycle's pull read the list to the end. A task left `creating` by a
        # crash is created again only then: had its POST gone through, the pull adopted it.
        self._pulled = False

    def _ensure_list(self, result: TodoRunResult) -> str | None:
        if self._list_id is None:
            list_id = self._todo.find_list(self._list_name)
            if list_id is None:
                result.list_missing = True
                return None
            self._store.set_todo_list(list_id, self._list_name)
            self._list_id = list_id
        return self._list_id

    # -- pull --------------------------------------------------------------------------------

    def pull(self) -> TodoRunResult:
        result = TodoRunResult()
        self._pulled = False
        try:
            list_id = self._ensure_list(result)
            if list_id is None:
                return result
            link = self._store.todo_delta_link(list_id)
            try:
                self._read(list_id, link, result)
            except DeltaReset:
                log.warning("To Do delta link expired; reading the whole list again")
                self._store.set_todo_delta_link(list_id, None)
                self._read(list_id, None, result)
            self._pulled = True
        except STOPPING_ERRORS as exc:
            result.graph_error = _error_text(exc)
            log.warning("To Do read stopped: %s", result.graph_error)
        return result

    def _read(self, list_id: str, link: str | None, result: TodoRunResult) -> None:
        for page in self._todo.delta_pages(list_id, link):
            for item in page.items:
                self._apply(list_id, item.id, item.status, item.removed, item.local_task_id, result)
            if page.delta_link:
                # Stored only after every page applied; applying is idempotent, so a crash
                # mid-round just replays it.
                self._store.set_todo_delta_link(list_id, page.delta_link)

    def _apply(
        self,
        list_id: str,
        todo_id: str,
        status: str | None,
        removed: bool,
        local_id: int | None,
        result: TodoRunResult,
    ) -> None:
        task = self._store.task_by_todo_id(todo_id)
        if task is None:
            if removed or local_id is None:
                return  # not ours (or already gone)
            candidate = self._store.get_task(local_id)
            if candidate is None or candidate.todo_state not in (None, "creating"):
                return
            if self._store.record_todo_task(local_id, list_id, todo_id, status or TODO_NOT_STARTED):
                result.adopted += 1
            task = self._store.get_task(local_id)
            if task is None:
                return
        if task.todo_state == "removed":
            return
        if removed:
            self._store.todo_removed(task.id)
            result.removed += 1
            return
        if status is None:
            return
        done_there = status == TODO_COMPLETED
        was_done_there = task.todo_status == TODO_COMPLETED
        if done_there and not was_done_there and task.active:
            if self._store.complete_from_todo(task.id, status):
                result.completed_here += 1
            return
        if not done_there and was_done_there and not task.active:
            try:
                self._store.reopen_task(task.id, how="in To Do")
                result.reopened_here += 1
            except TaskStateError:
                pass
        self._store.set_todo_status(task.id, status)

    # -- push --------------------------------------------------------------------------------

    def push(self, *, retry_errors: bool = False) -> TodoRunResult:
        result = TodoRunResult()
        if retry_errors:
            result.requeued = self._store.requeue_todo_errors()
        try:
            list_id = self._ensure_list(result)
            if list_id is None:
                return result
            for task in self._store.todo_to_create():
                self._create(list_id, task, result)
            for task in self._store.todo_to_update():
                self._update(task, result)
        except STOPPING_ERRORS as exc:
            result.graph_error = _error_text(exc)
            log.warning("To Do write stopped: %s", result.graph_error)
        return result

    def _create(self, list_id: str, task: TaskRow, result: TodoRunResult) -> None:
        if task.todo_state == "creating" and not self._pulled:
            return  # may exist already; wait for a pull to adopt it
        if not self._store.begin_todo_create(task.id, list_id):
            return
        source = self._store.get_message(task.source_message_id)
        new = NewTodoTask(
            task_id=task.id,
            title=task.title,
            body=todo_body(task),
            due_date=task.due_date,
            web_url=None if source is None else source.web_link,
            link_text=(source.subject if source is not None else None) or "Open the email",
        )
        try:
            todo_id, status = self._todo.create_task(list_id, new)
        except GraphError as exc:
            if 400 <= exc.status < 500 and exc.status != 429:
                self._store.todo_failed(task.id, _error_text(exc))
                result.errors += 1
                log.warning("To Do create failed for task %d: %s", task.id, _error_text(exc))
                return
            raise  # stays `creating`: the next pull adopts it if the POST went through
        self._store.record_todo_task(task.id, list_id, todo_id, status)
        result.created += 1

    def _update(self, task: TaskRow, result: TodoRunResult) -> None:
        if task.todo_list_id is None or task.todo_task_id is None:
            return
        status = TODO_NOT_STARTED if task.active else TODO_COMPLETED
        try:
            self._todo.set_status(task.todo_list_id, task.todo_task_id, status)
        except GraphError as exc:
            if exc.status == 404:
                self._store.todo_removed(task.id)  # deleted in To Do meanwhile
                result.removed += 1
                return
            if 400 <= exc.status < 500 and exc.status != 429:
                self._store.todo_failed(task.id, _error_text(exc))
                result.errors += 1
                return
            raise
        self._store.set_todo_status(task.id, status)
        result.updated += 1
