import fcntl
import logging
import os
import shutil
from contextlib import suppress
from enum import StrEnum
from pathlib import Path

from taskmill_client.core.domain.actor import is_safe_username as is_safe_username

logger = logging.getLogger(__name__)

LOCK_FILENAME: str = ".daemon.lock"


class CleanupOutcome(StrEnum):
    REMOVED = "removed"
    ABSENT = "absent"
    REFUSED = "refused"
    SKIPPED_LOCKED = "skipped_locked"
    FAILED = "failed"


def cleanup_agent_runspace(sandbox_root: Path, username: str) -> CleanupOutcome:
    """Best-effort removal of `<sandbox_root>/<username>/` for a deleted agent.

    Acquires the same non-blocking exclusive flock on `.daemon.lock` as `DaemonLock`
    without creating parent directories, so another process running a turn is never
    disrupted and a concurrently deleted runspace is never recreated.
    """
    if not is_safe_username(username):
        logger.warning("Refusing runspace cleanup for unsafe username: %r", username)
        return CleanupOutcome.REFUSED
    if not sandbox_root.exists():
        return CleanupOutcome.ABSENT
    if not sandbox_root.is_dir():
        logger.warning(
            "Refusing runspace cleanup: sandbox_root is not a directory: %s", sandbox_root
        )
        return CleanupOutcome.REFUSED

    target: Path = sandbox_root / username
    if target.is_symlink():
        logger.warning("Refusing runspace cleanup: target is a symlink: %s", target)
        return CleanupOutcome.REFUSED
    if not target.exists():
        return CleanupOutcome.ABSENT

    resolved_root: Path = sandbox_root.resolve()
    resolved_target: Path = target.resolve()
    if (
        resolved_target == resolved_root
        or not resolved_target.is_relative_to(resolved_root)
        or not target.is_dir()
    ):
        logger.warning("Refusing runspace cleanup for unsafe target path: %s", target)
        return CleanupOutcome.REFUSED

    lock_path: Path = target / LOCK_FILENAME
    if lock_path.is_symlink():
        logger.warning("Refusing runspace cleanup: daemon lock is a symlink: %s", lock_path)
        return CleanupOutcome.REFUSED

    try:
        fd: int = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        return CleanupOutcome.ABSENT
    except OSError:
        logger.warning(
            "Skipping runspace cleanup for %s: could not open lock file", username, exc_info=True
        )
        return CleanupOutcome.FAILED

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            logger.info(
                "Skipping runspace cleanup for %s: daemon lock is held by another process",
                username,
            )
            return CleanupOutcome.SKIPPED_LOCKED

        try:
            shutil.rmtree(target)
        except FileNotFoundError:
            return CleanupOutcome.ABSENT
        except Exception:
            logger.warning("Best-effort runspace cleanup failed for %s", target, exc_info=True)
            return CleanupOutcome.FAILED
        logger.info("Removed deleted agent runspace %s", target)
        return CleanupOutcome.REMOVED
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)
