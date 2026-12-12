"""Evaluation built into the review page (docs/PLAN.md, Phase 5a): one-click ratings, research
pairs, the Eval and Health pages, and a counts-only /api/summary."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from assistant.cli import app as cli_app
from assistant.config import UserIdentity
from assistant.evals.rate import load_ratings, ratings_path
from assistant.evals.research import load_pair_ratings, pair_ratings_path
from assistant.evals.summary import bucket
from assistant.llm.client import LLMClient
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.triage import TriageProcessor
from tests.builders import ME, mail, store_mail
from tests.llmfake import BASE, FakeModel
from tests.webkit import MARK, Seeded, Web, make_web, seed


@pytest.fixture
def web() -> Web:
    return make_web()


@pytest.fixture
def seeded(web: Web) -> Seeded:
    store = web.store()
    try:
        return seed(store, web.settings.evalset_dir, web.settings.evals_dir)
    finally:
        store.close()


def sha_on_page(page: str) -> str:
    match = re.search(r'name="sha" value="([0-9a-f]{64})"', page)
    assert match is not None
    return match.group(1)


# -- one-click draft rating ------------------------------------------------------------------


def test_rating_a_draft_takes_one_click_and_counts_for_eval_rate(web: Web, seeded: Seeded) -> None:
    t = seeded.reply_task.id
    page = web.client.get(f"/tasks/{t}").text
    # Five buttons, each its own form: one click posts a score.
    assert page.count(f'action="/drafts/{seeded.draft_id}/rate"') == 5
    response: Any = web.post(
        f"/drafts/{seeded.draft_id}/rate", {"score": 2, "sha": sha_on_page(page), "task_id": t}
    )
    assert response.headers["location"].endswith("note=rated")
    ratings = load_ratings(ratings_path(web.settings.evalset_dir))
    (only,) = ratings.values()  # same key as the seeded `eval rate` score: the last one wins
    assert (only.draft_id, only.score, only.model, only.prompt) == (
        seeded.draft_id,
        2,
        "m.gguf",
        "draft.v2",
    )
    assert "you rated it 2" in web.client.get(f"/tasks/{t}").text
    summary = CliRunner().invoke(cli_app, ["eval", "rate", "--summary"])
    assert "ratings: 1" in summary.output and "FAIL" in summary.output


def test_rating_a_changed_draft_is_refused(web: Web, seeded: Seeded) -> None:
    t = seeded.reply_task.id
    sha = sha_on_page(web.client.get(f"/tasks/{t}").text)
    store = web.store()
    try:
        store.conn.execute(
            "UPDATE drafts SET body_text = 'Refreshed.' WHERE id = ?", (seeded.draft_id,)
        )
    finally:
        store.close()
    response: Any = web.post(
        f"/drafts/{seeded.draft_id}/rate", {"score": 5, "sha": sha, "task_id": t}
    )
    assert response.headers["location"].endswith("note=draft_changed")
    assert len(load_ratings(ratings_path(web.settings.evalset_dir))) == 1  # the seeded one only


@pytest.mark.parametrize("score", [0, 6, "x"])
def test_rating_outside_1_to_5_is_rejected(web: Web, seeded: Seeded, score: object) -> None:
    t = seeded.reply_task.id
    sha = sha_on_page(web.client.get(f"/tasks/{t}").text)
    response: Any = web.post(
        f"/drafts/{seeded.draft_id}/rate", {"score": score, "sha": sha, "task_id": t}
    )  # type: ignore[dict-item]
    assert response.status_code == 422


# -- research pairs --------------------------------------------------------------------------


def test_research_pair_is_rated_blind_on_the_page_and_agrees_with_eval_research(
    web: Web, seeded: Seeded
) -> None:
    t = seeded.reply_task.id
    assert "/eval/research/pair0001" in web.client.get(f"/tasks/{t}").text
    page = web.client.get("/eval/research/pair0001").text
    assert "Draft A" in page and "Draft B" in page
    # Blind: no model, prompt, sources or labels saying which draft used research.
    for hidden in ("m.gguf", "draft.v2", f"Price list {MARK}", "cited", "with research"):
        assert hidden not in page
    a_is_with = page.index(f"WITH research {MARK}") < page.index(f"WITHOUT research {MARK}")
    response: Any = web.post("/eval/research/pair0001", {"score_a": 5, "score_b": 2})
    assert response.headers["location"] == "/eval?note=pair_rated"
    rating = load_pair_ratings(pair_ratings_path(web.settings.evalset_dir))["pair0001"]
    expected = (5, 2) if a_is_with else (2, 5)
    assert (rating.score_with, rating.score_without) == expected
    assert rating.with_shown_first is a_is_with
    # Same file as `assistant eval research`, so its summary sees the page's rating.
    summary = CliRunner().invoke(cli_app, ["eval", "research", "--summary"])
    assert "1 rated" in summary.output
    # No unrated pair left: the task page stops asking, the queue sends you to Eval.
    assert "/eval/research/pair0001" not in web.client.get(f"/tasks/{t}").text
    assert web.client.get("/eval/research").headers["location"] == "/eval?note=no_pairs"


def test_pair_order_is_stable_between_showing_and_saving(web: Web, seeded: Seeded) -> None:
    first = web.client.get("/eval/research/pair0001").text
    assert first == web.client.get("/eval/research/pair0001").text
    assert web.client.get("/eval/research").headers["location"] == "/eval/research/pair0001"
    assert web.client.get("/eval/research/nope").status_code == 404


# -- eval page -------------------------------------------------------------------------------


EVAL_TABLE = [
    ("triage", "recall"),
    ("triage", "precision"),
    ("extract", "labelled tasks found"),
    ("resolve", "verdict accuracy"),
    ("triage", "schema-valid output"),
    ("triage", "median seconds"),
    ("draft", "rated 4 or 5"),
    ("research", "with research > without"),
]


def test_eval_page_shows_every_target_with_value_sample_size_and_result(
    web: Web, seeded: Seeded
) -> None:
    data = web.client.get("/api/summary").json()
    rows = data["eval"]["targets"]
    for stage, metric in EVAL_TABLE:
        assert any(r["stage"] == stage and metric in r["metric"] for r in rows), (stage, metric)
    by = {(r["stage"], r["metric"].split(" (")[0]): r for r in rows}
    recall = by[("triage", "recall")]
    assert (recall["value"], recall["cases"], recall["passed"]) == (1.0, 26, True)
    precision = by[("triage", "precision")]
    assert (precision["value"], precision["passed"]) == (0.688, False)
    assert by[("extract", "labelled tasks found")]["passed"] is None  # not measured
    valid = by[("triage", "schema-valid output")]
    assert (valid["value"], valid["cases"], valid["passed"]) == (1.0, 2, True)  # outage left out
    median = by[("triage", "median seconds per model call")]
    assert (median["value"], median["passed"]) == (2.0, True)
    draft = next(r for r in rows if r["stage"] == "draft")
    assert (draft["value"], draft["cases"], draft["passed"]) == (1.0, 1, True)
    research = next(r for r in rows if r["stage"] == "research")
    assert research["passed"] is None and "not enough pairs" in research["source"]

    page = web.client.get("/eval").text
    for _, metric in EVAL_TABLE:
        assert metric.split(" (")[0].split(" >")[0] in page
    assert "pass" in page and "fail" in page and "not measured" in page
    assert "triage.v2" in page  # the eval run's prompt version, by model and prompt


def test_sent_draft_buckets_and_their_distribution(web: Web, seeded: Seeded) -> None:
    assert [bucket("sent", v) for v in (1.0, 0.9, 0.89, 0.5, 0.49)] == [
        "sent as is",
        "sent as is",
        "lightly edited",
        "lightly edited",
        "rewritten",
    ]
    assert bucket("abandoned", 0.95) == "not used"
    store = web.store()
    try:
        for overlap, status in ((1.0, "sent"), (0.7, "sent"), (0.2, "sent"), (0.1, "abandoned")):
            draft_id = store.conn.execute(
                "INSERT INTO drafts (task_id, body_text, model, prompt, status, created_at, "
                "updated_at, sent_overlap) VALUES (?, 'x', 'm.gguf', 'draft.v2', ?, "
                "'2026-12-07T10:00:00+00:00', '2026-12-07T10:00:00+00:00', ?)",
                (seeded.action_task.id, status, overlap),
            ).lastrowid
            assert draft_id
    finally:
        store.close()
    sent = web.client.get("/api/summary").json()["eval"]["sent_drafts"]
    assert sent["total"] == 4
    assert sent["buckets"] == {
        "sent as is": 1,
        "lightly edited": 1,
        "rewritten": 1,
        "not used": 1,
    }
    (week,) = sent["by_week"]
    assert week["key"] == "2026-W50"  # Monday 2026-12-07 and week["value"] == 0.25
    assert sent["by_model"][0]["key"] == "m.gguf  draft.v2"
    page = web.client.get("/eval").text
    assert "sent as is" in page and "lightly edited" in page and "not used" in page


def test_signals_count_hand_dismissals_not_bulk_ones(web: Web, seeded: Seeded) -> None:
    web.post(f"/tasks/{seeded.action_task.id}/dismiss")
    web.post(f"/tasks/{seeded.reply_task.id}/sources/{seeded.used_hit}")
    signals = web.client.get("/api/summary").json()["eval"]["signals"]
    assert (signals["dismissed_by_hand"], signals["dismissed_in_bulk"]) == (1, 1)
    assert (signals["hits"], signals["hits_cited"], signals["hits_clicked"]) == (2, 1, 1)
    (group,) = [g for g in signals["dismissals_by_model"] if g["key"] == "m.gguf  extract.v2"]
    assert group["counts"] == {"created": 2, "dismissed by hand": 1}


# -- health ----------------------------------------------------------------------------------


@pytest.fixture
def model() -> Iterator[FakeModel]:
    fake = FakeModel(categories={"Ask": "fyi"})
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        yield fake


def test_health_shows_llama_server_down_and_the_queue_drains_after(model: FakeModel) -> None:
    up = [False]
    web = make_web(llm_up=up)
    store = web.store()
    try:
        store_mail(store, mail(subject="Ask", conversation_id="conv-h"))
        page = web.client.get("/health").text
        assert "llama-server is down" in page
        assert web.client.get("/api/summary").json()["health"]["queues"]["triage"] == 1

        model.healthy = False
        identity = UserIdentity(name=ME.name, email=ME.address, role="Ops")
        llm = LLMClient(BASE, identity, recorder=store, http=httpx.Client())
        owner = Owner.build([ME.address], [ME.name])
        assert TriageProcessor(store, llm, owner, compile_patterns(())).run().paused
        assert web.client.get("/api/summary").json()["health"]["queues"]["triage"] == 1

        model.healthy = True
        up[0] = True
        TriageProcessor(store, llm, owner, compile_patterns(())).run()
    finally:
        store.close()
    data = web.client.get("/api/summary").json()["health"]
    assert data["llm_server_ok"] is True and data["queues"]["triage"] == 0
    assert "llama-server is up" in web.client.get("/health").text


def test_health_counts_and_errors_of_the_last_day(web: Web, seeded: Seeded) -> None:
    health = web.client.get("/api/summary").json()["health"]
    assert health["tasks"] == {"drafted": 1, "open": 1, "dismissed": 1}
    assert health["drafts"] == {"created": 1}
    assert health["failed_calls_24h"] == 2
    errors = {(e["stage"], e["error"]) for e in health["errors_24h"]}
    assert ("triage", "transport error: ConnectError") in errors
    page = web.client.get("/health").text
    assert "invalid output: category: literal_error" in page


# -- nothing from mail in the counts-only outputs ---------------------------------------------


@pytest.mark.parametrize("path", ["/api/summary", "/health", "/eval"])
def test_counts_only_outputs_carry_no_mail_content(web: Web, seeded: Seeded, path: str) -> None:
    web.post(f"/tasks/{seeded.reply_task.id}/sources/{seeded.used_hit}")
    web.post(f"/tasks/{seeded.action_task.id}/dismiss")
    text = web.client.get(path).text
    assert MARK not in text.lower()
    assert "partner.example.org" not in text and "@" not in text.replace("&#64;", "")


def test_summary_json_has_only_known_keys(web: Web, seeded: Seeded) -> None:
    """A new field must be added here on purpose, after checking it carries no mail text."""
    data = web.client.get("/api/summary").json()
    assert set(data) == {"generated_at", "health", "eval"}
    assert set(data["health"]) == {
        "llm_server_ok",
        "writes_paused_since",
        "retention_days",
        "last_purge_at",
        "last_purge",
        "llm_server_url",
        "sync",
        "queues",
        "triage",
        "resolve",
        "research",
        "tasks",
        "drafts",
        "errors_24h",
        "todo",
        "todo_lists",
        "failed_calls_24h",
    }
    assert set(data["eval"]) == {
        "targets",
        "draft_quality",
        "sent_drafts",
        "research",
        "signals",
        "eval_runs",
    }
    json.dumps(data)  # plain JSON
