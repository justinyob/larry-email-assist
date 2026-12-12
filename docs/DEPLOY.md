# Deploying to the work machine

How to run the assistant on the production machine (RTX 2000 Ada, 16 GB) and finish the
Phase 0 checklist in [PLAN.md](PLAN.md). The work machine's OS is still an open decision, so
steps are given for Windows (PowerShell) and Linux where they differ.

Real mail only ever lives on this machine, under `data/`. Never copy `data/` or `.env` off it,
and never commit them. Both are git-ignored.

## 1. Prerequisites

| Need | Check |
| --- | --- |
| Current NVIDIA driver | `nvidia-smi` lists the RTX 2000 Ada with about 16 GB |
| CUDA build of llama.cpp (`llama-server` on PATH), from a release or built from source | `llama-server --version` |
| Python 3.12 and [uv](https://docs.astral.sh/uv/) | `uv --version` (uv installs 3.12 if it is missing) |
| Hugging Face CLI | `uv tool install huggingface_hub`, then `hf --help` |
| Git with access to the repo | `git ls-remote git@github.com:justinyob/larry-email-assist.git` |
| Encrypted disk for `data/` | BitLocker on Windows, LUKS or similar on Linux |

Phase 0 was verified with llama.cpp build b13019. Run `llama-server --help` on the installed
build and confirm the flags in step 5 still exist.

## 2. Entra app registration (needs IT)

Register a **single-tenant public client** app:

- Platform: *Mobile and desktop applications*, redirect URI `http://localhost`.
- API permissions: *Microsoft Graph*, **Delegated permissions** (not *Application
  permissions*): `User.Read`, `Mail.Read`, `Mail.ReadWrite`, `offline_access`, `openid` and
  `profile`. Phase 0 needs only `User.Read`, `offline_access`, `openid` and `profile`; Phase 1
  adds `Mail.Read`, Phase 3 adds `Mail.ReadWrite` (reply drafts). Never add `Mail.Send`.
  - `openid`, `profile` and `offline_access` are added to every sign-in by MSAL, so they must be
    on the list even though the code never names them.
  - Delegated means the tool acts as the signed-in user, in that user's mailbox only. An
    *Application* `Mail.ReadWrite` would cover every mailbox in the tenant, and the tool can't
    use it (it has no client secret), so sign-in fails with "admin approval required".
- Optional, for `--device-code` sign-in: Authentication, then *Allow public client flows*, set to
  Yes. Some tenants block device-code sign-in with Conditional Access. Browser sign-in is the
  default.
- Note the **Directory (tenant) ID** and **Application (client) ID**.

Then **Grant admin consent for <organization>** on the same page, and check two things:

- Every row says **Type: Delegated** and **Status: Granted**.
- *Enterprise applications*, the same app, *Permissions*, *Admin consent* tab: no entries of
  type *Application*. If there are any, revoke them there.

Granting admin consent covers every user, so nobody gets a consent screen. Add a permission
later (a new phase) and consent must be granted again for the new row.

Never approve the tool's sign-in with an admin account. If the browser page offers *"Have an
admin account? Sign in with that account"*, don't use it there: that signs the tool in as the
admin, which then syncs and drafts in the admin's mailbox. Grant consent in the admin center
instead, then sign in as the mailbox owner. `uv run assistant whoami` shows who is signed in.

## 3. Get the code

```sh
git clone git@github.com:justinyob/larry-email-assist.git
cd larry-email-assist
git checkout phase-0
```

Then install dependencies.

Windows:

```powershell
uv sync
```

Linux: the encrypted token cache uses libsecret, which needs PyGObject and a running secret
service such as gnome-keyring:

```sh
sudo apt install libgirepository-2.0-dev gnome-keyring   # Debian/Ubuntu; use your distro's equivalents
uv sync --extra linux-keyring
```

On a headless Linux box with no keyring, `whoami` refuses to store tokens. You can accept a
plaintext cache (file mode 600) with `ASSISTANT_ALLOW_PLAINTEXT_TOKEN_CACHE=true`, but only if
the disk is encrypted.

## 4. Configure

Windows: `Copy-Item .env.example .env`. Linux: `cp .env.example .env`. Then edit `.env`:

| Setting | Value |
| --- | --- |
| `ASSISTANT_TENANT_ID` | Directory (tenant) ID from step 2 |
| `ASSISTANT_CLIENT_ID` | Application (client) ID from step 2 |
| `ASSISTANT_USER_NAME`, `_EMAIL`, `_ROLE` | Your name, address and role (go only into the fixed system prompt) |
| `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS` | Keep `{"enable_thinking": false}` for Qwen3.5 |
| `ASSISTANT_LLM_EXTRA_MAX_TOKENS` | Keep `0` |

Leave the other settings at their defaults.

Qwen3.5 thinks by default under llama-server, and it can spend the whole token budget doing so
and return no JSON. `{"enable_thinking": false}` turns that off. This was verified on
Qwen3.5-27B with llama-server b13019. The 9B model uses the same template family; `llm-check`
in step 6 confirms it.

## 5. Download the model and start llama-server

The model is **Qwen3.5-9B** (Q4_K_M), the plan's fast option. Two larger candidates were
tried first on the RTX 2000 Ada:

- **Gemma 4 26B-A4B** (14.44 GB) failed to load at 8K context with a quantized KV cache.
- **gpt-oss-20b** (12.11 GB) loaded, but its median was about 18 s per call because it always
  reasons. The plan's target is 10 s or less per message.

```sh
hf download unsloth/Qwen3.5-9B-GGUF Qwen3.5-9B-Q4_K_M.gguf --local-dir models/qwen3.5-9b
```

That's 5.68 GB, Apache 2.0 and not gated. Qwen doesn't publish its own GGUF of this model, so
this is Unsloth's quantization.

```sh
llama-server -m models/qwen3.5-9b/Qwen3.5-9B-Q4_K_M.gguf --host 127.0.0.1 --port 8080 -ngl 99 -c 16384 -np 1 --jinja
```

Don't add `--reasoning-effort` or `--reasoning-budget`. Thinking is turned off per request
through `.env`.

- Keep `--port 8080`. The default port on recent builds is 9931.
- Keep `--host 127.0.0.1`. The assistant refuses any LLM URL that isn't loopback.
- Wait for `listening on http://127.0.0.1:8080`. Then `curl http://127.0.0.1:8080/health`
  should return `{"status":"ok"}`. While the model is still loading it returns 503.

**VRAM.** The weights are 5.3 GiB, so the model and the full 16K context should fit on the
16 GB card with plenty of room. Leave out `-ctk`/`-ctv` (quantized KV cache): there's no need
for it, and Gemma failed to load with it set. If loading still fails, check the error against
Troubleshooting below.

## 6. Run the Phase 0 checks

Run these in a second terminal while llama-server is running.

**Sign-in and Graph read.** The first run opens a browser to sign in. Later runs use the
cached token.

```sh
uv run assistant whoami                  # prints: Your Name <you@company.com>
uv run assistant whoami --device-code    # if the browser flow can't be used
```

**Schema check and throughput.** This makes 100 model calls, then 3 benchmark runs. It took
2 minutes for Gemma on the dev 3090. With thinking off, Qwen3.5-9B should be in the same
range on this card or faster.

```sh
uv run assistant llm-check --bench
```

It must end with `PASS: 20 runs per stage`. The bench lines give prompt-processing and
generation tok/s for a prompt of about 2,000 tokens.

**GPU placement.** On Linux, while the server is running:

```sh
nvidia-smi --query-compute-apps=process_name,used_memory --format=csv
```

On Windows, `nvidia-smi` shows `[N/A]` for per-process memory: the display driver model
(WDDM) doesn't report it. Use one of these instead:

- **Task Manager:** Details tab, right-click a column header, *Select columns*, tick
  *Dedicated GPU memory*. Read the value for `llama-server.exe`.
- **Before and after:** with the server stopped, then running, run
  `nvidia-smi --query-gpu=memory.used,memory.total --format=csv`. The difference is
  llama-server's share.

`llama-server` measured 5.7 GB dedicated on the RTX 2000 Ada with `-c 16384`. Anything at or
above the weights' 5.3 GiB means they're all on the GPU. If it reads well below that, some
layers are on the CPU: check that `-ngl 99` is set. Also check Task Manager's *Shared GPU memory*
column for `llama-server.exe` stays near zero. The Windows driver can quietly spill CUDA memory
into system RAM, which slows everything down.

**Speed.** Check the `median ms` column against the plan's target: a median of 10 seconds or
less per message. Reasoning tokens count toward it.

## 7. Record results

Fill in the **Production (RTX 2000 Ada 16 GB)** table in [README.md](../README.md):

- Whether the model is fully on the GPU (all layers offloaded, no CPU spill).
- llama-server VRAM, from `nvidia-smi`.
- Prompt tok/s and generation tok/s, from `llm-check --bench`.
- The `llm-check` result, for example `100/100 first attempt`.

Also tick the Phase 0 boxes in PLAN.md. Commit only the README and PLAN.md changes. Never
commit `.env` or anything under `data/`.

## 8. Phase 1: sync and triage

Phase 1 adds `Mail.Read`. IT has approved it (PLAN.md access table); it must also be listed
under the app registration's *API permissions*.

Update the code and dependencies. Step 3 left you on the `phase-0` branch, so switch to `main`
first:

```powershell
git checkout main
git pull
uv sync
uv run assistant --help    # lists sync, run, tasks, done, dismiss and eval
```

The database upgrades itself (schema version 1 to 2) the first time any command opens it.
Nothing is lost.

**Consent to Mail.Read.** The cached Phase 0 token lacks the new scope, so the next sign-in asks
again. Run this once and approve the consent screen:

```powershell
uv run assistant whoami
```

**First sync.** This fetches 14 days of Inbox and Sent Items, with no model calls:

```powershell
uv run assistant sync
```

It prints one line per folder and the number of messages waiting for triage. If it fails with
`HTTP 400`, set `ASSISTANT_DELTA_SELECT_UNIQUE_BODY=false` in `.env` and run it again (see
Troubleshooting).

**Triage.** With llama-server running:

```powershell
uv run assistant run --once
uv run assistant tasks
```

Then check the checklist items:

1. **Zero model calls on a quiet run.** Run `uv run assistant run --once` twice more. When no
   new mail arrived in between, the line reads `triage: 0 by model, 0 by rule, 0 task(s)`.
   To check the database too, count rows before and after:
   `uv run python -c "import sqlite3; print(sqlite3.connect('data/assistant.db').execute('select count(*) from llm_calls').fetchone()[0])"`
2. **Kill and restart.** Start `uv run assistant run`, then close the terminal window (or end
   the process in Task Manager) while it is still triaging. Start it again and let it finish
   a cycle. This then prints two zeros (no duplicate messages, no duplicate tasks):
   `uv run python -c "import sqlite3; c=sqlite3.connect('data/assistant.db'); print(c.execute('select count(*)-count(distinct id) from messages').fetchone()[0], c.execute('select count(*) from (select source_message_id, title from tasks group by 1,2 having count(*)>1)').fetchone()[0])"`
3. **Task list.** `uv run assistant tasks` shows requester, subject, age and an Outlook link
   for each open task. Don't paste this output anywhere: it contains mail content.

**Leave it running.** `uv run assistant run` polls every 120 seconds until Ctrl+C. Running it
as a Windows service is Phase 5.

### Triage eval

The eval set is your own labelled mail. It lives in `data/evalset/` and never leaves the
machine.

```powershell
uv run assistant eval label --count 25    # repeat until 60-100 messages are labelled
uv run assistant eval run
```

`eval label` shows one stored message at a time, with what the pipeline predicted for it (the
category, whether a rule or the model decided, and any extracted tasks). Press Enter if it's
right. For `needs_reply` and `action_for_me` it then asks whether the tasks are right; Enter
keeps them. Type `n` if the prediction is wrong, then 1 to 5 for the right category and, for
the two actionable categories, the tasks you'd expect, one per line, blank line to finish. `s`
skips, `q` quits; labels are saved as you go. Messages not yet triaged go straight to choosing
a category.

Seeing the prediction first makes it easy to agree with a wrong one, and a missed ask the model
called `fyi` is exactly what the eval exists to catch. So check each prediction, not just the
subject line, and do some sessions blind:

```powershell
uv run assistant eval label --count 25 --blind   # no prediction shown; choose every category
```

`eval run` reports recall on blind labels separately. If it is clearly lower than overall
recall, the confirmed labels are being too generous. Include some mail where you're only on CC,
and some automated mail, so the prefilter is measured too.

`eval run` runs the prefilter and the triage model on every labelled message and prints recall,
precision, schema-valid rate and median seconds against the plan's targets (recall 0.95 or
higher, precision 0.80 or higher). Its output has metrics and counts only, so it's safe to
paste back into Claude Code. Per-message results go to `data/evals/`.

