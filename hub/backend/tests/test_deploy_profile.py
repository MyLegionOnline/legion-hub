"""internal design notes E0 — the computed deploy profile of a Room."""

from uuid import uuid4

from app.core.deploy_profile import (
    MODE_CI_ON_MAIN,
    MODE_EXTERNAL,
    MODE_NONE,
    MODE_PUBLISH_ONLY,
    MODE_VPS_AGENT,
    SEVERITY_BLOCK,
    AgentFact,
    DeployFacts,
    ServerFact,
    compute_profile,
    facts_from_git_config,
)


def _codes(profile):
    return [m.code for m in profile.missing]


def _agent(nick, *, mcp=True, skill=False):
    return AgentFact(agent_id=uuid4(), nickname=nick, has_vps_mcp=mcp, has_deploy_skill=skill)


READY_SERVER = ServerFact("PROD", has_key=True, has_host_key=True, prepared=True, deploy_credential="ssh")


def test_nothing_configured_is_none():
    profile = compute_profile(DeployFacts())
    assert profile.primary == MODE_NONE
    assert profile.modes == (MODE_NONE,)
    assert profile.missing == ()
    assert "Do not plan a deploy task" in profile.plan_rule


def test_repository_alone_is_publish_only():
    profile = compute_profile(DeployFacts(has_repo=True, repo_branch="main"))
    assert profile.primary == MODE_PUBLISH_ONLY
    assert "No agent can deploy" in profile.plan_rule
    assert profile.recommended_deployer is None


def test_push_main_is_ci_on_main():
    profile = compute_profile(DeployFacts(has_repo=True, repo_branch="main", push_main=True))
    assert profile.primary == MODE_CI_ON_MAIN
    assert "starts by itself" in profile.plan_rule
    assert profile.missing == ()


def test_push_main_without_repository_is_blocked():
    profile = compute_profile(DeployFacts(push_main=True))
    assert MODE_CI_ON_MAIN not in profile.modes
    assert "no_repo" in _codes(profile)


def test_unsigned_hook_warns():
    profile = compute_profile(DeployFacts(has_repo=True, hook_url=True))
    assert profile.primary == MODE_CI_ON_MAIN
    assert _codes(profile) == ["hook_no_secret"]
    signed = compute_profile(DeployFacts(has_repo=True, hook_url=True, hook_signed=True))
    assert signed.missing == ()


def test_external_wins_and_keeps_notes():
    profile = compute_profile(
        DeployFacts(has_repo=True, push_main=True, external=True, notes="  Netlify builds main  ")
    )
    assert profile.modes == (MODE_EXTERNAL, MODE_CI_ON_MAIN)
    assert profile.primary == MODE_EXTERNAL
    assert profile.notes == "Netlify builds main"


def test_ready_vps_agent_prefers_the_skilled_agent():
    kevin = _agent("Kevin", skill=True)
    facts = DeployFacts(
        has_repo=True,
        repo_branch="main",
        vps_mcp_attached=True,
        vps_mcp_scope="selected",
        servers=(READY_SERVER,),
        agents=(_agent("Anna", mcp=False), kevin),
    )
    profile = compute_profile(facts)
    assert profile.primary == MODE_VPS_AGENT
    assert profile.deployers == ("Kevin",)
    assert profile.recommended_deployer == "Kevin"
    assert profile.missing == ()
    assert "@Kevin" in profile.plan_rule and "publish_for_deploy" in profile.plan_rule


def test_mylegion_main_on_prod():
    """The prod room as read on 2026-11-29: VPS MCP for all six agents, server
    with key and host key but not prepared and no repository access."""
    agents = tuple(
        _agent(n, skill=(n == "Kevin")) for n in ("Paul", "Sara", "Kevin", "Edgar", "Max Looking", "Lily")
    )
    facts = DeployFacts(
        has_repo=True,
        repo_branch="main",
        vps_mcp_attached=True,
        vps_mcp_scope="all",
        servers=(ServerFact("PROD", has_key=True, has_host_key=True, prepared=False, deploy_credential="none"),),
        agents=agents,
    )
    profile = compute_profile(facts)
    assert profile.primary == MODE_VPS_AGENT
    assert profile.recommended_deployer == "Kevin"
    assert profile.deployers[0] == "Kevin" and len(profile.deployers) == 6
    assert _codes(profile) == ["server_not_prepared", "server_no_repo_access", "deploy_tools_too_wide"]
    assert all(m.severity != SEVERITY_BLOCK for m in profile.missing)
    assert "Plan one deploy task" in profile.plan_rule


