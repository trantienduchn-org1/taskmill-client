import fcntl
import os
from pathlib import Path

PIDFILE_NAME: str = ".client.pid"


class AlreadyRunningError(Exception):
    """Another process holds the client's pidfile lock."""

    def __init__(self, pid: int | None) -> None:
        super().__init__(f"already running (pid {'unknown' if pid is None else pid})")


class ClientPidfile:
    """The file `taskmill client run` locks for as long as it lives. A client is running when a
    process holds the flock, not when the file exists: the OS drops the lock when the process
    dies, so the file is never deleted and never goes stale."""

    def __init__(self, path: Path) -> None:
        self._path: Path = path
        self._fd: int | None = None

    def lock(self) -> None:
        """Take the lock for this process and write its pid into the file; it is held until the
        process exits. Raises `AlreadyRunningError` when another process holds it."""
        fd: int = self._open()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(fd)
            raise AlreadyRunningError(self.holder_pid()) from error
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd

    def is_held(self) -> bool:
        """Whether some process holds the lock. A shared probe lock never blocks another probe."""
        fd: int = self._open()
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def holder_pid(self) -> int | None:
        try:
            return int(self._path.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def _open(self) -> int:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