If recall is below target, the confusion lines show where the misses went. A miss under `fyi`
from a prefilter rule means the CC rule or a sender pattern is too broad; a miss from the model
points at the triage prompt.

### After the first eval: workflow mail (2026-12-06)

The first eval missed three asks, all from workflow systems that assign work from no-reply
addresses. The automated-sender rule skipped them before the model saw them. Automated senders
are no longer skipped by default, and the triage prompt (`triage.v2`) now says that system mail
assigning a task, asking for an approval or review, or warning of an expiry is
`action_for_me`.

After pulling this change, send the mail the old rule skipped back through the model, then
measure again with the same labels:

```powershell
git pull
uv run assistant run --once --requeue-rule automated
uv run assistant eval run
```

The `run` line reports how many messages were re-queued. Expect more model calls than before
(about 2 s per automated email), and possibly a few more false tasks from notifications. The
plan accepts that trade: recall outranks precision.

If one sender is pure noise (a newsletter, say), list it in `.env` so it skips the model again:

```
ASSISTANT_AUTOMATED_SENDER_PATTERNS=["^newsletter@example\\.com$"]
```

## 9. Phase 2: check-off from Sent Items

No new scopes: Phase 2 uses the same `Mail.Read` sync. Update and run:

```powershell
git checkout main
git pull
uv sync
uv run assistant run --once
```

