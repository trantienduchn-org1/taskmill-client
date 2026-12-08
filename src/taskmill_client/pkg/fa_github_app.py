from dataclasses import dataclass
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from taskmill_client.pkg.defaults import default_front_agent_home
from taskmill_client.pkg.github_app import GithubAppError, mint_installation_token

FA_GITHUB_APP_FILENAME: str = "github-app.yaml"
_ALLOWED_FA_CONFIG_KEYS: frozenset[str] = frozenset({"app_id", "key_path"})


@dataclass(frozen=True)
class FrontAgentGithubAppConfig:
    """Local Front Agent GitHub App credentials stored outside the worker client config."""

    app_id: int
    key_path: Path


def default_fa_github_app_dir() -> Path:
    return default_front_agent_home()


def default_fa_github_app_path() -> Path:
    return default_fa_github_app_dir() / FA_GITHUB_APP_FILENAME


def ensure_fa_config_path_writable(path: Path | None = None) -> Path:
    """Validate that `path` does not contain non-FA config keys (such as a worker `config.yaml`).

    Call before creating a GitHub App so a bad `--config` target fails before any remote side
    effects.
    """
    target: Path = path if path is not None else default_fa_github_app_path()
    if target.exists():
        try:
            existing = yaml.safe_load(target.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise GithubAppError(f"cannot read existing file {target}: {error}") from error
        if existing is not None and (
            not isinstance(existing, dict) or not set(existing).issubset(_ALLOWED_FA_CONFIG_KEYS)
        ):
            raise GithubAppError(
                f"refusing to overwrite non-Front-Agent config {target}; "
                f"pass a dedicated path such as {default_fa_github_app_path()}"
            )
    return target


def load_fa_github_app(path: Path | None = None) -> FrontAgentGithubAppConfig | None:
    """Load local Front Agent GitHub App config.

    Returns `None` when the file does not exist (no FA bot configured). Raises `GithubAppError`
    when the file exists but is malformed or points to a missing key (fail closed).
    """
    target: Path = path if path is not None else default_fa_github_app_path()
    if not target.exists():
        return None
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise GithubAppError(
            f"cannot read Front Agent GitHub App config {target}: {error}"
        ) from error
    if not isinstance(raw, dict):
        raise GithubAppError(f"invalid Front Agent GitHub App config {target}: expected a mapping")
    app_id = raw.get("app_id")
    key_path_raw = raw.get("key_path")
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id <= 0:
        raise GithubAppError(
            f"invalid Front Agent GitHub App config {target}: app_id must be a positive integer"
        )
    if not isinstance(key_path_raw, str) or not key_path_raw.strip():
        raise GithubAppError(
            f"invalid Front Agent GitHub App config {target}: key_path must be a non-empty path"
        )
    key_path = Path(key_path_raw).expanduser()
    if not key_path.is_file():
        raise GithubAppError(f"Front Agent GitHub App key not found: {key_path}")
    return FrontAgentGithubAppConfig(app_id=app_id, key_path=key_path)


def save_fa_github_app(app_id: int, key_path: Path, path: Path | None = None) -> Path:
    """Persist Front Agent GitHub App `app_id` and `key_path` to `path`."""
    target: Path = ensure_fa_config_path_writable(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"app_id": app_id, "key_path": str(key_path)}
    target.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return target


def mint_fa_github_token(path: Path | None = None) -> str | None:
    """Mint an installation token for the configured Front Agent GitHub App, or return `None`
    when no Front Agent GitHub App config exists. Raises `GithubAppError` on any error."""
    cfg: FrontAgentGithubAppConfig | None = load_fa_github_app(path)
    if cfg is None:
        return None
    try:
        token, _, _ = mint_installation_token(cfg.app_id, cfg.key_path)
        return token
    except GithubAppError:
        raise
    except Exception as error:
        raise GithubAppError(
            f"couldn't mint a token for Front Agent GitHub App {cfg.app_id}: "
            f"{type(error).__name__}: {error}"
        ) from error
