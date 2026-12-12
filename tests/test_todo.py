"""Phase 5b: tasks mirrored to Microsoft To Do, and To Do changes brought back."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest
import respx

from assistant.cli import _todo_line
from assistant.config import DEFAULT_AUTOMATED_SENDER_PATTERNS, UserIdentity
from assistant.db.store import NewTask, Store, TaskRow
from assistant.graph.allowlist import ForbiddenGraphRequest
from assistant.graph.auth import scopes_for
from assistant.graph.client import GraphClient
from assistant.graph.mail import GraphMailSource
from assistant.graph.todo import GraphTodo, NewTodoTask, external_id
from assistant.llm.client import LLMClient
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.resolve import ResolveProcessor
from assistant.pipeline.runner import Runner
from assistant.pipeline.todo import TodoProcessor, TodoRunResult
from assistant.pipeline.triage import TriageProcessor
from tests.builders import mail, store_mail
from tests.graphfake import ME, TODO_LIST_ID, FakeGraph, FakeTodoTask, error_response, fail_once
from tests.llmfake import BASE, FakeModel


@dataclass
class Env:
    store: Store
    graph: FakeGraph
    client: GraphClient

    def processor(self, list_name: str = "Assistant") -> TodoProcessor:
        return TodoProcessor(self.store, GraphTodo(self.client), list_name)

    def cycle(self, processor: TodoProcessor | None = None) -> tuple[TodoRunResult, TodoRunResult]:
        p = processor or self.processor()
        return p.pull(), p.push()

    def task(self, task_id: int) -> TaskRow:
        found = self.store.get_task(task_id)
        assert found is not None
        return found


@pytest.fixture
def env(store: Store) -> Iterator[Env]:
    graph = FakeGraph()
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        client = GraphClient(
            lambda: "synthetic-token",
            http=httpx.Client(),
            is_owned_draft=store.owns_draft,
            is_owned_todo=store.owns_todo,
            sleep=lambda s: None,
        )
        yield Env(store, graph, client)


def make_task(
    env: Env,
    title: str = "Send the Q3 figures",
    *,
    conv: str = "conv-T",
    due: str | None = "2026-12-18",
    subject: str = "Q3 figures",
) -> TaskRow:
    row = store_mail(env.store, mail(subject=subject, conversation_id=conv))
    env.store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(title, "Figures for the board pack.", "reply", "Alex", due, "Can you?")],
    )
    (task,) = [t for t in env.store.tasks_in_conversation(conv) if t.source_message_id == row.id]
    return task


def only_todo(env: Env) -> FakeTodoTask:
    (todo,) = env.graph.todo_tasks.values()
    return todo


# -- push ---------------------------------------------------------------------------------------


def test_open_task_gets_one_todo_task_with_link_due_date_and_short_body(env: Env) -> None:
    task = make_task(env)
    _pull, push = env.cycle()

    assert push.created == 1
    todo = only_todo(env)
    assert todo.list_id == TODO_LIST_ID
    assert todo.payload["title"] == "Send the Q3 figures"
    assert todo.payload["body"] == {
        "content": "From: Alex\nQuestion: Can you?\nFigures for the board pack.\n"
        f"Assistant task #{task.id}",
        "contentType": "text",
    }
    # Noon UTC: the same calendar day in To Do from UTC-11 to UTC+11.
    assert todo.payload["dueDateTime"] == {"dateTime": "2026-12-18T12:00:00", "timeZone": "UTC"}
    (link,) = todo.payload["linkedResources"]
    source = env.store.get_message(task.source_message_id)
    assert source is not None
    assert link == {
        "applicationName": "Email assistant",
        "displayName": "Q3 figures",
        "externalId": external_id(task.id),
        "webUrl": source.web_link,
    }
    synced = env.task(task.id)
    assert (synced.todo_state, synced.todo_task_id, synced.todo_status) == (
        "synced",
        todo.id,
        "notStarted",
    )

    # Idempotent: the next cycle writes nothing (our own create comes back in the delta).
    before = len(env.graph.todo_writes())
    _pull, push = env.cycle()
    assert (push.created, push.updated) == (0, 0)
    assert len(env.graph.todo_writes()) == before
    assert env.task(task.id).status == "open"


def test_no_due_date_and_closed_tasks_are_not_mirrored(env: Env) -> None:
    open_task = make_task(env, due=None)
    closed = make_task(env, "Old one", conv="conv-old")
    env.store.close_task(closed.id, "dismissed", "dismissed by hand")
    env.cycle()

    todo = only_todo(env)
    assert "dueDateTime" not in todo.payload
    assert env.task(open_task.id).todo_state == "synced"
    assert env.task(closed.id).todo_state is None


def test_local_close_and_reopen_update_the_todo_status(env: Env) -> None:
    task = make_task(env)
    env.cycle()
    env.store.close_task(task.id, "done", "closed by hand")
    _pull, push = env.cycle()
    assert push.updated == 1
    assert only_todo(env).status == "completed"
    assert env.task(task.id).todo_status == "completed"

    # Our own PATCH comes back in the next delta: nothing changes here.
    pull, push = env.cycle()
    assert (pull.reopened_here, pull.completed_here, push.updated) == (0, 0, 0)
    assert env.task(task.id).status == "done"

    env.store.reopen_task(task.id)
    _pull, push = env.cycle()
    assert push.updated == 1
    assert only_todo(env).status == "notStarted"
    assert env.task(task.id).status == "open"


# -- pull -------------------------------------------------------------------------------------


def test_completed_on_your_phone_closes_the_task_here(env: Env) -> None:
    task = make_task(env)
    env.cycle()
    env.graph.todo_set_status(only_todo(env).id, "completed")

    pull, push = env.cycle()
    assert pull.completed_here == 1
    closed = env.task(task.id)
    assert (closed.status, closed.closed_via, closed.todo_status) == ("done", "todo", "completed")
    assert closed.closed_at is not None
    assert closed.resolution_note is not None
    assert "completed in To Do" in closed.resolution_note
    assert push.updated == 0  # already completed there: no PATCH back
    assert all(r.method != "PATCH" for r in env.graph.todo_writes())


def test_uncompleted_in_todo_reopens_without_an_eval_label(env: Env, tmp_path: object) -> None:
    task = make_task(env)
    env.cycle()
    todo_id = only_todo(env).id
    env.graph.todo_set_status(todo_id, "completed")
    env.cycle()
    env.graph.todo_set_status(todo_id, "inProgress")

    pull, push = env.cycle()
    assert pull.reopened_here == 1
    reopened = env.task(task.id)
    assert (reopened.status, reopened.closed_via, reopened.todo_status) == (
        "open",
        None,
        "inProgress",
    )
    assert reopened.resolution_note is not None
    assert "reopened in To Do" in reopened.resolution_note
    assert push.updated == 0  # not completed there, active here: in step


def test_deleted_in_todo_is_never_recreated_and_the_task_is_untouched(env: Env) -> None:
    task = make_task(env)
    env.cycle()
    env.graph.todo_delete(only_todo(env).id)

    pull, push = env.cycle()
    assert pull.removed == 1
    after = env.task(task.id)
    assert (after.status, after.todo_state) == ("open", "removed")
    assert push.created == 0
    # Closing it later writes nothing to To Do.
    env.store.close_task(task.id, "done", "closed by hand")
    _pull, push = env.cycle()
    assert (push.created, push.updated) == (0, 0)
    assert len(env.graph.todo_tasks) == 1


def test_patch_of_a_task_deleted_meanwhile_marks_it_removed(env: Env) -> None:
    task = make_task(env)
    processor = env.processor()
    processor.pull()
    processor.push()
    env.graph.todo_tasks[only_todo(env).id].deleted = True  # gone, delta not read yet
    env.store.close_task(task.id, "done", "closed by hand")

    push = processor.push()
    assert (push.removed, push.errors) == (1, 0)
    assert env.task(task.id).todo_state == "removed"


def test_tasks_not_ours_in_the_list_are_ignored(env: Env) -> None:
    mine = make_task(env)
    env.cycle()
    env.graph.todo_tasks["AAkSomeoneElse="] = FakeTodoTask(
        id="AAkSomeoneElse=", list_id=TODO_LIST_ID, payload={"title": "Buy milk"}
    )
    env.graph.todo_set_status("AAkSomeoneElse=", "completed")
    pull, _push = env.cycle()
    assert (pull.completed_here, pull.adopted) == (0, 0)
    assert env.task(mine.id).status == "open"


def test_delta_pages_are_followed_and_an_expired_link_restarts(env: Env) -> None:
    env.graph.todo_page_size = 2
    tasks = [make_task(env, f"Task {i}", conv=f"conv-{i}") for i in range(5)]
    env.cycle()
    for t in tasks:
        todo_id = env.task(t.id).todo_task_id
        assert todo_id is not None
        env.graph.todo_set_status(todo_id, "completed")

    pull, _push = env.cycle()
    assert pull.completed_here == 5
    assert all(env.task(t.id).status == "done" for t in tasks)

    link = env.store.todo_delta_link(TODO_LIST_ID)
    assert link is not None
    env.graph.todo_expired_tokens.add(link.rsplit("=", 1)[1])
    full_reads = len([r for r in env.graph.requests if "$expand" in r.url.params])
    pull, _push = env.cycle()
    assert pull.graph_error is None
    # Read the whole list again from the start; nothing changes, nothing is re-closed.
    assert len([r for r in env.graph.requests if "$expand" in r.url.params]) == full_reads + 1
    assert (pull.completed_here, pull.reopened_here) == (0, 0)


# -- crashes and failures ------------------------------------------------------------------------


def test_create_cut_short_after_the_post_is_adopted_not_duplicated(env: Env) -> None:
    task = make_task(env)
    processor = env.processor()
    processor.pull()  # finds the list
    assert env.store.begin_todo_create(task.id, TODO_LIST_ID)
    # The POST reached To Do, then the process died before recording it.
    GraphTodo(env.client).create_task(
        TODO_LIST_ID, NewTodoTask(task.id, task.title, "", None, None, "x")
    )
    posts = len(env.graph.posts())

    pull, push = env.cycle(env.processor())
    assert pull.adopted == 1
    assert push.created == 0
    assert len(env.graph.posts()) == posts
    assert env.task(task.id).todo_task_id == only_todo(env).id


def test_create_cut_short_before_the_post_is_created_after_a_pull(env: Env) -> None:
    task = make_task(env)
    env.store.set_todo_list(TODO_LIST_ID, "Assistant")
    assert env.store.begin_todo_create(task.id, TODO_LIST_ID)

    processor = env.processor()
    assert processor.push().created == 0  # no pull yet this run: wait, it might exist
    pull, push = env.cycle(processor)
    assert (pull.adopted, push.created) == (0, 1)
    assert env.task(task.id).todo_state == "synced"


def test_client_error_marks_the_task_failed_until_retry(env: Env) -> None:
    bad = make_task(env, "Bad", conv="conv-bad")
    good = make_task(env, "Good", conv="conv-good")
    env.graph.overrides.append(
        fail_once(
            lambda r: r.method == "POST" and b'"Bad"' in r.content,
            httpx.Response(400, json={"error": {"code": "invalidRequest"}}),
        )
    )
    _pull, push = env.cycle()
    assert (push.created, push.errors) == (1, 1)
    failed = env.task(bad.id)
    assert (failed.todo_state, failed.todo_note) == ("failed", "HTTP 400 invalidRequest")
    assert env.task(good.id).todo_state == "synced"

    _pull, push = env.cycle()  # not retried by itself
    assert push.created == 0
    push = env.processor().push(retry_errors=True)
    assert (push.requeued, push.created) == (1, 1)
    assert env.task(bad.id).todo_state == "synced"


def test_server_error_stops_the_step_and_the_next_cycle_recovers(env: Env) -> None:
    first = make_task(env, "First", conv="conv-1")
    second = make_task(env, "Second", conv="conv-2")
    env.graph.overrides.append(
        fail_once(lambda r: r.method == "POST", error_response(503, **{"Retry-After": "0"}))
    )
    _pull, push = env.cycle()
    assert push.graph_error == "HTTP 503 x"
    assert push.created == 0
    assert env.task(first.id).todo_state == "creating"  # POST may have gone through
    assert env.task(second.id).todo_state is None  # not reached

    _pull, push = env.cycle()
    assert push.created == 2
    assert len(env.graph.todo_tasks) == 2


def test_missing_list_skips_both_steps(env: Env) -> None:
    make_task(env)
    pull, push = env.cycle(env.processor("No such list"))
    assert pull.list_missing and push.list_missing
    assert env.graph.todo_writes() == []
    assert "list not found" in _todo_line(pull, push)


def test_writes_outside_our_list_or_tasks_are_refused(env: Env) -> None:
    todo = GraphTodo(env.client)
    with pytest.raises(ForbiddenGraphRequest):
        todo.set_status(TODO_LIST_ID, "AAkNotOurs=", "completed")  # list unknown yet
    env.store.set_todo_list(TODO_LIST_ID, "Assistant")
    with pytest.raises(ForbiddenGraphRequest):
        todo.set_status(TODO_LIST_ID, "AAkNotOurs=", "completed")
    with pytest.raises(ForbiddenGraphRequest):
        env.client.request("POST", "/me/todo/lists/AAMkOtherList=/tasks", json={"title": "x"})
    assert env.graph.todo_writes() == []


def test_list_name_matches_case_insensitively_and_follows_pages(env: Env) -> None:
    env.graph.todo_lists = {"AAMkTasks=": "Tasks", TODO_LIST_ID: "ASSISTANT"}
    make_task(env)
    _pull, push = env.cycle(env.processor("assistant"))
    assert push.created == 1


# -- wiring ------------------------------------------------------------------------------------


def test_tasks_readwrite_is_asked_for_only_when_sync_is_on() -> None:
    assert "Tasks.ReadWrite" not in scopes_for(())
    assert "Tasks.ReadWrite" in scopes_for((), todo=True)


def test_run_line_reports_counts_and_error_types_only() -> None:
    pull = TodoRunResult(completed_here=2, reopened_here=1)
    push = TodoRunResult(created=3, updated=1, errors=1, graph_error="HTTP 503 x")
    assert _todo_line(pull, push) == (
        "; To Do: 3 new, 1 updated, 2 completed there, 1 reopened there, 1 error(s)"
        " (write stopped: HTTP 503 x)"
    )
    assert _todo_line(None, None) == ""


def test_a_task_completed_in_todo_closes_within_one_poll_cycle(store: Store) -> None:
    """Done-when: synced mail -> task -> To Do; completed on the phone -> done here next cycle,
    before triage and drafting."""
    graph = FakeGraph()
    model = FakeModel(
        categories={"Q3 revenue figures": "needs_reply"},
        tasks={"Q3 revenue figures": [{"title": "Send Q3 revenue figures", "kind": "both"}]},
    )
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        model.install(router)
        client = GraphClient(
            lambda: "synthetic-token",
            http=httpx.Client(),
            is_owned_draft=store.owns_draft,
            is_owned_todo=store.owns_todo,
            sleep=lambda s: None,
        )
        llm = LLMClient(
            BASE,
            UserIdentity(name="Jordan Sample", email=ME["mail"], role="Ops"),
            recorder=store,
            http=httpx.Client(),
        )
        owner = Owner.build([ME["mail"]], [ME["displayName"]])
        runner = Runner(
            store=store,
            source=GraphMailSource(client),
            processor=TriageProcessor(
                store, llm, owner, compile_patterns(DEFAULT_AUTOMATED_SENDER_PATTERNS)
            ),
            resolver=ResolveProcessor(store, llm),
            todo=TodoProcessor(store, GraphTodo(client), "Assistant"),
            owner=owner,
            backfill_days=14,
            clock=lambda: graph.now,
            sleep=lambda s: None,
        )
        first = runner.cycle()
        assert first.todo_push is not None and first.todo_push.created >= 1
        (task,) = [t.task for t in store.list_tasks() if t.task.title == "Send Q3 revenue figures"]
        assert task.todo_task_id is not None
        graph.todo_set_status(task.todo_task_id, "completed")

        second = runner.cycle()
        assert second.todo_pull is not None and second.todo_pull.completed_here == 1
        closed = store.get_task(task.id)
        assert closed is not None
        assert (closed.status, closed.closed_via) == ("done", "todo")
