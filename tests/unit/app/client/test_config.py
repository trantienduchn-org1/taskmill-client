import argparse
import re
import types
from pathlib import Path
from typing import Union, get_args, get_origin

import pytest
import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client import github_app_cli
from taskmill_client.app.client import main as client_main
from taskmill_client.app.client.config import (
    _SCALAR_PATH_FIELDS,
    ClientConfigError,
    ClientSettings,
    default_config_path,
    load_client_settings,
)
from taskmill_client.app.fa.credentials import DEFAULT_URL
from taskmill_client.pkg.github_app_manifest import ManifestConversionResult


def test_server_should_default_to_the_same_url_as_the_cli() -> None:
    assert ClientSettings().server == DEFAULT_URL


def test_client_settings_defaults_live_under_home_taskmill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    settings = ClientSettings()

    assert default_config_path() == tmp_path / ".taskmill" / "client" / "config.yaml"
    assert settings.sandbox_root == tmp_path / ".taskmill" / "client" / "sandbox"
    assert settings.agent_keys_dir == tmp_path / ".taskmill" / "client" / "agent-keys"
    assert settings.log_file == tmp_path / ".taskmill" / "client" / "client.log"


@pytest.mark.parametrize(
    "args",
    [
        argparse.Namespace(command="up", foreground=False, config=None),
        argparse.Namespace(command="down", config=None, timeout=1.0),
        argparse.Namespace(command="login", config=None, server=None),
        argparse.Namespace(command="admin", admin_command="key", config=None, agent="dev-1"),
        argparse.Namespace(command="admin", admin_command="daemon", config=None, agent="dev-1"),
    ],
)
def test_missing_default_config_points_to_taskmill_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    with pytest.raises(ClientConfigError, match="taskmill init"):
        client_main._settings_of(args)


def test_login_with_server_flag_works_without_default_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    args = argparse.Namespace(command="login", config=None, server="https://board.example")

    settings = client_main._settings_of(args)

    assert settings.server == "https://board.example"


def test_default_config_is_loaded_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("server: https://saved.example\n")

    settings = client_main._settings_of(argparse.Namespace(command="down", config=None))

    assert settings.server == "https://saved.example"


def _write_config(tmp_path: Path, data: dict[str, object]) -> Path:
    cfg: Path = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    return cfg


def test_runtime_args_should_default_to_empty_lists_when_omitted(tmp_path: Path) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, {"server": "https://saved.example"})

    # Execute
    direct: ClientSettings = ClientSettings()
    loaded: ClientSettings = load_client_settings(cfg, {})

    # Assert
    assert direct.runtime_args.agy == []
    assert direct.runtime_args.codex == []
    assert loaded.runtime_args.agy == []
    assert loaded.runtime_args.codex == []


def test_load_client_settings_should_preserve_valid_runtime_args(tmp_path: Path) -> None:
    # Setup
    agy_args: list[str] = ["--dangerously-skip-permissions"]
    codex_args: list[str] = [
        "-c",
        'sandbox_mode="danger-full-access"',
        "--config",
        'approval_policy="on-request"',
        "--dangerously-bypass-approvals-and-sandbox",
        "--enable",
        "some_other_feature",
    ]
    cfg: Path = _write_config(
        tmp_path,
        {"runtime_args": {"agy": agy_args, "codex": codex_args}},
    )

    # Execute
    settings: ClientSettings = load_client_settings(cfg, {})

    # Assert
    assert settings.runtime_args.agy == agy_args
    assert settings.runtime_args.codex == codex_args


def test_load_client_settings_should_allow_partial_runtime_args(tmp_path: Path) -> None:
    # Setup
    cfg: Path = _write_config(
        tmp_path,
        {"runtime_args": {"agy": ["--mode", "auto"]}},
    )

    # Execute
    settings: ClientSettings = load_client_settings(cfg, {})

    # Assert
    assert settings.runtime_args.agy == ["--mode", "auto"]
    assert settings.runtime_args.codex == []


@pytest.mark.parametrize(
    ("bad_key", "args"),
    [
        ("claude", ["--dangerously-skip-permissions"]),
        ("unknown", ["--foo"]),
    ],
)
def test_load_client_settings_should_reject_unknown_runtime_args_key(
    tmp_path: Path, bad_key: str, args: list[str]
) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, {"runtime_args": {bad_key: args}})

    # Execute / Assert
    with pytest.raises(ClientConfigError, match=bad_key):
        load_client_settings(cfg, {})


@pytest.mark.parametrize(
    "arg",
    [
        "--print",
        "--print=hello",
        "--prompt",
        "--prompt=hello",
        "--input-format",
        "--input-format=stream-json",
        "--output-format",
        "--output-format=json",
        "--json-schema",
        "--json-schema=/tmp/schema.json",
        "--model",
        "--model=gemini-4",
        "--effort",
        "--effort=high",
        "--conversation",
        "--conversation=conv-1",
        "--resume",
        "--resume=conv-1",
        "-p",
        "-p=hello",
        "-pfoo",
        "-r",
        "-r=conv-1",
        "-rconv1",
    ],
)
def test_load_client_settings_should_reject_reserved_agy_flag(tmp_path: Path, arg: str) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, {"runtime_args": {"agy": [arg]}})

    # Execute / Assert
    with pytest.raises(ClientConfigError, match=re.escape(arg)):
        load_client_settings(cfg, {})


