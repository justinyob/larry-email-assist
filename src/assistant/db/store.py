"""SQLite store: applies the schema and exposes typed helpers.

One writer, WAL mode, foreign keys on. Connections run in autocommit mode, and multi-statement
writes go through `Store.transaction()`, which takes the write lock up front (BEGIN IMMEDIATE).

Schema changes after version 1 are applied by MIGRATIONS, in order, so a database created by an
earlier build is upgraded in place. A new database gets schema.sql directly.

Message content (subjects, bodies, addresses) is untrusted and is never logged by this module.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any, Literal, Self

from assistant.mailbox import EmailAddress, Folder, MailMessage

SCHEMA_VERSION = 3

# Statements that take a database from version N-1 to N. Version 1 is the Phase 0 schema.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    2: (
        "ALTER TABLE tasks ADD COLUMN question_text TEXT",
        "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)",
    ),
    3: (
        """CREATE TABLE IF NOT EXISTS resolutions (
  id           INTEGER PRIMARY KEY,
  task_id      INTEGER NOT NULL REFERENCES tasks(id),
  message_id   TEXT NOT NULL REFERENCES messages(id),
  verdict      TEXT NOT NULL,
  note         TEXT,
  prompt       TEXT,
  model        TEXT,
  created_at   TEXT NOT NULL,
  reopened_at  TEXT,
  UNIQUE (task_id, message_id)
)""",
        "CREATE INDEX IF NOT EXISTS idx_resolutions_message ON resolutions(message_id)",
    ),
}

Direction = Literal["in", "out"]
TriageStatus = Literal["pending", "done", "skipped", "error"]
ResolveStatus = Literal["pending", "done", "skipped", "error"]
TaskStatus = Literal["open", "drafted", "done", "dismissed"]
ACTIVE_TASK_STATUSES: tuple[TaskStatus, ...] = ("open", "drafted")
Verdict = Literal["yes", "partial", "no"]
DraftStatus = Literal["created", "stale", "sent", "abandoned"]
LIVE_DRAFT_STATUSES: tuple[DraftStatus, ...] = ("created", "stale")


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
    if current == 0:
        body = resources.files("assistant.db").joinpath("schema.sql").read_text(encoding="utf-8")
    else:
        body = (
            ";\n".join(
                stmt
                for version in range(current + 1, SCHEMA_VERSION + 1)
                for stmt in MIGRATIONS[version]
            )
            + ";"
        )
    # executescript() commits any open transaction first, then runs this as one unit.
    try:
        conn.executescript(f"BEGIN;\n{body}\nPRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;")
    except sqlite3.Error:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _addr_json(value: EmailAddress | None) -> str | None:
    return None if value is None else value.model_dump_json()


def _addrs_json(values: list[EmailAddress] | None) -> str | None:
    return None if values is None else json.dumps([v.model_dump() for v in values])


def _addr(raw: str | None) -> EmailAddress | None:
    return None if raw is None else EmailAddress.model_validate_json(raw)


def _addrs(raw: str | None) -> list[EmailAddress]:
    return [] if raw is None else [EmailAddress.model_validate(v) for v in json.loads(raw)]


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
class MessageRow:
    id: str
    internet_message_id: str | None
    conversation_id: str
    folder: Folder
    direction: Direction
    kind: str
    sender: EmailAddress | None
    to: list[EmailAddress]
    cc: list[EmailAddress]
    subject: str | None
    received_at: datetime
    body_text: str | None
    unique_body_text: str | None
    web_link: str | None
    removed: bool
    triage_status: TriageStatus
    triage_category: str | None
    triage_json: str | None
    resolve_status: ResolveStatus | None = None

    @property
    def text_for_model(self) -> str:
        """Unique body when there is one, else the full body."""
        return self.unique_body_text or self.body_text or ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> MessageRow:
        return cls(
            id=row["id"],
            internet_message_id=row["internet_message_id"],
            conversation_id=row["conversation_id"],
            folder=row["folder"],
            direction=row["direction"],
            kind=row["message_kind"],
            sender=_addr(row["sender"]),
            to=_addrs(row["to_json"]),
            cc=_addrs(row["cc_json"]),
            subject=row["subject"],
            received_at=datetime.fromisoformat(row["received_at"]),
            body_text=row["body_text"],
            unique_body_text=row["unique_body_text"],
            web_link=row["web_link"],
            removed=bool(row["removed"]),
            triage_status=row["triage_status"],
            triage_category=row["triage_category"],
            triage_json=row["triage_json"],
            resolve_status=row["resolve_status"],
        )


@dataclass(frozen=True, slots=True)
class NewTask:
    title: str
    detail: str
    kind: str
    requester: str
    due_date: str | None
    question_text: str | None


@dataclass(frozen=True, slots=True)
class TaskRow:
    id: int
    conversation_id: str
    source_message_id: str
    title: str
    detail: str | None
    kind: str
    requester: str | None
    due_date: str | None
    question_text: str | None
    status: TaskStatus
    resolution_note: str | None
    created_at: str
    updated_at: str
    resolved_by_message_id: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> TaskRow:
        return cls(
            id=row["id"],
            conversation_id=row["conversation_id"],
            source_message_id=row["source_message_id"],
            title=row["title"],
            detail=row["detail"],
            kind=row["kind"],
            requester=row["requester"],
            due_date=row["due_date"],
            question_text=row["question_text"],
            status=row["status"],
            resolution_note=row["resolution_note"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            resolved_by_message_id=row["resolved_by_message_id"],
        )


@dataclass(frozen=True, slots=True)
class TaskListItem:
    task: TaskRow
    subject: str | None
    received_at: datetime
    web_link: str | None


@dataclass(frozen=True, slots=True)
class ResolutionRow:
    id: int
    task_id: int
    message_id: str
    verdict: Verdict
    note: str | None
    prompt: str | None
    model: str | None
    created_at: str
    reopened_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ResolutionRow:
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            message_id=row["message_id"],
            verdict=row["verdict"],
            note=row["note"],
            prompt=row["prompt"],
            model=row["model"],
            created_at=row["created_at"],
            reopened_at=row["reopened_at"],
        )


@dataclass(frozen=True, slots=True)
class DraftRow:
    id: int
    task_id: int
    graph_draft_id: str | None
    body_text: str
    status: DraftStatus


ResolutionOutcome = Literal["closed", "noted", "unchanged", "already_judged", "task_inactive"]


def append_note(existing: str | None, line: str) -> str:
    return f"{existing}\n{line}" if existing else line


class TaskNotFound(LookupError):
    pass


class TaskStateError(ValueError):
    """The requested status change is not allowed from the task's current status."""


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

    # -- messages ----------------------------------------------------------------------------

    def known_message_ids(self, ids: Iterable[str]) -> set[str]:
        wanted = list(dict.fromkeys(ids))
        found: set[str] = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT id FROM messages WHERE id IN ({marks})",  # noqa: S608 - placeholders only
                chunk,
            ).fetchall()
            found.update(row["id"] for row in rows)
        return found

    def upsert_message(
        self, msg: MailMessage, *, folder: Folder, direction: Direction
    ) -> Literal["inserted", "updated"]:
        """Insert a new message, or update the reported fields of a known one.

        An update never clears a field (None means "not reported"), never changes direction,
        and never touches triage or resolve state, so replayed and partial delta items are safe.
        A known message that reappears is no longer removed.
        """
        exists = self.conn.execute("SELECT 1 FROM messages WHERE id = ?", (msg.id,)).fetchone()
        content = (
            msg.internet_message_id,
            msg.conversation_id,
            msg.kind,
            _addr_json(msg.sender),
            _addrs_json(msg.to),
            _addrs_json(msg.cc),
            msg.subject,
            None if msg.received_at is None else _iso(msg.received_at),
            msg.body_text,
            msg.unique_body_text,
            msg.web_link,
        )
        if exists:
            self.conn.execute(
                """
                UPDATE messages SET
                  internet_message_id = COALESCE(?, internet_message_id),
                  conversation_id     = COALESCE(?, conversation_id),
                  message_kind        = COALESCE(?, message_kind),
                  sender              = COALESCE(?, sender),
                  to_json             = COALESCE(?, to_json),
                  cc_json             = COALESCE(?, cc_json),
                  subject             = COALESCE(?, subject),
                  received_at         = COALESCE(?, received_at),
                  body_text           = COALESCE(?, body_text),
                  unique_body_text    = COALESCE(?, unique_body_text),
                  web_link            = COALESCE(?, web_link),
                  folder              = ?,
                  removed             = 0
                WHERE id = ?
                """,
                (*content, folder, msg.id),
            )
            return "updated"
        if not msg.is_complete:
            raise ValueError(f"message {msg.id} is new but incomplete; fetch it in full first")
        self.conn.execute(
            """
            INSERT INTO messages (internet_message_id, conversation_id, message_kind, sender,
                                  to_json, cc_json, subject, received_at, body_text,
                                  unique_body_text, web_link, folder, id, direction,
                                  triage_status, resolve_status)
            VALUES (?, ?, COALESCE(?, 'message'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                *content,
                folder,
                msg.id,
                direction,
                "pending" if direction == "in" else "skipped",
                "pending" if direction == "out" else None,  # Phase 2 work queue
            ),
        )
        return "inserted"

    def mark_removed(self, folder: Folder, ids: Sequence[str]) -> int:
        """Flag messages that left `folder`. Rows and their tasks are never deleted."""
        count = 0
        for message_id in ids:
            cur = self.conn.execute(
                "UPDATE messages SET removed = 1 WHERE id = ? AND folder = ? AND removed = 0",
                (message_id, folder),
            )
            count += cur.rowcount
        return count

    def messages_missing_unique_body(self, limit: int = 500) -> list[str]:
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE unique_body_text IS NULL AND removed = 0 "
            "ORDER BY received_at LIMIT ?",
            (limit,),
        ).fetchall()
        return [row["id"] for row in rows]

    def set_unique_body(self, message_id: str, text: str) -> None:
        self.conn.execute(
            "UPDATE messages SET unique_body_text = ? WHERE id = ?", (text, message_id)
        )

    def get_message(self, message_id: str) -> MessageRow | None:
        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return None if row is None else MessageRow.from_row(row)

    def pending_triage(self, limit: int | None = None) -> list[MessageRow]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE triage_status = 'pending' "
            "ORDER BY received_at, id LIMIT ?",
            (-1 if limit is None else limit,),
        ).fetchall()
        return [MessageRow.from_row(row) for row in rows]

    def thread_before(self, message: MessageRow, limit: int = 3) -> list[MessageRow]:
        """Up to `limit` earlier messages in the same conversation, oldest first."""
        rows = self.conn.execute(
            """
            SELECT * FROM messages
            WHERE conversation_id = ? AND id != ? AND received_at <= ?
            ORDER BY received_at DESC, id DESC LIMIT ?
            """,
            (message.conversation_id, message.id, _iso(message.received_at), limit),
        ).fetchall()
        return [MessageRow.from_row(row) for row in reversed(rows)]

    def requeue_errors(self) -> int:
        return self.conn.execute(
            "UPDATE messages SET triage_status = 'pending' WHERE triage_status = 'error'"
        ).rowcount

    def requeue_prefiltered(self, rule: str) -> int:
        """Send messages a prefilter rule skipped back to the triage queue.

        For when a rule turns out to be too broad. Removed messages stay skipped.
        """
        return self.conn.execute(
            """
            UPDATE messages
            SET triage_status = 'pending', triage_category = NULL, triage_json = NULL
            WHERE triage_status = 'skipped' AND removed = 0 AND direction = 'in'
              AND json_extract(triage_json, '$.prefilter') = ?
            """,
            (rule,),
        ).rowcount

    def triage_status_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT triage_status, COUNT(*) AS n FROM messages WHERE direction = 'in' "
            "GROUP BY triage_status"
        ).fetchall()
        return {row["triage_status"]: row["n"] for row in rows}

    def commit_triage(
        self,
        message_id: str,
        *,
        status: TriageStatus,
        category: str | None,
        triage_json: dict[str, Any],
        tasks: Sequence[NewTask] = (),
    ) -> bool:
        """Record a message's triage result and its tasks in one transaction.

        Applies only while the message is still pending, so a message processed twice (two
        runners, or a replay after a crash) never gets duplicate tasks. Returns False if the
        message was no longer pending.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE messages SET triage_status = ?, triage_category = ?, triage_json = ?
                WHERE id = ? AND triage_status = 'pending'
                """,
                (status, category, json.dumps(triage_json, sort_keys=True), message_id),
            )
            if cur.rowcount == 0:
                return False
            if tasks:
                conversation_id = conn.execute(
                    "SELECT conversation_id FROM messages WHERE id = ?", (message_id,)
                ).fetchone()["conversation_id"]
                conn.executemany(
                    """
                    INSERT INTO tasks (conversation_id, source_message_id, title, detail, kind,
                                       requester, due_date, question_text, status, created_at,
                                       updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                    """,
                    [
                        (
                            conversation_id,
                            message_id,
                            t.title,
                            t.detail,
                            t.kind,
                            t.requester,
                            t.due_date,
                            t.question_text,
                            now,
                            now,
                        )
                        for t in tasks
                    ],
                )
                # Sent replies in this thread that were checked before these tasks existed
                # (e.g. this message failed triage and was retried later) go back on the
                # resolve queue. Pairs already judged are never judged again.
                conn.execute(
                    """
                    UPDATE messages SET resolve_status = 'pending'
                    WHERE conversation_id = ? AND direction = 'out' AND folder = 'sentitems'
                      AND resolve_status IN ('done', 'skipped')
                      AND received_at > (SELECT received_at FROM messages WHERE id = ?)
                    """,
                    (conversation_id, message_id),
                )
        return True

    # -- tasks -------------------------------------------------------------------------------

    def tasks_in_conversation(
        self, conversation_id: str, statuses: Sequence[TaskStatus] = ACTIVE_TASK_STATUSES
    ) -> list[TaskRow]:
        marks = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"SELECT * FROM tasks WHERE conversation_id = ? AND status IN ({marks}) "  # noqa: S608
            "ORDER BY id",
            (conversation_id, *statuses),
        ).fetchall()
        return [TaskRow.from_row(row) for row in rows]

    def tasks_for_message(
        self,
        message_id: str,
        statuses: Sequence[TaskStatus] = ("open", "drafted", "done"),
    ) -> list[TaskRow]:
        marks = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"SELECT * FROM tasks WHERE source_message_id = ? AND status IN ({marks}) "  # noqa: S608
            "ORDER BY id",
            (message_id, *statuses),
        ).fetchall()
        return [TaskRow.from_row(row) for row in rows]

    def list_tasks(
        self, statuses: Sequence[TaskStatus] = ACTIVE_TASK_STATUSES
    ) -> list[TaskListItem]:
        marks = ",".join("?" * len(statuses))
        rows = self.conn.execute(
            f"""
            SELECT t.*, m.subject AS m_subject, m.received_at AS m_received_at,
                   m.web_link AS m_web_link
            FROM tasks t JOIN messages m ON m.id = t.source_message_id
            WHERE t.status IN ({marks})
            ORDER BY m.received_at, t.id
            """,  # noqa: S608 - placeholders only
            tuple(statuses),
        ).fetchall()
        return [
            TaskListItem(
                task=TaskRow.from_row(row),
                subject=row["m_subject"],
                received_at=datetime.fromisoformat(row["m_received_at"]),
                web_link=row["m_web_link"],
            )
            for row in rows
        ]

    def get_task(self, task_id: int) -> TaskRow | None:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return None if row is None else TaskRow.from_row(row)

    def close_task(self, task_id: int, status: Literal["done", "dismissed"], note: str) -> TaskRow:
        """Close an open or drafted task by hand. Raises TaskNotFound or TaskStateError."""
        with self.transaction() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            if row["status"] not in ACTIVE_TASK_STATUSES:
                raise TaskStateError(f"task {task_id} is already {row['status']}")
            conn.execute(
                "UPDATE tasks SET status = ?, resolution_note = ?, updated_at = ? WHERE id = ?",
                (status, note, utc_now_iso(), task_id),
            )
        task = self.get_task(task_id)
        assert task is not None  # noqa: S101 - just updated
        return task

    def reopen_task(self, task_id: int) -> tuple[TaskRow, ResolutionRow | None]:
        """Reopen a done or dismissed task. Returns the task and, if a sent reply had closed it
        automatically, that resolution (now marked reopened). Raises TaskNotFound or
        TaskStateError."""
        now = utc_now_iso()
        resolution: ResolutionRow | None = None
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            if row["status"] in ACTIVE_TASK_STATUSES:
                raise TaskStateError(f"task {task_id} is already {row['status']}")
            if row["resolved_by_message_id"] is not None:
                conn.execute(
                    "UPDATE resolutions SET reopened_at = ? WHERE task_id = ? AND message_id = ?",
                    (now, task_id, row["resolved_by_message_id"]),
                )
                found = conn.execute(
                    "SELECT * FROM resolutions WHERE task_id = ? AND message_id = ?",
                    (task_id, row["resolved_by_message_id"]),
                ).fetchone()
                resolution = None if found is None else ResolutionRow.from_row(found)
            conn.execute(
                """
                UPDATE tasks SET status = 'open', resolved_by_message_id = NULL,
                                 resolution_note = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    append_note(row["resolution_note"], f"[{now[:10]}] reopened by hand"),
                    now,
                    task_id,
                ),
            )
        task = self.get_task(task_id)
        assert task is not None  # noqa: S101 - just updated
        return task, resolution

    # -- resolution (Phase 2) ----------------------------------------------------------------

    def pending_resolve(self, limit: int | None = None) -> list[MessageRow]:
        """Outbound messages waiting for the resolver, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE resolve_status = 'pending' "
            "ORDER BY received_at, id LIMIT ?",
            (-1 if limit is None else limit,),
        ).fetchall()
        return [MessageRow.from_row(row) for row in rows]

    def resolve_candidates(self, reply: MessageRow) -> list[TaskRow]:
        """Open or drafted tasks in the reply's conversation whose request arrived before the
        reply was sent, and that this reply has not already been judged against.

        Compares mail times, not `tasks.created_at`: a task is created when the tool processes
        the mail, which for a backfill or a late triage is after the reply went out.
        """
        marks = ",".join("?" * len(ACTIVE_TASK_STATUSES))
        rows = self.conn.execute(
            f"""
            SELECT t.* FROM tasks t JOIN messages s ON s.id = t.source_message_id
            WHERE t.conversation_id = ? AND t.status IN ({marks}) AND s.received_at < ?
              AND NOT EXISTS (
                SELECT 1 FROM resolutions r WHERE r.task_id = t.id AND r.message_id = ?
              )
            ORDER BY t.id
            """,  # noqa: S608 - placeholders only
            (reply.conversation_id, *ACTIVE_TASK_STATUSES, _iso(reply.received_at), reply.id),
        ).fetchall()
        return [TaskRow.from_row(row) for row in rows]

    def live_drafts(self, task_id: int) -> list[DraftRow]:
        marks = ",".join("?" * len(LIVE_DRAFT_STATUSES))
        rows = self.conn.execute(
            f"SELECT id, task_id, graph_draft_id, body_text, status FROM drafts "  # noqa: S608
            f"WHERE task_id = ? AND status IN ({marks}) ORDER BY id",
            (task_id, *LIVE_DRAFT_STATUSES),
        ).fetchall()
        return [
            DraftRow(
                id=r["id"],
                task_id=r["task_id"],
                graph_draft_id=r["graph_draft_id"],
                body_text=r["body_text"],
                status=r["status"],
            )
            for r in rows
        ]

    def add_draft(
        self, task_id: int, body_text: str, *, model: str, graph_draft_id: str | None = None
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO drafts (task_id, graph_draft_id, body_text, model, status, created_at) "
            "VALUES (?, ?, ?, ?, 'created', ?)",
            (task_id, graph_draft_id, body_text, model, utc_now_iso()),
        )
        assert cur.lastrowid is not None  # noqa: S101 - INSERT always sets it
        return cur.lastrowid

    def get_draft_status(self, draft_id: int) -> DraftStatus | None:
        row = self.conn.execute("SELECT status FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        return None if row is None else row["status"]

    def commit_resolution(
        self,
        *,
        task_id: int,
        message_id: str,
        verdict: Verdict,
        note: str,
        prompt: str,
        model: str,
        note_date: str,
        draft_updates: Sequence[tuple[int, DraftStatus]] = (),
    ) -> ResolutionOutcome:
        """Record one verdict and apply it, in one transaction.

        - yes: the task becomes done, with resolved_by_message_id set.
        - partial: the task keeps its status and the note is appended.
        - no: the task is unchanged.
        Draft updates (sent / abandoned) apply only to live drafts; a task left active whose
        draft is gone goes back from drafted to open.

        Guarded twice: a pair already judged is not applied again, and a task that is no longer
        open or drafted (closed by hand meanwhile) keeps its status.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO resolutions (task_id, message_id, verdict, note, prompt,
                                                   model, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, message_id, verdict, note, prompt, model, now),
            )
            if cur.rowcount == 0:
                return "already_judged"
            row = conn.execute(
                "SELECT status, resolution_note FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None or row["status"] not in ACTIVE_TASK_STATUSES:
                return "task_inactive"
            status: TaskStatus = row["status"]
            draft_gone = False
            draft_marks = ",".join("?" * len(LIVE_DRAFT_STATUSES))
            for draft_id, draft_status in draft_updates:
                draft_gone |= (
                    conn.execute(
                        f"UPDATE drafts SET status = ? WHERE id = ? AND task_id = ? "  # noqa: S608
                        f"AND status IN ({draft_marks})",
                        (draft_status, draft_id, task_id, *LIVE_DRAFT_STATUSES),
                    ).rowcount
                    > 0
                )
            outcome: ResolutionOutcome = "unchanged"
            note_text = note.strip() or ("nothing noted" if verdict == "partial" else "")
            resolution_note = row["resolution_note"]
            resolved_by: str | None = None
            if verdict == "yes":
                status, resolved_by, outcome = "done", message_id, "closed"
                line = f"[{note_date}] closed by reply"
                resolution_note = append_note(
                    resolution_note, f"{line}: {note_text}" if note_text else line
                )
            elif verdict == "partial":
                outcome = "noted"
                resolution_note = append_note(
                    resolution_note, f"[{note_date}] partial reply: {note_text}"
                )
            if draft_gone and status == "drafted":
                status = "open"
            if outcome == "unchanged" and status == row["status"]:
                return outcome  # a `no` verdict leaves the task exactly as it was
            conn.execute(
                """
                UPDATE tasks SET status = ?, resolution_note = ?,
                                 resolved_by_message_id = COALESCE(?, resolved_by_message_id),
                                 updated_at = ?
                WHERE id = ?
                """,
                (status, resolution_note, resolved_by, now, task_id),
            )
        return outcome

    def finish_resolve(self, message_id: str, status: ResolveStatus) -> bool:
        """Set a pending outbound message's resolve status. False if it was not pending."""
        return (
            self.conn.execute(
                "UPDATE messages SET resolve_status = ? "
                "WHERE id = ? AND resolve_status = 'pending'",
                (status, message_id),
            ).rowcount
            > 0
        )

    def requeue_resolve_errors(self) -> int:
        return self.conn.execute(
            "UPDATE messages SET resolve_status = 'pending' WHERE resolve_status = 'error'"
        ).rowcount

    def resolve_status_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT resolve_status, COUNT(*) AS n FROM messages WHERE resolve_status IS NOT NULL "
            "GROUP BY resolve_status"
        ).fetchall()
        return {row["resolve_status"]: row["n"] for row in rows}

    def resolutions(self, *, exclude_reopened: bool = False) -> list[ResolutionRow]:
        where = "WHERE reopened_at IS NULL" if exclude_reopened else ""
        rows = self.conn.execute(
            f"SELECT * FROM resolutions {where} ORDER BY id"  # noqa: S608 - fixed text only
        ).fetchall()
        return [ResolutionRow.from_row(row) for row in rows]

    def get_resolution(self, task_id: int, message_id: str) -> ResolutionRow | None:
        row = self.conn.execute(
            "SELECT * FROM resolutions WHERE task_id = ? AND message_id = ?",
            (task_id, message_id),
        ).fetchone()
        return None if row is None else ResolutionRow.from_row(row)
