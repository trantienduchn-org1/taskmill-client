import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from taskmill_client.app.client.client_pidfile import ClientPidfile

START_TIMEOUT_SECONDS: float = 30
GRACEFUL_STOP_TIMEOUT_SECONDS: float = 1800
FORCEFUL_STOP_TIMEOUT_SECONDS: float = 30
POLL_INTERVAL_SECONDS: float = 0.1


class StopMode(StrEnum):
    """How `taskmill down` asks the running client to exit."""

    GRACEFULLY = "gracefully"
    FORCEFULLY = "forcefully"

    @property
    def default_timeout_seconds(self) -> float:
        return (
            GRACEFUL_STOP_TIMEOUT_SECONDS
            if self is StopMode.GRACEFULLY
            else FORCEFUL_STOP_TIMEOUT_SECONDS
        )

    @property
    def stop_signal(self) -> signal.Signals:
        return signal.SIGUSR1 if self is StopMode.GRACEFULLY else signal.SIGTERM

    def resolve_timeout(self, timeout_seconds: float | None) -> float:
        return self.default_timeout_seconds if timeout_seconds is None else timeout_seconds


CRASH_LOG_TAIL_LINES: int = 20
CRASH_LOG_NAME: str = "client.crash.log"
# The only variables the detached client inherits: what it needs to find tools and credentials.
CHILD_ENV_NAMES: tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TMPDIR",
    "SSH_AUTH_SOCK",
    "PATH",
    "TASKMILL_HOME",
)
TOOL_BINARIES: tuple[str, ...] = ("uv", "gh", "docker")


class ClientCommandError(Exception):
    """A `client start` or `client stop` that failed; its message is for the terminal."""


def missing_binaries(names: Iterable[str], path: str | None) -> list[str]:
    return sorted({name for name in names if shutil.which(name, path=path) is None})


def child_environment(caller_env: Mapping[str, str]) -> dict[str, str]:
    return {name: caller_env[name] for name in CHILD_ENV_NAMES if name in caller_env}


def stop_running_client(
    pidfile: ClientPidfile,
    timeout_seconds: float | None = None,
    mode: StopMode = StopMode.GRACEFULLY,
) -> None:
    """Signal the client holding the lock and wait for it to let go; never SIGKILL."""
    pid: int | None = pidfile.holder_pid()
    if pid is None:
        raise ClientCommandError("the client holds the lock but its pidfile has no pid yet")
    effective_timeout: float = mode.resolve_timeout(timeout_seconds)
    sig: signal.Signals = mode.stop_signal
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        if not pidfile.is_held():
            return
        raise
    if not _wait_until(lambda: not pidfile.is_held(), effective_timeout):
        if mode is StopMode.GRACEFULLY:
            raise ClientCommandError(
                f"client (pid {pid}) did not finish draining within {effective_timeout:g} s "
                f"after {sig.name}; it is still draining and will exit once in-flight turns "
                "finish, or run `taskmill down --mode forcefully` to cancel immediately"
            )
        raise ClientCommandError(
            f"client (pid {pid}) did not stop within {effective_timeout:g} s after {sig.name}; "
            "kill it by hand if it is hung"
        )


def _wait_until(condition: Callable[[], bool], timeout_seconds: float) -> bool:
    deadline: float = time.monotonic() + timeout_seconds
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)
    return True


@dataclass
class ClientLauncher:
    """Starts `<executable> <run_args>` detached and waits until it holds the pidfile lock."""

    pidfile: ClientPidfile
    sandbox_root: Path
    executable: Path
    timeout_seconds: float = START_TIMEOUT_SECONDS

    def launch(self, run_args: list[str]) -> int:
        """Return the pid of the running client; raise `ClientCommandError` when it crashed or
        did not come up in time (a slow one is left running)."""
        child: subprocess.Popen[bytes] = self._spawn(run_args)
        if not _wait_until(lambda: self._is_up(child), self.timeout_seconds):
            raise ClientCommandError(
                f"client (pid {child.pid}) is not running yet after {self.timeout_seconds:g} s; "
                "it was left running, look at its log"
            )
        if child.poll() is not None:
            raise ClientCommandError(self._crash_report(child.returncode))
        return child.pid

    def _spawn(self, run_args: list[str]) -> "subprocess.Popen[bytes]":
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        with (self.sandbox_root / CRASH_LOG_NAME).open("w") as crash_log:
            return subprocess.Popen(
                [str(self.executable), *run_args],
                env=child_environment(os.environ),
                stdin=subprocess.DEVNULL,
                stdout=crash_log,
                stderr=crash_log,
                start_new_session=True,
            )

    def _is_up(self, child: "subprocess.Popen[bytes]") -> bool:
        exited: bool = child.poll() is not None
        return exited or (self.pidfile.is_held() and self.pidfile.holder_pid() == child.pid)

    def _crash_report(self, exit_code: int) -> str:
        lines: list[str] = (self.sandbox_root / CRASH_LOG_NAME).read_text().splitlines()
        tail: str = "\n".join(lines[-CRASH_LOG_TAIL_LINES:])
        return f"client exited with code {exit_code} while starting:\n{tail}"
