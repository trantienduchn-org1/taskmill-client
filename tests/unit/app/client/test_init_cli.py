import io
import os
import stat
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.command_line import build_client_parser
from taskmill_client.app.client.config import ClientSettings, load_client_settings
from taskmill_client.app.client.init_cli import init_command
from taskmill_client.core.domain.fleet import AgentProvider


def _make_executable(directory: Path, name: str) -> None:
    target = directory / name
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(target.stat().st_mode | stat.S_IXUSR)


def test_parser_accepts_init_flags() -> None:
    args = build_client_parser().parse_args(
        ["init", "--server", "https://board.example", "--skill-path", "/skills", "--force"]
    )
    assert (args.command, args.server, args.skill_path, args.force, args.config) == (
        "init",
        "https://board.example",
        Path("/skills"),
        True,
        None,
    )


@pytest.mark.asyncio
async def test_init_writes_personal_mode_config_and_reports_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uv", "gh", "claude"):
        _make_executable(bin_dir, tool)

    login_calls: list[tuple[str, Path]] = []

    async def fake_login(server: str, sandbox_root: Path) -> None:
        login_calls.append((server, sandbox_root))

    answers = iter(["https://board.example/", ""])
    out = io.StringIO()
    written = await init_command(
        config_path=None,
        server=None,
        force=False,
        provider_commands={
            AgentProvider.CLAUDE: "claude",
            AgentProvider.CODEX: "codex",
            AgentProvider.ANTIGRAVITY: "agy",
        },
        run_login=fake_login,
        out=out,
        prompt=lambda _: next(answers),
        path_env=str(bin_dir),
    )

    expected_config = tmp_path / ".taskmill" / "client" / "config.yaml"
    assert written == expected_config
    assert login_calls == [("https://board.example", tmp_path / ".taskmill" / "client" / "sandbox")]

    loaded = ClientSettings.model_validate(yaml.safe_load(expected_config.read_text()))
    assert loaded.server == "https://board.example"
    assert loaded.sandbox_root == tmp_path / ".taskmill" / "client" / "sandbox"
    assert loaded.agent_keys_dir == tmp_path / ".taskmill" / "client" / "agent-keys"
    assert loaded.log_file == tmp_path / ".taskmill" / "client" / "client.log"
    expected_skills = tmp_path / ".taskmill" / "skills"
    assert loaded.skill_path == expected_skills
    assert (expected_skills / "dev" / "SKILL.md").is_file()
    assert (expected_skills / "plan-critic" / "SKILL.md").is_file()
    assert loaded.vsc_impersonate_mode is False

    text = out.getvalue()
    assert "missing base tools on PATH: docker" in text
    assert "Detected provider CLIs: claude" in text
    assert "Seeded starter role playbooks" in text
    assert "https://taskmill.dev/docs/agent-prompt-templates.md" in text
    assert "taskmill up" in text


@pytest.mark.asyncio
async def test_init_writes_skill_path_without_warning_when_provided(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    skills_dir = tmp_path / "handbook"

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    out = io.StringIO()
    written = await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=skills_dir,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        path_env="",
    )

    assert written == tmp_path / ".taskmill" / "client" / "config.yaml"
    loaded = ClientSettings.model_validate(yaml.safe_load(written.read_text()))
    assert loaded.skill_path == skills_dir
    assert "no skill_path configured" not in out.getvalue()


@pytest.mark.asyncio
async def test_init_backs_up_existing_config_before_overwriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    original = "server: https://old.example\nvsc_impersonate_mode: true\n"
    cfg.write_text(original)

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    answers = iter(["y", ""])
    out = io.StringIO()
    written = await init_command(
        config_path=None,
        server="https://new.example",
        force=False,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        prompt=lambda _: next(answers),
        path_env="",
    )

    backup = tmp_path / ".taskmill" / "client" / "config.yaml.bak"
    assert written == cfg
    assert backup.read_text() == original
    assert "https://new.example" in cfg.read_text()
    assert f"Backed up existing config to {backup}" in out.getvalue()


@pytest.mark.asyncio
async def test_init_aborts_when_config_exists_and_user_declines_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("server: https://keep.example\n")

    called = False

    async def fake_login(server: str, sandbox_root: Path) -> None:
        nonlocal called
        called = True

    out = io.StringIO()
    result = await init_command(
        config_path=None,
        server="https://new.example",
        force=False,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=out,
        prompt=lambda _: "n",
        path_env=os.environ.get("PATH"),
    )

    assert result is None
    assert not called
    assert "server: https://keep.example" in cfg.read_text()
    assert "Aborted." in out.getvalue()


