from collections.abc import AsyncIterator
from typing import Any

from taskmill_client.core.domain.harness import AgentQuery
from taskmill_client.core.domain.opening_prompt import render_opening_prompt


def opening_command(q: AgentQuery) -> str:
    """The first message of a Claude session: the owner's opening prompt, rendered with the
    skills by name. The default one starts with the role skill as a slash command, which puts the
    role skill's text in the context for certain."""
    return render_opening_prompt(q.opening_prompt, q.opening_prompt_values())


def _board_base_url(mcp_url: str | None) -> str | None:
    """Derive the board's web base URL from its `/mcp` endpoint URL, when HTTP(S)."""
    if not mcp_url:
        return None
    cleaned: str = mcp_url.strip().rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        return None
    if cleaned.endswith("/mcp"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned or None


def role_badge_instruction(q: AgentQuery, *, mcp_url: str | None = None) -> str:
    """Uniform GitHub PR/comment/review header instruction applied across all identity modes."""
    role: str = q.agent.role.value
    username: str = q.agent.actor.username
    engine: str = q.agent.provider.value
    ticket_key: str = q.ticket_key
    base_url: str | None = _board_base_url(mcp_url)
    ref: str = f"[{ticket_key}]({base_url}/app/{ticket_key})" if base_url else ticket_key
    return (
        "When opening a GitHub PR or posting any PR comment or review, start the body with:\n"
        f"<!-- taskmill:role={role} agent={username} engine={engine} ticket={ticket_key} -->\n"
        f"> 🤖 **Taskmill Agent:** `{username}` | **Role:** `{role}` | **Engine:** `[{engine}]`\n"
        f"> 📌 *Ref: {ref}*\n"
        "> ────────────────────────────────────────────────────────"
    )


_PERSONAL_MODE_INSTRUCTION: str = (
    "You are running in personal `gh` mode (all roles share one GitHub login): GitHub blocks "
    "formal `--approve` and `--request-changes` reviews on the same account's PR, so post PR "
    'reviews as comments (`gh pr review <url> --comment --body "..."` or API `event=COMMENT`) '
    "with your verdict in the body instead."
)


def _with_role_badge(q: AgentQuery, *, mcp_url: str | None = None) -> str:
    parts: list[str] = [q.prompt, role_badge_instruction(q, mcp_url=mcp_url)]
    if q.personal_mode:
        parts.append(_PERSONAL_MODE_INSTRUCTION)
    return "\n\n".join(parts)


def skill_paths_prompt(q: AgentQuery, skills_dir: str, *, mcp_url: str | None = None) -> str:
    """The turn's prompt for runtimes that read skills from disk rather than slash commands: a
    new session opens with the owner's opening prompt, rendered with each skill as its `SKILL.md`
    path, before the work. A resumed session has its skills in context and gets the work alone."""
    prompt: str = _with_role_badge(q, mcp_url=mcp_url)
    if q.session_id is not None:
        return prompt
    opening: str = render_opening_prompt(q.opening_prompt, q.opening_prompt_values(skills_dir))
    return f"{opening}\n\n{prompt}"


async def session_prompt(
    q: AgentQuery, *, mcp_url: str | None = None
) -> AsyncIterator[dict[str, Any]]:
    """The user messages of a turn, as the SDK's streamed prompt. A new session opens with the
    agent's role skill as a slash command, which the CLI dispatches, and the core skills to
    load. The work follows in a message marked `client_composed`: the CLI delivers it as
    written, so no slash command or `@path` inside the ticket's text is acted on. A resumed
    session has its skills in context already and gets the work alone."""
    if q.session_id is None:
        yield _user_message(opening_command(q), composed=False)
    yield _user_message(_with_role_badge(q, mcp_url=mcp_url), composed=True)


def _user_message(text: str, composed: bool) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "user",
        "message": {"role": "user", "content": text},
        "parent_tool_use_id": None,
        "session_id": "default",
    }
    return {**message, "client_composed": True} if composed else message
