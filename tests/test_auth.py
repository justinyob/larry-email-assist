"""MSAL sign-in wrapper and token cache construction (MSAL itself is faked)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from assistant.graph import auth
from assistant.graph.auth import (
    PHASE_0_SCOPES,
    PHASE_1_SCOPES,
    PHASE_3_SCOPES,
    SCOPES,
    Authenticator,
    AuthError,
    NotSignedIn,
    build_token_cache,
    validate_scopes,
)


class FakeApp:
    def __init__(
        self, accounts: list[dict[str, Any]] | None = None, silent: dict[str, Any] | None = None
    ) -> None:
        self.accounts = accounts or []
        self.silent = silent
        self.calls: list[tuple[str, Any]] = []

    def get_accounts(self, username: str | None = None) -> list[dict[str, Any]]:
        return self.accounts

    def acquire_token_silent(
        self, scopes: list[str], account: dict[str, Any] | None, **kwargs: Any
    ) -> dict[str, Any] | None:
        self.calls.append(("silent", scopes))
        return self.silent

    def acquire_token_interactive(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("interactive", scopes))
        return {"access_token": "interactive-token"}

    def initiate_device_flow(
        self, scopes: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self.calls.append(("device_init", scopes))
        return {
            "user_code": "ABCD",
            "message": "Go to https://microsoft.com/devicelogin and enter ABCD",
        }

    def acquire_token_by_device_flow(self, flow: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("device", flow["user_code"]))
        return {"access_token": "device-token"}


def make(app: FakeApp) -> Authenticator:
    return Authenticator("tenant", "client", app=app)


def test_scopes_per_phase_exclude_reserved_and_mail_send() -> None:
    assert PHASE_0_SCOPES == ("User.Read",)
    assert PHASE_1_SCOPES == ("User.Read", "Mail.Read")
    assert PHASE_3_SCOPES == ("User.Read", "Mail.Read", "Mail.ReadWrite")
    assert SCOPES == PHASE_3_SCOPES  # reply drafts need Mail.ReadWrite; it cannot send
    for scopes in (PHASE_0_SCOPES, PHASE_1_SCOPES, PHASE_3_SCOPES, SCOPES):
        lowered = {s.lower() for s in scopes}
        assert not lowered & {"offline_access", "openid", "profile", "mail.send"}
        assert not any(s.startswith("mail.send") for s in lowered)
        # The only write scope is Mail.ReadWrite (Tasks.ReadWrite comes in Phase 5).
        assert {s for s in lowered if s.endswith(".readwrite")} <= {"mail.readwrite"}


@pytest.mark.parametrize("bad", [["User.Read", "offline_access"], ["openid"], ["Mail.Send"], []])
def test_validate_scopes_rejects(bad: list[str]) -> None:
    with pytest.raises(ValueError, match=r"."):
        validate_scopes(bad)


def test_silent_token_from_cache() -> None:
    app = FakeApp(accounts=[{"username": "u"}], silent={"access_token": "cached-token"})
    assert make(app).token() == "cached-token"
    assert app.calls == [("silent", ["User.Read", "Mail.Read", "Mail.ReadWrite"])]


def test_no_account_raises_not_signed_in_without_interactive() -> None:
    with pytest.raises(NotSignedIn):
        make(FakeApp()).token()


def test_falls_back_to_browser_sign_in() -> None:
    app = FakeApp()
    assert make(app).token(interactive=True) == "interactive-token"
    assert ("interactive", ["User.Read", "Mail.Read", "Mail.ReadWrite"]) in app.calls


def test_device_code_flow_echoes_instructions() -> None:
    app = FakeApp()
    seen: list[str] = []
    assert make(app).token(interactive=True, device_code=True, echo=seen.append) == "device-token"
    assert "ABCD" in seen[0]


def test_expired_silent_token_falls_back_when_interactive() -> None:
    app = FakeApp(accounts=[{"username": "u"}], silent=None)
    assert make(app).token(interactive=True) == "interactive-token"


def test_error_result_raises_auth_error() -> None:
    app = FakeApp(
        accounts=[{"username": "u"}],
        silent={"error": "invalid_grant", "error_description": "AADSTS70000"},
    )
    with pytest.raises(AuthError, match="invalid_grant"):
        make(app).token()


def test_real_msal_rejects_reserved_scopes() -> None:
    """Pins the MSAL behaviour that made us drop offline_access from code (msal 1.39)."""
    import msal

    app = msal.PublicClientApplication(
        "00000000-0000-0000-0000-000000000000",
        authority="https://login.microsoftonline.com/common",
        validate_authority=False,
        instance_discovery=False,
    )
    with pytest.raises(ValueError, match="reserved"):
        app._decorate_scope(["User.Read", "offline_access"])


def test_plaintext_cache_refused_unless_opted_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_keyring(location: str) -> None:
        raise RuntimeError("libsecret did not perform properly")

    monkeypatch.setattr(auth, "build_encrypted_persistence", no_keyring)
    path = tmp_path / "cache" / "token_cache.bin"
    with pytest.raises(AuthError, match="ALLOW_PLAINTEXT"):
        build_token_cache(path)
    assert not path.exists()

    cache = build_token_cache(path, allow_plaintext=True)
    assert cache is not None
    if os.name == "posix":  # Windows has no mode bits; the file sits in the user profile
        assert path.exists()
        assert (path.stat().st_mode & 0o777) == 0o600


def test_missing_gi_module_is_handled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def no_gi(location: str) -> None:
        raise ImportError("Unable to import module 'gi'")

    monkeypatch.setattr(auth, "build_encrypted_persistence", no_gi)
    with pytest.raises(AuthError, match="PyGObject"):
        build_token_cache(tmp_path / "token_cache.bin")
