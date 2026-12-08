import logging
import os
import shutil
from pathlib import Path

import pytest

from taskmill_client.core.service.harness.agent_runspace_cleanup import (
    CleanupOutcome,
    cleanup_agent_runspace,
    is_safe_username,
)
from taskmill_client.pkg.daemon_lock import DaemonLock


def test_cleanup_agent_runspace_should_remove_directory_and_preserve_siblings_and_keys(
    tmp_path: Path,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir(parents=True)
    key_file = keys_dir / "old-dev.pem"
    key_file.write_text("fake-key")

    old_dir = sandbox_root / "old-dev"
    (old_dir / "_repos" / "org--repo.git").mkdir(parents=True)
    (old_dir / "_repos" / "org--repo.git" / "HEAD").write_text("ref: refs/heads/main\n")
    (old_dir / ".agents" / "skills").mkdir(parents=True)
    (old_dir / ".claude").mkdir(parents=True)
    (old_dir / ".claude" / "skills").symlink_to(Path("..") / ".agents" / "skills")
    (old_dir / "AGENTS.md").write_text("# rules")

    live_dir = sandbox_root / "live-dev"
    live_dir.mkdir(parents=True)
    (live_dir / "AGENTS.md").write_text("# live")

    # Execute
    outcome = cleanup_agent_runspace(sandbox_root, "old-dev")

    # Assert
    assert outcome is CleanupOutcome.REMOVED
    assert not old_dir.exists()
    assert live_dir.is_dir()
    assert (live_dir / "AGENTS.md").is_file()
    assert key_file.is_file()


def test_cleanup_agent_runspace_should_be_idempotent_when_missing_or_vanished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    old_dir = sandbox_root / "old-dev"
    old_dir.mkdir()

    # Execute & Assert: first removes, second is silent no-op without recreating dir or lock.
    assert cleanup_agent_runspace(sandbox_root, "old-dev") is CleanupOutcome.REMOVED
    assert not old_dir.exists()

    with caplog.at_level(logging.INFO):
        caplog.clear()
        missing_outcome = cleanup_agent_runspace(sandbox_root, "old-dev")
        no_root_outcome = cleanup_agent_runspace(tmp_path / "nonexistent-root", "old-dev")

    assert missing_outcome is CleanupOutcome.ABSENT
    assert no_root_outcome is CleanupOutcome.ABSENT
    assert not old_dir.exists()
    assert not (old_dir / ".daemon.lock").exists()
    assert caplog.records == []

    # Simulate target disappearing concurrently right before os.open.
    vanished = sandbox_root / "vanished-dev"
    vanished.mkdir()
    real_open = os.open

    def _vanishing_open(path: os.PathLike[str] | str, flags: int, mode: int = 0o777) -> int:
        if Path(path) == vanished / ".daemon.lock":
            vanished.rmdir()
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", _vanishing_open)

    with caplog.at_level(logging.WARNING):
        caplog.clear()
        vanished_outcome = cleanup_agent_runspace(sandbox_root, "vanished-dev")

    assert vanished_outcome is CleanupOutcome.ABSENT
    assert not vanished.exists()
    assert not (vanished / ".daemon.lock").exists()
    assert caplog.records == []


def test_cleanup_agent_runspace_should_skip_when_daemon_lock_held_and_remove_after_release(
    tmp_path: Path,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    ext_dir = sandbox_root / "ext-dev"
    ext_dir.mkdir(parents=True)
    (ext_dir / "work.txt").write_text("in-flight")
    lock = DaemonLock(ext_dir / ".daemon.lock")

    # Execute & Assert: guarded by exclusive OS flock on .daemon.lock.
    lock.acquire()
    try:
        locked_outcome = cleanup_agent_runspace(sandbox_root, "ext-dev")
        assert locked_outcome is CleanupOutcome.SKIPPED_LOCKED
        assert ext_dir.is_dir()
        assert (ext_dir / "work.txt").is_file()
    finally:
        lock.release()

    released_outcome = cleanup_agent_runspace(sandbox_root, "ext-dev")
    assert released_outcome is CleanupOutcome.REMOVED
    assert not ext_dir.exists()


@pytest.mark.parametrize("unsafe_name", ["", ".", "..", "../outside", "sub/dir", "sub\\dir"])
def test_cleanup_agent_runspace_should_reject_unsafe_usernames(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    unsafe_name: str,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe")

    # Execute
    with caplog.at_level(logging.WARNING):
        outcome = cleanup_agent_runspace(sandbox_root, unsafe_name)

    # Assert
    assert is_safe_username(unsafe_name) is False
    assert is_safe_username("valid-dev") is True
    assert outcome is CleanupOutcome.REFUSED
    assert sandbox_root.is_dir()
    assert (outside / "keep.txt").is_file()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_cleanup_agent_runspace_should_reject_symlink_target_and_symlink_lock(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("do-not-delete")
    (sandbox_root / "link-dev").symlink_to(outside_dir)
    dangling_link = sandbox_root / "dangling-dev"
    dangling_link.symlink_to(tmp_path / "does-not-exist")

    outside_file = tmp_path / "outside-lock"
    outside_file.write_text("lock-target")
    sym_lock_dir = sandbox_root / "sym-lock-dev"
    sym_lock_dir.mkdir()
    (sym_lock_dir / ".daemon.lock").symlink_to(outside_file)

    # Execute
    with caplog.at_level(logging.WARNING):
        link_outcome = cleanup_agent_runspace(sandbox_root, "link-dev")
        dangling_outcome = cleanup_agent_runspace(sandbox_root, "dangling-dev")
        lock_outcome = cleanup_agent_runspace(sandbox_root, "sym-lock-dev")

    # Assert
    assert link_outcome is CleanupOutcome.REFUSED
    assert dangling_outcome is CleanupOutcome.REFUSED
    assert lock_outcome is CleanupOutcome.REFUSED
    assert (outside_dir / "secret.txt").is_file()
    assert dangling_link.is_symlink()
    assert sym_lock_dir.is_dir()
    assert outside_file.is_file()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3


def test_cleanup_agent_runspace_should_log_warning_without_raising_on_rmtree_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    broken_dir = sandbox_root / "broken-dev"
    broken_dir.mkdir(parents=True)

    def _fail_rmtree(_path: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(shutil, "rmtree", _fail_rmtree)

    # Execute
    with caplog.at_level(logging.WARNING):
        outcome = cleanup_agent_runspace(sandbox_root, "broken-dev")

    # Assert
    assert outcome is CleanupOutcome.FAILED
    assert broken_dir.is_dir()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_cleanup_agent_runspace_should_return_refused_failed_or_absent_for_edge_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("file")
    sandbox_root = tmp_path / "sandbox"
    open_err_dir = sandbox_root / "open-err-dev"
    open_err_dir.mkdir(parents=True)
    vanished_rmtree_dir = sandbox_root / "vanished-rmtree-dev"
    vanished_rmtree_dir.mkdir(parents=True)

    real_open = os.open

    def _failing_open(path: os.PathLike[str] | str, flags: int, mode: int = 0o777) -> int:
        if Path(path) == open_err_dir / ".daemon.lock":
            raise OSError("cannot open lock")
        return real_open(path, flags, mode)

    real_rmtree = shutil.rmtree

    def _vanishing_rmtree(path: object) -> None:
        if Path(str(path)) == vanished_rmtree_dir:
            raise FileNotFoundError("already gone")
        real_rmtree(str(path))

    monkeypatch.setattr(os, "open", _failing_open)
    monkeypatch.setattr(shutil, "rmtree", _vanishing_rmtree)

    # Execute & Assert
    assert cleanup_agent_runspace(not_a_dir, "any-dev") is CleanupOutcome.REFUSED
    assert cleanup_agent_runspace(sandbox_root, "open-err-dev") is CleanupOutcome.FAILED
    assert cleanup_agent_runspace(sandbox_root, "vanished-rmtree-dev") is CleanupOutcome.ABSENT