The database upgrades itself (schema version 2 to 3, adding the `resolutions` table) the first
time any command opens it. Nothing is lost. The first cycle checks every reply in the 14-day
backfill whose thread has an open task, so expect one model call per (task, reply) pair
(about 2 s each), then only new replies after that.

The `run` line now ends with the check-off counts, for example
`check-off: 3 sent repl(ies), 2 by model, 1 closed, 1 partial`. `tasks` shows `[stale]` on
tasks older than 7 days (`ASSISTANT_STALE_TASK_DAYS` in `.env`) and the latest note under a
task the resolver kept open.

If a task was closed by mistake, reopen it. That also adds the case to the resolve eval set:

```powershell
uv run assistant reopen 12                # the reply addressed it, but something is still owed
uv run assistant reopen 12 --verdict no   # the reply did not address it at all
```

### Resolver eval

Let `assistant run` work for a few days first, so there are judged replies to label. Then
label at least 20 (task, reply) pairs, with a mix of closed, partial and unchanged tasks:

```powershell
uv run assistant eval label --stage resolve --count 20
uv run assistant eval label --stage resolve --count 10 --blind   # some without the prediction
uv run assistant eval run --stage resolve
```

`eval label --stage resolve` shows the task, the request it came from and the reply you sent,
with the resolver's verdict and note. Enter confirms it; `n` lets you choose 1 yes, 2 partial
or 3 no. `yes` means the reply fully answered or completed the task. `partial` means it
addressed the task but something is still owed (a holding reply, part of the answer, or a
promise to do the work). `no` means it didn't address this task.

