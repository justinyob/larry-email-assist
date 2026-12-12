# larry-email-assist

Email assistant for Larry, built on a local LLM. It watches one Microsoft 365 mailbox, turns
incoming asks into a to-do list, and drafts replies for review. All inference runs on a local
`llama-server`, so no mail content reaches a cloud model. The build plan and source of truth is
[docs/PLAN.md](docs/PLAN.md).

**Status:** Phases 0 to 2 are done (read-only sync of Inbox and Sent Items, prefilter, triage
and task extraction, task list, triage eval, check-off from Sent Items; the resolver eval is
optional and deferred). Phase 3 (reply drafts) is built and waiting for its last checks on the
work machine (docs/DEPLOY.md, step 10).

## Safety properties

- The token never carries `Mail.Send`, so it cannot send mail whatever the code does.
- Every Graph request passes a method + path allow-list before a token is fetched
  (`src/assistant/graph/allowlist.py`). The only writes allowed are createReply,
  createReplyAll, PATCH on a draft this tool created, and To Do task create and update.
  send, sendMail, reply, replyAll, forward, move, copy, DELETE and `$batch` are refused.
- The LLM client only talks to a loopback URL. Mail content goes only in the user turn,
  JSON-encoded inside nonce-tagged `DATA` markers. It never goes in a system prompt.
- `data/` (database, token cache, logs), `models/` and `.env` are git-ignored.
- Phases 1 and 2 are read-only against Microsoft 365. Phase 3 adds `Mail.ReadWrite` for reply
  drafts, and its only writes are createReplyAll and a PATCH of a draft whose id is recorded in
  the local `drafts` table. Drafts stay local until you set `ASSISTANT_DRAFTS_TO_OUTLOOK=true`.
  A draft you edited in Outlook is never overwritten, and nothing is ever sent.
- Phase 4 (research) only reads: `POST /search/query` and a GET of a mail search hit. It is off
  until `ASSISTANT_RESEARCH_SOURCES` lists sources; `chat` adds `Chat.Read` and
  `ChannelMessage.Read.All`, and `file` adds
  `Files.Read.All`. Search hits are untrusted data, delimited like mail.
- Phase 5a's review page (`assistant web`) listens on 127.0.0.1 only and refuses any other
  `Host` (DNS rebinding). Every action is a POST that needs a same-origin `Origin` header and a
  form token tied to the session cookie; GET changes nothing. Pages run no script, escape all
  mail text, follow only https links from mail and search, and can't be framed or cached.
- `assistant pause` (Phase 5c) refuses every Microsoft 365 write in the Graph client, before a
  token is fetched, until `assistant resume`.
- Phase 5b's To Do sync is off until `ASSISTANT_TODO_SYNC=true`, which adds `Tasks.ReadWrite`
  to the next sign-in. It creates tasks only in the list you made (by name, default
  `Assistant`) and updates only tasks it created there; it never creates lists or deletes
  anything. What it sends: task title, requester, question, detail, due date and an Outlook
  link, never the mail body.

## Setup

Deploying to the work machine: see **[docs/DEPLOY.md](docs/DEPLOY.md)** (full steps, VRAM tuning,
troubleshooting). The summary below is for development.

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                          # Windows / macOS
uv sync --extra linux-keyring    # Linux: encrypted token cache through libsecret (needs gnome-keyring)
cp .env.example .env             # then fill in tenant id, client id, your name / address / role
```

### Entra app registration

Single-tenant public client, redirect URI `http://localhost` (Mobile and desktop platform).
Microsoft Graph API permissions, all of type **Delegated**, with admin consent granted:
`User.Read`, `Mail.Read`, `Mail.ReadWrite`, `offline_access`, `openid` and `profile`. Never
`Mail.Send`, and never *Application* permissions: an Application `Mail.ReadWrite` reaches every
mailbox in the tenant, and this public client can't use it anyway, so sign-in then stops at
"admin approval required". The code asks only for the first three. MSAL adds `openid`,
`profile` and `offline_access` to every sign-in itself (and raises an error if code passes
them), so they must be on the registration and consented too. If you want `--device-code`
sign-in, also turn on **Allow public client flows**. Some tenants block device-code sign-in
with Conditional Access.

### llama-server

```sh
llama-server -m models/<model>.gguf --host 127.0.0.1 --port 8080 -ngl 99 -c 16384 -np 1 --jinja
```

