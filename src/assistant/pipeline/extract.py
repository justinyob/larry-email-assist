"""Extraction stage helpers: build the model input from SQLite state, map its output to tasks."""

from __future__ import annotations

from assistant.db.store import MessageRow, NewTask, Store, TaskRow
from assistant.llm.schemas import ExtractInput, ExtractOutput, MessageInput, Person, TaskInput
from assistant.mailbox import EmailAddress

THREAD_CONTEXT = 3  # earlier messages passed with the latest one (docs/PLAN.md)


def person(address: EmailAddress | None) -> Person:
    if address is None:
        return Person(name="", address="unknown")
    return Person(name=address.name, address=address.address or "unknown")


def message_input(row: MessageRow) -> MessageInput:
    """Untrusted content, for the delimited user turn only. Body is truncated by the model."""
    return MessageInput(
        message_id=row.id,
        sender=person(row.sender),
        to=[person(a) for a in row.to],
        cc=[person(a) for a in row.cc],
        subject=row.subject or "",
        received_at=row.received_at,
        body=row.text_for_model,
    )


def task_input(task: TaskRow) -> TaskInput:
    return TaskInput(
        task_id=task.id,
        title=task.title,
        detail=task.detail or "",
        kind=task.kind,  # type: ignore[arg-type]  # stored from a validated TaskKind
        requester=task.requester or "",
        due_date=task.due_date,
        question_text=task.question_text,
    )


def build_extract_input(store: Store, row: MessageRow, open_tasks: list[TaskRow]) -> ExtractInput:
    return ExtractInput(
        message=message_input(row),
        thread=[message_input(m) for m in store.thread_before(row, THREAD_CONTEXT)],
        open_tasks=[task_input(t) for t in open_tasks],
    )


def _key(title: str) -> str:
    return " ".join(title.lower().split())


def tasks_from_output(
    output: ExtractOutput, row: MessageRow, open_tasks: list[TaskRow]
) -> list[NewTask]:
    """New tasks from the model's output. Drops exact repeats of open tasks in the thread,
    which the prompt already forbids, as a cheap guard against duplicates."""
    seen = {_key(t.title) for t in open_tasks}
    sender = row.sender.display() if row.sender else ""
    tasks: list[NewTask] = []
    for t in output.tasks:
        key = _key(t.title)
        if key in seen:
            continue
        seen.add(key)
        tasks.append(
            NewTask(
                title=t.title,
                detail=t.detail,
                kind=t.kind,
                requester=t.requester.strip() or sender,
                due_date=t.due_date,
                question_text=t.question_text,
            )
        )
    return tasks


def fallback_task(row: MessageRow, category: str) -> NewTask:
    """A task for an actionable message the extractor found nothing in.

    Triage said a reply or action is owed; dropping it would be a silent miss, which costs more
    than a vague task you dismiss in one click.
    """
    subject = (row.subject or "(no subject)").strip()
    reply = category == "needs_reply"
    title = f"{'Reply' if reply else 'Follow up'}: {subject}"
    return NewTask(
        title=title[:120],
        detail=f"Triage marked this message {category}, but no specific task was extracted.",
        kind="reply" if reply else "action",
        requester=row.sender.display() if row.sender else "",
        due_date=None,
        question_text=None,
    )
