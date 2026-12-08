import re
from enum import StrEnum
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.service.unattended_dispatcher_service import validate_prompt_template
from taskmill_client.pkg.defaults import default_taskmill_home

_REPO_PATTERN: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")


class UnattendedEffort(StrEnum):
    """Predefined reasoning effort levels for unattended Front Agent sessions."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


class AntigravityModel(StrEnum):
    """Predefined base models supported by Antigravity Desktop."""

    GEMINI_4_NEON = "gemini-4-neon"
    GEMINI_4_CARBON = "gemini-4-carbon"
    GEMINI_4_ARGON = "gemini-4-argon"
    GEMINI_4_HYDROGEN = "gemini-4-hydrogen"
    GEMINI_3_8_FLASH = "gemini-3.8-flash"
    CLAUDE_OPUS_5_5 = "claude-opus-5-5"
    CLAUDE_SONNET_5_5 = "claude-sonnet-5-5"
    GPT_OSS_120B = "gpt-oss-120b"


ANTIGRAVITY_ALLOWED_EFFORTS: dict[AntigravityModel, frozenset[UnattendedEffort]] = {
    AntigravityModel.GEMINI_4_NEON: frozenset(
        {
            UnattendedEffort.LOW,
            UnattendedEffort.MEDIUM,
            UnattendedEffort.HIGH,
            UnattendedEffort.XHIGH,
        }
    ),
    AntigravityModel.GEMINI_4_CARBON: frozenset(
        {UnattendedEffort.LOW, UnattendedEffort.MEDIUM, UnattendedEffort.HIGH}
    ),
    AntigravityModel.GEMINI_4_ARGON: frozenset(
        {UnattendedEffort.LOW, UnattendedEffort.MEDIUM, UnattendedEffort.HIGH}
    ),
    AntigravityModel.GEMINI_4_HYDROGEN: frozenset(
        {
            UnattendedEffort.LOW,
            UnattendedEffort.MEDIUM,
            UnattendedEffort.HIGH,
            UnattendedEffort.XHIGH,
        }
    ),
    AntigravityModel.GEMINI_3_8_FLASH: frozenset(
        {UnattendedEffort.LOW, UnattendedEffort.MEDIUM, UnattendedEffort.HIGH}
    ),
    AntigravityModel.CLAUDE_OPUS_5_5: frozenset(
        {UnattendedEffort.LOW, UnattendedEffort.MEDIUM, UnattendedEffort.HIGH}
    ),
    AntigravityModel.CLAUDE_SONNET_5_5: frozenset(
        {UnattendedEffort.LOW, UnattendedEffort.MEDIUM, UnattendedEffort.HIGH}
    ),
    AntigravityModel.GPT_OSS_120B: frozenset({UnattendedEffort.MEDIUM}),
}


class UnattendedConfigError(Exception):
    """The unattended dispatcher config cannot be loaded or is invalid."""


def default_unattended_config_path() -> Path:
    return default_taskmill_home() / "unattended" / "config.yaml"


class UnattendedConfig(BaseModel):
    """Configuration for `taskmill-unattended` loaded from `~/.taskmill/unattended/config.yaml`.

    `project_id` selects the Antigravity workspace for `ConversationService/CreateConversation`
    (falling back to the `ANTIGRAVITY_PROJECT_ID` environment variable when omitted).
    """

    model_config = ConfigDict(extra="forbid")

    repos: list[str]
    provider: AgentProvider = AgentProvider.ANTIGRAVITY
    model: AntigravityModel = AntigravityModel.GEMINI_4_NEON
    effort: UnattendedEffort = UnattendedEffort.MEDIUM
    max_run_age_minutes: int = Field(default=120, ge=1)
    project_id: str | None = None
    prompt_file: Path | None = None

    @field_validator("provider", "model", "effort", mode="before")
    @classmethod
    def _normalize_enum_str(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("repos")
    @classmethod
    def _validate_repos(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("repos must contain at least one '<owner>/<repo>' entry")
        for repo in cleaned:
            if not _REPO_PATTERN.fullmatch(repo):
                raise ValueError(f"invalid repo {repo!r}: expected '<owner>/<repo>'")
        return cleaned

    @field_validator("project_id")
    @classmethod
    def _validate_project_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped: str = value.strip()
        if not stripped:
            raise ValueError("project_id must be a non-empty string when set")
        return stripped

    @field_validator("prompt_file", mode="before")
    @classmethod
    def _validate_prompt_file(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            stripped: str = value.strip()
            if not stripped:
                raise ValueError("prompt_file must be a non-empty path when set")
            return Path(stripped).expanduser()
        if isinstance(value, Path):
            return value.expanduser()
        return value

    @model_validator(mode="after")
    def _validate_model_effort_pair(self) -> "UnattendedConfig":
        if self.provider is AgentProvider.ANTIGRAVITY:
            allowed: frozenset[UnattendedEffort] = ANTIGRAVITY_ALLOWED_EFFORTS[self.model]
            if self.effort not in allowed:
                allowed_list: str = ", ".join(sorted(e.value for e in allowed))
                raise ValueError(
                    f"effort {self.effort.value!r} is not supported for model "
                    f"{self.model.value!r} (allowed: {allowed_list})"
                )
        return self

    def antigravity_model_id(self) -> str:
        """Return the Antigravity Desktop model ID combining model and effort."""
        return f"{self.model.value}-{self.effort.value}"

    def load_prompt_template(self) -> str | None:
        """Read and validate the configured `prompt_file`, or return None when unset."""
        if self.prompt_file is None:
            return None
        if not self.prompt_file.is_file():
            raise UnattendedConfigError(f"prompt_file not found at {self.prompt_file}")
        try:
            content: str = self.prompt_file.read_text(encoding="utf-8")
        except OSError as error:
            raise UnattendedConfigError(
                f"prompt_file {self.prompt_file}: cannot read file: {error}"
            ) from error
        try:
            validate_prompt_template(content)
        except ValueError as error:
            raise UnattendedConfigError(f"prompt_file {self.prompt_file}: {error}") from error
        return content


def load_unattended_config(config_path: Path | None = None) -> UnattendedConfig:
    """Load and validate `~/.taskmill/unattended/config.yaml` (or an explicit path)."""
    path: Path = config_path if config_path is not None else default_unattended_config_path()
    if not path.is_file():
        raise UnattendedConfigError(
            f"unattended config not found at {path}; create it or pass `--config <path>`"
        )
    try:
        raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise UnattendedConfigError(f"config {path}: cannot read file: {error}") from error

    if not isinstance(raw, dict):
        raise UnattendedConfigError(f"config {path}: expected a YAML mapping at top level")

    try:
        config = UnattendedConfig.model_validate(raw)
    except ValidationError as error:
        problems: str = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'config'}: {item['msg']}"
            for item in error.errors()
        )
        raise UnattendedConfigError(f"config {path}: {problems}") from error

    if config.prompt_file is not None and not config.prompt_file.is_absolute():
        config = config.model_copy(
            update={"prompt_file": (path.parent / config.prompt_file).resolve()}
        )
    config.load_prompt_template()
    return config
