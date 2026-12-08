import io
from pathlib import Path

import pytest

from taskmill_client.app.fa.api import CliError
from taskmill_client.app.fa.main import build_fa_parser
from taskmill_client.app.fa.skill_cli import install_front_agent_skill
from taskmill_client.pkg.bundled_skills import front_agent_skill_text


def test_parser_accepts_skill_install_flags() -> None:
    args = build_fa_parser().parse_args(["skill", "install", "--path", "/tmp/skills", "--force"])
    assert (args.command, args.skill_command, args.path, args.force) == (
        "skill",
        "install",
        Path("/tmp/skills"),
        True,
    )


def test_install_front_agent_skill_fresh_and_triage_reminder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tm_home = tmp_path / "custom-taskmill-home"
    monkeypatch.setenv("TASKMILL_HOME", str(tm_home))
    target_dir = tmp_path / "assistant-skills"
    out = io.StringIO()

    rc = install_front_agent_skill(target_dir, out=out)

    assert rc == 0
    installed = target_dir / "front-agent" / "SKILL.md"
    assert installed.read_text(encoding="utf-8") == front_agent_skill_text()
    text = out.getvalue()
    assert str(tm_home / "front-agent" / "project-triage.md") in text
    assert str(tm_home / "front-agent" / "nit-triage.md") in text


def test_install_front_agent_skill_noop_when_already_up_to_date(tmp_path: Path) -> None:
    target_dir = tmp_path / "skills"
    install_front_agent_skill(target_dir, out=io.StringIO())

    out = io.StringIO()
    rc = install_front_agent_skill(
        target_dir,
        interactive=False,
        prompt=lambda _: pytest.fail("should not prompt when up to date"),
        out=out,
    )

    assert rc == 0
    assert "already up to date" in out.getvalue()


def test_install_front_agent_skill_shows_diff_and_respects_prompt(tmp_path: Path) -> None:
    target_dir = tmp_path / "skills"
    skill_file = target_dir / "front-agent" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# old front-agent\n", encoding="utf-8")

    # Declining leaves old file untouched and exits non-zero
    out_abort = io.StringIO()
    rc_abort = install_front_agent_skill(
        target_dir, interactive=True, prompt=lambda _: "n", out=out_abort
    )
    assert rc_abort == 1
    assert "-# old front-agent" in out_abort.getvalue()
    assert "Aborted." in out_abort.getvalue()
    assert skill_file.read_text(encoding="utf-8") == "# old front-agent\n"

    # Confirming overwrites with bundled text
    out_yes = io.StringIO()
    rc_yes = install_front_agent_skill(
        target_dir, interactive=True, prompt=lambda _: "y", out=out_yes
    )
    assert rc_yes == 0
    assert skill_file.read_text(encoding="utf-8") == front_agent_skill_text()


def test_install_front_agent_skill_refuses_non_interactive_without_force(tmp_path: Path) -> None:
    target_dir = tmp_path / "skills"
    skill_file = target_dir / "front-agent" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# customized\n", encoding="utf-8")

    out = io.StringIO()
    with pytest.raises(CliError, match="--force"):
        install_front_agent_skill(target_dir, force=False, interactive=False, out=out)
    assert skill_file.read_text(encoding="utf-8") == "# customized\n"

    # With --force, succeeds in non-interactive mode
    rc = install_front_agent_skill(target_dir, force=True, interactive=False, out=io.StringIO())
    assert rc == 0
    assert skill_file.read_text(encoding="utf-8") == front_agent_skill_text()


def test_install_front_agent_skill_replaces_symlink_without_mutating_target(
    tmp_path: Path,
) -> None:
    origin = tmp_path / "handbook-front-agent"
    origin.mkdir()
    origin_file = origin / "SKILL.md"
    origin_file.write_text("# handbook copy\n", encoding="utf-8")

    target_dir = tmp_path / "skills"
    target_dir.mkdir()
    link = target_dir / "front-agent"
    link.symlink_to(origin)

    out = io.StringIO()
    rc = install_front_agent_skill(target_dir, force=True, interactive=False, out=out)

    assert rc == 0
    assert "symlink" in out.getvalue()
    assert not link.is_symlink()
    assert (link / "SKILL.md").read_text(encoding="utf-8") == front_agent_skill_text()
    # Original symlink target was NOT mutated
    assert origin_file.read_text(encoding="utf-8") == "# handbook copy\n"


def test_install_front_agent_skill_rejects_file_as_target_dir(tmp_path: Path) -> None:
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("file", encoding="utf-8")

    with pytest.raises(CliError, match="file, not a directory"):
        install_front_agent_skill(file_path, out=io.StringIO())


def test_install_front_agent_skill_ignores_dotfiles_when_up_to_date(tmp_path: Path) -> None:
    target_dir = tmp_path / "skills"
    skill_dir = target_dir / "front-agent"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(front_agent_skill_text(), encoding="utf-8")
    ds_store = skill_dir / ".DS_Store"
    ds_store.write_bytes(b"macos-meta")

    out = io.StringIO()
    rc = install_front_agent_skill(
        target_dir,
        force=False,
        interactive=False,
        prompt=lambda _: pytest.fail("should not prompt for dotfiles"),
        out=out,
    )

    assert rc == 0
    assert "already up to date" in out.getvalue()
    assert ds_store.read_bytes() == b"macos-meta"


def test_install_front_agent_skill_lists_extra_files_before_prompt_and_under_force(
    tmp_path: Path,
) -> None:
    target_dir = tmp_path / "skills"
    skill_dir = target_dir / "front-agent"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(front_agent_skill_text(), encoding="utf-8")
    stale = skill_dir / "old-notes.md"
    stale.write_text("# stale instructions\n", encoding="utf-8")

    # Interactive: lists extra files before prompt; declining preserves them
    out_prompt = io.StringIO()
    rc_abort = install_front_agent_skill(
        target_dir, interactive=True, prompt=lambda _: "n", out=out_prompt
    )
    assert rc_abort == 1
    assert "old-notes.md" in out_prompt.getvalue()
    assert "will be removed" in out_prompt.getvalue()
    assert stale.exists()

    # With --force: still lists extra files being removed before deleting them
    out_force = io.StringIO()
    rc = install_front_agent_skill(target_dir, force=True, interactive=False, out=out_force)

    assert rc == 0
    assert "old-notes.md" in out_force.getvalue()
    assert "will be removed" in out_force.getvalue()
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == front_agent_skill_text()
    assert not stale.exists()
