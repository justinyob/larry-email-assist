"""Phase 5c kill switch: `assistant pause` holds every Microsoft 365 write; resume lets them go.

Also the run lock: only one `assistant run` polls at a time."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from assistant import cli
from assistant.db.store import Store
from assistant.graph.allowlist import ForbiddenGraphRequest
from assistant.graph.client import GraphClient, WritesPaused
from assistant.runlock import AlreadyRunning, RunLock
from tests.graphfake import FakeGraph
from tests.llmfake import FakeModel
from tests.test_cli_phase3 import db, fakes, runner, signed_in

__all__ = ["db", "fakes", "signed_in"]  # pytest fixtures used below


def test_graph_client_refuses_writes_while_paused_and_still_reads() -> None:
    paused = [True]
    tokens = 0

    def token() -> str:
        nonlocal tokens
        tokens += 1
        return "t"

    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(return_value=httpx.Response(200, json={"id": "x"}))
        client = GraphClient(token, http=httpx.Client(), writes_paused=lambda: paused[0])
        with pytest.raises(WritesPaused):
            client.request("POST", "/me/messages/AAMkAGI2=/createReplyAll", json={})
        assert route.call_count == 0 and tokens == 0
        client.get_json("/me")  # reads go on
        client.request("POST", "/search/query", json={})  # a read that uses POST
        assert route.call_count == 2
        paused[0] = False
        client.request("POST", "/me/messages/AAMkAGI2=/createReplyAll", json={})
        assert route.call_count == 3
    # The allow-list still comes first: a forbidden request is forbidden, paused or not.
    with pytest.raises(ForbiddenGraphRequest):
        GraphClient(token, writes_paused=lambda: True).request("POST", "/me/sendMail")


def test_pause_holds_outlook_and_todo_writes_and_resume_sends_them(
    signed_in: None,
    db: Store,
    fakes: tuple[FakeGraph, FakeModel],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph, model = fakes
    monkeypatch.setenv("ASSISTANT_DRAFTS_TO_OUTLOOK", "true")
    monkeypatch.setenv("ASSISTANT_TODO_SYNC", "true")

    result = runner.invoke(cli.app, ["pause"])
    assert result.exit_code == 0 and "Writes paused" in result.output

    held = runner.invoke(cli.app, ["run", "--once"])
    assert held.exit_code == 0, held.output
    assert "Writes paused since" in held.output
    assert "PAUSED (writes held); sync: " in held.output
    # Sync, triage and the local draft go on; nothing is written to Microsoft 365.
    assert "drafts: 1 new, 0 refreshed, 0 to Outlook" in held.output
    assert graph.writes() == []
    assert graph.todo_tasks == {}
    assert len(model.stage_calls("draft")) == 1

    result = runner.invoke(cli.app, ["resume"])
    assert "Writes resumed" in result.output
    sent = runner.invoke(cli.app, ["run", "--once"])
    assert "PAUSED" not in sent.output
    assert "to Outlook" in sent.output and "0 to Outlook" not in sent.output
    assert len(graph.drafts) == 1
    assert len(graph.todo_tasks) >= 1
    assert len(model.stage_calls("draft")) >= 1

    assert "were not paused" in runner.invoke(cli.app, ["resume"]).output


def test_second_run_exits_while_one_holds_the_lock(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel], tmp_path: Path
) -> None:
    lock = RunLock(tmp_path / "data" / "run.lock")
    with lock:
        result = runner.invoke(cli.app, ["run", "--once"])
        assert result.exit_code == 1
        assert "already polling" in result.output
    assert runner.invoke(cli.app, ["run", "--once"]).exit_code == 0


def test_run_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    path = tmp_path / "run.lock"
    with RunLock(path), pytest.raises(AlreadyRunning):
        RunLock(path).acquire()
    with RunLock(path):
        pass
