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
| `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS` | Keep `{"enable_thinking": false}` for Gemma 4 |

Leave the other settings at their defaults.

## 5. Download the model and start llama-server

```sh
hf download google/gemma-4-26B-A4B-it-qat-q4_0-gguf gemma-4-26B_q4_0-it.gguf --local-dir models/gemma-4-26B-A4B-it-qat
```

That's 14.44 GB, Apache 2.0, and not gated. The vision projector file in the same repo is not
needed.

```sh
llama-server -m models/gemma-4-26B-A4B-it-qat/gemma-4-26B_q4_0-it.gguf --host 127.0.0.1 --port 8080 -ngl 99 -c 16384 -np 1 --jinja
```

- Keep `--port 8080`. The default port on recent builds is 9931.
- Keep `--host 127.0.0.1`. The assistant refuses any LLM URL that isn't loopback.
- Wait for `listening on http://127.0.0.1:8080`. Then `curl http://127.0.0.1:8080/health`
  should return `{"status":"ok"}`. While the model is still loading it returns 503.

**VRAM is tight.** On a 3090 this server used 14.8 GB. A 16 GB card has about 16.0 GiB usable,
and anything else on the GPU takes from that, such as the Windows desktop if this card drives a
display. If loading fails or layers spill to the CPU:

1. Lower the context: `-c 12288`, then `-c 8192`. This is the biggest saving.
2. Quantize the KV cache: add `-ctk q8_0 -ctv q8_0` (check the flags with `llama-server --help`).
3. If the model still doesn't fit, try the smaller candidate from PLAN.md.

## 6. Run the Phase 0 checks

Run these in a second terminal while llama-server is running.

**Sign-in and Graph read.** The first run opens a browser to sign in. Later runs use the
cached token.

```sh
uv run assistant whoami                  # prints: Your Name <you@company.com>
uv run assistant whoami --device-code    # if the browser flow can't be used
```

**Schema check and throughput.** This takes about 2 minutes on a 3090. It will be slower here.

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

`llama-server` should hold about 14–15 GB, and total memory used must stay below 16 GB.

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
| `finish_reason=length: reasoning used the whole token budget` | Thinking is on. Set `ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS={"enable_thinking": false}` in `.env`. |
| `llama-server ... is not ready (/health)` | Server not started, still loading, or not on port 8080. |
| `Encrypted token cache is unavailable` | Linux without PyGObject or keyring: see step 3. |
| `Missing setting(s): ASSISTANT_TENANT_ID` | `.env` not filled in, or the command was run from another directory. |
| `AADSTS65001` (consent required) | Admin consent is needed for the scopes. Ask IT. |
| `AADSTS7000218` with `--device-code` | *Allow public client flows* is off. Turn it on, or use browser sign-in. |
| `Configuration error: llm_base_url must be a loopback ...` | `ASSISTANT_LLM_BASE_URL` points at a non-loopback host. Use `127.0.0.1`. |
| `Refused <METHOD> <path>: ...` | The Graph allow-list blocked a request. That's intended. Nothing was sent. |
