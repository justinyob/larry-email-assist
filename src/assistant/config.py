"""Runtime configuration, loaded from environment variables and an optional `.env` file.

Every setting has the prefix ``ASSISTANT_``; see `.env.example`.
"""

from __future__ import annotations

import difflib
import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ConfigError(Exception):
    """Configuration is missing or invalid."""


class UserIdentity(BaseModel):
    """Trusted facts about the mailbox owner. These, and only these, go into system prompts."""

    name: str
    email: str
    role: str


def is_loopback_url(url: str) -> bool:
    """True if `url` is http(s) on a loopback host (127.0.0.0/8, ::1 or localhost)."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


# Senders whose mail never needs action, skipped by the prefilter as `automated` without a
# model call. Matched case-insensitively with re.search against the full address.
#
# Empty by default: the first triage eval (2026-12-06) found workflow systems that assign work,
# request approvals or warn of expiry sending from no-reply and notification addresses, and a
# sender rule cannot tell those from noise. The model judges all such mail instead (triage.v2).
# List only senders that are pure noise, e.g. a newsletter.
DEFAULT_AUTOMATED_SENDER_PATTERNS: tuple[str, ...] = ()

# Typical noise patterns, for reference and tests. Too broad to use as a default (see above).
EXAMPLE_AUTOMATED_SENDER_PATTERNS: tuple[str, ...] = (
    r"^[^@]*(no[-_.]?reply|do[-_.]?not[-_.]?reply)[^@]*@",
    r"^(notifications?|notify|alerts?|mailer-daemon|postmaster|bounces?)([-+._][^@]*)?@",
)


ResearchSource = Literal["message", "chat", "file"]
RESEARCH_SOURCES: tuple[ResearchSource, ...] = ("message", "chat", "file")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ASSISTANT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Entra app registration (single-tenant public client).
    tenant_id: str = ""
    client_id: str = ""

    # Mailbox owner, used in the fixed system prompt.
    user_name: str = ""
    user_email: str = ""
    user_role: str = ""

    # Local state. Everything under data_dir stays out of git.
    data_dir: Path = Path("data")
    allow_plaintext_token_cache: bool = False

    # llama-server. Loopback only: mail content must never leave the machine.
    llm_base_url: str = "http://127.0.0.1:8080"
    llm_timeout_s: float = Field(default=300.0, gt=0)
    # Sent as `chat_template_kwargs` on every request, as JSON, e.g. {"enable_thinking": false}
    # for Qwen3.5 or {"reasoning_effort": "low"} for gpt-oss. Reasoning models otherwise can
    # spend the whole token budget thinking and return no JSON.
    # NoDecode: parsed by _parse_template_kwargs below, so a bad value gets a clear message.
    llm_chat_template_kwargs: Annotated[dict[str, Any], NoDecode] = Field(default_factory=dict)
    # Added to every stage's max_tokens, as headroom for models that always reason.
    llm_extra_max_tokens: int = Field(default=0, ge=0)

    poll_interval_s: int = Field(default=120, ge=10)
    # Open tasks older than this many days (from when the request arrived) are flagged stale in
    # `assistant tasks`. Flagged only, never closed.
    stale_task_days: int = Field(default=7, ge=1)
    # First sync only: how many days of mail to fetch (docs/PLAN.md open decision; default 14).
    backfill_days: int = Field(default=14, ge=1, le=365)
    # Graph does not document uniqueBody in a delta $select. If the first sync fails with HTTP
    # 400, set this to false: unique bodies are then fetched one message at a time.
    delta_select_unique_body: bool = True

    # Reply drafts (Phase 3). Off: drafts are written and kept locally only, for review with
    # `assistant tasks` and `assistant eval rate`. On: they also go to the Outlook Drafts
    # folder (createReplyAll), including the local ones written so far.
    drafts_to_outlook: bool = False
    # Outlook category on every draft this tool creates. A crashed write is recovered only by
    # finding a draft with this tag, so don't put it on drafts of your own.
    draft_category: str = Field(default="AI draft", min_length=1, max_length=255)
    # Recent sent replies shown to the model as style examples (the draft schema allows 5).
    style_examples: int = Field(default=4, ge=0, le=5)
    # Research before drafting (Phase 4): comma-separated sources to search, any of message
    # (your mail; covered by Mail.Read), chat (Teams chats; adds Chat.Read and
    # ChannelMessage.Read.All) and file (OneDrive
    # and SharePoint; adds Files.Read.All). Empty: research is off. Each added source makes the
    # next sign-in ask for consent to its permission, which may need your admin.
    research_sources: Annotated[list[ResearchSource], NoDecode] = Field(default_factory=list)

    # Microsoft To Do mirror (Phase 5b). Off: nothing goes to To Do. On: each open task gets a
    # To Do task in the list named below, which you create in To Do yourself; completing it
    # there closes the task here. Adds Tasks.ReadWrite to the next sign-in.
    todo_sync: bool = False
    todo_list: str = Field(default="Assistant", min_length=1, max_length=255)

    # Review page (Phase 5a), `assistant web`. Always on 127.0.0.1; only the port is set here.
    web_port: int = Field(default=8765, ge=1024, le=65535)

    # Service (Phase 5c), `assistant service run`: the llama-server command line it starts, as
    # you would type it (passed to Windows as-is, no shell). Empty: start llama-server yourself.
    # If it is already running when the service starts, the service leaves it alone.
    llama_server_command: str = ""

    # Retention (decided 2026-12-12): mail text older than this many days is purged daily by
    # `assistant run` (bodies, ended drafts, old research); the eval set and threads with open
    # work are kept. 0 keeps everything. At least 14 otherwise, so a typo can't wipe recent mail.
    retention_days: int = Field(default=90, ge=0)

    # Other addresses that are you (comma-separated), in addition to user_email and /me.
    user_aliases: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # JSON list of regexes for senders that never need action.
    # See DEFAULT_AUTOMATED_SENDER_PATTERNS.
    automated_sender_patterns: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_AUTOMATED_SENDER_PATTERNS)
    )

    @field_validator("retention_days")
    @classmethod
    def _retention_sane(cls, value: int) -> int:
        if 0 < value < 14:
            raise ValueError("retention_days must be 0 (keep everything) or at least 14")
        return value

    @field_validator("llama_server_command")
    @classmethod
    def _llama_on_loopback(cls, value: str) -> str:
        host = re.search(r"(?:^|\s)--host[\s=]+\"?([^\s\"]+)", value)
        if host and host.group(1) not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"llama_server_command must bind to 127.0.0.1, not {host.group(1)!r}")
        return value.strip()

    @field_validator("user_aliases", mode="before")
    @classmethod
    def _parse_aliases(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("research_sources", mode="before")
    @classmethod
    def _parse_sources(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [part.strip().lower() for part in value.split(",") if part.strip()]
        if isinstance(value, list):
            unknown = [v for v in value if v not in RESEARCH_SOURCES]
            if unknown:
                raise ValueError(
                    f"ASSISTANT_RESEARCH_SOURCES: unknown source(s) {unknown}; "
                    f"use any of {', '.join(RESEARCH_SOURCES)}"
                )
            return list(dict.fromkeys(value))
        return value

    @field_validator("automated_sender_patterns", mode="before")
    @classmethod
    def _parse_patterns(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                raise ValueError(
                    "ASSISTANT_AUTOMATED_SENDER_PATTERNS must be a JSON list of regexes, e.g. "
                    '["^noreply@"]'
                ) from None
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError("ASSISTANT_AUTOMATED_SENDER_PATTERNS must be a JSON list of strings")
        for pattern in value:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regex in automated_sender_patterns: {exc}") from None
        return value

    @field_validator("llm_base_url")
    @classmethod
    def _llm_must_be_loopback(cls, value: str) -> str:
        if not is_loopback_url(value):
            raise ValueError(f"llm_base_url must be a loopback http(s) URL, got {value!r}")
        return value.rstrip("/")

    @field_validator("llm_chat_template_kwargs", mode="before")
    @classmethod
    def _parse_template_kwargs(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            hint = ""
            if any(ch in text for ch in "\u201c\u201d\u2018\u2019"):
                hint = ' It contains curly quotes; retype them as plain double quotes (").'
            elif "'" in text:
                hint = ' JSON needs double quotes ("), not single quotes.'
            raise ValueError(
                "ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS must be a JSON object, e.g. "
                '{"reasoning_effort": "low"}.' + hint
            ) from None
        if not isinstance(parsed, dict):
            raise ValueError("ASSISTANT_LLM_CHAT_TEMPLATE_KWARGS must be a JSON object ({...})")
        return parsed

    @cached_property
    def evalset_dir(self) -> Path:
        return self.data_dir / "evalset"

    @cached_property
    def evals_dir(self) -> Path:
        return self.data_dir / "evals"

    @cached_property
    def db_path(self) -> Path:
        return self.data_dir / "assistant.db"

    @cached_property
    def run_lock_path(self) -> Path:
        return self.data_dir / "run.lock"

    @cached_property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @cached_property
    def token_cache_path(self) -> Path:
        return self.data_dir / "token_cache.bin"

    def identity(self) -> UserIdentity:
        return UserIdentity(
            name=self.user_name or "the mailbox owner",
            email=self.user_email or "unknown",
            role=self.user_role or "unspecified",
        )

    def require_graph_app(self) -> tuple[str, str]:
        """Return (tenant_id, client_id), or raise ConfigError naming what is missing."""
        missing = [
            name
            for name, value in (
                ("ASSISTANT_TENANT_ID", self.tenant_id),
                ("ASSISTANT_CLIENT_ID", self.client_id),
            )
            if not value
        ]
        if missing:
            raise ConfigError(f"Missing setting(s): {', '.join(missing)}. See .env.example.")
        return self.tenant_id, self.client_id


def load_settings() -> Settings:
    return Settings()


ENV_PREFIX = "ASSISTANT_"
# Keys that may appear in .env without being assistant settings (see .env.example).
DOTENV_INFORMATIONAL_KEYS = frozenset({"LLAMA_MODEL_PATH"})


@dataclass(frozen=True, slots=True)
class UnknownSetting:
    key: str
    source: str  # ".env" or "environment"
    suggestion: str | None


def known_setting_keys() -> frozenset[str]:
    return frozenset(f"{ENV_PREFIX}{name}".upper() for name in Settings.model_fields)


def find_unknown_settings(
    env_file: Path = Path(".env"), environ: Mapping[str, str] | None = None
) -> list[UnknownSetting]:
    """Keys that look like settings but match none, so they would be silently ignored.

    Checks every key in `env_file`, and every ASSISTANT_* environment variable. Matching is
    case-insensitive, like the settings loader.
    """
    known = known_setting_keys()
    environ = os.environ if environ is None else environ
    found: list[UnknownSetting] = []

    def check(key: str, source: str) -> None:
        upper = key.upper()
        if upper in known:
            return
        match = difflib.get_close_matches(upper, sorted(known), n=1, cutoff=0.75)
        found.append(UnknownSetting(key, source, match[0] if match else None))

    if env_file.is_file():
        for key in dotenv_values(env_file):
            if key.upper() not in DOTENV_INFORMATIONAL_KEYS:
                check(key, ".env")
    for key in environ:
        if key.upper().startswith(ENV_PREFIX):
            check(key, "environment")
    return sorted(found, key=lambda u: (u.source, u.key))