Checked against `llama-server --help` (build b13019): every flag exists. The default port is
9931, so `--port 8080` must stay explicit. `--jinja` is on by default. Without `-np 1` the slot
count is automatic.

**Reasoning models.** Thinking is returned in `reasoning_content`, and the JSON grammar is only
applied after it ends. A thinking model can therefore use the whole `max_tokens` budget and
return empty content. `llm-check` reports this as
`finish_reason=length: reasoning used the whole token budget`. Fix it per model with
`ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS`:

| Model family | Setting |
| --- | --- |
| Gemma 4 | `{"enable_thinking": false}` (verified). The model card says thinking is off by default, but llama-server's template turns it on. |
| Qwen3.5 | `{"enable_thinking": false}` (verified on Qwen3.5-27B; the `.env.example` default) |
| gpt-oss | `{"reasoning_effort": "low"}`, plus `ASSISTANT_LLM_EXTRA_MAX_TOKENS=1024` (not verified). It always reasons; on the RTX 2000 that gave a median of about 18 s per call. |

You can also start the server with `--reasoning off` or `--reasoning-budget N` (from `--help`).

## Commands

```sh
uv run assistant whoami                  # browser sign-in on first run, then prints name <address>
uv run assistant whoami --device-code    # device-code sign-in instead
uv run assistant llm-check               # 20 runs x 5 stage schemas on synthetic input
uv run assistant llm-check --bench       # also prompt / generation tokens per second (~2,000-token prompt)
uv run assistant llm-check --bench-only --bench-tokens 2000 --bench-runs 3
```

Phase 1:

```sh
uv run assistant sync                    # fetch new mail once (no model calls)
uv run assistant run                     # loop: sync, triage, extract tasks; every 120 s
uv run assistant run --once              # one cycle
uv run assistant run --once --retry-errors   # also re-queue messages whose triage failed
uv run assistant run --once --requeue-rule automated   # re-triage mail a prefilter rule skipped
uv run assistant tasks                   # open tasks: requester, subject, age, Outlook link
uv run assistant tasks --all             # include done and dismissed
uv run assistant done 12                 # close task #12 by hand
uv run assistant dismiss 12              # not a real task
uv run assistant eval label              # confirm or correct stored predictions (data/evalset/)
uv run assistant eval label --blind      # label without seeing the prediction
uv run assistant eval run                # triage recall/precision against your labels
```

Phase 2:

```sh
uv run assistant run --once              # the cycle now also checks your sent replies
uv run assistant reopen 12               # undo a wrong closure (logged for the resolve eval)
uv run assistant reopen 12 --verdict no  # ...when the reply did not address the task at all
uv run assistant eval label --stage resolve   # confirm or correct the resolver's verdicts
uv run assistant eval run --stage resolve     # resolver verdict accuracy against your labels
```

How Phase 1 works:

- **Sync** runs a Graph delta query per folder (Inbox, Sent Items). The first sync fetches
  `ASSISTANT_BACKFILL_DAYS` (14) days. Each page commits on its own, and the delta link is stored
  with the last page, so a crash replays pages harmlessly. Deleted or moved-out messages are
  flagged `removed`, never deleted. An expired delta link triggers a full resync.
- **Prefilter** skips the model for mail you sent, meeting messages, and mail where you are only
  on CC and not named in the body. Automated senders are *not* skipped by default: workflow
  systems assign work from no-reply addresses, so the model judges them (prompt `triage.v2`).
  `ASSISTANT_AUTOMATED_SENDER_PATTERNS` can list senders that never need action.
- **Triage** runs on everything else. `needs_reply` and `action_for_me` go on to **extraction**,
  which sees the last three thread messages and the thread's open tasks and returns only new
  tasks. If it finds none in a thread with no open tasks, a generic "Reply: subject" task is
  created, so an ask is never silently dropped.
- Results and tasks for a message are written in one transaction, only while it is still
  pending, so a restart never duplicates tasks. Messages whose triage fails twice are marked
  `error` and wait for `--retry-errors`; a run with no new mail makes no model calls.
- If llama-server is down, processing pauses and sync keeps going.

How Phase 2 works (`pipeline/resolve.py`):

- Each cycle runs sync, triage, then **check-off**. A reply and the request it answers that
  arrive in the same cycle are matched in that cycle.
- Each new message in Sent Items is matched to the open or drafted tasks in its conversation
  whose request arrived *before* the reply was sent. No match means no model call. Copies of
  your own mail in the Inbox and meeting accept/decline responses are skipped.
