from pathlib import Path

import pytest

from taskmill_client.app.client.config import ClientSettings
from taskmill_client.app.fa.credentials import default_token_file
from taskmill_client.app.unattended.config import default_unattended_config_path
from taskmill_client.pkg.defaults import default_config_path, default_taskmill_home
from taskmill_client.pkg.fa_github_app import default_fa_github_app_path


def test_home_defaults_to_dot_taskmill_under_the_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    assert default_taskmill_home() == tmp_path / ".taskmill"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_override_is_ignored(
    blank: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TASKMILL_HOME", blank)

    assert default_taskmill_home() == tmp_path / ".taskmill"


def test_override_expands_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TASKMILL_HOME", "~/isolated")

    assert default_taskmill_home() == tmp_path / "isolated"


def test_every_state_path_follows_the_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home: Path = tmp_path / "qa-home"
    monkeypatch.setenv("HOME", str(tmp_path / "real-home"))
    monkeypatch.setenv("TASKMILL_HOME", str(home))
    settings: ClientSettings = ClientSettings()

    assert default_config_path() == home / "client" / "config.yaml"
    assert settings.sandbox_root == home / "client" / "sandbox"
    assert settings.agent_keys_dir == home / "client" / "agent-keys"
    assert settings.log_file == home / "client" / "client.log"
    assert default_token_file() == home / "front-agent" / "credentials.json"
    assert default_unattended_config_path() == home / "unattended" / "config.yaml"
    assert default_fa_github_app_path() == home / "front-agent" / "github-app.yaml"