`eval run --stage resolve` re-judges every labelled pair with the current prompt and prints
verdict accuracy (target 0.90 or higher), schema-valid rate and median seconds, plus two error
counts: *wrong closures* (closed although something was still owed, the costly mistake) and
*missed closures* (left open although resolved, one click to fix). Reopens are included and
counted. Output is metrics and counts only, so it's safe to paste back into Claude Code.
Per-pair results go to `data/evals/resolve-*.json`.

## 10. Phase 3: reply drafts

Phase 3 adds `Mail.ReadWrite` (Delegated, with admin consent: see step 2). It lets the tool
create reply drafts and update the drafts it created. It cannot send. Drafts stay local until
you turn Outlook on in step 10d.

### 10a. Update and consent

```powershell
git checkout main
git pull
uv sync
uv run assistant whoami
```

`whoami` opens the browser once more, because the saved sign-in lacks the new permission, then
prints your name. With admin consent granted (step 2) there is no consent screen. The
database upgrades itself (schema version 3 to 4: the `drafts` table gains columns and a
`draft_tasks` table is added) the first time any command opens it. Nothing is lost.

### 10b. Check the draft schema

The draft input changed (several tasks in one reply) and so did the prompt (`draft.v2`):

```powershell
uv run assistant llm-check --stage draft
```

