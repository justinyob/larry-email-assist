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

TABLES = {"sync_state", "messages", "tasks", "drafts", "research_hits", "llm_calls"}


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
