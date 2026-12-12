"""SQLite schema and typed helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from assistant.db.store import (
    SCHEMA_VERSION,
    LLMCallRecord,
    SchemaVersionError,
    Store,
    SyncState,
    apply_schema,
    connect,
    schema_version,
)

TABLES = {
    "sync_state",
    "messages",
    "tasks",
    "drafts",
    "draft_tasks",
    "research_hits",
    "llm_calls",
}


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows}


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_schema_creates_all_tables_and_is_idempotent(tmp_path: Path) -> None:
    conn = connect(tmp_path / "a.db")
    apply_schema(conn)
    apply_schema(conn)  # second run is a no-op
    assert table_names(conn) >= TABLES
    assert schema_version(conn) == SCHEMA_VERSION


def test_reapplying_sql_over_existing_tables_does_not_fail(tmp_path: Path) -> None:
    conn = connect(tmp_path / "a.db")
    apply_schema(conn)
    conn.execute("PRAGMA user_version = 0")  # force a re-run of the script
    apply_schema(conn)
    assert schema_version(conn) == SCHEMA_VERSION


V1_TASKS = """
CREATE TABLE tasks (
  id INTEGER PRIMARY KEY, conversation_id TEXT NOT NULL,
  source_message_id TEXT NOT NULL REFERENCES messages(id), title TEXT NOT NULL, detail TEXT,
  kind TEXT NOT NULL, requester TEXT, due_date TEXT, status TEXT NOT NULL DEFAULT 'open',
  resolved_by_message_id TEXT, resolution_note TEXT, todo_task_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""


V3_DRAFTS = """
CREATE TABLE drafts (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id), graph_draft_id TEXT,
  body_text TEXT NOT NULL, open_questions TEXT, model TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'created', created_at TEXT NOT NULL
);
"""


V4_RESEARCH_HITS = """
CREATE TABLE research_hits (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
  source_type TEXT NOT NULL, source_id TEXT, title TEXT, snippet TEXT, web_url TEXT,
  rank INTEGER, used INTEGER NOT NULL DEFAULT 0
);
"""


def downgrade_to_v7(conn: sqlite3.Connection) -> None:
    """Undo the v8 change: app_state."""
    conn.executescript("DROP TABLE app_state; PRAGMA user_version = 7;")


def downgrade_to_v6(conn: sqlite3.Connection) -> None:
    """Undo the v7 changes: the To Do columns and todo_lists."""
    downgrade_to_v7(conn)
    conn.executescript(
        "DROP INDEX idx_tasks_todo; DROP TABLE todo_lists;"
        "ALTER TABLE tasks DROP COLUMN todo_list_id; ALTER TABLE tasks DROP COLUMN todo_state;"
        "ALTER TABLE tasks DROP COLUMN todo_status; ALTER TABLE tasks DROP COLUMN todo_note;"
        "PRAGMA user_version = 6;"
    )


def downgrade_to_v5(conn: sqlite3.Connection) -> None:
    """Undo the v6 changes: closed_via, closed_at, sent_overlap and clicked_at."""
    downgrade_to_v6(conn)
    conn.executescript(
        "ALTER TABLE tasks DROP COLUMN closed_via; ALTER TABLE tasks DROP COLUMN closed_at;"
        "ALTER TABLE drafts DROP COLUMN sent_overlap;"
        "ALTER TABLE research_hits DROP COLUMN clicked_at; PRAGMA user_version = 5;"
    )


def downgrade_to_v4(conn: sqlite3.Connection) -> None:
    """Undo the v5 changes: research_status and the research_hits additions."""
    downgrade_to_v5(conn)
    conn.executescript(
        "DROP TABLE research_hits;"
        + V4_RESEARCH_HITS
        + "ALTER TABLE tasks DROP COLUMN research_status; PRAGMA user_version = 4;"
    )


def downgrade_drafts_to_v3(conn: sqlite3.Connection) -> None:
    """Replace the v4 drafts tables with the v1-v3 drafts table (unchanged until v4)."""
    downgrade_to_v4(conn)
    conn.executescript(
        "DROP TABLE draft_tasks; DROP TABLE drafts;"
        + V3_DRAFTS
        + "ALTER TABLE tasks DROP COLUMN redraft_requested;"
    )


def test_version_1_database_is_migrated_in_place(tmp_path: Path) -> None:
    """A Phase 0 database (as on the work machine) gains question_text and keeps its rows."""
    path = tmp_path / "v1.db"
    conn = connect(path)
    apply_schema(conn)
    downgrade_drafts_to_v3(conn)
    conn.executescript(
        "DROP TABLE resolutions; DROP TABLE tasks;"
        + V1_TASKS
        + "DROP INDEX IF EXISTS idx_tasks_status;"
        "PRAGMA user_version = 1;"
    )
    conn.execute(
        "INSERT INTO llm_calls (stage, model, ok, created_at) VALUES ('triage', 'm', 1, 'now')"
    )
    conn.close()
    assert "question_text" not in columns(connect(path), "tasks")

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert {"question_text", "redraft_requested"} <= columns(store.conn, "tasks")
    assert "reopened_at" in columns(store.conn, "resolutions")
    assert len(store.recent_llm_calls()) == 1
    indexes = {
        r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_tasks_status" in indexes
    store.close()
    Store.open(path).close()  # reopening is a no-op


def test_version_2_database_gains_resolutions_and_keeps_rows(tmp_path: Path) -> None:
    """A Phase 1 database (as on the work machine) gains the resolutions table."""
    from tests.builders import mail, store_mail

    path = tmp_path / "v2.db"
    store = Store.open(path)
    row = store_mail(store, mail(subject="Keep me"))
    downgrade_drafts_to_v3(store.conn)
    store.conn.executescript(
        "DROP TABLE resolutions; DROP INDEX IF EXISTS idx_resolutions_message;"
        "PRAGMA user_version = 2;"
    )
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert store.get_message(row.id) is not None
    assert {"task_id", "message_id", "verdict", "reopened_at"} <= columns(store.conn, "resolutions")
    store.close()


def test_version_3_database_gains_draft_tasks_and_keeps_rows(tmp_path: Path) -> None:
    """A Phase 2 database (as on the work machine) gains the v4 draft columns and draft_tasks;
    a draft row from before is linked to its task and given its conversation."""
    from assistant.db.store import NewTask
    from tests.builders import mail, store_mail

    path = tmp_path / "v3.db"
    store = Store.open(path)
    row = store_mail(store, mail(subject="Keep me", conversation_id="conv-K"))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask("Reply to Alex", "", "reply", "Alex", None, None)],
    )
    (task,) = store.tasks_in_conversation("conv-K")
    downgrade_drafts_to_v3(store.conn)
    store.conn.execute(
        "INSERT INTO drafts (task_id, body_text, model, created_at) VALUES (?, 'Old.', 'm', 'x')",
        (task.id,),
    )
    store.conn.execute("PRAGMA user_version = 3")
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert store.get_message(row.id) is not None
    assert store.get_task(task.id) == task
    assert {"conversation_id", "quoted_html", "change_key", "user_edited", "note"} <= columns(
        store.conn, "drafts"
    )
    (draft,) = store.live_drafts(task.id)
    assert draft.body_text == "Old."
    full = store.get_draft(draft.id)
    assert full is not None and full.conversation_id == "conv-K" and full.task_ids == (task.id,)
    store.close()


