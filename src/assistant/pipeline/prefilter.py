"""Rules that run before the model and skip it when they match (docs/PLAN.md, Phase 1).

1. Sent by you: stored as `out`, never triaged (decided at sync time by `is_from_owner`).
2. Meeting invites, updates and responses: category `meeting`.
3. Senders matching the configured no-reply / notification patterns: category `automated`.
4. You are only on CC and not named in the body: category `fyi`.

Recall outranks precision, so every rule is narrow: anything uncertain goes to the model.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from assistant.db.store import MessageRow
from assistant.mailbox import MEETING_KINDS, EmailAddress

PrefilterRule = Literal["outbound", "meeting", "automated", "cc_only"]
PrefilterCategory = Literal["meeting", "automated", "fyi"]


@dataclass(frozen=True, slots=True)
class Owner:
    """Who "you" are: every address and name that identifies the mailbox owner."""

    addresses: frozenset[str]
    names: tuple[str, ...]

    @classmethod
    def build(cls, addresses: Iterable[str | None], names: Iterable[str | None]) -> Owner:
        addrs = frozenset(a.strip().lower() for a in addresses if a and a.strip())
        found: list[str] = []
        for name in names:
            if not name or not name.strip():
                continue
            full = " ".join(name.split())
            found.append(full)
            first = full.split()[0]
            if len(first) >= 2:
                found.append(first)
        # Longest first, de-duplicated case-insensitively.
        unique = {n.lower(): n for n in sorted(found, key=len, reverse=True)}
        return cls(addresses=addrs, names=tuple(unique.values()))

    def is_me(self, address: EmailAddress | None) -> bool:
        return address is not None and address.address.strip().lower() in self.addresses

    def among(self, recipients: Sequence[EmailAddress]) -> bool:
        return any(self.is_me(r) for r in recipients)

    def named_in(self, text: str) -> bool:
        """True if any of your names or addresses appears in `text` as a whole word."""
        for token in (*self.names, *self.addresses):
            if re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text, re.IGNORECASE):
                return True
        return False


@dataclass(frozen=True, slots=True)
class PrefilterDecision:
    rule: PrefilterRule
    category: PrefilterCategory | None  # None for outbound: it has no triage category


def is_from_owner(sender: EmailAddress | None, owner: Owner) -> bool:
    return owner.is_me(sender)


def compile_patterns(patterns: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


def is_automated(sender: EmailAddress | None, patterns: Sequence[re.Pattern[str]]) -> bool:
    if sender is None or not sender.address:
        return False
    address = sender.address.strip().lower()
    return any(p.search(address) for p in patterns)


def prefilter(
    message: MessageRow, owner: Owner, patterns: Sequence[re.Pattern[str]]
) -> PrefilterDecision | None:
    """The first rule that matches, or None if the message needs the model."""
    if message.direction == "out" or is_from_owner(message.sender, owner):
        return PrefilterDecision("outbound", None)
    if message.kind in MEETING_KINDS:
        return PrefilterDecision("meeting", "meeting")
    if is_automated(message.sender, patterns):
        return PrefilterDecision("automated", "automated")
    if (
        not owner.among(message.to)
        and owner.among(message.cc)
        and not owner.named_in(message.text_for_model)
    ):
        return PrefilterDecision("cc_only", "fyi")
    return None