It must end with `PASS: 20 runs per stage`. Paste the output back. It is synthetic only.

### 10c. Local drafts and rating

With `ASSISTANT_DRAFTS_TO_OUTLOOK=false` (the default), `run` writes drafts into the local
database only:

```powershell
uv run assistant run --once
```

The first cycle drafts every conversation in the backfill that has an open reply task: one
model call each, of a few seconds to several seconds. The `run` line ends with, for example,
`drafts: 12 new, 0 refreshed, 0 to Outlook`. Then:

```powershell
uv run assistant tasks                    # each task shows "draft: #N local only; 2 open question(s)"
uv run assistant eval rate --count 20     # rate 20 drafts 1-5
uv run assistant eval rate --summary      # share rated 4 or 5 (target 0.60)
```

`eval rate` shows the tasks, the last three messages of the thread, the draft and its open
questions. The model name stays hidden. Score each draft as if you were about to send it:
5 is send as is once the `[CONFIRM: ...]` placeholders are filled, 4 is a small edit, 3 is a
real rewrite of part of it, and 1 to 2 is not usable. Rate at least 20. `--summary` prints
metrics and counts only, so it's safe to paste back.

### After the first ratings: approval requests (2026-12-06)

The first `eval rate` session showed drafts written for approval requests from a help-desk
portal. Approving there means clicking the portal link or an Approve button whose prefilled
email carries a token, so a written reply does nothing and must not be drafted. Rate such
drafts 1. The extract prompt (`extract.v2`) now marks those tasks `action`, which never get a
draft. Tasks extracted before the change keep their kind, so close them by hand:

```powershell
git pull
uv run assistant llm-check --stage extract     # must end with PASS: 20 runs per stage
uv run assistant tasks                         # find the approval tasks that have a draft line
uv run assistant done <id>                     # once you have approved it in the portal
uv run assistant dismiss <id>                  # or, if it needs nothing from you
```

