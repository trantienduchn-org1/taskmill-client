import logging
from pathlib import Path

_logger = logging.getLogger(__name__)

SKILL_FILE: str = "SKILL.md"
INFO_EXCLUDE: Path = Path("info") / "exclude"


def is_safe_skill_name(name: str) -> bool:
    """Return True when ``name`` is a single safe path segment."""
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    path = Path(name)
    return not path.is_absolute() and path.name == name


def validate_skill_names(names: object) -> list[str]:
    """Validate that ``names`` is a list of safe skill names and return them."""
    if not isinstance(names, list):
        raise ValueError(f"skill names must be a list, got {type(names).__name__}")
    validated: list[str] = []
    for item in names:
        if not isinstance(item, str) or not is_safe_skill_name(item):
            raise ValueError(f"unsafe skill name: {item!r}")
        validated.append(item)
    return validated


class SkillFolder:
    """Skills on disk under `root`: each skill is a subfolder holding a `SKILL.md` (symlinks
    followed). No root means no skills."""

    def __init__(self, root: Path | None) -> None:
        self._root = root

    @property
    def root(self) -> Path | None:
        return self._root

    def missing(self, names: list[str]) -> list[str]:
        """The names with no skill folder on this machine, in the order given."""
        validated = validate_skill_names(names)
        root: Path | None = self._root
        return [n for n in validated if root is None or not (root / n / SKILL_FILE).is_file()]

    def available(self) -> list[str]:
        """The names of the skills on this machine, sorted."""
        root: Path | None = self._root
        if root is None or not root.is_dir():
            return []
        return sorted(
            d.name
            for d in root.iterdir()
            if is_safe_skill_name(d.name) and (d / SKILL_FILE).is_file()
        )

    def link_into(self, skills_dir: Path, names: list[str]) -> None:
        """One link per skill in `names`, from `skills_dir` into this folder; a link pointing
        anywhere else is repointed, and links to skills no longer named are removed. Anything else
        in `skills_dir` is left alone."""
        validated = validate_skill_names(names)
        skills_dir.mkdir(parents=True, exist_ok=True)
        for entry in skills_dir.iterdir():
            if entry.is_symlink() and entry.name not in validated:
                entry.unlink()
        if self._root is None:
            return
        for name in validated:
            link: Path = skills_dir / name
            target: Path = self._root / name
            if link.is_symlink():
                if link.readlink() == target:
                    continue
                link.unlink()
            elif link.exists():
                _logger.warning("skill %s not linked: %s is not a link", name, link)
                continue
            link.symlink_to(target)


def _resolve_git_common_dir(repo: Path) -> Path | None:
    """Resolve the git common directory for `repo` (standard `.git` dir or linked worktree)."""
    dot_git: Path = repo / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    try:
        text: str = dot_git.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    gitdir_line: str | None = next(
        (line for line in text.splitlines() if line.startswith("gitdir:")), None
    )
    if gitdir_line is None:
        return None
    raw_gitdir: str = gitdir_line.removeprefix("gitdir:").strip()
    if not raw_gitdir:
        return None
    git_dir: Path = (repo / raw_gitdir).resolve()
    if not git_dir.is_dir():
        return None
    commondir_file: Path = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            raw_common: str = commondir_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not raw_common:
            return None
        common_dir: Path = (git_dir / raw_common).resolve()
        return common_dir if common_dir.is_dir() else None
    return git_dir


def exclude_from_git(repo: Path, pattern: str) -> None:
    """Keep `pattern` out of the repository's `git status` without touching a tracked file, by
    listing it in `<git-common-dir>/info/exclude`. Does nothing when `repo` is not a git
    checkout."""
    common_dir: Path | None = _resolve_git_common_dir(repo)
    if common_dir is None:
        return
    exclude: Path = common_dir / INFO_EXCLUDE
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = exclude.read_text().splitlines() if exclude.exists() else []
    if pattern not in lines:
        exclude.write_text("\n".join([*lines, pattern]) + "\n")
