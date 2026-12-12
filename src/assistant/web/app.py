"""Local review page with built-in evaluation (docs/PLAN.md, Phase 5a).

`assistant web` serves this on 127.0.0.1 only. Pages:

- /tasks: open tasks by day, with requester, subject, age, stale flag, status and draft state.
- /tasks/{id}: the thread, the draft, open questions, research sources, Open in Outlook, the
  actions (done, dismiss, reopen, redraft) and a blind 1-5 rating of the draft.
- /eval/research/{pair}: a blind A/B rating of one research pair (with and without hits).
- /health and /eval: counts and metrics; /api/summary: the same numbers as JSON.

Mail is untrusted: Jinja escapes everything, the page runs no script, and a link from mail or
search is followed only if it is https. Every write is a POST checked by web/security.py and
goes through Store methods (each in its own transaction), so the runner and the page can share
the database. Each request opens its own connection (SQLite connections stay on one thread).
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Annotated, Any

import httpx
import jinja2
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from assistant import actions, taskview
from assistant.config import Settings
from assistant.db.store import (
    ACTIVE_TASK_STATUSES,
    REPLY_TASK_KINDS,
    Draft,
    MessageRow,
    Store,
    TaskNotFound,
    TaskStateError,
)
from assistant.evals.rate import (
    SCORES,
    append_rating,
    load_ratings,
    rating_for,
    rating_key,
    ratings_path,
    text_hash,
)
from assistant.evals.research import (
    PairRating,
    ResearchPair,
    append_pair_rating,
    load_pair_ratings,
    load_pairs,
    pair_ratings_path,
    pairs_path,
)
from assistant.evals.summary import BUCKETS, Summary, build_summary
from assistant.web.security import SESSION_COOKIE, Guard

THREAD_MESSAGES = 5
# The form token field. Module level: FastAPI resolves these annotations from module globals.
Token = Annotated[str, Form()]

# Outcomes shown after an action. Fixed text only: nothing from the request is echoed.
NOTES = {
    "done": "Marked done.",
    "dismissed": "Dismissed. It counts as a task that should not have been made.",
    "reopened": "Reopened.",
    "reopened_logged": "Reopened, and logged for the resolve eval.",
    "redraft": "A new draft is asked for; it is written on the next run.",
    "rated": "Rating saved.",
    "pair_rated": "Comparison saved.",
    "not_active": "That task is no longer open, so nothing changed.",
    "not_closed": "That task is already open, so nothing changed.",
    "not_reply": "Only reply tasks get drafts.",
    "draft_changed": "The draft changed since the page was shown; rate the new text.",
    "no_pairs": "No unrated research pairs. Make some with `assistant eval research --generate N`.",
}


def safe_link(url: str | None) -> str | None:
    """A link from mail or search, only if it is https (never javascript: and the like)."""
    if url and url.lower().startswith("https://"):
        return url
    return None


def default_llm_health(base_url: str) -> Callable[[], bool]:
    """GET /health on llama-server (a loopback address; see Settings)."""

    def check() -> bool:
        try:
            return httpx.get(f"{base_url.rstrip('/')}/health", timeout=3.0).status_code == 200
        except httpx.HTTPError:
            return False

    return check


@dataclass(frozen=True, slots=True)
class Recipient:
    label: str
    external: bool


def create_app(
    settings: Settings,
    *,
    port: int | None = None,
    llm_health: Callable[[], bool] | None = None,
    guard: Guard | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    port = port or settings.web_port
    guard = guard or Guard(port)
    health_check = llm_health or default_llm_health(settings.llm_base_url)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.middleware("http")(guard.middleware)

    env = jinja2.Environment(
        loader=jinja2.PackageLoader("assistant.web", "templates"),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    env.globals["safe_link"] = safe_link
    env.globals["scores"] = SCORES
    env.globals["buckets"] = BUCKETS
    env.filters["pct"] = lambda v: "-" if v is None else f"{v:.0%}"
    env.filters["num"] = lambda v, spec=".2f": "-" if v is None else format(v, spec)
    templates = Jinja2Templates(env=env)
    css = resources.files("assistant.web").joinpath("style.css").read_text(encoding="utf-8")

    @contextmanager
    def opened() -> Iterator[Store]:
        store = Store.open(settings.db_path)
        try:
            yield store
        finally:
            store.close()

    def page(request: Request, name: str, **context: Any) -> HTMLResponse:
        note_key = request.query_params.get("note", "")
        context.setdefault("note", NOTES.get(note_key))
        context["token"] = request.state.form_token
        return templates.TemplateResponse(request=request, name=name, context=context)

    def require_token(request: Request, token: str) -> None:
        # The cookie the browser sent, not one the middleware just made for this request.
        if not guard.token_ok(request.cookies.get(SESSION_COOKIE), token):
            raise HTTPException(status_code=403, detail="Refused (form token).")

    def back(task_id: int, note: str) -> RedirectResponse:
        return RedirectResponse(f"/tasks/{task_id}?note={note}", status_code=303)

    # -- tasks -------------------------------------------------------------------------------

    @app.get("/")
    def home() -> RedirectResponse:
        return RedirectResponse("/tasks", status_code=303)

    @app.get("/style.css")
    def style() -> Response:
        return Response(css, media_type="text/css")

    @app.get("/tasks", response_class=HTMLResponse)
    def tasks(request: Request, all: int = 0) -> HTMLResponse:
        include_closed = bool(all)
        statuses = (
            ("open", "drafted", "done", "dismissed") if include_closed else ACTIVE_TASK_STATUSES
        )
        with opened() as store:
            items = store.list_tasks(statuses)
            drafts = store.latest_drafts_by_task()
            blocked = store.blocked_by_edited_draft()
        current = now()
        stale_after = timedelta(days=settings.stale_task_days)
        days: dict[str, list[dict[str, Any]]] = {}
        for item in sorted(items, key=lambda i: (i.received_at, i.task.id), reverse=True):
            t = item.task
            if t.id in blocked:
                state = f"waiting on your edited draft #{blocked[t.id]} in this thread"
            elif t.id in drafts:
                state = taskview.draft_state(drafts[t.id], t.id)
            else:
                state = "no draft" if t.kind in REPLY_TASK_KINDS else "action, no draft"
            day = item.received_at.astimezone().date().isoformat()
            days.setdefault(day, []).append(
                {
                    "task": t,
                    "subject": item.subject,
                    "age": taskview.age(item.received_at, current),
                    "stale": t.status in ACTIVE_TASK_STATUSES
                    and current - item.received_at >= stale_after,
                    "draft": state,
                }
            )
        return page(request, "tasks.html", days=days, include_closed=include_closed)

    def _recipients(
        store: Store, draft: Draft | None, source: MessageRow | None
    ) -> list[Recipient]:
        """Who a reply-all draft goes to, minus you; external means another mail domain."""
        target = None
        if draft is not None and draft.reply_to_message_id:
            target = store.get_message(draft.reply_to_message_id)
        target = target or source
        if target is None:
            return []
        own = store.own_addresses() | {a.lower() for a in settings.user_aliases}
        if settings.user_email:
            own.add(settings.user_email.lower())
        domains = {a.rsplit("@", 1)[-1] for a in own if "@" in a}
        seen: set[str] = set()
        found: list[Recipient] = []
        for addr in [target.sender, *target.to, *target.cc]:
            if addr is None or not addr.address:
                continue
            key = addr.address.lower()
            if key in own or key in seen:
                continue
            seen.add(key)
            found.append(Recipient(addr.display(), key.rsplit("@", 1)[-1] not in domains))
        return found

    def _unrated_pair(conversation_id: str) -> ResearchPair | None:
        pairs = load_pairs(pairs_path(settings.evalset_dir))
        rated = load_pair_ratings(pair_ratings_path(settings.evalset_dir))
        for pair in pairs:
            if pair.conversation_id == conversation_id and pair.pair_id not in rated:
                return pair
        return None

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, task_id: int) -> HTMLResponse:
        with opened() as store:
            task = store.get_task(task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="No such task.")
            source = store.get_message(task.source_message_id)
            thread = store.conversation_tail(task.conversation_id, THREAD_MESSAGES)
            draft = store.latest_draft_for_task(task.id)
            hit_task_ids = list(draft.task_ids) if draft is not None else [task.id]
            if task.id not in hit_task_ids:
                hit_task_ids.append(task.id)
            hits = store.research_hits(hit_task_ids)
            recipients = _recipients(store, draft, source)
            blocked = store.blocked_by_edited_draft().get(task.id)
        rating = None
        if draft is not None and draft.body_text:
            ratings = load_ratings(ratings_path(settings.evalset_dir))
            found = ratings.get(rating_key(draft.id, text_hash(draft.body_text)))
            rating = None if found is None else found.score
        used = [h for h in hits if h.used]
        external = [r for r in recipients if r.external]
        warn_external = bool(used) and bool(external) and draft is not None
        if blocked is not None:
            draft_line = f"waiting on your edited draft #{blocked} in this thread"
        elif draft is not None:
            draft_line = taskview.draft_state(draft, task.id)
        else:
            draft_line = None
        return page(
            request,
            "task.html",
            task=task,
            source=source,
            thread=thread,
            draft=draft,
            draft_line=draft_line,
            todo_line=taskview.todo_state(task),
            draft_sha=None if draft is None else text_hash(draft.body_text),
            rateable=draft is not None and bool(draft.body_text) and draft.status != "failed",
            rating=rating,
            hits=hits,
            recipients=recipients,
            warn_external=warn_external,
            active=task.status in ACTIVE_TASK_STATUSES,
            reply_kind=task.kind in REPLY_TASK_KINDS,
            pair=_unrated_pair(task.conversation_id),
        )

    @app.post("/tasks/{task_id}/done")
    def done(request: Request, task_id: int, token: Token = "") -> RedirectResponse:
        return _close(request, task_id, token, "done")

    @app.post("/tasks/{task_id}/dismiss")
    def dismiss(request: Request, task_id: int, token: Token = "") -> RedirectResponse:
        return _close(request, task_id, token, "dismissed")

    def _close(
        request: Request, task_id: int, token: str, status: actions.CloseStatus
    ) -> RedirectResponse:
        require_token(request, token)
        with opened() as store:
            try:
                actions.close(store, task_id, status)
            except TaskNotFound as exc:
                raise HTTPException(status_code=404, detail="No such task.") from exc
            except TaskStateError:
                return back(task_id, "not_active")
        return back(task_id, status)

    @app.post("/tasks/{task_id}/reopen")
    def reopen(
        request: Request,
        task_id: int,
        verdict: Annotated[str, Form()] = "partial",
        token: Token = "",
    ) -> RedirectResponse:
        require_token(request, token)
        if verdict not in ("partial", "no"):
            raise HTTPException(status_code=422, detail="verdict must be partial or no")
        with opened() as store:
            try:
                outcome = actions.reopen(
                    store,
                    settings.evalset_dir,
                    task_id,
                    "no" if verdict == "no" else "partial",
                )
            except TaskNotFound as exc:
                raise HTTPException(status_code=404, detail="No such task.") from exc
            except TaskStateError:
                return back(task_id, "not_closed")
        return back(task_id, "reopened_logged" if outcome.logged else "reopened")

    @app.post("/tasks/{task_id}/redraft")
    def redraft(request: Request, task_id: int, token: Token = "") -> RedirectResponse:
        require_token(request, token)
        with opened() as store:
            task = store.get_task(task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="No such task.")
            if task.kind not in REPLY_TASK_KINDS:
                return back(task_id, "not_reply")
            try:
                actions.redraft(store, task_id)
            except TaskStateError:
                return back(task_id, "not_active")
        return back(task_id, "redraft")

    @app.post("/tasks/{task_id}/sources/{hit_id}")
    def open_source(request: Request, task_id: int, hit_id: int, token: Token = "") -> Response:
        """A click on a research source: recorded as useful, then on to its link."""
        require_token(request, token)
        with opened() as store:
            url = store.record_hit_click(task_id, hit_id)
        if url is None:
            raise HTTPException(status_code=404, detail="No such source.")
        link = safe_link(url)
        if link is None:
            raise HTTPException(status_code=400, detail="This source has no https link.")
        return RedirectResponse(link, status_code=303)

    @app.post("/drafts/{draft_id}/rate")
    def rate(
        request: Request,
        draft_id: int,
        score: Annotated[int, Form(ge=1, le=5)],
        sha: Annotated[str, Form()],
        task_id: Annotated[int, Form()],
        token: Token = "",
    ) -> RedirectResponse:
        """One-click, blind 1-5 rating of the draft text shown, into the same file and metric
        as `assistant eval rate`."""
        require_token(request, token)
        with opened() as store:
            draft = store.get_draft(draft_id)
        if draft is None or task_id not in draft.task_ids:
            raise HTTPException(status_code=404, detail="No such draft.")
        if text_hash(draft.body_text) != sha:
            return back(task_id, "draft_changed")
        append_rating(ratings_path(settings.evalset_dir), rating_for(draft, score))
        return back(task_id, "rated")

    # -- research pairs ----------------------------------------------------------------------

    def _pair(pair_id: str) -> ResearchPair:
        for pair in load_pairs(pairs_path(settings.evalset_dir)):
            if pair.pair_id == pair_id:
                return pair
        raise HTTPException(status_code=404, detail="No such pair.")

    @app.get("/eval/research", response_class=HTMLResponse)
    def next_pair(request: Request) -> Response:
        pairs = load_pairs(pairs_path(settings.evalset_dir))
        rated = load_pair_ratings(pair_ratings_path(settings.evalset_dir))
        pending = [p for p in pairs if p.pair_id not in rated]
        if not pending:
            return RedirectResponse("/eval?note=no_pairs", status_code=303)
        pick = random.choice(pending)  # noqa: S311 - sampling, not security
        return RedirectResponse(f"/eval/research/{pick.pair_id}", status_code=303)

    @app.get("/eval/research/{pair_id}", response_class=HTMLResponse)
    def pair_page(request: Request, pair_id: str) -> HTMLResponse:
        """Tasks, thread and drafts A and B. No sources, model or which is which."""
        pair = _pair(pair_id)
        with_first = guard.keyed_bit(pair.pair_id)
        first, second = (
            (pair.with_text, pair.without_text)
            if with_first
            else (pair.without_text, pair.with_text)
        )
        with opened() as store:
            tasks = [t for t in (store.get_task(i) for i in pair.task_ids) if t is not None]
            thread = store.conversation_tail(pair.conversation_id, 3)
        rated = load_pair_ratings(pair_ratings_path(settings.evalset_dir)).get(pair.pair_id)
        return page(
            request,
            "pair.html",
            pair=pair,
            tasks=tasks,
            thread=thread,
            draft_a=first,
            draft_b=second,
            rated=rated is not None,
        )

    @app.post("/eval/research/{pair_id}")
    def rate_pair(
        request: Request,
        pair_id: str,
        score_a: Annotated[int, Form(ge=1, le=5)],
        score_b: Annotated[int, Form(ge=1, le=5)],
        token: Token = "",
    ) -> RedirectResponse:
        """Scores for A and B, stored as with / without research like `eval research`."""
        require_token(request, token)
        pair = _pair(pair_id)
        with_first = guard.keyed_bit(pair.pair_id)
        score_with, score_without = (score_a, score_b) if with_first else (score_b, score_a)
        append_pair_rating(
            pair_ratings_path(settings.evalset_dir),
            PairRating(
                pair_id=pair.pair_id,
                score_with=score_with,
                score_without=score_without,
                with_shown_first=with_first,
            ),
        )
        return RedirectResponse("/eval?note=pair_rated", status_code=303)

    # -- health, eval, summary ---------------------------------------------------------------

    def summary() -> Summary:
        with opened() as store:
            return build_summary(
                store,
                evals_dir=settings.evals_dir,
                evalset_dir=settings.evalset_dir,
                llm_server_ok=health_check(),
                llm_server_url=settings.llm_base_url,
                now=now(),
                retention_days=settings.retention_days,
            )

    @app.get("/health", response_class=HTMLResponse)
    def health_page(request: Request) -> HTMLResponse:
        return page(request, "health.html", s=summary())

    @app.get("/eval", response_class=HTMLResponse)
    def eval_page(request: Request) -> HTMLResponse:
        return page(request, "eval.html", s=summary())

    @app.get("/api/summary")
    def api_summary() -> JSONResponse:
        """Counts, ids, statuses, metrics and error types only. Safe for Claude Code."""
        return JSONResponse(summary().model_dump(mode="json"))

    return app