def test_version_4_database_gains_research_columns_and_keeps_rows(tmp_path: Path) -> None:
    """A Phase 3 database (as on the work machine) gains research_status and the research_hits
    columns; existing tasks are not researched yet (NULL)."""
    from assistant.db.store import NewResearchHit, NewTask
    from tests.builders import mail, store_mail

    path = tmp_path / "v4.db"
    store = Store.open(path)
    row = store_mail(store, mail(subject="Keep me", conversation_id="conv-R"))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask("Reply to Alex", "", "reply", "Alex", None, None)],
    )
    (task,) = store.tasks_in_conversation("conv-R")
    downgrade_to_v4(store.conn)
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert store.get_task(task.id) == task
    assert store.research_status(task.id) is None
    assert {"author", "hit_date", "query_text", "body_text"} <= columns(store.conn, "research_hits")
    hit = NewResearchHit("chat", "c1", "", "Budget is 40k", "Sam", "2026-12-01", "u", "budget")
    assert store.commit_research(task.id, "done", [hit])
    assert not store.commit_research(task.id, "done", [hit])  # replay is a no-op
    (stored,) = store.research_hits([task.id])
    assert (stored.snippet, stored.rank, stored.used) == ("Budget is 40k", 1, False)
    store.close()


def test_version_5_database_gains_eval_columns_and_backfills_closed_via(tmp_path: Path) -> None:
    """A Phase 4 database (as on the work machine) gains the v6 columns. Closed tasks are
    marked by how they closed: by a reply, by `dismiss --before` (bulk) or by hand."""
    from assistant.db.store import NewTask
    from tests.builders import mail, store_mail

    path = tmp_path / "v5.db"
    store = Store.open(path)
    row = store_mail(store, mail(subject="Keep me", conversation_id="conv-V"))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(t, "", "reply", "", None, None) for t in "ABCD"],
    )
    a, b, c, d = store.tasks_in_conversation("conv-V")
    downgrade_to_v5(store.conn)
    store.conn.execute(
        "UPDATE tasks SET status = 'done', resolved_by_message_id = ? WHERE id = ?",
        (row.id, a.id),
    )
    store.conn.execute(
        "UPDATE tasks SET status = 'dismissed', resolution_note = "
        "'dismissed in bulk: mail before 2026-12-12' WHERE id = ?",
        (b.id,),
    )
    store.conn.execute(
        "UPDATE tasks SET status = 'dismissed', resolution_note = 'dismissed by hand' WHERE id = ?",
        (c.id,),
    )
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert "sent_overlap" in columns(store.conn, "drafts")
    assert "clicked_at" in columns(store.conn, "research_hits")
    got = {
        r["id"]: (r["closed_via"], r["closed_at"] is not None)
        for r in store.conn.execute("SELECT id, closed_via, closed_at FROM tasks")
    }
    assert got == {
        a.id: ("reply", True),
        b.id: ("bulk", True),
        c.id: ("hand", True),
        d.id: (None, False),
    }
    store.close()