def test_server_without_vps_mcp_cannot_deploy():
    profile = compute_profile(
        DeployFacts(has_repo=True, servers=(READY_SERVER,), agents=(_agent("Kevin", mcp=False, skill=True),))
    )
    assert profile.primary == MODE_PUBLISH_ONLY
    assert _codes(profile) == ["no_vps_mcp"]


def test_vps_mcp_without_server_or_agents_is_blocked():
    no_server = compute_profile(
        DeployFacts(has_repo=True, vps_mcp_attached=True, agents=(_agent("Kevin", skill=True),))
    )
    assert no_server.primary == MODE_PUBLISH_ONLY
    assert "no_server" in _codes(no_server)

    nobody = compute_profile(
        DeployFacts(
            has_repo=True,
            vps_mcp_attached=True,
            vps_mcp_scope="selected",
            servers=(READY_SERVER,),
            agents=(_agent("Kevin", mcp=False, skill=True),),
        )
    )
    assert MODE_VPS_AGENT not in nobody.modes
    assert "vps_mcp_no_agents" in _codes(nobody)


def test_incomplete_server_blocks_the_deploy_task():
    profile = compute_profile(
        DeployFacts(
            has_repo=True,
            vps_mcp_attached=True,
            vps_mcp_scope="selected",
            servers=(ServerFact("PROD"),),
            agents=(_agent("Kevin", skill=True),),
        )
    )
    assert profile.primary == MODE_VPS_AGENT
    assert {"server_no_key", "server_no_host_key"} <= set(_codes(profile))
    assert all(m.server == "PROD" for m in profile.missing)
    assert "Do not plan a deploy task until a person fixes it" in profile.plan_rule


def test_no_skilled_deployer_warns():
    profile = compute_profile(
        DeployFacts(
            has_repo=True,
            vps_mcp_attached=True,
            vps_mcp_scope="all",
            servers=(READY_SERVER,),
            agents=(_agent("Paul"), _agent("Sara")),
        )
    )
    assert _codes(profile) == ["no_deployer_agent"]
    assert profile.recommended_deployer == "Paul"


def test_vps_without_repository_is_blocked():
    profile = compute_profile(
        DeployFacts(
            vps_mcp_attached=True,
            vps_mcp_scope="selected",
            servers=(READY_SERVER,),
            agents=(_agent("Kevin", skill=True),),
        )
    )
    assert "no_repo" in _codes(profile)
    assert "server_no_repo_access" not in _codes(profile)


def test_git_config_keys():
    assert facts_from_git_config(None) == {
        "push_main": False, "hook_url": False, "hook_display": None, "hook_signed": False,
        "external": False, "notes": None,
    }
    fields = facts_from_git_config({
        "deploy_push_main": True,
        "deploy_hook_url": " https://example.test/hook ",
        "deploy_hook_secret": "s",
        "deploy_mode": "External",
        "deploy_notes": "text",
    })
    assert fields == {
        "push_main": True, "hook_url": True, "hook_display": "https://example.test/…",
        "hook_signed": True, "external": True, "notes": "text",
    }
    # Only a real boolean turns the push on — "true" from a hand-written config does not.
    assert facts_from_git_config({"deploy_push_main": "true"})["push_main"] is False


def test_to_dict_has_no_secret_fields():
    profile = compute_profile(
        DeployFacts(has_repo=True, repo_branch="main", hook_url=True, hook_signed=True, servers=(READY_SERVER,))
    )
    data = profile.to_dict()
    assert set(data) == {
        "primary", "modes", "plan_rule", "deployers", "recommended_deployer",
        "missing", "notes", "repo_branch", "servers", "settings",
    }
    assert data["servers"][0] == {
        "name": "PROD", "has_key": True, "has_host_key": True, "prepared": True, "deploy_credential": "ssh",
    }


def test_settings_show_the_hook_host_only():
    """E2 — the form reads the settings from the profile; a hosting deploy hook
    carries its credential in the path, so only the host leaves the server."""
    facts = DeployFacts(
        has_repo=True,
        **facts_from_git_config({
            "deploy_push_main": True,
            "deploy_hook_url": "https://api.vercel.com/v1/integrations/deploy/prj_x/abc",
            "deploy_hook_secret_binding_id": str(uuid4()),
            "deploy_notes": "Netlify builds main",
        }),
    )
    settings = compute_profile(facts).to_dict()["settings"]
    assert settings == {
        "push_main": True,
        "hook_url_display": "https://api.vercel.com/…",
        "hook_signed": True,
        "external": False,
        "notes": "Netlify builds main",
    }
    assert "prj_x" not in repr(compute_profile(facts).to_dict())
