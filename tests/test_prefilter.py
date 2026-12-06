"""Prefilter rules: each rule, and the near misses that must still reach the model."""

from __future__ import annotations

import pytest

from assistant.config import EXAMPLE_AUTOMATED_SENDER_PATTERNS, Settings
from assistant.db.store import Store
from assistant.mailbox import EmailAddress
from assistant.pipeline.prefilter import Owner, compile_patterns, is_automated, prefilter
from tests.builders import ALEX, ME, PAT, TEAM, mail, store_mail

OWNER = Owner.build(
    ["jordan.sample@example.com", "JSample@example.com"], ["Jordan Sample", None, ""]
)
# Rule mechanics are tested with the example list; production default is empty.
PATTERNS = compile_patterns(EXAMPLE_AUTOMATED_SENDER_PATTERNS)


def decide(store: Store, **kwargs: object):  # type: ignore[no-untyped-def]
    direction = kwargs.pop("direction", "in")
    row = store_mail(store, mail(**kwargs), direction=direction)  # type: ignore[arg-type]
    return prefilter(row, OWNER, PATTERNS)


def test_owner_build() -> None:
    assert OWNER.addresses == {"jordan.sample@example.com", "jsample@example.com"}
    assert OWNER.names == ("Jordan Sample", "Jordan")
    assert Owner.build([], ["J Smith"]).names == ("J Smith",)  # one-letter first names skipped


# -- rule 1: sent by you ---------------------------------------------------------------------


def test_outbound_direction(store: Store) -> None:
    decision = decide(store, direction="out", sender=ME)
    assert decision is not None and (decision.rule, decision.category) == ("outbound", None)


def test_inbound_from_an_alias_is_outbound(store: Store) -> None:
    sender = EmailAddress(name="J", address="jsample@EXAMPLE.com")
    assert decide(store, sender=sender).rule == "outbound"


# -- rule 2: meetings ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["meeting_request", "meeting_response", "meeting_cancel"])
def test_meetings(store: Store, kind: str) -> None:
    decision = decide(store, kind=kind)
    assert (decision.rule, decision.category) == ("meeting", "meeting")


def test_other_kinds_reach_the_model(store: Store) -> None:
    assert decide(store, kind="other") is None


# -- rule 3: automated senders ---------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "no-reply@ci.example.com",
        "noreply@example.com",
        "NoReply@Example.com",
        "do-not-reply@example.org",
        "donotreply@example.org",
        "billing-noreply@example.net",
        "notifications@example.com",
        "notification+abc@example.com",
        "alerts@example.com",
        "mailer-daemon@example.com",
        "postmaster@example.com",
        "bounces@example.com",
    ],
)
def test_automated_senders(store: Store, address: str) -> None:
    decision = decide(store, sender=EmailAddress(name="System", address=address))
    assert (decision.rule, decision.category) == ("automated", "automated")


@pytest.mark.parametrize(
    "address",
    ["alex.doe@example.com", "noreen@example.com", "reynolds@example.com", "notary@example.com"],
)
def test_people_are_not_automated(store: Store, address: str) -> None:
    assert decide(store, sender=EmailAddress(name="Person", address=address)) is None


def test_by_default_no_sender_is_skipped_as_automated(store: Store) -> None:
    """Workflow systems assign work from no-reply addresses, so the model must see them."""
    patterns = compile_patterns(Settings().automated_sender_patterns)
    sender = EmailAddress(name="Approvals", address="no-reply@workflow.example.com")
    row = store_mail(store, mail(sender=sender, subject="Approval needed"))
    assert prefilter(row, OWNER, patterns) is None


def test_patterns_come_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_AUTOMATED_SENDER_PATTERNS", '["^robot@"]')
    patterns = compile_patterns(Settings().automated_sender_patterns)
    assert is_automated(EmailAddress(address="robot@example.com"), patterns)
    assert not is_automated(EmailAddress(address="noreply@example.com"), patterns)


def test_bad_pattern_is_a_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_AUTOMATED_SENDER_PATTERNS", '["(unclosed"]')
    with pytest.raises(ValueError, match="invalid regex"):
        Settings()


# -- rule 4: only on CC and not named --------------------------------------------------------


def test_cc_only_not_named_is_fyi(store: Store) -> None:
    decision = decide(store, sender=PAT, to=[TEAM], cc=[ME], body="Team, notes attached.")
    assert (decision.rule, decision.category) == ("cc_only", "fyi")


@pytest.mark.parametrize(
    "body",
    [
        "Jordan, can you confirm by Thursday?",
        "Looping in jordan sample for budget.",
        "Ask jordan.sample@example.com if unsure.",
        "Thanks (Jordan) for the help.",
    ],
)
def test_cc_but_named_goes_to_model(store: Store, body: str) -> None:
    assert decide(store, sender=PAT, to=[TEAM], cc=[ME], body=body) is None


def test_name_inside_another_word_does_not_count(store: Store) -> None:
    decision = decide(store, sender=PAT, to=[TEAM], cc=[ME], body="Jordana will send it.")
    assert decision is not None and decision.rule == "cc_only"


def test_on_to_and_cc_goes_to_model(store: Store) -> None:
    assert decide(store, sender=PAT, to=[TEAM, ME], cc=[ME], body="Notes.") is None


def test_not_on_to_or_cc_goes_to_model(store: Store) -> None:
    # Reached through a distribution list or BCC: could be anything, so the model decides.
    assert decide(store, sender=ALEX, to=[TEAM], cc=[], body="Notes.") is None


def test_cc_rule_uses_unique_body_not_quoted_thread(store: Store) -> None:
    msg = mail(sender=PAT, to=[TEAM], cc=[ME], body="Jordan wrote earlier...").model_copy(
        update={"unique_body_text": "Team, notes attached."}
    )
    row = store_mail(store, msg)
    assert prefilter(row, OWNER, PATTERNS).rule == "cc_only"
