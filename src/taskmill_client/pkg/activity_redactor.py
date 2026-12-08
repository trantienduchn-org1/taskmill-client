import json
import os
import re
from collections.abc import Iterator
from enum import StrEnum


class ActivityLevel(StrEnum):
    """How much of an agent's activity leaves the client (ADR 0016 section 5)."""

    OFF = "off"
    HEADER = "header"
    FULL = "full"


ACTED_TEXT_CHARS: int = 300
MAX_TOOL_RESULT_CHARS: int = 4096

SENSITIVE_PLACEHOLDER = "[REDACTED: sensitive path]"
UNCORRELATED_RESULT_PLACEHOLDER = "[REDACTED: uncorrelated tool result]"

_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|[\/\\])(?:"
    r"\.env[^\/\\]*"
    r"|[^\/\\]+\.pem"
    r"|[^\/\\]+\.key"
    r"|[^\/\\]*credential[^\/\\]*"
    r"|[^\/\\]*secret[^\/\\]*"
    r"|\.manager-token"
    r"|mcp_config\.json"
    r"|oauth_creds\.json"
    r"|\.codex[\/\\]auth\.json"
    r"|gh[\/\\]hosts\.yml"
    r"|\.docker[\/\\]config\.json"
    r"|\.kube[\/\\]config"
    r"|\.pgpass"
    r"|\.npmrc"
    r"|\.pypirc"
    r"|id_(?:rsa|ed25519|ecdsa|dsa)"
    r"|\.netrc"
    r")$",
    re.IGNORECASE,
)
_PATH_WORD_RE = re.compile(r"[^\s'\"=:;|&<>(){}\[\],]+")
_HEADER_KEYS: tuple[str, ...] = ("file_path", "path", "Path", "pattern", "command", "key")

