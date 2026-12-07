"""internal design notes E3 — the deploy profile in the prompt and in room_config."""

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.core.context_baseline import estimate_tokens
from app.core.deploy_profile import (
    PROMPT_NOTES_MAX,
    AgentFact,
    DeployFacts,
    ServerFact,
    compute_profile,
    prompt_summary,
    render_section,
)
from app.core.memory_layer import _render_room_config, _room_config_block

_ROOM_ID = uuid.uuid4()
KEVIN = uuid.uuid4()
PAUL = uuid.uuid4()
SARA = uuid.uuid4()


def _summary(**facts):
    return prompt_summary(compute_profile(DeployFacts(**facts)))


def _mylegion_main():
    """The prod room the plan was written from: VPS MCP for all, PROD not prepared, no hook."""
    return _summary(
        has_repo=True,
        repo_branch="main",
        vps_mcp_attached=True,
        vps_mcp_scope="all",
        servers=(ServerFact("PROD", has_key=True, has_host_key=True),),
        agents=(
            AgentFact(KEVIN, "Kevin", has_vps_mcp=True, has_deploy_skill=True),
            AgentFact(PAUL, "Paul", has_vps_mcp=True),
            AgentFact(SARA, "Sara", has_vps_mcp=True),
        ),
    )


def _text(summary, **kw):
    return "\n".join(render_section(summary, **kw))


# --- planner (ChatMaster) view, one per profile -------------------------------


def test_cm_none():
    out = _text(_summary(), for_agent=False)
    assert out.startswith("Mode: none — the Room has no way to deploy.")
    assert "Do not plan a deploy task" in out
    assert "Can deploy" not in out


def test_cm_publish_only():
    out = _text(_summary(has_repo=True, repo_branch="main"), for_agent=False)
    assert "Mode: publish_only" in out
    assert "a person pushes main" in out
    assert "No agent can deploy in this Room" in out


def test_cm_ci_on_main():
    out = _text(_summary(has_repo=True, repo_branch="release", push_main=True), for_agent=False)
    assert "Mode: ci_on_main — a deploy starts by itself after a person approves the promotion to release." in out
    assert "Do not plan a separate deploy task" in out


def test_cm_external_with_notes():
    out = _text(_summary(has_repo=True, external=True, notes="Netlify builds main."), for_agent=False)
    assert "Mode: external" in out
    assert "The person's deploy notes: Netlify builds main." in out


def test_cm_vps_agent_mylegion_main():
    out = _text(_mylegion_main(), for_agent=False)
    assert "Mode: vps_agent" in out
    assert "give it to @Kevin" in out
    assert "Can deploy over SSH: @Kevin (deploy skill), @Paul, @Sara." in out
    assert "has not been through the preparation wizard" in out
    assert "no repository access issued by Legion" in out
    # info items stay out of the prompt; the tool lists them
    assert "only agents with the deploy skill need them" not in out


def test_cm_both_modes_named():
    out = _text(_summary(has_repo=True, push_main=True, vps_mcp_attached=True,
                         servers=(ServerFact("PROD", has_key=True, has_host_key=True, prepared=True,
                                             deploy_credential="ssh"),),
                         agents=(AgentFact(KEVIN, "Kevin", has_vps_mcp=True, has_deploy_skill=True),)),
                for_agent=False)
    assert "Mode: ci_on_main" in out
    assert "Also: vps_agent." in out


# --- executing agent view ------------------------------------------------------


def test_agent_who_can_deploy_gets_the_path():
    out = _text(_mylegion_main(), for_agent=True, agent_id=KEVIN)
    assert "You can deploy: publish_for_deploy" in out
    assert "Plan rule" not in out


def test_agent_without_tools_is_pointed_to_the_deployer():
    summary = _summary(
        has_repo=True, vps_mcp_attached=True, vps_mcp_scope="selected",
        servers=(ServerFact("PROD", has_key=True, has_host_key=True),),
        agents=(AgentFact(KEVIN, "Kevin", has_vps_mcp=True, has_deploy_skill=True),
                AgentFact(PAUL, "Paul", has_vps_mcp=False)),
    )
    out = _text(summary, for_agent=True, agent_id=PAUL)
    assert "You cannot deploy yourself; @Kevin can." in out