- For each match the resolver (prompt `resolve.v2`) sees the task, the original request and
  your reply's unique body. `yes` closes the task and records the reply; `partial` (a holding
  reply, or part of the answer) keeps it open and appends a note, shown by `tasks`; `no` changes
  nothing. Only `yes` closes a task: a promise to act is `partial`.
- Every verdict is stored per (task, reply) pair in `resolutions`, so a pair is never judged
  twice. If triage creates a task late (e.g. after `--retry-errors`), replies already sent in
  that thread are checked again, for the new task only.
- A reply that is the task's draft (same immutable id) or overlaps its text marks the draft
  `sent`; a `yes` without using the draft marks it `abandoned` (drafts arrive in Phase 3).
- `tasks` flags tasks older than `ASSISTANT_STALE_TASK_DAYS` (7) as `[stale]`. Stale tasks are
  never closed.
- `reopen` undoes a wrong closure. If a reply closed it automatically, the case goes into
  `data/evalset/resolve_labels.jsonl` with the verdict you give (`partial` by default).

Phase 3:

```sh
uv run assistant run --once              # the cycle now also writes reply drafts
uv run assistant tasks                   # each task shows its draft: local only, in Outlook, edited...
uv run assistant redraft 12              # a new draft for task #12 (e.g. after you deleted one)
uv run assistant done 7 9                # done and dismiss take several task numbers
uv run assistant dismiss --before 2026-12-04 [--kind action]   # clear a backlog (asks first)
uv run assistant eval rate               # rate drafts 1-5, blind; share rated 4-5 (target 0.60)
uv run assistant eval rate --summary     # just the metric
uv run assistant llm-check --stage draft # the draft schema with prompt draft.v2
```

How Phase 3 works (`pipeline/draft.py`, `graph/drafts.py`):

- Each cycle runs sync, triage, check-off, then **drafts**. One draft per conversation answers
  every open reply task in it (kind `reply` or `both`; action-only tasks get none). Its tasks
  become `drafted`.
- The model (prompt `draft.v2`) sees the tasks, the last three messages of the thread, and
  four of your recent sent replies as style examples (`ASSISTANT_STYLE_EXAMPLES`). It must not
  invent facts: anything missing becomes `[CONFIRM: ...]`, and code adds any placeholder the
  model left out to the draft's open questions.
- With `ASSISTANT_DRAFTS_TO_OUTLOOK=false` (the default) drafts stay in the local database:
  review them with `tasks` and `eval rate`. With `true`, each draft is created with
  createReplyAll on the latest inbound message, tagged with the `AI draft` category, and a
  PATCH then puts the text above Outlook's own quoted thread. Drafts written locally earlier
  are pushed then too.
- A follow-up in the thread (once triaged) refreshes the same draft in place, and covers any
  new reply task. First the draft is read back: if you edited it (its `changeKey` changed) it
  is flagged and never touched again; if you deleted it, it is marked abandoned and not
  redrafted unless you run `redraft`; if you sent it, check-off handles it from Sent Items. The
  quote stays on the message the draft was first created on.
- createReplyAll can't be repeated safely and the tool may never delete, so the draft row is
  saved before the POST and the Outlook id as soon as it returns. After a crash, the tool
  first looks in Drafts for a tagged draft in that thread that it does not know yet, and adopts
  it, so there is never a second draft. Untagged drafts are never adopted.
- A task is drafted automatically once. After you delete or send its draft, or the model fails
  on it, it gets a new draft only through `redraft` (or `run --retry-errors` for failures).
- When a draft goes out, check-off (Phase 2) matches it in Sent Items by its immutable id or
  its text and marks it `sent`.

**Sharing output with Claude Code.** `sync`, `run`, `eval run`, `eval rate --summary`,
`dismiss --before` and the review page's `/api/summary` give counts, ids and metrics only,
never mail content. The review page's task and comparison pages show mail. `tasks`, `eval label` and `eval rate`
(while rating) show subjects, names, bodies, draft text and resolver notes, and `done`,
`dismiss`, `reopen` and `redraft` echo the task title: don't paste them anywhere.

`llm-check` runs as a synthetic identity on invented messages. It turns off the client's retry,
so any first-attempt failure counts. Its 20 runs cycle through five different inputs per stage
(one of them a prompt-injection attempt), at each stage's real temperature. It exits non-zero
on any failure. Calls are recorded in `llm_calls` unless you pass `--no-record`.

