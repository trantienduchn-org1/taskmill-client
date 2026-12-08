import argparse
import logging
import logging.handlers
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from taskmill_client.app.client import main as client_main
from taskmill_client.app.client.config import ClientSettings


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    root: logging.Logger = logging.getLogger()
    handlers: list[logging.Handler] = root.handlers[:]
    level: int = root.level
    httpx_level: int = logging.getLogger("httpx").level
    httpcore_level: int = logging.getLogger("httpcore").level
    root.handlers.clear()
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(httpx_level)
    logging.getLogger("httpcore").setLevel(httpcore_level)


def only_root_handler() -> logging.Handler:
    handlers: list[logging.Handler] = logging.getLogger().handlers
    assert len(handlers) == 1
    return handlers[0]


def test_configure_logging_should_rotate_the_file_at_10_mb_keeping_five_files(
    tmp_path: Path,
) -> None:
    # Execute
    client_main.configure_logging(tmp_path / "client.log")

    # Assert
    handler: logging.Handler = only_root_handler()
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert (handler.maxBytes, handler.backupCount) == (10 * 1024 * 1024, 4)


def test_configure_logging_should_create_the_missing_parent_directory(tmp_path: Path) -> None:
    # Execute
    client_main.configure_logging(tmp_path / "logs" / "client.log")
    logging.getLogger("taskmill.client").info("hello")

    # Assert
    assert "hello" in (tmp_path / "logs" / "client.log").read_text()


def test_configure_logging_should_log_to_stderr_only_when_no_file_is_given() -> None:
    # Execute
    client_main.configure_logging(None)

    # Assert
    handler: logging.Handler = only_root_handler()
    assert type(handler) is logging.StreamHandler


def test_run_command_should_log_to_the_configured_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    log_file: Path = tmp_path / "client.log"
    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path, log_file=log_file)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    monkeypatch.setattr(client_main, "run_manager_command", _return_none)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)

    # Execute
    client_main.run_client_command(argparse.Namespace(command="up", foreground=True))

    # Assert
    assert isinstance(only_root_handler(), logging.handlers.RotatingFileHandler)


def test_run_command_in_tty_should_mirror_logs_to_stderr_and_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    log_file: Path = tmp_path / "client.log"
    settings: ClientSettings = ClientSettings(sandbox_root=tmp_path, log_file=log_file)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    monkeypatch.setattr(client_main, "run_manager_command", _return_none)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    # Execute
    client_main.run_client_command(argparse.Namespace(command="up", foreground=True))

    # Assert
    handlers = logging.getLogger().handlers
    assert len(handlers) == 2
    assert isinstance(handlers[0], logging.handlers.RotatingFileHandler)
    assert type(handlers[1]) is logging.StreamHandler


def test_daemon_command_should_keep_logging_to_stderr_when_log_file_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    settings: ClientSettings = ClientSettings(log_file=tmp_path / "client.log")
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    monkeypatch.setattr(client_main, "daemon_command", _return_none)

    # Execute
    client_main.run_client_command(
        argparse.Namespace(command="admin", admin_command="daemon", agent="dev-1")
    )

    # Assert
    assert type(only_root_handler()) is logging.StreamHandler
    assert not (tmp_path / "client.log").exists()


def test_configure_logging_should_silence_httpx_and_httpcore_info_logs(tmp_path: Path) -> None:
    # Setup
    log_file: Path = tmp_path / "client.log"

    # Execute
    client_main.configure_logging(log_file)
    logging.getLogger("httpx").info("HTTP Request: GET /api/agent-daemon/requests")
    logging.getLogger("httpcore").info("connect_tcp.started")
    logging.getLogger("httpx").warning("httpx warn")
    logging.getLogger("taskmill.client").info("client started")

    # Assert
    content: str = log_file.read_text(encoding="utf-8")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    assert "client started" in content
    assert "httpx warn" in content
    assert "HTTP Request: GET" not in content
    assert "connect_tcp.started" not in content


async def _return_none(*args: object) -> None:
    return None
