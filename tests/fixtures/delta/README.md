Synthetic Microsoft Graph responses for the Phase 1 sync tests. Every person, address and
message is invented; domains are the reserved example.com / example.org / example.net.

Shapes follow the Microsoft Learn message-delta examples: links look like
`https://graph.microsoft.com/v1.0/me/mailfolders('<id>')/messages/delta?$skiptoken=...`.

A string value `@days_ago:N` is replaced at load time by a timestamp N days before the test's
"now" (tests/graphfake.py), so the fixtures never age out of the backfill window.
