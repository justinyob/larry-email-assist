"""Review page rules (docs/PLAN.md, Phase 5a): loopback only, Host and Origin checked, every
action a POST with a per-session form token, GET never changes anything."""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from assistant.cli import app as cli_app
from assistant.web.security import SECURITY_HEADERS, SESSION_COOKIE
from tests.webkit import BASE_URL, ORIGIN, Seeded, Web, make_web, seed


@pytest.fixture
def web() -> Web:
    return make_web()


@pytest.fixture
def seeded(web: Web) -> Seeded:
    store = web.store()
    try:
        return seed(store, web.settings.evalset_dir, web.settings.evals_dir)
    finally:
        store.close()


def status_of(web: Web, task_id: int) -> str:
    store = web.store()
    try:
        task = store.get_task(task_id)
        assert task is not None
        return task.status
    finally:
        store.close()


@pytest.mark.parametrize(
    "host",
    [
        "evil.example.com",  # DNS rebinding: the attacker's name resolving to 127.0.0.1
        "evil.example.com:8765",
        "127.0.0.1",  # wrong port
        "127.0.0.1:9999",
        "0.0.0.0:8765",
        "[::1]:8765",
        "",
    ],
)
def test_other_host_names_are_refused(web: Web, host: str) -> None:
    response = web.client.get("/api/summary", headers={"Host": host})
    assert response.status_code == 421
    assert "Refused" in response.text


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765"])
def test_loopback_host_names_are_served(web: Web, host: str) -> None:
    assert web.client.get("/api/summary", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example.com"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
        {"Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},
    ],
)
def test_post_from_another_origin_is_refused(
    web: Web, seeded: Seeded, headers: dict[str, str]
) -> None:
    token = web.token()
    response = web.client.post(
        f"/tasks/{seeded.reply_task.id}/done", data={"token": token}, headers=headers
    )
    assert response.status_code == 403
    assert status_of(web, seeded.reply_task.id) == "drafted"


def test_post_without_origin_is_refused(web: Web, seeded: Seeded) -> None:
    token = web.token()
    del web.client.headers["Origin"]
    response = web.client.post(f"/tasks/{seeded.reply_task.id}/done", data={"token": token})
    assert response.status_code == 403
    assert status_of(web, seeded.reply_task.id) == "drafted"


@pytest.mark.parametrize("data", [{}, {"token": ""}, {"token": "0" * 64}])
def test_missing_or_wrong_form_token_is_refused(
    web: Web, seeded: Seeded, data: dict[str, str]
) -> None:
    web.token()  # a session exists
    response = web.client.post(f"/tasks/{seeded.reply_task.id}/dismiss", data=data)
    assert response.status_code == 403
    assert status_of(web, seeded.reply_task.id) == "drafted"


def test_token_from_another_session_is_refused(web: Web, seeded: Seeded) -> None:
    stolen = web.token()
    web.client.cookies.clear()
    web.client.cookies.set(SESSION_COOKIE, "x" * 43)  # another session
    response = web.client.post(f"/tasks/{seeded.reply_task.id}/done", data={"token": stolen})
    assert response.status_code == 403


def test_post_without_a_session_cookie_is_refused(web: Web, seeded: Seeded) -> None:
    token = web.token()
    web.client.cookies.clear()
    response = web.client.post(f"/tasks/{seeded.reply_task.id}/done", data={"token": token})
    assert response.status_code == 403
    assert status_of(web, seeded.reply_task.id) == "drafted"


def test_token_is_per_server_secret(seeded: Seeded) -> None:
    """A restart (new secret) voids forms from before it."""
    from assistant.web.security import Guard

    assert Guard(8765).token_for("s" * 43) != Guard(8765).token_for("s" * 43)


def test_valid_post_is_accepted(web: Web, seeded: Seeded) -> None:
    response: Any = web.post(f"/tasks/{seeded.reply_task.id}/done")
    assert response.status_code == 303
    assert status_of(web, seeded.reply_task.id) == "done"


@pytest.mark.parametrize(
    "path",
    ["/tasks/{t}/done", "/tasks/{t}/dismiss", "/tasks/{t}/redraft", "/tasks/{t}/reopen"],
)
def test_actions_are_post_only(web: Web, seeded: Seeded, path: str) -> None:
    response = web.client.get(path.format(t=seeded.reply_task.id))
    assert response.status_code == 405
    assert status_of(web, seeded.reply_task.id) == "drafted"


def test_session_cookie_is_strict_and_http_only(web: Web) -> None:
    response = web.client.get("/tasks")
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie


@pytest.mark.parametrize("path", ["/tasks", "/health", "/eval", "/api/summary", "/style.css"])
def test_security_headers_on_every_response(web: Web, path: str) -> None:
    response = web.client.get(path)
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert "script-src" not in SECURITY_HEADERS["Content-Security-Policy"]  # default-src 'none'


def test_refusals_carry_security_headers_too(web: Web) -> None:
    response = web.client.get("/tasks", headers={"Host": "evil.example.com"})
    assert response.headers["X-Frame-Options"] == "DENY"


def test_no_api_docs_are_served(web: Web) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert web.client.get(path).status_code == 404


def test_web_command_binds_to_loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing listens on a non-loopback address: the host is fixed, and there is no option to
    change it."""
    import uvicorn

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    result = CliRunner().invoke(cli_app, ["web", "--port", "8799"])
    assert result.exit_code == 0, result.output
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8799
    assert seen["proxy_headers"] is False
    refused = CliRunner().invoke(cli_app, ["web", "--host", "0.0.0.0"])  # noqa: S104
    assert refused.exit_code != 0


def test_base_url_matches_the_port() -> None:
    assert BASE_URL.endswith(":8765")
