import os
import shutil
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TextIO

import yaml  # type: ignore[import-untyped]

from taskmill_client.app.client.client_process import (
    TOOL_BINARIES,
    ClientCommandError,
    missing_binaries,
)
from taskmill_client.app.client.config import default_client_home, default_config_path
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.pkg.bundled_skills import (
    PROMPT_TEMPLATES_DOC_URL,
    STARTER_SKILL_NAMES,
    seed_starter_skills,
    validate_skill_path_target,
)
from taskmill_client.pkg.defaults import (
    DEFAULT_SERVER_URL as DEFAULT_SERVER_URL,
)
from taskmill_client.pkg.defaults import default_skills_path
from taskmill_client.pkg.server_url import validate_server_url
from taskmill_client.pkg.skills import SkillFolder

RunLogin = Callable[[str, Path], Awaitable[None]]
PromptFn = Callable[[str], str]


async def init_command(
    *,
    config_path: Path | None,
    server: str | None,
    force: bool,
    provider_commands: Mapping[AgentProvider, str],
    run_login: RunLogin,
    out: TextIO,
    skill_path: Path | None = None,
    prompt: PromptFn = input,
    path_env: str | None = None,
) -> Path | None:
    """Interactive onboarding wizard: server URL -> browser login -> tool checks -> config.yaml."""
    target: Path = config_path if config_path is not None else default_config_path()
    if target.exists() and not force:
        answer: str = prompt(f"Config already exists at {target}. Overwrite? [y/N]: ").strip()
        if answer.lower() not in ("y", "yes"):
            out.write("Aborted.\n")
            return None

    server_url: str = _resolve_server_url(server, prompt)
    existing_skill_path: Path | None = _existing_skill_path(target)
    resolved_skill_path: Path = _resolve_skill_path(
        skill_path, prompt, default_path=existing_skill_path
    )
    try:
        validate_skill_path_target(resolved_skill_path)
    except ValueError as error:
        raise ClientCommandError(str(error)) from error
    home: Path = default_client_home()
    sandbox_root: Path = home / "sandbox"
    agent_keys_dir: Path = home / "agent-keys"
    log_file: Path = home / "client.log"

    await run_login(server_url, sandbox_root)

    search_path: str | None = path_env if path_env is not None else os.environ.get("PATH")
    _report_environment(provider_commands, search_path, out)

    try:
        seeded: bool = seed_starter_skills(resolved_skill_path)
    except (OSError, ValueError) as error:
        raise ClientCommandError(f"could not seed skills in {resolved_skill_path}: {error}") from (
            error
        )

    payload: dict[str, object] = {
        "server": server_url,
        "sandbox_root": str(sandbox_root),
        "agent_keys_dir": str(agent_keys_dir),
        "log_file": str(log_file),
        "vsc_impersonate_mode": False,
        "skill_path": str(resolved_skill_path),
    }

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        backup: Path = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, backup)
        out.write(f"Backed up existing config to {backup}\n")
    target.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    out.write(f"Wrote config to {target}\n")
    if seeded:
        out.write(
            f"Seeded starter role playbooks ({', '.join(STARTER_SKILL_NAMES)}) in"
            f" {resolved_skill_path}\n"
        )
    else:
        out.write(f"Kept existing skills in {resolved_skill_path} (not overwritten)\n")
    missing_roles: list[str] = SkillFolder(resolved_skill_path).missing(list(STARTER_SKILL_NAMES))
    if missing_roles:
        out.write(
            f"Warning: missing role playbooks in {resolved_skill_path}: "
            f"{', '.join(missing_roles)}. Add <role>/SKILL.md or run "
            "`taskmill init --skill-path <empty-dir>` to seed all starter playbooks.\n"
        )
    out.write(f"Prompt templates: {PROMPT_TEMPLATES_DOC_URL}\n")
    out.write("Next step: run `taskmill up` to start the client, or `taskmill status` to check.\n")
    return target


def _resolve_server_url(server: str | None, prompt: PromptFn) -> str:
    raw: str = server.strip() if server is not None else ""
    if not raw:
        entered: str = prompt(f"Taskmill server URL [{DEFAULT_SERVER_URL}]: ").strip()
        raw = entered or DEFAULT_SERVER_URL
    try:
        return validate_server_url(raw)
    except ValueError as error:
        raise ClientCommandError(str(error)) from error


def _existing_skill_path(config_path: Path) -> Path | None:
    if not config_path.is_file():
        return None
    try:
        raw: object = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if isinstance(raw, dict):
        value: object = raw.get("skill_path")
        if isinstance(value, str) and value.strip():
            parsed: Path = Path(value.strip()).expanduser()
            return parsed if parsed.is_absolute() else (config_path.parent / parsed).resolve()
    return None


def _resolve_skill_path(
    skill_path: Path | None, prompt: PromptFn, *, default_path: Path | None = None
) -> Path:
    if skill_path is not None:
        raw_path: Path = skill_path
    else:
        default_dir: Path = default_path if default_path is not None else default_skills_path()
        entered: str = prompt(f"Skills directory path [{default_dir}]: ").strip()
        raw_path = Path(entered) if entered else default_dir
    expanded: Path = raw_path.expanduser()
    return expanded if expanded.is_absolute() else expanded.resolve()


def _report_environment(
    provider_commands: Mapping[AgentProvider, str], path_env: str | None, out: TextIO
) -> None:
    missing_tools: list[str] = missing_binaries(TOOL_BINARIES, path_env)
    if missing_tools:
        out.write(f"Warning: missing base tools on PATH: {', '.join(missing_tools)}\n")
    else:
        out.write(f"Base tools found on PATH: {', '.join(TOOL_BINARIES)}\n")

    detected: list[str] = sorted(
        cmd for cmd in provider_commands.values() if shutil.which(cmd, path=path_env) is not None
    )
    if detected:
        out.write(f"Detected provider CLIs: {', '.join(detected)}\n")
    else:
        known: str = ", ".join(sorted(provider_commands.values()))
        out.write(
            f"Warning: no provider CLIs detected on PATH ({known}); "
            "install the CLI required by your fleet before running `taskmill up`.\n"
        )
