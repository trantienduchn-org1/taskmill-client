from enum import StrEnum
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from dotenv import load_dotenv
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.port.pull_request_gateway import MergeMethod
from taskmill_client.pkg.activity_redactor import ActivityLevel
from taskmill_client.pkg.defaults import (
    DEFAULT_SERVER_URL,
)
from taskmill_client.pkg.defaults import (
    default_client_home as default_client_home,
)
from taskmill_client.pkg.defaults import (
    default_config_path as default_config_path,
)
from taskmill_client.pkg.defaults import (
    default_taskmill_home as default_taskmill_home,
)
from taskmill_client.pkg.runtime_args import (
    validate_agy_runtime_args,
    validate_codex_runtime_args,
)
from taskmill_client.pkg.server_url import is_loopback_url, validate_server_url


class ClientConfigError(Exception):
    """The client's settings cannot be loaded; the message is one line per problem."""


class ClientEnv(StrEnum):
    """`prod` runs the real runtimes and the real GitHub merge gate. `test` also lets the config
    pick the scripted ones, for QA on a local board."""

    PROD = "prod"
    TEST = "test"


class RuntimeKind(StrEnum):
    REAL = "real"
    SCRIPTED = "scripted"


class MergeGateKind(StrEnum):
    REAL = "real"
    SCRIPTED = "scripted"


class GithubAppConfig(BaseModel):
    app_id: int
    key_path: Path


class RuntimeArgsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agy: list[str] = Field(default_factory=list)
    codex: list[str] = Field(default_factory=list)

    @field_validator("agy")
    @classmethod
    def _validate_agy(cls, value: list[str]) -> list[str]:
        validate_agy_runtime_args(value)
        return value

    @field_validator("codex")
    @classmethod
    def _validate_codex(cls, value: list[str]) -> list[str]:
        validate_codex_runtime_args(value)
        return value


class ClientSettings(BaseModel):
    """What the machine running agents owns (ADR 0016 section 2). Load it with
    `load_client_settings()`; a CLI flag overrides the file."""

    model_config = ConfigDict(extra="forbid")

    server: str = DEFAULT_SERVER_URL
    # Each agent works in <sandbox_root>/<username>.
    sandbox_root: Path = Field(default_factory=lambda: default_client_home() / "sandbox")
    # Each agent's private key, as <username>.pem.
    agent_keys_dir: Path = Field(default_factory=lambda: default_client_home() / "agent-keys")
    # The skills an agent can be given: each subfolder holding a SKILL.md.
    skill_path: Path | None = None
    activity_level: ActivityLevel = ActivityLevel.OFF
    # Reference folders every agent may read.
    read_dirs: list[Path] = []
    # False (default): agents use the host's personal `gh` credentials.
    # True: every active fleet role must have its own GitHub App in `github_apps`.
    vsc_impersonate_mode: bool = False
    # The GitHub App each role acts as.
    github_apps: dict[str, GithubAppConfig] = {}
    # `taskmill up --foreground` writes its log here, rotated, instead of to stderr.
    log_file: Path | None = Field(default_factory=lambda: default_client_home() / "client.log")
    # Pull request merge method and branch cleanup when auto_merge executes.
    merge_method: MergeMethod = "squash"
    delete_branch: bool = True
    # Extra CLI flags forwarded to each runtime (`agy`, `codex`).
    runtime_args: RuntimeArgsConfig = Field(default_factory=RuntimeArgsConfig)
    # `test` is for QA only and the only env that accepts `runtimes` or `merge_gate` set to
    # `scripted`; under `prod` the client refuses to start with such a value.
    env: ClientEnv = ClientEnv.PROD
    # Which runtime runs each provider's agents; a provider not listed runs the real one.
    runtimes: dict[AgentProvider, RuntimeKind] = {}
    # Who checks and merges pull requests after a turn; `scripted` calls no GitHub.
    merge_gate: MergeGateKind = MergeGateKind.REAL

    @model_validator(mode="after")
    def _test_values_need_test_env(self) -> "ClientSettings":
        test_only: list[str] = [
            f"runtimes.{provider.value}: {kind.value}"
            for provider, kind in self.runtimes.items()
            if kind is RuntimeKind.SCRIPTED
        ]
        if self.merge_gate is MergeGateKind.SCRIPTED:
            test_only.append("merge_gate: scripted")
        if self.env is ClientEnv.PROD and test_only:
            raise ValueError(
                f"{', '.join(test_only)} only run with `env: test`; this client is `env: prod` "
                "(the default), which keeps the real runtimes and the real merge gate"
            )
        if self.env is ClientEnv.TEST and not is_loopback_url(self.server):
            raise ValueError(
                f"`env: test` only runs against a local board; server {self.server!r} is not "
                "localhost, 127.0.0.1 or ::1"
            )
        return self

    @field_validator("server")
    @classmethod
    def _validate_server(cls, value: str) -> str:
        return validate_server_url(value)

    @field_validator("activity_level", mode="before")
    @classmethod
    def _yaml_false_is_off(cls, value: object) -> object:
        # YAML 1.1 reads an unquoted `off` as the boolean False; True stays an error.
        return ActivityLevel.OFF if value is False else value


