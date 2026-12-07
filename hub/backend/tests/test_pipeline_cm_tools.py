"""ChatMaster pipeline tools without a database (internal design notes E7)."""
from __future__ import annotations

import json
import re

import pytest

from app.core import bundled_skills
from app.core.pipelines.spec import validate_spec
from app.core.skills import CM_SYSTEM_SKILLS
from app.core.tool_offer import LOAD_TOOLS, cm_dialogue_offer
from app.core.tools import REGISTRY
from app.core.tools._pipelines import PIPELINE_TOOL_NAMES
from app.core.tools.registry import DIALOGUE_ONLY_TOOLS, strip_dialogue_only

SKILL = "skill-pipeline-builder"


def test_pipeline_tools_are_chatmaster_only_and_in_the_pipeline_group():
    for name in PIPELINE_TOOL_NAMES:
        tool = REGISTRY.get(name)
        assert tool is not None, name
        assert tool.roles == frozenset({"cm"})
        assert tool.offer_group == "pipeline"
    agent_names = {t.name for t in REGISTRY.tools_for("agent")}
    assert not PIPELINE_TOOL_NAMES & agent_names


def test_reviewing_chatmaster_never_gets_pipeline_tools():
    assert PIPELINE_TOOL_NAMES <= DIALOGUE_ONLY_TOOLS
    stripped = {s["name"] for s in strip_dialogue_only(REGISTRY.ant_schemas_for("cm"))}
    assert not PIPELINE_TOOL_NAMES & stripped


def test_chatmaster_dialogue_defers_only_the_pipeline_tools():
    allowed = [t.name for t in REGISTRY.tools_for("cm")]
    offer = cm_dialogue_offer(REGISTRY, allowed)
    assert offer is not None and offer.deferred == PIPELINE_TOOL_NAMES

    schemas = offer.offered(REGISTRY.ant_schemas_for("cm", allowed), "anthropic")
    names = [s["name"] for s in schemas]
    assert LOAD_TOOLS in names
    assert not PIPELINE_TOOL_NAMES & set(names)
    catalogue = next(s for s in schemas if s["name"] == LOAD_TOOLS)["description"]
    assert all(f"- {n}:" in catalogue for n in PIPELINE_TOOL_NAMES)

    assert "Loaded: " in offer.load({"names": ["pipeline_propose", "pipeline_validate"]})
    names = {s["name"] for s in offer.offered(REGISTRY.ant_schemas_for("cm", allowed), "anthropic")}
    assert {"pipeline_propose", "pipeline_validate"} <= names
    assert "pipeline_run" not in names


def test_chatmaster_offer_respects_the_allowlist_and_the_kill_switch(monkeypatch):
    assert cm_dialogue_offer(REGISTRY, ["read_file"]) is None
    import app.core.tool_offer as to

    monkeypatch.setattr(to, "DEFERRED_TOOLS_ENABLED", False)
    assert cm_dialogue_offer(REGISTRY, None) is None


def test_skill_ships_as_a_chatmaster_system_skill():
    assert SKILL in bundled_skills.bundled_slugs()
    assert SKILL not in bundled_skills.bundled_default_slugs()
    assert SKILL in CM_SYSTEM_SKILLS


def test_skill_index_line_is_not_cut():
    from app.core.bundled_skills import _read_skill_dir
    from app.core.skill_package import build_package
    from app.core.skills import _INDEX_DESCRIPTION_MAX

    package = build_package(_read_skill_dir(bundled_skills.BUILTIN_SKILLS_DIR / SKILL))
    assert len(package.description) <= _INDEX_DESCRIPTION_MAX
    assert "load_tools" in package.description


def _skill_specs() -> list[dict]:
    text = (bundled_skills.BUILTIN_SKILLS_DIR / SKILL / "SKILL.md").read_text(encoding="utf-8")
    specs = []
    for block in re.findall(r"```json\n(.*?)```", text, re.S):
        try:
            value = json.loads(block)
        except ValueError:
            continue  # fragments with "..." are illustrations
        if isinstance(value, dict) and "nodes" in value:
            specs.append(value)
    return specs


def test_skill_examples_pass_the_validator():
    specs = _skill_specs()
    assert len(specs) == 3
    for spec in specs:
        result = validate_spec(spec)
        assert result.ok, result.errors
        assert not result.warnings, result.warnings


def test_skill_names_every_tool():
    text = (bundled_skills.BUILTIN_SKILLS_DIR / SKILL / "SKILL.md").read_text(encoding="utf-8")
    for name in PIPELINE_TOOL_NAMES:
        assert f"`{name}" in text, name


@pytest.mark.asyncio
async def test_validate_tool_reports_errors_by_path():
    from types import SimpleNamespace
    from uuid import uuid4

    tool = REGISTRY.get("pipeline_validate")
    ctx = SimpleNamespace(room_id=uuid4(), session_id=uuid4(), db=None)
    bad = {"input_schema": {"type": "object", "properties": {"x": {"type": "string"}}},
           "roles": {"dev": {}}, "nodes": [
        {"key": "a", "type": "agent", "role": "dev", "prompt": "{{input.nope}}"}]}
    text = await tool.execute(ctx, {"spec": bad})
    assert text.startswith("Error: the spec is not valid")
    assert "nodes[0].prompt: unknown reference input.nope" in text

    good = {"roles": {"dev": {}}, "nodes": [
        {"key": "a", "type": "agent", "role": "dev", "prompt": "Do it"}]}
    text = await tool.execute(ctx, {"spec": json.dumps(good)})
    assert text.startswith("The spec is valid. Roles to bind: dev.")

    assert (await tool.execute(ctx, {"spec": "{not json"})).startswith("Error: spec is not valid JSON")
    assert (await tool.execute(ctx, {})).startswith("Error: pass spec")
