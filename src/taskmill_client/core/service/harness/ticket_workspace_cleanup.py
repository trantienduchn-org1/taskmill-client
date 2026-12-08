import logging
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path

from taskmill_client.core.domain.ticket import is_safe_ticket_key

logger = logging.getLogger(__name__)


def cleanup_ticket_workspace(
    sandbox_root: Path,
    ticket_key: str,
    busy_sandboxes: set[Path] | None = None,
) -> None:
    """Best-effort removal of `<sandbox_root>/<username>/<ticket_key>/` across idle sandboxes.
    Removes git worktrees under `<username>/_repos/*.git` first, then deletes the folder."""
    if not is_safe_ticket_key(ticket_key):
        logger.warning("Refusing ticket workspace cleanup for unsafe ticket_key: %r", ticket_key)
        return
    if not sandbox_root.is_dir():
        return
    busy: set[Path] = busy_sandboxes or set()
    for user_dir in sandbox_root.iterdir():
        if user_dir.is_symlink() or not user_dir.is_dir() or user_dir.name.startswith("."):
            continue
        if user_dir in busy:
            continue
        ticket_dir: Path = user_dir / ticket_key
        if ticket_dir.is_symlink():
            logger.warning("Refusing ticket workspace cleanup: target is a symlink: %s", ticket_dir)
            continue
        if not ticket_dir.is_dir():
            continue
        resolved_user_dir: Path = user_dir.resolve()
        resolved_target: Path = ticket_dir.resolve()
        if resolved_target == resolved_user_dir or not resolved_target.is_relative_to(
            resolved_user_dir
        ):
            logger.warning(
                "Refusing ticket workspace cleanup for unsafe target path: %s", ticket_dir
            )
            continue
        _remove_worktrees(user_dir / "_repos", ticket_dir / "worktree")
        try:
            shutil.rmtree(ticket_dir)
        except Exception:
            logger.warning("Best-effort cleanup failed for %s", ticket_dir, exc_info=True)


def _remove_worktrees(repos_dir: Path, worktree_dir: Path) -> None:
    if not repos_dir.is_dir():
        return
    for repo in repos_dir.iterdir():
        if not repo.is_dir():
            continue
        if worktree_dir.exists():
            with suppress(Exception):
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree_dir)],
                    check=False,
                    capture_output=True,
                    timeout=15,
                )
        with suppress(Exception):
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "prune"],
                check=False,
                capture_output=True,
                timeout=15,
            )