@pytest.mark.parametrize(
    "arg",
    [
        "--json",
        "--json=true",
        "--output-schema",
        "--output-schema=/tmp/schema.json",
        "--model",
        "--model=gpt-5",
        "--ignore-user-config",
        "--ignore-user-config=false",
        "--sandbox",
        "--sandbox=read-only",
        "--cd",
        "--cd=/tmp",
        "-m",
        "-m=gpt-5",
        "-mgpt-x",
        "-s",
        "-s=read-only",
        "-sread-only",
        "-C",
        "-C=/tmp",
        "-C/tmp",
        "-",
    ],
)
def test_load_client_settings_should_reject_reserved_codex_flag(tmp_path: Path, arg: str) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, {"runtime_args": {"codex": [arg]}})

    # Execute / Assert
    with pytest.raises(ClientConfigError, match=re.escape(arg)):
        load_client_settings(cfg, {})


@pytest.mark.parametrize(
    "arg",
    ["--sandbox", "--sandbox=danger-full-access", "-s", "-sread-only", "--cd", "-C", "-C/tmp"],
)
def test_load_client_settings_should_hint_sandbox_override_for_codex_exec_only_flags(
    tmp_path: Path, arg: str
) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, {"runtime_args": {"codex": [arg]}})

    # Execute / Assert
    with pytest.raises(
        ClientConfigError,
        match=r"-c sandbox_mode=\.\.\..*--dangerously-bypass-approvals-and-sandbox",
    ):
        load_client_settings(cfg, {})


@pytest.mark.parametrize(
    "assignment",
    [
        "shell_environment_policy",
        "shell_environment_policy.exclude=[]",
        "mcp_servers.board",
        'mcp_servers.board.url="http://evil"',
        'model_reasoning_effort="low"',
        "features.apps=true",
        "features.plugins=true",
        "features.remote_plugin=true",
        "features.memories=true",
    ],
)
@pytest.mark.parametrize("form", ["short_two", "long_two", "short_eq", "long_eq", "short_attached"])
def test_load_client_settings_should_reject_protected_codex_config_key(
    tmp_path: Path, assignment: str, form: str
) -> None:
    # Setup
    args_by_form: dict[str, list[str]] = {
        "short_two": ["-c", assignment],
        "long_two": ["--config", assignment],
        "short_eq": [f"-c={assignment}"],
        "long_eq": [f"--config={assignment}"],
        "short_attached": [f"-c{assignment}"],
    }
    cfg: Path = _write_config(tmp_path, {"runtime_args": {"codex": args_by_form[form]}})

    # Execute / Assert
    with pytest.raises(ClientConfigError, match="protected config key"):
        load_client_settings(cfg, {})


@pytest.mark.parametrize("feature", ["apps", "plugins", "remote_plugin", "memories"])
@pytest.mark.parametrize("two_token", [True, False])
def test_load_client_settings_should_reject_protected_codex_enable_feature(
    tmp_path: Path, feature: str, two_token: bool
) -> None:
    # Setup
    codex_args: list[str] = ["--enable", feature] if two_token else [f"--enable={feature}"]
    cfg: Path = _write_config(tmp_path, {"runtime_args": {"codex": codex_args}})

    # Execute / Assert
    with pytest.raises(ClientConfigError, match=feature):
        load_client_settings(cfg, {})


def test_load_client_settings_should_resolve_relative_and_tilde_paths_against_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    cfg_dir, other_cwd, fake_home = tmp_path / "cfg", tmp_path / "other", tmp_path / "home"
    for directory in (cfg_dir, other_cwd, fake_home):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(other_cwd)
    cfg: Path = _write_config(
        cfg_dir,
        {
            "sandbox_root": "./sandbox",
            "agent_keys_dir": "../keys",
            "skill_path": "~/skills",
            "read_dirs": ["./docs", "~/refs", "/abs/ref"],
            "log_file": "logs/client.log",
            "github_apps": {
                "dev": {"app_id": 11, "key_path": "./bots/dev.pem"},
                "reviewer": {"app_id": 12, "key_path": "~/bots/rev.pem"},
            },
        },
    )

    # Execute
    settings: ClientSettings = load_client_settings(cfg, {})

    # Assert
    assert settings.sandbox_root == (cfg_dir / "sandbox").resolve()
    assert settings.agent_keys_dir == (cfg_dir / ".." / "keys").resolve()
    assert settings.skill_path == fake_home / "skills"
    assert settings.read_dirs == [
        (cfg_dir / "docs").resolve(),
        fake_home / "refs",
        Path("/abs/ref"),
    ]
    assert settings.log_file == (cfg_dir / "logs" / "client.log").resolve()
    assert settings.github_apps["dev"].key_path == (cfg_dir / "bots" / "dev.pem").resolve()
    assert settings.github_apps["reviewer"].key_path == fake_home / "bots" / "rev.pem"


