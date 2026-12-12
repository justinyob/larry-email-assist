"""Retention: mail text older than ASSISTANT_RETENTION_DAYS (default 90) is purged.

Decided 2026-12-12 (docs/PLAN.md, Open decisions). Once a day the runner empties, for anything
older than the cutoff:

- message bodies (the row, subject, sender, dates and triage result stay),
- the text and Outlook quote of drafts that have ended (sent, abandoned, failed),
- research snippets, texts and planner queries of tasks closed before the cutoff.

Kept: every message in the eval set (triage labels; both messages of a check-off label), so
`eval run` measures the same cases, and every message of a thread with an active task or a live
draft. Only the local copy is purged; the mail stays in Outlook. Deleted text is zeroed in the
database file (SQLite secure_delete) and the write-ahead log is emptied after each purge.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from assistant.db.store import PurgeCounts, Store
from assistant.evals.label import (
    labels_path,
    load_labels,
    load_resolve_labels,
    resolve_labels_path,
)

log = logging.getLogger(__name__)

LAST_PURGE_KEY = "last_purge"
PURGE_EVERY = timedelta(days=1)
MIN_RETENTION_DAYS = 14


class EvalSetUnreadable(Exception):
    """The label files could not be read, so the purge cannot tell what to keep."""


def eval_message_ids(evalset_dir: Path) -> set[str]:
    """Messages the eval set reads back from the database."""
    try:
        triage = load_labels(labels_path(evalset_dir))
        resolve = load_resolve_labels(resolve_labels_path(evalset_dir))
    except (OSError, ValueError) as exc:
        raise EvalSetUnreadable(type(exc).__name__) from exc
    ids = {label.message_id for label in triage.values()}
    for label in resolve.values():
        ids.add(label.message_id)
        if label.request_message_id:
            ids.add(label.request_message_id)
    return ids


def cutoff(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).astimezone(UTC).isoformat(timespec="seconds")


def purge(
    store: Store, evalset_dir: Path, days: int, now: datetime, *, dry_run: bool = False
) -> PurgeCounts:
    if days <= 0:
        return PurgeCounts(0, 0, 0)
    return store.purge_mail_text(cutoff(now, days), eval_message_ids(evalset_dir), dry_run=dry_run)


@dataclass(frozen=True, slots=True)
class LastPurge:
    at: str
    counts: PurgeCounts

    def to_json(self) -> str:
        return json.dumps({"at": self.at, "counts": self.counts._asdict()})

    @classmethod
    def from_json(cls, raw: str | None) -> LastPurge | None:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return cls(at=str(data["at"]), counts=PurgeCounts(**data["counts"]))
        except (ValueError, KeyError, TypeError):
            return None


def last_purge(store: Store) -> LastPurge | None:
    return LastPurge.from_json(store.app_value(LAST_PURGE_KEY))


class Retention:
    """The runner's daily purge. Local only: runs whether or not writes are paused."""

    def __init__(
        self,
        store: Store,
        evalset_dir: Path,
        days: int,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._evalset_dir = evalset_dir
        self._days = days
        self._clock = clock

    def maybe_run(self) -> PurgeCounts | None:
        """Purge if retention is on and the last purge was a day ago or more. Returns the
        counts, or None if it did not run."""
        if self._days <= 0:
            return None
        now = self._clock()
        last = last_purge(self._store)
        if last is not None and now - datetime.fromisoformat(last.at) < PURGE_EVERY:
            return None
        try:
            counts = purge(self._store, self._evalset_dir, self._days, now)
        except EvalSetUnreadable as exc:
            log.warning("purge skipped: eval set unreadable (%s)", exc)
            return None
        self._store.set_app_value(
            LAST_PURGE_KEY, LastPurge(now.isoformat(timespec="seconds"), counts).to_json()
        )
        log.info(
            "purged mail text older than %d days: %d message(s), %d draft(s), %d research hit(s)",
            self._days,
            *counts,
        )
        return counts
