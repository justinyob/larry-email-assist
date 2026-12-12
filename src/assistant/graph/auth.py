"""MSAL delegated sign-in with an encrypted, persistent token cache.

- Public client, single tenant. Browser sign-in (redirect http://localhost) by default; device-code
  sign-in as a fallback, which needs "Allow public client flows" on the app registration and may be
  blocked by Conditional Access.
- Scopes are requested per phase. MSAL adds `offline_access`, `openid` and `profile` itself and
  raises ValueError if they are passed, so they never appear here. All three must still be on
  the app registration as Delegated permissions with consent, or every sign-in stops at "admin
  approval required" (docs/DEPLOY.md, step 2).
- The cache is encrypted by msal-extensions: DPAPI on Windows, Keychain on macOS, libsecret on
  Linux (needs PyGObject and a running secret service such as gnome-keyring). A plaintext cache
  is refused unless explicitly allowed.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

import msal
from msal_extensions import FilePersistence, PersistedTokenCache, build_encrypted_persistence

log = logging.getLogger(__name__)

# Scopes per phase (docs/PLAN.md access table). Never Mail.Send.
PHASE_0_SCOPES: tuple[str, ...] = ("User.Read",)
PHASE_1_SCOPES: tuple[str, ...] = (*PHASE_0_SCOPES, "Mail.Read")
# Phase 3: reply drafts (createReplyAll, PATCH on our own drafts). Mail.ReadWrite cannot send.
PHASE_3_SCOPES: tuple[str, ...] = (*PHASE_1_SCOPES, "Mail.ReadWrite")
# What this build asks for. Adding a scope makes the next sign-in ask for consent again.
SCOPES: tuple[str, ...] = PHASE_3_SCOPES
# Phase 4: search permissions per research source, added only for the sources turned on.
# Mail search is covered by Mail.Read. Files.Read.All is enough for driveItem search.
RESEARCH_SCOPES: dict[str, tuple[str, ...]] = {
    "message": (),
    # chatMessage search needs both: Graph's 403 says "requires ... Chat.Read or
    # Chat.ReadWrite, ChannelMessage.Read.All" (seen 2026-12-12), although the search docs
    # list them as alternatives.
    "chat": ("Chat.Read", "ChannelMessage.Read.All"),
    "file": ("Files.Read.All",),
}


# Phase 5b: To Do mirror, only when ASSISTANT_TODO_SYNC is on.
TODO_SCOPES: tuple[str, ...] = ("Tasks.ReadWrite",)


def scopes_for(research_sources: Sequence[str] = (), *, todo: bool = False) -> tuple[str, ...]:
    """The scopes to ask for: the Phase 3 set, plus those the research sources need, plus
    Tasks.ReadWrite when To Do sync is on."""
    extra = [scope for source in research_sources for scope in RESEARCH_SCOPES[source]]
    if todo:
        extra.extend(TODO_SCOPES)
    return tuple(dict.fromkeys((*SCOPES, *extra)))


RESERVED_SCOPES = frozenset({"openid", "profile", "offline_access"})
FORBIDDEN_SCOPES = frozenset({"mail.send", "mail.send.shared"})


class AuthError(Exception):
    """Sign-in or token acquisition failed."""


class NotSignedIn(AuthError):
    """No cached account; run an interactive sign-in first (`assistant whoami`)."""


class PublicClientApp(Protocol):
    """The subset of msal.PublicClientApplication used here (lets tests substitute a fake)."""

    def get_accounts(self, username: str | None = None) -> list[dict[str, Any]]: ...

    def acquire_token_silent(
        self, scopes: list[str], account: dict[str, Any] | None, **kwargs: Any
    ) -> dict[str, Any] | None: ...

    def acquire_token_interactive(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]: ...

    def initiate_device_flow(
        self, scopes: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]: ...

    def acquire_token_by_device_flow(
        self, flow: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]: ...


def validate_scopes(scopes: Sequence[str]) -> list[str]:
    lowered = {s.lower() for s in scopes}
    if lowered & RESERVED_SCOPES:
        raise ValueError(
            f"Reserved scopes are added by MSAL; do not pass {sorted(lowered & RESERVED_SCOPES)}"
        )
    if lowered & FORBIDDEN_SCOPES:
        raise ValueError("Mail.Send must never be requested")
    if not scopes:
        raise ValueError("At least one scope is required")
    return list(scopes)


def build_token_cache(path: Path, *, allow_plaintext: bool = False) -> PersistedTokenCache:
    """Persistent MSAL cache at `path`, encrypted by the OS; plaintext only if allowed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        persistence = build_encrypted_persistence(str(path))
    except (ImportError, RuntimeError, OSError) as exc:
        if not allow_plaintext:
            raise AuthError(
                "Encrypted token cache is unavailable on this machine "
                f"({type(exc).__name__}). On Linux install PyGObject (`uv sync --extra "
                "linux-keyring`) and run a secret service such as gnome-keyring. To accept a "
                "plaintext cache instead, set ASSISTANT_ALLOW_PLAINTEXT_TOKEN_CACHE=true."
            ) from exc
        log.warning("Encrypted token cache unavailable; using a plaintext file (opted in).")
        persistence = FilePersistence(str(path))
        _restrict_permissions(path)
    return PersistedTokenCache(persistence)


def _restrict_permissions(path: Path) -> None:
    if os.name == "posix":
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)


def _token_or_raise(result: dict[str, Any] | None, action: str) -> str:
    if result and "access_token" in result:
        return str(result["access_token"])
    error = (result or {}).get("error", "unknown_error")
    desc = (result or {}).get("error_description", "")
    raise AuthError(f"{action} failed: {error} {desc}".strip())


class Authenticator:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        *,
        token_cache: msal.TokenCache | None = None,
        scopes: Sequence[str] = SCOPES,
        app: PublicClientApp | None = None,
    ) -> None:
        self.scopes = validate_scopes(scopes)
        self._app: PublicClientApp = app or msal.PublicClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            token_cache=token_cache,
        )

    def token_silent(self) -> str:
        """Access token from cache, refreshing it if needed. Raises NotSignedIn."""
        accounts = self._app.get_accounts()
        if not accounts:
            raise NotSignedIn(
                "No signed-in account in the token cache. Run `assistant whoami` to sign in."
            )
        result = self._app.acquire_token_silent(self.scopes, account=accounts[0])
        if not result:
            raise NotSignedIn(
                "Cached sign-in expired or needs consent for new scopes. "
                "Run `assistant whoami` to sign in again."
            )
        return _token_or_raise(result, "Silent token refresh")

    def sign_in(self, *, device_code: bool = False, echo: Callable[[str], None] = print) -> str:
        if device_code:
            flow = self._app.initiate_device_flow(scopes=self.scopes)
            if "user_code" not in flow:
                raise AuthError(
                    f"Device flow could not start: {flow.get('error_description', flow)}"
                )
            echo(str(flow["message"]))
            return _token_or_raise(
                self._app.acquire_token_by_device_flow(flow), "Device-code sign-in"
            )
        return _token_or_raise(
            self._app.acquire_token_interactive(self.scopes, prompt="select_account"),
            "Browser sign-in",
        )

    def token(
        self,
        *,
        interactive: bool = False,
        device_code: bool = False,
        echo: Callable[[str], None] = print,
    ) -> str:
        """Silent token, falling back to sign-in when `interactive` is set."""
        try:
            return self.token_silent()
        except NotSignedIn:
            if not interactive:
                raise
            return self.sign_in(device_code=device_code, echo=echo)