@pytest.mark.asyncio
async def test_init_rejects_invalid_server_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    with pytest.raises(ClientCommandError, match="Invalid server URL"):
        await init_command(
            config_path=None,
            server="board.example",
            force=True,
            provider_commands={AgentProvider.CLAUDE: "claude"},
            run_login=fake_login,
            out=io.StringIO(),
            prompt=lambda _: "",
            path_env="",
        )


@pytest.mark.asyncio
async def test_init_should_resolve_relative_flag_skill_path_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    # Execute
    written = await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=Path("./skills"),
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=io.StringIO(),
        prompt=lambda _: "",
        path_env="",
    )

    # Assert
    assert written is not None
    raw = yaml.safe_load(written.read_text())
    assert raw["skill_path"] == str((work_dir / "skills").resolve())


@pytest.mark.asyncio
async def test_init_should_resolve_relative_prompted_skill_path_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    answers = iter(["../handbook/skills"])

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    # Execute
    written = await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=None,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=io.StringIO(),
        prompt=lambda _: next(answers),
        path_env="",
    )

    # Assert
    assert written is not None
    raw = yaml.safe_load(written.read_text())
    assert raw["skill_path"] == str((work_dir / ".." / "handbook" / "skills").resolve())


@pytest.mark.asyncio
async def test_init_should_expand_tilde_skill_path_against_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)

    async def fake_login(server: str, sandbox_root: Path) -> None:
        return None

    # Execute
    written = await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=Path("~/my-skills"),
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=io.StringIO(),
        prompt=lambda _: "",
        path_env="",
    )

    # Assert
    assert written is not None
    raw = yaml.safe_load(written.read_text())
    assert raw["skill_path"] == str(fake_home / "my-skills")


@pytest.mark.asyncio
async def test_init_command_should_resolve_relative_skill_path_across_cwds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    tm_home: Path = tmp_path / "tm_home"
    dir_a: Path = tmp_path / "dir_a"
    dir_b: Path = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.setenv("TASKMILL_HOME", str(tm_home))
    monkeypatch.chdir(dir_a)

    async def fake_login(_server: str, _sandbox_root: Path) -> None:
        return None

    # Execute
    await init_command(
        config_path=None,
        server="https://board.example",
        skill_path=Path("./skills"),
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=io.StringIO(),
        prompt=lambda _: "",
        path_env="",
    )
    monkeypatch.chdir(dir_b)
    settings: ClientSettings = load_client_settings(tm_home / "client" / "config.yaml", {})

    # Assert
    assert settings.skill_path == (dir_a / "skills").resolve()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://taskmill.dev",
        "http://localhost.evil.example",
        "ftp://taskmill.dev",
        "board.example",
    ],
)
async def test_init_command_should_reject_remote_http_and_invalid_schemes_before_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    # Setup
    monkeypatch.setenv("HOME", str(tmp_path))
    login_called = False

    async def fake_login(_server: str, _sandbox_root: Path) -> None:
        nonlocal login_called
        login_called = True

    # Execute & Assert
    with pytest.raises(ClientCommandError, match="Invalid server URL"):
        await init_command(
            config_path=None,
            server=bad_url,
            force=True,
            provider_commands={AgentProvider.CLAUDE: "claude"},
            run_login=fake_login,
            out=io.StringIO(),
            prompt=lambda _: "",
            path_env="",
        )

    assert not login_called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "good_url",
    [
        "https://taskmill.dev",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
    ],
)
async def test_init_command_should_accept_remote_https_and_loopback_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, good_url: str
) -> None:
    # Setup
    monkeypatch.setenv("HOME", str(tmp_path))
    login_calls: list[str] = []

    async def fake_login(server: str, _sandbox_root: Path) -> None:
        login_calls.append(server)

    # Execute
    written = await init_command(
        config_path=None,
        server=good_url,
        force=True,
        provider_commands={AgentProvider.CLAUDE: "claude"},
        run_login=fake_login,
        out=io.StringIO(),
        prompt=lambda _: "",
        path_env="",
    )

    # Assert
    assert written is not None
    assert login_calls == [good_url]
    assert yaml.safe_load(written.read_text())["server"] == good_url
