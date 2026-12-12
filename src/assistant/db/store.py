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
from typing import Any, Literal, NamedTuple, Self

from assistant.mailbox import EmailAddress, Folder, MailMessage

SCHEMA_VERSION = 8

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
    4: (
        "ALTER TABLE tasks ADD COLUMN redraft_requested INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE drafts ADD COLUMN conversation_id TEXT",
        "ALTER TABLE drafts ADD COLUMN reply_to_message_id TEXT",
        "ALTER TABLE drafts ADD COLUMN based_on_message_id TEXT",
        "ALTER TABLE drafts ADD COLUMN quoted_html TEXT",
        "ALTER TABLE drafts ADD COLUMN change_key TEXT",
        "ALTER TABLE drafts ADD COLUMN updated_at TEXT",
        "ALTER TABLE drafts ADD COLUMN prompt TEXT",
        "ALTER TABLE drafts ADD COLUMN user_edited INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE drafts ADD COLUMN note TEXT",
        """CREATE TABLE IF NOT EXISTS draft_tasks (
  draft_id  INTEGER NOT NULL REFERENCES drafts(id),
  task_id   INTEGER NOT NULL REFERENCES tasks(id),
  PRIMARY KEY (draft_id, task_id)
)""",
        "CREATE INDEX IF NOT EXISTS idx_draft_tasks_task ON draft_tasks(task_id)",
        # Drafts from before v4 cover their one task.
        "INSERT OR IGNORE INTO draft_tasks (draft_id, task_id) SELECT id, task_id FROM drafts",
        """UPDATE drafts SET conversation_id =
  (SELECT conversation_id FROM tasks WHERE tasks.id = drafts.task_id)
WHERE conversation_id IS NULL""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_graph_id ON drafts(graph_draft_id) "
        "WHERE graph_draft_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_live_conv ON drafts(conversation_id) "
        "WHERE status IN ('creating', 'created', 'stale')",
    ),
    5: (
        "ALTER TABLE tasks ADD COLUMN research_status TEXT",
        "ALTER TABLE research_hits ADD COLUMN author TEXT",
        "ALTER TABLE research_hits ADD COLUMN hit_date TEXT",
        "ALTER TABLE research_hits ADD COLUMN query_text TEXT",
        "ALTER TABLE research_hits ADD COLUMN body_text TEXT",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_research_hits_source "
        "ON research_hits(task_id, source_type, source_id)",
    ),
    6: (
        "ALTER TABLE tasks ADD COLUMN closed_via TEXT",
        "ALTER TABLE tasks ADD COLUMN closed_at TEXT",
        "ALTER TABLE drafts ADD COLUMN sent_overlap REAL",
        "ALTER TABLE research_hits ADD COLUMN clicked_at TEXT",
        # How existing closed tasks were closed: a reply set resolved_by_message_id; bulk
        # dismissals carry the note `dismiss --before` wrote; the rest were closed by hand.
        """UPDATE tasks SET closed_at = updated_at, closed_via = CASE
  WHEN resolved_by_message_id IS NOT NULL THEN 'reply'
  WHEN status = 'dismissed' AND resolution_note LIKE 'dismissed in bulk%' THEN 'bulk'
  ELSE 'hand' END
WHERE status IN ('done', 'dismissed')""",
    ),
    7: (
        "ALTER TABLE tasks ADD COLUMN todo_list_id TEXT",
        "ALTER TABLE tasks ADD COLUMN todo_state TEXT",
        "ALTER TABLE tasks ADD COLUMN todo_status TEXT",
        "ALTER TABLE tasks ADD COLUMN todo_note TEXT",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_todo ON tasks(todo_task_id) "
        "WHERE todo_task_id IS NOT NULL",
        """CREATE TABLE IF NOT EXISTS todo_lists (
  list_id       TEXT PRIMARY KEY,
  display_name  TEXT NOT NULL,
  delta_link    TEXT,
  synced_at     TEXT
)""",
    ),
    8: (
        """CREATE TABLE IF NOT EXISTS app_state (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL
)""",
    ),
}

Direction = Literal["in", "out"]
TriageStatus = Literal["pending", "done", "skipped", "error"]
ResolveStatus = Literal["pending", "done", "skipped", "error"]
TaskStatus = Literal["open", "drafted", "done", "dismissed"]
ACTIVE_TASK_STATUSES: tuple[TaskStatus, ...] = ("open", "drafted")
Verdict = Literal["yes", "partial", "no"]
DraftStatus = Literal["creating", "created", "stale", "sent", "abandoned", "failed"]
# A live draft still stands for the work owed. `creating` counts: the Outlook draft may exist.
LIVE_DRAFT_STATUSES: tuple[DraftStatus, ...] = ("creating", "created", "stale")
REPLY_TASK_KINDS: tuple[str, ...] = ("reply", "both")
ResearchStatus = Literal["done", "skipped", "error"]
ClosedVia = Literal["reply", "hand", "bulk", "todo"]
TodoState = Literal["creating", "synced", "removed", "failed"]
TODO_COMPLETED = "completed"
TODO_NOT_STARTED = "notStarted"
SourceType = Literal["message", "chat", "file"]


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
    # Deleted or overwritten text is zeroed in the file, not left in free space (retention).
    conn.execute("PRAGMA secure_delete = ON")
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
    closed_via: ClosedVia | None = None
    closed_at: str | None = None
    todo_task_id: str | None = None
    todo_list_id: str | None = None
    todo_state: TodoState | None = None
    todo_status: str | None = None
    todo_note: str | None = None

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_TASK_STATUSES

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
            closed_via=row["closed_via"],
            closed_at=row["closed_at"],
            todo_task_id=row["todo_task_id"],
            todo_list_id=row["todo_list_id"],
            todo_state=row["todo_state"],
            todo_status=row["todo_status"],
            todo_note=row["todo_note"],
        )


@dataclass(frozen=True, slots=True)
class NewResearchHit:
    """A search result to store for a task. Untrusted content."""

    source_type: SourceType
    source_id: str
    title: str
    snippet: str
    author: str
    hit_date: str
    web_url: str
    query_text: str
    body_text: str | None = None


@dataclass(frozen=True, slots=True)
class ResearchHitRow:
    id: int
    task_id: int
    source_type: SourceType
    source_id: str
    title: str
    snippet: str
    author: str
    hit_date: str
    web_url: str
    rank: int
    used: bool
    body_text: str | None
    clicked_at: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ResearchHitRow:
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            source_type=row["source_type"],
            source_id=row["source_id"] or "",
            title=row["title"] or "",
            snippet=row["snippet"] or "",
            author=row["author"] or "",
            hit_date=row["hit_date"] or "",
            web_url=row["web_url"] or "",
            rank=row["rank"] or 0,
            used=bool(row["used"]),
            body_text=row["body_text"],
            clicked_at=row["clicked_at"],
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
    """The part of a draft Phase 2 needs to match it against a sent reply."""

    id: int
    task_id: int
    graph_draft_id: str | None
    body_text: str
    status: DraftStatus


@dataclass(frozen=True, slots=True)
class Draft:
    """A reply draft (Phase 3). `task_ids` are every task it covers, through draft_tasks."""

    id: int
    conversation_id: str | None
    task_ids: tuple[int, ...]
    graph_draft_id: str | None
    body_text: str
    open_questions: list[str]
    model: str
    prompt: str | None
    status: DraftStatus
    reply_to_message_id: str | None
    based_on_message_id: str | None
    quoted_html: str | None
    change_key: str | None
    user_edited: bool
    note: str | None
    created_at: str
    updated_at: str | None
    sent_overlap: float | None = None

    @property
    def is_live(self) -> bool:
        return self.status in LIVE_DRAFT_STATUSES

    @property
    def in_outlook(self) -> bool:
        return self.graph_draft_id is not None

    @classmethod
    def from_row(cls, row: sqlite3.Row, task_ids: Sequence[int]) -> Draft:
        return cls(
            id=row["id"],
            conversation_id=row["conversation_id"],
            task_ids=tuple(task_ids),
            graph_draft_id=row["graph_draft_id"],
            body_text=row["body_text"],
            open_questions=json.loads(row["open_questions"] or "[]"),
            model=row["model"],
            prompt=row["prompt"],
            status=row["status"],
            reply_to_message_id=row["reply_to_message_id"],
            based_on_message_id=row["based_on_message_id"],
            quoted_html=row["quoted_html"],
            change_key=row["change_key"],
            user_edited=bool(row["user_edited"]),
            note=row["note"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            sent_overlap=row["sent_overlap"],
        )


class PurgeCounts(NamedTuple):
    """Rows whose mail text a purge emptied (or would, in a dry run)."""

    messages: int
    drafts: int
    research_hits: int


class DraftUpdate(NamedTuple):
    """What a sent reply does to one live draft: sent or abandoned, and how much of the
    draft's text survived in the reply (0 to 1)."""

    draft_id: int
    status: DraftStatus
    overlap: float


RedraftOutcome = Literal["requested", "refresh_requested"]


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
        """Close an open or drafted task by hand. Raises TaskNotFound or TaskStateError.

        A draft of it that is still local only, and covers no other active task, is abandoned,
        so it never goes to Outlook. A draft already in Outlook stays there (the tool cannot
        delete); it is no longer updated once none of its tasks is active."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            if row["status"] not in ACTIVE_TASK_STATUSES:
                raise TaskStateError(f"task {task_id} is already {row['status']}")
            conn.execute(
                """
                UPDATE tasks SET status = ?, resolution_note = ?, updated_at = ?,
                                 closed_via = 'hand', closed_at = ?
                WHERE id = ?
                """,
                (status, note, now, now, task_id),
            )
            self._drop_local_drafts([task_id], status, now)
        task = self.get_task(task_id)
        assert task is not None  # noqa: S101 - just updated
        return task

    def active_tasks_received_before(
        self, cutoff: datetime, kinds: Sequence[str] | None = None
    ) -> list[int]:
        """Ids of open or drafted tasks whose source message arrived before `cutoff`."""
        kind_filter = ""
        params: list[str] = [_iso(cutoff)]
        if kinds:
            kind_filter = f"AND t.kind IN ({','.join('?' * len(kinds))})"
            params.extend(kinds)
        rows = self.conn.execute(
            f"""
            SELECT t.id FROM tasks t JOIN messages m ON m.id = t.source_message_id
            WHERE t.status IN ({_ACTIVE_SQL}) AND m.received_at < ? {kind_filter}
            ORDER BY t.id
            """,  # noqa: S608 - placeholders and fixed SQL only
            params,
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def close_tasks(
        self,
        task_ids: Sequence[int],
        status: Literal["done", "dismissed"],
        note: str,
        *,
        via: ClosedVia = "bulk",
    ) -> int:
        """Close many tasks in one transaction, like close_task. Ids that are unknown or no
        longer active are skipped. Returns how many were closed.

        `via` is bulk by default: a bulk dismissal is clean-up, not a judgment on each task,
        so the eval leaves it out."""
        if not task_ids:
            return 0
        now = utc_now_iso()
        closed = 0
        with self.transaction() as conn:
            for start in range(0, len(task_ids), 500):
                chunk = list(task_ids[start : start + 500])
                closed += conn.execute(
                    f"""
                    UPDATE tasks SET status = ?, resolution_note = ?, updated_at = ?,
                                     closed_via = ?, closed_at = ?
                    WHERE id IN ({",".join("?" * len(chunk))}) AND status IN ({_ACTIVE_SQL})
                    """,  # noqa: S608 - placeholders and fixed SQL only
                    (status, note, now, via, now, *chunk),
                ).rowcount
                self._drop_local_drafts(chunk, status, now)
        return closed

    def _drop_local_drafts(self, task_ids: Sequence[int], status: str, now: str) -> None:
        """Abandon live, local-only drafts of these tasks that cover no active task any more,
        including drafts queued for Outlook (`creating`, no Outlook id yet), so closing a task
        keeps its draft out of Outlook. Call inside a transaction, after the tasks were closed.

        A `creating` draft whose createReplyAll was cut short by a crash may have left a tagged
        draft in Outlook; it is not adopted after this, and is yours to delete.
        """
        self.conn.execute(
            f"""
            UPDATE drafts SET status = 'abandoned', note = ?, updated_at = ?
            WHERE status IN ({_LIVE_SQL}) AND graph_draft_id IS NULL
              AND id IN (SELECT draft_id FROM draft_tasks
                         WHERE task_id IN ({",".join("?" * len(task_ids))}))
              AND NOT EXISTS (
                SELECT 1 FROM draft_tasks dt JOIN tasks t ON t.id = dt.task_id
                WHERE dt.draft_id = drafts.id AND t.status IN ({_ACTIVE_SQL})
              )
            """,  # noqa: S608 - placeholders and fixed SQL only
            (f"task {status} by hand before the draft reached Outlook", now, *task_ids),
        )

    def reopen_task(
        self, task_id: int, *, how: str = "by hand"
    ) -> tuple[TaskRow, ResolutionRow | None]:
        """Reopen a done or dismissed task. Returns the task and, if a sent reply had closed it
        automatically, that resolution (now marked reopened). Raises TaskNotFound or
        TaskStateError. `how` goes into the note, e.g. "in To Do"."""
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
                                 resolution_note = ?, updated_at = ?,
                                 closed_via = NULL, closed_at = NULL
                WHERE id = ?
                """,
                (
                    append_note(row["resolution_note"], f"[{now[:10]}] reopened {how}"),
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
        """Live drafts covering this task (through draft_tasks)."""
        marks = ",".join("?" * len(LIVE_DRAFT_STATUSES))
        rows = self.conn.execute(
            f"""
            SELECT d.id, dt.task_id, d.graph_draft_id, d.body_text, d.status
            FROM drafts d JOIN draft_tasks dt ON dt.draft_id = d.id
            WHERE dt.task_id = ? AND d.status IN ({marks}) ORDER BY d.id
            """,  # noqa: S608 - placeholders only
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
        """A live draft for one task, without any of the Phase 3 bookkeeping (for tests)."""
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO drafts (task_id, graph_draft_id, body_text, model, status,
                                    created_at, updated_at, conversation_id)
                VALUES (?, ?, ?, ?, 'created', ?, ?,
                        (SELECT conversation_id FROM tasks WHERE id = ?))
                """,
                (task_id, graph_draft_id, body_text, model, now, now, task_id),
            )
            assert cur.lastrowid is not None  # noqa: S101 - INSERT always sets it
            conn.execute(
                "INSERT INTO draft_tasks (draft_id, task_id) VALUES (?, ?)",
                (cur.lastrowid, task_id),
            )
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
        draft_updates: Sequence[DraftUpdate] = (),
    ) -> ResolutionOutcome:
        """Record one verdict and apply it, in one transaction.

        - yes: the task becomes done, with resolved_by_message_id set.
        - partial: the task keeps its status and the note is appended.
        - no: the task is unchanged.
        Draft updates (sent / abandoned) apply only to live drafts, and store how much of the
        draft's text survived in the reply; a task left active whose draft is gone goes back
        from drafted to open.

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
            gone: list[int] = []
            draft_marks = ",".join("?" * len(LIVE_DRAFT_STATUSES))
            for draft_id, draft_status, overlap in draft_updates:
                if draft_status == "abandoned" and self._other_active_tasks(draft_id, task_id):
                    continue  # still the draft for another task in the thread
                changed = conn.execute(
                    f"""
                    UPDATE drafts SET status = ?, sent_overlap = ?, updated_at = ?
                    WHERE id = ? AND status IN ({draft_marks})
                      AND EXISTS (SELECT 1 FROM draft_tasks
                                  WHERE draft_id = drafts.id AND task_id = ?)
                    """,  # noqa: S608 - placeholders only
                    (draft_status, overlap, now, draft_id, *LIVE_DRAFT_STATUSES, task_id),
                ).rowcount
                if changed:
                    gone.append(draft_id)
            if gone:
                self._reopen_undrafted_tasks(gone, now, exclude_task=task_id)
            draft_gone = bool(gone) and not self._has_live_draft(task_id)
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
            closed = verdict == "yes"
            conn.execute(
                """
                UPDATE tasks SET status = ?, resolution_note = ?,
                                 resolved_by_message_id = COALESCE(?, resolved_by_message_id),
                                 updated_at = ?,
                                 closed_via = CASE WHEN ? THEN 'reply' ELSE closed_via END,
                                 closed_at = CASE WHEN ? THEN ? ELSE closed_at END
                WHERE id = ?
                """,
                (status, resolution_note, resolved_by, now, closed, closed, now, task_id),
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

    # -- drafts (Phase 3) --------------------------------------------------------------------
    #
    # One live draft per conversation covers every open reply task in it (draft_tasks). A task
    # is drafted automatically once: a task whose draft you deleted, sent or that failed is
    # drafted again only when `redraft_requested` is set (`assistant redraft`, or
    # `run --retry-errors` for failures). Every write below is guarded on the draft's current
    # status, so a replay after a crash is a no-op.

    def _draft_task_ids(self, draft_id: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT task_id FROM draft_tasks WHERE draft_id = ? ORDER BY task_id", (draft_id,)
        ).fetchall()
        return [r["task_id"] for r in rows]

    def _drafts(self, where: str, params: Sequence[Any] = ()) -> list[Draft]:
        rows = self.conn.execute(
            f"SELECT * FROM drafts WHERE {where} ORDER BY id",  # noqa: S608 - fixed SQL only
            tuple(params),
        ).fetchall()
        return [Draft.from_row(r, self._draft_task_ids(r["id"])) for r in rows]

    def _other_active_tasks(self, draft_id: int, task_id: int) -> bool:
        return (
            self.conn.execute(
                f"""
                SELECT 1 FROM draft_tasks dt JOIN tasks t ON t.id = dt.task_id
                WHERE dt.draft_id = ? AND dt.task_id != ? AND t.status IN ({_ACTIVE_SQL})
                LIMIT 1
                """,  # noqa: S608 - fixed SQL only
                (draft_id, task_id),
            ).fetchone()
            is not None
        )

    def _has_live_draft(self, task_id: int) -> bool:
        return (
            self.conn.execute(
                f"""
                SELECT 1 FROM draft_tasks dt JOIN drafts d ON d.id = dt.draft_id
                WHERE dt.task_id = ? AND d.status IN ({_LIVE_SQL}) LIMIT 1
                """,  # noqa: S608 - fixed SQL only
                (task_id,),
            ).fetchone()
            is not None
        )

    def _reopen_undrafted_tasks(
        self, draft_ids: Sequence[int], now: str, *, exclude_task: int | None = None
    ) -> None:
        """Tasks these drafts covered that are `drafted` with no live draft left go back to
        open. Call inside a transaction, after the drafts' status changed."""
        marks = ",".join("?" * len(draft_ids))
        self.conn.execute(
            f"""
            UPDATE tasks SET status = 'open', updated_at = ?
            WHERE status = 'drafted' AND id != ?
              AND id IN (SELECT task_id FROM draft_tasks WHERE draft_id IN ({marks}))
              AND NOT EXISTS (
                SELECT 1 FROM draft_tasks dt JOIN drafts d ON d.id = dt.draft_id
                WHERE dt.task_id = tasks.id AND d.status IN ({_LIVE_SQL})
              )
            """,  # noqa: S608 - placeholders and fixed SQL only
            (now, -1 if exclude_task is None else exclude_task, *draft_ids),
        )

    # reads

    def owns_draft(self, graph_draft_id: str) -> bool:
        """Whether this tool created the Outlook draft. The Graph allow-list asks before PATCH."""
        return (
            self.conn.execute(
                "SELECT 1 FROM drafts WHERE graph_draft_id = ?", (graph_draft_id,)
            ).fetchone()
            is not None
        )

    def known_graph_draft_ids(self, ids: Iterable[str]) -> set[str]:
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return set()
        marks = ",".join("?" * len(wanted))
        rows = self.conn.execute(
            f"SELECT graph_draft_id FROM drafts WHERE graph_draft_id IN ({marks})",  # noqa: S608
            wanted,
        ).fetchall()
        return {r["graph_draft_id"] for r in rows}

    def get_draft(self, draft_id: int) -> Draft | None:
        found = self._drafts("id = ?", (draft_id,))
        return found[0] if found else None

    def live_draft_for_conversation(self, conversation_id: str) -> Draft | None:
        found = self._drafts(f"conversation_id = ? AND status IN ({_LIVE_SQL})", (conversation_id,))
        return found[0] if found else None

    def latest_drafts_by_task(self) -> dict[int, Draft]:
        """Each task's most recent draft, for `assistant tasks`."""
        rows = self.conn.execute(
            "SELECT task_id, MAX(draft_id) AS draft_id FROM draft_tasks GROUP BY task_id"
        ).fetchall()
        drafts: dict[int, Draft] = {}
        by_id: dict[int, Draft | None] = {}
        for row in rows:
            draft_id = row["draft_id"]
            if draft_id not in by_id:
                by_id[draft_id] = self.get_draft(draft_id)
            draft = by_id[draft_id]
            if draft is not None:
                drafts[row["task_id"]] = draft
        return drafts

    def draftable_tasks(self, conversation_id: str) -> list[TaskRow]:
        """Open reply tasks in the conversation that no live draft covers and that may be
        drafted (never drafted, or a redraft was asked for)."""
        rows = self.conn.execute(
            f"SELECT t.* FROM tasks t WHERE t.conversation_id = ? AND {_DRAFTABLE_SQL} "  # noqa: S608
            "ORDER BY t.id",
            (conversation_id,),
        ).fetchall()
        return [TaskRow.from_row(row) for row in rows]

    def blocked_by_edited_draft(self) -> dict[int, int]:
        """Draftable tasks that wait on a draft you edited: task id -> that draft's id.

        A thread has one live draft, and a draft you edited is never updated, so a new reply
        task in its thread gets no draft until you send or delete the edited one.
        """
        rows = self.conn.execute(
            f"""
            SELECT t.id AS task_id, d.id AS draft_id
            FROM tasks t JOIN drafts d ON d.conversation_id = t.conversation_id
            WHERE {_DRAFTABLE_SQL} AND d.status IN ({_LIVE_SQL}) AND d.user_edited = 1
            """  # noqa: S608 - fixed SQL only
        ).fetchall()
        return {r["task_id"]: r["draft_id"] for r in rows}

    def draft_queue(self) -> list[str]:
        """Conversations with draftable tasks and no live draft, oldest request first."""
        rows = self.conn.execute(
            f"""
            SELECT t.conversation_id, MIN(m.received_at) AS first_request
            FROM tasks t JOIN messages m ON m.id = t.source_message_id
            WHERE {_DRAFTABLE_SQL}
              AND NOT EXISTS (
                SELECT 1 FROM drafts d
                WHERE d.conversation_id = t.conversation_id AND d.status IN ({_LIVE_SQL})
              )
            GROUP BY t.conversation_id ORDER BY first_request, t.conversation_id
            """  # noqa: S608 - fixed SQL only
        ).fetchall()
        return [r["conversation_id"] for r in rows]

    def drafts_to_refresh(self) -> list[Draft]:
        """Live drafts whose text is out of date: a newer inbound message in the thread (triaged,
        not a meeting message) while it still covers an active task, or an open reply task in
        the thread it does not cover yet. Drafts you edited, or whose last refresh failed, wait
        for you (`redraft`, `run --retry-errors`)."""
        due: list[Draft] = []
        for draft in self._drafts(
            "status IN ('created', 'stale') AND user_edited = 0 AND note IS NULL "
            "AND conversation_id IS NOT NULL"
        ):
            assert draft.conversation_id is not None  # noqa: S101 - filtered above
            active = any(
                (t := self.get_task(tid)) is not None and t.status in ACTIVE_TASK_STATUSES
                for tid in draft.task_ids
            )
            if (active and self._has_newer_inbound(draft)) or self.draftable_tasks(
                draft.conversation_id
            ):
                due.append(draft)
        return due

    def _has_newer_inbound(self, draft: Draft) -> bool:
        if draft.based_on_message_id is None:
            return True  # never based on anything, or a redraft was asked for
        return (
            self.conn.execute(
                f"""
                SELECT 1 FROM messages m JOIN messages b ON b.id = ?
                WHERE m.conversation_id = ? AND m.direction = 'in'
                  AND m.triage_status != 'pending' AND m.message_kind NOT IN ({_MEETING_SQL})
                  AND (m.received_at > b.received_at
                       OR (m.received_at = b.received_at AND m.id > b.id))
                LIMIT 1
                """,  # noqa: S608 - fixed SQL only
                (draft.based_on_message_id, draft.conversation_id),
            ).fetchone()
            is not None
        )

    def drafts_to_push(self) -> list[Draft]:
        """Live drafts that still need an Outlook write: `creating` (resume), or local only."""
        return self._drafts(
            f"status IN ({_LIVE_SQL}) AND note IS NULL AND user_edited = 0 "
            "AND conversation_id IS NOT NULL "
            "AND (status = 'creating' OR graph_draft_id IS NULL)"
        )

    def drafts_for_rating(self) -> list[Draft]:
        return self._drafts("status != 'failed' AND body_text != ''")

    def newest_inbound(self, conversation_id: str) -> MessageRow | None:
        """The newest inbound message a draft should account for: triaged, not a meeting
        message."""
        row = self.conn.execute(
            f"""
            SELECT * FROM messages
            WHERE conversation_id = ? AND direction = 'in' AND triage_status != 'pending'
              AND message_kind NOT IN ({_MEETING_SQL})
            ORDER BY received_at DESC, id DESC LIMIT 1
            """,  # noqa: S608 - fixed SQL only
            (conversation_id,),
        ).fetchone()
        return None if row is None else MessageRow.from_row(row)

    def reply_target(self, conversation_id: str) -> MessageRow | None:
        """The message a new draft replies to: the latest inbound message in the conversation,
        preferring mail that is still in the mailbox and is not a meeting message."""
        row = self.conn.execute(
            f"""
            SELECT * FROM messages WHERE conversation_id = ? AND direction = 'in'
            ORDER BY removed, message_kind IN ({_MEETING_SQL}), received_at DESC, id DESC
            LIMIT 1
            """,  # noqa: S608 - fixed SQL only
            (conversation_id,),
        ).fetchone()
        return None if row is None else MessageRow.from_row(row)

    def conversation_tail(self, conversation_id: str, limit: int = 3) -> list[MessageRow]:
        """The last `limit` messages of a conversation, oldest first: inbound mail and your
        replies (their Sent Items copies, not copies delivered to your Inbox)."""
        rows = self.conn.execute(
            """
            SELECT * FROM messages
            WHERE conversation_id = ? AND (direction = 'in' OR folder = 'sentitems')
            ORDER BY received_at DESC, id DESC LIMIT ?
            """,
            (conversation_id, limit),
        ).fetchall()
        return [MessageRow.from_row(row) for row in reversed(rows)]

    def style_examples(self, limit: int, *, min_chars: int = 40) -> list[str]:
        """Text of your most recent replies in Sent Items, newest first, as style examples.

        Replies only (the thread has an earlier inbound message), no meeting responses, nothing
        shorter than `min_chars`, and never a draft this tool wrote, so drafts don't learn from
        drafts.
        """
        if limit <= 0:
            return []
        rows = self.conn.execute(
            f"""
            SELECT COALESCE(NULLIF(m.unique_body_text, ''), m.body_text, '') AS text
            FROM messages m
            WHERE m.direction = 'out' AND m.folder = 'sentitems'
              AND m.message_kind NOT IN ({_MEETING_SQL})
              AND EXISTS (
                SELECT 1 FROM messages i WHERE i.conversation_id = m.conversation_id
                  AND i.direction = 'in' AND i.received_at < m.received_at
              )
              AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.graph_draft_id = m.id)
              AND LENGTH(TRIM(COALESCE(NULLIF(m.unique_body_text, ''), m.body_text, ''))) >= ?
            ORDER BY m.received_at DESC, m.id DESC LIMIT ?
            """,  # noqa: S608 - fixed SQL only
            (min_chars, limit),
        ).fetchall()
        return [r["text"].strip() for r in rows]

    # writes

    def create_draft(
        self,
        *,
        conversation_id: str,
        task_ids: Sequence[int],
        body_text: str,
        open_questions: Sequence[str],
        model: str,
        prompt: str,
        reply_to_message_id: str,
        based_on_message_id: str | None,
        status: Literal["creating", "created"],
    ) -> int | None:
        """Store a new draft covering the tasks, which become drafted, in one transaction.

        Status `creating` means it goes to Outlook next; `created` means local only. Applies
        only to tasks that are still draftable, and only if the conversation has no live
        draft; returns None (nothing written) otherwise.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            if conn.execute(
                f"SELECT 1 FROM drafts WHERE conversation_id = ? AND status IN ({_LIVE_SQL})",  # noqa: S608
                (conversation_id,),
            ).fetchone():
                return None
            ok = [
                tid
                for tid in task_ids
                if conn.execute(
                    f"SELECT 1 FROM tasks t WHERE t.id = ? AND {_DRAFTABLE_SQL}",  # noqa: S608
                    (tid,),
                ).fetchone()
            ]
            if not ok:
                return None
            cur = conn.execute(
                """
                INSERT INTO drafts (task_id, body_text, open_questions, model, prompt, status,
                                    created_at, updated_at, conversation_id,
                                    reply_to_message_id, based_on_message_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ok[0],
                    body_text,
                    json.dumps(list(open_questions)),
                    model,
                    prompt,
                    status,
                    now,
                    now,
                    conversation_id,
                    reply_to_message_id,
                    based_on_message_id,
                ),
            )
            draft_id = cur.lastrowid
            assert draft_id is not None  # noqa: S101 - INSERT always sets it
            self._cover(draft_id, ok, now)
        return draft_id

    def _cover(self, draft_id: int, task_ids: Sequence[int], now: str) -> None:
        """Link active tasks to a live draft; they become drafted. Inside a transaction."""
        for tid in task_ids:
            cur = self.conn.execute(
                f"""
                UPDATE tasks SET status = 'drafted', redraft_requested = 0, updated_at = ?
                WHERE id = ? AND status IN ({_ACTIVE_SQL})
                """,  # noqa: S608 - fixed SQL only
                (now, tid),
            )
            if cur.rowcount:
                self.conn.execute(
                    "INSERT OR IGNORE INTO draft_tasks (draft_id, task_id) VALUES (?, ?)",
                    (draft_id, tid),
                )

    def create_failed_draft(
        self,
        *,
        conversation_id: str,
        task_ids: Sequence[int],
        note: str,
        model: str = "unknown",
        prompt: str | None = None,
    ) -> int:
        """Record that drafting these tasks failed. They stay open and are not drafted again
        until `run --retry-errors` re-queues them, so a bad thread costs no repeated calls."""
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO drafts (task_id, body_text, model, prompt, status, created_at,
                                    updated_at, conversation_id, note)
                VALUES (?, '', ?, ?, 'failed', ?, ?, ?, ?)
                """,
                (task_ids[0], model, prompt, now, now, conversation_id, note),
            )
            draft_id = cur.lastrowid
            assert draft_id is not None  # noqa: S101 - INSERT always sets it
            for tid in task_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO draft_tasks (draft_id, task_id) VALUES (?, ?)",
                    (draft_id, tid),
                )
                conn.execute(
                    "UPDATE tasks SET redraft_requested = 0 WHERE id = ?",
                    (tid,),
                )
        return draft_id

    def begin_push(self, draft_id: int) -> bool:
        """A local draft is about to be written to Outlook: `creating` from here on."""
        return (
            self.conn.execute(
                """
                UPDATE drafts SET status = 'creating', updated_at = ?
                WHERE id = ? AND status IN ('created', 'stale') AND graph_draft_id IS NULL
                  AND user_edited = 0
                """,
                (utc_now_iso(), draft_id),
            ).rowcount
            > 0
        )

    def record_graph_draft(
        self, draft_id: int, *, graph_draft_id: str, quoted_html: str, change_key: str | None
    ) -> bool:
        """Store the Outlook draft's id and quote as soon as createReplyAll (or adoption)
        returns, before anything else can fail."""
        return (
            self.conn.execute(
                """
                UPDATE drafts SET graph_draft_id = ?, quoted_html = ?, change_key = ?,
                                  updated_at = ?
                WHERE id = ? AND status = 'creating' AND graph_draft_id IS NULL
                """,
                (graph_draft_id, quoted_html, change_key, utc_now_iso(), draft_id),
            ).rowcount
            > 0
        )

    def finish_push(self, draft_id: int, change_key: str | None) -> bool:
        return (
            self.conn.execute(
                """
                UPDATE drafts SET status = 'created', change_key = ?, note = NULL, updated_at = ?
                WHERE id = ? AND status = 'creating' AND graph_draft_id IS NOT NULL
                """,
                (change_key, utc_now_iso(), draft_id),
            ).rowcount
            > 0
        )

    def _end_draft(self, draft_id: int, status: DraftStatus, note: str) -> bool:
        now = utc_now_iso()
        with self.transaction() as conn:
            changed = conn.execute(
                f"""
                UPDATE drafts SET status = ?, note = ?, updated_at = ?
                WHERE id = ? AND status IN ({_LIVE_SQL})
                """,  # noqa: S608 - fixed SQL only
                (status, note, now, draft_id),
            ).rowcount
            if changed:
                self._reopen_undrafted_tasks([draft_id], now)
        return changed > 0

    def fail_draft(self, draft_id: int, note: str) -> bool:
        """An Outlook write failed for good. Its tasks go back to open."""
        return self._end_draft(draft_id, "failed", note)

    def abandon_draft(self, draft_id: int, note: str) -> bool:
        """You deleted the draft in Outlook. Its tasks go back to open and are not drafted
        again unless you ask (`assistant redraft`)."""
        return self._end_draft(draft_id, "abandoned", note)

    def mark_stale(self, draft_id: int) -> bool:
        return (
            self.conn.execute(
                "UPDATE drafts SET status = 'stale', updated_at = ? "
                "WHERE id = ? AND status = 'created'",
                (utc_now_iso(), draft_id),
            ).rowcount
            > 0
        )

    def flag_edited(self, draft_id: int) -> bool:
        """You changed the draft in Outlook: it is never updated again. A pending redraft
        request for its tasks lapses, since it could not be applied."""
        now = utc_now_iso()
        with self.transaction() as conn:
            changed = conn.execute(
                """
                UPDATE drafts SET status = 'stale', user_edited = 1, updated_at = ?
                WHERE id = ? AND status IN ('created', 'stale')
                """,
                (now, draft_id),
            ).rowcount
            if changed:
                conn.execute(
                    "UPDATE tasks SET redraft_requested = 0 "
                    "WHERE id IN (SELECT task_id FROM draft_tasks WHERE draft_id = ?)",
                    (draft_id,),
                )
        return changed > 0

    def save_draft_text(
        self,
        draft_id: int,
        *,
        body_text: str,
        open_questions: Sequence[str],
        model: str,
        prompt: str,
    ) -> bool:
        """New text for a live draft, saved before it is written to Outlook. The draft stays
        stale until `commit_refresh`."""
        return (
            self.conn.execute(
                """
                UPDATE drafts SET body_text = ?, open_questions = ?, model = ?, prompt = ?,
                                  status = 'stale', updated_at = ?
                WHERE id = ? AND status IN ('created', 'stale') AND user_edited = 0
                """,
                (
                    body_text,
                    json.dumps(list(open_questions)),
                    model,
                    prompt,
                    utc_now_iso(),
                    draft_id,
                ),
            ).rowcount
            > 0
        )

    def commit_refresh(
        self,
        draft_id: int,
        *,
        based_on_message_id: str | None,
        task_ids: Sequence[int],
        change_key: str | None = None,
    ) -> bool:
        """The refreshed text is in place (in Outlook, or local only): the draft is current
        again and covers `task_ids`."""
        now = utc_now_iso()
        with self.transaction() as conn:
            changed = conn.execute(
                """
                UPDATE drafts SET status = 'created', based_on_message_id = ?,
                                  change_key = COALESCE(?, change_key), note = NULL,
                                  updated_at = ?
                WHERE id = ? AND status = 'stale' AND user_edited = 0
                """,
                (based_on_message_id, change_key, now, draft_id),
            ).rowcount
            if changed:
                self._cover(draft_id, task_ids, now)
        return changed > 0

    def refresh_failed(self, draft_id: int, note: str) -> bool:
        """The model or Outlook failed on a refresh. The draft keeps its last text and waits
        for `run --retry-errors`."""
        return (
            self.conn.execute(
                """
                UPDATE drafts SET status = 'stale', note = ?, updated_at = ?
                WHERE id = ? AND status IN ('created', 'stale')
                """,
                (note, utc_now_iso(), draft_id),
            ).rowcount
            > 0
        )

    def requeue_draft_errors(self) -> int:
        """`run --retry-errors`: retry failed refreshes, resume failed Outlook writes, and
        re-queue tasks whose drafting failed. Returns how many drafts or tasks were re-queued."""
        now = utc_now_iso()
        count = 0
        with self.transaction() as conn:
            count += conn.execute(
                """
                UPDATE drafts SET note = NULL, updated_at = ?
                WHERE status IN ('created', 'stale') AND user_edited = 0 AND note IS NOT NULL
                """,
                (now,),
            ).rowcount
            latest = "d.id = (SELECT MAX(x.draft_id) FROM draft_tasks x WHERE x.task_id = t.id)"
            # A draft that exists in Outlook but whose body PATCH failed: resume it.
            resumable = conn.execute(
                f"""
                SELECT d.id, d.conversation_id FROM drafts d
                WHERE d.status = 'failed' AND d.graph_draft_id IS NOT NULL
                  AND EXISTS (
                    SELECT 1 FROM draft_tasks dt JOIN tasks t ON t.id = dt.task_id
                    WHERE dt.draft_id = d.id AND t.status = 'open' AND {latest}
                  )
                ORDER BY d.id
                """  # noqa: S608 - fixed SQL only
            ).fetchall()
            for row in resumable:
                if conn.execute(
                    f"SELECT 1 FROM drafts WHERE conversation_id = ? AND status IN ({_LIVE_SQL})",  # noqa: S608
                    (row["conversation_id"],),
                ).fetchone():
                    continue
                conn.execute(
                    "UPDATE drafts SET status = 'creating', note = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (now, row["id"]),
                )
                self._cover(row["id"], self._draft_task_ids(row["id"]), now)
                count += 1
            # Drafting failed before anything reached Outlook: draft the tasks again.
            count += conn.execute(
                f"""
                UPDATE tasks SET redraft_requested = 1, updated_at = ?
                WHERE redraft_requested = 0 AND status = 'open'
                  AND kind IN ({_REPLY_KINDS_SQL})
                  AND EXISTS (
                    SELECT 1 FROM draft_tasks dt JOIN drafts d ON d.id = dt.draft_id
                    WHERE dt.task_id = tasks.id AND d.status = 'failed'
                      AND d.graph_draft_id IS NULL
                      AND d.id = (SELECT MAX(x.draft_id) FROM draft_tasks x
                                  WHERE x.task_id = tasks.id)
                  )
                """,  # noqa: S608 - fixed SQL only
                (now,),
            ).rowcount
        return count

    def request_redraft(self, task_id: int) -> tuple[TaskRow, Draft | None]:
        """`assistant redraft`: ask for a new draft for an open reply task.

        Without a live draft, the task is drafted on the next run. With one, that draft is
        refreshed in place on the next run, unless you edited it in Outlook (it is never
        overwritten) or deleted it (then a new one is created). Returns the task and its live
        draft, if any. Raises TaskNotFound or TaskStateError.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            if row["status"] not in ACTIVE_TASK_STATUSES:
                raise TaskStateError(f"task {task_id} is {row['status']}")
            if row["kind"] not in REPLY_TASK_KINDS:
                raise TaskStateError(
                    f"task {task_id} is an action task; only reply tasks get drafts"
                )
            conn.execute(
                "UPDATE tasks SET redraft_requested = 1, updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            live = conn.execute(
                f"SELECT id FROM drafts WHERE conversation_id = ? AND status IN ({_LIVE_SQL})",  # noqa: S608
                (row["conversation_id"],),
            ).fetchone()
            if live is not None:
                conn.execute(
                    """
                    UPDATE drafts SET based_on_message_id = NULL, user_edited = 0, note = NULL,
                      status = CASE WHEN status = 'creating' THEN status ELSE 'stale' END,
                      updated_at = ?
                    WHERE id = ?
                    """,
                    (now, live["id"]),
                )
        task = self.get_task(task_id)
        assert task is not None  # noqa: S101 - just read
        return task, None if live is None else self.get_draft(live["id"])

    # -- research (Phase 4) ------------------------------------------------------------------
    #
    # A draftable reply task is researched once: research_status goes from NULL to done,
    # skipped or error in the same transaction that stores its hits, so a replay is a no-op.
    # `run --retry-errors` puts error back to NULL.

    def research_queue(self) -> list[TaskRow]:
        """Draftable reply tasks not researched yet, oldest first."""
        rows = self.conn.execute(
            f"SELECT t.* FROM tasks t WHERE {_DRAFTABLE_SQL} AND t.research_status IS NULL "  # noqa: S608
            "ORDER BY t.id"
        ).fetchall()
        return [TaskRow.from_row(row) for row in rows]

    def research_pending(self, conversation_id: str) -> bool:
        """Whether a draftable task in the conversation still waits for research."""
        return (
            self.conn.execute(
                f"SELECT 1 FROM tasks t WHERE t.conversation_id = ? AND {_DRAFTABLE_SQL} "  # noqa: S608
                "AND t.research_status IS NULL LIMIT 1",
                (conversation_id,),
            ).fetchone()
            is not None
        )

    def research_status(self, task_id: int) -> ResearchStatus | None:
        row = self.conn.execute(
            "SELECT research_status FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return None if row is None else row["research_status"]

    def conversation_message_ids(self, conversation_id: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT id FROM messages WHERE conversation_id = ?", (conversation_id,)
        ).fetchall()
        return {r["id"] for r in rows}

    def commit_research(
        self, task_id: int, status: ResearchStatus, hits: Sequence[NewResearchHit] = ()
    ) -> bool:
        """Store a task's hits (ranked in the order given) and its research status, in one
        transaction. False, and nothing written, if the task was researched already."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT research_status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None or row["research_status"] is not None:
                return False
            conn.execute("DELETE FROM research_hits WHERE task_id = ?", (task_id,))
            for rank, hit in enumerate(hits, start=1):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO research_hits
                      (task_id, source_type, source_id, title, snippet, web_url, rank, used,
                       author, hit_date, query_text, body_text)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        hit.source_type,
                        hit.source_id,
                        hit.title,
                        hit.snippet,
                        hit.web_url,
                        rank,
                        hit.author,
                        hit.hit_date,
                        hit.query_text,
                        hit.body_text,
                    ),
                )
            conn.execute(
                "UPDATE tasks SET research_status = ?, updated_at = ? WHERE id = ?",
                (status, utc_now_iso(), task_id),
            )
        return True

    def requeue_research_errors(self) -> int:
        return self.conn.execute(
            "UPDATE tasks SET research_status = NULL WHERE research_status = 'error'"
        ).rowcount

    def research_hits(self, task_ids: Sequence[int]) -> list[ResearchHitRow]:
        """The hits of these tasks, by task then rank."""
        if not task_ids:
            return []
        marks = ",".join("?" * len(task_ids))
        rows = self.conn.execute(
            f"SELECT * FROM research_hits WHERE task_id IN ({marks}) ORDER BY task_id, rank, id",  # noqa: S608
            tuple(task_ids),
        ).fetchall()
        return [ResearchHitRow.from_row(r) for r in rows]

    def research_eval_conversations(self) -> dict[str, list[int]]:
        """Conversations with reply tasks that have research hits, whatever the tasks' status
        now: conversation id -> those task ids. For `eval research`."""
        rows = self.conn.execute(
            f"""
            SELECT t.conversation_id, t.id FROM tasks t
            WHERE t.kind IN ({_REPLY_KINDS_SQL})
              AND EXISTS (SELECT 1 FROM research_hits h WHERE h.task_id = t.id)
            ORDER BY t.conversation_id, t.id
            """  # noqa: S608 - fixed SQL only
        ).fetchall()
        found: dict[str, list[int]] = {}
        for row in rows:
            found.setdefault(row["conversation_id"], []).append(row["id"])
        return found

    def mark_hits_used(self, hit_ids: Sequence[int]) -> int:
        if not hit_ids:
            return 0
        marks = ",".join("?" * len(hit_ids))
        return self.conn.execute(
            f"UPDATE research_hits SET used = 1 WHERE id IN ({marks})",  # noqa: S608
            tuple(hit_ids),
        ).rowcount

    # -- retention ----------------------------------------------------------------------------
    #
    # Mail text older than the retention period is emptied (''), not set to NULL: a NULL
    # unique_body_text makes sync fetch the body again. Rows, subjects and the task list stay.

    def purge_mail_text(
        self, cutoff: str, keep_message_ids: Iterable[str], *, dry_run: bool = False
    ) -> PurgeCounts:
        """Empty mail text older than `cutoff` (UTC ISO), except messages in `keep_message_ids`
        and every message of a thread with an active task or a live draft. One transaction."""
        with self.transaction() as conn:
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_keep (id TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM purge_keep")
            conn.executemany(
                "INSERT OR IGNORE INTO purge_keep (id) VALUES (?)",
                ((i,) for i in keep_message_ids),
            )
            messages_where = f"""
                received_at < :cutoff
                AND (COALESCE(body_text, '') != '' OR COALESCE(unique_body_text, '') != '')
                AND id NOT IN (SELECT id FROM purge_keep)
                AND (conversation_id IS NULL OR conversation_id NOT IN (
                    SELECT conversation_id FROM tasks
                    WHERE status IN ({_ACTIVE_SQL}) AND conversation_id IS NOT NULL
                    UNION
                    SELECT conversation_id FROM drafts
                    WHERE status IN ({_LIVE_SQL}) AND conversation_id IS NOT NULL))
            """  # noqa: S608 - fixed SQL
            drafts_where = f"""
                status NOT IN ({_LIVE_SQL})
                AND COALESCE(updated_at, created_at) < :cutoff
                AND (body_text != '' OR COALESCE(quoted_html, '') != '')
            """
            hits_where = f"""
                task_id IN (SELECT id FROM tasks WHERE status NOT IN ({_ACTIVE_SQL})
                            AND COALESCE(closed_at, updated_at) < :cutoff)
                AND (COALESCE(snippet, '') != '' OR COALESCE(body_text, '') != ''
                     OR COALESCE(query_text, '') != '')
            """  # noqa: S608 - fixed SQL
            args = {"cutoff": cutoff}
            # Fixed SQL only: the WHERE clauses above are constants; values are bound.
            targets = (
                ("messages", messages_where, "body_text = '', unique_body_text = ''"),
                ("drafts", drafts_where, "body_text = '', quoted_html = NULL"),
                (
                    "research_hits",
                    hits_where,
                    "snippet = NULL, body_text = NULL, query_text = NULL",
                ),
            )
            found = []
            for table, where, clear in targets:
                count_sql = f"SELECT COUNT(*) FROM {table} WHERE {where}"  # noqa: S608
                found.append(int(conn.execute(count_sql, args).fetchone()[0]))
                if not dry_run:
                    update_sql = f"UPDATE {table} SET {clear} WHERE {where}"  # noqa: S608
                    conn.execute(update_sql, args)
            counts = PurgeCounts(*found)
            conn.execute("DELETE FROM purge_keep")
        if not dry_run:
            # Old copies of the changed pages live in the write-ahead log until a checkpoint;
            # TRUNCATE writes them back (zeroed by secure_delete) and empties the log file.
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return counts

    def app_value(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_app_value(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, utc_now_iso()),
        )

    # -- kill switch (Phase 5c) --------------------------------------------------------------
    #
    # `assistant pause` stops every Microsoft 365 write (drafts into Outlook, To Do) at once:
    # the runner checks this at the start of each cycle, and the Graph client before each write.
    # Sync, triage, check-off and local drafts go on; their writes wait for `assistant resume`.

    def pause_writes(self) -> str:
        """Pause writes. Returns when they were paused (unchanged if already paused)."""
        now = utc_now_iso()
        self.conn.execute(
            "INSERT OR IGNORE INTO app_state (key, value, updated_at) "
            "VALUES ('writes_paused', ?, ?)",
            (now, now),
        )
        since = self.writes_paused_since()
        assert since is not None  # noqa: S101 - just written
        return since

    def resume_writes(self) -> bool:
        """Resume writes. False if they were not paused."""
        return bool(self.conn.execute("DELETE FROM app_state WHERE key = 'writes_paused'").rowcount)

    def writes_paused_since(self) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM app_state WHERE key = 'writes_paused'"
        ).fetchone()
        return None if row is None else str(row["value"])

    def writes_paused(self) -> bool:
        return self.writes_paused_since() is not None

    # -- To Do mirror (Phase 5b) -------------------------------------------------------------
    #
    # Each active task gets one To Do task in the list named by ASSISTANT_TODO_LIST. The state
    # is per task: creating is written before the POST, so a crash leaves a marker the next
    # pull resolves (the To Do task carries externalId assistant-task-<id>). todo_status is the
    # To Do status last pushed or seen, so a change made in To Do is told apart from our own.

    def set_todo_list(self, list_id: str, display_name: str) -> None:
        self.conn.execute(
            "INSERT INTO todo_lists (list_id, display_name) VALUES (?, ?) "
            "ON CONFLICT(list_id) DO UPDATE SET display_name = excluded.display_name",
            (list_id, display_name),
        )

    def todo_delta_link(self, list_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT delta_link FROM todo_lists WHERE list_id = ?", (list_id,)
        ).fetchone()
        return None if row is None else row["delta_link"]

    def set_todo_delta_link(self, list_id: str, delta_link: str | None) -> None:
        self.conn.execute(
            "UPDATE todo_lists SET delta_link = ?, synced_at = ? WHERE list_id = ?",
            (delta_link, utc_now_iso(), list_id),
        )

    def todo_lists(self) -> list[tuple[str, str, str | None]]:
        """(list id, name, last sync) of every list used so far."""
        rows = self.conn.execute(
            "SELECT list_id, display_name, synced_at FROM todo_lists ORDER BY synced_at"
        ).fetchall()
        return [(r["list_id"], r["display_name"], r["synced_at"]) for r in rows]

    def owns_todo(self, list_id: str, todo_task_id: str | None = None) -> bool:
        """The Graph allow-list asks this before a To Do write: the list must be the one this
        tool syncs, and a PATCH must target a task it created there."""
        if (
            self.conn.execute("SELECT 1 FROM todo_lists WHERE list_id = ?", (list_id,)).fetchone()
            is None
        ):
            return False
        if todo_task_id is None:
            return True
        return (
            self.conn.execute(
                "SELECT 1 FROM tasks WHERE todo_task_id = ? AND todo_list_id = ?",
                (todo_task_id, list_id),
            ).fetchone()
            is not None
        )

    def task_by_todo_id(self, todo_task_id: str) -> TaskRow | None:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE todo_task_id = ?", (todo_task_id,)
        ).fetchone()
        return None if row is None else TaskRow.from_row(row)

    def todo_to_create(self) -> list[TaskRow]:
        """Active tasks with no To Do task yet, or whose create may not have happened."""
        rows = self.conn.execute(
            f"SELECT * FROM tasks WHERE status IN ({_ACTIVE_SQL}) "  # noqa: S608
            "AND (todo_state IS NULL OR todo_state = 'creating') ORDER BY id"
        ).fetchall()
        return [TaskRow.from_row(r) for r in rows]

    def todo_to_update(self) -> list[TaskRow]:
        """Mirrored tasks whose To Do status no longer matches: closed here but not completed
        there, or active here but completed there."""
        rows = self.conn.execute(
            f"""
            SELECT * FROM tasks WHERE todo_state = 'synced' AND (
              (status IN ({_ACTIVE_SQL}) AND todo_status = '{TODO_COMPLETED}')
              OR (status NOT IN ({_ACTIVE_SQL}) AND COALESCE(todo_status, '') != '{TODO_COMPLETED}')
            ) ORDER BY id
            """  # noqa: S608 - fixed constants only
        ).fetchall()
        return [TaskRow.from_row(r) for r in rows]

    def begin_todo_create(self, task_id: int, list_id: str) -> bool:
        """Mark a task `creating` before its POST. False if it is no longer due one."""
        return bool(
            self.conn.execute(
                "UPDATE tasks SET todo_state = 'creating', todo_list_id = ?, todo_note = NULL "
                "WHERE id = ? AND (todo_state IS NULL OR todo_state = 'creating')",
                (list_id, task_id),
            ).rowcount
        )

    def record_todo_task(self, task_id: int, list_id: str, todo_task_id: str, status: str) -> bool:
        """The To Do task exists (just created, or found again after a crash)."""
        return bool(
            self.conn.execute(
                "UPDATE tasks SET todo_state = 'synced', todo_list_id = ?, todo_task_id = ?, "
                "todo_status = ?, todo_note = NULL "
                "WHERE id = ? AND (todo_state IS NULL OR todo_state = 'creating')",
                (list_id, todo_task_id, status, task_id),
            ).rowcount
        )

    def todo_failed(self, task_id: int, note: str) -> None:
        self.conn.execute(
            "UPDATE tasks SET todo_state = 'failed', todo_note = ? WHERE id = ?",
            (note, task_id),
        )

    def todo_removed(self, task_id: int) -> None:
        """Deleted or moved in To Do: left alone here, and never recreated."""
        self.conn.execute(
            "UPDATE tasks SET todo_state = 'removed', todo_note = NULL WHERE id = ?", (task_id,)
        )

    def set_todo_status(self, task_id: int, status: str) -> None:
        self.conn.execute(
            "UPDATE tasks SET todo_status = ?, todo_note = NULL WHERE id = ?", (status, task_id)
        )

    def complete_from_todo(self, task_id: int, status: str) -> bool:
        """You completed the task in To Do: close it here as done, in one transaction with the
        status seen. Its local-only draft is dropped, as with `done`. False if it was not
        active."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status, resolution_note FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None or row["status"] not in ACTIVE_TASK_STATUSES:
                conn.execute("UPDATE tasks SET todo_status = ? WHERE id = ?", (status, task_id))
                return False
            conn.execute(
                """
                UPDATE tasks SET status = 'done', closed_via = 'todo', closed_at = ?,
                                 updated_at = ?, todo_status = ?, resolution_note = ?
                WHERE id = ?
                """,
                (
                    now,
                    now,
                    status,
                    append_note(row["resolution_note"], f"[{now[:10]}] completed in To Do"),
                    task_id,
                ),
            )
            self._drop_local_drafts([task_id], "done", now)
        return True

    def requeue_todo_errors(self) -> int:
        """`run --retry-errors`: failed To Do writes are tried again."""
        return (
            self.conn.execute(
                "UPDATE tasks SET todo_state = NULL WHERE todo_state = 'failed' "
                "AND todo_task_id IS NULL"
            ).rowcount
            + self.conn.execute(
                "UPDATE tasks SET todo_state = 'synced' WHERE todo_state = 'failed' "
                "AND todo_task_id IS NOT NULL"
            ).rowcount
        )

    # -- review page and evaluation (Phase 5a) -----------------------------------------------

    def live_draft_by_graph_id(self, graph_draft_id: str) -> Draft | None:
        """A live draft of ours with this Outlook id. A sent message keeps its draft's
        immutable id, so this finds the draft a sent reply came from."""
        found = self._drafts(f"graph_draft_id = ? AND status IN ({_LIVE_SQL})", (graph_draft_id,))
        return found[0] if found else None

    def mark_draft_sent(self, draft_id: int, overlap: float) -> bool:
        """Mark a live draft sent, with how much of its text survived. For a draft sent after
        its tasks were closed by hand, which check-off never judges. Tasks it covered that
        are left drafted with no live draft go back to open. False if it was not live."""
        now = utc_now_iso()
        with self.transaction() as conn:
            changed = conn.execute(
                f"UPDATE drafts SET status = 'sent', sent_overlap = ?, updated_at = ? "  # noqa: S608
                f"WHERE id = ? AND status IN ({_LIVE_SQL})",
                (overlap, now, draft_id),
            ).rowcount
            if changed:
                self._reopen_undrafted_tasks([draft_id], now)
        return bool(changed)

    def latest_draft_for_task(self, task_id: int) -> Draft | None:
        row = self.conn.execute(
            "SELECT MAX(draft_id) AS draft_id FROM draft_tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None or row["draft_id"] is None:
            return None
        return self.get_draft(row["draft_id"])

    def record_hit_click(self, task_id: int, hit_id: int) -> str | None:
        """Record a click on a research source from the task page (first click wins) and
        return its stored link, or None if the hit is not this task's."""
        row = self.conn.execute(
            "SELECT web_url FROM research_hits WHERE id = ? AND task_id = ?", (hit_id, task_id)
        ).fetchone()
        if row is None:
            return None
        self.conn.execute(
            "UPDATE research_hits SET clicked_at = ? WHERE id = ? AND clicked_at IS NULL",
            (utc_now_iso(), hit_id),
        )
        return row["web_url"] or ""

    def all_sync_states(self) -> list[SyncState]:
        rows = self.conn.execute("SELECT * FROM sync_state ORDER BY folder").fetchall()
        return [SyncState(r["folder"], r["delta_link"], r["last_sync_at"]) for r in rows]

    def count_by(self, table: str, column: str) -> dict[str, int]:
        """Row counts per value of one status-like column ('none' for NULL). Only the fixed
        pairs in _COUNTABLE are accepted, so the SQL is always constant text."""
        if (table, column) not in _COUNTABLE:
            raise ValueError(f"not a countable column: {table}.{column}")
        rows = self.conn.execute(
            f"SELECT COALESCE({column}, 'none') AS v, COUNT(*) AS n "  # noqa: S608
            f"FROM {table} GROUP BY v"
        ).fetchall()
        return {r["v"]: r["n"] for r in rows}

    def llm_errors_since(self, since: str) -> list[tuple[str, str, int]]:
        """(stage, error, count) of failed model calls since `since`. Errors are the client's
        own text: error types and field locations, never model output or mail."""
        rows = self.conn.execute(
            "SELECT stage, error, COUNT(*) AS n FROM llm_calls "
            "WHERE ok = 0 AND created_at >= ? GROUP BY stage, error ORDER BY n DESC, stage",
            (since,),
        ).fetchall()
        return [(r["stage"], r["error"] or "", r["n"]) for r in rows]

    def llm_calls_since(self, since: str) -> list[LLMCallRecord]:
        rows = self.conn.execute(
            "SELECT * FROM llm_calls WHERE created_at >= ? ORDER BY id", (since,)
        ).fetchall()
        return [
            LLMCallRecord(
                stage=r["stage"],
                model=r["model"],
                ok=bool(r["ok"]),
                ref_id=r["ref_id"],
                prompt_tokens=r["prompt_tokens"],
                completion_tokens=r["completion_tokens"],
                latency_ms=r["latency_ms"],
                error=r["error"],
                created_at=r["created_at"],
                id=r["id"],
            )
            for r in rows
        ]

    def ended_drafts(self) -> list[EndedDraft]:
        """Drafts a sent reply ended, with how much of their text survived."""
        rows = self.conn.execute(
            "SELECT id, status, sent_overlap, model, prompt, "
            "COALESCE(updated_at, created_at) AS ended_at FROM drafts "
            "WHERE sent_overlap IS NOT NULL AND status IN ('sent', 'abandoned') ORDER BY id"
        ).fetchall()
        return [
            EndedDraft(
                r["id"],
                r["status"],
                float(r["sent_overlap"]),
                r["model"],
                r["prompt"],
                r["ended_at"],
            )
            for r in rows
        ]

    def task_outcomes(self) -> list[TaskOutcome]:
        """Every task with when it was created and how it closed, and the extraction model and
        prompt that made it (read from the tool's own record in triage_json)."""
        rows = self.conn.execute(
            """
            SELECT t.id, t.status, t.closed_via, t.closed_at, t.created_at,
                   CASE WHEN json_valid(m.triage_json)
                        THEN json_extract(m.triage_json, '$.extract.model') END AS model,
                   CASE WHEN json_valid(m.triage_json)
                        THEN json_extract(m.triage_json, '$.extract.prompt') END AS prompt
            FROM tasks t JOIN messages m ON m.id = t.source_message_id
            ORDER BY t.id
            """
        ).fetchall()
        return [
            TaskOutcome(
                r["id"],
                r["status"],
                r["closed_via"],
                r["closed_at"],
                r["created_at"],
                r["model"],
                r["prompt"],
            )
            for r in rows
        ]

    def reopened_resolutions(self) -> list[tuple[str, str | None, str | None]]:
        """(reopened_at, model, prompt) for each automatic closure you reopened."""
        rows = self.conn.execute(
            "SELECT reopened_at, model, prompt FROM resolutions WHERE reopened_at IS NOT NULL "
            "ORDER BY reopened_at"
        ).fetchall()
        return [(r["reopened_at"], r["model"], r["prompt"]) for r in rows]

    def own_addresses(self) -> set[str]:
        """Sender addresses of your own sent mail, lower case: who you are in this mailbox."""
        rows = self.conn.execute(
            "SELECT DISTINCT sender FROM messages WHERE direction = 'out' AND sender IS NOT NULL"
        ).fetchall()
        found: set[str] = set()
        for r in rows:
            addr = _addr(r["sender"])
            if addr is not None and addr.address:
                found.add(addr.address.lower())
        return found

    def hit_click_counts(self) -> tuple[int, int, int]:
        """(hits, hits cited by a draft, hits clicked on the review page)."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(used), 0) AS used, "
            "COUNT(clicked_at) AS clicked FROM research_hits"
        ).fetchone()
        return int(row["n"]), int(row["used"]), int(row["clicked"])


@dataclass(frozen=True, slots=True)
class EndedDraft:
    id: int
    status: DraftStatus
    overlap: float
    model: str
    prompt: str | None
    ended_at: str


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    id: int
    status: TaskStatus
    closed_via: ClosedVia | None
    closed_at: str | None
    created_at: str
    model: str | None  # extraction model and prompt, from triage_json
    prompt: str | None


# Columns count_by() may group on: fixed names, so its SQL is constant text.
_COUNTABLE = frozenset(
    {
        ("messages", "triage_status"),
        ("messages", "resolve_status"),
        ("tasks", "status"),
        ("tasks", "research_status"),
        ("drafts", "status"),
        ("tasks", "todo_state"),
    }
)


def _sql_list(values: Iterable[str]) -> str:
    """A SQL list literal from fixed, trusted constants (never user or mail data)."""
    return ", ".join(f"'{v}'" for v in values)


_LIVE_SQL = _sql_list(LIVE_DRAFT_STATUSES)
_ACTIVE_SQL = _sql_list(ACTIVE_TASK_STATUSES)
_REPLY_KINDS_SQL = _sql_list(REPLY_TASK_KINDS)
_MEETING_SQL = _sql_list(("meeting_request", "meeting_response", "meeting_cancel"))
# Open reply tasks no live draft covers, never drafted or with a redraft asked for. Uses alias t.
_DRAFTABLE_SQL = f"""(
  t.status = 'open' AND t.kind IN ({_REPLY_KINDS_SQL})
  AND NOT EXISTS (
    SELECT 1 FROM draft_tasks dl JOIN drafts dd ON dd.id = dl.draft_id
    WHERE dl.task_id = t.id AND dd.status IN ({_LIVE_SQL})
  )
  AND (t.redraft_requested = 1
       OR NOT EXISTS (SELECT 1 FROM draft_tasks da WHERE da.task_id = t.id))
)"""  # noqa: S608 - fixed constants only
