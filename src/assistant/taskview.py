"""Small text views of tasks and drafts shared by `assistant tasks` and the review page."""

from __future__ import annotations

from datetime import datetime

from assistant.db.store import Draft


def age(received_at: datetime, now: datetime) -> str:
    """How long ago, as 45m, 5h or 3d."""
    minutes = max(0, int((now - received_at).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 48 * 60:
        return f"{minutes // 60}h"
    return f"{minutes // (60 * 24)}d"


def draft_state(draft: Draft, task_id: int) -> str:
    """One line on a task's latest draft, for `assistant tasks` and the review page."""
    questions = len(draft.open_questions)
    asks = f"; {questions} open question(s)" if questions else ""
    if draft.status == "failed":
        return f"#{draft.id} failed ({draft.note or 'unknown error'})"
    if draft.status == "sent":
        return f"#{draft.id} sent"
    if draft.status == "abandoned":
        if draft.note == "deleted in Outlook":
            return f"#{draft.id} deleted in Outlook; `assistant redraft {task_id}` for a new one"
        return f"#{draft.id} not used"
    if draft.user_edited:
        return f"#{draft.id} in Outlook, edited by you (no longer updated){asks}"
    if draft.note:
        return f"#{draft.id} not refreshed ({draft.note}){asks}"
    if draft.status == "creating":
        return f"#{draft.id} being written to Outlook{asks}"
    where = "in Outlook" if draft.in_outlook else "local only"
    stale = ", refresh pending" if draft.status == "stale" else ""
    return f"#{draft.id} {where}{stale}{asks}"
