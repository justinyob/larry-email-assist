"""SQLite store: applies the schema and exposes typed helpers.

One writer, WAL mode, foreign keys on. Connections run in autocommit mode, and multi-statement
writes go through `Store.transaction()`, which takes the write lock up front (BEGIN IMMEDIATE).

Phase 0 only needs helpers for `llm_calls` and `sync_state`; message and task helpers are added
in the phases that use them.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Literal, Self

SCHEMA_VERSION = 1

Folder = Literal["inbox", "sentitems"]


class SchemaVersionError(Exception):
    """The database was written by a newer version of this tool."""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open a connection with the pragmas every connection needs."""
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def apply_schema(conn: sqlite3.Connection) -> None:
    """Create all tables if needed. Idempotent; refuses a database from a newer schema."""
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Database schema is version {current}; this build understands up to "
            f"{SCHEMA_VERSION}. Upgrade the tool."
        )
    if current == SCHEMA_VERSION:
        return
    sql = resources.files("assistant.db").joinpath("schema.sql").read_text(encoding="utf-8")
    # executescript() commits any open transaction first, then runs this as one unit.
    conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")


@dataclass(frozen=True, slots=True)
class LLMCallRecord:
    stage: str
    model: str
    ok: bool
    ref_id: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_ms: int | None = None
    error: str | None = None
    created_at: str | None = None  # filled in on insert when None
    id: int | None = None


@dataclass(frozen=True, slots=True)
class SyncState:
    folder: Folder
    delta_link: str | None
    last_sync_at: str | None


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    @classmethod
    def open(cls, db_path: Path | str) -> Self:
        conn = connect(db_path)
        apply_schema(conn)
        return cls(conn)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run several writes atomically. Nested use is not supported."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # -- llm_calls ---------------------------------------------------------------------------

    def record_llm_call(self, rec: LLMCallRecord) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO llm_calls (stage, ref_id, model, prompt_tokens, completion_tokens,
                                   latency_ms, ok, error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.stage,
                rec.ref_id,
                rec.model,
                rec.prompt_tokens,
                rec.completion_tokens,
                rec.latency_ms,
                int(rec.ok),
                rec.error,
                rec.created_at or utc_now_iso(),
            ),
        )
        assert cur.lastrowid is not None  # noqa: S101 - INSERT always sets it
        return cur.lastrowid

    def recent_llm_calls(self, limit: int = 50) -> list[LLMCallRecord]:
        rows = self.conn.execute(
            "SELECT * FROM llm_calls ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            LLMCallRecord(
                id=row["id"],
                stage=row["stage"],
                ref_id=row["ref_id"],
                model=row["model"],
                prompt_tokens=row["prompt_tokens"],
                completion_tokens=row["completion_tokens"],
                latency_ms=row["latency_ms"],
                ok=bool(row["ok"]),
                error=row["error"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # -- sync_state --------------------------------------------------------------------------

    def get_sync_state(self, folder: Folder) -> SyncState | None:
        row = self.conn.execute(
            "SELECT folder, delta_link, last_sync_at FROM sync_state WHERE folder = ?",
            (folder,),
        ).fetchone()
        if row is None:
            return None
        return SyncState(
            folder=row["folder"], delta_link=row["delta_link"], last_sync_at=row["last_sync_at"]
        )

    def set_sync_state(self, state: SyncState) -> None:
        self.conn.execute(
            """
            INSERT INTO sync_state (folder, delta_link, last_sync_at) VALUES (?, ?, ?)
            ON CONFLICT(folder) DO UPDATE SET
              delta_link = excluded.delta_link,
              last_sync_at = excluded.last_sync_at
            """,
            (state.folder, state.delta_link, state.last_sync_at),
        )
