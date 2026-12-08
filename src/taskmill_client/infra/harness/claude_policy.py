import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from claude_agent_sdk import (
    ClaudeAgentOptions,
    EffortLevel,
    HookContext,
    HookInput,
    HookJSONOutput,
    HookMatcher,
    PermissionMode,
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

from taskmill_client.core.domain.fleet import AGENTS_MD, PROTOCOL_SKILL_NAME
from taskmill_client.core.domain.harness import Agent, AgentActivity, AgentQuery

# Carried over from v2 (agent_service.NEVER_MOVE_A_TICKET): an agent never edits issues on
# GitHub, and no agent merges PRs directly (taskmill client handles post-turn merges).
NEVER_MOVE_WORK: list[str] = [
    "Bash(gh issue edit:*)",
    "Bash(gh issue close:*)",
    "Bash(gh issue reopen:*)",
    "Bash(gh issue comment:*)",
    "Bash(gh label:*)",
    "Bash(gh project:*)",
]
MERGE: str = "Bash(gh pr merge:*)"
DIRECT_MERGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh\s+pr\s+merge\b"),
    re.compile(r"(?:pulls/\d+/merge|\bmergePullRequest\b)"),
    re.compile(
        r"\bgit(?:\s+-C\s+\S+|\s+--git-dir(?:=|\s+)\S+|\s+--work-tree(?:=|\s+)\S+)*"
        r"\s+push\b[^\n;&|]*(?:^|[\s:])(?:refs/heads/)?(?:main|master)(?=$|[\s;&|'\"])"
    ),
)

DENIED_UNATTENDED: str = (
    "Denied: this run is unattended, so nothing can approve a tool that needs permission."
    " Work with the tools you already have."
)

MCP_SERVER: str = "board"
# The CLI's own environment carries the board token; its --mcp-config names only this variable,
# which the CLI expands, since every local user can read a process's arguments (`ps`).
BOARD_TOKEN_ENV: str = "TASKMILL_BOARD_TOKEN"
# The tool the model loads a skill with.
SKILL_TOOL: str = "Skill"
SKILLS_DIR: str = ".claude/skills"
AGENTS_SKILLS_DIR: str = ".agents/skills"
# The longest input of a refused tool call kept in its `denied` activity.
DENIED_INPUT_LIMIT: int = 2000


def build_claude_options(
    mcp_url: str,
    query: AgentQuery,
    denied: asyncio.Queue[AgentActivity],
) -> ClaudeAgentOptions:
    """Build SDK options enforcing the agent's tool, path, MCP, and merge-guard policy."""
    agent: Agent = query.agent
    return ClaudeAgentOptions(
        cwd=str(agent.cwd),
        # `.claude/skills` symlinks to `.agents/skills` (all available skills), while `skills`
        # allow-lists this turn's opening skills for the Skill tool. The skill folders stay
        # readable for any file a skill points to.
        skills=query.opening_skills(),
        add_dirs=list(agent.skills_roots),
        model=agent.model,
        permission_mode=cast(PermissionMode, agent.permission_mode),
        effort=cast(EffortLevel, agent.effort),
        # Only the built-in tools the agent is configured with exist for it: everything else
        # in the CLI, such as SendMessage to other local sessions, stays out of reach.
        tools=_builtin_tools(agent.allowed_tools),
        # ...and the only MCP server is the board's, not the account's connectors.
        strict_mcp_config=True,
        # No user settings, hooks or skills from the owner's ~/.claude; and its CLAUDE.md is
        # excluded because the CLI would still pick it up from the cwd's ancestor walk.
        setting_sources=["project"],
        settings=json.dumps({"claudeMdExcludes": [str(Path.home() / ".claude" / "CLAUDE.md")]}),
        allowed_tools=[*_scope_paths(query), f"mcp__{MCP_SERVER}__*"],
        mcp_servers={
            MCP_SERVER: {
                "type": "http",
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer ${{{BOARD_TOKEN_ENV}}}"},
            }
        },
        disallowed_tools=[
            *NEVER_MOVE_WORK,
            MERGE,
            *_protect([*agent.skills_roots, *_skill_folders(query)]),
            # The owner's rules and server-synced protocol skill in the cwd: readable, not editable
            # via Claude's Edit/Write tools. Cross-runtime guarantee (Claude, Codex, Antigravity)
            # is restoration on the next <=120s fleet sync.
            f"Edit(/{agent.cwd / AGENTS_MD})",
            f"Edit(/{agent.cwd / AGENTS_SKILLS_DIR / PROTOCOL_SKILL_NAME}/**)",
            f"Edit(/{agent.cwd / SKILLS_DIR / PROTOCOL_SKILL_NAME}/**)",
            *agent.disallowed_tools,
        ],
        can_use_tool=deny_unattended(denied),
        hooks={"PreToolUse": [HookMatcher(matcher="Bash", hooks=[block_direct_merge()])]},
        env={**agent.env, BOARD_TOKEN_ENV: query.board_token},
        resume=query.session_id,
        output_format={"type": "json_schema", "schema": query.output_schema()},
    )