Phase 5a, the review page:

```sh
uv run assistant web                     # http://127.0.0.1:8765/ until Ctrl+C (ASSISTANT_WEB_PORT)
uv run assistant web --port 8790         # another port, still 127.0.0.1 only
curl -s http://127.0.0.1:8765/api/summary   # counts and metrics only, as JSON
```

- **Tasks** lists open tasks by day: requester, subject, age, stale flag, status and draft
  state (including "waiting on your edited draft"). `?all=1` adds done and dismissed ones.
- **A task** shows the thread, the draft with its open questions, the research sources, an
  Open in Outlook link, and Done, Dismiss, Reopen and Redraft. These do what the CLI commands
  do (`src/assistant/actions.py`). A warning appears when a draft to someone outside your mail
  domain used research hits.
- **Rating:** five buttons under the draft rate it 1-5 in one click, blind (no model or
  prompt shown). Scores go to `data/evalset/draft_ratings.jsonl`, the same file and metric as
  `eval rate`. A task with an unrated research pair links to a blind A/B page whose scores go
  to `research_ratings.jsonl`, as with `eval research`. Pairs are still made with
  `eval research --generate N`.
- **Signals from normal use**, with no extra clicks: check-off stores how much of each draft
  survived in the sent reply (sent as is at 90% or more, lightly edited at 50 to 90%,
  rewritten below that, or not used); Dismiss counts as a task that should not have been made
  (`dismiss --before` does not); a reopen after check-off is a resolver error; a click on a
  source is recorded.
- **Eval** shows every target with its value, sample size and pass, fail or not measured;
  draft quality from ratings and from sent drafts; research with versus without; and each by
  week and by model and prompt. Triage and resolve come from the latest `eval run` report;
  schema validity and seconds per call come from the last seven days of model calls.
- **Health** shows the last sync, whether llama-server answers, queue depths, status counts
  and model-call errors from the last 24 hours.
- `/api/summary` returns the Health and Eval numbers as JSON: counts, ids, statuses, metrics,
  model and prompt names and error types, never mail text. It is how Claude Code checks the
  tool.
- The page and `assistant run` share the database (WAL, 5 s busy timeout). Each request opens
  its own connection and every write is one short transaction.

Phase 5b, To Do sync (opt-in). Create a list in Microsoft To Do named `Assistant` (or set
`ASSISTANT_TODO_LIST`), set `ASSISTANT_TODO_SYNC=true`, run `uv run assistant whoami` once to
consent to `Tasks.ReadWrite`, then `assistant run` as usual:

- Each open task gets one To Do task: its title, a short body (who asked, the question, the
  detail), the due date and a link to the message in Outlook. Tasks already closed are not
  copied.
- Complete it on your phone and the task is closed here as done on the next cycle; un-complete
  it and it is reopened. Delete it in To Do and the task is left as it is here, and is never
  copied again.
- Close a task here (Done, Dismiss, or check-off from Sent Items) and it is completed in To Do;
  reopen it and it goes back to not started.
- The run line adds `To Do: N new, N updated, N completed there`, plus any errors. A task whose
  To Do write was refused shows why on its task page; `run --retry-errors` tries again. Health
  and `/api/summary` count tasks by To Do state.

Phase 5c, running unattended (Windows):

```sh
uv run assistant service install         # scheduled task "Email assistant": at your logon, as you
uv run assistant service start           # start it now (or log off and on)
uv run assistant service stop            # stop everything it started, e.g. before `git pull`
uv run assistant service uninstall       # remove the task
uv run assistant service install --print # show the task definition, install nothing
uv run assistant pause                   # stop all Outlook and To Do writes at once
uv run assistant resume                  # held writes go out on the next cycle
```

- Set `ASSISTANT_LLAMA_SERVER_COMMAND` in `.env` to your llama-server command line (see
  `.env.example`) for the service to start it. Left empty, or if llama-server is already
  running, the service leaves it alone.
- The service starts llama-server, waits for it, then `assistant -v run` and `assistant web`,
  and restarts any that stops (2 s, then longer after each quick crash, up to 15 min). Ending
  the task ends all of them.
- It runs at your logon, as you, with no window and no time limit. It can't run before you log
  on without storing your Windows password: the token cache is tied to your sign-in.
