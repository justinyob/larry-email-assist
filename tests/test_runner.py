"""The polling loop end to end: fake Graph + fake llama-server + real pipeline."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
import respx

from assistant.config import DEFAULT_AUTOMATED_SENDER_PATTERNS, UserIdentity
from assistant.db.store import Store, SyncState
from assistant.graph.client import GraphClient
from assistant.graph.mail import GraphMailSource
from assistant.llm.client import LLMClient
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.resolve import ResolveProcessor
from assistant.pipeline.runner import CycleResult, Runner
from assistant.pipeline.triage import TriageProcessor
from tests.builders import mail, store_mail
from tests.graphfake import ME, FakeGraph, error_response, fail_once, token_is
from tests.llmfake import BASE, FakeModel

OWNER = Owner.build([ME["mail"]], [ME["displayName"]])


@pytest.fixture
def fakes() -> Iterator[tuple[FakeGraph, FakeModel]]:
    graph = FakeGraph()
    model = FakeModel(
        categories={
            "Q3 revenue figures": "needs_reply",
            "RE: Q3 revenue figures": "needs_reply",
            "Budget sign-off": "action_for_me",
        },
        tasks={
            "Q3 revenue figures": [{"title": "Send Q3 revenue figures", "kind": "both"}],
            "RE: Q3 revenue figures": [{"title": "Add the western region", "kind": "action"}],
            "Budget sign-off": [{"title": "Confirm budget sign-off", "kind": "reply"}],
        },
    )
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        model.install(router)
        yield graph, model


def make_runner(store: Store, graph: FakeGraph, sleeps: list[float]) -> Runner:
    client = GraphClient(lambda: "synthetic-token", http=httpx.Client(), sleep=lambda s: None)
    llm = LLMClient(
        BASE,
        UserIdentity(name="Jordan Sample", email=ME["mail"], role="Ops"),
        recorder=store,
        http=httpx.Client(),
    )
    processor = TriageProcessor(
        store, llm, OWNER, compile_patterns(DEFAULT_AUTOMATED_SENDER_PATTERNS)
    )
    return Runner(
        store=store,
        source=GraphMailSource(client),
        processor=processor,
        resolver=ResolveProcessor(store, llm),
        owner=OWNER,
        backfill_days=14,
        clock=lambda: graph.now,
        sleep=sleeps.append,
    )


def test_cycles_sync_triage_and_go_quiet(store: Store, fakes: tuple[FakeGraph, FakeModel]) -> None:
    graph, model = fakes
    # Round 1 is the first sync; round 2 brings one follow-up; round 3 has no changes.
    sleeps: list[float] = []
    results: list[CycleResult] = []
    make_runner(store, graph, sleeps).run(120, max_cycles=3, on_cycle=results.append)

    assert sleeps == [120, 120]
    first, second, third = (r.triage for r in results)
    # 7 synced. Sent item and self-note are stored as out (never queued); meeting and cc-only
    # are skipped by rule; Q3 figures, budget sign-off and the no-reply build mail go to the
    # model (no sender is skipped by default).
    assert (first.prefiltered, first.triaged, first.tasks_created) == (2, 3, 2)
    assert (second.triaged, second.tasks_created) == (1, 1)
    assert (third.triaged, third.prefiltered) == (0, 0)
    stages = [c.stage for c in model.calls]
    assert stages.count("triage") == 4 and stages.count("extract") == 3
    # Two outbound messages in round 1: your reply in conv-B, whose only inbound message is a
    # meeting invite (no tasks), and a note to yourself found in the Inbox. Neither needs the
    # resolver model.
    assert (results[0].resolve.checked, results[0].resolve.skipped) == (2, 2)
    assert "resolve" not in stages

    titles = sorted(t.task.title for t in store.list_tasks())
    assert titles == [
        "Add the western region",
        "Confirm budget sign-off",
        "Send Q3 revenue figures",
    ]


def test_sync_failure_still_processes_the_queue(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, _ = fakes
    graph.overrides.append(
        fail_once(lambda r: "/messages/delta" in r.url.path, error_response(500))
    )
    row = store_mail(store, mail(subject="Q3 revenue figures"))
    sleeps: list[float] = []
    result = make_runner(store, graph, sleeps).cycle()
    assert result.sync_error is not None and "500" in result.sync_error
    assert result.triage.triaged == 1
    assert store.get_message(row.id).triage_status == "done"


def test_llm_outage_pauses_processing_but_not_sync(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    model.healthy = False
    runner = make_runner(store, graph, [])
    result = runner.cycle()
    assert result.triage.paused is True
    assert sum(r.inserted for r in result.sync) == 7
    assert store.triage_status_counts()["pending"] == 3

    model.healthy = True
    second = runner.cycle().triage
    # Two of the three queued, plus the round-2 follow-up. The third (the build mail) was deleted
    # in round 2 before it was triaged, so it is skipped as removed.
    assert (second.triaged, second.prefiltered) == (3, 1)


def test_link_expiring_during_resync_does_not_stop_the_loop(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, _ = fakes
    store.set_sync_state(
        SyncState(
            "inbox",
            "https://graph.microsoft.com/v1.0/me/mailfolders('AAMkSyntheticInbox0=')/messages/delta?$deltatoken=expired",
            None,
        )
    )
    graph.overrides.append(fail_once(token_is("expired"), error_response(410)))
    graph.overrides.append(fail_once(token_is("inbox-page-2"), error_response(410)))
    result = make_runner(store, graph, []).cycle()
    assert result.sync_error is not None and "DeltaReset" in result.sync_error


def test_reply_in_sent_items_closes_its_task_within_one_cycle(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    graph.pages[("sentitems", "sent-round-1")] = "delta/sentitems_round2.json"
    model.verdicts["Send Q3 revenue figures"] = ("yes", "Figures sent with a breakdown.")
    runner = make_runner(store, graph, [])

    runner.cycle()
    (q3,) = [i.task for i in store.list_tasks() if i.task.title == "Send Q3 revenue figures"]

    # Next cycle: Alex's follow-up arrives in the Inbox, and your reply (sent an hour ago, before
    # the follow-up) arrives in Sent Items.
    second = runner.cycle()
    assert (second.resolve.judged, second.resolve.closed) == (1, 1)
    closed = store.get_task(q3.id)
    assert closed is not None
    assert (closed.status, closed.resolved_by_message_id) == ("done", "msg-out-002")
    # The follow-up's task arrived after the reply, so the reply was not judged against it.
    (call,) = model.stage_calls("resolve")
    assert call.payload["task"]["title"] == "Send Q3 revenue figures"
    assert call.payload["request"]["message_id"] == "msg-in-001"
    assert call.payload["reply"]["body"].startswith("Hi Alex, northern region")
    assert sorted(i.task.title for i in store.list_tasks()) == [
        "Add the western region",
        "Confirm budget sign-off",
    ]

    calls = len(model.calls)
    third = runner.cycle()
    assert (third.resolve.checked, third.resolve.judged) == (0, 0)
    assert len(model.calls) == calls
