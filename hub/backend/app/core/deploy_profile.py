"""How a Room's code reaches a server — one computed answer (internal design notes E0).

The Hub already has every deploy mechanism a Room can use: the Legion VPS MCP
with ``publish_for_deploy`` (an agent deploys over SSH), the post-promotion
hook (``deploy_push_main`` / ``deploy_hook_url`` in ``git_config``), the server
inventory with its prepare wizard and deploy key. What it lacked is a single
conclusion drawn from them that the *planner* sees: ChatMaster kept planning a
"deploy" task in rooms where no agent can run one, and gave it to agents that
did not have the tools.

This module draws that conclusion. :func:`compute_profile` is a pure function
over :class:`DeployFacts`; :func:`room_deploy_profile` gathers the facts from
the database. Nothing here deploys, pushes or calls a server.

Profiles (``DeployProfile.modes``, most specific first):

``external``      a person said deploys happen outside Legion (``deploy_mode``)
``ci_on_main``    a promotion to ``main`` triggers the deploy by itself
``vps_agent``     an agent of the Room can deploy over SSH (VPS MCP + a server)
``publish_only``  a repository, but nothing deploys it — a person does
``none``          no repository, no server, no hook
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Optional, Sequence
from uuid import UUID

logger = logging.getLogger(__name__)

#: Market slug of the bundled deploy skill (core/agent_defaults.py).
DEPLOY_SKILL_SLUG = "skill-vps-deploy"

MODE_EXTERNAL = "external"
MODE_CI_ON_MAIN = "ci_on_main"
MODE_VPS_AGENT = "vps_agent"
MODE_PUBLISH_ONLY = "publish_only"
MODE_NONE = "none"

#: ``block`` — the mode cannot work until a person fixes it;
#: ``warn``  — it may work, but is likely to fail mid-task;
#: ``info``  — works, worth knowing.
SEVERITY_BLOCK = "block"
SEVERITY_WARN = "warn"
SEVERITY_INFO = "info"

DEPLOY_NOTES_MAX = 1000


@dataclass(frozen=True)
class ServerFact:
    name: str
    has_key: bool = False
    has_host_key: bool = False
    prepared: bool = False
    #: ``ssh`` | ``https`` | ``none`` — repository access the Hub issued.
    deploy_credential: str = "none"


@dataclass(frozen=True)
class AgentFact:
    agent_id: UUID
    nickname: str
    has_vps_mcp: bool = False
    has_deploy_skill: bool = False


@dataclass(frozen=True)
class DeployFacts:
    has_repo: bool = False
    repo_branch: Optional[str] = None
    push_main: bool = False
    hook_url: bool = False
    hook_signed: bool = False
    #: ``scheme://host/…`` of the hook URL — the whole URL is as good as a key.
    hook_display: Optional[str] = None
    external: bool = False
    notes: Optional[str] = None
    #: The Legion VPS MCP is attached to the Room (whoever may use it).
    vps_mcp_attached: bool = False
    #: ``all`` | ``selected`` — the VPS MCP's agent scope, when attached.
    vps_mcp_scope: Optional[str] = None
    servers: tuple[ServerFact, ...] = ()
    agents: tuple[AgentFact, ...] = ()


@dataclass(frozen=True)
class Missing:
    code: str
    severity: str
    message: str
    #: Which server the item is about, when it is about one.
    server: Optional[str] = None


@dataclass(frozen=True)
class DeployProfile:
    primary: str
    modes: tuple[str, ...]
    plan_rule: str
    #: Nicknames that can deploy over SSH, best first (with the deploy skill).
    deployers: tuple[str, ...] = ()
    #: The one the planner should give a deploy task to, if any.
    recommended_deployer: Optional[str] = None
    missing: tuple[Missing, ...] = ()
    notes: Optional[str] = None
    facts: Optional[DeployFacts] = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        facts = self.facts
        return {
            "primary": self.primary,
            "modes": list(self.modes),
            "plan_rule": self.plan_rule,
            "deployers": list(self.deployers),
            "recommended_deployer": self.recommended_deployer,
            "missing": [asdict(m) for m in self.missing],
            "notes": self.notes,
            "repo_branch": facts.repo_branch if facts else None,
            "servers": [asdict(s) for s in facts.servers] if facts else [],
            # E2 — what the settings form shows. Never the hook URL itself.
            "settings": {
                "push_main": bool(facts and facts.push_main),
                "hook_url_display": facts.hook_display if facts else None,
                "hook_signed": bool(facts and facts.hook_signed),
                "external": bool(facts and facts.external),
                "notes": facts.notes if facts else None,
            },
        }


# ── Pure part ────────────────────────────────────────────────────────────────


def _modes(facts: DeployFacts, deployers: Sequence[AgentFact]) -> tuple[str, ...]:
    modes: list[str] = []
    if facts.external:
        modes.append(MODE_EXTERNAL)
    # A hook fires on promotion even without a repository (the promotion gate
    # works on the room's own branches); pushing main needs one.
    if facts.hook_url or (facts.has_repo and facts.push_main):
        modes.append(MODE_CI_ON_MAIN)
    if deployers and facts.servers:
        modes.append(MODE_VPS_AGENT)
    if not modes:
        modes.append(MODE_PUBLISH_ONLY if facts.has_repo else MODE_NONE)
    return tuple(modes)


def _missing(facts: DeployFacts, deployers: Sequence[AgentFact]) -> list[Missing]:
    out: list[Missing] = []
    if facts.push_main and not facts.has_repo:
        out.append(Missing(
            "no_repo", SEVERITY_BLOCK,
            "Pushing main after a promotion is on, but the Room has no repository connected.",
        ))
    if facts.hook_url and not facts.hook_signed:
        out.append(Missing(
            "hook_no_secret", SEVERITY_WARN,
            "The deploy hook has no signing secret, so its endpoint cannot tell Legion's calls from anyone else's.",
        ))

    ssh_relevant = facts.vps_mcp_attached or bool(facts.servers)
    if not ssh_relevant:
        return out

    if facts.servers and not facts.vps_mcp_attached:
        out.append(Missing(
            "no_vps_mcp", SEVERITY_INFO,
            "The Room has a server, but the VPS Deploy (SSH) MCP is not attached, so no agent can deploy to it.",
        ))
    if facts.vps_mcp_attached and not facts.servers:
        out.append(Missing(
            "no_server", SEVERITY_BLOCK,
            "The VPS Deploy (SSH) MCP is attached, but the Room has no server in its inventory.",
        ))
    if facts.vps_mcp_attached and not deployers:
        out.append(Missing(
            "vps_mcp_no_agents", SEVERITY_BLOCK,
            "The VPS Deploy (SSH) MCP is not available to any agent of this Room.",
        ))
    if facts.vps_mcp_attached and facts.servers and not facts.has_repo:
        out.append(Missing(
            "no_repo", SEVERITY_BLOCK,
            "Servers fetch code from the Room's repository, and none is connected.",
        ))

    if facts.vps_mcp_attached:
        for server in facts.servers:
            if not server.has_key:
                out.append(Missing(
                    "server_no_key", SEVERITY_BLOCK,
                    f"Server {server.name} has no SSH key.", server.name,
                ))
            if not server.has_host_key:
                out.append(Missing(
                    "server_no_host_key", SEVERITY_BLOCK,
                    f"Server {server.name} has no pinned host key.", server.name,
                ))
            if not server.prepared:
                out.append(Missing(
                    "server_not_prepared", SEVERITY_WARN,
                    f"Server {server.name} has not been through the preparation wizard.", server.name,
                ))
            if facts.has_repo and (server.deploy_credential or "none") == "none":
                out.append(Missing(
                    "server_no_repo_access", SEVERITY_WARN,
                    f"Server {server.name} has no repository access issued by Legion; "
                    "it can fetch code only if it reads the repository on its own.",
                    server.name,
                ))
        if deployers and not any(a.has_deploy_skill for a in deployers):
            out.append(Missing(
                "no_deployer_agent", SEVERITY_WARN,
                "No agent with the deploy tools has the 'Deploy to a VPS' skill.",
            ))
        if (
            facts.vps_mcp_scope != "selected"
            and len(deployers) > 1
            and any(a.has_deploy_skill for a in deployers)
        ):
            out.append(Missing(
                "deploy_tools_too_wide", SEVERITY_INFO,
                "Every agent of the Room has the server tools; only agents with the deploy skill need them.",
            ))
    return out


def _server_change_note(deployer: Optional[str]) -> str:
    """The rider for a Room that ships code another way but also has SSH deployers."""
    who = f"@{deployer}" if deployer else "an agent with the VPS Deploy (SSH) tools"
    return (
        f" A step that changes the server itself (a rollback, a config fix) may still go to {who}, "
        'marked kind="deploy".'
    )


def _plan_rule(
    primary: str,
    *,
    deployer: Optional[str],
    branch: Optional[str],
    blocked: bool,
    ssh_too: bool = False,
) -> str:
    main = branch or "main"
    rider = _server_change_note(deployer) if ssh_too and not blocked else ""
    if primary == MODE_EXTERNAL:
        return (
            "Deploys happen outside Legion. Do not plan a deploy task; end the plan when the work is "
            f"in {main} and follow the Room's deploy notes." + rider
        )
    if primary == MODE_CI_ON_MAIN:
        return (
            f"The deploy starts by itself after the person approves the promotion to {main}. "
            "Do not plan a separate deploy task." + rider
        )
    if primary == MODE_VPS_AGENT:
        who = f"@{deployer}" if deployer else "an agent with the VPS Deploy (SSH) tools"
        if blocked:
            return (
                f"Agents could deploy over SSH, but the setup is incomplete. Do not plan a deploy "
                f"task until a person fixes it; then give it to {who}."
            )
        return (
            f"Plan one deploy task and give it to {who}: publish_for_deploy, then on the server "
            "git fetch and git checkout of the returned commit."
        )
    if primary == MODE_PUBLISH_ONLY:
        return (
            f"No agent can deploy in this Room. End the plan when the work is in {main}; "
            "a person pushes it and deploys."
        )
    return "This Room has no way to deploy. Do not plan a deploy task; if asked, say what a person must set up."


def compute_profile(facts: DeployFacts) -> DeployProfile:
    deployers = sorted(
        (a for a in facts.agents if a.has_vps_mcp),
        key=lambda a: (not a.has_deploy_skill, a.nickname.lower()),
    ) if facts.vps_mcp_attached else []
    modes = _modes(facts, deployers)
    missing = tuple(_missing(facts, deployers))
    primary = modes[0]
    recommended = deployers[0].nickname if deployers else None
    blocked = any(m.severity == SEVERITY_BLOCK for m in missing)
    notes = (facts.notes or "").strip()[:DEPLOY_NOTES_MAX] or None
    return DeployProfile(
        primary=primary,
        modes=modes,
        plan_rule=_plan_rule(
            primary,
            deployer=recommended,
            branch=facts.repo_branch,
            blocked=blocked,
            ssh_too=MODE_VPS_AGENT in modes[1:],
        ),
        deployers=tuple(a.nickname for a in deployers),
        recommended_deployer=recommended,
        missing=missing,
        notes=notes,
        facts=facts,
    )


def facts_from_git_config(git_config: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The deploy keys of ``room.git_config`` as :class:`DeployFacts` fields."""
    cfg: Mapping[str, Any] = git_config if isinstance(git_config, Mapping) else {}
    notes = cfg.get("deploy_notes")
    hook_url = str(cfg.get("deploy_hook_url") or "").strip()
    hook_display = None
    if hook_url:
        from app.core.room_git_flow import deploy_hook_display_url

        hook_display = deploy_hook_display_url(hook_url)
    return {
        "push_main": cfg.get("deploy_push_main", False) is True,
        "hook_url": bool(hook_url),
        "hook_display": hook_display,
        # The binding is the place for the key (E1); the plain-text key is a
        # legacy Room that scripts/secrets_migrate.py has not moved yet.
        "hook_signed": bool(
            str(cfg.get("deploy_hook_secret_binding_id") or "").strip()
            or str(cfg.get("deploy_hook_secret") or "").strip()
        ),
        "external": str(cfg.get("deploy_mode") or "").strip().lower() == MODE_EXTERNAL,
        "notes": notes if isinstance(notes, str) else None,
    }


