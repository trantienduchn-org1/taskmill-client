import importlib.resources
import shutil
import tempfile
from pathlib import Path

STARTER_SKILL_NAMES: tuple[str, ...] = (
    "dev",
    "qa",
    "reviewer",
    "squad-lead",
    "plan-critic",
)
FRONT_AGENT_SKILL_NAME: str = "front-agent"
SKILL_FILE: str = "SKILL.md"
PROMPT_TEMPLATES_DOC_URL: str = "https://taskmill.dev/docs/agent-prompt-templates.md"


def _bundled_root() -> Path:
    return Path(str(importlib.resources.files("taskmill_client") / "bundled_skills"))


def starter_skill_text(name: str) -> str:
    """Read the bundled SKILL.md for a starter role playbook."""
    if name not in STARTER_SKILL_NAMES:
        raise ValueError(f"unknown starter skill: {name!r}")
    return (_bundled_root() / "starter" / name / SKILL_FILE).read_text(encoding="utf-8")


def front_agent_skill_text() -> str:
    """Read the bundled static SKILL.md for the Front Agent."""
    return (_bundled_root() / FRONT_AGENT_SKILL_NAME / SKILL_FILE).read_text(encoding="utf-8")


def validate_skill_path_target(target_dir: Path) -> None:
    """Fail fast when `target_dir` already exists as a non-directory (e.g. a regular file)."""
    if target_dir.is_symlink() and not target_dir.is_dir():
        raise ValueError(f"skill_path is not a directory: {target_dir}")
    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"skill_path is a file, not a directory: {target_dir}")


def dir_has_real_skills(path: Path) -> bool:
    """Return True when `path` is a directory containing at least one `<name>/SKILL.md` skill."""
    if not path.is_dir():
        return False
    return any(
        entry.is_dir() and not entry.name.startswith(".") and (entry / SKILL_FILE).is_file()
        for entry in path.iterdir()
    )


def seed_starter_skills(target_dir: Path) -> bool:
    """Atomically seed the 5 starter role playbooks into `target_dir` when it does not exist or
    contains no real `<name>/SKILL.md` skills. Returns True if seeded, False if skipped because
    real skills already exist."""
    validate_skill_path_target(target_dir)
    if target_dir.is_dir() and dir_has_real_skills(target_dir):
        return False

    source_root: Path = _bundled_root() / "starter"
    if not target_dir.exists():
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{target_dir.name}.tmp-", dir=target_dir.parent))
        try:
            for name in STARTER_SKILL_NAMES:
                shutil.copytree(source_root / name, staging / name)
            staging.rename(target_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return True

    # Existing directory with no real skills (e.g. empty, `.DS_Store`, or `README.md`): stage
    # inside target_dir and move each skill folder into place without overwriting existing entries;
    # roll back any already-moved skills on failure or interrupt.
    staging = Path(tempfile.mkdtemp(prefix=".taskmill-seed-tmp-", dir=target_dir))
    moved: list[Path] = []
    try:
        for name in STARTER_SKILL_NAMES:
            shutil.copytree(source_root / name, staging / name)
        for name in STARTER_SKILL_NAMES:
            dest: Path = target_dir / name
            if dest.exists() or dest.is_symlink():
                continue
            (staging / name).rename(dest)
            moved.append(dest)
    except BaseException:
        for dest in moved:
            shutil.rmtree(dest, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True
