"""internal design notes E4 — a proposed plan's deploy steps against the profile.

Pure functions plus the propose_plan helpers; no PostgreSQL.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.core.deploy_profile import (
    AgentFact,
    DeployFacts,
    ServerFact,
    check_plan_steps,
    compute_profile,
    normalize_step_kind,
    prompt_summary,
    render_plan_notices,
    render_section,
)
from app.core.user_sessions import (
    _extract_propose_plan_from_text,
    _plan_deploy_notices,
    _plan_steps_from_proposal,
)

KEVIN = uuid.uuid4()
PAUL = uuid.uuid4()


def _summary(**facts):
    return prompt_summary(compute_profile(DeployFacts(**facts)))


def _vps(prepared=True, credential="ssh", **extra):
    return _summary(
        has_repo=True,
        repo_branch="main",
        vps_mcp_attached=True,
        vps_mcp_scope="selected",
        servers=(ServerFact("PROD", has_key=True, has_host_key=True, prepared=prepared,
                            deploy_credential=credential),),
        agents=(
            AgentFact(KEVIN, "Kevin", has_vps_mcp=True, has_deploy_skill=True),
            AgentFact(PAUL, "Paul", has_vps_mcp=True),
            AgentFact(uuid.uuid4(), "Lily"),
        ),
        **extra,
    )


def _deploy(assignee="", title="Deploy the landing"):
    return {"title": title, "description": "", "assignee": assignee, "kind": "deploy"}


def _codes(notices):
    return [n["code"] for n in notices]


# --- kind normalization ----------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("deploy", "deploy"), (" Deploy ", "deploy"), ("DEPLOY", "deploy"),
    ("", ""), (None, ""), ("release", ""), (1, ""),
])
def test_normalize_step_kind(raw, expected):
    assert normalize_step_kind(raw) == expected


def test_steps_keep_kind_only_when_marked():
    steps = _plan_steps_from_proposal({"plan_steps": [
        {"title": "Build", "assignee": "@Paul"},
        {"title": "Ship", "assignee": "@Kevin", "kind": "Deploy"},
        {"title": "Odd", "kind": "something"},
        "Bare string step",
    ]})
    assert steps[0] == {"title": "Build", "description": "", "assignee": "@Paul"}
    assert steps[1]["kind"] == "deploy"
    assert "kind" not in steps[2]
    assert "kind" not in steps[3]


def test_xml_plan_carries_kind():
    text = (
        "<propose_plan><goal_title>G</goal_title><goal_description>D</goal_description>"
        "<plan_steps><step><title>Ship</title><assignee>@Kevin</assignee><kind>deploy</kind></step>"
        "<step><title>Build</title></step></plan_steps></propose_plan>"
    )
    data = _extract_propose_plan_from_text(text)
    steps = _plan_steps_from_proposal(data)
    assert steps[0]["kind"] == "deploy"
    assert "kind" not in steps[1]


# --- check_plan_steps, one per branch ---------------------------------------------


def test_no_deploy_steps_no_notices():
    assert check_plan_steps([{"title": "Build", "assignee": "@Paul"}], _summary()) == []


def test_no_summary_no_notices():
    assert check_plan_steps([_deploy("@Kevin")], None) == []


def test_none_profile():
    notices = check_plan_steps([{"title": "Build"}, _deploy("@Kevin")], _summary())
    assert _codes(notices) == ["deploy_step_not_possible"]
    assert notices[0]["step"] == 2
    assert "the Room has no way to deploy" in notices[0]["message"]


def test_publish_only_profile():
    notices = check_plan_steps([_deploy("@Kevin")], _summary(has_repo=True))
    assert _codes(notices) == ["deploy_step_not_possible"]
    assert "a person pushes main and deploys" in notices[0]["message"]


def test_external_profile():
    notices = check_plan_steps([_deploy()], _summary(has_repo=True, external=True))
    assert _codes(notices) == ["deploy_step_not_possible"]
    assert "outside Legion" in notices[0]["message"]


def test_ci_on_main_is_redundant():
    notices = check_plan_steps([_deploy("@Kevin")], _summary(has_repo=True, push_main=True))
    assert _codes(notices) == ["deploy_step_redundant"]
    assert "starts by itself" in notices[0]["message"]


def test_vps_agent_right_assignee_is_clean():
    assert check_plan_steps([_deploy("@Kevin")], _vps()) == []
    assert check_plan_steps([_deploy("kevin")], _vps()) == []
    assert check_plan_steps([_deploy(str(KEVIN))], _vps()) == []


def test_vps_agent_unassigned():
    notices = check_plan_steps([_deploy("")], _vps())
    assert _codes(notices) == ["deploy_step_unassigned"]
    assert "@Kevin" in notices[0]["message"]


def test_vps_agent_assignee_without_tools():
    notices = check_plan_steps([_deploy("@Lily")], _vps())
    assert _codes(notices) == ["deploy_assignee_cannot"]
    assert "@Lily" in notices[0]["message"] and "@Kevin" in notices[0]["message"]


def test_vps_agent_assignee_without_skill():
    notices = check_plan_steps([_deploy("@paul")], _vps())
    assert _codes(notices) == ["deploy_assignee_no_skill"]
    assert "@Paul" in notices[0]["message"]


def test_vps_agent_blocked_setup():
    summary = _summary(
        has_repo=True,
        vps_mcp_attached=True,
        servers=(ServerFact("PROD", has_key=False, has_host_key=True),),
        agents=(AgentFact(KEVIN, "Kevin", has_vps_mcp=True, has_deploy_skill=True),),
    )
    notices = check_plan_steps([_deploy("@Kevin")], summary)
    assert _codes(notices) == ["deploy_setup_incomplete"]
    assert "no SSH key" in notices[0]["message"]


def test_mylegion_main_warnings_do_not_block():
    """Prod Mylegion-Main: not prepared, no deploy credential — warnings, not a block."""
    assert check_plan_steps([_deploy("@Kevin")], _vps(prepared=False, credential="none")) == []


def test_render_plan_notices():
    assert render_plan_notices([]) == ""
    text = render_plan_notices(check_plan_steps([_deploy("@Lily")], _vps()))
    assert text.startswith("Deploy check: Step 1 is a deploy")


def test_planner_view_names_the_mark():
    out = "\n".join(render_section(_vps(), for_agent=False))
    assert 'kind="deploy"' in out
    agent = "\n".join(render_section(_vps(), for_agent=True, agent_id=KEVIN))
    assert 'kind="deploy"' not in agent


# --- the propose_plan hook ---------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_without_marked_steps_skips_profile_read():
    with patch("app.core.deploy_profile.room_deploy_summary", new=AsyncMock()) as read:
        assert await _plan_deploy_notices(uuid.uuid4(), [{"title": "Build"}], AsyncMock()) == []
    read.assert_not_called()


@pytest.mark.asyncio
async def test_plan_with_marked_step_reads_profile():
    with patch("app.core.deploy_profile.room_deploy_summary", new=AsyncMock(return_value=_vps())):
        notices = await _plan_deploy_notices(uuid.uuid4(), [_deploy("@Lily")], AsyncMock())
    assert _codes(notices) == ["deploy_assignee_cannot"]


@pytest.mark.asyncio
async def test_broken_profile_read_is_not_fatal():
    with patch("app.core.deploy_profile.room_deploy_summary", new=AsyncMock(side_effect=RuntimeError)):
        assert await _plan_deploy_notices(uuid.uuid4(), [_deploy("@Kevin")], AsyncMock()) == []


# --- E5 finding 1: a hook and SSH deployers in the same Room ---------------------


def _ci_and_vps():
    return _vps(push_main=True)


def test_ci_with_ssh_deployers_still_flags_a_deploy_step():
    """The code ships after the promotion; SSH tools do not make a deploy step needed."""
    summary = _ci_and_vps()
    assert summary["primary"] == "ci_on_main" and "vps_agent" in summary["modes"]
    notices = check_plan_steps([_deploy("@Kevin")], summary)
    assert _codes(notices) == ["deploy_step_redundant"]
    # the notice says who could still run a server change
    assert "@Kevin" in notices[0]["message"]
    assert "rollback" in notices[0]["message"]


def test_ci_with_ssh_deployers_rule_names_server_changes():
    summary = _ci_and_vps()
    assert "Do not plan a separate deploy task." in summary["plan_rule"]
    assert "may still go to @Kevin" in summary["plan_rule"]


def test_ci_alone_rule_has_no_server_rider():
    summary = _summary(has_repo=True, push_main=True)
    assert "rollback" not in summary["plan_rule"]


def test_ci_with_ssh_agent_view():
    summary = _ci_and_vps()
    mine = "\n".join(render_section(summary, for_agent=True, agent_id=KEVIN))
    assert "Do not deploy the code yourself" in mine
    assert "rollback" in mine
    other = "\n".join(render_section(summary, for_agent=True, agent_id=uuid.uuid4()))
    assert "You cannot deploy yourself; @Kevin can." in other
