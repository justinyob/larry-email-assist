"""Phase 2 CLI: check-off in `run`, stale flag and notes in `tasks`, `reopen`, resolve eval."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from assistant import cli
from assistant.config import UserIdentity
from assistant.db.store import NewTask, Store, TaskRow
from assistant.evals.label import (
    ResolveLabel,
    append_resolve_label,
    load_resolve_labels,
    resolve_labels_path,
)
from assistant.graph.auth import Authenticator
from assistant.llm.client import LLMClient
from assistant.pipeline.resolve import ResolveProcessor
from tests.builders import ALEX, ME, mail, store_mail
from tests.graphfake import FakeGraph
from tests.llmfake import BASE, FakeModel

runner = CliRunner()
FIGURES = "Send Q3 revenue figures"


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_TENANT_ID", "11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("ASSISTANT_CLIENT_ID", "22222222-2222-2222-2222-222222222222")
    monkeypatch.setattr(cli, "build_token_cache", lambda path, allow_plaintext: None)
    monkeypatch.setattr(Authenticator, "token", lambda self, **kw: "synthetic-token")
    monkeypatch.setattr(Authenticator, "token_silent", lambda self: "synthetic-token")
    monkeypatch.setattr(
        Authenticator,
        "__init__",
        lambda self, tenant_id, client_id, token_cache=None, scopes=(): None,
    )


@pytest.fixture
def model() -> Iterator[FakeModel]:
    fake = FakeModel(
        categories={"Q3 revenue figures": "needs_reply"},
        tasks={"Q3 revenue figures": [{"title": FIGURES, "kind": "both"}]},
    )
    with respx.mock(assert_all_called=False) as router:
        FakeGraph().install(router)
        fake.install(router)
        yield fake


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Store]:
    store = Store.open(tmp_path / "data" / "assistant.db")  # ASSISTANT_DATA_DIR (conftest)
    yield store
    store.close()


def evalset(tmp_path: Path) -> Path:
    return resolve_labels_path(tmp_path / "data" / "evalset")


def with_task(store: Store, conv: str = "conv-1", hours_ago: float = 10) -> TaskRow:
    row = store_mail(store, mail(subject="Q3", conversation_id=conv, hours_ago=hours_ago))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(FIGURES, "Northern region.", "reply", "Alex", None, "Figures?")],
    )
    (task,) = store.tasks_in_conversation(conv)
    return task


def judged(
    store: Store, model: FakeModel, verdict: str, note: str, conv: str = "conv-1"
) -> tuple[TaskRow, str]:
    """A task and a sent reply the resolver has judged with `verdict`."""
    task = with_task(store, conv)
    sent = store_mail(
        store,
        mail(subject="RE: Q3", sender=ME, to=[ALEX], conversation_id=conv, body="Reply."),
        folder="sentitems",
        direction="out",
    )
    model.verdicts[FIGURES] = (verdict, note)
    llm = LLMClient(BASE, UserIdentity(name=ME.name, email=ME.address, role="Ops"), recorder=store)
    try:
        ResolveProcessor(store, llm).run()
    finally:
        llm.close()
    return task, sent.id


# -- run -------------------------------------------------------------------------------------


def test_run_once_reports_check_off(signed_in: None, model: FakeModel) -> None:
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    # Round 1 has two outbound messages and neither thread has tasks: no resolver model calls.
    assert "check-off: 2 sent repl(ies), 0 by model, 0 closed, 0 partial" in result.output
    assert not model.stage_calls("resolve")


# -- tasks -----------------------------------------------------------------------------------


def test_tasks_shows_stale_flag_and_latest_note(db: Store, model: FakeModel) -> None:
    judged(db, model, "partial", "Western region still owed.")
    result = runner.invoke(cli.app, ["tasks"])
    assert result.exit_code == 0, result.output
    assert f"{FIGURES} [stale]" in result.output  # synthetic mail is weeks old
    assert "note: [2026-11-20] partial reply: Western region still owed." in result.output


def test_stale_threshold_is_configurable(
    db: Store, monkeypatch: pytest.MonkeyPatch, model: FakeModel
) -> None:
    with_task(db)
    monkeypatch.setenv("ASSISTANT_STALE_TASK_DAYS", "3650")
    assert "[stale]" not in runner.invoke(cli.app, ["tasks"]).output


def test_tasks_warns_about_check_off_errors(db: Store, model: FakeModel) -> None:
    model.invalid.add("resolve")
    judged(db, model, "yes", "x")
    assert "1 sent repl(ies) failed check-off" in runner.invoke(cli.app, ["tasks"]).output


# -- reopen ----------------------------------------------------------------------------------


def test_reopen_automatic_closure_logs_an_eval_case(
    db: Store, model: FakeModel, tmp_path: Path
) -> None:
    task, sent_id = judged(db, model, "yes", "Wrongly judged.")
    result = runner.invoke(cli.app, ["reopen", str(task.id)])
    assert result.exit_code == 0, result.output
    assert f"#{task.id} reopened: {FIGURES}" in result.output
    assert "Logged for the resolve eval as partial (was yes)." in result.output
    assert db.get_task(task.id).status == "open"  # type: ignore[union-attr]

    (label,) = load_resolve_labels(evalset(tmp_path)).values()
    assert (label.message_id, label.task_id, label.verdict) == (sent_id, task.id, "partial")
    assert (label.shown_prediction, label.source) == ("yes", "reopen")
    assert label.task.title == FIGURES and label.task.question_text == "Figures?"
    assert label.request_message_id == task.source_message_id


def test_reopen_with_verdict_no(db: Store, model: FakeModel, tmp_path: Path) -> None:
    task, _ = judged(db, model, "yes", "Wrongly judged.")
    result = runner.invoke(cli.app, ["reopen", str(task.id), "--verdict", "no"])
    assert result.exit_code == 0, result.output
    (label,) = load_resolve_labels(evalset(tmp_path)).values()
    assert label.verdict == "no"
    assert runner.invoke(cli.app, ["reopen", str(task.id), "--verdict", "yes"]).exit_code == 2


def test_reopen_hand_closure_logs_nothing(db: Store, tmp_path: Path) -> None:
    task = with_task(db)
    runner.invoke(cli.app, ["done", str(task.id)])
    result = runner.invoke(cli.app, ["reopen", str(task.id)])
    assert result.exit_code == 0, result.output
    assert "Logged" not in result.output
    assert not evalset(tmp_path).exists()


def test_reopen_open_or_unknown_task_fails(db: Store) -> None:
    task = with_task(db)
    result = runner.invoke(cli.app, ["reopen", str(task.id)])
    assert result.exit_code == 1 and "already open" in result.output
    result = runner.invoke(cli.app, ["reopen", "999"])
    assert result.exit_code == 1 and "No task #999." in result.output


# -- eval label --stage resolve --------------------------------------------------------------


def test_resolve_label_confirms_the_prediction(db: Store, model: FakeModel, tmp_path: Path) -> None:
    task, sent_id = judged(db, model, "partial", "Figures owed Friday.")
    result = runner.invoke(cli.app, ["eval", "label", "--stage", "resolve"], input="\n")
    assert result.exit_code == 0, result.output
    assert f"TASK:     {FIGURES}  (reply)" in result.output
    assert "Predicted: partial  (Figures owed Friday.)" in result.output
    (label,) = load_resolve_labels(evalset(tmp_path)).values()
    assert (label.message_id, label.task_id) == (sent_id, task.id)
    assert (label.verdict, label.shown_prediction, label.source) == ("partial", "partial", "label")

    again = runner.invoke(cli.app, ["eval", "label", "--stage", "resolve"])
    assert "1 reply(ies) labelled so far; 0 to show." in again.output


def test_resolve_label_wrong_and_blind(db: Store, model: FakeModel, tmp_path: Path) -> None:
    judged(db, model, "yes", "x", conv="conv-1")
    runner.invoke(cli.app, ["eval", "label", "--stage", "resolve"], input="n\n3\n")
    (label,) = load_resolve_labels(evalset(tmp_path)).values()
    assert (label.verdict, label.shown_prediction) == ("no", "yes")

    judged(db, model, "yes", "x", conv="conv-2")
    blind = runner.invoke(cli.app, ["eval", "label", "--stage", "resolve", "--blind"], input="2\n")
    assert "Predicted" not in blind.output
    labels = load_resolve_labels(evalset(tmp_path))
    assert sorted((lb.verdict, lb.shown_prediction) for lb in labels.values()) == [
        ("no", "yes"),
        ("partial", None),
    ]


def test_resolve_label_with_nothing_judged_and_bad_options(db: Store) -> None:
    result = runner.invoke(cli.app, ["eval", "label", "--stage", "resolve"])
    assert result.exit_code == 0
    assert "has not judged any sent replies" in result.output
    bad = runner.invoke(cli.app, ["eval", "label", "--stage", "resolve", "--message-id", "m"])
    assert bad.exit_code == 2


# -- eval run --stage resolve ----------------------------------------------------------------


def test_resolve_eval_reports_accuracy_without_mail_content(
    signed_in: None, db: Store, model: FakeModel, tmp_path: Path
) -> None:
    task, sent_id = judged(db, model, "yes", "Answered.")
    path = evalset(tmp_path)
    snapshot = ResolveLabel(
        message_id=sent_id,
        task_id=task.id,
        task={"task_id": task.id, "title": FIGURES, "kind": "reply"},  # type: ignore[arg-type]
        request_message_id=task.source_message_id,
        verdict="partial",
        shown_prediction="yes",
        source="reopen",
    )
    append_resolve_label(path, snapshot)
    append_resolve_label(
        path,
        snapshot.model_copy(
            update={
                "task_id": 999,
                "verdict": "yes",
                "shown_prediction": None,
                "source": "label",
            }
        ),
    )
    append_resolve_label(path, snapshot.model_copy(update={"message_id": "gone", "task_id": 998}))
    model.verdicts[FIGURES] = ("yes", "Answered.")

    result = runner.invoke(cli.app, ["eval", "run", "--stage", "resolve"])

    assert result.exit_code == 1, result.output  # 1 of 2 right: below the 0.90 target
    assert "prompt: resolve.v2" in result.output
    assert "cases: 2 (1 from reopens); labels without a stored sent reply: 1" in result.output
    assert "FAIL  verdict accuracy" in result.output and "0.500" in result.output
    assert "wrong closures (closed, but something was still owed): 1" in result.output
    assert "accuracy on blind labels only: 1.000" in result.output
    assert "Reply." not in result.output  # no mail content in the shareable output
    (report,) = (tmp_path / "data" / "evals").glob("resolve-*.json")
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert saved["metrics"]["accuracy"] == 0.5
    assert saved["metrics"]["confusion"] == {"partial": {"yes": 1}, "yes": {"yes": 1}}
    # The request travels with the task snapshot, as in the pipeline.
    last = model.stage_calls("resolve")[-1].payload
    assert last["request"]["message_id"] == task.source_message_id


def test_resolve_eval_without_labels() -> None:
    result = runner.invoke(cli.app, ["eval", "run", "--stage", "resolve"])
    assert result.exit_code == 2
    assert "eval label --stage resolve" in result.output
