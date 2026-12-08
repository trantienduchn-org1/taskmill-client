import argparse
import os
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client import main as client_main
from taskmill_client.app.client import runner
from taskmill_client.app.client.client_pidfile import ClientPidfile
from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.config import ClientSettings, RuntimeArgsConfig
from taskmill_client.app.client.runner import validate_antigravity_runtime_args
from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.domain.opening_prompt import default_opening_prompt


def manifest(
    provider: str,
    archived_at: str | None = None,
    status: AgentStatus = AgentStatus.IDLE,
) -> AgentManifest:
    return AgentManifest(
        actor_id=1,
        username=f"{provider}-agent",
        role=Role.DEV,
        provider=AgentProvider(provider),
        model="m",
        permission_mode="default",
        effort="medium",
        allowed_tools=[],
        disallowed_tools=[],
        status=status,
        archived_at=archived_at,
        has_keys=True,
        active_key_fingerprints=[],
        opening_prompt=default_opening_prompt(AgentProvider.CLAUDE),
    )


def test_required_binaries_should_include_off_agents_and_skip_archived_ones() -> None:
    # Setup
    manifests: list[AgentManifest] = [
        manifest("claude"),
        manifest("codex", status=AgentStatus.DEACTIVATED),
        manifest("antigravity", archived_at="2026-11-01"),
    ]

    # Execute
    required: list[str] = client_main.required_binaries(manifests)

    # Assert
    assert required == ["claude", "codex", "uv", "gh", "docker"]


def test_required_binaries_should_skip_a_provider_without_a_command() -> None:
    # Setup
    manifests: list[AgentManifest] = [manifest("claude"), manifest("codex")]

    # Execute
    required: list[str] = runner.required_binaries(manifests, {AgentProvider.CODEX: "codex"})

    # Assert
    assert required == ["codex", "uv", "gh", "docker"]


def test_run_args_should_pass_the_given_flags_through_and_skip_the_rest() -> None:
    # Setup
    args: argparse.Namespace = argparse.Namespace(
        config=Path("c.yaml"),
        server="http://board",
        sandbox_root=None,
        agent_keys_dir=None,
        skill_path=None,
        activity_level=None,
    )

    # Execute
    run_args: list[str] = client_main.run_args_of(args)

    # Assert
    assert run_args == ["up", "--foreground", "--config", "c.yaml", "--server", "http://board"]


def test_run_should_exit_1_naming_the_pid_when_a_client_already_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    ClientPidfile(tmp_path / ".client.pid").lock()

    # Execute
    with pytest.raises(SystemExit) as raised:
        client_main.run_client_command(argparse.Namespace(command="up", foreground=True))

    # Assert
    assert raised.value.code == 1
    assert capsys.readouterr().err == f"already running (pid {os.getpid()})\n"


def test_stop_should_print_not_running_and_exit_0_when_nobody_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)

    # Execute
    client_main.run_client_command(argparse.Namespace(command="down", timeout=1))

    # Assert
    assert capsys.readouterr().out == "not running\n"


def test_stop_should_forward_mode_and_timeout_to_stop_running_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from taskmill_client.app.client.client_process import StopMode
    from taskmill_client.app.client.command_line import build_client_parser

    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    ClientPidfile(tmp_path / ".client.pid").lock()

    calls: list[tuple[float | None, StopMode]] = []
    monkeypatch.setattr(
        client_main,
        "stop_running_client",
        lambda _pidfile, timeout_seconds=None, mode=StopMode.GRACEFULLY: calls.append(
            (timeout_seconds, mode)
        ),
    )

    parser = build_client_parser()
    client_main.run_client_command(parser.parse_args(["down"]))
    client_main.run_client_command(
        parser.parse_args(["down", "--mode", "forcefully", "--timeout", "7"])
    )

    assert calls == [(None, StopMode.GRACEFULLY), (7.0, StopMode.FORCEFULLY)]


def test_start_should_refuse_without_a_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path, log_file=None)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)

    # Execute
    with pytest.raises(SystemExit) as raised:
        client_main.run_client_command(argparse.Namespace(command="up", foreground=False))

    # Assert
    assert raised.value.code == 1
    assert "log_file" in capsys.readouterr().err