def test_agent_in_publish_only_room_does_not_deploy():
    out = _text(_summary(has_repo=True), for_agent=True, agent_id=PAUL)
    assert "Do not deploy yourself" in out


def test_agent_in_ci_room_does_not_deploy_even_with_tools():
    summary = _summary(has_repo=True, push_main=True)
    out = _text(summary, for_agent=True, agent_id=KEVIN)
    assert "Do not deploy yourself" in out


# --- budget and full view --------------------------------------------------------


@pytest.mark.parametrize("for_agent", [False, True])
def test_prompt_budget_worst_case_without_notes(for_agent):
    out = "\n".join(["## Deploy", "", *render_section(_mylegion_main(), for_agent=for_agent, agent_id=KEVIN)])
    assert estimate_tokens(out) <= 220, out


def test_notes_are_cut_in_the_prompt_but_whole_in_the_tool():
    notes = "x" * (PROMPT_NOTES_MAX + 200)
    summary = _summary(has_repo=True, external=True, notes=notes)
    assert "room_config has the full text" in _text(summary, for_agent=False)
    assert notes in _text(summary, for_agent=False, full=True)


def test_full_view_lists_info_items():
    out = _text(_mylegion_main(), for_agent=False, full=True)
    assert "only agents with the deploy skill need them" in out


def test_summary_carries_no_hook_url():
    summary = _summary(has_repo=True, hook_url=True, hook_display="https://hooks.example/…")
    assert "hooks.example" not in repr(summary)


# --- memory layer wiring --------------------------------------------------------


@pytest.mark.asyncio
async def test_block_present_with_deploy_only():
    deploy = _summary(has_repo=False)
    with patch("app.core.room_config.effective_variables", AsyncMock(return_value={})), patch(
        "app.core.secrets.room_secrets.list_room_secret_names", AsyncMock(return_value=[])
    ), patch("app.core.vps_deploy_key.room_repo_summary", AsyncMock(return_value=None)), patch(
        "app.core.deploy_profile.room_deploy_summary", AsyncMock(return_value=deploy)
    ):
        out = await _room_config_block(_ROOM_ID, AsyncMock(), for_agent=False)
    assert out["deploy"] == deploy
    text = _render_room_config(out)
    assert text.startswith("## Deploy")
    assert "Room variables and secrets" not in text


@pytest.mark.asyncio
async def test_block_threads_agent_id():
    deploy = _mylegion_main()
    with patch("app.core.room_config.effective_variables", AsyncMock(return_value={"A": "1"})), patch(
        "app.core.secrets.room_secrets.list_room_secret_names", AsyncMock(return_value=[])
    ), patch("app.core.vps_deploy_key.room_repo_summary", AsyncMock(return_value=None)), patch(
        "app.core.deploy_profile.room_deploy_summary", AsyncMock(return_value=deploy)
    ):
        out = await _room_config_block(_ROOM_ID, AsyncMock(), agent_id=KEVIN)
    text = _render_room_config(out)
    assert "## Room variables and secrets" in text
    assert "## Deploy" in text
    assert "You can deploy" in text


# --- room_config tool -------------------------------------------------------------


@pytest.mark.asyncio
async def test_room_config_tool_prints_deploy_for_cm():
    from app.core.tools._room_config import RoomConfigTool

    ctx = types.SimpleNamespace(room_id=_ROOM_ID, db=AsyncMock(), actor_agent_id=None)
    with patch("app.core.room_config.effective_variables", AsyncMock(return_value={})), patch(
        "app.core.secrets.room_secrets.list_room_secret_names", AsyncMock(return_value=[])
    ), patch("app.core.vps_deploy_key.room_repo_summary", AsyncMock(return_value=None)), patch(
        "app.core.deploy_profile.room_deploy_summary", AsyncMock(return_value=_mylegion_main())
    ):
        out = await RoomConfigTool().execute(ctx, {})
    assert "Deploy:" in out
    assert "Plan rule:" in out
    assert "only agents with the deploy skill need them" in out
