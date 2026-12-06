Synthetic Microsoft Graph responses for the Phase 1 sync tests. Every person, address and
message is invented; domains are the reserved example.com / example.org / example.net.

Shapes follow the Microsoft Learn message-delta examples: links look like
`https://graph.microsoft.com/v1.0/me/mailfolders('<id>')/messages/delta?$skiptoken=...`.

A string value `@days_ago:N` (or `@hours_ago:N`) is replaced at load time by a timestamp N days
(or hours) before the test's "now" (tests/graphfake.py), so the fixtures never age out of the
backfill window.

`sentitems_round2.json` is not in the default page set: tests that need your reply to the Q3
thread add it themselves.

`sentitems_draft_sent.json` is the reply draft for the Q3 thread after you sent it: its id is
the draft's immutable id, which survives the move from Drafts to Sent Items. Phase 3 tests set
the fake's `draft_id_for` so the draft gets that id.