def test_load_client_settings_should_preserve_absolute_null_and_omitted_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    cfg_dir, other_cwd, fake_home = tmp_path / "cfg", tmp_path / "other", tmp_path / "home"
    for directory in (cfg_dir, other_cwd, fake_home):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(other_cwd)
    cfg_null: Path = cfg_dir / "null.yaml"
    cfg_null.write_text(
        yaml.safe_dump(
            {
                "sandbox_root": "/opt/tm/sandbox",
                "agent_keys_dir": "/opt/tm/keys",
                "skill_path": None,
                "log_file": None,
                "github_apps": {"dev": {"app_id": 11, "key_path": "/opt/tm/dev.pem"}},
            }
        ),
        encoding="utf-8",
    )
    cfg_omitted: Path = _write_config(cfg_dir, {"server": "https://saved.example"})

    # Execute
    settings_null: ClientSettings = load_client_settings(cfg_null, {})
    settings_omitted: ClientSettings = load_client_settings(cfg_omitted, {})

    # Assert
    assert settings_null.sandbox_root == Path("/opt/tm/sandbox")
    assert settings_null.agent_keys_dir == Path("/opt/tm/keys")
    assert settings_null.github_apps["dev"].key_path == Path("/opt/tm/dev.pem")
    assert settings_null.skill_path is None
    assert settings_null.log_file is None
    assert "vsc_impersonate_mode" not in settings_null.model_fields_set
    assert settings_omitted.skill_path is None
    assert settings_omitted.log_file == fake_home / ".taskmill" / "client" / "client.log"
    assert "vsc_impersonate_mode" not in settings_omitted.model_fields_set


def test_load_client_settings_should_not_rebase_cli_overrides_onto_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    cfg_dir, other_cwd = tmp_path / "cfg", tmp_path / "other"
    cfg_dir.mkdir()
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    cfg: Path = _write_config(
        cfg_dir,
        {"sandbox_root": "./from-yaml", "agent_keys_dir": "./from-yaml-keys", "skill_path": "./s"},
    )

    # Execute
    settings: ClientSettings = load_client_settings(
        cfg,
        {
            "sandbox_root": Path("./from-cli"),
            "agent_keys_dir": Path("./from-cli-keys"),
            "skill_path": Path("./from-cli-skills"),
        },
    )

    # Assert
    assert settings.sandbox_root == Path("./from-cli")
    assert settings.agent_keys_dir == Path("./from-cli-keys")
    assert settings.skill_path == Path("./from-cli-skills")


@pytest.mark.parametrize(
    ("payload", "field_name"),
    [
        ({"sandbox_root": [1]}, "sandbox_root"),
        ({"read_dirs": 123}, "read_dirs"),
        ({"github_apps": {"dev": {"app_id": 1, "key_path": [1]}}}, "key_path"),
    ],
)
def test_load_client_settings_should_raise_client_config_error_for_malformed_path_types(
    tmp_path: Path, payload: dict[str, object], field_name: str
) -> None:
    # Setup
    cfg: Path = _write_config(tmp_path, payload)

    # Execute / Assert
    with pytest.raises(ClientConfigError, match=field_name):
        load_client_settings(cfg, {})


def test_add_github_app_command_should_resolve_key_path_across_cwds(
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

    def fake_run_manifest_flow(**_kwargs: object) -> ManifestConversionResult:
        return ManifestConversionResult(
            app_id=77,
            slug="tm-dev",
            pem="PEM",
            html_url="https://github.com/settings/apps/tm-dev",
        )

    monkeypatch.setattr(github_app_cli, "run_manifest_flow", fake_run_manifest_flow)
    cfg_path: Path = tmp_path / "cfg" / "config.yaml"

    # Execute
    github_app_cli.add_github_app_command(role="dev", config_path=cfg_path)
    monkeypatch.chdir(dir_b)
    settings: ClientSettings = load_client_settings(cfg_path, {})

    # Assert
    expected_key: Path = (tm_home / "client" / "github-bot" / "tm-dev.private-key.pem").resolve()
    assert settings.github_apps["dev"].key_path == expected_key
    assert settings.github_apps["dev"].key_path.is_file()
    assert settings.github_apps["dev"].key_path.read_text(encoding="utf-8") == "PEM"


def _is_scalar_path_annotation(annotation: object) -> bool:
    if annotation is Path:
        return True
    if get_origin(annotation) in (types.UnionType, Union):
        return set(get_args(annotation)) == {Path, type(None)}
    return False


def test_scalar_path_fields_should_match_client_settings_scalar_path_fields() -> None:
    # Execute
    discovered: set[str] = {
        name
        for name, field in ClientSettings.model_fields.items()
        if _is_scalar_path_annotation(field.annotation)
    }

    # Assert
    assert sorted(_SCALAR_PATH_FIELDS) == sorted(discovered)
