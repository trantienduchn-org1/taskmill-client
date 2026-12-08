import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.github_app_cli import add_github_app_command
from taskmill_client.app.fa.api import CliError
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import (
    EXIT_NOT_CONFIGURED,
    EXIT_OK,
    _run,
    build_fa_parser,
)
from taskmill_client.app.unattended import main as unattended_main
from taskmill_client.app.unattended.config import (
    AntigravityModel,
    UnattendedConfig,
    UnattendedEffort,
)
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.service.unattended_dispatcher_service import (
    UnattendedTickAction,
    UnattendedTickResult,
)
from taskmill_client.infra.unattended.github_issue_provider import GitHubIssueProvider
from taskmill_client.pkg.fa_github_app import (
    FrontAgentGithubAppConfig,
    load_fa_github_app,
    mint_fa_github_token,
    save_fa_github_app,
)
from taskmill_client.pkg.github_app import GithubAppError
from taskmill_client.pkg.github_app_manifest import ManifestConversionResult, build_manifest


def test_front_agent_manifest_has_issue_and_pr_write_permissions() -> None:
    manifest = build_manifest("front_agent", "http://localhost:9000/callback", app_name="my-fa")

    assert manifest["default_permissions"] == {
        "contents": "write",
        "issues": "write",
        "pull_requests": "write",
        "checks": "read",
        "statuses": "read",
        "metadata": "read",
    }


def test_load_fa_github_app_returns_none_when_missing(tmp_path: Path) -> None:
    assert load_fa_github_app(tmp_path / "github-app.yaml") is None


def test_save_and_load_fa_github_app_round_trip(tmp_path: Path) -> None:
    key_path = tmp_path / "fa-bot.private-key.pem"
    key_path.write_text("PRIVATE KEY", encoding="utf-8")
    cfg_path = tmp_path / "github-app.yaml"

    save_fa_github_app(12345, key_path, cfg_path)
    loaded = load_fa_github_app(cfg_path)

    assert loaded == FrontAgentGithubAppConfig(app_id=12345, key_path=key_path)


def test_save_fa_github_app_refuses_to_overwrite_worker_config(tmp_path: Path) -> None:
    worker_cfg = tmp_path / "config.yaml"
    worker_cfg.write_text(
        yaml.safe_dump({"server": "https://taskmill.dev", "github_apps": {"dev": {"app_id": 1}}}),
        encoding="utf-8",
    )

    with pytest.raises(GithubAppError, match="refusing to overwrite non-Front-Agent config"):
        save_fa_github_app(999, tmp_path / "fa.pem", worker_cfg)


def test_add_github_app_refuses_worker_config_before_manifest_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_cfg = tmp_path / "config.yaml"
    worker_cfg.write_text(yaml.safe_dump({"server": "https://taskmill.dev"}), encoding="utf-8")
    called: list[bool] = []

    def fail_if_called(**_: Any) -> ManifestConversionResult:
        called.append(True)
        raise AssertionError("run_manifest_flow must not run before target path check")

    monkeypatch.setattr(
        "taskmill_client.app.client.github_app_cli.run_manifest_flow",
        fail_if_called,
    )

    with pytest.raises(GithubAppError, match="refusing to overwrite non-Front-Agent config"):
        add_github_app_command(role="front_agent", config_path=worker_cfg, keys_dir=tmp_path)
    assert called == []


def test_load_fa_github_app_fails_closed_when_key_missing(tmp_path: Path) -> None:
    cfg_path = tmp_path / "github-app.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"app_id": 12345, "key_path": str(tmp_path / "missing.pem")}),
        encoding="utf-8",
    )

    with pytest.raises(GithubAppError, match="key not found"):
        load_fa_github_app(cfg_path)


def test_add_github_app_for_front_agent_writes_isolated_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_result = ManifestConversionResult(
        app_id=999,
        slug="taskmill-fa-bot",
        pem="-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n",
        html_url="https://github.com/apps/taskmill-fa-bot",
    )
    monkeypatch.setattr(
        "taskmill_client.app.client.github_app_cli.run_manifest_flow",
        lambda **_: fake_result,
    )
    fa_dir = tmp_path / "front-agent"
    cfg_path = fa_dir / "github-app.yaml"

    add_github_app_command(
        role="front_agent",
        config_path=cfg_path,
        keys_dir=fa_dir,
    )

    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["app_id"] == 999
    assert Path(saved["key_path"]).is_file()
    assert "vsc_impersonate_mode" not in saved
    assert "github_apps" not in saved