Closing a task this way also drops its local draft, so it never reaches Outlook. Do this
before step 10d. A draft already written to Outlook stays there (the tool can't delete):
delete it yourself. Ratings already given stay valid; don't restart `eval rate`.

### Clearing the backfill (2026-12-06)

The first sync turned 14 days of mail into tasks: 253 open or drafted on the work machine, 214
of them over two days old. Before turning on Outlook, clear what is no longer live, so that only
current threads get drafts there. Each command first shows how many tasks it will dismiss and
asks; it prints counts only, and drops the local drafts of the tasks it closes.

```powershell
uv run assistant dismiss --before 2026-12-04 --kind action          # old action tasks first
uv run assistant tasks                                               # look at what is left
uv run assistant dismiss --before 2026-12-04                         # then the rest, if none is live
uv run assistant dismiss 12 40 41                                    # or pick tasks by number
uv run assistant done 7 9                                            # tasks you have handled
```

The date is a local calendar day: `--before 2026-12-04` keeps mail from 4 December on.
`assistant reopen <id>` brings back a task dismissed by mistake. Drafts of dismissed tasks stay
available to `eval rate`, and ratings already given are kept.

### 10d. Turn on Outlook, one draft first

In `.env`:

```
ASSISTANT_DRAFTS_TO_OUTLOOK=true
```

Then write a single draft to Outlook and check it before the rest go:

```powershell
uv run assistant run --once --push-limit 1
```

In Outlook, open the **Drafts** folder (the draft is tagged with the category `AI draft`) and
check:

- It sits in the right conversation, with subject `RE: ...`.
- The text is at the top and the original message is quoted, intact, below it.
- The recipients are the sender plus everyone on the original (reply-all), and **you are not
  among them**. Graph doesn't document this. If you are, say so before going further.
- The `[CONFIRM: ...]` placeholders are there, and `tasks` lists the same number of open
  questions.

If it looks right, run `uv run assistant run --once` to write the rest. Don't move or rename
the category on a draft you want the tool to keep updating. Don't put the `AI draft` category
on drafts of your own, either: after a crash the tool adopts a tagged draft it doesn't know in
the same thread.

### 10e. Follow-up, edits and sending

Leave `assistant run` polling, then check these as they happen:

- **Follow-up:** when the sender writes again in a thread with a draft, the next cycle should
  print `1 refreshed`. The same draft is updated in Outlook, with no second one. **Also check
  that it isn't reported as `edited by you` when you haven't touched it.** The tool decides
  "edited" from the draft's `changeKey`, and Outlook could change that on its own.
- **Your edits:** edit a draft in Outlook and leave it. When that thread gets a follow-up,
  `tasks` shows `edited by you (no longer updated)` and your text stays as you left it. A new
  request in that thread gets no draft of its own meanwhile (one draft per thread): `tasks`
  shows it as `waiting on your edited draft #N`. Send the edited draft, or delete it and run
  `assistant redraft <id>`.
- **Deleting:** delete a draft and wait for a follow-up in that thread. `tasks` then shows
  `deleted in Outlook`. `uv run assistant redraft <id>` gets a new one.
- **Sending:** send one draft from Outlook. Within a cycle or two the `run` line shows
  `check-off: ... 1 closed` (or `partial`), and the task leaves `tasks`.

Paste back the `run` lines (counts only) and say what you saw in Outlook. The Phase 3 boxes in
PLAN.md are ticked from those results and from `eval rate --summary`.

## 11. Phase 4: research across mail, chats and files

Research searches your own mail, Teams chats and files for each new reply task before it is
drafted, and gives the model what it finds. It is off until you list sources in `.env`. Mail
search needs no new permission (`Mail.Read` covers it), so start with mail only.

### 11a. Update and check the planner

```powershell
git checkout main
git pull
uv sync
uv run assistant llm-check --stage plan_research --stage draft
```

Both stages must pass. The database upgrades itself (schema version 4 to 5: tasks gain
`research_status`, `research_hits` gains columns) the first time any command opens it.

### 11b. Mail only

In `.env`:

```
ASSISTANT_RESEARCH_SOURCES=message
```

Then `uv run assistant run --once --push-limit 1`. The `run` line gains, for example,
`research: 3 task(s), 1 without lookup, 4 search(es), 12 hit(s)`. Only tasks that are not
drafted yet are researched; existing drafts are not redone.

### 11c. Chats and files (needs IT)

Ask IT to add two **Delegated** Microsoft Graph permissions to the app and grant admin consent:
`Chat.Read`, `ChannelMessage.Read.All` and `Files.Read.All`. Chat search needs both chat
permissions: with `Chat.Read` alone Graph refuses it with `HTTP 403`. Then:

```
ASSISTANT_RESEARCH_SOURCES=message,chat,file
```

and run `uv run assistant whoami` once: it asks you to sign in again for the new permissions.
If a source is not consented, its searches fail with `HTTP 403`: the `run` line shows
`1 search(es) refused (chat: HTTP 403)` and the other sources still work.

### 11d. Does research help? (Phase 4 eval)

After research has run on some real tasks:

```powershell
uv run assistant eval research --generate 20   # each researched conversation drafted twice
uv run assistant eval research                 # rate A and B 1-5, blind
uv run assistant eval research --summary       # with vs without research
```

`--generate` and `--summary` print counts only and are safe to paste back. The rating step
shows mail and draft text, so only you run it. The summary passes when drafts with research
score higher on average over at least 10 rated pairs.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `finish_reason=length: reasoning used the whole token budget` | Thinking is on. Check that `.env` has `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}` with plain double quotes, and that llama-server was restarted without `--reasoning` flags. (For gpt-oss, which can't turn reasoning off, raise `ASSISTANT_LLM_EXTRA_MAX_TOKENS` instead.) |
| `finish_reason=length: output truncated` | Raise `ASSISTANT_LLM_EXTRA_MAX_TOKENS`. |
| Model fails to load: `unknown model architecture` | llama.cpp build is too old for the model. Update it. |
| Model fails to load: `out of memory` or `failed to allocate CUDA0 buffer` | Not enough VRAM. Work through the VRAM list in step 5. |
| Model fails to load: `CUDA driver version is insufficient` | Update the NVIDIA driver, or use the llama.cpp release built for your CUDA version. |
| `llama-server ... is not ready (/health)` | Server not started, still loading, or not on port 8080. |
| `Encrypted token cache is unavailable` | Linux without PyGObject or keyring: see step 3. |
| `Missing setting(s): ASSISTANT_TENANT_ID` | `.env` not filled in, or the command was run from another directory. |
| `AADSTS65001` (consent required) | Admin consent is missing for one of the requested permissions. Grant it as in step 2. |
| "Need admin approval" / "Admin approval required" (`AADSTS90094`) although the admin center shows consent granted | Check step 2: a permission of type *Application* instead of *Delegated* (usually `Mail.ReadWrite`), or `openid` / `profile` missing from the list. Remove the Application rows, add the Delegated ones, grant admin consent again. Don't use the page's admin sign-in link. |
| `whoami` prints someone other than the mailbox owner | The tool is signed in as another account, e.g. an admin who approved consent in its browser window. Stop `assistant run`, delete `data\token_cache.bin`, run `whoami` and sign in as the owner. |
| `AADSTS7000218` with `--device-code` | *Allow public client flows* is off. Turn it on, or use browser sign-in. |
| `Configuration error: llm_base_url must be a loopback ...` | `ASSISTANT_LLM_BASE_URL` points at a non-loopback host. Use `127.0.0.1`. |
| `Refused <METHOD> <path>: ...` | The Graph allow-list blocked a request. That's intended. Nothing was sent. |
| `sync` fails with `HTTP 400` on `mail folder delta` | Graph rejected `uniqueBody` in the delta query (not documented either way). Set `ASSISTANT_DELTA_SELECT_UNIQUE_BODY=false`; unique bodies are then fetched one message at a time. |
| `Cached sign-in expired or needs consent for new scopes` | Run `uv run assistant whoami` and approve the consent screen (Phase 1 added `Mail.Read`). |
| `HTTP 403` on `mail folder delta` | `Mail.Read` is not consented or not on the app registration. Check *API permissions*, then run `whoami` again. |
| `run` prints `PAUSED: llama-server not ready` | Start llama-server. Messages wait as pending and are processed on the next cycle. |
| `tasks` warns that messages failed triage | The model returned invalid JSON twice for them. Run `uv run assistant run --once --retry-errors`. |
| `tasks` warns that sent replies failed check-off | Same cause, for the resolver. `uv run assistant run --once --retry-errors` re-queues them too; pairs already judged are not repeated. |
| `reopen` says the task is already open | Only done or dismissed tasks can be reopened. |
| `search(es) refused (chat: HTTP 403)` or `(file: HTTP 403)` in the `run` line | A permission is not consented (step 11c): for chat, `Chat.Read` and `ChannelMessage.Read.All`; for files, `Files.Read.All`. Remove that source from `ASSISTANT_RESEARCH_SOURCES` until it is. |
| `HTTP 403` on `createReplyAll` (in `tasks`, `draft: #N failed`) | `Mail.ReadWrite` is not consented. Run `uv run assistant whoami`, approve, then `uv run assistant run --once --retry-errors`. |
| `tasks` warns that drafts failed | The model returned invalid JSON twice, or Outlook refused a write. `tasks` shows the reason under the task. `uv run assistant run --once --retry-errors` retries them. |
| `tasks` says `edited by you` for a draft you didn't touch | Outlook changed the draft's version on its own. The draft is safe but no longer updated. Report it. `redraft <id>` won't overwrite it either: delete the draft, then run `redraft <id>`. |
| A draft answers an approval request (approve by link or button) | Rate it 1 and close the task with `done` or `dismiss`, which drops a local draft. New approval mail is extracted as `action` and gets no draft (`extract.v2`). |
| A task never gets a new draft after you deleted or sent its draft | Intended: a task is drafted automatically once. `uv run assistant redraft <id>`. |
| `Refused PATCH ... draft this tool created` | The allow-list blocked an update to a draft the tool did not create. Nothing was sent. |
