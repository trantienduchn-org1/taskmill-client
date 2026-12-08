import json
import os
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from taskmill_client.app.fa.api import CliError
from taskmill_client.pkg.defaults import (
    DEFAULT_SERVER_URL,
    default_config_path,
    default_front_agent_home,
)
from taskmill_client.pkg.key_pair import write_pem_atomic_0600
from taskmill_client.pkg.server_url import validate_server_url

DEFAULT_URL: str = DEFAULT_SERVER_URL
URL_ENV: str = "TASKMILL_URL"
TOKEN_ENV: str = "TASKMILL_TOKEN"


def default_token_file() -> Path:
    return default_front_agent_home() / "credentials.json"


def default_client_config_file() -> Path:
    return default_config_path()


class FrontAgentCredentials:
    """Where `taskmill-fa` finds the server URL and front-agent token."""

    def __init__(
        self,
        token_file: Path | None = None,
        client_config_file: Path | None = None,
    ) -> None:
        self._token_file = token_file if token_file is not None else default_token_file()
        self._client_config_file = (
            client_config_file if client_config_file is not None else default_client_config_file()
        )

    def server_url(self, flag: str | None) -> str:
        """Resolve server URL:
        --url -> $TASKMILL_URL -> saved login URL -> client config -> default."""
        resolved: str = (
            flag
            or os.environ.get(URL_ENV)
            or self._saved_server_url()
            or self._client_config_server_url()
            or DEFAULT_URL
        )
        try:
            return validate_server_url(resolved)
        except ValueError as error:
            raise CliError(str(error)) from error

    def _saved_server_url(self) -> str | None:
        if not self._token_file.exists():
            return None
        try:
            data = json.loads(self._token_file.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if isinstance(data, dict):
            url = data.get("server_url")
            if isinstance(url, str) and url.strip():
                return url.strip()
        return None

    def _client_config_server_url(self) -> str | None:
        if not self._client_config_file.is_file():
            return None
        try:
            data = yaml.safe_load(self._client_config_file.read_text())
        except (OSError, yaml.YAMLError):
            return None
        if isinstance(data, dict):
            url = data.get("server")
            if isinstance(url, str) and url.strip():
                return url.strip()
        return None

    def token(self) -> str:
        from_env: str | None = os.environ.get(TOKEN_ENV)
        if from_env:
            return from_env
        if not self._token_file.exists():
            raise CliError(f"not logged in: run `taskmill-fa login` or set {TOKEN_ENV}")
        return str(json.loads(self._token_file.read_text())["token"])

    def save(self, token: str, expires_at: str, server_url: str | None = None) -> None:
        payload: dict[str, str] = {"token": token, "expires_at": expires_at}
        if server_url:
            payload["server_url"] = server_url
        write_pem_atomic_0600(self._token_file, json.dumps(payload))
