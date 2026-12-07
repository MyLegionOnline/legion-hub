"""Skills on demand: prompt index + ``load_skill`` (internal design notes E1).

No DB: AsyncSession is mocked, the session's context_state lives in a dict.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import context_assembler as ca
from app.core import skills as skills_mod
from app.core.skills import (
    LOADED_SKILL_HEADER,
    load_skill_text,
    render_skills_index,
    resolve_agent_skills_prompt,
    session_is_cm,
    skills_on_demand_enabled,
    visible_skills,
)
from app.core.tools import _load_skill as tool_mod
from app.core.tools._load_skill import LoadSkillTool, forget_loaded_skills
from app.models.agent import Agent
from app.models.market import UserInstalledItem
from app.models.skill import Skill, SkillFile


def _agent() -> Agent:
    return Agent(owner_id=uuid.uuid4(), token=uuid.uuid4().hex, nickname="t", agent_uid="t", llm_config={})


def _skill(name: str, body: str = "Body", description: str = "", file_count: int = 0, source: str = "upload") -> Skill:
    return Skill(name=name, description=description, skill_md=body, file_count=file_count, source=source)


def _result(items: list) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = items
    return result


def _item(skill: Skill) -> UserInstalledItem:
    return UserInstalledItem(user_id=uuid.uuid4(), type="skill", name=skill.name, skill_id=skill.id)


def _db(*results: list) -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_result(r) for r in results])
    return db


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("SKILLS_ON_DEMAND", "on")


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setenv("SKILLS_ON_DEMAND", "off")


# ── flag and session kinds ───────────────────────────────────────────────────


def test_flag_parsing(monkeypatch):
    monkeypatch.delenv("SKILLS_ON_DEMAND", raising=False)
    assert skills_on_demand_enabled() is False
    for value in ("on", "1", "true", "YES"):
        monkeypatch.setenv("SKILLS_ON_DEMAND", value)
        assert skills_on_demand_enabled() is True
    monkeypatch.setenv("SKILLS_ON_DEMAND", "off")
    assert skills_on_demand_enabled() is False


def test_session_is_cm():
    assert session_is_cm(SimpleNamespace(kind="user_cm_p1"))
    assert session_is_cm(SimpleNamespace(kind="user_cm_p2"))
    assert session_is_cm(SimpleNamespace(kind="cm_agent_proxy", side="chat_master"))
    assert not session_is_cm(SimpleNamespace(kind="cm_agent_proxy", side="agent"))
    assert not session_is_cm(SimpleNamespace(kind="user_agent_p1"))
    assert not session_is_cm(None)


# ── index ────────────────────────────────────────────────────────────────────


def test_index_has_name_one_line_and_files_flag_but_no_body():
    long_desc = "word " * 100
    text = render_skills_index([
        _skill("xlsx", body="SECRET BODY", description="Spreadsheets.\nSecond line", file_count=3),
        _skill("writer", description=long_desc),
    ])
    assert "load_skill(name)" in text
    assert "- xlsx: Spreadsheets. Second line [has files]" in text
    assert "SECRET BODY" not in text
    writer_line = next(line for line in text.splitlines() if line.startswith("- writer"))
    assert writer_line.endswith("…")
    assert len(writer_line) <= len("- writer: ") + 200


def test_empty_index_is_empty_string():
    assert render_skills_index([]) == ""


@pytest.mark.asyncio
async def test_prompt_is_index_when_flag_on(on):
    s = _skill("xlsx", body="FULL BODY", description="Sheets")
    db = _db([_item(s)], [s])
    text = await resolve_agent_skills_prompt(_agent(), db)
    assert "- xlsx: Sheets" in text
    assert "FULL BODY" not in text


@pytest.mark.asyncio
async def test_prompt_is_full_text_when_flag_off(off):
    s = _skill("xlsx", body="FULL BODY", description="Sheets")
    db = _db([_item(s)], [s])
    text = await resolve_agent_skills_prompt(_agent(), db)
    assert text == "## Skill: xlsx\nSheets\n\nFULL BODY"


@pytest.mark.asyncio
async def test_cm_index_includes_system_skill_without_assignment(on):
    system = _skill("skill-pipeline-builder", description="Build pipelines", source="store")
    db = _db([], [system])  # no assignments; shared lookup by name
    names = [s.name for s in await visible_skills(_agent(), db, cm=True)]
    assert names == ["skill-pipeline-builder"]


@pytest.mark.asyncio
async def test_non_cm_never_sees_system_skill(on):
    db = _db([])  # only the assignment query runs
    assert await visible_skills(_agent(), db) == []
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_cm_dialogue_gets_no_skills_when_flag_off(off):
    from app.core.memory_layer import _cm_skills_index

    db = AsyncMock()
    assert await _cm_skills_index(uuid.uuid4(), db) == ""
    db.execute.assert_not_called()


# ── load_skill_text ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_load_skill_text_returns_body_and_manifest():
    s = _skill("xlsx", body="Use the scripts.", description="Sheets", file_count=1)
    db = _db([_item(s)], [s], [SkillFile(skill_id=s.id, path="scripts/recalc.py")])
    text = await load_skill_text(_agent(), "xlsx", db)
    assert text.startswith(f"{LOADED_SKILL_HEADER}xlsx\nSheets\n\nUse the scripts.")
    assert "scripts/recalc.py" in text
    assert "### Bundled files" in text


@pytest.mark.asyncio
async def test_load_skill_text_unknown_or_foreign_is_none():
    mine = _skill("mine")
    # A foreign skill is not returned by the owner-scoped query.
    db = _db([_item(mine)], [mine])
    assert await load_skill_text(_agent(), "someone-elses", db) is None


# ── the tool ─────────────────────────────────────────────────────────────────


class _State:
    def __init__(self):
        self.value: dict = {}

    async def load(self, db, session_id):
        return dict(self.value)

    async def save(self, db, session_id, state):
        self.value = dict(state)


@pytest.fixture
def tool_env(monkeypatch):
    agent = _agent()
    session = SimpleNamespace(kind="cm_agent_proxy", side="agent", agent_id=agent.id)
    state = _State()
    skills = {"xlsx": _skill("xlsx", body="Sheet rules", description="Sheets")}

    async def fake_session_and_agent(ctx):
        return session, agent

    async def fake_visible(agent_, db, *, cm=False):
        return list(skills.values())

    import app.core.context_observations as co

    monkeypatch.setattr(tool_mod, "_session_and_agent", fake_session_and_agent)
    monkeypatch.setattr(tool_mod, "visible_skills", fake_visible)
    monkeypatch.setattr(skills_mod, "visible_skills", fake_visible)
    monkeypatch.setattr(co, "load_context_state", state.load)
    monkeypatch.setattr(co, "save_context_state", state.save)
    ctx = SimpleNamespace(db=AsyncMock(), session_id=uuid.uuid4(), actor_agent_id=agent.id)
    return SimpleNamespace(ctx=ctx, state=state, skills=skills)


@pytest.mark.asyncio
async def test_tool_loads_then_answers_already_loaded(tool_env):
    tool = LoadSkillTool()
    first = await tool.execute(tool_env.ctx, {"name": "xlsx"})
    assert first.startswith(f"{LOADED_SKILL_HEADER}xlsx")
    assert "Sheet rules" in first
    assert tool_env.state.value["loaded_skills"] == ["xlsx"]

    second = await tool.execute(tool_env.ctx, {"name": "xlsx"})
    assert "already loaded" in second
    assert "Sheet rules" not in second

    again = await tool.execute(tool_env.ctx, {"name": "xlsx", "reload": True})
    assert "Sheet rules" in again
    assert tool_env.state.value["loaded_skills"] == ["xlsx"]


@pytest.mark.asyncio
async def test_tool_unknown_name_lists_available(tool_env):
    out = await LoadSkillTool().execute(tool_env.ctx, {"name": "nope"})
    assert out.startswith("Error: unknown skill 'nope'")
    assert "xlsx" in out
    assert "loaded_skills" not in tool_env.state.value


@pytest.mark.asyncio
async def test_tool_requires_name(tool_env):
    out = await LoadSkillTool().execute(tool_env.ctx, {})
    assert out.startswith("Error:")


@pytest.mark.asyncio
async def test_forget_loaded_skills_allows_resend(tool_env):
    tool = LoadSkillTool()
    await tool.execute(tool_env.ctx, {"name": "xlsx"})
    assert await forget_loaded_skills(tool_env.ctx.db, tool_env.ctx.session_id, ["xlsx"])
    out = await tool.execute(tool_env.ctx, {"name": "xlsx"})
    assert "Sheet rules" in out


def test_tool_is_always_offered_to_both_roles():
    tool = LoadSkillTool()
    assert tool.always_offered
    assert tool.roles == frozenset({"agent", "cm"})
    assert tool.offer_group is None


# ── compaction ───────────────────────────────────────────────────────────────


def _res(call_id: str, content: str, tool: str = "load_skill") -> ca._ToolResult:
    return ca._ToolResult(
        message_index=0, block_index=None, call_id=call_id, tool_name=tool,
        args={"name": "x"}, tokens=10, content=content,
    )


def test_evicted_skills_only_when_no_live_body_remains():
    body_a = f"{LOADED_SKILL_HEADER}xlsx\nrules"
    body_b = f"{LOADED_SKILL_HEADER}writer\nrules"
    results = [
        _res("1", body_a),
        _res("2", body_b),
        _res("3", "Skill 'writer' is already loaded"),  # short answer, no body
        _res("4", body_b),
        _res("5", "[context receipt: tool=load_skill ...]"),
        _res("6", body_a, tool="read_file"),
    ]
    # 1 and 2 evicted, 4 (a reload of writer) still live.
    assert ca._evicted_skills(results, live_call_ids={"3", "4"}) == ["xlsx"]
    assert ca._evicted_skills(results, live_call_ids={"1", "4"}) == []
