import io
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.init_cli import init_command
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.pkg.bundled_skills import STARTER_SKILL_NAMES


@pytest.mark.asyncio
async def test_init_rejects_file_skill_path_before_login_or_writing_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    file_skill_path = tmp_path / "not-a-dir"
    file_skill_path.write_text("file", encoding="utf-8")
    login_called = False

    async def fake_login(server: str, sandbox_root: Path) -> None:
        nonlocal login_called
        login_called = True

    out = io.StringIO()
    with pytest.raises(ClientCommandError, match="file, not a directory"):
        await init_command(
            config_path=None,
            server="https://board.example",
            skill_path=file_skill_path,
            force=True,
            provider_commands={AgentProvider.CLAUDE: "claude"},
            run_login=fake_login,
            out=out,
            path_env="",
        )

    assert login_called is False
    assert not (tmp_path / ".taskmill" / "client" / "config.yaml").exists()


@pytest.mark.asyncio
async def test_init_seeds_dotfile_only_skill_dir_and_preserves_existing_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / ".DS_Store").write_bytes(b"meta")

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    out = io.StringIO()
    await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=skills_dir,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        path_env="",
    )

    assert "Seeded starter role playbooks" in out.getvalue()
    assert (skills_dir / ".DS_Store").read_bytes() == b"meta"
    for name in STARTER_SKILL_NAMES:
        assert (skills_dir / name / "SKILL.md").is_file()

    # Customize one skill and re-run init: existing skills must not be overwritten
    (skills_dir / "dev" / "SKILL.md").write_text("# custom dev\n", encoding="utf-8")
    out_second = io.StringIO()
    await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=skills_dir,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out_second,
        path_env="",
    )

    assert "Kept existing skills" in out_second.getvalue()
    assert (skills_dir / "dev" / "SKILL.md").read_text(encoding="utf-8") == "# custom dev\n"


@pytest.mark.asyncio
async def test_init_defaults_skill_path_prompt_to_existing_config_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    custom_skills = tmp_path / "my-custom-skills"
    (custom_skills / "dev").mkdir(parents=True)
    (custom_skills / "dev" / "SKILL.md").write_text("# custom\n", encoding="utf-8")

    cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        yaml.safe_dump({"server": "https://board.example", "skill_path": str(custom_skills)}),
        encoding="utf-8",
    )

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    prompts_seen: list[str] = []

    def fake_prompt(msg: str) -> str:
        prompts_seen.append(msg)
        return ""

    out = io.StringIO()
    await init_command(
        config_path=cfg,
        server="https://board.example",
        skill_path=None,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        prompt=fake_prompt,
        path_env="",
    )

    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["skill_path"] == str(custom_skills)
    assert any(str(custom_skills) in p for p in prompts_seen)
    assert "Kept existing skills" in out.getvalue()
    assert "Warning: missing role playbooks" in out.getvalue()
    assert "qa" in out.getvalue()


@pytest.mark.asyncio
async def test_init_resolves_relative_existing_skill_path_against_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    cfg_dir = tmp_path / "custom-config-dir"
    cfg_dir.mkdir()
    rel_skills = cfg_dir / "my-skills"
    (rel_skills / "unrelated").mkdir(parents=True)
    (rel_skills / "unrelated" / "SKILL.md").write_text("# other\n", encoding="utf-8")

    cfg = cfg_dir / "config.yaml"
    cfg.write_text(
        yaml.safe_dump({"server": "https://board.example", "skill_path": "my-skills"}),
        encoding="utf-8",
    )

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    out = io.StringIO()
    await init_command(
        config_path=cfg,
        server="https://board.example",
        skill_path=None,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        prompt=lambda _: "",
        path_env="",
    )

    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["skill_path"] == str(rel_skills.resolve())
    assert "Warning: missing role playbooks" in out.getvalue()
    for role in STARTER_SKILL_NAMES:
        assert role in out.getvalue()
