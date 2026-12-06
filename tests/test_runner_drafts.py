"""The polling loop with drafting: fake Graph + fake llama-server + the real pipeline."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
import respx

from assistant.config import DEFAULT_AUTOMATED_SENDER_PATTERNS, UserIdentity
from assistant.db.store import Store
from assistant.graph.client import GraphClient
from assistant.graph.drafts import GraphDrafts
from assistant.graph.mail import GraphMailSource
from assistant.llm.client import LLMClient
from assistant.pipeline.draft import DraftProcessor
from assistant.pipeline.prefilter import Owner, compile_patterns
from assistant.pipeline.resolve import ResolveProcessor
from assistant.pipeline.runner import Runner
from assistant.pipeline.triage import TriageProcessor
from tests.graphfake import ME, FakeGraph
from tests.llmfake import BASE, FakeModel

OWNER = Owner.build([ME["mail"]], [ME["displayName"]])
Q3 = "Send Q3 revenue figures"
DRAFT_ID = "AAMkSynthDraftQ3="


@pytest.fixture
def fakes() -> Iterator[tuple[FakeGraph, FakeModel]]:
    graph = FakeGraph()
    graph.conversations.update({"msg-in-001": "conv-A", "msg-in-005": "conv-E"})
    graph.draft_id_for["msg-in-001"] = DRAFT_ID
    model = FakeModel(
        categories={
            "Q3 revenue figures": "needs_reply",
            "RE: Q3 revenue figures": "needs_reply",
            "Budget sign-off": "action_for_me",
        },
        tasks={
            "Q3 revenue figures": [{"title": Q3, "kind": "both"}],
            "RE: Q3 revenue figures": [{"title": "Add the western region", "kind": "reply"}],
            "Budget sign-off": [{"title": "Confirm budget sign-off", "kind": "reply"}],
        },
    )
    with respx.mock(assert_all_called=False) as router:
        graph.install(router)
        model.install(router)
        yield graph, model


def make_runner(store: Store, graph: FakeGraph) -> Runner:
    client = GraphClient(
        lambda: "synthetic-token",
        http=httpx.Client(),
        is_owned_draft=store.owns_draft,
        sleep=lambda s: None,
    )
    llm = LLMClient(
        BASE,
        UserIdentity(name="Jordan Sample", email=ME["mail"], role="Ops"),
        recorder=store,
        http=httpx.Client(),
    )
    return Runner(
        store=store,
        source=GraphMailSource(client),
        processor=TriageProcessor(
            store, llm, OWNER, compile_patterns(DEFAULT_AUTOMATED_SENDER_PATTERNS)
        ),
        resolver=ResolveProcessor(store, llm),
        drafter=DraftProcessor(store, llm, outlook=GraphDrafts(client), category="AI draft"),
        owner=OWNER,
        backfill_days=14,
        clock=lambda: graph.now,
        sleep=lambda s: None,
    )


def test_first_cycle_drafts_each_reply_thread(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, _ = fakes
    result = make_runner(store, graph).cycle()
    assert result.drafts is not None
    assert (result.drafts.created, result.drafts.pushed) == (2, 2)
    assert sorted(d.reply_to for d in graph.drafts.values()) == ["msg-in-001", "msg-in-005"]
    assert {t.task.status for t in store.list_tasks()} == {"drafted"}
    # Every write was a createReplyAll or a PATCH of one of those drafts.
    for request in graph.writes():
        assert request.url.path.endswith("/createReplyAll") or (
            request.method == "PATCH" and request.url.path.rsplit("/", 1)[-1] in graph.drafts
        )


def test_follow_up_refreshes_the_thread_draft_and_covers_its_new_task(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, _ = fakes
    runner = make_runner(store, graph)
    runner.cycle()
    second = runner.cycle()  # Alex's follow-up in conv-A asks for the western region too
    assert second.drafts is not None
    assert (second.drafts.created, second.drafts.refreshed) == (0, 1)
    assert len(graph.posts()) == 2  # still one draft per thread
    draft = store.live_draft_for_conversation("conv-A")
    assert draft is not None and draft.graph_draft_id == DRAFT_ID
    assert draft.based_on_message_id == "msg-in-007"
    assert len(draft.task_ids) == 2
    assert graph.drafts[DRAFT_ID].reply_to == "msg-in-001"  # the quote stays where it was


def test_sending_the_draft_closes_its_task_within_one_cycle(
    store: Store, fakes: tuple[FakeGraph, FakeModel]
) -> None:
    graph, model = fakes
    graph.pages[("sentitems", "sent-round-1")] = "delta/sentitems_draft_sent.json"
    model.verdicts[Q3] = ("yes", "Figure given.")
    runner = make_runner(store, graph)

    runner.cycle()
    draft = store.live_draft_for_conversation("conv-A")
    assert draft is not None and draft.graph_draft_id == DRAFT_ID
    (q3,) = [i.task for i in store.list_tasks() if i.task.title == Q3]

    # Next cycle: your sent draft arrives in Sent Items with the draft's id.
    second = runner.cycle()

    assert (second.resolve.judged, second.resolve.closed) == (1, 1)
    assert store.get_draft_status(draft.id) == "sent"
    closed = store.get_task(q3.id)
    assert closed is not None
    assert (closed.status, closed.resolved_by_message_id) == ("done", DRAFT_ID)
    # Alex's follow-up came after your reply, so its task gets a fresh draft of its own.
    assert second.drafts is not None and second.drafts.created == 1
    assert len(graph.posts()) == 3
