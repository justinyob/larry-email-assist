"""Sync stage: delta rounds from a MailSource into the `messages` table.

Resumable by construction:
- Each page is written in its own transaction, as idempotent upserts.
- The round's `@odata.deltaLink` is stored in the same transaction as its last page, so a crash
  mid-round restarts from the previous link and replays pages harmlessly.
- An expired link (`DeltaReset`) clears the stored state and runs a fresh first sync over the
  backfill window; rows already stored are updated in place, never duplicated.
- Unknown messages received before the backfill cutoff are ignored. Delta reports read/unread
  changes even for messages outside the initial filter, and those must not be triaged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime

from assistant.db.store import Direction, Store, SyncState, utc_now_iso
from assistant.mailbox import FOLDERS, DeltaReset, Folder, MailMessage, MailSource
from assistant.pipeline.prefilter import Owner, is_from_owner

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FolderSyncResult:
    folder: Folder
    pages: int = 0
    inserted: int = 0
    updated: int = 0
    removed: int = 0
    ignored_old: int = 0
    reset: bool = False


def _direction(folder: Folder, msg: MailMessage, owner: Owner) -> Direction:
    return "out" if folder == "sentitems" or is_from_owner(msg.sender, owner) else "in"


def _run_round(
    store: Store,
    source: MailSource,
    folder: Folder,
    owner: Owner,
    delta_link: str | None,
    since: datetime,
) -> FolderSyncResult:
    result = FolderSyncResult(folder)
    for page in source.delta_pages(folder, delta_link, since):
        known = store.known_message_ids(m.id for m in page.messages)
        ready: list[MailMessage] = []
        ignored = 0
        for msg in page.messages:
            if msg.id not in known:
                if not msg.is_complete:
                    full = source.fetch_message(msg.id)
                    if full is None:
                        continue
                    msg = full
                assert msg.received_at is not None  # noqa: S101 - is_complete
                if msg.received_at < since:
                    ignored += 1
                    continue
            ready.append(msg)

        inserted = updated = 0
        with store.transaction():
            for msg in ready:
                outcome = store.upsert_message(
                    msg, folder=folder, direction=_direction(folder, msg, owner)
                )
                if outcome == "inserted":
                    inserted += 1
                else:
                    updated += 1
            removed = store.mark_removed(folder, page.removed_ids)
            if page.delta_link:
                store.set_sync_state(SyncState(folder, page.delta_link, utc_now_iso()))
        result = replace(
            result,
            pages=result.pages + 1,
            inserted=result.inserted + inserted,
            updated=result.updated + updated,
            removed=result.removed + removed,
            ignored_old=result.ignored_old + ignored,
        )
        log.info(
            "sync %s page %d: %d new, %d updated, %d removed",
            folder,
            result.pages,
            inserted,
            updated,
            removed,
        )
    return result


def sync_folder(
    store: Store, source: MailSource, folder: Folder, owner: Owner, *, since: datetime
) -> FolderSyncResult:
    """One delta round for `folder`: incremental from the stored link, or a first sync."""
    state = store.get_sync_state(folder)
    link = state.delta_link if state else None
    try:
        return _run_round(store, source, folder, owner, link, since)
    except DeltaReset:
        if link is None:
            raise
        log.warning("sync %s: stored delta state expired; running a full resync", folder)
        store.set_sync_state(SyncState(folder, None, state.last_sync_at if state else None))
        return replace(_run_round(store, source, folder, owner, None, since), reset=True)


def fill_unique_bodies(store: Store, source: MailSource, *, limit: int = 500) -> int:
    """Fetch unique bodies the delta response left out. Returns how many were filled."""
    filled = 0
    for message_id in store.messages_missing_unique_body(limit):
        text = source.fetch_unique_body(message_id)
        # A message that no longer exists gets "", so it is not fetched again; the model then
        # sees the full body instead.
        store.set_unique_body(message_id, text or "")
        filled += 1
    return filled


def sync_all(
    store: Store, source: MailSource, owner: Owner, *, since: datetime
) -> list[FolderSyncResult]:
    results = [sync_folder(store, source, folder, owner, since=since) for folder in FOLDERS]
    fill_unique_bodies(store, source)
    return results
