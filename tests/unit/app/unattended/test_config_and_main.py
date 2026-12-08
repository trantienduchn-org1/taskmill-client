import json
from pathlib import Path

import pytest

from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.unattended import main as unattended_main
from taskmill_client.app.unattended.config import (
    AntigravityModel,
    UnattendedConfig,
    UnattendedConfigError,
    UnattendedEffort,
    load_unattended_config,
)
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.service.unattended_dispatcher_service import (
    UnattendedTickAction,
    UnattendedTickResult,
)


def test_load_unattended_config_applies_defaults(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("repos:\n  - acme/widget\n", encoding="utf-8")

    cfg = load_unattended_config(cfg_file)
    assert cfg.repos == ["acme/widget"]
    assert cfg.provider is AgentProvider.ANTIGRAVITY
    assert cfg.model is AntigravityModel.GEMINI_4_NEON
    assert cfg.effort is UnattendedEffort.MEDIUM
    assert cfg.antigravity_model_id() == "gemini-4-neon-medium"
    assert cfg.max_run_age_minutes == 120
    assert cfg.project_id is None
    assert cfg.prompt_file is None
    assert cfg.load_prompt_template() is None


def test_load_unattended_config_loads_and_validates_prompt_file(tmp_path: Path) -> None:
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text(
        "/front-agent-unattended\nRun {run_id}: {source_ref} {title} {source_url} {plan_key}\n",
        encoding="utf-8",
    )
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("repos:\n  - acme/widget\nprompt_file: prompt.md\n", encoding="utf-8")

    cfg = load_unattended_config(cfg_file)
    assert cfg.prompt_file == prompt_path.resolve()
    assert cfg.load_prompt_template() == prompt_path.read_text(encoding="utf-8")


def test_load_unattended_config_rejects_invalid_prompt_file(tmp_path: Path) -> None:
    missing_cfg = tmp_path / "missing_prompt.yaml"
    missing_cfg.write_text("repos:\n  - acme/widget\nprompt_file: nope.md\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="prompt_file not found"):
        load_unattended_config(missing_cfg)

    blank_cfg = tmp_path / "blank_prompt.yaml"
    blank_cfg.write_text("repos:\n  - acme/widget\nprompt_file: '   '\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="prompt_file"):
        load_unattended_config(blank_cfg)

    bad_var_prompt = tmp_path / "bad_var.md"
    bad_var_prompt.write_text("Hello {unknown_var}", encoding="utf-8")
    bad_var_cfg = tmp_path / "bad_var.yaml"
    bad_var_cfg.write_text("repos:\n  - acme/widget\nprompt_file: bad_var.md\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="unknown prompt template variable"):
        load_unattended_config(bad_var_cfg)


def test_load_unattended_config_accepts_optional_fields_case_insensitively(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        (
            "repos:\n  - acme/widget\n"
            "provider: Antigravity\n"
            "model: Claude-Opus-5-5\n"
            "effort: HIGH\n"
            "max_run_age_minutes: 60\n"
            "project_id: proj-1\n"
        ),
        encoding="utf-8",
    )

    cfg = load_unattended_config(cfg_file)
    assert cfg.repos == ["acme/widget"]
    assert cfg.provider is AgentProvider.ANTIGRAVITY
    assert cfg.model is AntigravityModel.CLAUDE_OPUS_5_5
    assert cfg.effort is UnattendedEffort.HIGH
    assert cfg.antigravity_model_id() == "claude-opus-5-5-high"
    assert cfg.max_run_age_minutes == 60
    assert cfg.project_id == "proj-1"


def test_load_unattended_config_rejects_invalid_provider_model_and_effort(tmp_path: Path) -> None:
    bad_provider = tmp_path / "bad_provider.yaml"
    bad_provider.write_text("repos:\n  - acme/widget\nprovider: openai\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="provider"):
        load_unattended_config(bad_provider)

    bad_model = tmp_path / "bad_model.yaml"
    bad_model.write_text("repos:\n  - acme/widget\nmodel: pro\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="model"):
        load_unattended_config(bad_model)

    bad_effort = tmp_path / "bad_effort.yaml"
    bad_effort.write_text("repos:\n  - acme/widget\neffort: ultra\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="effort"):
        load_unattended_config(bad_effort)

    bad_pair = tmp_path / "bad_pair.yaml"
    bad_pair.write_text(
        "repos:\n  - acme/widget\nmodel: claude-opus-5-5\neffort: xhigh\n",
        encoding="utf-8",
    )
    with pytest.raises(UnattendedConfigError, match="not supported for model"):
        load_unattended_config(bad_pair)

    bad_oss_pair = tmp_path / "bad_oss_pair.yaml"
    bad_oss_pair.write_text(
        "repos:\n  - acme/widget\nmodel: gpt-oss-120b\neffort: high\n",
        encoding="utf-8",
    )
    with pytest.raises(UnattendedConfigError, match="not supported for model"):
        load_unattended_config(bad_oss_pair)


def test_load_unattended_config_rejects_missing_or_invalid_files(tmp_path: Path) -> None:
    with pytest.raises(UnattendedConfigError, match="not found"):
        load_unattended_config(tmp_path / "missing.yaml")

    bad_repo = tmp_path / "bad_repo.yaml"
    bad_repo.write_text("repos:\n  - invalid-repo\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="invalid repo"):
        load_unattended_config(bad_repo)

    blank_project = tmp_path / "blank_project.yaml"
    blank_project.write_text("repos:\n  - acme/widget\nproject_id: '   '\n", encoding="utf-8")
    with pytest.raises(UnattendedConfigError, match="project_id"):
        load_unattended_config(blank_project)

    for removed_key in ("workspace: /tmp/ws", "lease_seconds: 600", "unknown_key: 1"):
        extra_field = tmp_path / f"extra_{removed_key.split(':')[0]}.yaml"
        extra_field.write_text(f"repos:\n  - acme/widget\n{removed_key}\n", encoding="utf-8")
        with pytest.raises(UnattendedConfigError, match=removed_key.split(":")[0]):
            load_unattended_config(extra_field)


def test_cli_runs_single_invocation_with_text_and_json_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("repos:\n  - acme/widget\nproject_id: proj-1\n", encoding="utf-8")
    token_file = tmp_path / "front-agent.json"
    token_file.write_text(
        json.dumps({"token": "fa-token", "server_url": "https://tms.local"}),
        encoding="utf-8",
    )
    creds = FrontAgentCredentials(token_file=token_file, client_config_file=tmp_path / "none.yaml")

    seen: list[tuple[UnattendedConfig, str, str]] = []

    def fake_run_tick(
        config: UnattendedConfig, *, server_url: str, token: str
    ) -> UnattendedTickResult:
        seen.append((config, server_url, token))
        return UnattendedTickResult(
            action=UnattendedTickAction.CLAIMED_AND_STARTED,
            started_run_id=7,
            source_ref="github:acme/widget#1",
            session_id="conv-7",
        )

    monkeypatch.setattr(unattended_main, "run_tick", fake_run_tick)

    code = unattended_main.run(["--config", str(cfg_file)], credentials=creds)
    assert code == 0
    out = capsys.readouterr().out.strip()
    assert "action=claimed_and_started" in out
    assert "run_id=7" in out
    assert seen[0][1] == "https://tms.local"
    assert seen[0][2] == "fa-token"

    code_json = unattended_main.run(["--config", str(cfg_file), "--json"], credentials=creds)
    assert code_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["action"] == "claimed_and_started"
    assert parsed["started_run_id"] == 7


@pytest.mark.parametrize("unsupported_provider", ["claude", "codex"])
def test_cli_stops_with_not_supported_for_non_antigravity_provider(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    unsupported_provider: str,
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"repos:\n  - acme/widget\nprovider: {unsupported_provider}\nproject_id: proj-1\n",
        encoding="utf-8",
    )
    token_file = tmp_path / "front-agent.json"
    token_file.write_text(
        json.dumps({"token": "fa-token", "server_url": "https://tms.local"}),
        encoding="utf-8",
    )
    creds = FrontAgentCredentials(token_file=token_file, client_config_file=tmp_path / "none.yaml")

    code = unattended_main.run(["--config", str(cfg_file)], credentials=creds)
    assert code == 1
    err = capsys.readouterr().err
    assert "not supported" in err
    assert unsupported_provider in err


def test_cli_returns_exit_error_on_missing_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    creds = FrontAgentCredentials(
        token_file=tmp_path / "missing.json", client_config_file=tmp_path / "none.yaml"
    )
    code = unattended_main.run(["--config", str(tmp_path / "nope.yaml")], credentials=creds)
    assert code == 1
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize("remote_http_url", ["http://tms.local", "http://taskmill.dev"])
@pytest.mark.parametrize("source", ["saved", "env"])
def test_cli_should_return_exit_error_when_server_url_is_remote_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    remote_http_url: str,
) -> None:
    # Setup
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("repos:\n  - acme/widget\nproject_id: proj-1\n", encoding="utf-8")
    token_file = tmp_path / "front-agent.json"
    saved_url = remote_http_url if source == "saved" else "https://tms.local"
    token_file.write_text(
        json.dumps({"token": "fa-token", "server_url": saved_url}),
        encoding="utf-8",
    )
    monkeypatch.delenv("TASKMILL_URL", raising=False)
    if source == "env":
        monkeypatch.setenv("TASKMILL_URL", remote_http_url)

    creds = FrontAgentCredentials(token_file=token_file, client_config_file=tmp_path / "none.yaml")
    called: list[str] = []

    def spy_run_tick(
        config: UnattendedConfig, *, server_url: str, token: str
    ) -> UnattendedTickResult:
        called.append(server_url)
        raise AssertionError("run_tick must not be called")

    monkeypatch.setattr(unattended_main, "run_tick", spy_run_tick)

    # Execute
    code: int = unattended_main.run(["--config", str(cfg_file)], credentials=creds)

    # Assert
    assert code == 1
    assert "error:" in capsys.readouterr().err
    assert called == []
