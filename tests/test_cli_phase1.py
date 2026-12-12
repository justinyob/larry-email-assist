"""Phase 1 CLI: sync, run, tasks, done, dismiss, eval label, eval run."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import respx
from typer.testing import CliRunner

from assistant import cli
from assistant.db.store import NewTask, Store
from assistant.evals.label import TriageLabel, append_label, labels_path, load_labels
from assistant.graph.auth import Authenticator
from tests.builders import ME, PAT, TEAM, mail, store_mail
from tests.graphfake import FakeGraph
from tests.llmfake import FakeModel

runner = CliRunner()
CATEGORIES = {
    "Q3 revenue figures": "needs_reply",
    "RE: Q3 revenue figures": "needs_reply",
    "Budget sign-off": "action_for_me",
}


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
def fakes(signed_in: None) -> Iterator[tuple[FakeGraph, FakeModel]]:
    graph = FakeGraph()
    model = FakeModel(
        categories=CATEGORIES,
        tasks={"Q3 revenue figures": [{"title": "Send Q3 revenue figures", "kind": "both"}]},
    )
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        model.install(router)
        yield graph, model


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Store]:
    store = Store.open(tmp_path / "data" / "assistant.db")  # ASSISTANT_DATA_DIR (conftest)
    yield store
    store.close()


# -- sync and run ----------------------------------------------------------------------------


def test_sync_reports_counts_and_makes_no_llm_calls(fakes: tuple[FakeGraph, FakeModel]) -> None:
    _, model = fakes
    result = runner.invoke(cli.app, ["sync"])
    assert result.exit_code == 0, result.output
    assert "inbox      2 page(s): 6 new, 0 updated, 0 removed" in result.output
    assert "sentitems  1 page(s): 1 new" in result.output
    assert "5 inbound message(s) waiting for triage." in result.output  # before prefilter
    assert model.calls == [] and model.health_checks == 0


def test_run_once_twice_second_makes_zero_llm_calls(fakes: tuple[FakeGraph, FakeModel]) -> None:
    _, model = fakes
    first = runner.invoke(cli.app, ["run", "--once"])
    assert first.exit_code == 0, first.output
    assert "triage: 3 by model, 2 by rule, 2 task(s)" in first.output
    calls_after_first = len(model.calls)

    # Round 2 brings one follow-up, so a third run is the one with no new mail.
    runner.invoke(cli.app, ["run", "--once"])
    calls_after_second = len(model.calls)
    third = runner.invoke(cli.app, ["run", "--once"])
    assert third.exit_code == 0, third.output
    assert "sync: 0 new, 0 removed; triage: 0 by model, 0 by rule, 0 task(s)" in third.output
    assert calls_after_second > calls_after_first
    assert len(model.calls) == calls_after_second


def test_run_identity_comes_from_me_when_not_configured(
    fakes: tuple[FakeGraph, FakeModel],
) -> None:
    _, model = fakes
    runner.invoke(cli.app, ["run", "--once"])
    assert "Jordan Sample <jordan.sample@example.com>" in model.calls[0].system


def test_run_reports_paused_when_llm_down(fakes: tuple[FakeGraph, FakeModel]) -> None:
    _, model = fakes
    model.healthy = False
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "PAUSED: llama-server not ready" in result.output


def test_sync_without_app_registration_explains() -> None:
    result = runner.invoke(cli.app, ["sync"])
    assert result.exit_code == 1
    assert "ASSISTANT_TENANT_ID" in result.output


# -- tasks, done, dismiss --------------------------------------------------------------------


def seed_task(store: Store, *, hours_ago: float, title: str = "Send Q3 revenue figures") -> int:
    msg = mail(subject="Q3 revenue figures", hours_ago=hours_ago)
    # Ages are computed against the real clock, so place the message relative to now.
    msg = msg.model_copy(update={"received_at": datetime.now(UTC) - timedelta(hours=hours_ago)})
    row = store_mail(store, msg)
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(title, "", "both", "Alex Doe <alex.doe@example.com>", "2026-11-27", None)],
    )
    return store.tasks_in_conversation(row.conversation_id)[-1].id


def test_tasks_lists_requester_subject_age_and_link(db: Store) -> None:
    task_id = seed_task(db, hours_ago=50)
    result = runner.invoke(cli.app, ["tasks"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].startswith(f"#{task_id}")
    assert "2d  Send Q3 revenue figures  due 2026-11-27" in lines[0]
    assert "from: Alex Doe <alex.doe@example.com>" in lines[1]
    assert "re:   Q3 revenue figures" in lines[2]
    assert lines[3].strip().startswith("https://outlook.office365.com/owa/?ItemID=")


@pytest.mark.parametrize(("hours", "age"), [(0.5, "30m"), (5, "5h"), (24 * 9, "9d")])
def test_task_age_format(db: Store, hours: float, age: str) -> None:
    seed_task(db, hours_ago=hours)
    assert f"{age}  Send Q3" in runner.invoke(cli.app, ["tasks"]).output


def test_tasks_warns_about_errors_and_pending(db: Store) -> None:
    failed = store_mail(db, mail(subject="x"))
    db.commit_triage(failed.id, status="error", category=None, triage_json={})
    store_mail(db, mail(subject="y"))
    output = runner.invoke(cli.app, ["tasks"]).output
    assert "No open tasks." in output
    assert "1 message(s) failed triage" in output and "--retry-errors" in output
    assert "1 message(s) waiting for triage." in output


def test_done_and_dismiss(db: Store) -> None:
    first = seed_task(db, hours_ago=3, title="First")
    second = seed_task(db, hours_ago=2, title="Second")

    result = runner.invoke(cli.app, ["done", str(first)])
    assert result.exit_code == 0 and f"#{first} done: First" in result.output
    result = runner.invoke(cli.app, ["dismiss", str(second)])
    assert result.exit_code == 0 and f"#{second} dismissed: Second" in result.output

    assert db.get_task(first).status == "done"
    assert db.get_task(first).resolution_note == "closed by hand"
    assert db.get_task(second).status == "dismissed"
    assert "No open tasks." in runner.invoke(cli.app, ["tasks"]).output
    listed = runner.invoke(cli.app, ["tasks", "--all"]).output
    assert "First [done]" in listed and "Second [dismissed]" in listed


def test_done_unknown_or_closed_task_fails(db: Store) -> None:
    task_id = seed_task(db, hours_ago=1)
    result = runner.invoke(cli.app, ["done", "999"])
    assert result.exit_code == 1 and "No task #999." in result.output
    runner.invoke(cli.app, ["done", str(task_id)])
    result = runner.invoke(cli.app, ["dismiss", str(task_id)])
    assert result.exit_code == 1 and "already done" in result.output


# -- eval ------------------------------------------------------------------------------------


def test_eval_label_records_category_and_tasks(db: Store, tmp_path: Path) -> None:
    store_mail(db, mail(subject="first", hours_ago=2))
    store_mail(db, mail(subject="second", hours_ago=1))
    store_mail(db, mail(subject="sent", hours_ago=1), folder="sentitems", direction="out")
    result = runner.invoke(
        cli.app, ["eval", "label", "--seed", "1"], input="1\nSend the figures\nCall Alex\n\n9\n3\n"
    )
    assert result.exit_code == 0, result.output
    assert "Saved 2 label(s)" in result.output
    assert "Choose 1-5, s or q." in result.output
    labels = load_labels(labels_path(tmp_path / "data" / "evalset"))
    assert sorted(label.category for label in labels.values()) == ["fyi", "needs_reply"]
    reply = next(lab for lab in labels.values() if lab.category == "needs_reply")
    assert reply.expected_tasks == ["Send the figures", "Call Alex"]

    # Already-labelled messages are not offered again.
    again = runner.invoke(cli.app, ["eval", "label"], input="q\n")
    assert "0 to show" in again.output


def test_eval_label_relabel_wins(tmp_path: Path) -> None:
    path = labels_path(tmp_path / "evalset")
    append_label(path, TriageLabel(message_id="m1", category="fyi"))
    append_label(path, TriageLabel(message_id="m1", category="needs_reply"))
    assert load_labels(path)["m1"].category == "needs_reply"


def test_eval_run_reports_metrics_without_mail_content(
    fakes: tuple[FakeGraph, FakeModel], db: Store, tmp_path: Path
) -> None:
    _, model = fakes
    secret_subjects = {
        "Q3 revenue figures": "needs_reply",  # model: needs_reply  -> hit
        "Budget sign-off": "action_for_me",  # model: action_for_me -> hit
        "Quarterly party": "needs_reply",  # model: fyi -> miss
        "Lunch menu": "fyi",
    }
    path = labels_path(tmp_path / "data" / "evalset")
    for subject, label in secret_subjects.items():
        row = store_mail(db, mail(subject=subject, body=f"Body about {subject}"))
        append_label(path, TriageLabel(message_id=row.id, category=label))
    cc_only = store_mail(db, mail(subject="Ops notes", sender=PAT, to=[TEAM], cc=[ME]))
    append_label(path, TriageLabel(message_id=cc_only.id, category="needs_reply"))  # rule miss
    append_label(path, TriageLabel(message_id="not-in-db", category="fyi"))

    result = runner.invoke(cli.app, ["eval", "run"])

    assert result.exit_code == 1, result.output  # recall 2/4 fails the target
    out = result.output
    assert "cases: 5 (4 needs_reply/action_for_me, 4 sent to the model)" in out
    assert "labels without a stored inbound message: 1" in out
    assert "FAIL  recall (needs_reply + action_for_me)" in out and "0.500" in out
    assert "PASS  precision (same classes)" in out
    assert "PASS  schema-valid output" in out
    assert "missed asks: 2" in out
    for subject in [*secret_subjects, "Ops notes"]:
        assert subject not in out, "eval output must not carry mail content"
    assert "Body about" not in out
    assert len(model.stage_calls("triage")) == 4 and not model.stage_calls("extract")

    reports = list((tmp_path / "data" / "evals").glob("triage-*.json"))
    assert len(reports) == 1
    saved = json.loads(reports[0].read_text(encoding="utf-8"))
    assert saved["metrics"]["recall"] == 0.5
    sources = sorted(c["source"] for c in saved["cases"])
    assert sources == ["model"] * 4 + ["prefilter:cc_only"]


def test_eval_run_without_labels() -> None:
    result = runner.invoke(cli.app, ["eval", "run"])
    assert result.exit_code == 2 and "eval label" in result.output


# -- eval label: review against the stored prediction -----------------------------------------


def triaged(store: Store, *, category: str, rule: str | None = None, tasks: list[str] = ()):  # type: ignore[no-untyped-def, assignment]
    if rule:
        row = store_mail(store, mail(subject="Ops notes", sender=PAT, to=[TEAM], cc=[ME]))
        store.commit_triage(
            row.id, status="skipped", category=category, triage_json={"prefilter": rule}
        )
    else:
        row = store_mail(store, mail(subject="Q3 revenue figures"))
        store.commit_triage(
            row.id,
            status="done",
            category=category,
            triage_json={"triage": {"category": category}},
            tasks=[NewTask(t, "", "reply", "Alex", None, None) for t in tasks],
        )
    return row


def label_one(tmp_path: Path, message_id: str, keys: str, *extra: str):  # type: ignore[no-untyped-def]
    result = runner.invoke(
        cli.app, ["eval", "label", "--message-id", message_id, *extra], input=keys
    )
    assert result.exit_code == 0, result.output
    labels = load_labels(labels_path(tmp_path / "data" / "evalset"))
    return result.output, labels.get(message_id)


def test_review_enter_confirms_category_and_tasks(db: Store, tmp_path: Path) -> None:
    row = triaged(db, category="needs_reply", tasks=["Send Q3 revenue figures"])
    output, label = label_one(tmp_path, row.id, "\n\n")
    assert "Predicted: needs_reply  (by model)" in output
    assert "task: Send Q3 revenue figures" in output
    assert "agreeing too readily inflates recall" in output
    assert (label.category, label.expected_tasks, label.shown_prediction) == (
        "needs_reply",
        ["Send Q3 revenue figures"],
        "needs_reply",
    )


def test_review_wrong_lets_you_choose(db: Store, tmp_path: Path) -> None:
    row = triaged(db, category="fyi", rule="cc_only")
    output, label = label_one(tmp_path, row.id, "n\n1\nCall Pat about notes\n\n")
    assert "Predicted: fyi  (by rule (cc_only))" in output
    assert (label.category, label.expected_tasks, label.shown_prediction) == (
        "needs_reply",
        ["Call Pat about notes"],
        "fyi",
    )


def test_review_correct_category_wrong_tasks(db: Store, tmp_path: Path) -> None:
    row = triaged(db, category="needs_reply", tasks=["Vague task"])
    _, label = label_one(tmp_path, row.id, "y\nn\nSend northern figures\nSend western figures\n\n")
    assert label.expected_tasks == ["Send northern figures", "Send western figures"]


def test_review_confirm_non_actionable_needs_one_key(db: Store, tmp_path: Path) -> None:
    row = triaged(db, category="fyi")
    output, label = label_one(tmp_path, row.id, "x\n\n")
    assert "Answer y, n, s or q." in output
    assert (label.category, label.expected_tasks, label.shown_prediction) == ("fyi", [], "fyi")


def test_blind_hides_the_prediction(db: Store, tmp_path: Path) -> None:
    row = triaged(db, category="needs_reply", tasks=["Send Q3 revenue figures"])
    output, label = label_one(tmp_path, row.id, "3\n", "--blind")
    assert "Predicted" not in output and "Send Q3 revenue figures" not in output
    assert (label.category, label.shown_prediction) == ("fyi", None)


def test_untriaged_message_is_labelled_blind(db: Store, tmp_path: Path) -> None:
    row = store_mail(db, mail(subject="Not yet triaged"))
    output, label = label_one(tmp_path, row.id, "2\nDo the thing\n\n")
    assert "Predicted" not in output
    assert (label.category, label.shown_prediction) == ("action_for_me", None)


def test_eval_run_reports_blind_recall_separately(
    fakes: tuple[FakeGraph, FakeModel], db: Store, tmp_path: Path
) -> None:
    path = labels_path(tmp_path / "data" / "evalset")
    hit = store_mail(db, mail(subject="Q3 revenue figures"))
    miss = store_mail(db, mail(subject="Quarterly party"))  # model says fyi
    append_label(
        path, TriageLabel(message_id=hit.id, category="needs_reply", shown_prediction="needs_reply")
    )
    append_label(path, TriageLabel(message_id=miss.id, category="needs_reply"))  # blind
    result = runner.invoke(cli.app, ["eval", "run"])
    assert (
        "labels: 1 confirmed against a shown prediction, 1 blind; recall on blind labels only: "
        "0.000 (1 needs_reply/action_for_me)"
    ) in result.output
    saved = json.loads(
        next((tmp_path / "data" / "evals").glob("triage-*.json")).read_text(encoding="utf-8")
    )
    assert sorted(c["blind"] for c in saved["cases"]) == [False, True]


def test_run_requeue_rule_retriages_mail_the_old_rule_skipped(
    fakes: tuple[FakeGraph, FakeModel], monkeypatch: pytest.MonkeyPatch
) -> None:
    from assistant.config import EXAMPLE_AUTOMATED_SENDER_PATTERNS

    graph, model = fakes
    monkeypatch.setenv(
        "ASSISTANT_AUTOMATED_SENDER_PATTERNS", json.dumps(EXAMPLE_AUTOMATED_SENDER_PATTERNS)
    )
    first = runner.invoke(cli.app, ["run", "--once"])
    assert "2 by model, 3 by rule" in first.output  # the no-reply build mail was skipped

    monkeypatch.delenv("ASSISTANT_AUTOMATED_SENDER_PATTERNS")
    del graph.pages[("inbox", "inbox-round-1")]  # next round: no changes
    again = runner.invoke(cli.app, ["run", "--once", "--requeue-rule", "automated"])
    assert again.exit_code == 0, again.output
    assert "triage: 1 by model, 0 by rule, 0 task(s), 1 re-queued" in again.output
    assert model.stage_calls("triage")[-1].payload["message"]["subject"] == "Build 1234 passed"

    bad = runner.invoke(cli.app, ["run", "--once", "--requeue-rule", "nonsense"])
    assert bad.exit_code == 2
