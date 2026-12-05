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
| `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS` | Keep `{"reasoning_effort": "low"}` for gpt-oss |
| `ASSISTANT_LLM_EXTRA_MAX_TOKENS` | Keep `1024` for gpt-oss |

Leave the other settings at their defaults.

**The two gpt-oss settings are not verified yet.** gpt-oss always reasons before answering.
Reasoning can be turned down but not off, and every call needs token headroom for it.
`llm-check` in step 6 shows whether these values are enough. If not, see Troubleshooting.

## 5. Download the model and start llama-server

The model is **gpt-oss-20b** (MXFP4), the plan's first candidate. Gemma 4 26B-A4B
(14.44 GB) failed to load on the RTX 2000 at 8K context with a quantized KV cache, so it was
dropped.

```sh
hf download ggml-org/gpt-oss-20b-GGUF gpt-oss-20b-MXFP4.gguf --local-dir models/gpt-oss-20b
```

That's 12.11 GB, Apache 2.0, not gated, and the official build from the llama.cpp
maintainers. The `eagle3-*` files in the same repo are draft models for speculative decoding
and aren't needed.

```sh
llama-server -m models/gpt-oss-20b/gpt-oss-20b-MXFP4.gguf --host 127.0.0.1 --port 8080 -ngl 99 -c 16384 -np 1 --jinja
```

- Keep `--port 8080`. The default port on recent builds is 9931.
- Keep `--host 127.0.0.1`. The assistant refuses any LLM URL that isn't loopback.
- Wait for `listening on http://127.0.0.1:8080`. Then `curl http://127.0.0.1:8080/health`
  should return `{"status":"ok"}`. While the model is still loading it returns 503.

**VRAM.** The weights are 11.3 GiB, so the full 16K context should fit on a 16 GB card
(about 16.0 GiB usable). This hasn't been measured yet. Anything else on the GPU takes from
that, such as the Windows desktop if this card drives a display. If loading fails or layers
spill to the CPU:

1. Free the GPU: move the display to integrated graphics and close other GPU programs.
2. Lower the batch size: add `-ub 256`. This shrinks the compute buffers.
3. Lower the context: `-c 12288`. The plan assumes 16K, so record any change in the README.
4. If it still doesn't fit, try the smaller candidate from PLAN.md, Qwen3.5-9B (about 6 GB).
   It needs `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}` and
   `ASSISTANT_LLM_EXTRA_MAX_TOKENS=0`.

Leave `-ctk`/`-ctv` (quantized KV cache) out at first. A quantized V cache needs flash
attention, and Gemma failed to load with it set; the exact cause wasn't confirmed. At 16K the
KV cache is small anyway.

## 6. Run the Phase 0 checks

Run these in a second terminal while llama-server is running.

**Sign-in and Graph read.** The first run opens a browser to sign in. Later runs use the
cached token.

```sh
uv run assistant whoami                  # prints: Your Name <you@company.com>
uv run assistant whoami --device-code    # if the browser flow can't be used
```

**Schema check and throughput.** This makes 100 model calls, then 3 benchmark runs. It took
2 minutes for Gemma on the dev 3090. Expect longer with gpt-oss on this card, because every call
also generates reasoning tokens.

```sh
uv run assistant llm-check --bench
```

It must end with `PASS: 20 runs per stage`. The bench lines give prompt-processing and
generation tok/s for a prompt of about 2,000 tokens.

**GPU placement.** While the server is running:

```sh
nvidia-smi
nvidia-smi --query-compute-apps=process_name,used_memory --format=csv
```

`llama-server` should hold roughly 12–13 GB (an estimate: weights plus KV cache and buffers).
Total memory used must stay below 16 GB.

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
| `finish_reason=length: reasoning used the whole token budget` | gpt-oss: raise `ASSISTANT_LLM_EXTRA_MAX_TOKENS` to `2048`. If that doesn't help, add `--reasoning-effort low` to the llama-server command. Gemma 4 or Qwen3.5: set `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}`. |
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
