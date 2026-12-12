"""Phase 5c: the service logs at INFO, and no mail text may reach a log line.

Runs full cycles through the CLI with `-v` (INFO): sync, triage, extraction, check-off, local
and Outlook drafts and To Do sync, then checks every log record at INFO and above for
subjects, bodies and task titles from the synthetic mail."""

from __future__ import annotations

import logging

import pytest

from assistant import cli
from assistant.db.store import Store
from tests.graphfake import FakeGraph
from tests.llmfake import FakeModel
from tests.test_cli_phase3 import FIGURES, db, fakes, runner, signed_in

__all__ = ["db", "fakes", "signed_in"]

MAIL_TEXT = (
    "Q3 revenue figures",
    "Budget sign-off",
    "Vendor review",
    "northern region",
    "walk through the vendor list",
    FIGURES,
    "Confirm budget sign-off",
    "Hi Jordan",
)


def test_info_logs_carry_no_mail_text(
    signed_in: None,
    db: Store,
    fakes: tuple[FakeGraph, FakeModel],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph, _model = fakes
    monkeypatch.setenv("ASSISTANT_DRAFTS_TO_OUTLOOK", "true")
    monkeypatch.setenv("ASSISTANT_TODO_SYNC", "true")
    caplog.set_level(logging.DEBUG)
    for name in cli.QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    caplog.set_level(logging.INFO, logger="assistant")

    for _ in range(3):
        result = runner.invoke(cli.app, ["-v", "run", "--once"])
        assert result.exit_code == 0, result.output
    assert graph.drafts and graph.todo_tasks  # the write paths ran

    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any(r.name.startswith("assistant") for r in caplog.records)
    for line in lines:
        for text in MAIL_TEXT:
            assert text.lower() not in line.lower(), f"mail text in a log line: {line!r}"
    assert not any(line.startswith("HTTP Request") for line in lines)
