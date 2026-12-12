"""Phase 3 CLI: drafts in `run` and `tasks`, `redraft`, `eval rate`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from assistant import cli
from assistant.config import UserIdentity
from assistant.db.store import NewTask, Store, TaskRow
from assistant.evals.rate import load_ratings, ratings_path
from assistant.graph.auth import Authenticator
from assistant.graph.client import GraphClient
from assistant.graph.drafts import GraphDrafts
from assistant.llm.client import LLMClient
from assistant.pipeline.draft import DraftProcessor
from tests.builders import mail, store_mail
from tests.graphfake import FakeGraph
from tests.llmfake import BASE, FakeModel

runner = CliRunner()
FIGURES = "Send Q3 revenue figures"
MODEL_NAME = "synthetic-model-Q4_K_M.gguf"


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
def fakes() -> Iterator[tuple[FakeGraph, FakeModel]]:
    graph = FakeGraph()
    model = FakeModel(
        categories={"Q3 revenue figures": "needs_reply", "Budget sign-off": "action_for_me"},
        tasks={
            "Q3 revenue figures": [{"title": FIGURES, "kind": "both"}],
            "Budget sign-off": [{"title": "Confirm budget sign-off", "kind": "action"}],
        },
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


def with_task(store: Store, kind: str = "reply", conv: str = "conv-1") -> TaskRow:
    row = store_mail(store, mail(subject="Q3", conversation_id=conv, hours_ago=10))
    store.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask(FIGURES, "Northern region.", kind, "Alex", None, "Figures?")],
    )
    (task,) = store.tasks_in_conversation(conv)
    return task


def drafted(
    store: Store, graph: FakeGraph | None = None, questions: list[str] | None = None
) -> None:
    """Run the drafting stage once: local only, or to the fake Outlook."""
    llm = LLMClient(BASE, UserIdentity(name="J", email="j@example.com", role="Ops"), recorder=store)
    outlook = None
    if graph is not None:
        outlook = GraphDrafts(
            GraphClient(lambda: "t", http=httpx.Client(), is_owned_draft=store.owns_draft)
        )
    try:
        DraftProcessor(store, llm, outlook=outlook).run()
    finally:
        llm.close()


# -- run -------------------------------------------------------------------------------------


def test_run_once_drafts_locally_by_default(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "Drafts: local only (ASSISTANT_DRAFTS_TO_OUTLOOK=false)." in result.output
    assert "drafts: 1 new, 0 refreshed, 0 to Outlook" in result.output
    assert graph.writes() == []
    assert len(model.stage_calls("draft")) == 1


def test_run_once_writes_drafts_to_outlook_when_enabled(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel], monkeypatch: pytest.MonkeyPatch
) -> None:
    graph, _ = fakes
    monkeypatch.setenv("ASSISTANT_DRAFTS_TO_OUTLOOK", "true")
    monkeypatch.setenv("ASSISTANT_DRAFT_CATEGORY", "Assistant draft")
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "Drafts: Outlook Drafts folder, category 'Assistant draft'." in result.output
    assert "drafts: 1 new, 0 refreshed, 1 to Outlook" in result.output
    # The PATCH went through, so the CLI's Graph client knows the store's drafts.
    assert len(graph.posts()) == 1 and len(graph.patches()) == 1
    (fake,) = graph.drafts.values()
    assert fake.categories == ["Assistant draft"]

    # Round 2 brings Alex's follow-up in the Q3 thread: the same draft is refreshed in place.
    again = runner.invoke(cli.app, ["run", "--once"])
    assert "drafts: 0 new, 1 refreshed, 0 to Outlook" in again.output
    assert len(graph.posts()) == 1 and len(graph.patches()) == 2
    quiet = runner.invoke(cli.app, ["run", "--once"])
    assert "drafts: 0 new, 0 refreshed, 0 to Outlook" in quiet.output
    assert len(graph.writes()) == 3


def test_run_reports_a_draft_paused_by_llama_server(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    _, model = fakes
    with_task(db)
    model.healthy = False
    result = runner.invoke(cli.app, ["run", "--once"])
    assert "PAUSED: llama-server not ready" in result.output


# -- tasks -----------------------------------------------------------------------------------


def test_tasks_shows_draft_state_and_open_questions(
    db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    task = with_task(db)
    model.drafts[FIGURES] = ("Revenue was [CONFIRM: figure].", [])
    drafted(db)
    output = runner.invoke(cli.app, ["tasks"]).output
    assert f"{FIGURES} [drafted]" in output
    assert "draft: #1 local only; 1 open question(s)" in output

    drafted(db, graph)
    assert "draft: #1 in Outlook; 1 open question(s)" in runner.invoke(cli.app, ["tasks"]).output

    (fake,) = graph.drafts.values()
    fake.touch()
    db.request_redraft(task.id)  # makes the next run look at it
    drafted(db, graph)
    output = runner.invoke(cli.app, ["tasks"]).output
    assert "draft: #1 in Outlook, edited by you (no longer updated)" in output


def test_tasks_shows_deleted_and_failed_drafts(
    db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    task = with_task(db)
    drafted(db, graph)
    (fake,) = graph.drafts.values()
    fake.deleted = True
    db.request_redraft(task.id)
    db.conn.execute("UPDATE tasks SET redraft_requested = 0")  # look, but don't redraft yet
    drafted(db, graph)
    output = runner.invoke(cli.app, ["tasks"]).output
    assert f"draft: #1 deleted in Outlook; `assistant redraft {task.id}` for a new one" in output

    other = with_task(db, conv="conv-2")
    model.invalid.add("draft")
    drafted(db, graph)
    output = runner.invoke(cli.app, ["tasks"]).output
    assert "draft: #2 failed (model output invalid:" in output
    assert "1 draft(s) failed. Retry with `assistant run --once --retry-errors`." in output
    assert other.id != task.id


def test_tasks_shows_a_new_task_waiting_on_your_edited_draft(
    db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    """A new reply task in a thread whose draft you edited gets no draft of its own (one live
    draft per thread, and an edited one is never updated). `tasks` says so, with the way out."""
    graph, _ = fakes
    first = with_task(db)
    drafted(db, graph)
    (fake,) = graph.drafts.values()
    fake.touch()  # you edit the draft in Outlook

    row = store_mail(db, mail(subject="RE: Q3", conversation_id="conv-1", hours_ago=2))
    db.commit_triage(
        row.id,
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask("Send the regional split", "", "reply", "Alex", None, None)],
    )
    drafted(db, graph)  # the edit is noticed; no second draft in the thread
    new = next(t for t in db.tasks_in_conversation("conv-1") if t.id != first.id)
    assert db.blocked_by_edited_draft() == {new.id: 1}
    assert len(graph.drafts) == 1

    output = runner.invoke(cli.app, ["tasks"]).output
    assert (
        "draft: waiting on your edited draft #1 in this thread; send it, or delete it and run "
        f"`assistant redraft {new.id}`"
    ) in output
    assert "draft: #1 in Outlook, edited by you (no longer updated)" in output  # the first task
    assert "1 task(s) get no draft while your edited draft in their thread stays unsent." in output


# -- redraft ---------------------------------------------------------------------------------


def test_redraft_messages_and_refusals(db: Store, fakes: tuple[FakeGraph, FakeModel]) -> None:
    graph, _ = fakes
    task = with_task(db)
    result = runner.invoke(cli.app, ["redraft", str(task.id)])
    assert result.exit_code == 0, result.output
    assert f"#{task.id} will get a new draft on the next run: {FIGURES}" in result.output

    drafted(db)
    result = runner.invoke(cli.app, ["redraft", str(task.id)])
    assert f"#{task.id}: draft #1 is rewritten on the next run." in result.output

    drafted(db, graph)
    result = runner.invoke(cli.app, ["redraft", str(task.id)])
    assert "draft #1 is refreshed on the next run. If you edited it in Outlook" in result.output

    action = with_task(db, kind="action", conv="conv-2")
    result = runner.invoke(cli.app, ["redraft", str(action.id)])
    assert result.exit_code == 1 and "only reply tasks get drafts" in result.output
    runner.invoke(cli.app, ["done", str(task.id)])
    result = runner.invoke(cli.app, ["redraft", str(task.id)])
    assert result.exit_code == 1 and "is done" in result.output
    result = runner.invoke(cli.app, ["redraft", "999"])
    assert result.exit_code == 1 and "No task #999." in result.output


# -- eval rate -------------------------------------------------------------------------------


def test_eval_rate_is_blind_and_reports_the_share_rated_4_or_5(
    db: Store, fakes: tuple[FakeGraph, FakeModel], tmp_path: Path
) -> None:
    _, model = fakes
    with_task(db, conv="conv-1")
    with_task(db, conv="conv-2")
    model.drafts[FIGURES] = ("Hi Alex, revenue was [CONFIRM: figure].", ["Q3 figure?"])
    drafted(db)

    result = runner.invoke(cli.app, ["eval", "rate", "--seed", "1"], input="5\n2\n")

    assert result.exit_code == 1, result.output  # 1 of 2 rated 4-5: below 0.60
    rating_part, summary = result.output.split("ratings: ", 1)
    assert MODEL_NAME not in rating_part  # blind while rating
    assert "TASK #1: Send Q3 revenue figures  (reply)" in rating_part
    assert "Hi Alex, revenue was [CONFIRM: figure]." in rating_part
    assert "  - Q3 figure?" in rating_part
    assert "FAIL  drafts rated 4 or 5" in summary and "0.500" in summary
    assert f"{MODEL_NAME}  draft.v2: 2 rated, 0.500 rated 4 or 5" in summary
    ratings = load_ratings(ratings_path(tmp_path / "data" / "evalset"))
    assert sorted(r.score for r in ratings.values()) == [2, 5]
    saved = (tmp_path / "data" / "evalset" / "draft_ratings.jsonl").read_text(encoding="utf-8")
    assert "revenue was" not in saved  # ids, model, prompt and score only
    first = json.loads(saved.splitlines()[0])
    assert set(first) == {
        "draft_id",
        "text_sha256",
        "task_ids",
        "model",
        "prompt",
        "score",
        "rated_at",
    }

    again = runner.invoke(cli.app, ["eval", "rate"])
    assert "2 draft(s) rated so far; 0 to show." in again.output


def test_eval_rate_summary_passes_and_skip_quit(
    db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    with_task(db, conv="conv-1")
    with_task(db, conv="conv-2")
    drafted(db)
    result = runner.invoke(cli.app, ["eval", "rate", "--seed", "3"], input="x\ns\n4\n")
    assert "Choose 1-5, s or q." in result.output
    assert result.exit_code == 0, result.output  # 1 of 1 rated 4-5
    summary = runner.invoke(cli.app, ["eval", "rate", "--summary"])
    assert summary.exit_code == 0 and "PASS  drafts rated 4 or 5" in summary.output
    quit_ = runner.invoke(cli.app, ["eval", "rate"], input="q\n")
    assert "Saved 0 rating(s)" in quit_.output


def test_eval_rate_without_ratings_fails(db: Store) -> None:
    result = runner.invoke(cli.app, ["eval", "rate", "--summary"])
    assert result.exit_code == 1 and "ratings: 0" in result.output


# -- Phase 4: research in `run` --------------------------------------------------------------


def test_run_keeps_research_off_by_default(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "Research: off (ASSISTANT_RESEARCH_SOURCES is empty)." in result.output
    assert "research:" not in result.output
    assert model.stage_calls("plan_research") == []
    assert graph.search_requests() == []


def test_run_researches_then_drafts_in_one_cycle(
    signed_in: None,
    db: Store,
    fakes: tuple[FakeGraph, FakeModel],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph, model = fakes
    monkeypatch.setenv("ASSISTANT_RESEARCH_SOURCES", "message,chat")
    model.research[FIGURES] = [{"entity": "chat", "text": "acme budget"}]
    model.sources[FIGURES] = [1]
    graph.searches[("chatMessage", "acme budget")] = "search/chat_budget.json"
    result = runner.invoke(cli.app, ["run", "--once"])
    assert result.exit_code == 0, result.output
    assert "Research: message, chat." in result.output
    assert "research: 1 task(s), 0 without lookup, 1 search(es), 2 hit(s)" in result.output
    assert "drafts: 1 new" in result.output
    (call,) = model.stage_calls("draft")
    assert len(call.payload["research_hits"]) == 2
    # Counts only: no hit text in the output.
    assert "40k" not in result.output


# -- Phase 4: eval research ------------------------------------------------------------------


def researched(store: Store) -> TaskRow:
    from assistant.db.store import NewResearchHit

    task = with_task(store)
    hit = NewResearchHit("chat", "c1", "", "Q3 north was 1.2M", "Sam", "2026-12-01", "u", "q3")
    store.commit_research(task.id, "done", [hit])
    return task


def test_eval_research_generates_pairs_with_and_without_hits(
    signed_in: None, db: Store, fakes: tuple[FakeGraph, FakeModel], tmp_path: Path
) -> None:
    _, model = fakes
    task = researched(db)
    result = runner.invoke(cli.app, ["eval", "research", "--generate", "5"])
    assert result.exit_code == 0, result.output
    assert "1 conversation(s) with research to draft twice." in result.output
    assert "Saved 1 pair(s)" in result.output
    assert "1.2M" not in result.output  # counts only
    with_call, without_call = model.stage_calls("draft")
    assert len(with_call.payload["research_hits"]) == 1
    assert without_call.payload["research_hits"] == []
    assert with_call.payload["tasks"] == without_call.payload["tasks"]
    from assistant.evals.research import load_pairs, pairs_path

    (pair,) = load_pairs(pairs_path(tmp_path / "data" / "evalset"))
    assert (pair.task_ids, pair.hits) == ([task.id], 1)
    assert db.get_draft_status(1) is None  # nothing stored as a draft

    again = runner.invoke(cli.app, ["eval", "research", "--generate", "5"])
    assert "0 conversation(s) with research to draft twice." in again.output


def test_eval_research_rating_is_blind_and_summary_waits_for_ten(
    signed_in: None,
    db: Store,
    fakes: tuple[FakeGraph, FakeModel],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from assistant.evals.research import load_pair_ratings, pair_ratings_path

    researched(db)
    runner.invoke(cli.app, ["eval", "research", "--generate", "5"])
    monkeypatch.setattr(cli.random, "random", lambda: 0.9)  # "without" shown first, as A
    result = runner.invoke(cli.app, ["eval", "research"], input="2\n5\n")
    assert "DRAFT A" in result.output and "DRAFT B" in result.output
    assert "research" not in result.output.split("DRAFT A")[1].split("Draft B:")[0].lower()
    (rating,) = load_pair_ratings(pair_ratings_path(tmp_path / "data" / "evalset")).values()
    assert (rating.score_with, rating.score_without, rating.with_shown_first) == (5, 2, False)

    summary = runner.invoke(cli.app, ["eval", "research", "--summary"])
    assert summary.exit_code == 1
    assert "mean score   with research 5.00   without 2.00" in summary.output
    assert "research better 1, same 0, worse 0" in summary.output
    assert "not enough yet: rate at least 10 pairs" in summary.output


def test_research_comparison_passes_only_when_research_scores_higher() -> None:
    from assistant.evals.research import PairRating, compare

    def ratings(w: int, wo: int, n: int = 10) -> list[PairRating]:
        return [
            PairRating(pair_id=str(i), score_with=w, score_without=wo, with_shown_first=True)
            for i in range(n)
        ]

    assert compare(ratings(4, 3)).passed
    assert not compare(ratings(3, 3)).passed
    assert not compare(ratings(5, 1, n=9)).passed  # too few
    assert compare([]).pairs == 0
