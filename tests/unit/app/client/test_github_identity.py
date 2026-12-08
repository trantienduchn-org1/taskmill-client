import logging
import stat
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client import github_app_cli
from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.command_line import build_client_parser
from taskmill_client.app.client.config import ClientSettings, GithubAppConfig
from taskmill_client.app.client.github_app_cli import (
    add_github_app_command,
    default_bot_keys_dir,
    update_client_config_with_app,
)
from taskmill_client.app.client.main import build_worker_factory, validate_impersonation_apps
from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import Agent, AgentQuery, AgentQueryStatus
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.pkg.github_app_manifest import ManifestConversionResult


def _app(app_id: int) -> GithubAppConfig:
    return GithubAppConfig(app_id=app_id, key_path=Path(f".taskmill/github-bot/{app_id}.pem"))


def test_client_settings_defaults_vsc_impersonate_mode_to_false() -> None:
    assert ClientSettings().vsc_impersonate_mode is False


def test_personal_mode_logs_warning_and_allows_empty_apps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = ClientSettings(vsc_impersonate_mode=False)

    with caplog.at_level(logging.WARNING, logger="taskmill.client"):
        validate_impersonation_apps({"dev", "reviewer"}, settings)

    assert "vsc_impersonate_mode is false" in caplog.text
    assert "display-only" in caplog.text


def test_omitted_impersonate_mode_refuses_non_empty_github_apps() -> None:
    settings = ClientSettings(
        github_apps={"dev": _app(101)},
    )

    with pytest.raises(ClientCommandError, match="vsc_impersonate_mode: true"):
        validate_impersonation_apps({"dev"}, settings)


def test_explicit_false_impersonate_mode_allows_non_empty_github_apps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = ClientSettings(
        vsc_impersonate_mode=False,
        github_apps={"dev": _app(101)},
    )

    with caplog.at_level(logging.WARNING, logger="taskmill.client"):
        validate_impersonation_apps({"dev"}, settings)

    assert "vsc_impersonate_mode is false" in caplog.text


def test_impersonate_mode_passes_when_every_role_has_a_distinct_app_id() -> None:
    settings = ClientSettings(
        vsc_impersonate_mode=True,
        github_apps={"dev": _app(101), "reviewer": _app(102)},
    )

    validate_impersonation_apps({"dev", "reviewer"}, settings)


def test_impersonate_mode_refuses_missing_role() -> None:
    settings = ClientSettings(
        vsc_impersonate_mode=True,
        github_apps={"dev": _app(101)},
    )

    with pytest.raises(ClientCommandError, match="reviewer"):
        validate_impersonation_apps({"dev", "reviewer"}, settings)


def test_impersonate_mode_refuses_shared_app_id_across_roles() -> None:
    settings = ClientSettings(
        vsc_impersonate_mode=True,
        github_apps={"dev": _app(101), "reviewer": _app(101)},
    )

    with pytest.raises(ClientCommandError, match="share app_id 101"):
        validate_impersonation_apps({"dev", "reviewer"}, settings)


def test_build_worker_factory_ignores_github_apps_when_impersonate_mode_is_false() -> None:
    settings = ClientSettings(
        vsc_impersonate_mode=False,
        github_apps={"dev": _app(101)},
    )
    factory = build_worker_factory(settings)
    assert callable(factory)


def test_cli_parses_admin_github_app_add() -> None:
    args = build_client_parser().parse_args(
        [
            "admin",
            "github-app",
            "add",
            "--role",
            "squad_lead",
            "--org",
            "my-org",
            "--config",
            "c.yaml",
            "--no-browser",
        ]
    )

    assert (args.command, args.admin_command, args.github_app_command) == (
        "admin",
        "github-app",
        "add",
    )
    assert args.role == "squad_lead"
    assert args.org == "my-org"
    assert args.config == Path("c.yaml")
    assert args.no_browser is True
    assert args.open_browser is False


def test_cli_parses_admin_github_app_add_plan_critic_and_open_browser() -> None:
    args = build_client_parser().parse_args(
        ["admin", "github-app", "add", "--role", "plan_critic", "--open-browser"]
    )

    assert args.role == "plan_critic"
    assert args.open_browser is True
    assert args.no_browser is False


@pytest.mark.asyncio
async def test_session_prompt_includes_uniform_role_badge_instruction() -> None:
    from taskmill_client.infra.harness.session_prompt import session_prompt, skill_paths_prompt

    agent = Agent(
        actor=Actor(
            id=1,
            username="rev-1",
            display_name="rev-1",
            kind=ActorKind.AGENT,
            role="reviewer",
        ),
        role=Role.REVIEWER,
        cwd=Path("."),
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )
    query = AgentQuery(
        agent=agent,
        ticket_id=1,
        ticket_key="PY-1",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="Review PR #1",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt="/{role_skill} {skills}",
        session_id="sess-1",
    )

    claude_msgs = [m async for m in session_prompt(query)]
    claude_body = claude_msgs[-1]["message"]["content"]
    assert "<!-- taskmill:role=reviewer agent=rev-1 engine=claude ticket=PY-1 -->" in claude_body
    assert (
        "> 🤖 **Taskmill Agent:** `rev-1` | **Role:** `reviewer` | **Engine:** `[claude]`"
        in claude_body
    )
    assert "> 📌 *Ref: PY-1*" in claude_body
    assert (
        "<!-- taskmill:role=reviewer agent=rev-1 engine=claude ticket=PY-1 -->"
        in skill_paths_prompt(query, "/skills")
    )


