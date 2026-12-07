"""Resolve an agent's skills into text for system prompt injection.

An agent's skill selection lives in AgentSkill, which links to a Hub-owned
UserInstalledItem.  The former llm_config ``skill_ids``/``skills`` fallback is
gone: skill_legacy_migration moves those fields into AgentSkill rows (and the
free text into the system prompt) at startup.

With ``SKILLS_ON_DEMAND`` on, sessions that have tools get only an index and
read a body through the ``load_skill`` tool (``resolve_agent_skills_prompt``,
``load_skill_text``); tool-less paths keep ``resolve_agent_skills_text``.
Otherwise SKILL.md bodies are always injected. Skills with bundled files (file_count>0,
internal design notes Stage 4) also get a compact manifest of file
paths appended — never file content. The manifest is rendered from SkillFile
rows directly (not from an actual materialize_agent_skills() call), so it
shows up in the prompt even before Stage 3's lazy materialization has run for
this session — the file tree is the same either way.
"""

import logging
import os
from typing import Any, List, Optional
from uuid import UUID

from sqlalchemy import or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.skill_materialize import SKILLS_ROOT
from app.models.agent import Agent
from app.models.market import AgentSkill, UserInstalledItem
from app.models.skill import Skill, SkillFile

logger = logging.getLogger(__name__)

# internal design notes E1 (R13): skills on demand.  The prompt
# of a session that has tools carries only an index (name + one line); the
# agent reads a skill's body with ``load_skill``.  Off = the old behaviour:
# every assigned skill body in the prompt.
LOAD_SKILL = "load_skill"
_INDEX_DESCRIPTION_MAX = 200

#: Shared (owner_id NULL) skills that are always in a ChatMaster's index even
#: without an AgentSkill assignment.  A name with no shared row is ignored, so
#: listing a skill that ships later (E7) is harmless.
CM_SYSTEM_SKILLS: tuple[str, ...] = ("skill-pipeline-builder",)

#: First line of a ``load_skill`` result that carries a skill body.  The
#: context assembler keys on it to notice when compaction drops a body.
LOADED_SKILL_HEADER = "# Skill loaded: "


def skills_on_demand_enabled() -> bool:
    return os.getenv("SKILLS_ON_DEMAND", "off").strip().lower() in ("1", "on", "true", "yes")


def session_is_cm(session: Any) -> bool:
    """True when *session* is driven by the ChatMaster (its own prompt/side)."""
    kind = str(getattr(session, "kind", "") or "")
    if kind in ("user_cm_p1", "user_cm_p2", "cm_self_plan"):
        return True
    return kind == "cm_agent_proxy" and getattr(session, "side", None) == "chat_master"


async def _assigned_skill_ids(agent: Agent, db: AsyncSession) -> List[UUID]:
    """Skill ids assigned to *agent* (AgentSkill → active user item), in order."""
    assigned = await db.execute(
        select(UserInstalledItem)
        .join(AgentSkill, AgentSkill.user_installed_item_id == UserInstalledItem.id)
        .where(
            AgentSkill.agent_id == agent.id,
            UserInstalledItem.user_id == agent.owner_id,
            UserInstalledItem.type == "skill",
            UserInstalledItem.status == "active",
        )
        .order_by(AgentSkill.created_at)
    )
    return [
        skill_id
        for item in assigned.scalars().all()
        if (skill_id := getattr(item, "skill_id", None)) is not None
    ]


async def visible_skills(agent: Agent, db: AsyncSession, *, cm: bool = False) -> List[Skill]:
    """Skills this agent may see and load, in index order.

    Assigned skills first (assignment order, owner scope enforced), then — for
    a ChatMaster — the shared CM system skills it was not assigned explicitly.
    """
    skill_ids = await _assigned_skill_ids(agent, db)
    skills: List[Skill] = []
    if skill_ids:
        result = await db.execute(
            select(Skill).where(
                Skill.id.in_(skill_ids),
                or_(Skill.owner_id.is_(None), Skill.owner_id == agent.owner_id),
            )
        )
        by_id = {skill.id: skill for skill in result.scalars().all()}
        skills = [by_id[sid] for sid in skill_ids if sid in by_id]
    if cm and CM_SYSTEM_SKILLS:
        have = {skill.name for skill in skills}
        wanted = [name for name in CM_SYSTEM_SKILLS if name not in have]
        if wanted:
            result = await db.execute(
                select(Skill).where(Skill.owner_id.is_(None), Skill.name.in_(wanted))
            )
            rows = list(result.scalars().all())
            for name in wanted:
                # A DB can hold both a 'builtin' and a 'store' shared row of one
                # name; the store row is the live one (bundled_skills.shared_skill).
                same = [row for row in rows if row.name == name]
                row = next((r for r in same if r.source != "builtin"), same[0] if same else None)
                if row is not None:
                    skills.append(row)
    return skills