_KEY_PREFIX = r"(?:[A-Za-z0-9]+[_-])*"
_SECRET_KEY_CORE = (
    r"(?:password|passwd|secret(?:[_-]access)?[_-]key|secret|token|"
    r"api[_-]?key|private[_-]?key|auth[_-]?key|signing[_-]?key|encryption[_-]?key)"
)
_SECRET_KEY_NAMES = rf"(?<![A-Za-z0-9_-]){_KEY_PREFIX}{_SECRET_KEY_CORE}\b"
_TYPE_OR_LITERAL_RE = (
    r"(?:str|bytes|int|float|bool|None|Any|object|Path|Optional|Union|Sequence|Mapping|"
    r"dict|list|tuple|set|frozenset|null|true|false|~)(?:\b|[\s|\[,)=])"
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|ghs|gho|ghu|ghr)_[A-Za-z0-9_]+\b|\bgithub_pat_[A-Za-z0-9_]+\b"
)
_VENDOR_KEY_RE = re.compile(
    r"\bsk-ant-[A-Za-z0-9_-]+\b|\bsk-[A-Za-z0-9_-]{16,}\b|\bAIza[0-9A-Za-z_-]{35}\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_URL_USERINFO_RE = re.compile(r"(://[^/@\s]+:)[^/@\s]+(@)")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(['\"]?\b(?:Proxy-)?Authorization['\"]?\s*:\s*['\"]?(?:Bearer|Basic|Token)\s+)"
    r"[A-Za-z0-9._~+/=-]+"
)
_ASSIGNMENT_RE = re.compile(rf"(?i)({_SECRET_KEY_NAMES})\s*=\s*(['\"][^'\"]*['\"]|\S+)")
_KV_SECRET_QUOTED_RE = re.compile(
    rf"(?i)(['\"]?{_SECRET_KEY_NAMES}['\"]?\s*:\s*)(['\"])(?!\[REDACTED)[^'\"]+\2"
)
_KV_SECRET_UNQUOTED_RE = re.compile(
    rf"(?i)(['\"]?{_SECRET_KEY_NAMES}['\"]?\s*:\s*)"
    rf"(?!{_TYPE_OR_LITERAL_RE}|\[REDACTED)[^\s,'\"\[\]{{}}()#]+"
)


class ActivityRedactor:
    """Censors secrets, credentials, and sensitive paths from activity texts (ADR 0016 §5)."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        raw_env = os.environ if env is None else env
        exact_tokens: set[str] = set()
        for k, v in raw_env.items():
            if not v or len(v) < 6:
                continue
            upper_k = k.upper()
            if (
                upper_k in ("GH_TOKEN", "GITHUB_TOKEN", "BOARD_TOKEN")
                or upper_k.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_DSN"))
                or (upper_k.endswith("_URL") and "://" in v and "@" in v)
            ):
                exact_tokens.add(v)
        # Sort longest first to avoid partial replacements
        self._exact_tokens: list[str] = sorted(exact_tokens, key=len, reverse=True)

    def is_sensitive_path(self, path: str) -> bool:
        """True if the given path represents a sensitive file (keys, credentials, tokens)."""
        return bool(_SENSITIVE_PATH_RE.search(path.strip()))

    def tool_use_is_sensitive(self, content: str) -> bool:
        """True if any path-like value or word of the command in a `<name> <json>` tool call
        names a sensitive file."""
        _, parsed = split_tool_use(content)
        texts = list(_strings_of(parsed)) if parsed is not None else [content]
        return any(self.is_sensitive_path(w) for t in texts for w in _PATH_WORD_RE.findall(t))

    def redact_text(self, text: str) -> str:
        """Apply exact-value environment redaction and pattern redaction to the text."""
        if not text:
            return text
        result = text
        for token in self._exact_tokens:
            if token in result:
                result = result.replace(token, "[REDACTED]")
        result = _PEM_PRIVATE_KEY_RE.sub("[REDACTED: private key]", result)
        result = _GITHUB_TOKEN_RE.sub("[REDACTED]", result)
        result = _VENDOR_KEY_RE.sub("[REDACTED]", result)
        result = _JWT_RE.sub("[REDACTED]", result)
        result = _URL_USERINFO_RE.sub(r"\1[REDACTED]\2", result)
        result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
        result = _ASSIGNMENT_RE.sub(r"\1=[REDACTED]", result)
        result = _KV_SECRET_QUOTED_RE.sub(r"\1\2[REDACTED]\2", result)
        result = _KV_SECRET_UNQUOTED_RE.sub(r"\1[REDACTED]", result)
        return result

    def start_pass(self, level: str, for_live_stream: bool = False) -> "RedactionPass":
        """A pass over one turn's activities in order: it remembers which tool calls touched a
        sensitive path so that their results are hidden too."""
        return RedactionPass(self, level, for_live_stream)


class RedactionPass:
    """Applies an activity level to one turn's activities in order (ADR 0016 §5). `off` sends
    nothing; `header` sends capped text and tool calls reduced to their target, never results;
    `full` sends everything with tool results capped. Live steps (D3) also cap thinking, text and
    tool calls. Every text is redacted before it is capped, so a secret cut at a cap cannot leak."""

    def __init__(self, redactor: ActivityRedactor, level: str, for_live_stream: bool) -> None:
        self._redactor = redactor
        self._level = level
        self._for_live_stream = for_live_stream
        # Tool call IDs whose tool_use input named a sensitive path.
        self._sensitive_call_ids: set[str] = set()

    def apply(
        self, activity_type: str, content: str, *, tool_call_id: str | None = None
    ) -> tuple[str, str] | None:
        """(type, text) ready to leave the client, or None when the activity is not sent."""
        normalized_id: str | None = tool_call_id if tool_call_id else None
        sensitive_result: bool = False
        uncorrelated_result: bool = False
        if activity_type == "tool_use":
            if normalized_id is not None and self._redactor.tool_use_is_sensitive(content):
                self._sensitive_call_ids.add(normalized_id)
        elif activity_type == "tool_result":
            if normalized_id is None:
                uncorrelated_result = True
            else:
                sensitive_result = normalized_id in self._sensitive_call_ids
                self._sensitive_call_ids.discard(normalized_id)
        if self._level == "off":
            return None
        if activity_type == "tool_result":
            return self._tool_result(
                content, sensitive=sensitive_result, uncorrelated=uncorrelated_result
            )
        if activity_type == "tool_use":
            return (activity_type, self._tool_use(content))
        if activity_type == "skill":
            return (activity_type, self._redactor.redact_text(content.strip()))
        redacted: str = self._redactor.redact_text(content)
        capped: bool = self._level == "header" or (
            self._for_live_stream and activity_type in ("thinking", "text")
        )
        return (activity_type, redacted[:ACTED_TEXT_CHARS] if capped else redacted)

    def _tool_result(
        self, content: str, *, sensitive: bool, uncorrelated: bool
    ) -> tuple[str, str] | None:
        if self._level == "header":
            return None
        if uncorrelated:
            return ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER)
        if sensitive:
            return ("tool_result", SENSITIVE_PLACEHOLDER)
        return ("tool_result", self._redactor.redact_text(content)[:MAX_TOOL_RESULT_CHARS])

    def _tool_use(self, content: str) -> str:
        name, parsed = split_tool_use(content)
        if self._redactor.tool_use_is_sensitive(content):
            return f"{name} {SENSITIVE_PLACEHOLDER}"
        if self._level == "header":
            target: str = self._redactor.redact_text(_header_target(parsed))
            first_line: str = target.strip().splitlines()[0] if target.strip() else ""
            return f"{name} {first_line}"[:ACTED_TEXT_CHARS] if first_line else name
        redacted: str = self._redactor.redact_text(content)
        return redacted[:ACTED_TEXT_CHARS] if self._for_live_stream else redacted


def split_tool_use(content: str) -> tuple[str, object | None]:
    """The tool name and parsed JSON input of a `<name> <json>` tool call; the input is None when
    it does not parse."""
    name, _, rest = content.strip().partition(" ")
    try:
        return name, json.loads(rest)
    except ValueError:
        return name, None


def _strings_of(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings_of(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings_of(item)


def _header_target(parsed: object | None) -> str:
    if not isinstance(parsed, dict):
        return ""
    for key in _HEADER_KEYS:
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""
