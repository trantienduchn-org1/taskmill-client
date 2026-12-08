from pathlib import Path

import pytest

from taskmill_client.pkg.skills import SkillFolder, exclude_from_git, is_safe_skill_name


def test_skill_folder_available_and_missing(tmp_path: Path) -> None:
    (tmp_path / "zeta").mkdir()
    (tmp_path / "zeta" / "SKILL.md").write_text("# zeta")
    (tmp_path / "alpha").mkdir()
    (tmp_path / "alpha" / "SKILL.md").write_text("# alpha")
    (tmp_path / "not-a-skill").mkdir()

    folder = SkillFolder(tmp_path)
    assert folder.available() == ["alpha", "zeta"]
    assert folder.missing(["zeta", "missing-one", "alpha", "not-a-skill"]) == [
        "missing-one",
        "not-a-skill",
    ]


def test_skill_folder_none_root_reports_all_missing() -> None:
    folder = SkillFolder(None)
    assert folder.available() == []
    assert folder.missing(["a", "b"]) == ["a", "b"]


def test_skill_folder_available_should_omit_unsafe_names(tmp_path: Path) -> None:
    # Setup
    (tmp_path / "alpha").mkdir()
    (tmp_path / "alpha" / "SKILL.md").write_text("# alpha")
    unsafe_dir = tmp_path / "bad\\dir"
    unsafe_dir.mkdir()
    (unsafe_dir / "SKILL.md").write_text("# unsafe")

    # Execute
    available = SkillFolder(tmp_path).available()

    # Assert
    assert available == ["alpha"]


def test_skill_folder_link_into_creates_repoints_and_prunes_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    for name in ("a", "b"):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(f"# {name}")

    target_dir = tmp_path / "workspace" / ".skills"
    target_dir.mkdir(parents=True)
    (target_dir / "stale").symlink_to(tmp_path / "elsewhere")
    (target_dir / "a").symlink_to(tmp_path / "wrong")
    (target_dir / "keep-file.txt").write_text("do not delete")

    SkillFolder(root).link_into(target_dir, ["a", "b"])

    assert not (target_dir / "stale").exists()
    assert (target_dir / "a").readlink() == root / "a"
    assert (target_dir / "b").readlink() == root / "b"
    assert (target_dir / "keep-file.txt").read_text() == "do not delete"


def test_exclude_from_git_appends_once_when_git_dir_exists(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    exclude_from_git(tmp_path, ".skills/")
    exclude_from_git(tmp_path, ".skills/")
    exclude_file = tmp_path / ".git" / "info" / "exclude"
    assert exclude_file.read_text().splitlines() == [".skills/"]


def test_exclude_from_git_should_write_to_commondir_when_worktree_uses_relative_paths(
    tmp_path: Path,
) -> None:
    # Setup
    common_dir = tmp_path / "repo.git"
    git_dir = common_dir / "worktrees" / "wt1"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../repo.git/worktrees/wt1\n")

    # Execute
    exclude_from_git(worktree, ".agents/skills/")
    exclude_from_git(worktree, ".agents/skills/")

    # Assert
    exclude_file = common_dir / "info" / "exclude"
    assert exclude_file.read_text().splitlines() == [".agents/skills/"]


def test_exclude_from_git_should_write_to_commondir_when_worktree_uses_absolute_paths(
    tmp_path: Path,
) -> None:
    # Setup
    common_dir = tmp_path / "repo.git"
    git_dir = common_dir / "worktrees" / "wt2"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text(f"{common_dir}\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")

    # Execute
    exclude_from_git(worktree, ".agents/mcp_config.json")
    exclude_from_git(worktree, ".agents/mcp_config.json")

    # Assert
    exclude_file = common_dir / "info" / "exclude"
    assert exclude_file.read_text().splitlines() == [".agents/mcp_config.json"]


def test_exclude_from_git_should_write_to_gitdir_when_commondir_is_absent(tmp_path: Path) -> None:
    # Setup
    git_dir = tmp_path / "submodule-git"
    git_dir.mkdir()
    worktree = tmp_path / "submodule"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")

    # Execute
    exclude_from_git(worktree, ".agents/skills/")

    # Assert
    assert (git_dir / "info" / "exclude").read_text().splitlines() == [".agents/skills/"]


def test_exclude_from_git_should_noop_when_not_a_git_repo_or_malformed(tmp_path: Path) -> None:
    # Setup
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()

    malformed_dir = tmp_path / "malformed"
    malformed_dir.mkdir()

    # Execute & Assert
    exclude_from_git(plain_dir, ".agents/skills/")
    assert not (plain_dir / ".git").exists()

    for content in ("", "not-a-gitdir\n", "gitdir:   \n", "gitdir: /does/not/exist/anywhere\n"):
        (malformed_dir / ".git").write_text(content)
        exclude_from_git(malformed_dir, ".agents/skills/")

    (malformed_dir / ".git").write_bytes(b"\xff\xfe\xfd")
    exclude_from_git(malformed_dir, ".agents/skills/")


@pytest.mark.parametrize("name", ["python", "squad-lead", "principle_code_clean"])
def test_is_safe_skill_name_should_return_true_for_valid_names(name: str) -> None:
    # Execute & Assert
    assert is_safe_skill_name(name) is True


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "../outside", "/tmp/evil", "a/b", "a\\b", "bad\x00skill"],
)
def test_is_safe_skill_name_should_return_false_for_unsafe_names(name: str) -> None:
    # Execute & Assert
    assert is_safe_skill_name(name) is False


def test_skill_folder_missing_should_reject_unsafe_names_before_accessing_disk(
    tmp_path: Path,
) -> None:
    # Setup
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# outside")
    bad_names = ["", ".", "..", "../outside", str(outside), "a/b", "a\\b", "good\x00bad"]

    # Execute & Assert
    for folder in (SkillFolder(skills_root), SkillFolder(None)):
        for bad in bad_names:
            with pytest.raises(ValueError):
                folder.missing([bad])


@pytest.mark.parametrize(
    "bad",
    ["", ".", "..", "../outside", "/tmp/evil", "a/b", "a\\b", "bad\x00name"],
)
def test_skill_folder_link_into_should_reject_unsafe_names_without_modifying_dir(
    tmp_path: Path, bad: str
) -> None:
    # Setup
    skills_root = tmp_path / "skills"
    (skills_root / "alpha").mkdir(parents=True)
    (skills_root / "alpha" / "SKILL.md").write_text("# alpha")
    skills_dir = tmp_path / "workspace" / ".skills"
    skills_dir.mkdir(parents=True)
    alpha_link = skills_dir / "alpha"
    alpha_link.symlink_to(skills_root / "alpha")
    stale_link = skills_dir / "stale"
    stale_link.symlink_to(tmp_path / "elsewhere")

    # Execute & Assert
    with pytest.raises(ValueError):
        SkillFolder(skills_root).link_into(skills_dir, ["alpha", bad])

    assert sorted(entry.name for entry in skills_dir.iterdir()) == ["alpha", "stale"]
    assert alpha_link.is_symlink()
    assert alpha_link.readlink() == skills_root / "alpha"
    assert stale_link.is_symlink()
    assert stale_link.readlink() == tmp_path / "elsewhere"
