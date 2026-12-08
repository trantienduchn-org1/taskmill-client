import fcntl
import os
from pathlib import Path


class DaemonLockError(Exception):
    """Raised when the daemon lock cannot be acquired because another process holds it."""


class DaemonLock:
    """Non-blocking exclusive OS file lock using fcntl.flock on Unix.

    Prevents two local runner daemons from running for the same agent concurrently
    (ADR 0014-2 & ADR 0016 §1 / §2).
    """

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._fd: int | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Acquire the exclusive lock non-blockingly; raises DaemonLockError if already held."""
        if self._fd is not None:
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as e:
            os.close(fd)
            raise DaemonLockError(
                f"agent daemon lock already held at {self._lock_path} by another process"
            ) from e
        self._fd = fd

    def release(self) -> None:
        """Release the exclusive lock if currently held."""
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __enter__(self) -> "DaemonLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()
