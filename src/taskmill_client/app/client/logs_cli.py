import logging
import logging.handlers
import os
import time
from collections import deque
from pathlib import Path
from typing import TextIO

from taskmill_client.app.client.client_process import ClientCommandError

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
# Rotated copies kept beside the live file, so five files in all.
LOG_FILE_BACKUP_COUNT = 4

DEFAULT_LOG_LINES = 100
FOLLOW_POLL_SECONDS = 0.2


def configure_logging(log_file: Path | None, *, mirror_stderr: bool = False) -> None:
    """Log to stderr, or to `log_file` (rotated) when given (optionally mirroring to stderr)."""
    formatter = logging.Formatter(LOG_FORMAT)
    handlers: list[logging.Handler] = []
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                log_file, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUP_COUNT
            )
        )
    if log_file is None or mirror_stderr:
        handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def logs_command(
    log_file: Path | None,
    out: TextIO,
    *,
    lines: int = DEFAULT_LOG_LINES,
    follow: bool = False,
    poll_interval: float = FOLLOW_POLL_SECONDS,
) -> None:
    """Print trailing lines of `log_file`, optionally streaming new lines until interrupted."""
    if log_file is None:
        raise ClientCommandError("`taskmill logs` needs `log_file` in the config")
    if not log_file.is_file():
        raise ClientCommandError(f"Log file not found: {log_file}")
    if lines < 0:
        raise ClientCommandError("--lines must be non-negative")

    with log_file.open(encoding="utf-8", errors="replace") as handle:
        tail = deque(handle, maxlen=lines)
        for line in tail:
            out.write(line)
        out.flush()
        if not follow:
            return
        _follow_handle(log_file, handle, out, poll_interval)


def _follow_handle(log_file: Path, handle: TextIO, out: TextIO, poll_interval: float) -> None:
    current_inode: int = os.fstat(handle.fileno()).st_ino
    try:
        while True:
            chunk: str = handle.readline()
            if chunk:
                out.write(chunk)
                out.flush()
                continue
            time.sleep(poll_interval)
            if _log_rotated(log_file, current_inode, handle.tell()):
                handle.close()
                handle = log_file.open(encoding="utf-8", errors="replace")
                current_inode = os.fstat(handle.fileno()).st_ino
    except KeyboardInterrupt:
        return
    finally:
        if not handle.closed:
            handle.close()


def _log_rotated(log_file: Path, current_inode: int, offset: int) -> bool:
    try:
        stat = log_file.stat()
    except OSError:
        return False
    return stat.st_ino != current_inode or stat.st_size < offset
