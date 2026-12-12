"""Request checks for the review page (docs/PLAN.md, Phase 5a rules).

The page shows mail and changes tasks, and it listens on 127.0.0.1, which every other page in
your browser can also reach. So:

- Host must be 127.0.0.1:<port> or localhost:<port>. A DNS-rebinding page reaches the server
  under its own host name and is refused before anything runs.
- Every POST must carry an Origin header naming this server, and a form token. The token is an
  HMAC of the session cookie (random, HttpOnly, SameSite=Strict) under a secret made when the
  server starts, so another tab can neither read nor forge it, and a restart voids old forms.
- GET never changes anything.
- Responses forbid framing, caching, referrers and scripts, and cut window.opener links.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import PlainTextResponse

SESSION_COOKIE = "assistant_session"
SAFE_METHODS = frozenset({"GET", "HEAD"})

SECURITY_HEADERS = {
    # No scripts at all. Forms may post to this server, which may redirect a source click to
    # its https link (form-action covers redirects after a submit).
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self' https:; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class Guard:
    """Host, Origin and form-token checks for one server process."""

    def __init__(self, port: int, *, secret: bytes | None = None) -> None:
        self.port = port
        self._secret = secret or secrets.token_bytes(32)
        self.hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        self.origins = frozenset(f"http://{h}" for h in self.hosts)

    def token_for(self, session: str) -> str:
        return hmac.new(self._secret, session.encode("ascii"), hashlib.sha256).hexdigest()

    def token_ok(self, session: str | None, token: str | None) -> bool:
        if not session or not token:
            return False
        return hmac.compare_digest(self.token_for(session), token)

    def keyed_bit(self, value: str) -> bool:
        """A stable, secret coin flip per value (e.g. which draft of a pair is shown first)."""
        return bool(hmac.new(self._secret, value.encode("utf-8"), hashlib.sha256).digest()[0] & 1)

    def check(self, request: Request) -> str | None:
        """Why the request is refused, or None. Runs before any route."""
        if request.headers.get("host", "").lower() not in self.hosts:
            return "host"
        if request.method not in SAFE_METHODS:
            if request.headers.get("origin", "").lower() not in self.origins:
                return "origin"
            site = request.headers.get("sec-fetch-site")
            if site is not None and site != "same-origin":
                return "origin"
        return None

    async def middleware(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        refused = self.check(request)
        if refused is not None:
            code = 421 if refused == "host" else 403
            response: Response = PlainTextResponse(f"Refused ({refused}).", status_code=code)
        else:
            session = request.cookies.get(SESSION_COOKIE)
            new_session = None
            if not session or len(session) != 43:
                new_session = secrets.token_urlsafe(32)  # 43 characters
                session = new_session
            request.state.session = session
            request.state.form_token = self.token_for(session)
            response = await call_next(request)
            if new_session is not None:
                response.set_cookie(
                    SESSION_COOKIE,
                    new_session,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response