def resolve_config_path(
    explicit_config: Path | None, *, allow_missing_default: bool = False
) -> Path | None:
    """Resolve `--config` or default `~/.taskmill/client/config.yaml`.

    When `--config` is omitted and the default file does not exist, fails pointing to
    `taskmill init` unless `allow_missing_default` is True (e.g. `taskmill login --server ...`)."""
    if explicit_config is not None:
        return explicit_config
    default_path = default_config_path()
    if default_path.is_file():
        return default_path
    if allow_missing_default:
        return None
    raise ClientConfigError(
        f"No config found at {default_path}. Run `taskmill init` first or pass `--config <path>`."
    )


def load_client_settings(config_file: Path | None, overrides: dict[str, object]) -> ClientSettings:
    """Defaults < the YAML file (when given) < the CLI flags in `overrides` that were set.

    Relative and `~` paths in the YAML file resolve against `config_file.parent.resolve()`,
    while CLI `overrides` are not rebased.

    Raises `ClientConfigError` when the file is missing, unreadable or invalid."""
    source = str(config_file) if config_file is not None else "flags"
    values: dict[str, object] = {}
    if config_file is not None:
        if not config_file.is_file():
            raise ClientConfigError(f"config {source}: file not found")
        load_dotenv(config_file.parent / ".env", override=False)
        try:
            raw: object = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise ClientConfigError(f"config {source}: cannot read the file: {error}") from error
        if raw is None:
            values = {}
        elif isinstance(raw, dict):
            values = _resolve_config_paths(raw, config_file.parent.resolve())
        else:
            raise ClientConfigError(f"config {source}: expected a YAML mapping")
    set_flags = {k: v for k, v in overrides.items() if v is not None}
    try:
        return ClientSettings.model_validate({**values, **set_flags})
    except ValidationError as error:
        lines = [
            f"config {source}: {_where(problem['loc'])}{problem['msg']}"
            + (f" (got {problem['input']!r})" if problem["loc"] else "")
            for problem in error.errors()
        ]
        raise ClientConfigError("\n".join(lines)) from error


_SCALAR_PATH_FIELDS: tuple[str, ...] = ("sandbox_root", "agent_keys_dir", "skill_path", "log_file")


def _resolve_path_value(value: object, base_dir: Path) -> object:
    if not isinstance(value, (str, Path)):
        return value
    expanded = Path(value).expanduser()
    return expanded if expanded.is_absolute() else (base_dir / expanded).resolve()


def _resolve_config_paths(values: dict[str, object], base_dir: Path) -> dict[str, object]:
    """Resolve relative and `~` paths in parsed YAML config against `base_dir`."""
    resolved = dict(values)
    for field in _SCALAR_PATH_FIELDS:
        if field in resolved:
            resolved[field] = _resolve_path_value(resolved[field], base_dir)
    if "read_dirs" in resolved and isinstance(resolved["read_dirs"], list):
        resolved["read_dirs"] = [
            _resolve_path_value(item, base_dir) for item in resolved["read_dirs"]
        ]
    if "github_apps" in resolved and isinstance(resolved["github_apps"], dict):
        resolved["github_apps"] = {
            role: (
                {**entry, "key_path": _resolve_path_value(entry["key_path"], base_dir)}
                if isinstance(entry, dict) and "key_path" in entry
                else entry
            )
            for role, entry in resolved["github_apps"].items()
        }
    return resolved


def _where(location: tuple[int | str, ...]) -> str:
    return f"{'.'.join(str(part) for part in location)}: " if location else ""
