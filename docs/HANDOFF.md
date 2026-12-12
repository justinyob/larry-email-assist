# Handoff: development moves to the production machine (2026-12-12)

Development so far ran on a Linux dev box with synthetic data only. From here it continues in
Claude Code on the production machine (Windows, RTX 2000 Ada 16 GB), next to the real mailbox.
Read CLAUDE.md first, especially "Production machine". Delete this file once Phase 3 closes and
anything still relevant is in PLAN.md.

## Where things stand

- Phases 0, 1 and 2 are closed in PLAN.md. Phase 2's resolver-accuracy item is optional and
  deferred by the user's decision (2026-12-12).
- Phase 3 (reply drafts) is closed in PLAN.md (2026-12-12), with how each Done-when item was
  verified. The follow-up refresh item rests on fixture tests by the user's decision: there was
  no colleague to send a test follow-up.
- On Windows: `uv run pytest` (412 passed), `uv run ruff check` and `uv run ruff format --check`
  pass. `whoami` shows the mailbox owner. `llm-check`: 20/20 on every stage, first attempt.
- Production model: Qwen3.5-9B Q4_K_M, `{"enable_thinking": false}`.

## What the 2026-12-12 catch-up showed

`assistant run` had synced but not processed mail since 2026-12-06: the follow-ups and sent
replies were queued, not missed. `run --once --push-limit 0` then reported: 208 triaged by
model, 123 tasks; check-off 26 sent replies, 11 closed, 10 partial; drafts 31 new, 0 refreshed,
6 edited by you.

- The six drafts with a follow-up had all been edited by the user, so they were correctly
  flagged and left alone (no refresh, no second draft). `assistant redraft` asks for new ones.
- Two drafts sent as-is were matched by their Outlook id and marked sent; one closed its task.
- **The 31 new drafts wait in `creating` without an Outlook id.** The next `run` without
  `--push-limit` writes all 31 into Outlook. Use a small `--push-limit` to let them in slowly.

Risks still to watch in live use:

- A draft flagged "edited by you" that nobody touched would mean Outlook changes `changeKey`
  by itself; drafts would then stop being refreshed.
- A draft deleted in Outlook is only noticed at the next follow-up or `redraft`.
- A follow-up's quote stays on the message the draft was first created on.

## Decisions made with the user

- Reply-all for every draft (PLAN.md Open decisions, 2026-12-06).
- Approval requests (help-desk and approval portals) are not tasks: their sender addresses,
  plus `no[-_.]?reply` and `do[-_.]?not[-_.]?reply`, are in ASSISTANT_AUTOMATED_SENDER_PATTERNS
  in .env, so that mail is skipped before triage. Triage-eval recall will drop for any of it
  labelled action_for_me. `extract.v2` also makes link/button/portal responses `action` tasks.
- The 14-day backfill was cleared with `dismiss --before`. Ratings already given were kept.
- App permissions: six Delegated Microsoft Graph permissions with admin consent (User.Read,
  Mail.Read, Mail.ReadWrite, offline_access, openid, profile). They had been Application
  permissions, which made sign-in stop at "admin approval required" (fixed 2026-12-12).

## Working agreements

- PLAN.md is the source of truth. One phase at a time; don't start Phase 4 unasked.
- Branch first. Ask before each commit, each push and each merge; approval for one doesn't
  carry to the next. PRs so far are squash-merged with the branch deleted.
- Run `uv run pytest`, `uv run ruff check` and `uv run ruff format --check` before declaring
  work done.
- The user prefers a recommendation over a list of options, and plain wording.

## Next

1. Decide how the 31 queued drafts reach Outlook (see above).
2. Fold what is still relevant here into PLAN.md and delete this file, as planned.
3. Phase 4 only when the user asks.