def _index_line(skill: Skill) -> str:
    description = " ".join((skill.description or "").split())
    if len(description) > _INDEX_DESCRIPTION_MAX:
        description = description[: _INDEX_DESCRIPTION_MAX - 1].rstrip() + "…"
    line = f"- {skill.name}"
    if description:
        line += f": {description}"
    if skill.file_count > 0:
        line += " [has files]"
    return line


def render_skills_index(skills: List[Skill]) -> str:
    if not skills:
        return ""
    return "\n".join(
        [
            "These skills are available but not loaded. Before work a skill covers, call "
            f"{LOAD_SKILL}(name) and follow what it returns; a loaded skill stays loaded "
            "for this session.",
            *(_index_line(skill) for skill in skills),
        ]
    )


async def resolve_agent_skills_index(agent: Agent, db: AsyncSession, *, cm: bool = False) -> str:
    try:
        return render_skills_index(await visible_skills(agent, db, cm=cm))
    except Exception:
        logger.exception("Failed to load the skills index for agent %s", agent.id)
        return ""


async def resolve_agent_skills_prompt(agent: Agent, db: AsyncSession, *, cm: bool = False) -> str:
    """Skills section for a session that has tools (``load_skill`` among them).

    Flag on → the index; off → every assigned body, as before.
    """
    if skills_on_demand_enabled():
        return await resolve_agent_skills_index(agent, db, cm=cm)
    return await resolve_agent_skills_text(agent, db)


async def load_skill_text(agent: Agent, name: str, db: AsyncSession, *, cm: bool = False) -> Optional[str]:
    """The ``load_skill`` payload for *name*, or None if the agent cannot see it."""
    wanted = (name or "").strip()
    if not wanted:
        return None
    skills = await visible_skills(agent, db, cm=cm)
    skill = next((s for s in skills if s.name == wanted), None)
    if skill is None:
        lowered = wanted.lower()
        skill = next(
            (s for s in skills if s.name.lower() == lowered or (s.display_name or "").lower() == lowered),
            None,
        )
    if skill is None:
        return None
    files: list[SkillFile] = []
    if skill.file_count > 0:
        result = await db.execute(
            select(SkillFile).where(SkillFile.skill_id == skill.id).order_by(SkillFile.path)
        )
        files = list(result.scalars().all())
    section = f"{LOADED_SKILL_HEADER}{skill.name}"
    if skill.description.strip():
        section += f"\n{skill.description.strip()}"
    body = (skill.skill_md or "").strip()
    if body:
        section += f"\n\n{body}"
    manifest = _render_bundled_files_manifest(skill, files)
    if manifest:
        section += f"\n\n{manifest}"
    return section

# Manifest rendering limits (internal design notes §6.1): keep the
# bundled-files section compact regardless of how large the skill package is.
_MANIFEST_DIR_COLLAPSE_THRESHOLD = 5   # a dir with more files than this collapses to one line
_MANIFEST_MAX_LINES = 40               # hard cap on rendered file lines

# Provenance tag rendered in the manifest (internal design notes
# Stage 7): lets the agent (and, by extension, the user reading its
# reasoning) tell verified Market code from a skill someone uploaded directly.
_SOURCE_LABELS = {
    "store": "verified (installed from Legion Market)",
    "upload": "user-provided (uploaded directly, not Market-reviewed)",
    "builtin": "builtin (bundled with Legion)",
}


async def resolve_agent_skills_text(agent: Agent, db: AsyncSession) -> str:
    """Build the skills section of an agent's system prompt.

    Only AgentSkill rows count.  Each row must point to an active, user-owned
    ``type=skill`` registry item and a skill owned by the agent's owner (or a
    shared one).
    """
    try:
        skill_ids = await _assigned_skill_ids(agent, db)
    except Exception:
        logger.exception("Failed to load skills for agent %s", agent.id)
        return ""

    if not skill_ids:
        return ""
    return await _render_skill_ids(skill_ids, agent.owner_id, db)