# ── Settings a person writes (E1) ────────────────────────────────────────────

#: ``deploy_mode`` values. ``auto`` = the profile is computed; ``external`` =
#: deploys happen outside Legion once ``main`` is in the repository.
DEPLOY_MODES = frozenset({"auto", MODE_EXTERNAL})
DEPLOY_HOOK_URL_MAX = 2048
_LOCAL_HOOK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _hook_url_error(url: str) -> Optional[str]:
    from urllib.parse import urlsplit

    if url.endswith("/…"):
        # The masked form the API shows (room_git_flow.deploy_hook_display_url):
        # sent back, it would replace the real hook with a dead one.
        return "deploy_hook_url is the masked form of a stored URL; send the full URL or leave the key out"
    if len(url) > DEPLOY_HOOK_URL_MAX:
        return f"deploy_hook_url is longer than {DEPLOY_HOOK_URL_MAX} characters"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return "deploy_hook_url is not a valid URL"
    if not host:
        return "deploy_hook_url is not a valid URL"
    if parts.username is not None or parts.password is not None:
        return "deploy_hook_url must not carry a user name or password"
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and (host in _LOCAL_HOOK_HOSTS or host.endswith(".localhost")):
        return None
    return "deploy_hook_url must use https:// (http:// only for localhost)"