def block_direct_merge() -> Callable[
    [HookInput, str | None, HookContext], Awaitable[HookJSONOutput]
]:
    """Best-effort PreToolUse Bash guard blocking direct PR merges and pushes to main/master."""

    async def check(
        hook_input: HookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        command: str = str(
            cast(dict[str, Any], hook_input.get("tool_input", {})).get("command", "")
        )
        if any(pattern.search(command) for pattern in DIRECT_MERGE_PATTERNS):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Direct merge or push to main/master is blocked: "
                        "taskmill client runs the merge gate post-turn."
                    ),
                }
            }
        return {}

    return check


def deny_unattended(
    denied: asyncio.Queue[AgentActivity],
) -> Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResultAllow | PermissionResultDeny],
]:
    """Refuses every tool call that the allow rules don't cover, and puts a `denied`
    activity for it on `denied`, which the query yields in order beside the turn's others."""

    async def deny(
        tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
    ) -> PermissionResultAllow | PermissionResultDeny:
        command: Any = tool_input.get("command")
        what: str = (
            f"{tool_name}: {command}"
            if tool_name == "Bash" and isinstance(command, str)
            else f"{tool_name} {json.dumps(tool_input, ensure_ascii=False)}"
        )
        if len(what) > DENIED_INPUT_LIMIT:
            what = f"{what[:DENIED_INPUT_LIMIT]}... ({len(what)} chars)"
        denied.put_nowait(AgentActivity("denied", what))
        return PermissionResultDeny(message=f"{DENIED_UNATTENDED} (tool: {tool_name})")

    return deny


def _builtin_tools(allowed_tools: list[str]) -> list[str]:
    """Tool names from allow rules such as `Bash(git:*)`, once each, and always `Skill`: the
    SDK allows the agent's skills but does not add the tool itself to `tools`, and without it
    the agent loads nothing."""
    return sorted({rule.split("(")[0] for rule in allowed_tools} | {SKILL_TOOL})


def _scope_paths(query: AgentQuery) -> list[str]:
    """The agent's allow rules, with a bare Read, Grep or Glob (which reads the whole
    machine, keys included) narrowed to the reference folders in the settings, and a bare
    Edit or Write (which writes anywhere, and skips can_use_tool) narrowed to the agent's
    own folder, where its worktrees live too. Its own folder and its skills are working
    directories, readable without a rule; Read rules cover Grep and Glob too, and Edit
    rules cover Write too.
    Shell commands can still write anywhere; only a sandbox closes that."""
    reads: set[str] = {"Read", "Grep", "Glob"}
    writes: set[str] = {"Edit", "Write"}
    agent: Agent = query.agent
    rules: list[str] = [rule for rule in agent.allowed_tools if rule not in reads | writes]
    if reads & set(agent.allowed_tools):
        rules += [f"Read(/{d}/**)" for d in agent.read_dirs]
        rules += [f"Read(/{d}/**)" for d in _skill_folders(query)]
    if writes & set(agent.allowed_tools):
        rules.append(f"Edit(/{agent.cwd}/**)")
    return rules


def _skill_folders(query: AgentQuery) -> list[Path]:
    """Every path a skill is reachable by: its link in the agent's folder, its folder in the
    skill path, and the real folder behind that, since skills there may be links in turn.
    The CLI wants a rule for each path of such a chain; the working directories cover none
    of them, so without these the agent loads a skill but cannot read the reference files
    beside its SKILL.md."""
    agent: Agent = query.agent
    folders: list[Path] = []
    for name in query.opening_skills():
        if name == PROTOCOL_SKILL_NAME:
            folders += [agent.cwd / SKILLS_DIR / name, agent.cwd / AGENTS_SKILLS_DIR / name]
            continue
        for root in agent.skills_roots:
            folders += [agent.cwd / SKILLS_DIR / name, root / name, (root / name).resolve()]
    return list(dict.fromkeys(folders))


def _protect(folders: list[Path]) -> list[str]:
    """Take back the write access that adding a skills root grants (v2's `protect`), and
    keep the skills' real folders read-only too.
    An Edit rule covers every file-editing tool, Write included.
    Shell commands can still write there; only a sandbox closes that."""
    return [f"Edit(/{root}/**)" for root in folders]
