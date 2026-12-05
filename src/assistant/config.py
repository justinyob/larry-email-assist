"""Runtime configuration, loaded from environment variables and an optional `.env` file.

Every setting has the prefix ``ASSISTANT_``; see `.env.example`.
"""

from __future__ import annotations

import ipaddress
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    llm_chat_template_kwargs: dict[str, Any] = Field(default_factory=dict)
    # Added to every stage's max_tokens, as headroom for models that always reason.
    llm_extra_max_tokens: int = Field(default=0, ge=0)

    poll_interval_s: int = Field(default=120, ge=10)

    @field_validator("llm_base_url")
    @classmethod
    def _llm_must_be_loopback(cls, value: str) -> str:
        if not is_loopback_url(value):
            raise ValueError(f"llm_base_url must be a loopback http(s) URL, got {value!r}")
        return value.rstrip("/")

    @cached_property
    def db_path(self) -> Path:
        return self.data_dir / "assistant.db"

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
