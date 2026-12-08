import logging
import subprocess
from pathlib import Path

import pytest

from taskmill_client.core.domain.ticket import is_safe_ticket_key
from taskmill_client.core.service.harness.ticket_workspace_cleanup import cleanup_ticket_workspace


def test_cleanup_ticket_workspace_removes_worktree_and_ticket_dir(tmp_path: Path) -> None:
    sandbox = tmp_path / "dev-1"
    repo = sandbox / "_repos" / "org--app.git"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", str(repo)], check=True, capture_output=True)

    # Create an initial commit via a temporary clone so worktree add works.
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(repo), str(seed)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "config", "user.email", "bot@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(seed), "config", "user.name", "bot"],
        check=True,
        capture_output=True,
    )
    (seed / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed), "push", "origin", "HEAD:main"], check=True, capture_output=True
    )

    ticket_dir = sandbox / "TM-42"
    worktree = ticket_dir / "worktree"
    ticket_dir.mkdir(parents=True)
    (ticket_dir / "notes.md").write_text("scratch")
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", str(worktree), "main"],
        check=True,
        capture_output=True,
    )
    assert worktree.is_dir()

    cleanup_ticket_workspace(tmp_path, "TM-42")
    assert not ticket_dir.exists()
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "TM-42" not in listed


def test_cleanup_ticket_workspace_skips_busy_sandbox(tmp_path: Path) -> None:
    busy_sandbox = tmp_path / "dev-1"
    idle_sandbox = tmp_path / "dev-2"
    (busy_sandbox / "TM-9").mkdir(parents=True)
    (idle_sandbox / "TM-9").mkdir(parents=True)

    cleanup_ticket_workspace(tmp_path, "TM-9", busy_sandboxes={busy_sandbox})

    assert (busy_sandbox / "TM-9").exists()
    assert not (idle_sandbox / "TM-9").exists()


def test_is_safe_ticket_key_should_accept_valid_and_reject_unsafe_keys() -> None:
    # Setup
    valid_keys = ["TH-42", "TM-1", "A-123"]
    unsafe_keys = ["", ".", "..", "../outside", "/tmp/other", "a/b", "a\\b", "TH-1\x00x"]

    # Execute & Assert
    assert all(is_safe_ticket_key(key) for key in valid_keys)
    assert all(not is_safe_ticket_key(key) for key in unsafe_keys)


def test_cleanup_ticket_workspace_should_reject_unsafe_ticket_keys(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandboxes"
    nested = sandbox_root / "dev-1" / "a" / "b"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("keep")
    unsafe_keys = [
        "",
        ".",
        "..",
        "../outside",
        "../../outside",
        str(outside),
        "a/b",
        "a\\b",
        "TH-1\x00x",
    ]

    # Execute
    with caplog.at_level(logging.WARNING):
        for key in unsafe_keys:
            cleanup_ticket_workspace(sandbox_root, key)

    # Assert
    assert sentinel.exists()
    assert nested.exists()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(unsafe_keys)
    for key in unsafe_keys:
        assert repr(key) in caplog.text


def test_cleanup_ticket_workspace_should_refuse_symlinked_ticket_dir(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandboxes"
    user_dir = sandbox_root / "dev-1"
    user_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep")
    (user_dir / "TH-99").symlink_to(outside, target_is_directory=True)

    # Execute
    with caplog.at_level(logging.WARNING):
        cleanup_ticket_workspace(sandbox_root, "TH-99")

    # Assert
    assert outside.exists()
    assert keep.exists()
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert "target is a symlink" in caplog.text


def test_cleanup_ticket_workspace_should_skip_symlinked_user_dir(tmp_path: Path) -> None:
    # Setup
    sandbox_root = tmp_path / "sandboxes"
    sandbox_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_ticket = outside / "TH-99"
    outside_ticket.mkdir(parents=True)
    keep = outside_ticket / "keep.txt"
    keep.write_text("keep")
    (sandbox_root / "dev-symlink").symlink_to(outside, target_is_directory=True)

    # Execute
    cleanup_ticket_workspace(sandbox_root, "TH-99")

    # Assert
    assert outside_ticket.exists()
    assert keep.exists()
