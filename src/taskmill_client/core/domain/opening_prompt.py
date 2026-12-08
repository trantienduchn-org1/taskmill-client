"""The opening prompt an owner may write for an agent: the first message of a new session, with
variables the client fills in for each turn.

The variables, and nothing else between braces (write `{{` and `}}` for a literal brace):
- `{role_skill}`: the agent's role skill, such as `reviewer`, or its `SKILL.md` path on a runtime
  that reads skills from disk.
- `{skills}`: the other skills the session must load, comma separated, named or as `SKILL.md`
  paths like `{role_skill}`; empty when there are none.
- `{ticket_key}`: the key of the ticket the turn is on, such as `PY-12`.
- `{ticket_status}`: the status of that ticket as the turn starts, such as `in_progress`.
- `{role}`: the agent's role, such as `reviewer`.
- `{username}`: the agent's username.
"""

from collections.abc import Mapping
from string import Formatter

from taskmill_client.core.domain.errors import InvalidInputError
from taskmill_client.core.domain.fleet import AgentProvider

OPENING_PROMPT_VARIABLES: tuple[str, ...] = (
    "role_skill",
    "skills",
    "ticket_key",
    "ticket_status",
    "role",
    "username",
)
# What a new agent of each provider starts with, and what the migration backfilled. A runtime that
# reads skills from disk gets `SKILL.md` paths for the variables, so it is told to read them: a
# slash command in front of a path would name the wrong file.
_SLASH_COMMAND_DEFAULT: str = "/{role_skill} Before any work, load these skills: {skills}"
_READ_FILES_DEFAULT: str = (
    "Before any work, read these skill files in order and follow them: {role_skill}, {skills}."
)
_DEFAULT_OPENING_PROMPTS: Mapping[AgentProvider, str] = {
    AgentProvider.CLAUDE: _SLASH_COMMAND_DEFAULT,
    AgentProvider.CODEX: _READ_FILES_DEFAULT,
    AgentProvider.ANTIGRAVITY: _READ_FILES_DEFAULT,
}


def default_opening_prompt(provider: AgentProvider) -> str:
    return _DEFAULT_OPENING_PROMPTS[provider]


def check_opening_prompt(template: str) -> None:
    """Raise InvalidInputError, naming the culprit, unless the template is not blank, is well
    formed and uses only the allowed variables, plainly: no format spec, conversion, attribute
    or index."""
    if not template.strip():
        raise InvalidInputError("opening prompt must not be empty")
    try:
        fields = [(n, sp, c) for _, n, sp, c in Formatter().parse(template) if n is not None]
    except ValueError as error:
        raise InvalidInputError(f"opening prompt has a malformed brace: {error}") from error
    allowed: str = ", ".join(f"{{{name}}}" for name in OPENING_PROMPT_VARIABLES)
    for name, spec, conversion in fields:
        if name not in OPENING_PROMPT_VARIABLES or spec or conversion:
            written: str = (
                name + (f"!{conversion}" if conversion else "") + (f":{spec}" if spec else "")
            )
            raise InvalidInputError(
                f"opening prompt uses {{{written}}}, which is not a variable; allowed: {allowed}"
            )


def render_opening_prompt(template: str, values: Mapping[str, str]) -> str:
    check_opening_prompt(template)
    return template.format_map(values)
