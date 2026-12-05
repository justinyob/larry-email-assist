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
- Delegated API permissions for Phase 0: `User.Read` and `offline_access`. Never add
  `Mail.Send`.
- Optional, for `--device-code` sign-in: Authentication, then *Allow public client flows*, set to
  Yes. Some tenants block device-code sign-in with Conditional Access. Browser sign-in is the
  default.
- Note the **Directory (tenant) ID** and **Application (client) ID**.

Ask IT whether user consent is allowed or admin consent is required (see the questions in
PLAN.md).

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
| `AADSTS65001` (consent required) | Admin consent is needed for the scopes. Ask IT. |
| `AADSTS7000218` with `--device-code` | *Allow public client flows* is off. Turn it on, or use browser sign-in. |
| `Configuration error: llm_base_url must be a loopback ...` | `ASSISTANT_LLM_BASE_URL` points at a non-loopback host. Use `127.0.0.1`. |
| `Refused <METHOD> <path>: ...` | The Graph allow-list blocked a request. That's intended. Nothing was sent. |
