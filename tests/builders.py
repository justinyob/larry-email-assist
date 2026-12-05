"""Builders for synthetic messages stored directly in SQLite (no Graph)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from assistant.db.store import Direction, MessageRow, Store
from assistant.mailbox import EmailAddress, Folder, MailMessage, MessageKind

ME = EmailAddress(name="Jordan Sample", address="jordan.sample@example.com")
ALEX = EmailAddress(name="Alex Doe", address="alex.doe@example.com")
SAM = EmailAddress(name="Sam Rivera", address="sam.rivera@example.org")
PAT = EmailAddress(name="Pat Okafor", address="pat.okafor@example.net")
TEAM = EmailAddress(name="Platform Team", address="platform-team@example.com")
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)

_counter = 0


def mail(
    *,
    subject: str = "Hello",
    body: str = "Synthetic body.",
    sender: EmailAddress = ALEX,
    to: list[EmailAddress] | None = None,
    cc: list[EmailAddress] | None = None,
    conversation_id: str = "conv-1",
    hours_ago: float = 1,
    kind: MessageKind = "message",
    message_id: str | None = None,
) -> MailMessage:
    global _counter
    _counter += 1
    return MailMessage(
        id=message_id or f"msg-{_counter:04d}",
        internet_message_id=f"<{_counter}@mail.example.com>",
        conversation_id=conversation_id,
        kind=kind,
        sender=sender,
        to=[ME] if to is None else to,
        cc=cc or [],
        subject=subject,
        received_at=NOW - timedelta(hours=hours_ago),
        body_text=body,
        unique_body_text=body,
        web_link=f"https://outlook.office365.com/owa/?ItemID=msg-{_counter:04d}",
    )


def store_mail(
    store: Store, msg: MailMessage, *, folder: Folder = "inbox", direction: Direction = "in"
) -> MessageRow:
    store.upsert_message(msg, folder=folder, direction=direction)
    row = store.get_message(msg.id)
    assert row is not None
    return row
