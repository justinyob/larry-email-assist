"""Closing tasks in bulk: several ids at once, and `dismiss --before DATE`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from assistant import cli
from assistant.db.store import NewTask, Store, TaskRow
from tests.builders import NOW, mail, store_mail

runner = CliRunner()
_conv = iter(range(1000))


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Store]:
    store = Store.open(tmp_path / "data" / "assistant.db")  # ASSISTANT_DATA_DIR (conftest)
    yield store
    store.close()


def task(store: Store, *, days_ago: float, kind: str = "action", title: str = "Do it") -> TaskRow:
    conv = f"conv-{next(_conv)}"
    row = store_mail(store, mail(subject=title, conversation_id=conv, hours_ago=days_ago * 24))
    store.commit_triage(
        row.id,
        status="done",
        category="action_for_me",
        triage_json={},
        tasks=[NewTask(title, None, kind, "Alex", None, None)],
    )
    (created,) = store.tasks_in_conversation(conv)
    return created


def status(store: Store, task_id: int) -> str:
    found = store.get_task(task_id)
    assert found is not None
    return found.status


def days_back(days: int) -> str:
    """A cutoff date `days` before the builders' clock; tasks here are >= 2 days either side."""
    return (NOW - timedelta(days=days)).date().isoformat()


def test_done_and_dismiss_take_several_ids(db: Store) -> None:
    a, b, c = (task(db, days_ago=1, title=t) for t in ("First", "Second", "Third"))
    result = runner.invoke(cli.app, ["done", str(a.id), str(b.id)])
    assert result.exit_code == 0, result.output
    assert f"#{a.id} done: First" in result.output and f"#{b.id} done: Second" in result.output

    # One bad id is reported; the others are still closed, and the exit code says so.
    result = runner.invoke(cli.app, ["dismiss", str(c.id), "999", str(a.id)])
    assert result.exit_code == 1
    assert f"#{c.id} dismissed: Third" in result.output
    assert "No task #999." in result.output and "is already done" in result.output
    assert [status(db, t.id) for t in (a, b, c)] == ["done", "done", "dismissed"]


def test_dismiss_before_asks_then_closes_older_tasks_only(db: Store) -> None:
    old = [task(db, days_ago=d) for d in (10, 6)]
    recent = task(db, days_ago=1)
    args = ["dismiss", "--before", days_back(3)]

    declined = runner.invoke(cli.app, args, input="n\n")
    assert declined.exit_code == 0
    assert f"Dismiss 2 open or drafted task(s) from mail received before {days_back(3)}?" in (
        declined.output
    )
    assert "Nothing changed." in declined.output
    assert status(db, old[0].id) == "open"

    result = runner.invoke(cli.app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert "Dismissed 2 task(s)." in result.output
    assert "Do it" not in result.output  # counts only, no titles
    assert [status(db, t.id) for t in old] == ["dismissed", "dismissed"]
    assert status(db, recent.id) == "open"
    closed = db.get_task(old[0].id)
    assert closed is not None
    assert closed.resolution_note == f"dismissed in bulk: mail before {days_back(3)}"

    again = runner.invoke(cli.app, [*args, "--yes"])
    assert f"No open or drafted tasks from mail received before {days_back(3)}." in again.output


def test_dismiss_before_by_kind_and_drafts(db: Store) -> None:
    action = task(db, days_ago=8, kind="action")
    reply = task(db, days_ago=8, kind="reply")
    in_outlook = task(db, days_ago=8, kind="both")
    local_draft = db.add_draft(reply.id, "Hi", model="m")
    outlook_draft = db.add_draft(in_outlook.id, "Hi", model="m", graph_draft_id="AAMkD1=")

    result = runner.invoke(
        cli.app, ["dismiss", "--before", days_back(3), "--kind", "action", "--yes"]
    )
    assert "Dismissed 1 task(s)." in result.output
    assert status(db, action.id) == "dismissed" and status(db, reply.id) == "open"

    result = runner.invoke(
        cli.app, ["dismiss", "--before", days_back(3), "--kind", "reply", "--kind", "both", "--yes"]
    )
    assert "Dismissed 2 task(s)." in result.output
    assert db.get_draft_status(local_draft) == "abandoned"  # never goes to Outlook
    assert db.get_draft_status(outlook_draft) == "created"  # the tool cannot delete it


def test_reopen_after_bulk_dismiss(db: Store) -> None:
    old = task(db, days_ago=10)
    runner.invoke(cli.app, ["dismiss", "--before", days_back(3), "--yes"])
    result = runner.invoke(cli.app, ["reopen", str(old.id)])
    assert result.exit_code == 0, result.output
    assert status(db, old.id) == "open"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["dismiss"], "Give one or more task numbers, or --before DATE."),
        (["dismiss", "1", "--before", "2026-12-01"], "not both"),
        (["dismiss", "1", "--yes"], "go with --before"),
        (["dismiss", "1", "--kind", "action"], "go with --before"),
    ],
)
def test_dismiss_argument_errors(db: Store, args: list[str], message: str) -> None:
    task(db, days_ago=10)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 2 and message in result.output
    assert db.list_tasks()[0].task.status == "open"


def test_dismiss_before_rejects_a_bad_date(db: Store) -> None:
    result = runner.invoke(cli.app, ["dismiss", "--before", "04/12/2026"])
    assert result.exit_code == 2


def test_store_close_tasks_skips_inactive_and_unknown(db: Store) -> None:
    a, b = task(db, days_ago=1), task(db, days_ago=1)
    db.close_task(a.id, "done", "x")
    assert db.close_tasks([a.id, b.id, 999], "dismissed", "bulk") == 1
    assert (status(db, a.id), status(db, b.id)) == ("done", "dismissed")
    assert db.close_tasks([], "dismissed", "bulk") == 0
