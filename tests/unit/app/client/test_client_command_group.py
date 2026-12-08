import subprocess
import sys
from pathlib import Path

import pytest

from taskmill_client.app.client.client_process import (
    FORCEFUL_STOP_TIMEOUT_SECONDS,
    GRACEFUL_STOP_TIMEOUT_SECONDS,
    StopMode,
)
from taskmill_client.app.client.command_line import build_client_parser
from taskmill_client.app.fa.main import build_fa_parser

CLIENT_MODULE = "taskmill_client.app.client.main"


def test_up_parses_with_the_clients_own_flags() -> None:
    args = build_client_parser().parse_args(
        ["up", "--foreground", "--config", "client.yaml", "--server", "http://board"]
    )

    assert (args.command, args.foreground) == ("up", True)
    assert args.config == Path("client.yaml")
    assert args.server == "http://board"


def test_down_defaults_to_gracefully_with_1800s_and_forcefully_with_30s() -> None:
    parser = build_client_parser()

    default_args = parser.parse_args(["down"])
    assert default_args.command == "down"
    assert default_args.mode is StopMode.GRACEFULLY
    assert default_args.timeout is None
    assert default_args.mode.resolve_timeout(default_args.timeout) == GRACEFUL_STOP_TIMEOUT_SECONDS
    assert GRACEFUL_STOP_TIMEOUT_SECONDS == 1800

    forceful_args = parser.parse_args(["down", "--mode", "forcefully"])
    assert forceful_args.mode is StopMode.FORCEFULLY
    assert forceful_args.timeout is None
    assert (
        forceful_args.mode.resolve_timeout(forceful_args.timeout) == FORCEFUL_STOP_TIMEOUT_SECONDS
    )
    assert FORCEFUL_STOP_TIMEOUT_SECONDS == 30


def test_down_explicit_timeout_overrides_mode_defaults_and_rejects_unknown_mode() -> None:
    parser = build_client_parser()

    graceful_override = parser.parse_args(["down", "--timeout", "45"])
    assert graceful_override.mode is StopMode.GRACEFULLY
    assert graceful_override.timeout == 45.0
    assert graceful_override.mode.resolve_timeout(graceful_override.timeout) == 45.0

    forceful_override = parser.parse_args(["down", "--mode", "forcefully", "--timeout", "5"])
    assert forceful_override.mode is StopMode.FORCEFULLY
    assert forceful_override.timeout == 5.0
    assert forceful_override.mode.resolve_timeout(forceful_override.timeout) == 5.0

    with pytest.raises(SystemExit) as exit_:
        parser.parse_args(["down", "--mode", "invalid"])
    assert exit_.value.code == 2


def test_admin_key_rotate_parses_the_agent() -> None:
    args = build_client_parser().parse_args(["admin", "key", "rotate", "dev-1"])

    assert (args.command, args.admin_command, args.key_command, args.agent) == (
        "admin",
        "key",
        "rotate",
        "dev-1",
    )


def test_client_parser_rejects_front_agent_flags_and_legacy_subcommands() -> None:
    parser = build_client_parser()

    for argv in (["up", "--json"], ["client", "run"], ["plan", "wait", "PL-1"], ["ask", "answer"]):
        with pytest.raises(SystemExit) as exit_:
            parser.parse_args(argv)
        assert exit_.value.code == 2


def test_fa_parser_rejects_client_subcommands() -> None:
    parser = build_fa_parser()

    for argv in (["client", "run"], ["up"], ["down"], ["admin", "daemon", "--agent", "dev-1"]):
        with pytest.raises(SystemExit) as exit_:
            parser.parse_args(argv)
        assert exit_.value.code == 2


def test_front_agent_commands_do_not_load_the_client() -> None:
    code = (
        "import sys\n"
        "from taskmill_client.app.fa.main import build_fa_parser\n"
        "build_fa_parser().parse_args(['plan', 'wait', 'PL-1'])\n"
        f"print('{CLIENT_MODULE}' in sys.modules)\n"
    )

    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout

    assert out.strip() == "False"


def test_run_client_command_falls_back_to_error_type_for_empty_http_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    import httpx

    from taskmill_client.app.client import main as client_main
    from taskmill_client.app.client.client_process import ClientCommandError

    monkeypatch.setattr(
        client_main, "_dispatch", lambda _args: (_ for _ in ()).throw(httpx.ReadTimeout(""))
    )
    with pytest.raises(SystemExit) as exit_:
        client_main.run_client_command(argparse.Namespace())
    assert exit_.value.code == 1
    assert capsys.readouterr().err == "ReadTimeout\n"

    monkeypatch.setattr(
        client_main, "_dispatch", lambda _args: (_ for _ in ()).throw(ClientCommandError(""))
    )
    with pytest.raises(SystemExit) as silent_exit:
        client_main.run_client_command(argparse.Namespace())
    assert silent_exit.value.code == 1
    assert capsys.readouterr().err == ""