def validate_deploy_settings(git_config: Mapping[str, Any]) -> dict[str, Any]:
    """Check and normalise the deploy keys of a ``git_config`` write.

    Only keys present in the write are looked at — the stored config is
    merged (``room_git_flow.merge_git_config``), and ``None`` removes a key.
    An empty string removes it too. Raises ``ValueError`` with the first
    problem; returns the normalised mapping otherwise. The signing key itself
    never comes this way: it is a SecretStore binding
    (``deploy_hook_secret_binding_id``), and a plain ``deploy_hook_secret`` is
    already refused by ``assert_no_secret_fields``.
    """
    out = dict(git_config)

    if "deploy_push_main" in out:
        value = out["deploy_push_main"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("deploy_push_main must be true or false")
        # Off is the default: an unticked box removes the key instead of
        # leaving ``false`` behind in every Room that ever tried it.
        if value is False:
            out["deploy_push_main"] = None

    if "deploy_hook_url" in out:
        value = out["deploy_hook_url"]
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("deploy_hook_url must be a string")
            value = value.strip()
            if value:
                error = _hook_url_error(value)
                if error:
                    raise ValueError(error)
            out["deploy_hook_url"] = value or None

    if "deploy_hook_secret_binding_id" in out:
        value = out["deploy_hook_secret_binding_id"]
        if value not in (None, ""):
            try:
                UUID(str(value))
            except (TypeError, ValueError):
                raise ValueError("deploy_hook_secret_binding_id must be a binding id") from None
        else:
            out["deploy_hook_secret_binding_id"] = None

    if "deploy_mode" in out:
        value = out["deploy_mode"]
        if value is not None:
            if not isinstance(value, str) or value.strip().lower() not in DEPLOY_MODES:
                raise ValueError("deploy_mode must be one of: " + ", ".join(sorted(DEPLOY_MODES)))
            value = value.strip().lower()
            # ``auto`` is the default; storing it would only be noise.
            out["deploy_mode"] = None if value == "auto" else value

    if "deploy_notes" in out:
        value = out["deploy_notes"]
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("deploy_notes must be text")
            value = value.strip()
            if len(value) > DEPLOY_NOTES_MAX:
                raise ValueError(f"deploy_notes is longer than {DEPLOY_NOTES_MAX} characters")
            from app.core.secrets.redaction import redact_secrets_in_text

            # The notes go into every planner's and agent's prompt.
            if redact_secrets_in_text(value) != value:
                raise ValueError(
                    "deploy_notes looks like it contains a password or key; "
                    "keep secrets in the Room's secrets, not in the notes"
                )
            out["deploy_notes"] = value or None

    return out


# ── Database part ────────────────────────────────────────────────────────────


async def gather_facts(db, room_id: UUID) -> DeployFacts:
    """Read every fact :func:`compute_profile` needs. Metadata only — never a secret value."""
    from sqlalchemy import select

    from app.core import vps_deploy_key, vps_inventory
    from app.core.mcp_gateway import _VPS_MCP_MARKET_SLUG, room_mcp_briefs
    from app.models.agent import Agent
    from app.models.market import AgentSkill, UserInstalledItem
    from app.models.room import Room, RoomAgentLink

    room = await db.get(Room, room_id)
    git_fields = facts_from_git_config(getattr(room, "git_config", None))

    repo = None
    try:
        repo = await vps_deploy_key.room_repo_summary(db, room_id)
    except Exception:
        logger.debug("deploy_profile: repo summary failed for room %s", room_id, exc_info=True)

    servers: list[ServerFact] = []
    try:
        for row in await vps_inventory.list_servers(db, room_id):
            servers.append(ServerFact(
                name=str(row["name"]),
                has_key=bool(row.get("has_key") or row.get("has_password")),
                has_host_key=bool(row.get("fingerprint")),
                prepared=bool(row.get("prepared_at")),
                deploy_credential=str(row.get("deploy_credential") or "none"),
            ))
    except Exception:
        logger.debug("deploy_profile: server list failed for room %s", room_id, exc_info=True)

    vps_brief = None
    try:
        vps_brief = next(
            (b for b in await room_mcp_briefs(room_id, db) if b.market_slug == _VPS_MCP_MARKET_SLUG),
            None,
        )
    except Exception:
        logger.debug("deploy_profile: MCP briefs failed for room %s", room_id, exc_info=True)

    agent_rows = (
        await db.execute(
            select(Agent.id, Agent.nickname)
            .join(RoomAgentLink, RoomAgentLink.agent_id == Agent.id)
            .where(RoomAgentLink.room_id == room_id)
        )
    ).all()
    agent_ids = [row[0] for row in agent_rows]
    skilled: set[UUID] = set()
    if agent_ids:
        skilled = set(
            (
                await db.execute(
                    select(AgentSkill.agent_id)
                    .join(UserInstalledItem, UserInstalledItem.id == AgentSkill.user_installed_item_id)
                    .where(
                        AgentSkill.agent_id.in_(agent_ids),
                        UserInstalledItem.market_slug == DEPLOY_SKILL_SLUG,
                        UserInstalledItem.status == "active",
                    )
                )
            ).scalars().all()
        )
    agents = tuple(
        AgentFact(
            agent_id=agent_id,
            nickname=str(nickname),
            has_vps_mcp=bool(vps_brief and vps_brief.available_to(agent_id)),
            has_deploy_skill=agent_id in skilled,
        )
        for agent_id, nickname in agent_rows
    )

    return DeployFacts(
        has_repo=repo is not None,
        repo_branch=(repo or {}).get("branch") if repo else None,
        vps_mcp_attached=vps_brief is not None,
        vps_mcp_scope=vps_brief.mode if vps_brief else None,
        servers=tuple(servers),
        agents=agents,
        **git_fields,
    )


async def room_deploy_profile(db, room_id: UUID) -> DeployProfile:
    return compute_profile(await gather_facts(db, room_id))


# ── What the planner and the agents read (E3) ────────────────────────────────

#: One line per mode for a reader who does not plan (an executing agent).
MODE_SUMMARY = {
    MODE_EXTERNAL: "deploys happen outside Legion",
    MODE_CI_ON_MAIN: "a deploy starts by itself after a person approves the promotion to {main}",
    MODE_VPS_AGENT: "agents with the VPS Deploy (SSH) tools deploy to the Room's servers",
    MODE_PUBLISH_ONLY: "no agent deploys; a person pushes {main} and deploys",
    MODE_NONE: "the Room has no way to deploy",
}

#: Deployers named in the prompt; the rest are counted.
_PROMPT_DEPLOYERS = 3
#: Missing items in the prompt; the room_config tool lists all of them.
_PROMPT_MISSING = 3
#: The person's notes are cut in the prompt; the room_config tool prints them whole.
PROMPT_NOTES_MAX = 300


def prompt_summary(profile: DeployProfile) -> dict[str, Any]:
    """The JSON-safe part of a profile the prompt block carries.

    No hook URL, no server address, no secret — names, codes and sentences
    computed above. ``deployer_ids`` lets the renderer tell an agent whether
    *it* is one of the deployers without a second database read.
    """
    facts = profile.facts
    deployer_ids = [
        str(a.agent_id) for a in facts.agents if a.has_vps_mcp
    ] if facts and facts.vps_mcp_attached else []
    skilled = {a.nickname for a in (facts.agents if facts else ()) if a.has_deploy_skill}
    return {
        "primary": profile.primary,
        "modes": list(profile.modes),
        "plan_rule": profile.plan_rule,
        "branch": (facts.repo_branch if facts else None) or "main",
        "deployers": list(profile.deployers),
        "deployer_ids": deployer_ids,
        "skilled": sorted(n for n in profile.deployers if n in skilled),
        "recommended_deployer": profile.recommended_deployer,
        "missing": [
            {"code": m.code, "severity": m.severity, "message": m.message} for m in profile.missing
        ],
        "notes": profile.notes,
    }


async def room_deploy_summary(db, room_id: UUID) -> Optional[dict[str, Any]]:
    """:func:`prompt_summary` of the Room, or None when it cannot be read.

    Best-effort like every other brick of the memory layer: a broken read must
    not fail a session start.
    """
    try:
        return prompt_summary(await room_deploy_profile(db, room_id))
    except Exception:
        logger.debug("deploy_profile: summary failed for room %s", room_id, exc_info=True)
        return None


def render_section(
    summary: Mapping[str, Any],
    *,
    for_agent: bool,
    agent_id: Optional[UUID | str] = None,
    full: bool = False,
) -> list[str]:
    """The "Deploy" lines, shared by the prompt block and the room_config tool.

    ``for_agent=False`` is the planner's view (ChatMaster): the plan rule, who
    deploys, what blocks it. ``for_agent=True`` is an executing agent's view:
    what happens to its work and whether *it* may deploy. ``full`` (the tool)
    lists every missing item and the whole notes text.
    """
    primary = str(summary.get("primary") or MODE_NONE)
    modes = [str(m) for m in summary.get("modes") or [primary]]
    main = str(summary.get("branch") or "main")
    deployers = [str(n) for n in summary.get("deployers") or []]
    skilled = set(summary.get("skilled") or [])
    recommended = summary.get("recommended_deployer")
    missing = list(summary.get("missing") or [])
    notes = (summary.get("notes") or "").strip()

    also = [m for m in modes if m != primary]
    mode_line = f"Mode: {primary} — " + MODE_SUMMARY.get(primary, "").format(main=main) + "."
    if also:
        mode_line += " Also: " + ", ".join(also) + "."
    lines = [mode_line]

    if not for_agent:
        lines.append(f"Plan rule: {summary.get('plan_rule')}")
        # E4 — the mark propose_plan checks against this profile.
        lines.append('Mark a plan step that deploys or changes a live server with kind="deploy".')
        if deployers:
            shown = [f"@{n}" + (" (deploy skill)" if n in skilled else "") for n in deployers]
            limit = len(shown) if full else _PROMPT_DEPLOYERS
            text = ", ".join(shown[:limit])
            if len(shown) > limit:
                text += f" +{len(shown) - limit} more"
            lines.append(f"Can deploy over SSH: {text}.")
    else:
        mine = agent_id is not None and str(agent_id) in {str(i) for i in summary.get("deployer_ids") or []}
        if primary == MODE_VPS_AGENT and mine:
            lines.append(
                "You can deploy: publish_for_deploy, then on the server `git fetch` and "
                "`git checkout <sha>` of the commit it returns; vps_repo_status shows the result."
            )
        elif MODE_VPS_AGENT in modes and mine:
            lines.append(
                "Do not deploy the code yourself — it ships another way (see Mode). You have the "
                "server tools for a task that changes the server itself, such as a rollback or a "
                "config fix."
            )
        elif MODE_VPS_AGENT in modes and recommended and not mine:
            lines.append(
                f"You cannot deploy yourself; @{recommended} can. If your task asks for a deploy, "
                "finish the work and say so in your report."
            )
        else:
            lines.append(
                "Do not deploy yourself. If your task asks for a deploy, finish the work and say "
                "in your report what a person has to do."
            )

    relevant = missing if full else [m for m in missing if m.get("severity") in (SEVERITY_BLOCK, SEVERITY_WARN)]
    if relevant:
        limit = len(relevant) if full else _PROMPT_MISSING
        lines.append("Missing setup (a person fixes it in repository settings → Deploy):")
        for item in relevant[:limit]:
            lines.append(f"  - [{item.get('severity')}] {item.get('message')}")
        if len(relevant) > limit:
            lines.append(f"  - +{len(relevant) - limit} more (room_config lists all)")

    if notes:
        if not full and len(notes) > PROMPT_NOTES_MAX:
            notes = notes[:PROMPT_NOTES_MAX].rstrip() + "… (room_config has the full text)"
        lines.append(f"The person's deploy notes: {notes}")
    return lines


# ── A proposed plan against the profile (E4) ─────────────────────────────────

#: The ``kind`` a propose_plan step carries when it deploys or changes a live server.
STEP_KIND_DEPLOY = "deploy"


def normalize_step_kind(value: Any) -> str:
    """``"deploy"`` or ``""`` — the only kind a plan step has today."""
    return STEP_KIND_DEPLOY if str(value or "").strip().lower() == STEP_KIND_DEPLOY else ""


def _assignee_token(value: Any) -> str:
    return str(value or "").strip().lstrip("@").strip()


def check_plan_steps(
    steps: Sequence[Mapping[str, Any]], summary: Optional[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Notices for the deploy steps of a proposed plan that the Room cannot run.

    Soft by design (decision R2): the plan is still shown and may be accepted;
    the notices go on the confirmation card for the person and into the
    planner's history, so an Edit turn sees why. Only steps marked
    ``kind="deploy"`` are checked — recognising a deploy by its wording would
    break in every language but one.

    Each notice: ``{"code", "step", "title", "message"}`` with ``step`` 1-based.
    """
    if not summary:
        return []
    deploy_steps = [
        (i, s) for i, s in enumerate(steps or [], start=1)
        if normalize_step_kind(s.get("kind")) == STEP_KIND_DEPLOY
    ]
    if not deploy_steps:
        return []

    primary = str(summary.get("primary") or MODE_NONE)
    modes = [str(m) for m in summary.get("modes") or [primary]]
    main = str(summary.get("branch") or "main")
    deployers = [str(n) for n in summary.get("deployers") or []]
    folded = {n.casefold(): n for n in deployers}
    deployer_ids = {str(i).lower() for i in summary.get("deployer_ids") or []}
    skilled = {str(n).casefold() for n in summary.get("skilled") or []}
    recommended = summary.get("recommended_deployer")
    blocking = [m for m in summary.get("missing") or [] if m.get("severity") == SEVERITY_BLOCK]

    notices: list[dict[str, Any]] = []

    def add(code: str, index: int, step: Mapping[str, Any], message: str) -> None:
        notices.append({
            "code": code,
            "step": index,
            "title": str(step.get("title") or ""),
            "message": message,
        })

    for index, step in deploy_steps:
        label = f"Step {index} is a deploy"
        if primary != MODE_VPS_AGENT:
            # The code ships another way (a pipeline, a hook, outside Legion).
            # SSH deployers in the same Room do not change that: the plan rule
            # says so, and a step that only changes the server is the person's
            # call — the notice is soft and names who could run it.
            how = MODE_SUMMARY.get(primary, "").format(main=main)
            code = "deploy_step_redundant" if primary == MODE_CI_ON_MAIN else "deploy_step_not_possible"
            add(code, index, step, f"{label}, but in this Room {how}. {summary.get('plan_rule') or ''}".strip())
            continue
        if blocking:
            add(
                "deploy_setup_incomplete", index, step,
                f"{label}, but the Room's deploy setup is incomplete: {blocking[0].get('message')} "
                "A person fixes it in repository settings → Deploy.",
            )
            continue
        token = _assignee_token(step.get("assignee"))
        who = f"@{recommended}" if recommended else "an agent with the VPS Deploy (SSH) tools"
        if not token:
            add("deploy_step_unassigned", index, step, f"{label} with no assignee; give it to {who}.")
            continue
        is_deployer = token.casefold() in folded or token.lower() in deployer_ids
        if not is_deployer:
            add(
                "deploy_assignee_cannot", index, step,
                f"{label}, but @{token} has no VPS Deploy (SSH) tools in this Room; {who} has them.",
            )
            continue
        if skilled and token.casefold() in folded and token.casefold() not in skilled:
            add(
                "deploy_assignee_no_skill", index, step,
                f"{label}; @{folded[token.casefold()]} has the server tools but not the "
                f"'Deploy to a VPS' skill, {who} has both.",
            )
    return notices


def render_plan_notices(notices: Sequence[Mapping[str, Any]]) -> str:
    """The notices as one paragraph for the planner's history."""
    if not notices:
        return ""
    return "Deploy check: " + " ".join(str(n.get("message") or "") for n in notices)
