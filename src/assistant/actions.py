"""Task actions shared by the CLI and the review page: done, dismiss, reopen, redraft.

Both front ends call these, so a task closed on the page is recorded exactly as one closed with
`assistant done`: closed by hand, its local draft dropped, and a reopen of an automatic closure
logged for the resolve eval. Each raises TaskNotFound or TaskStateError like the Store methods.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from assistant.db.store import Draft, Store, TaskRow, Verdict
from assistant.evals.label import append_resolve_label, resolve_label_for, resolve_labels_path

CloseStatus = Literal["done", "dismissed"]
ReopenVerdict = Literal["partial", "no"]

CLOSE_NOTES: dict[CloseStatus, str] = {
    "done": "closed by hand",
    "dismissed": "dismissed by hand",
}


def close(store: Store, task_id: int, status: CloseStatus) -> TaskRow:
    """Mark one task done or dismissed by hand. A dismissal by hand counts for the eval as a
    task that should not have been made (bulk dismissals do not)."""
    return store.close_task(task_id, status, CLOSE_NOTES[status])


@dataclass(frozen=True, slots=True)
class Reopened:
    task: TaskRow
    was: Verdict | None  # the resolver's verdict, if a sent reply had closed it
    logged: ReopenVerdict | None  # the verdict logged for the resolve eval


def reopen(store: Store, evalset_dir: Path, task_id: int, verdict: ReopenVerdict) -> Reopened:
    """Reopen a done or dismissed task. If a sent reply closed it automatically, the case goes
    to the resolve eval set with your verdict (partial: something still owed; no: it did not
    address the task)."""
    task, resolution = store.reopen_task(task_id)
    if resolution is None:
        return Reopened(task, None, None)
    append_resolve_label(
        resolve_labels_path(evalset_dir),
        resolve_label_for(
            task,
            resolution.message_id,
            verdict,
            shown_prediction=resolution.verdict,
            source="reopen",
        ),
    )
    return Reopened(task, resolution.verdict, verdict)


def redraft(store: Store, task_id: int) -> tuple[TaskRow, Draft | None]:
    """Ask for a new draft on the next run. Returns the task and its live draft, if any (that
    one is refreshed in place instead, unless you edited it in Outlook)."""
    return store.request_redraft(task_id)
