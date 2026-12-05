"""Delta sync: paging, resume, partial updates, removed items, throttling, resets, unique bodies.

Runs the real GraphMailSource and GraphClient (allow-list included) against a fake Graph.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import httpx
import pytest
import respx

from assistant.db.store import NewTask, Store, SyncState
from assistant.graph.client import GraphClient, GraphError
from assistant.graph.mail import GraphMailSource, html_to_text, parse_message, prefer_header
from assistant.pipeline.prefilter import Owner
from assistant.pipeline.sync import sync_all, sync_folder
from tests.graphfake import ME, FakeGraph, error_response, fail_once, token_is

OWNER = Owner.build([ME["mail"], ME["userPrincipalName"]], [ME["displayName"]])
FIRST_ROUND = {f"msg-in-00{n}" for n in range(1, 7)} | {"msg-out-001"}


class Sleeps(list[float]):
    def __call__(self, seconds: float) -> None:
        self.append(seconds)


@pytest.fixture
def graph() -> Iterator[FakeGraph]:
    fake = FakeGraph()
    with respx.mock(assert_all_called=False) as router:
        fake.install(router)
        yield fake


def make_source(sleeps: Sleeps | None = None, **kwargs: object) -> GraphMailSource:
    client = GraphClient(
        lambda: "synthetic-token",
        http=httpx.Client(),
        sleep=sleeps if sleeps is not None else Sleeps(),
    )
    return GraphMailSource(client, **kwargs)  # type: ignore[arg-type]


def since(graph: FakeGraph) -> object:
    return graph.now - timedelta(days=14)


def ids(store: Store) -> set[str]:
    return {r["id"] for r in store.conn.execute("SELECT id FROM messages")}


def row(store: Store, message_id: str) -> dict:
    return dict(store.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


# -- first sync ------------------------------------------------------------------------------


def test_first_sync_follows_pages_and_stores_delta_link(store: Store, graph: FakeGraph) -> None:
    results = sync_all(store, make_source(), OWNER, since=since(graph))

    assert ids(store) == FIRST_ROUND
    inbox, sent = results
    assert (inbox.pages, inbox.inserted, inbox.removed) == (2, 6, 0)
    assert (sent.pages, sent.inserted) == (1, 1)
    state = store.get_sync_state("inbox")
    assert state is not None and state.delta_link is not None
    assert state.delta_link.endswith("$deltatoken=inbox-round-1")
    assert store.get_sync_state("sentitems").delta_link.endswith("$deltatoken=sent-round-1")


def test_first_request_selects_fields_filters_by_date_and_sends_prefer(
    store: Store, graph: FakeGraph
) -> None:
    start = since(graph)
    sync_folder(store, make_source(), "inbox", OWNER, since=start)

    folder_lookup = graph.requests[0]
    assert folder_lookup.url.path == "/v1.0/me/mailFolders/inbox"
    first, second = graph.delta_requests()
    assert first.url.path == "/v1.0/me/mailFolders/AAMkSyntheticInbox0=/messages/delta"
    select = first.url.params["$select"].split(",")
    assert {"conversationId", "receivedDateTime", "uniqueBody", "webLink", "from"} <= set(select)
    assert first.url.params["$filter"] == f"receivedDateTime ge {start:%Y-%m-%dT%H:%M:%SZ}"
    prefer = first.headers["Prefer"]
    assert 'IdType="ImmutableId"' in prefer
    assert 'outlook.body-content-type="text"' in prefer
    assert "odata.maxpagesize=50" in prefer
    # The next link is followed verbatim: no re-added $select or $filter.
    assert second.url.params["$skiptoken"] == "inbox-page-2"
    assert "$filter" not in second.url.params


def test_directions_and_queues(store: Store, graph: FakeGraph) -> None:
    sync_all(store, make_source(), OWNER, since=since(graph))
    inbound = row(store, "msg-in-001")
    assert (inbound["direction"], inbound["triage_status"], inbound["resolve_status"]) == (
        "in",
        "pending",
        None,
    )
    sent = row(store, "msg-out-001")
    assert (sent["direction"], sent["triage_status"], sent["resolve_status"]) == (
        "out",
        "skipped",
        "pending",
    )
    # Sent to yourself, found in the Inbox: stored as out, address matched case-insensitively.
    self_note = row(store, "msg-in-006")
    assert (self_note["direction"], self_note["triage_status"]) == ("out", "skipped")
    assert row(store, "msg-in-002")["message_kind"] == "meeting_request"


def test_html_body_is_converted_and_missing_unique_body_fetched(
    store: Store, graph: FakeGraph
) -> None:
    sync_all(store, make_source(), OWNER, since=since(graph))
    msg = row(store, "msg-in-004")
    assert msg["body_text"] == "Team,\n\nRelease notes for 4.2 are attached & published."
    assert msg["unique_body_text"] == "Team,\nRelease notes for 4.2 are attached & published."
    fetches = [r for r in graph.requests if r.url.path == "/v1.0/me/messages/msg-in-004"]
    assert len(fetches) == 1 and fetches[0].url.params["$select"] == "uniqueBody"
    # Every other message had its unique body in the delta response: no extra fetches.
    assert all(
        "/me/messages/" not in r.url.path or "msg-in-004" in r.url.path for r in graph.requests
    )


def test_unique_body_off_in_delta_select(store: Store, graph: FakeGraph) -> None:
    sync_folder(store, make_source(select_unique_body=False), "inbox", OWNER, since=since(graph))
    first = graph.delta_requests()[0]
    assert "uniqueBody" not in first.url.params["$select"].split(",")


# -- later rounds ----------------------------------------------------------------------------


def test_incremental_round_updates_removes_and_ignores_old(store: Store, graph: FakeGraph) -> None:
    source = make_source()
    sync_all(store, source, OWNER, since=since(graph))
    store.commit_triage("msg-in-001", status="done", category="needs_reply", triage_json={})
    store.commit_triage(
        "msg-in-003",
        status="done",
        category="needs_reply",
        triage_json={},
        tasks=[NewTask("Check the build", "", "action", "Build Bot", None, None)],
    )

    inbox, _ = sync_all(store, source, OWNER, since=since(graph))

    assert (inbox.inserted, inbox.updated, inbox.removed, inbox.ignored_old) == (1, 1, 1, 1)
    # Partial update (only isRead): nothing cleared, triage state untouched.
    first = row(store, "msg-in-001")
    assert first["subject"] == "Q3 revenue figures"
    assert first["triage_status"] == "done"
    assert first["body_text"].startswith("Hi Jordan")
    # Removed: flagged, never deleted, and its task survives.
    removed = row(store, "msg-in-003")
    assert removed["removed"] == 1
    assert store.tasks_in_conversation("conv-C")[0].title == "Check the build"
    # New message in an existing conversation.
    assert row(store, "msg-in-007")["triage_status"] == "pending"
    # A read-flag change on two-month-old mail was fetched, then ignored (outside backfill),
    # and a partial item for a message that no longer exists was skipped.
    assert "msg-in-old" not in ids(store)
    assert "msg-in-gone" not in ids(store)
    assert store.get_sync_state("inbox").delta_link.endswith("$deltatoken=inbox-round-2")


def test_reappearing_message_is_no_longer_removed(store: Store, graph: FakeGraph) -> None:
    source = make_source()
    sync_all(store, source, OWNER, since=since(graph))
    store.mark_removed("inbox", ["msg-in-001"])
    graph.pages[("inbox", "inbox-round-1")] = "delta/inbox_page1.json"
    graph.pages[("inbox", "inbox-page-2")] = "delta/inbox_page2.json"
    sync_folder(store, source, "inbox", OWNER, since=since(graph))
    assert row(store, "msg-in-001")["removed"] == 0


def test_replaying_a_round_creates_no_duplicates(store: Store, graph: FakeGraph) -> None:
    source = make_source()
    sync_all(store, source, OWNER, since=since(graph))
    store.commit_triage("msg-in-001", status="done", category="fyi", triage_json={})
    # Lose the stored link (as if the process died before writing it) and sync again.
    store.set_sync_state(SyncState("inbox", None, None))
    inbox = sync_folder(store, source, "inbox", OWNER, since=since(graph))
    assert (inbox.inserted, inbox.updated) == (0, 6)
    assert ids(store) == FIRST_ROUND
    assert row(store, "msg-in-001")["triage_status"] == "done"


# -- failures --------------------------------------------------------------------------------


def test_crash_mid_paging_keeps_committed_pages_and_old_link(
    store: Store, graph: FakeGraph
) -> None:
    graph.overrides.append(fail_once(token_is("inbox-page-2"), error_response(500)))
    with pytest.raises(GraphError):
        sync_folder(store, make_source(), "inbox", OWNER, since=since(graph))
    assert ids(store) == {"msg-in-001", "msg-in-002", "msg-in-003"}
    assert store.get_sync_state("inbox") is None  # no link stored for a half-finished round

    inbox = sync_folder(store, make_source(), "inbox", OWNER, since=since(graph))
    assert (inbox.inserted, inbox.updated) == (3, 3)
    assert ids(store) == FIRST_ROUND - {"msg-out-001"}
    assert store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 6


def test_throttled_page_is_retried_after_retry_after(store: Store, graph: FakeGraph) -> None:
    graph.overrides.append(
        fail_once(
            token_is("inbox-page-2"),
            error_response(429, "graph_throttled.json", **{"Retry-After": "3"}),
        )
    )
    sleeps = Sleeps()
    inbox = sync_folder(store, make_source(sleeps), "inbox", OWNER, since=since(graph))
    assert sleeps == [3.0]
    assert inbox.inserted == 6
    assert len(graph.delta_requests()) == 3  # page 1, page 2 throttled, page 2 again


@pytest.mark.parametrize(
    "response",
    [error_response(410), error_response(400, "delta/sync_state_not_found.json")],
    ids=["410-gone", "syncStateNotFound"],
)
def test_expired_delta_link_triggers_full_resync(
    store: Store, graph: FakeGraph, response: httpx.Response
) -> None:
    source = make_source()
    sync_folder(store, source, "inbox", OWNER, since=since(graph))
    graph.overrides.append(fail_once(token_is("inbox-round-1"), response))

    result = sync_folder(store, source, "inbox", OWNER, since=since(graph))

    assert result.reset is True
    assert (result.inserted, result.updated) == (0, 6)
    assert store.get_sync_state("inbox").delta_link.endswith("$deltatoken=inbox-round-1")
    assert len(ids(store)) == 6


def test_error_on_first_request_is_not_treated_as_reset(store: Store, graph: FakeGraph) -> None:
    graph.overrides.append(
        fail_once(lambda r: "/messages/delta" in r.url.path, error_response(410))
    )
    with pytest.raises(GraphError):
        sync_folder(store, make_source(), "inbox", OWNER, since=since(graph))


# -- parsing ---------------------------------------------------------------------------------


def test_parse_partial_message_keeps_absent_fields_none() -> None:
    msg = parse_message({"id": "m1", "isRead": True})
    assert msg.id == "m1"
    assert (msg.conversation_id, msg.subject, msg.to, msg.sender, msg.kind) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert not msg.is_complete


@pytest.mark.parametrize(
    ("item", "kind"),
    [
        ({"@odata.type": "#microsoft.graph.message"}, "message"),
        ({"@odata.type": "#microsoft.graph.eventMessageRequest"}, "meeting_request"),
        ({"@odata.type": "#microsoft.graph.eventMessageResponse"}, "meeting_response"),
        (
            {
                "@odata.type": "#microsoft.graph.eventMessage",
                "meetingMessageType": "meetingCancelled",
            },
            "meeting_cancel",
        ),
        ({"@odata.type": "#microsoft.graph.calendarSharingMessage"}, "other"),
        ({"meetingMessageType": "meetingDeclined"}, "meeting_response"),
    ],
)
def test_message_kind(item: dict, kind: str) -> None:
    assert parse_message({"id": "m1", **item}).kind == kind


def test_sender_prefers_from_over_sender() -> None:
    msg = parse_message(
        {
            "id": "m1",
            "from": {"emailAddress": {"name": "Boss", "address": "boss@example.com"}},
            "sender": {"emailAddress": {"name": "Assistant", "address": "pa@example.com"}},
        }
    )
    assert msg.sender is not None and msg.sender.address == "boss@example.com"


def test_html_to_text() -> None:
    html = (
        "<div>Hi&nbsp;Jordan,<br>Line two</div><style>x{}</style>"
        "<p>Q&amp;A</p><script>bad()</script>"
    )
    assert html_to_text(html) == "Hi Jordan,\nLine two\n\nQ&A"


def test_prefer_header() -> None:
    assert prefer_header() == 'IdType="ImmutableId", outlook.body-content-type="text"'
    assert prefer_header(page_size=10).endswith(", odata.maxpagesize=10")
