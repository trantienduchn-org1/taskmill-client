import logging
import webbrowser
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.config import ClientSettings
from taskmill_client.pkg.defaults import default_client_home
from taskmill_client.pkg.fa_github_app import (
    default_fa_github_app_dir,
    ensure_fa_config_path_writable,
    save_fa_github_app,
)
from taskmill_client.pkg.github_app_manifest import (
    ManifestConversionResult,
    installation_url,
    run_manifest_flow,
)
from taskmill_client.pkg.key_pair import write_pem_atomic_0600

logger = logging.getLogger("taskmill.client")

FRONT_AGENT_ROLE: str = "front_agent"


def default_bot_keys_dir() -> Path:
    """Return the default directory for worker bot GitHub App private keys."""
    return default_client_home() / "github-bot"


def validate_impersonation_apps(roles: set[str], settings: ClientSettings) -> None:
    """Enforce the two identity modes:
    - Personal mode (`vsc_impersonate_mode=False`): log a warning about display-only role badges
      and full personal `gh` token scope.
    - App mode (`vsc_impersonate_mode=True`): require every active fleet role to have an entry
      in `github_apps`, with a distinct `app_id` per role."""
    if not settings.vsc_impersonate_mode:
        if settings.github_apps and "vsc_impersonate_mode" not in settings.model_fields_set:
            raise ClientCommandError(
                "github_apps is configured, but vsc_impersonate_mode is not set; "
                "set `vsc_impersonate_mode: true` to use those GitHub Apps, "
                "or set `vsc_impersonate_mode: false` explicitly to run in personal mode."
            )
        logger.warning(
            "vsc_impersonate_mode is false (personal mode): agents use the host's `gh` "
            "credentials with your full GitHub scope, and role badges are display-only."
        )
        return

    seen_app_ids: dict[int, str] = {}
    for role, app in sorted(settings.github_apps.items()):
        other = seen_app_ids.get(app.app_id)
        if other is not None:
            raise ClientCommandError(
                f"github_apps.{role} and github_apps.{other} share app_id {app.app_id}; "
                "each role must have its own distinct GitHub App"
            )
        seen_app_ids[app.app_id] = role

    missing = sorted(r for r in roles if r not in settings.github_apps)
    if missing:
        cmds = ", ".join(f"`taskmill admin github-app add --role {r}`" for r in missing)
        raise ClientCommandError(
            f"vsc_impersonate_mode is true, but github_apps is missing roles: "
            f"{', '.join(missing)}. Run {cmds} or set `vsc_impersonate_mode: false`."
        )


def update_client_config_with_app(
    config_path: Path,
    role: str,
    app_id: int,
    key_path: Path,
) -> None:
    """Insert or update `github_apps.<role>` in `config_path` without modifying
    `vsc_impersonate_mode`."""
    raw: dict[str, Any] = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded
    apps = raw.get("github_apps")
    if not isinstance(apps, dict):
        apps = {}
    apps[role] = {"app_id": app_id, "key_path": str(key_path.expanduser().resolve())}
    raw["github_apps"] = apps
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")


def add_github_app_command(
    role: str,
    config_path: Path,
    org: str | None = None,
    app_name: str | None = None,
    keys_dir: Path | None = None,
    open_browser: bool = False,
) -> ManifestConversionResult:
    """Run the GitHub App Manifest Flow for `role`, save the `.pem` key, update `config_path`,
    and open the App installation URL."""
    is_front_agent: bool = role == FRONT_AGENT_ROLE
    if is_front_agent:
        ensure_fa_config_path_writable(config_path)
    result = run_manifest_flow(
        role=role, org=org, app_name=app_name, open_browser=open_browser, say=print
    )
    if is_front_agent:
        resolved_keys_dir: Path = keys_dir if keys_dir is not None else default_fa_github_app_dir()
    else:
        resolved_keys_dir = (
            (keys_dir if keys_dir is not None else default_bot_keys_dir()).expanduser().resolve()
        )
    key_path = resolved_keys_dir / f"{result.slug}.private-key.pem"
    write_pem_atomic_0600(key_path, result.pem)
    if is_front_agent:
        save_fa_github_app(result.app_id, key_path, config_path)
    else:
        update_client_config_with_app(config_path, role, result.app_id, key_path)
    install = installation_url(result.slug)
    next_step = (
        ""
        if is_front_agent
        else (
            f"\nOnce all active fleet roles are configured, set `vsc_impersonate_mode: true` "
            f"in {config_path}."
        )
    )
    print(
        f"Created GitHub App '{result.slug}' (app_id={result.app_id}) for role '{role}'.\n"
        f"Private key saved to: {key_path}\n"
        f"Updated config: {config_path}\n"
        f"Install the App on your target repositories:\n  {install}"
        f"{next_step}"
    )
    if open_browser:
        webbrowser.open(install)
    return result
