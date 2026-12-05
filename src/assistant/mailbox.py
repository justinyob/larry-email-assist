"""Backend-neutral mail types and the `MailSource` interface.

The Graph backend (`graph/mail.py`) implements `MailSource`. Keeping the pipeline on this
interface means an Outlook COM backend could replace Graph for mail (docs/PLAN.md, fallback).

Everything a `MailMessage` carries is untrusted content except `id`.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

Folder = Literal["inbox", "sentitems"]
FOLDERS: tuple[Folder, ...] = ("inbox", "sentitems")

MessageKind = Literal["message", "meeting_request", "meeting_response", "meeting_cancel", "other"]
MEETING_KINDS: frozenset[str] = frozenset({"meeting_request", "meeting_response", "meeting_cancel"})


class EmailAddress(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = ""
    address: str = ""

    def display(self) -> str:
        if self.name and self.address:
            return f"{self.name} <{self.address}>"
        return self.name or self.address or "(unknown)"


class MailMessage(BaseModel):
    """One message as the source reports it.

    Delta responses for changed items carry "at least the updated properties", so every field
    but `id` is optional: None means "not reported", never "empty". `is_complete` says whether
    there is enough to insert a new row.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    internet_message_id: str | None = None
    conversation_id: str | None = None
    kind: MessageKind | None = None
    sender: EmailAddress | None = None
    to: list[EmailAddress] | None = None
    cc: list[EmailAddress] | None = None
    subject: str | None = None
    received_at: datetime | None = None
    body_text: str | None = None
    unique_body_text: str | None = None
    web_link: str | None = None

    @property
    def is_complete(self) -> bool:
        return self.conversation_id is not None and self.received_at is not None


@dataclass(frozen=True, slots=True)
class DeltaPage:
    """One page of a delta round. Exactly one of next_link / delta_link is set."""

    messages: list[MailMessage] = field(default_factory=list)
    removed_ids: list[str] = field(default_factory=list)
    next_link: str | None = None
    delta_link: str | None = None


class DeltaReset(Exception):
    """The stored sync state is no longer valid; a full resync is needed."""


class MailSource(Protocol):
    def delta_pages(
        self, folder: Folder, delta_link: str | None, since: datetime
    ) -> Iterator[DeltaPage]:
        """Pages of one delta round: from `delta_link`, or a first sync of mail since `since`.

        Raises DeltaReset if `delta_link` has expired.
        """
        ...

    def fetch_message(self, message_id: str) -> MailMessage | None:
        """Full message with unique body, or None if it no longer exists."""
        ...

    def fetch_unique_body(self, message_id: str) -> str | None:
        """Unique body text, or None if the message no longer exists."""
        ...
