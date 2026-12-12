"""Retention (decided 2026-12-12): mail text older than the period is purged daily; the eval
set and threads with open work keep theirs, and the text is gone from the file itself."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from assistant import cli
from assistant.config import Settings
from assistant.db.store import NewResearchHit, NewTask, PurgeCounts, Store, TaskRow
from assistant.evals.label import (
    ResolveLabel,
    TriageLabel,
    append_label,
    append_resolve_label,
    labels_path,
    resolve_labels_path,
)
from assistant.llm.schemas import TaskInput
from assistant.retention import Retention, last_purge, purge
from tests.builders import ME, NOW, mail, store_mail
from tests.graphfake import FakeGraph
from tests.llmfake import FakeModel
from tests.test_cli_phase3 import db, fakes, runner, signed_in

__all__ = ["db", "fakes", "signed_in"]  # pytest fixtures

MARK = "zqxretain"
DAYS = 90
PURGE_AT = NOW  # everything below is placed relative to this
OLD = 24 * 120.0  # hours ago: older than 90 days
RECENT = 24 * 10.0
LONG_AGO = (NOW - timedelta(days=120)).isoformat(timespec="seconds")


def body(store: Store, message_id: str) -> tuple[str | None, str | None]:
    row = store.conn.execute(
        "SELECT body_text, unique_body_text FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    return row[0], row[1]


def message(store: Store, conv: str, hours_ago: float, *, out: bool = False) -> str:
    msg = mail(
        subject=f"Subject {conv}",
        body=f"Body {MARK} {conv}",
        conversation_id=conv,
        hours_ago=hours_ago,
        sender=ME if out else mail().sender,
    )
    row = store_mail(
        store, msg, folder="sentitems" if out else "inbox", direction="out" if out else "in"
    )
    return row.id


def task_for(store: Store, message_id: str, conv: str) -> TaskRow:
    store.commit_triage(
        message_id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(f"Reply {conv}", "", "reply", "Alex", None, None)],
    )
    (task,) = [t for t in store.tasks_in_conversation(conv) if t.source_message_id == message_id]
    return task


def close_long_ago(store: Store, task_id: int) -> None:
    store.conn.execute(
        "UPDATE tasks SET status = 'done', closed_via = 'hand', closed_at = ?, updated_at = ? "
        "WHERE id = ?",
        (LONG_AGO, LONG_AGO, task_id),
    )


def hit(store: Store, task_id: int) -> None:
    store.commit_research(
        task_id,
        "done",
        [
            NewResearchHit(
                "message",
                f"m-{task_id}",
                f"Hit {MARK}",
                f"snippet {MARK}",
                "Pat",
                "2026-07-01",
                "https://outlook.office365.com/x",
                f"query {MARK}",
                f"hit body {MARK}",
            )
        ],
    )


@dataclass
class World:
    old_closed: str  # old, its task closed long ago: purged
    old_open: str  # old, but its thread has an open task: kept
    old_live_draft: str  # old, its thread has a live draft: kept
    old_labelled: str  # old, in the triage eval set: kept
    old_reply: str  # old sent reply in a check-off label: kept
    old_request: str  # its request: kept
    recent: str  # recent: kept
    ended_draft: int  # draft that ended long ago: text purged
    live_draft: int
    closed_task: TaskRow
    open_task: TaskRow


def build(store: Store, evalset: Path) -> World:
    old_closed = message(store, "conv-closed", OLD)
    closed_task = task_for(store, old_closed, "conv-closed")
    hit(store, closed_task.id)
    ended = store.add_draft(closed_task.id, f"Draft {MARK}", model="m.gguf")
    store.conn.execute(
        "UPDATE drafts SET status = 'sent', quoted_html = ?, updated_at = ? WHERE id = ?",
        (f"<p>quote {MARK}</p>", LONG_AGO, ended),
    )
    close_long_ago(store, closed_task.id)

    old_open = message(store, "conv-open", OLD)
    open_task = task_for(store, old_open, "conv-open")
    hit(store, open_task.id)

    old_live_draft = message(store, "conv-live", OLD)
    live_task = task_for(store, old_live_draft, "conv-live")
    live = store.add_draft(live_task.id, f"Live {MARK}", model="m.gguf")
    close_long_ago(store, live_task.id)  # the draft still covers the thread

    old_labelled = message(store, "conv-label", OLD)
    append_label(labels_path(evalset), TriageLabel(message_id=old_labelled, category="fyi"))

    old_request = message(store, "conv-resolve", OLD + 2)
    old_reply = message(store, "conv-resolve", OLD, out=True)
    append_resolve_label(
        resolve_labels_path(evalset),
        ResolveLabel(
            message_id=old_reply,
            task_id=999,
            task=TaskInput(title="t", kind="reply"),
            request_message_id=old_request,
            verdict="yes",
        ),
    )

    recent = message(store, "conv-recent", RECENT)
    return World(
        old_closed,
        old_open,
        old_live_draft,
        old_labelled,
        old_reply,
        old_request,
        recent,
        ended,
        live,
        closed_task,
        open_task,
    )


def test_old_text_is_emptied_and_the_eval_set_and_open_work_are_kept(
    store: Store, tmp_path: Path
) -> None:
    w = build(store, tmp_path)
    counts = purge(store, tmp_path, DAYS, PURGE_AT)
    assert counts == PurgeCounts(messages=1, drafts=1, research_hits=1)

    assert body(store, w.old_closed) == ("", "")  # '' not NULL: sync must not refetch it
    row = store.get_message(w.old_closed)
    assert row is not None and row.subject == "Subject conv-closed"  # the row stays
    for kept in (
        w.old_open,
        w.old_live_draft,
        w.old_labelled,
        w.old_reply,
        w.old_request,
        w.recent,
    ):
        assert MARK in (body(store, kept)[0] or ""), kept

    ended = store.conn.execute(
        "SELECT body_text, quoted_html, status FROM drafts WHERE id = ?", (w.ended_draft,)
    ).fetchone()
    assert tuple(ended) == ("", None, "sent")
    live = store.get_draft(w.live_draft)
    assert live is not None and MARK in live.body_text

    (closed_hit,) = store.research_hits([w.closed_task.id])
    assert not closed_hit.snippet and closed_hit.body_text is None
    assert closed_hit.title == f"Hit {MARK}" and closed_hit.web_url  # source still listed
    (open_hit,) = store.research_hits([w.open_task.id])
    assert open_hit.snippet == f"snippet {MARK}"

    task = store.get_task(w.closed_task.id)
    assert task is not None and task.title == "Reply conv-closed"  # the task list stays

    assert purge(store, tmp_path, DAYS, PURGE_AT) == PurgeCounts(0, 0, 0)  # idempotent


def test_dry_run_counts_and_changes_nothing(store: Store, tmp_path: Path) -> None:
    w = build(store, tmp_path)
    assert purge(store, tmp_path, DAYS, PURGE_AT, dry_run=True) == PurgeCounts(1, 1, 1)
    assert MARK in (body(store, w.old_closed)[0] or "")


def test_purged_text_is_gone_from_the_database_file(tmp_path: Path) -> None:
    path = tmp_path / "db" / "assistant.db"
    store = Store.open(path)
    secret = "zqxsecretbody" * 50  # long enough to need its own page
    msg = mail(subject="s", body=secret, conversation_id="conv-s", hours_ago=OLD)
    store_mail(store, msg)
    store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert secret.encode() in path.read_bytes()

    assert purge(store, tmp_path / "evalset", DAYS, PURGE_AT).messages == 1
    files = [p for p in path.parent.iterdir() if p.is_file()]
    assert not any(b"zqxsecretbody" in p.read_bytes() for p in files)
    store.close()
    assert not any(b"zqxsecretbody" in p.read_bytes() for p in path.parent.iterdir())


def test_runner_purges_at_most_once_a_day(store: Store, tmp_path: Path) -> None:
    clock = [PURGE_AT]
    retention = Retention(store, tmp_path, DAYS, clock=lambda: clock[0])
    w = build(store, tmp_path)
    assert retention.maybe_run() == PurgeCounts(1, 1, 1)
    last = last_purge(store)
    assert last is not None and last.counts == PurgeCounts(1, 1, 1)

    store.conn.execute("UPDATE tasks SET status = 'dismissed' WHERE id = ?", (w.open_task.id,))
    clock[0] = PURGE_AT + timedelta(hours=23)
    assert retention.maybe_run() is None  # not yet a day
    clock[0] = PURGE_AT + timedelta(hours=24)
    assert retention.maybe_run() == PurgeCounts(1, 0, 0)  # the thread no longer has open work


def test_retention_off_and_unreadable_eval_set(store: Store, tmp_path: Path) -> None:
    build(store, tmp_path)
    assert Retention(store, tmp_path, 0).maybe_run() is None
    labels_path(tmp_path).write_text("not json\n", encoding="utf-8")
    assert Retention(store, tmp_path, DAYS, clock=lambda: PURGE_AT).maybe_run() is None
    assert last_purge(store) is None  # skipped, not recorded as run


def test_retention_days_setting() -> None:
    assert Settings().retention_days == 90
    assert Settings(retention_days=0).retention_days == 0
    assert Settings(retention_days=14).retention_days == 14
    with pytest.raises(ValidationError, match="at least 14"):
        Settings(retention_days=9)


# -- CLI and review page ------------------------------------------------------------------------


def test_purge_command_prints_counts_only(db: Store, tmp_path: Path) -> None:
    w = build(db, tmp_path / "data" / "evalset")
    db.conn.execute(
        "UPDATE messages SET received_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
        (w.old_closed,),
    )
    dry = runner.invoke(cli.app, ["purge", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert dry.output.startswith("Would purge mail text older than 90 days: ")
    assert MARK not in dry.output and "conv-" not in dry.output
    assert MARK in (body(db, w.old_closed)[0] or "")
    done = runner.invoke(cli.app, ["purge"])
    assert done.output.startswith("Purged mail text older than 90 days: ")
    assert body(db, w.old_closed) == ("", "")


def test_run_purges_once_and_reports_it(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    first = runner.invoke(cli.app, ["run", "--once"])
    assert first.exit_code == 0, first.output
    assert "; purged: 0 message(s), 0 draft(s), 0 research hit(s)" in first.output
    second = runner.invoke(cli.app, ["run", "--once"])
    assert "purged:" not in second.output  # once a day
    assert last_purge(db) is not None
