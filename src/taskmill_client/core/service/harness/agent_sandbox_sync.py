import logging
import shutil
from pathlib import Path

from taskmill_client.core.domain.fleet import AGENTS_MD, PROTOCOL_SKILL_NAME
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.pkg.skills import SKILL_FILE, SkillFolder, exclude_from_git

logger = logging.getLogger(__name__)

AGENTS_SKILLS_REL: Path = Path(".agents") / "skills"
CLAUDE_SKILLS_REL: Path = Path(".claude") / "skills"
CLAUDE_TO_AGENTS_SKILLS: Path = Path("..") / ".agents" / "skills"
_warned_reserved_skill_roots: set[str] = set()


def filter_reserved_skills(available: list[str], skills_root: Path | None) -> list[str]:
    """Drop reserved server-managed skill names from the user's skill path with a once-per-path
    warning."""
    if PROTOCOL_SKILL_NAME not in available:
        return available
    where: str = str(skills_root) if skills_root is not None else "skill_path"
    if where not in _warned_reserved_skill_roots:
        _warned_reserved_skill_roots.add(where)
        logger.warning(
            "Ignoring reserved skill %r found in %s: %r is managed by the server and cannot be"
            " overridden from skill_path",
            PROTOCOL_SKILL_NAME,
            where,
            PROTOCOL_SKILL_NAME,
        )
    return [name for name in available if name != PROTOCOL_SKILL_NAME]


def sync_skills(
    sandbox_root: Path,
    skills: SkillFolder,
    m: AgentManifest,
    available: list[str],
) -> None:
    """Link every available user skill into `<sandbox>/<username>/.agents/skills`, and point
    `.claude/skills` at `../.agents/skills` so Claude Code shares the same directory."""
    cwd: Path = sandbox_root / m.username
    user_skills: list[str] = filter_reserved_skills(available, skills.root)
    skills.link_into(cwd / AGENTS_SKILLS_REL, user_skills)
    exclude_from_git(cwd, ".agents/skills/")
    claude_skills: Path = cwd / CLAUDE_SKILLS_REL
    claude_skills.parent.mkdir(parents=True, exist_ok=True)
    if claude_skills.is_symlink():
        if claude_skills.readlink() != CLAUDE_TO_AGENTS_SKILLS:
            claude_skills.unlink()
            claude_skills.symlink_to(CLAUDE_TO_AGENTS_SKILLS)
    elif claude_skills.is_dir():
        shutil.rmtree(claude_skills)
        claude_skills.symlink_to(CLAUDE_TO_AGENTS_SKILLS)
    elif claude_skills.exists():
        claude_skills.unlink()
        claude_skills.symlink_to(CLAUDE_TO_AGENTS_SKILLS)
    else:
        claude_skills.symlink_to(CLAUDE_TO_AGENTS_SKILLS)
    exclude_from_git(cwd, ".claude/skills/")


def sync_agents_md(sandbox_root: Path, m: AgentManifest) -> None:
    """Make `<sandbox>/<username>/AGENTS.md` what the server holds: written only when its
    content differs, removed when the server holds none (empty). The server is the source of
    truth, so an edit by the agent is undone here. Anything that is not a regular file (a
    symlink the agent made) is removed first, so nothing is read or written through it."""
    file: Path = sandbox_root / m.username / AGENTS_MD
    if file.is_symlink():
        file.unlink()
    if not m.agents_md:
        file.unlink(missing_ok=True)
    elif not file.is_file() or file.read_text(encoding="utf-8") != m.agents_md:
        file.write_text(m.agents_md, encoding="utf-8")


def sync_protocol_skill(sandbox_root: Path, m: AgentManifest) -> None:
    """Make `<sandbox>/<username>/.agents/skills/taskmill-protocol/SKILL.md` what the server
    holds: written only when its content differs, removed when the server holds none (empty).
    Cross-runtime protection (Claude, Codex, Antigravity) relies on this <=120s reconciliation
    restoring the server copy; symlinks are unlinked first so nothing is written through them."""
    cwd: Path = sandbox_root / m.username
    for parent in (cwd / ".agents", cwd / AGENTS_SKILLS_REL):
        if parent.is_symlink():
            parent.unlink()
    skill_dir: Path = cwd / AGENTS_SKILLS_REL / PROTOCOL_SKILL_NAME
    if skill_dir.is_symlink():
        skill_dir.unlink()
    if not m.protocol_skill:
        if skill_dir.is_dir():
            shutil.rmtree(skill_dir)
        elif skill_dir.exists():
            skill_dir.unlink()
        return
    if skill_dir.exists() and not skill_dir.is_dir():
        skill_dir.unlink()
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file: Path = skill_dir / SKILL_FILE
    if skill_file.is_symlink():
        skill_file.unlink()
    if not skill_file.is_file() or skill_file.read_text(encoding="utf-8") != m.protocol_skill:
        skill_file.write_text(m.protocol_skill, encoding="utf-8")
    exclude_from_git(cwd, ".agents/skills/")