- Logs: `data/logs/service.log`, `llama-server.log`, `runner.log` (the run lines) and
  `web.log`, rotated at 5 MB, five kept. INFO lines carry ids, counts and error types, never
  mail text.
- While paused, sync, triage, check-off and local drafts go on; the run line starts with
  `PAUSED (writes held)` and Health says since when.
- Only one `assistant run` polls at a time: a second one, say by hand while the service runs,
  exits with a message.
- To update the code: `assistant service stop`, `git pull`, `uv sync`, `assistant service start`.

Retention (decided 2026-12-12):

```sh
uv run assistant purge --dry-run         # counts of what would be purged now
uv run assistant purge                   # purge now (`assistant run` also does it once a day)
```

- Mail text older than `ASSISTANT_RETENTION_DAYS` (default 90; 0 keeps everything) is emptied:
  message bodies, the text and quote of drafts that have ended, and the research snippets and
  texts of tasks closed that long ago. Subjects, the task list and all counts stay.
- Kept: every message in the eval set (so `eval run` keeps measuring the same cases) and every
  message of a thread with an open task or a live draft.
- Deleted text is zeroed in the database file (SQLite `secure_delete`), and the write-ahead log
  is emptied after each purge. Only the local copy is purged; the mail stays in Outlook.
- Health and `/api/summary` show the setting, the last purge and its counts.

## Development

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

Tests use only the synthetic fixtures in `tests/fixtures/` and mocked HTTP (respx). Nothing in
the test suite reads `data/`.

## Hardware results

Production target: RTX 2000 Ada, 16 GB VRAM, context 16,384, one slot.
Fill in from `nvidia-smi` while `llama-server` is running, and from `assistant llm-check --bench`.

### Production (RTX 2000 Ada 16 GB)

| Model / quant | Fully on GPU (`nvidia-smi`) | VRAM used | Prompt tok/s (2,000-token prompt) | Generation tok/s | `llm-check` 5x20 |
| --- | --- | --- | --- | --- | --- |
| Qwen3.5-9B Q4_K_M (`unsloth/Qwen3.5-9B-GGUF`, 5.68 GB) | yes (`-ngl 99`; weights 5.3 GiB, all within the dedicated figure) | 5.7 GB dedicated (Task Manager) | 1,545.8 (2,071-token prompt) | 35.8 (256 tokens) | 100/100 first attempt, median 0.9–2.9 s per call |

Measured on 2026-12-05 on Windows, with llama.cpp from winget, `-ngl 99 -c 16384 -np 1 --jinja` and
`ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}`. Median per call by stage: triage 1,581 ms,
extract 928 ms, resolve 1,615 ms, plan_research 2,926 ms, draft 2,276 ms. That's well inside the plan's
10 s per message target. VRAM was read from Task Manager's *Dedicated GPU memory* column, because Windows
`nvidia-smi` can't show per-process memory. It leaves about 10 GB of the 16 GB card free.

Two larger candidates were tried first on this card. Gemma 4 26B-A4B QAT Q4_0 (14.44 GB) failed to load at
8K context with a quantized KV cache. gpt-oss-20b MXFP4 (12.11 GB) loaded, but its median was about 18 s per
call because it always reasons; the plan's target is 10 s or less per message. Production uses
Qwen3.5-9B with thinking off. Steps are in [docs/DEPLOY.md](docs/DEPLOY.md).

### Development only (RTX 3090 24 GB): does not count for Phase 0

This was measured with Gemma 4 before the switch to Qwen3.5-9B. Qwen3.5-9B has not been run on the dev machine.

Measured on 2026-12-05 with llama-server b13019, `-ngl 99 -c 16384 -np 1 --jinja`, and
`ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}`.

| Model / quant | Fully on GPU | llama-server VRAM | Prompt tok/s (2,058-token prompt) | Generation tok/s (256 tokens) | `llm-check` 5x20 |
| --- | --- | --- | --- | --- | --- |
| Gemma 4 26B-A4B it QAT Q4_0 | yes (weights 13,771 MiB, all in VRAM) | 14,834–14,862 MiB | 2,745 | 66.3 | 100/100 first attempt, median 0.9–1.8 s per call |

The VRAM figure is for the llama-server process alone. On a 16 GB card (16,380 MiB) it leaves
about 1.5 GB of headroom, assuming nothing else is using the GPU. Confirm on the RTX 2000 Ada,
which is also much slower than a 3090, so expect lower tok/s there.
