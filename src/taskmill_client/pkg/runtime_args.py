"""Single source of truth for reserved runtime CLI flags and validation.

Shared by `app/client/config.py` (fail-fast config validation) and `infra/harness/*`
(disabled Codex account features). Keeps `pkg` free of internal codebase imports.
"""

from collections.abc import Sequence

# Antigravity (`agy`) flags owned by AntigravityAgentRuntime.
AGY_RESERVED_LONG_FLAGS: tuple[str, ...] = (
    "--print",
    "--prompt",
    "--input-format",
    "--output-format",
    "--json-schema",
    "--model",
    "--effort",
    "--conversation",
    "--resume",
)
AGY_RESERVED_SHORT_FLAGS: tuple[str, ...] = ("-p", "-r")

# Proven unattended permission flags for `agy` (other `--mode` values such as `plan` or
# `accept-edits` deny or prompt on tool calls in headless mode).
AGY_UNATTENDED_PERMISSION_FLAGS: tuple[str, ...] = ("--dangerously-skip-permissions",)

AGY_MISSING_PERMISSION_MODE_ERROR: str = (
    "Antigravity agents require an explicit unattended permission flag in `runtime_args.agy` "
    '(allowed: `["--dangerously-skip-permissions"]`); '
    "without it, `agy` denies tool calls in headless mode."
)

# Codex features that bring tools or context from the owner's account, kept disabled.
CODEX_ACCOUNT_FEATURES: tuple[str, ...] = ("apps", "plugins", "remote_plugin", "memories")

# Codex flags owned by CodexAgentRuntime.
CODEX_RESERVED_LONG_FLAGS: tuple[str, ...] = (
    "--json",
    "--output-schema",
    "--model",
    "--ignore-user-config",
)
# `codex exec`-only flags that break `codex exec resume`.
CODEX_EXEC_ONLY_LONG_FLAGS: tuple[str, ...] = ("--sandbox", "--cd")
CODEX_RESERVED_SHORT_FLAGS: tuple[str, ...] = ("-m",)
CODEX_EXEC_ONLY_SHORT_FLAGS: tuple[str, ...] = ("-s", "-C")

# Protected Codex `-c` / `--config` key prefixes owned by CodexAgentRuntime.
CODEX_PROTECTED_CONFIG_PREFIXES: tuple[str, ...] = (
    "shell_environment_policy",
    "mcp_servers.board",
    "model_reasoning_effort",
    *(f"features.{name}" for name in CODEX_ACCOUNT_FEATURES),
)

_CODEX_SANDBOX_HINT = (
    "it is not supported by `codex exec resume`; "
    "override sandbox via `-c sandbox_mode=...` or `--dangerously-bypass-approvals-and-sandbox`"
)


def _matches_long_flag(arg: str, flag: str) -> bool:
    return arg == flag or arg.startswith(f"{flag}=")


def _is_protected_codex_key(key: str) -> bool:
    return any(
        key == prefix or key.startswith(f"{prefix}.") for prefix in CODEX_PROTECTED_CONFIG_PREFIXES
    )


def _validate_codex_config_override(raw_override: str) -> None:
    key = raw_override.split("=", 1)[0].strip()
    if _is_protected_codex_key(key):
        raise ValueError(
            f"runtime_args.codex cannot override protected config key {key!r} (owned by runtime)"
        )


def _validate_codex_enable_feature(feature: str) -> None:
    name = feature.strip()
    if name in CODEX_ACCOUNT_FEATURES:
        raise ValueError(
            f"runtime_args.codex cannot enable disabled account feature {name!r} (owned by runtime)"
        )


def agy_has_permission_mode(args: Sequence[str]) -> bool:
    """True when `runtime_args.agy` includes an allow-listed unattended permission flag.

    `agy` has no usable restricted headless default (with no permission flag, or with
    non-unattended modes such as `--mode plan`, tool calls are denied in headless mode),
    so callers must opt in explicitly via an allow-listed flag."""
    return any(arg in AGY_UNATTENDED_PERMISSION_FLAGS for arg in args)


def validate_agy_runtime_args(args: Sequence[str]) -> None:
    """Reject reserved `agy` flags owned by `AntigravityAgentRuntime`."""
    for arg in args:
        for flag in AGY_RESERVED_LONG_FLAGS:
            if _matches_long_flag(arg, flag):
                raise ValueError(
                    f"runtime_args.agy contains reserved flag {flag!r} in {arg!r} "
                    "(owned by AntigravityAgentRuntime)"
                )
        for flag in AGY_RESERVED_SHORT_FLAGS:
            if arg.startswith(flag):
                raise ValueError(
                    f"runtime_args.agy contains reserved short flag {flag!r} in {arg!r} "
                    "(owned by AntigravityAgentRuntime)"
                )


def validate_codex_runtime_args(args: Sequence[str]) -> None:
    """Reject reserved `codex` flags, `exec`-only flags, and protected `-c`/`--enable` keys."""
    index = 0
    total = len(args)
    while index < total:
        arg = args[index]
        if arg == "-":
            raise ValueError(
                "runtime_args.codex cannot include bare '-' stdin sentinel "
                "(owned by CodexAgentRuntime)"
            )
        if arg in ("-c", "--config"):
            if index + 1 < total:
                _validate_codex_config_override(args[index + 1])
                index += 2
                continue
            index += 1
            continue
        if arg.startswith("--config="):
            _validate_codex_config_override(arg.removeprefix("--config="))
            index += 1
            continue
        if arg.startswith("-c="):
            _validate_codex_config_override(arg.removeprefix("-c="))
            index += 1
            continue
        if arg.startswith("-c") and len(arg) > 2:
            _validate_codex_config_override(arg.removeprefix("-c"))
            index += 1
            continue
        if arg == "--enable":
            if index + 1 < total:
                _validate_codex_enable_feature(args[index + 1])
                index += 2
                continue
            index += 1
            continue
        if arg.startswith("--enable="):
            _validate_codex_enable_feature(arg.removeprefix("--enable="))
            index += 1
            continue
        for flag in CODEX_RESERVED_LONG_FLAGS:
            if _matches_long_flag(arg, flag):
                raise ValueError(
                    f"runtime_args.codex contains reserved flag {flag!r} in {arg!r} "
                    "(owned by CodexAgentRuntime)"
                )
        for flag in CODEX_EXEC_ONLY_LONG_FLAGS:
            if _matches_long_flag(arg, flag):
                raise ValueError(
                    f"runtime_args.codex cannot use {flag!r} in {arg!r}: {_CODEX_SANDBOX_HINT}"
                )
        for flag in CODEX_RESERVED_SHORT_FLAGS:
            if arg.startswith(flag):
                raise ValueError(
                    f"runtime_args.codex contains reserved short flag {flag!r} in {arg!r} "
                    "(owned by CodexAgentRuntime)"
                )
        for flag in CODEX_EXEC_ONLY_SHORT_FLAGS:
            if arg.startswith(flag):
                raise ValueError(
                    f"runtime_args.codex cannot use {flag!r} in {arg!r}: {_CODEX_SANDBOX_HINT}"
                )
        index += 1
