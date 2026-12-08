import os
from pathlib import Path

DEFAULT_SERVER_URL: str = "https://taskmill.dev"


TASKMILL_HOME_ENV: str = "TASKMILL_HOME"


def default_taskmill_home() -> Path:
    """The client's state folder: `$TASKMILL_HOME` when set (an isolated stack, such as a QA
    run), else `~/.taskmill`. Runtimes keep their logins under the real home either way."""
    override: str = os.environ.get(TASKMILL_HOME_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".taskmill"


def default_client_home() -> Path:
    """The worker client's own folder: config, sandbox, agent keys, log."""
    return default_taskmill_home() / "client"


def default_front_agent_home() -> Path:
    """The Front Agent's own folder: login token and GitHub App credentials."""
    return default_taskmill_home() / "front-agent"


def default_config_path() -> Path:
    return default_client_home() / "config.yaml"


def default_skills_path() -> Path:
    """Default local skills directory: `${TASKMILL_HOME:-~/.taskmill}/skills`."""
    return default_taskmill_home() / "skills"
