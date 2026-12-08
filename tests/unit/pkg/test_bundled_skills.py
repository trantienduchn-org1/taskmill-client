from pathlib import Path

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import role_skill
from taskmill_client.pkg.bundled_skills import (
    FRONT_AGENT_SKILL_NAME,
    STARTER_SKILL_NAMES,
    dir_has_real_skills,
    front_agent_skill_text,
    seed_starter_skills,
    starter_skill_text,
)


def test_bundled_starter_playbooks_have_expected_set_and_frontmatter() -> None:
    assert STARTER_SKILL_NAMES == (
        "dev",
        "qa",
        "reviewer",
        "squad-lead",
        "plan-critic",
    )
    for name in STARTER_SKILL_NAMES:
        text = starter_skill_text(name)
        assert f"name: {name}\n" in text
        assert "gh_bot_token" not in text
        assert "deploy-server.yml" not in text
        # Verify every starter playbook maps to a real worker role skill loaded in default sessions
        role = Role(name.replace("-", "_"))
        assert role_skill(role.value) == name

    fa_text = front_agent_skill_text()
    assert f"name: {FRONT_AGENT_SKILL_NAME}\n" in fa_text
    assert "taskmill-fa" in fa_text
    assert "gh_bot_token" not in fa_text
    assert "deploy-server.yml" not in fa_text


def test_seed_starter_skills_creates_directory_atomically(tmp_path: Path) -> None:
    target = tmp_path / "skills"

    seeded = seed_starter_skills(target)

    assert seeded is True
    for name in STARTER_SKILL_NAMES:
        assert (target / name / "SKILL.md").read_text(encoding="utf-8") == starter_skill_text(name)
    # No leftover temp dirs in parent
    assert [p.name for p in tmp_path.iterdir()] == ["skills"]


def test_seed_starter_skills_treats_dir_without_real_skills_as_seedable(tmp_path: Path) -> None:
    target = tmp_path / "skills"
    target.mkdir()
    ds_store = target / ".DS_Store"
    ds_store.write_bytes(b"macos-metadata")
    readme = target / "README.md"
    readme.write_text("# skills\n", encoding="utf-8")

    assert dir_has_real_skills(target) is False
    seeded = seed_starter_skills(target)

    assert seeded is True
    assert ds_store.read_bytes() == b"macos-metadata"
    assert readme.read_text(encoding="utf-8") == "# skills\n"
    for name in STARTER_SKILL_NAMES:
        assert (target / name / "SKILL.md").is_file()


def test_seed_starter_skills_skips_non_empty_directory(tmp_path: Path) -> None:
    target = tmp_path / "skills"
    (target / "dev").mkdir(parents=True)
    custom = target / "dev" / "SKILL.md"
    custom.write_text("# my custom dev skill\n", encoding="utf-8")

    seeded = seed_starter_skills(target)

    assert seeded is False
    assert custom.read_text(encoding="utf-8") == "# my custom dev skill\n"
    assert not (target / "qa").exists()


def test_seed_starter_skills_rejects_regular_file(tmp_path: Path) -> None:
    target = tmp_path / "skills"
    target.write_text("not a dir", encoding="utf-8")

    with pytest.raises(ValueError, match="file, not a directory"):
        seed_starter_skills(target)


def test_seed_starter_skills_rolls_back_on_midway_failure_in_dotfile_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "skills"
    target.mkdir()
    (target / ".DS_Store").write_bytes(b"meta")

    real_rename = Path.rename
    calls = 0

    def flaky_rename(self: Path, dest: Path) -> Path:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("simulated mid-way failure")
        return real_rename(self, dest)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    with pytest.raises(OSError, match="simulated mid-way failure"):
        seed_starter_skills(target)

    # All partially moved skills and staging dir are cleaned up; .DS_Store remains intact
    assert [p.name for p in target.iterdir()] == [".DS_Store"]
    assert dir_has_real_skills(target) is False

    # A subsequent retry succeeds cleanly
    monkeypatch.setattr(Path, "rename", real_rename)
    assert seed_starter_skills(target) is True
    for name in STARTER_SKILL_NAMES:
        assert (target / name / "SKILL.md").is_file()
