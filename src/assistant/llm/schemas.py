"""Pydantic models for every LLM stage: inputs (what we send) and outputs (what the model returns).

Output models are exported as JSON Schema and sent in `response_format`, so the same model both
constrains generation (llama.cpp grammar) and validates the reply. Keep output models within the
JSON Schema subset llama.cpp supports: see `SUPPORTED_SCHEMA_KEYS`, enforced by tests.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

MAX_BODY_CHARS: Final = 6000
TRUNCATION_MARK: Final = "\n[... truncated]"

Stage = Literal["triage", "extract", "resolve", "plan_research", "draft"]
STAGES: Final[tuple[Stage, ...]] = ("triage", "extract", "resolve", "plan_research", "draft")

Category = Literal["needs_reply", "action_for_me", "fyi", "automated", "meeting"]
TaskKind = Literal["reply", "action", "both"]
Verdict = Literal["yes", "partial", "no"]
ResearchEntity = Literal["message", "chat", "file"]

ShortText = Annotated[str, StringConstraints(min_length=1, max_length=200)]
IsoDate = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_iso_date(value: str | None) -> str | None:
    if value is not None:
        date.fromisoformat(value)  # raises ValueError for e.g. 2026-13-45
    return value


# ---------------------------------------------------------------------------------------------
# Inputs. All of this is untrusted data and is only ever placed in the delimited user turn.
# ---------------------------------------------------------------------------------------------


class Person(_Strict):
    name: str = ""
    address: str


class MessageInput(_Strict):
    message_id: str
    sender: Person
    to: list[Person] = Field(default_factory=list)
    cc: list[Person] = Field(default_factory=list)
    subject: str = ""
    received_at: datetime
    body: str = Field(description="Unique body (no quoted thread), truncated.")

    @field_validator("body")
    @classmethod
    def _truncate(cls, value: str) -> str:
        if len(value) <= MAX_BODY_CHARS:
            return value
        return value[: MAX_BODY_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK


class TaskInput(_Strict):
    task_id: int | None = None
    title: str
    detail: str = ""
    kind: TaskKind
    requester: str = ""
    due_date: str | None = None
    question_text: str | None = None


class ResearchHitInput(_Strict):
    number: int = Field(ge=1)
    source_type: ResearchEntity
    title: str = ""
    snippet: str = ""
    author: str = ""
    date: str = ""
    web_url: str = ""


class TriageInput(_Strict):
    message: MessageInput


class ExtractInput(_Strict):
    message: MessageInput
    thread: list[MessageInput] = Field(default_factory=list, max_length=3)
    open_tasks: list[TaskInput] = Field(default_factory=list)


class ResolveInput(_Strict):
    task: TaskInput
    # The message the task was extracted from, so a short reply ("Approved.") can be judged
    # against the actual ask. None when it is no longer stored.
    request: MessageInput | None = None
    reply: MessageInput


class PlanResearchInput(_Strict):
    task: TaskInput
    thread: list[MessageInput] = Field(default_factory=list, max_length=3)


class DraftInput(_Strict):
    # Every open reply task in the conversation: one draft answers them all (Phase 3).
    tasks: list[TaskInput] = Field(min_length=1, max_length=10)
    thread: list[MessageInput] = Field(default_factory=list, max_length=3)
    research_hits: list[ResearchHitInput] = Field(default_factory=list)
    style_examples: list[str] = Field(default_factory=list, max_length=5)


# ---------------------------------------------------------------------------------------------
# Outputs. Every field is required (nullable where optional) so the grammar is simple and the
# model always emits every key. Length caps stop runaway generation.
# ---------------------------------------------------------------------------------------------


class TriageOutput(_Strict):
    category: Category
    addressed_to_me: bool
    reason: str = Field(min_length=1, max_length=400)


class ExtractedTask(_Strict):
    title: str = Field(min_length=1, max_length=120)
    detail: str = Field(max_length=600)
    kind: TaskKind
    requester: str = Field(max_length=200)
    due_date: IsoDate | None
    question_text: str | None = Field(max_length=600)

    check_due_date = field_validator("due_date")(_check_iso_date)


class ExtractOutput(_Strict):
    tasks: list[ExtractedTask] = Field(max_length=10)


class ResolveOutput(_Strict):
    resolved: Verdict
    note: str = Field(max_length=400)


class ResearchQuery(_Strict):
    entity: ResearchEntity
    text: ShortText


class PlanResearchOutput(_Strict):
    queries: list[ResearchQuery] = Field(max_length=3)


class DraftOutput(_Strict):
    body: str = Field(min_length=1, max_length=6000)
    open_questions: list[Annotated[str, StringConstraints(min_length=1, max_length=300)]] = Field(
        max_length=10
    )
    sources_used: list[Annotated[int, Field(ge=1, le=50)]] = Field(max_length=10)


# ---------------------------------------------------------------------------------------------
# Stage registry
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StageSpec[I: BaseModel, O: BaseModel]:
    name: Stage
    input_model: type[I]
    output_model: type[O]
    temperature: float  # 0 for classification-like stages, ~0.4 for drafting (docs/PLAN.md)
    max_tokens: int  # output budget, before any configured reasoning allowance


TRIAGE: Final = StageSpec("triage", TriageInput, TriageOutput, 0.0, 512)
EXTRACT: Final = StageSpec("extract", ExtractInput, ExtractOutput, 0.0, 2048)
RESOLVE: Final = StageSpec("resolve", ResolveInput, ResolveOutput, 0.0, 512)
PLAN_RESEARCH: Final = StageSpec("plan_research", PlanResearchInput, PlanResearchOutput, 0.0, 512)
DRAFT: Final = StageSpec("draft", DraftInput, DraftOutput, 0.4, 3072)

STAGE_SPECS: Final[dict[Stage, StageSpec[Any, Any]]] = {
    spec.name: spec for spec in (TRIAGE, EXTRACT, RESOLVE, PLAN_RESEARCH, DRAFT)
}


# JSON Schema keywords llama.cpp's json-schema-to-grammar honours (grammars/README.md). Anything
# else is "skipped silently", so an output schema using it would not be enforced by the grammar.
SUPPORTED_SCHEMA_KEYS: Final = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "description",
    }
)
_DROP_KEYS: Final = frozenset({"title", "default", "$defs"})


def output_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema for an output model with every $ref inlined and titles/defaults removed.

    llama.cpp documents nested $refs as broken, so the schema sent to the server is flat.
    """
    raw = model.model_json_schema()
    defs: dict[str, Any] = raw.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].rsplit("/", 1)[-1]
                return resolve(copy.deepcopy(defs[name]))
            out: dict[str, Any] = {}
            for key, value in node.items():
                if key in _DROP_KEYS:
                    continue
                if key == "properties":
                    # Keys here are field names (a field may be called "title"), not keywords.
                    out[key] = {field: resolve(sub) for field, sub in value.items()}
                else:
                    out[key] = resolve(value)
            return out
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    schema: dict[str, Any] = resolve(raw)
    return schema
