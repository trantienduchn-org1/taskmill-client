from pathlib import Path

import pytest

from taskmill_client.pkg.daemon_lock import DaemonLock, DaemonLockError


def test_daemon_lock_acquire_and_release(tmp_path: Path) -> None:
    lock_file = tmp_path / ".daemon.lock"
    lock1 = DaemonLock(lock_file)
    assert not lock1.is_locked

    lock1.acquire()
    assert lock1.is_locked
    assert lock_file.exists()

    # Second lock on same file must fail with DaemonLockError
    lock2 = DaemonLock(lock_file)
    with pytest.raises(DaemonLockError, match="daemon lock already held"):
        lock2.acquire()

    # Release lock1, then lock2 can acquire
    lock1.release()
    assert not lock1.is_locked

    lock2.acquire()
    assert lock2.is_locked
    lock2.release()


def test_daemon_lock_context_manager(tmp_path: Path) -> None:
    lock_file = tmp_path / ".daemon.lock"
    with DaemonLock(lock_file) as l1:
        assert l1.is_locked
        with pytest.raises(DaemonLockError):
            with DaemonLock(lock_file):
                pass
    assert not l1.is_locked
