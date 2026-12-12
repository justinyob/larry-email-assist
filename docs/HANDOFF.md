# Handoff: development moves to the production machine (2026-12-12)

Development so far ran on a Linux dev box with synthetic data only. From here it continues in
Claude Code on the production machine (Windows, RTX 2000 Ada 16 GB), next to the real mailbox.
Read CLAUDE.md first, especially "Production machine". Delete this file once Phase 3 closes and
anything still relevant is in PLAN.md.

## Where things stand

- Phases 0, 1 and 2 are closed in PLAN.md. Phase 2's resolver-accuracy item is optional and
  deferred by the user's decision (2026-12-12).
- Phase 3 (reply drafts) is merged and running with `ASSISTANT_DRAFTS_TO_OUTLOOK=true`. Its five
  Done-when boxes are still unticked; they get ticked together in one PR, with how each was
  verified:

| Item | Status | Evidence |
|---|---|---|
| Draft in Outlook, threaded, quote intact | Met | 39 drafts written 2026-12-06; checked in Outlook: threaded, quote intact, the user not among recipients |
| No send path; allow-list test passes | Met | Fixture tests |
| A follow-up refreshes the draft without a second one | **Owed** | None yet (see below) |
| Sending the draft closes the task through Phase 2 | **Owed** | None yet (see below) |
| Draft quality meets the target | Met | `eval rate --summary`: 27 ratings, 0.704 rated 4-5 (target 0.60), mean 3.85; scores 1:6 2:1 3:1 4:2 5:17; Qwen3.5-9B Q4_K_M, draft.v2 |

- `llm-check --stage draft --stage extract`: 20/20 each, first attempt (median 2.2 s and 3.1 s).
- Production model: Qwen3.5-9B Q4_K_M, `{"enable_thinking": false}`.

## Open investigation: no refresh and no send observed

`assistant run` was not polling between 2026-12-06 and 2026-12-12. A counts query after that
showed: drafts 15 abandoned, 40 created; 0 refreshed after a follow-up; 0 flagged edited; 0
threads with two live drafts; 0 tasks closed by a sent draft. Not yet known whether the
catch-up cycle (`run --once --push-limit 0`) ran first, whether any follow-up arrived in a
drafted thread, or whether the user sent any draft. A diagnostic query was drafted for this
(last sync per folder, abandoned drafts by note, live Outlook drafts with or without an active
task, follow-ups by triage status, sent mail in drafted threads, sent messages whose id is a
draft's id). Rebuild it under the CLAUDE.md rules. If simply nothing happened, the quickest
evidence is a deliberate test: a colleague replies in a drafted thread (expect `1 refreshed`),
and the user sends one draft (expect `check-off: ... 1 closed`).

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

## First steps on the production machine

1. `uv run pytest` and `uv run ruff check`. The suite has only run on Linux so far; known
   Windows issues were fixed, but expect to fix any others first.
2. `uv run assistant whoami` must print the mailbox owner.
3. Pick up the open investigation above.
