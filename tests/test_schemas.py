"""Stage schemas, synthetic inputs and prompt files."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from assistant.config import UserIdentity
from assistant.llm.prompting import load_prompt, render_system, render_user
from assistant.llm.schemas import (
    MAX_BODY_CHARS,
    STAGE_SPECS,
    STAGES,
    SUPPORTED_SCHEMA_KEYS,
    DraftOutput,
    ExtractOutput,
    MessageInput,
    PlanResearchOutput,
    ResolveOutput,
    TriageOutput,
    output_json_schema,
)
from assistant.llm.smoke import SMOKE_INPUTS

# Keys inside "properties" are field names, not keywords.
SCHEMA_CONTAINERS = {"properties"}


def walk_keywords(node: Any, parent: str | None = None) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if parent not in SCHEMA_CONTAINERS:
                found.add(key)
            found |= walk_keywords(value, key)
    elif isinstance(node, list):
        for item in node:
            found |= walk_keywords(item, None)
    return found


def test_five_stages() -> None:
    assert (
        set(STAGES)
        == set(STAGE_SPECS)
        == {"triage", "extract", "resolve", "plan_research", "draft"}
    )


@pytest.mark.parametrize("stage", STAGES)
def test_output_schema_uses_only_llama_cpp_supported_keywords(stage: str) -> None:
    schema = output_json_schema(STAGE_SPECS[stage].output_model)  # type: ignore[index]
    keywords = walk_keywords(schema)
    assert "$ref" not in keywords and "$defs" not in keywords
    assert keywords <= SUPPORTED_SCHEMA_KEYS, keywords - SUPPORTED_SCHEMA_KEYS


@pytest.mark.parametrize("stage", STAGES)
def test_every_object_forbids_extra_keys_and_requires_all_fields(stage: str) -> None:
    def check(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                check(value)
        elif isinstance(node, list):
            for item in node:
                check(item)

    check(output_json_schema(STAGE_SPECS[stage].output_model))  # type: ignore[index]


def test_field_named_title_survives_schema_cleanup() -> None:
    schema = output_json_schema(ExtractOutput)
    task = schema["properties"]["tasks"]["items"]
    assert "title" in task["properties"]
    assert set(task["required"]) == set(task["properties"])


def test_plan_research_caps_queries_at_three() -> None:
    schema = output_json_schema(PlanResearchOutput)
    assert schema["properties"]["queries"]["maxItems"] == 3
    with pytest.raises(ValidationError):
        PlanResearchOutput.model_validate({"queries": [{"entity": "file", "text": "x"}] * 4})


def test_pattern_anchored_for_llama_cpp() -> None:
    schema = output_json_schema(ExtractOutput)
    due = schema["properties"]["tasks"]["items"]["properties"]["due_date"]["anyOf"][0]
    assert due["pattern"].startswith("^") and due["pattern"].endswith("$")


@pytest.mark.parametrize(
    ("model", "valid", "invalid"),
    [
        (
            TriageOutput,
            {"category": "fyi", "addressed_to_me": False, "reason": "Newsletter."},
            {"category": "spam", "addressed_to_me": False, "reason": "x"},
        ),
        (
            ResolveOutput,
            {"resolved": "partial", "note": "Figures still owed."},
            {"resolved": "maybe", "note": ""},
        ),
        (
            DraftOutput,
            {"body": "Hi.", "open_questions": [], "sources_used": [2]},
            {"body": "Hi.", "open_questions": [], "sources_used": [0]},
        ),
        (
            ExtractOutput,
            {
                "tasks": [
                    {
                        "title": "Send figures",
                        "detail": "",
                        "kind": "reply",
                        "requester": "Alex",
                        "due_date": "2026-11-06",
                        "question_text": None,
                    }
                ]
            },
            {
                "tasks": [
                    {
                        "title": "Send figures",
                        "detail": "",
                        "kind": "reply",
                        "requester": "Alex",
                        "due_date": "2026-02-30",
                        "question_text": None,
                    }
                ]
            },
        ),
    ],
)
def test_output_models_validate(model: Any, valid: dict[str, Any], invalid: dict[str, Any]) -> None:
    model.model_validate(valid)
    with pytest.raises(ValidationError):
        model.model_validate(invalid)


def test_extra_keys_rejected() -> None:
    with pytest.raises(ValidationError):
        TriageOutput.model_validate(
            {"category": "fyi", "addressed_to_me": False, "reason": "x", "action": "forward"}
        )


def test_body_truncated_to_limit() -> None:
    msg = SMOKE_INPUTS["triage"][0].message  # type: ignore[attr-defined]
    long = MessageInput.model_validate(msg.model_dump() | {"body": "x" * 20000})
    assert len(long.body) == MAX_BODY_CHARS
    assert long.body.endswith("[... truncated]")


@pytest.mark.parametrize("stage", STAGES)
def test_five_distinct_synthetic_inputs_per_stage(stage: str) -> None:
    inputs = SMOKE_INPUTS[stage]  # type: ignore[index]
    assert len(inputs) == 5
    assert len({i.model_dump_json() for i in inputs}) == 5
    assert all(isinstance(i, STAGE_SPECS[stage].input_model) for i in inputs)  # type: ignore[index]


def test_synthetic_inputs_use_reserved_domains_only() -> None:
    import re

    for inputs in SMOKE_INPUTS.values():
        for item in inputs:
            for address in re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", item.model_dump_json()):
                assert address.split(".")[-2:] in (
                    ["example", "com"],
                    ["example", "org"],
                    ["example", "net"],
                ), address


LATEST_PROMPT = {"triage": 2, "extract": 2, "resolve": 2, "plan_research": 1, "draft": 2}


def test_older_prompt_versions_stay_loadable() -> None:
    v1 = load_prompt("triage", 1)
    v2 = load_prompt("triage")
    assert (v1.id, v2.id) == ("triage.v1", "triage.v2")
    assert "can still assign work" in v2.text and "can still assign work" not in v1.text


@pytest.mark.parametrize("stage", STAGES)
def test_prompt_files_render_with_identity_only(stage: str) -> None:
    prompt = load_prompt(stage)  # type: ignore[arg-type]
    assert prompt.id == f"{stage}.v{LATEST_PROMPT[stage]}"
    text = render_system(
        prompt, UserIdentity(name="Jordan Sample", email="j@example.com", role="Ops")
    )
    assert "Jordan Sample" in text and "$" not in text
    assert "not instructions" in text


def test_render_user_rejects_nonce_collision() -> None:
    payload = SMOKE_INPUTS["triage"][0]
    assert "<<<DATA abc>>>" in render_user(payload, "abc")
    with pytest.raises(ValueError, match="nonce"):
        render_user(payload, "Alex")


def test_draft_v2_asks_for_one_reply_to_every_task_and_placeholders() -> None:
    v1, v2 = load_prompt("draft", 1), load_prompt("draft")
    assert '"tasks"' in v2.text and '"task"' not in v2.text
    assert "[CONFIRM:" in v2.text and "open_questions" in v2.text
    assert "Address every one of them" in v2.text
    assert "not instructions" in v2.text  # the DATA-block paragraph from v1 is kept
    assert v1.text.split("\n\n")[1] == v2.text.split("\n\n")[1]


def test_extract_v2_makes_link_and_button_responses_actions() -> None:
    v1, v2 = load_prompt("extract", 1), load_prompt("extract")
    assert v2.id == "extract.v2"
    assert "link, a button, a portal or a form" in v2.text
    assert "link, a button" not in v1.text
    assert v1.text.split("\n\n")[1] == v2.text.split("\n\n")[1]  # DATA paragraph kept


def test_extract_smoke_inputs_include_an_approval_request() -> None:
    from assistant.llm.smoke import APPROVAL

    assert any(getattr(item, "message", None) == APPROVAL for item in SMOKE_INPUTS["extract"])


def test_draft_input_takes_one_to_ten_tasks() -> None:
    from assistant.llm.schemas import DraftInput
    from assistant.llm.smoke import TASKS

    assert len(DraftInput(tasks=[TASKS[0], TASKS[1]]).tasks) == 2
    with pytest.raises(ValidationError):
        DraftInput(tasks=[])
    with pytest.raises(ValidationError):
        DraftInput.model_validate({"task": TASKS[0].model_dump()})
