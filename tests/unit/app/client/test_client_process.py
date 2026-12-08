import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from taskmill_client.app.client.client_pidfile import ClientPidfile
from taskmill_client.app.client.client_process import (
    ClientCommandError,
    ClientLauncher,
    StopMode,
    child_environment,
    missing_binaries,
    stop_running_client,
)

HOLDER_SCRIPT: str = """
import signal, sys, time
from pathlib import Path
from taskmill_client.app.client.client_pidfile import ClientPidfile

ClientPidfile(Path(sys.argv[1])).lock()
mode = sys.argv[2]
if mode == "ignore-sigterm":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
elif mode == "ignore-sigusr1":
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
elif mode == "obey-sigusr1":
    signal.signal(signal.SIGUSR1, lambda _signum, _frame: sys.exit(0))
print("locked", flush=True)
time.sleep(60)
"""


@pytest.fixture
def pidfile(tmp_path: Path) -> ClientPidfile:
    return ClientPidfile(tmp_path / ".client.pid")


@pytest.fixture
def started_children() -> Iterator[list[subprocess.Popen[str]]]:
    children: list[subprocess.Popen[str]] = []
    yield children
    for child in children:
        child.kill()
        child.wait()


def start_lock_holder(
    pidfile_path: Path, children: list[subprocess.Popen[str]], mode: str = "obey-sigterm"
) -> subprocess.Popen[str]:
    child: subprocess.Popen[str] = subprocess.Popen(
        [sys.executable, "-c", HOLDER_SCRIPT, str(pidfile_path), mode],
        stdout=subprocess.PIPE,
        text=True,
    )
    children.append(child)
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "locked"
    return child


def write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{textwrap.dedent(body)}")
    path.chmod(0o755)
    return path


def test_stop_gracefully_should_send_sigusr1_and_wait_for_exit(
    pidfile: ClientPidfile, tmp_path: Path, started_children: list[subprocess.Popen[str]]
) -> None:
    # Setup
    holder: subprocess.Popen[str] = start_lock_holder(
        tmp_path / ".client.pid", started_children, "obey-sigusr1"
    )

    # Execute
    stop_running_client(pidfile, timeout_seconds=10, mode=StopMode.GRACEFULLY)

    # Assert
    assert holder.wait(timeout=5) == 0
    assert pidfile.is_held() is False


def test_stop_gracefully_should_fail_closed_with_guidance_on_timeout(
    pidfile: ClientPidfile, tmp_path: Path, started_children: list[subprocess.Popen[str]]
) -> None:
    # Setup
    holder: subprocess.Popen[str] = start_lock_holder(
        tmp_path / ".client.pid", started_children, "ignore-sigusr1"
    )

    # Execute
    with pytest.raises(ClientCommandError) as raised:
        stop_running_client(pidfile, timeout_seconds=0.3)

    # Assert
    message: str = str(raised.value)
    assert f"pid {holder.pid}" in message
    assert "SIGUSR1" in message
    assert "still draining" in message
    assert "taskmill down --mode forcefully" in message
    assert holder.poll() is None


def test_stop_forcefully_should_end_the_holder_with_sigterm(
    pidfile: ClientPidfile, tmp_path: Path, started_children: list[subprocess.Popen[str]]
) -> None:
    # Setup
    holder: subprocess.Popen[str] = start_lock_holder(tmp_path / ".client.pid", started_children)

    # Execute
    stop_running_client(pidfile, timeout_seconds=10, mode=StopMode.FORCEFULLY)

    # Assert
    assert holder.wait(timeout=5) == -signal.SIGTERM
    assert pidfile.is_held() is False


def test_stop_forcefully_should_time_out_without_killing_a_holder_that_ignores_sigterm(
    pidfile: ClientPidfile, tmp_path: Path, started_children: list[subprocess.Popen[str]]
) -> None:
    # Setup
    holder: subprocess.Popen[str] = start_lock_holder(
        tmp_path / ".client.pid", started_children, "ignore-sigterm"
    )

    # Execute
    with pytest.raises(ClientCommandError, match=f"pid {holder.pid}.*SIGTERM"):
        stop_running_client(pidfile, timeout_seconds=0.5, mode=StopMode.FORCEFULLY)

    # Assert
    assert holder.poll() is None


def test_launch_should_return_the_pid_once_the_child_holds_the_lock(
    pidfile: ClientPidfile, tmp_path: Path
) -> None:
    # Setup
    executable: Path = write_executable(
        tmp_path / "fake-taskmill",
        f"""
        import sys, time
        from pathlib import Path
        from taskmill_client.app.client.client_pidfile import ClientPidfile
        ClientPidfile(Path({str(tmp_path / ".client.pid")!r})).lock()
        time.sleep(60)
        """,
    )
    launcher: ClientLauncher = ClientLauncher(pidfile, tmp_path, executable, timeout_seconds=10)

    # Execute
    pid: int = launcher.launch(["client", "run"])

    # Assert
    try:
        assert pidfile.holder_pid() == pid
    finally:
        os.kill(pid, signal.SIGKILL)


def test_launch_should_report_the_crash_log_tail_when_the_child_exits(
    pidfile: ClientPidfile, tmp_path: Path
) -> None:
    # Setup
    executable: Path = write_executable(
        tmp_path / "fake-taskmill",
        """
        import sys
        print("boom: no manager token", file=sys.stderr)
        sys.exit(3)
        """,
    )
    launcher: ClientLauncher = ClientLauncher(pidfile, tmp_path, executable, timeout_seconds=10)

    # Execute
    with pytest.raises(ClientCommandError) as raised:
        launcher.launch(["client", "run"])

    # Assert
    assert "code 3" in str(raised.value)
    assert "boom: no manager token" in str(raised.value)


def test_launch_should_leave_a_slow_child_running_when_it_times_out(
    pidfile: ClientPidfile, tmp_path: Path
) -> None:
    # Setup
    executable: Path = write_executable(tmp_path / "fake-taskmill", "import time\ntime.sleep(60)\n")
    launcher: ClientLauncher = ClientLauncher(pidfile, tmp_path, executable, timeout_seconds=0.5)

    # Execute
    with pytest.raises(ClientCommandError, match=r"pid (\d+)\) is not running yet") as raised:
        launcher.launch(["client", "run"])

    # Assert
    pid: int = int(str(raised.value).split("pid ")[1].split(")")[0])
    try:
        os.kill(pid, 0)
    finally:
        os.kill(pid, signal.SIGKILL)


def test_missing_binaries_should_list_every_binary_not_on_the_path(tmp_path: Path) -> None:
    # Setup
    present: Path = tmp_path / "claude"
    present.write_text("")
    present.chmod(0o755)

    # Execute
    missing: list[str] = missing_binaries(["claude", "codex", "agy", "codex"], str(tmp_path))

    # Assert
    assert missing == ["agy", "codex"]


def test_child_environment_should_keep_only_the_listed_names_that_are_set() -> None:
    # Setup
    caller_env: dict[str, str] = {"HOME": "/h", "PATH": "/bin", "SECRET_TOKEN": "x", "LANG": "C"}

    # Execute
    env: dict[str, str] = child_environment(caller_env)

    # Assert
    assert env == {"HOME": "/h", "PATH": "/bin", "LANG": "C"}


def test_child_environment_should_pass_the_taskmill_home_override_on() -> None:
    # Setup
    caller_env: dict[str, str] = {"TASKMILL_HOME": "/qa/home", "TASKMILL_TOKEN": "x"}

    # Execute
    env: dict[str, str] = child_environment(caller_env)

    # Assert
    assert env == {"TASKMILL_HOME": "/qa/home"}
