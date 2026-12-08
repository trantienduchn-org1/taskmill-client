from pathlib import Path

import pytest

from taskmill_client.app.fa.api import CliError
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import build_fa_parser


@pytest.mark.parametrize(
    "removed",
    ["create", "show", "edit", "revise", "release", "finish", "list", "link", "unlink"],
)
def test_plan_commands_that_are_one_api_call_should_not_exist(removed: str) -> None:
    with pytest.raises(SystemExit):
        build_fa_parser().parse_args(["plan", removed])


def test_the_kept_front_agent_commands_should_parse() -> None:
    parser = build_fa_parser()

    assert parser.parse_args(["login"]).command == "login"
    assert parser.parse_args(["plan", "wait", "TM-9"]).plan_command == "wait"
    assert parser.parse_args(["ask", "answer", "TM-9", "1", "--text", "yes"]).ask_command == (
        "answer"
    )


def test_missing_token_error_points_to_taskmill_fa_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASKMILL_TOKEN", raising=False)
    creds = FrontAgentCredentials(token_file=tmp_path / "missing.json")

    with pytest.raises(CliError, match="taskmill-fa login"):
        creds.token()


def test_fa_default_token_path_lives_in_home_taskmill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from taskmill_client.app.fa.credentials import default_token_file

    monkeypatch.setenv("HOME", str(tmp_path))

    assert default_token_file() == tmp_path / ".taskmill" / "front-agent" / "credentials.json"


def test_fa_server_url_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_file = tmp_path / ".taskmill" / "front-agent" / "credentials.json"
    client_cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    creds = FrontAgentCredentials(token_file=token_file, client_config_file=client_cfg)
    monkeypatch.delenv("TASKMILL_URL", raising=False)

    # 5. Default fallback
    assert creds.server_url(None) == "https://taskmill.dev"

    # 4. ~/.taskmill/client/config.yaml server
    client_cfg.parent.mkdir(parents=True, exist_ok=True)
    client_cfg.write_text("server: https://client-cfg.example\n")
    assert creds.server_url(None) == "https://client-cfg.example"

    # 3. Saved server_url in front-agent/credentials.json
    creds.save("tok", "2027-01-01T00:00:00Z", server_url="https://saved-fa.example")
    assert creds.server_url(None) == "https://saved-fa.example"

    # 2. $TASKMILL_URL env
    monkeypatch.setenv("TASKMILL_URL", "https://env.example")
    assert creds.server_url(None) == "https://env.example"

    # 1. --url flag wins
    assert creds.server_url("https://flag.example") == "https://flag.example"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://taskmill.dev",
        "http://tms.local",
        "http://localhost.evil.example",
        "ftp://taskmill.dev",
        "board.example",
    ],
)
@pytest.mark.parametrize("source", ["flag", "env", "saved", "client_config"])
def test_server_url_should_raise_cli_error_when_url_is_insecure_or_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    bad_url: str,
) -> None:
    # Setup
    token_file = tmp_path / ".taskmill" / "front-agent" / "credentials.json"
    client_cfg = tmp_path / ".taskmill" / "client" / "config.yaml"
    creds = FrontAgentCredentials(token_file=token_file, client_config_file=client_cfg)
    monkeypatch.delenv("TASKMILL_URL", raising=False)

    flag: str | None = None
    if source == "flag":
        flag = bad_url
    elif source == "env":
        monkeypatch.setenv("TASKMILL_URL", bad_url)
    elif source == "saved":
        creds.save("tok", "2027-01-01T00:00:00Z", server_url=bad_url)
    elif source == "client_config":
        client_cfg.parent.mkdir(parents=True, exist_ok=True)
        client_cfg.write_text(f"server: {bad_url}\n", encoding="utf-8")

    # Execute & Assert
    with pytest.raises(CliError):
        creds.server_url(flag)


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://taskmill.dev/", "https://taskmill.dev"),
        ("http://localhost:8000", "http://localhost:8000"),
        ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_server_url_should_accept_https_and_loopback_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_url: str,
    expected: str,
) -> None:
    # Setup
    creds = FrontAgentCredentials(
        token_file=tmp_path / "missing.json",
        client_config_file=tmp_path / "missing.yaml",
    )
    monkeypatch.delenv("TASKMILL_URL", raising=False)

    # Execute
    result: str = creds.server_url(raw_url)

    # Assert
    assert result == expected