def test_version_7_database_gains_app_state_and_is_not_paused(tmp_path: Path) -> None:
    path = tmp_path / "v7.db"
    store = Store.open(path)
    downgrade_to_v7(store.conn)
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION == 8
    assert "app_state" in table_names(store.conn)
    assert not store.writes_paused()
    store.close()


def test_pause_and_resume_writes(store: Store) -> None:
    assert store.writes_paused_since() is None
    since = store.pause_writes()
    assert store.writes_paused()
    assert store.pause_writes() == since  # pausing again keeps the first time
    assert store.resume_writes()
    assert not store.writes_paused()
    assert not store.resume_writes()


def test_version_6_database_gains_todo_columns(tmp_path: Path) -> None:
    """A Phase 5a database (as on the work machine) gains the To Do columns and table; tasks
    already there are not mirrored (todo_state NULL)."""
    from assistant.db.store import NewTask
    from tests.builders import mail, store_mail

    path = tmp_path / "v6.db"
    store = Store.open(path)
    row = store_mail(store, mail(subject="Keep me", conversation_id="conv-T"))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask("Reply", "", "reply", "", None, None)],
    )
    (task,) = store.tasks_in_conversation("conv-T")
    downgrade_to_v6(store.conn)
    store.close()

    store = Store.open(path)
    assert schema_version(store.conn) == SCHEMA_VERSION
    assert {"todo_list_id", "todo_state", "todo_status", "todo_note"} <= columns(
        store.conn, "tasks"
    )
    assert "todo_lists" in table_names(store.conn)
    migrated = store.get_task(task.id)
    assert migrated is not None and migrated.todo_state is None
    assert [t.id for t in store.todo_to_create()] == [task.id]
    store.close()