def test_default_bot_keys_dir_should_respect_taskmill_home_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup & Execute: TASKMILL_HOME overrides HOME
    tm_home = tmp_path / "tm_home"
    monkeypatch.setenv("TASKMILL_HOME", str(tm_home))
    monkeypatch.setenv("HOME", str(tmp_path / "other_home"))
    assert default_bot_keys_dir() == tm_home / "client" / "github-bot"

    # Setup & Execute: falls back to HOME/.taskmill/client/github-bot when TASKMILL_HOME is unset
    monkeypatch.delenv("TASKMILL_HOME", raising=False)
    user_home = tmp_path / "user_home"
    monkeypatch.setenv("HOME", str(user_home))
    assert default_bot_keys_dir() == user_home / ".taskmill" / "client" / "github-bot"


@pytest.mark.parametrize("use_taskmill_home", [True, False])
def test_add_github_app_command_should_store_worker_key_under_client_home_and_print_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    use_taskmill_home: bool,
) -> None:
    # Setup
    if use_taskmill_home:
        tm_home = tmp_path / "tm_home"
        monkeypatch.setenv("TASKMILL_HOME", str(tm_home))
        expected_client_home = tm_home / "client"
    else:
        monkeypatch.delenv("TASKMILL_HOME", raising=False)
        user_home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(user_home))
        expected_client_home = user_home / ".taskmill" / "client"

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(
        github_app_cli,
        "run_manifest_flow",
        lambda **_: ManifestConversionResult(
            app_id=7,
            slug="tm-dev",
            pem="PEM",
            html_url="https://github.com/apps/tm-dev",
        ),
    )
    cfg = tmp_path / "cfg" / "config.yaml"

    # Execute
    add_github_app_command(role="dev", config_path=cfg)

    # Assert
    expected_key = (expected_client_home / "github-bot" / "tm-dev.private-key.pem").resolve()
    assert expected_key.is_file()
    assert stat.S_IMODE(expected_key.stat().st_mode) == 0o600
    assert not (elsewhere / ".taskmill").exists()

    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["github_apps"]["dev"] == {"app_id": 7, "key_path": str(expected_key)}
    assert "vsc_impersonate_mode" not in loaded

    out = capsys.readouterr().out
    assert "vsc_impersonate_mode: true" in out


def test_add_github_app_command_should_resolve_explicit_relative_keys_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        github_app_cli,
        "run_manifest_flow",
        lambda **_: ManifestConversionResult(
            app_id=11,
            slug="tm-rev",
            pem="PEM",
            html_url="https://github.com/apps/tm-rev",
        ),
    )
    cfg = tmp_path / "config.yaml"

    # Execute
    add_github_app_command(role="reviewer", config_path=cfg, keys_dir=Path("custom-keys"))

    # Assert
    expected_key = (tmp_path / "custom-keys" / "tm-rev.private-key.pem").resolve()
    assert expected_key.is_file()
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["github_apps"]["reviewer"]["key_path"] == str(expected_key)


@pytest.mark.parametrize(
    ("initial_impersonate", "expected_present", "expected_value"),
    [
        (False, True, False),
        (True, True, True),
        (None, False, None),
    ],
)
def test_update_client_config_with_app_should_preserve_impersonate_mode_and_other_roles(
    tmp_path: Path,
    initial_impersonate: bool | None,
    expected_present: bool,
    expected_value: bool | None,
) -> None:
    # Setup
    cfg = tmp_path / "config.yaml"
    initial: dict[str, object] = {
        "github_apps": {"dev": {"app_id": 1, "key_path": "/old/dev.pem"}},
    }
    if initial_impersonate is not None:
        initial["vsc_impersonate_mode"] = initial_impersonate
    cfg.write_text(yaml.safe_dump(initial, sort_keys=False), encoding="utf-8")

    # Execute
    update_client_config_with_app(cfg, "reviewer", 2, tmp_path / "rev.pem")

    # Assert
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["github_apps"]["dev"] == {"app_id": 1, "key_path": "/old/dev.pem"}
    assert loaded["github_apps"]["reviewer"] == {
        "app_id": 2,
        "key_path": str((tmp_path / "rev.pem").resolve()),
    }
    if expected_present:
        assert loaded["vsc_impersonate_mode"] is expected_value
    else:
        assert "vsc_impersonate_mode" not in loaded


def test_add_github_app_command_should_omit_impersonate_hint_for_front_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    monkeypatch.setattr(
        github_app_cli,
        "run_manifest_flow",
        lambda **_: ManifestConversionResult(
            app_id=99,
            slug="tm-fa",
            pem="PEM",
            html_url="https://github.com/apps/tm-fa",
        ),
    )
    fa_dir = tmp_path / "fa"
    cfg = fa_dir / "github-app.yaml"

    # Execute
    add_github_app_command(role="front_agent", config_path=cfg, keys_dir=fa_dir)

    # Assert
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert set(loaded.keys()) == {"app_id", "key_path"}
    assert "vsc_impersonate_mode" not in capsys.readouterr().out