def test_client_settings_defaults_activity_level_to_off() -> None:
    from taskmill_client.pkg.activity_redactor import ActivityLevel

    assert ClientSettings().activity_level is ActivityLevel.OFF


def test_client_settings_should_read_the_yaml_boolean_false_as_off() -> None:
    from taskmill_client.pkg.activity_redactor import ActivityLevel

    assert (
        ClientSettings.model_validate({"activity_level": False}).activity_level is ActivityLevel.OFF
    )


def test_client_settings_should_reject_the_yaml_boolean_true() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ClientSettings.model_validate({"activity_level": True})


def test_cli_should_print_one_line_per_config_error_and_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    config: Path = tmp_path / "client.yaml"
    config.write_text("activity_level: header\nserver: [1]\nbogus: 1\n")

    # Execute
    with pytest.raises(SystemExit) as raised:
        client_main.run_client_command(argparse.Namespace(command="down", config=config))

    # Assert
    lines: list[str] = capsys.readouterr().err.splitlines()
    assert raised.value.code == 1
    assert len(lines) == 2
    assert all(line.startswith(f"config {config}: ") for line in lines)
    assert any(": server: " in line for line in lines)
    assert any(": bogus: " in line for line in lines)


def test_cli_should_print_one_line_and_exit_1_when_the_config_file_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    config: Path = tmp_path / "missing.yaml"

    # Execute
    with pytest.raises(SystemExit) as raised:
        client_main.run_client_command(argparse.Namespace(command="down", config=config))

    # Assert
    assert raised.value.code == 1
    assert capsys.readouterr().err == f"config {config}: file not found\n"


def test_github_app_add_should_create_the_config_file_when_it_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    from taskmill_client.app.client import github_app_cli
    from taskmill_client.pkg.github_app_manifest import ManifestConversionResult

    monkeypatch.setenv("TASKMILL_HOME", str(tmp_path / "tm_home"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        github_app_cli,
        "run_manifest_flow",
        lambda **_: ManifestConversionResult(
            app_id=7, slug="tm-dev", pem="PEM", html_url="https://github.com/apps/tm-dev"
        ),
    )
    config: Path = tmp_path / "new" / "client.yaml"
    args = argparse.Namespace(
        command="admin",
        admin_command="github-app",
        github_app_command="add",
        role="dev",
        config=config,
        org=None,
        name=None,
        open_browser=False,
        no_browser=True,
    )

    # Execute
    client_main.run_client_command(args)

    # Assert
    expected_key = (
        tmp_path / "tm_home" / "client" / "github-bot" / "tm-dev.private-key.pem"
    ).resolve()
    raw_written = yaml.safe_load(config.read_text())
    written = ClientSettings.model_validate(raw_written)
    assert written.github_apps["dev"].app_id == 7
    assert written.github_apps["dev"].key_path == expected_key
    assert expected_key.is_file()
    assert "vsc_impersonate_mode" not in raw_written
    assert written.vsc_impersonate_mode is False


def test_validate_antigravity_runtime_args_should_fail_fast_when_live_agy_agent_has_no_mode() -> (
    None
):
    # Fails when Antigravity is present and runtime_args.agy lacks an allow-listed flag.
    with pytest.raises(ClientCommandError, match="--dangerously-skip-permissions"):
        validate_antigravity_runtime_args({AgentProvider.ANTIGRAVITY}, ClientSettings())
    with pytest.raises(ClientCommandError, match="--dangerously-skip-permissions"):
        validate_antigravity_runtime_args(
            {AgentProvider.ANTIGRAVITY},
            ClientSettings(runtime_args=RuntimeArgsConfig(agy=["--mode", "plan"])),
        )

    # Passes when no Antigravity agent is active.
    validate_antigravity_runtime_args({AgentProvider.CLAUDE, AgentProvider.CODEX}, ClientSettings())

    # Passes when the proven unattended flag is configured.
    validate_antigravity_runtime_args(
        {AgentProvider.ANTIGRAVITY},
        ClientSettings(runtime_args=RuntimeArgsConfig(agy=["--dangerously-skip-permissions"])),
    )