async def _render_skill_ids(skill_ids: List[UUID], owner_id: UUID, db: AsyncSession) -> str:
    """Load skill bodies in assignment order, enforcing the skill owner scope."""
    try:
        result = await db.execute(
            select(Skill).where(
                Skill.id.in_(skill_ids),
                or_(Skill.owner_id.is_(None), Skill.owner_id == owner_id),
            )
        )
        by_id = {skill.id: skill for skill in result.scalars().all()}
    except Exception:
        logger.exception("Failed to load skill bodies")
        return ""

    # Bundled-files manifest (Stage 4): only queried when at least one resolved
    # skill actually has files, so markdown-only skills cost no extra query.
    bundled_ids = [skill.id for skill in by_id.values() if skill.file_count > 0]
    files_by_skill: dict[UUID, list[SkillFile]] = {}
    if bundled_ids:
        try:
            file_result = await db.execute(
                select(SkillFile)
                .where(SkillFile.skill_id.in_(bundled_ids))
                .order_by(SkillFile.path)
            )
            for row in file_result.scalars().all():
                files_by_skill.setdefault(row.skill_id, []).append(row)
        except Exception:
            logger.exception("Failed to load bundled file manifest")

    sections: List[str] = []
    for skill_id in skill_ids:
        skill = by_id.get(skill_id)
        if not skill:
            continue
        body = (skill.skill_md or "").strip()
        section = f"## Skill: {skill.display_name or skill.name}"
        if skill.description.strip():
            section += f"\n{skill.description.strip()}"
        if body:
            section += f"\n\n{body}"
        manifest = _render_bundled_files_manifest(skill, files_by_skill.get(skill.id) or [])
        if manifest:
            section += f"\n\n{manifest}"
        sections.append(section)
    return "\n\n".join(sections)


def _render_bundled_files_manifest(skill: Skill, files: List[SkillFile]) -> str:
    """L3 progressive-disclosure manifest: file paths only, never content.

    Returns "" for markdown-only skills (file_count==0) so old skills render
    exactly as before Stage 4.
    """
    if skill.file_count <= 0 or not files:
        return ""

    root_abs = f"/workspace/{SKILLS_ROOT}/{skill.name}"
    lines = [
        "### Bundled files (available on disk — DO NOT read unless needed)",
        f"Source: {_SOURCE_LABELS.get(skill.source, skill.source)}",
        f"Skill root: {root_abs}/  (paths in SKILL.md above are relative to this root)",
        f"Run scripts via bash, e.g.  python {root_abs}/<script path> [args]",
    ]
    dep_line = _render_dependencies_line(skill.dependencies)
    if dep_line:
        lines.append(dep_line)
    lines.append(f"Files ({len(files)}):")
    for entry in _collapse_file_tree([f.path for f in files]):
        lines.append(f"  {entry}")
    return "\n".join(lines)


def _render_dependencies_line(dependencies: Optional[dict]) -> str:
    """One-line note about declared runtime deps (Stage 5 §7.2) — informational
    only; the actual install/office-image decisions happen elsewhere
    (core/skill_materialize.py, core/workspace_image.py)."""
    if not isinstance(dependencies, dict):
        return ""
    pip_deps = dependencies.get("pip") or []
    apt_deps = dependencies.get("apt") or []
    parts = []
    if pip_deps:
        parts.append(f"pip: {', '.join(str(p) for p in pip_deps)} (auto-installed if network is enabled)")
    if apt_deps:
        parts.append(f"apt: {', '.join(str(p) for p in apt_deps)} (needs the office workspace image)")
    return "Dependencies — " + "; ".join(parts) if parts else ""


def _collapse_file_tree(paths: List[str]) -> List[str]:
    """Group file paths by their immediate parent directory.

    Directories with more than `_MANIFEST_DIR_COLLAPSE_THRESHOLD` files collapse
    to a single summary line so a package like xlsx's 49-file schemas/ dir does
    not blow up the prompt. `paths` must already be sorted (the SkillFile query
    orders by path), so files under the same directory are contiguous.
    """
    groups: List[tuple[str, List[str]]] = []
    for path in paths:
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if groups and groups[-1][0] == parent:
            groups[-1][1].append(path)
        else:
            groups.append((parent, [path]))

    lines: List[str] = []
    for parent, group in groups:
        if len(group) > _MANIFEST_DIR_COLLAPSE_THRESHOLD:
            label = f"{parent}/" if parent else "./"
            lines.append(f"{label}…  ({len(group)} more under {label})")
        else:
            lines.extend(group)

    if len(lines) > _MANIFEST_MAX_LINES:
        lines = lines[: _MANIFEST_MAX_LINES - 1]
        lines.append("…  (manifest truncated — see the Files count above for the total)")
    return lines
