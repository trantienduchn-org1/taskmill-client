import difflib
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from taskmill_client.app.fa.api import CliError
from taskmill_client.pkg.bundled_skills import (
    FRONT_AGENT_SKILL_NAME,
    SKILL_FILE,
    front_agent_skill_text,
)
from taskmill_client.pkg.defaults import default_front_agent_home

PromptFn = Callable[[str], str]


def install_front_agent_skill(
    target_dir: Path,
    *,
    force: bool = False,
    interactive: bool | None = None,
    prompt: PromptFn = input,
    out: TextIO | None = None,
) -> int:
    """Install or update the bundled static `front-agent` skill under `<target_dir>/front-agent/`.

    When the target already exists and differs (or is a symlink), prints a unified diff and asks
    for confirmation before overwriting. In non-interactive mode, refuses unless `force=True`.
    """
    stream: TextIO = out if out is not None else sys.stdout
    resolved_dir: Path = target_dir.expanduser()
    if resolved_dir.exists() and not resolved_dir.is_dir():
        raise CliError(f"target path is a file, not a directory: {resolved_dir}")
    if resolved_dir.is_symlink() and not resolved_dir.is_dir():
        raise CliError(f"target path is not a directory: {resolved_dir}")

    bundled: str = front_agent_skill_text()
    skill_dir: Path = resolved_dir / FRONT_AGENT_SKILL_NAME
    skill_file: Path = skill_dir / SKILL_FILE
    exists: bool = skill_dir.is_symlink() or skill_dir.exists()

    if exists:
        is_symlink: bool = skill_dir.is_symlink()
        existing_text: str | None = _read_existing_skill(skill_dir, skill_file)
        extra_entries: list[str] = [] if is_symlink else _extra_entries(skill_dir)
        if not is_symlink and existing_text == bundled and not extra_entries:
            stream.write(f"front-agent skill at {skill_file} is already up to date.\n")
            _write_triage_reminder(stream)
            return 0

        if is_symlink:
            stream.write(f"Existing target {skill_dir} is a symlink (-> {skill_dir.readlink()}).\n")
        diff_text: str = _unified_diff(existing_text or "", bundled, str(skill_file))
        if diff_text:
            stream.write(diff_text)
            if not diff_text.endswith("\n"):
                stream.write("\n")
        if extra_entries:
            stream.write(
                f"Extra files in {skill_dir} that will be removed: {', '.join(extra_entries)}\n"
            )

        if not force:
            is_tty: bool = interactive if interactive is not None else sys.stdin.isatty()
            if not is_tty:
                raise CliError(
                    f"{skill_dir} already exists and differs; re-run with --force to overwrite in"
                    " non-interactive mode"
                )
            answer: str = prompt(f"Overwrite {skill_dir}? [y/N]: ").strip().lower()
            if answer not in ("y", "yes"):
                stream.write("Aborted.\n")
                return 1

        _replace_skill(resolved_dir, skill_dir, bundled)
    else:
        resolved_dir.mkdir(parents=True, exist_ok=True)
        _stage_new_skill_dir(resolved_dir, skill_dir, bundled)

    stream.write(f"Installed front-agent skill to {skill_file}\n")
    _write_triage_reminder(stream)
    return 0


def _read_existing_skill(skill_dir: Path, skill_file: Path) -> str | None:
    if skill_dir.is_dir() and skill_file.is_file():
        try:
            return skill_file.read_text(encoding="utf-8")
        except OSError:
            return None
    return None


def _unified_diff(existing: str, bundled: str, label: str) -> str:
    return "".join(
        difflib.unified_diff(
            existing.splitlines(keepends=True),
            bundled.splitlines(keepends=True),
            fromfile=f"{label} (installed)",
            tofile=f"{label} (bundled)",
        )
    )


def _extra_entries(skill_dir: Path) -> list[str]:
    if not skill_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in skill_dir.iterdir()
        if entry.name != SKILL_FILE and not entry.name.startswith(".")
    )


def _stage_new_skill_dir(parent_dir: Path, skill_dir: Path, content: str) -> None:
    staging = Path(tempfile.mkdtemp(prefix=f".{skill_dir.name}.tmp-", dir=parent_dir))
    try:
        (staging / SKILL_FILE).write_text(content, encoding="utf-8")
        staging.rename(skill_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _replace_skill(parent_dir: Path, skill_dir: Path, content: str) -> None:
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        skill_dir.unlink()
        _stage_new_skill_dir(parent_dir, skill_dir, content)
        return
    staging = Path(tempfile.mkdtemp(prefix=f".{skill_dir.name}.tmp-", dir=parent_dir))
    backup = Path(tempfile.mkdtemp(prefix=f".{skill_dir.name}.bak-", dir=parent_dir))
    backup.rmdir()
    try:
        (staging / SKILL_FILE).write_text(content, encoding="utf-8")
        skill_dir.rename(backup)
        try:
            staging.rename(skill_dir)
        except BaseException:
            backup.rename(skill_dir)
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)


def _write_triage_reminder(out: TextIO) -> None:
    fa_home: Path = default_front_agent_home()
    out.write(
        "Optional personal triage files (not overwritten): "
        f"{fa_home / 'project-triage.md'} and {fa_home / 'nit-triage.md'}\n"
    )