def test_fa_cli_gh_token_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "github-app.yaml"
    parser = build_fa_parser()

    assert EXIT_NOT_CONFIGURED == 3
    code = _run(parser.parse_args(["gh-token", "--config", str(cfg_path)]))
    assert code == EXIT_NOT_CONFIGURED
    assert capsys.readouterr().out == ""

    key_path = tmp_path / "fa.pem"
    key_path.write_text("KEY", encoding="utf-8")
    save_fa_github_app(42, key_path, cfg_path)
    monkeypatch.setattr(
        "taskmill_client.pkg.fa_github_app.mint_installation_token",
        lambda app_id, kp: ("ghs_test_token", "fa-bot", 9999999999.0),
    )

    code = _run(parser.parse_args(["gh-token", "--config", str(cfg_path)]))
    assert code == EXIT_OK
    assert capsys.readouterr().out.strip() == "ghs_test_token"


def test_fa_cli_gh_token_raises_cli_error_on_broken_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "github-app.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"app_id": 42, "key_path": str(tmp_path / "missing.pem")}),
        encoding="utf-8",
    )
    parser = build_fa_parser()

    with pytest.raises(CliError, match="key not found"):
        _run(parser.parse_args(["gh-token", "--config", str(cfg_path)]))


def test_mint_fa_github_token_propagates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "fa.pem"
    key_path.write_text("KEY", encoding="utf-8")
    cfg_path = tmp_path / "github-app.yaml"
    save_fa_github_app(42, key_path, cfg_path)
    monkeypatch.setattr(
        "taskmill_client.pkg.fa_github_app.mint_installation_token",
        lambda app_id, kp: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(GithubAppError, match="couldn't mint a token"):
        mint_fa_github_token(cfg_path)


def test_github_issue_provider_passes_gh_token_in_env() -> None:
    captured_envs: list[dict[str, str] | None] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    provider = GitHubIssueProvider(
        ["org/repo"],
        gh_token="ghs_fa_bot",
        run_cmd=fake_run,
    )
    provider.list_queued()

    assert len(captured_envs) == 1
    assert captured_envs[0] is not None
    assert captured_envs[0]["GH_TOKEN"] == "ghs_fa_bot"


def test_unattended_run_tick_wires_fa_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_tokens: list[str | None] = []

    class FakeProvider:
        def __init__(self, repos: Any, *, gh_token: str | None = None) -> None:
            captured_tokens.append(gh_token)

    class FakeCtx:
        def __enter__(self) -> "FakeCtx":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeService:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def tick(self) -> UnattendedTickResult:
            return UnattendedTickResult(action=UnattendedTickAction.IDLE_EMPTY_QUEUE)

    monkeypatch.setattr(unattended_main, "mint_fa_github_token", lambda: "ghs_tick_token")
    monkeypatch.setattr(unattended_main, "GitHubIssueProvider", FakeProvider)
    monkeypatch.setattr(unattended_main, "_build_runtime", lambda cfg: FakeCtx())
    monkeypatch.setattr(unattended_main, "HttpUnattendedRunsClient", lambda url, tok: FakeCtx())
    monkeypatch.setattr(unattended_main, "UnattendedDispatcherService", FakeService)

    cfg = UnattendedConfig(
        repos=["org/repo"],
        provider=AgentProvider.ANTIGRAVITY,
        model=AntigravityModel.GEMINI_4_NEON,
        effort=UnattendedEffort.MEDIUM,
        project_id="proj-1",
    )
    result = unattended_main.run_tick(cfg, server_url="https://taskmill.dev", token="fa-tok")

    assert result.action is UnattendedTickAction.IDLE_EMPTY_QUEUE
    assert captured_tokens == ["ghs_tick_token"]


def test_unattended_run_returns_exit_error_on_github_app_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "unattended.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "repos": ["org/repo"],
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "effort": "medium",
                "project_id": "proj-1",
            }
        ),
        encoding="utf-8",
    )
    creds = FrontAgentCredentials(token_file=tmp_path / "front-agent.json")
    creds.save("fa-tok", "2099-01-01T00:00:00Z", server_url="https://taskmill.dev")
    monkeypatch.setattr(
        unattended_main,
        "mint_fa_github_token",
        lambda: (_ for _ in ()).throw(GithubAppError("broken fa app")),
    )

    code = unattended_main.run(["--config", str(cfg_path)], credentials=creds)

    assert code == unattended_main.EXIT_ERROR
    assert "broken fa app" in capsys.readouterr().err
