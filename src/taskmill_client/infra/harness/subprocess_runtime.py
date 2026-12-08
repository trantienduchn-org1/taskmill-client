import asyncio
import json
import os
import signal
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from taskmill_client.core.domain.harness import (
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    InvalidAgentOutput,
)

# Where codex and antigravity look for project-local skills.
AGENTS_SKILLS_DIR: str = ".agents/skills"
# A line of stream-JSON output holds a whole command's output, so it can be long.
STDOUT_LINE_LIMIT: int = 16 * 1024 * 1024


@dataclass
class SubprocessTurnOutcome:
    """Exit status and stderr captured when a subprocess turn finishes."""

    returncode: int = 0
    stderr: str = ""


def decode_agent_output(
    who: str,
    data: dict[str, Any],
    q: AgentQuery,
    session_id: str,
    cost: float,
    activities: list[AgentActivity],
    usage: dict[str, Any] | None = None,
    *,
    report_error_usage: bool = False,
) -> AgentOutput:
    """Decode structured output or translate validation failure into `AgentRunError`."""
    try:
        return AgentOutput.decode(data, q, session_id, cost, activities, usage)
    except InvalidAgentOutput as error:
        if report_error_usage:
            raise AgentRunError(
                f"{who}: {error}", cost=cost, activities=activities, usage=usage
            ) from error
        raise AgentRunError(f"{who}: {error}", activities=activities) from error


async def send_stdin(process: asyncio.subprocess.Process, payload: str) -> None:
    """Write `payload` to the process's stdin and close it. A closed pipe means the process
    already exited; its exit status and stderr explain why, so this is not an error."""
    assert process.stdin is not None
    try:
        process.stdin.write(payload.encode())
        await process.stdin.drain()
        process.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def read_lines(stream: asyncio.StreamReader | None) -> AsyncIterator[bytes]:
    assert stream is not None
    async for line in stream:
        yield line


async def read_all(stream: asyncio.StreamReader | None) -> bytes:
    """Read stderr concurrently with stdout so neither pipe fills and stalls the child."""
    assert stream is not None
    return await stream.read()


async def reap_process(process: asyncio.subprocess.Process) -> None:
    """Ensure the child and its process group are gone when the turn ends (including on cancel
    or timeout)."""
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await process.wait()


async def stream_subprocess_turn(
    *,
    who: str,
    command_name: str,
    schema_body: dict[str, object],
    spawn: Callable[[Path], Awaitable[asyncio.subprocess.Process]],
    stdin_payload: str,
    read_line: Callable[[bytes], list[AgentActivity]],
    activities: list[AgentActivity],
    outcome: SubprocessTurnOutcome,
    on_line: Callable[[], None] | None = None,
) -> AsyncIterator[AgentActivity]:
    """Run one CLI turn with a temp output schema file, streaming stdout lines into `read_line`
    and populating `outcome` with the exit code and stderr."""
    with tempfile.TemporaryDirectory() as folder:
        schema: Path = Path(folder) / "output-schema.json"
        schema.write_text(json.dumps(schema_body))
        try:
            process = await spawn(schema)
        except OSError as error:
            raise AgentRunError(f"{who}: couldn't start {command_name}: {error}") from error
        stderr_task: asyncio.Task[bytes] = asyncio.create_task(read_all(process.stderr))
        try:
            await send_stdin(process, stdin_payload)
            async for line in read_lines(process.stdout):
                for activity in read_line(line):
                    activities.append(activity)
                    yield activity
                if on_line is not None:
                    on_line()
            outcome.returncode = await process.wait()
        finally:
            await reap_process(process)
        outcome.stderr = (await stderr_task).decode(errors="replace").strip()