def test_one_live_draft_per_conversation_is_enforced(store: Store) -> None:
    from assistant.db.store import NewTask
    from tests.builders import mail, store_mail

    row = store_mail(store, mail(conversation_id="conv-L"))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(t, "", "reply", "", None, None) for t in ("One", "Two")],
    )
    one, two = store.tasks_in_conversation("conv-L")
    store.add_draft(one.id, "a", model="m")
    with pytest.raises(sqlite3.IntegrityError):
        store.add_draft(two.id, "b", model="m")


def test_added_columns_exist(store: Store) -> None:
    cols = columns(store.conn, "messages")
    assert {"message_kind", "resolve_status", "triage_status", "unique_body_text"} <= cols
    row = store.conn.execute(
        "SELECT dflt_value FROM pragma_table_info('messages') WHERE name = 'message_kind'"
    ).fetchone()
    assert row[0] == "'message'"


def test_wal_and_foreign_keys_on(store: Store) -> None:
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO tasks (conversation_id, source_message_id, title, kind, created_at, "
            "updated_at) VALUES ('c', 'missing-message', 't', 'reply', 'now', 'now')"
        )


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    conn = connect(tmp_path / "a.db")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(SchemaVersionError):
        apply_schema(conn)


def test_record_and_read_llm_calls(store: Store) -> None:
    first = store.record_llm_call(
        LLMCallRecord(
            stage="triage",
            model="m.gguf",
            ok=True,
            ref_id="msg-1",
            prompt_tokens=100,
            completion_tokens=20,
            latency_ms=900,
        )
    )
    store.record_llm_call(
        LLMCallRecord(
            stage="triage",
            model="m.gguf",
            ok=False,
            error="invalid output: category: literal_error",
        )
    )
    calls = store.recent_llm_calls()
    assert [c.ok for c in calls] == [False, True]
    assert calls[1].id == first
    assert calls[1].prompt_tokens == 100
    assert calls[1].created_at is not None
    assert calls[0].error is not None


def test_sync_state_upsert(store: Store) -> None:
    assert store.get_sync_state("inbox") is None
    store.set_sync_state(SyncState("inbox", "https://graph.microsoft.com/v1.0/delta-1", "t1"))
    store.set_sync_state(SyncState("inbox", "https://graph.microsoft.com/v1.0/delta-2", "t2"))
    state = store.get_sync_state("inbox")
    assert state == SyncState("inbox", "https://graph.microsoft.com/v1.0/delta-2", "t2")


def test_transaction_rolls_back_on_error(store: Store) -> None:
    with pytest.raises(RuntimeError), store.transaction():
        store.set_sync_state(SyncState("sentitems", "link", "t"))
        raise RuntimeError("crash mid-batch")
    assert store.get_sync_state("sentitems") is None

    with store.transaction():
        store.set_sync_state(SyncState("sentitems", "link", "t"))
    assert store.get_sync_state("sentitems") is not None


def test_upsert_requires_complete_new_message(store: Store) -> None:
    from assistant.mailbox import MailMessage

    with pytest.raises(ValueError, match="incomplete"):
        store.upsert_message(MailMessage(id="m1", subject="x"), folder="inbox", direction="in")


def test_mark_removed_only_in_that_folder(store: Store) -> None:
    from tests.builders import mail, store_mail

    row = store_mail(store, mail())
    assert store.mark_removed("sentitems", [row.id]) == 0
    assert store.mark_removed("inbox", [row.id, "unknown"]) == 1
    assert store.mark_removed("inbox", [row.id]) == 0  # already removed
