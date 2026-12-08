from pathlib import Path

import pytest

from taskmill_client.app.client.config import (
    ClientConfigError,
    ClientEnv,
    ClientSettings,
    MergeGateKind,
    RuntimeKind,
    load_client_settings,
)
from taskmill_client.core.domain.fleet import AgentProvider


def _load(tmp_path: Path, yaml_text: str) -> ClientSettings:
    config: Path = tmp_path / "config.yaml"
    config.write_text(yaml_text)
    return load_client_settings(config, {})


def test_defaults_are_prod_with_the_real_runtimes_and_merge_gate() -> None:
    settings = ClientSettings()

    assert settings.env is ClientEnv.PROD
    assert settings.runtimes == {}
    assert settings.merge_gate is MergeGateKind.REAL


def test_prod_refuses_a_scripted_runtime(tmp_path: Path) -> None:
    with pytest.raises(ClientConfigError, match=r"runtimes\.claude: scripted.*env: prod"):
        _load(tmp_path, "runtimes:\n  claude: scripted\n")


def test_prod_refuses_a_scripted_merge_gate(tmp_path: Path) -> None:
    with pytest.raises(ClientConfigError, match=r"merge_gate: scripted.*env: prod"):
        _load(tmp_path, "env: prod\nmerge_gate: scripted\n")


def test_prod_accepts_real_values_spelled_out(tmp_path: Path) -> None:
    settings = _load(tmp_path, "runtimes:\n  codex: real\nmerge_gate: real\n")

    assert settings.runtimes == {AgentProvider.CODEX: RuntimeKind.REAL}


def test_test_env_accepts_scripted_values(tmp_path: Path) -> None:
    settings = _load(
        tmp_path,
        "env: test\nserver: http://127.0.0.1:4000\n"
        "runtimes:\n  claude: scripted\n  codex: scripted\nmerge_gate: scripted\n",
    )

    assert settings.env is ClientEnv.TEST
    assert settings.runtimes == {
        AgentProvider.CLAUDE: RuntimeKind.SCRIPTED,
        AgentProvider.CODEX: RuntimeKind.SCRIPTED,
    }
    assert settings.merge_gate is MergeGateKind.SCRIPTED


def test_an_unknown_env_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ClientConfigError, match="env"):
        _load(tmp_path, "env: staging\n")


@pytest.mark.parametrize(
    "server", ["http://localhost:4000", "http://127.0.0.1:1", "http://[::1]:4000"]
)
def test_test_env_accepts_a_loopback_server(tmp_path: Path, server: str) -> None:
    assert _load(tmp_path, f"env: test\nserver: {server}\n").server == server


@pytest.mark.parametrize("server", ["https://board.example", "https://localhost.evil.example"])
def test_test_env_refuses_a_remote_server(tmp_path: Path, server: str) -> None:
    with pytest.raises(ClientConfigError, match="only runs against a local board"):
        _load(tmp_path, f"env: test\nserver: {server}\n")


def test_prod_accepts_a_remote_server(tmp_path: Path) -> None:
    assert _load(tmp_path, "server: https://board.example\n").env is ClientEnv.PROD


@pytest.mark.parametrize(
    "server",
    [
        "http://taskmill.dev",
        "http://localhost.evil.example",
        "http://10.0.0.5:4000",
        "ftp://taskmill.dev",
        "file:///etc/passwd",
        "board.example",
        "http://",
        "https://",
    ],
)
def test_load_client_settings_should_reject_remote_http_and_invalid_schemes(
    tmp_path: Path, server: str
) -> None:
    # Setup
    config: Path = tmp_path / "config.yaml"
    config.write_text(f"server: {server}\n")

    # Execute & Assert
    with pytest.raises(ClientConfigError, match=r"server:.*Invalid server URL"):
        load_client_settings(config, {})

    with pytest.raises(ClientConfigError, match=r"server:.*Invalid server URL"):
        load_client_settings(None, {"server": server})


@pytest.mark.parametrize(
    "server",
    [
        "https://taskmill.dev",
        "https://taskmill.dev/",
        "https://board.example:8443",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
    ],
)
def test_load_client_settings_should_accept_https_and_loopback_http_servers(
    tmp_path: Path, server: str
) -> None:
    # Execute
    settings = _load(tmp_path, f"server: {server}\n")

    # Assert
    assert settings.server == server.strip().rstrip("/")
