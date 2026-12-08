import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from taskmill_client.core.domain.actor import Role, is_safe_username
from taskmill_client.core.domain.errors import UnauthorizedError
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest, RegisterKeyResult
from taskmill_client.core.port.manager_control_plane import ManagerControlPlane
from taskmill_client.core.service.harness.agent_runspace_cleanup import (
    CleanupOutcome,
    cleanup_agent_runspace,
)
from taskmill_client.core.service.harness.agent_sandbox_sync import (
    filter_reserved_skills,
    sync_agents_md,
    sync_protocol_skill,
    sync_skills,
)
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.local_key import key_is_usable, register_new_local_key
from taskmill_client.core.service.harness.ticket_workspace_cleanup import cleanup_ticket_workspace
from taskmill_client.pkg.client_protocol import UpgradeRequiredError
from taskmill_client.pkg.skills import SkillFolder

logger = logging.getLogger(__name__)

FLEET_POLL_SECONDS: float = 120.0


@dataclass(frozen=True)
class WorkerSpec:
    provider: AgentProvider
    model: str
    permission_mode: str
    effort: str
    allowed_tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    core_skills: tuple[str, ...] = ()
    has_protocol_skill: bool = False

    @staticmethod
    def of(m: AgentManifest) -> "WorkerSpec":
        return WorkerSpec(
            provider=m.provider,
            model=m.model,
            permission_mode=m.permission_mode,
            effort=m.effort,
            allowed_tools=tuple(m.allowed_tools),
            disallowed_tools=tuple(m.disallowed_tools),
            core_skills=tuple(m.core_skills),
            has_protocol_skill=bool(m.protocol_skill.strip()),
        )


@dataclass
class RetiringWorker:
    """A worker that is being drained or stopped in the background, and the task doing it."""

    worker: AgentWorker
    task: "asyncio.Task[None]"


class AgentManager:
    """Reconciles the fleet defined on the control plane with local agent keys, workspace
    folders, and running AgentWorker daemons (ADR 0014-2 & ADR 0016 §1 / §2).

    A worker that leaves is drained or stopped in a background task, never awaited under the
    lock; a new worker for the same agent starts only once the old one has let go of its daemon
    lock. A 401 on a manager route, or a 426 (the server does not support this client's API
    version), halts the manager: its workers are drained, its loops end and
    `halted` is set, so the operator logs in again and restarts it."""

    def __init__(
        self,
        control_plane: ManagerControlPlane,
        worker_factory: Callable[[AgentManifest, Path], AgentWorker],
        sandbox_root: Path,
        agent_keys_dir: Path,
        skills: SkillFolder,
        fleet_poll_seconds: float = FLEET_POLL_SECONDS,
        validate_roles: Callable[[set[Role]], None] | None = None,
        allowed_roles: set[Role] | None = None,
    ) -> None:
        self._control_plane = control_plane
        self._worker_factory = worker_factory
        self._sandbox_root = sandbox_root
        self._agent_keys_dir = agent_keys_dir
        self._skills = skills
        self._fleet_poll_seconds = fleet_poll_seconds
        self._validate_roles = validate_roles
        self._allowed_roles = allowed_roles
        self._roles_validated = False
        self._skipped_unconfigured_roles: set[int] = set()

        self._workers: dict[int, AgentWorker] = {}
        self._specs: dict[int, WorkerSpec] = {}
        self._retiring: dict[int, RetiringWorker] = {}
        self._cleanup_tasks: dict[int, asyncio.Task[None]] = {}
        self._settled_runspace_cleanups: set[int] = set()
        self._lock = asyncio.Lock()
        self._resync = asyncio.Event()
        self.halted = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._stopping = False

    @property
    def running_workers(self) -> dict[int, AgentWorker]:
        return dict(self._workers)

    async def start(self) -> None:
        """Start listening to M1 stream and running fallback fleet polling."""
        self._stopping = False
        await self.report_available_skills()
        await self.sync_once()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="agent-manager-poll")
        # M1 wakes are best-effort: one sent before the stream subscribes (at start or on
        # reconnect) is lost, and the worker's RECHECK_SECONDS recheck picks the work up.
        self._stream_task = asyncio.create_task(self._stream_loop(), name="agent-manager-stream")

    async def _stop_loops(self) -> None:
        for task in (self._poll_task, self._stream_task):
            if task is not None:
                task.cancel()
        if self._poll_task is not None:
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        if self._stream_task is not None:
            with suppress(asyncio.CancelledError):
                await self._stream_task
            self._stream_task = None

    async def drain(self) -> None:
        """Graceful shutdown: stop listening for fleet/work changes, retire every active worker
        without cancelling turns in flight, and wait until all retiring workers exit."""
        self._stopping = True
        await self._stop_loops()
        async with self._lock:
            for aid in list(self._workers):
                self._retire(aid, stop=False)
        await self.wait_retired()
        await self._wait_cleanup_tasks()

    async def stop(self) -> None:
        """Shutdown: stop listening and stop every worker, cancelling turns in flight so their
        requests stay open and report `interrupted` (ADR 0016 §4 Row 3)."""
        self._stopping = True
        await self._stop_loops()

        async with self._lock:
            retiring = list(self._retiring.values())
            stopping = [*self._workers.values(), *(r.worker for r in retiring)]
            self._workers.clear()
            self._specs.clear()
            await asyncio.gather(*(self._stop_logged(w) for w in stopping))
            await asyncio.gather(*(r.task for r in retiring))
        await self._wait_cleanup_tasks()

    async def wait_retired(self) -> None:
        """Wait for every worker being drained or stopped in the background to finish."""
        tasks = {r.task for r in self._retiring.values()}
        if tasks:
            # `wait`, not `gather`: cancelling the waiter must not cancel the drains.
            await asyncio.wait(tasks)

    async def _wait_cleanup_tasks(self) -> None:
        """Wait for any in-flight runspace cleanup tasks to finish without cancelling them."""
        tasks = set(self._cleanup_tasks.values())
        if tasks:
            # `wait`, not `gather`: cancelling the waiter must not cancel `to_thread` rmtree.
            await asyncio.wait(tasks)

    async def sync_once(self) -> None:
        """Reconcile the local state with the server fleet manifests, agent by agent."""
        async with self._lock:
            if self._stopping or self.halted.is_set():
                return
            try:
                manifests = await self._control_plane.get_agents()
                if self._stopping or self.halted.is_set():
                    return
                await self._reconcile_fleet(manifests)
            except UnauthorizedError as error:
                self._halt_unauthorized(error)
            except UpgradeRequiredError as error:
                self._halt(str(error))

    async def report_available_skills(self) -> None:
        """Report the client's available skill names once on startup and on SSE reconnect."""
        if self._stopping or self.halted.is_set():
            return
        available: list[str] = filter_reserved_skills(
            await asyncio.to_thread(self._skills.available),
            self._skills.root,
        )
        try:
            await self._control_plane.report_available_skills(available)
        except UnauthorizedError as error:
            self._halt_unauthorized(error)
        except UpgradeRequiredError as error:
            self._halt(str(error))
        except Exception:
            logger.exception("Available skills could not be reported; continuing")

    async def _reconcile_fleet(self, manifests: list[AgentManifest]) -> None:
        live = {m.actor_id: m for m in manifests if m.archived_at is None}
        if not self._roles_validated:
            if self._validate_roles is not None:
                self._validate_roles({m.role for m in live.values()})
            self._roles_validated = True
        for aid in [aid for aid in self._workers if aid not in live]:
            self._retire(aid, stop=False)
        self._settled_runspace_cleanups.intersection_update(
            {m.actor_id for m in manifests if m.archived_at is not None}
        )
        for m in manifests:
            if (
                m.archived_at is not None
                and m.actor_id not in self._workers
                and m.actor_id not in self._retiring
            ):
                self._schedule_runspace_cleanup(m.actor_id, m.username)
        self._skipped_unconfigured_roles.intersection_update(live)
        # Blocking disk read, once per sync rather than once per agent.
        available: list[str] = filter_reserved_skills(
            await asyncio.to_thread(self._skills.available),
            self._skills.root,
        )
        for m in live.values():
            if self._allowed_roles is not None and m.role not in self._allowed_roles:
                if m.actor_id not in self._skipped_unconfigured_roles:
                    logger.warning(
                        "Skipping agent %s: role %s has no configured GitHub App",
                        m.username,
                        m.role.value,
                    )
                    self._skipped_unconfigured_roles.add(m.actor_id)
                continue
            try:
                await self._reconcile_agent(m, available)
            except (UnauthorizedError, UpgradeRequiredError):
                raise
            except Exception:
                logger.exception(
                    "Agent %s could not be reconciled; continuing with the others", m.username
                )

    async def _reconcile_agent(self, m: AgentManifest, available: list[str]) -> None:
        if not is_safe_username(m.username):
            logger.warning(
                "Skipping reconciliation for agent %r (%s): unsafe username",
                m.username,
                m.actor_id,
            )
            return
        if not m.has_keys:
            m = await self._provision_key(m)
        key_file = self._agent_keys_dir / f"{m.username}.pem"
        if not await key_is_usable(m, key_file):
            self._retire(m.actor_id, stop=True)
            return
        (self._sandbox_root / m.username / "_repos").mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._sync_agents_md, m)
        try:
            await asyncio.to_thread(self._sync_skills, m, available)
        except Exception:
            logger.exception("Skills of agent %s could not be linked; continuing", m.username)
        try:
            await asyncio.to_thread(self._sync_protocol_skill, m)
        except Exception:
            logger.exception(
                "Protocol skill of agent %s could not be synced; continuing", m.username
            )
        if m.status == AgentStatus.DEACTIVATED:
            self._retire(m.actor_id, stop=False)
            return
        await self._ensure_worker(m, key_file)
        if (worker := self._workers.get(m.actor_id)) is not None:
            worker.opening_prompt = m.opening_prompt

    def _sync_skills(self, m: AgentManifest, available: list[str]) -> None:
        sync_skills(self._sandbox_root, self._skills, m, available)

    def _sync_agents_md(self, m: AgentManifest) -> None:
        sync_agents_md(self._sandbox_root, m)

    def _sync_protocol_skill(self, m: AgentManifest) -> None:
        sync_protocol_skill(self._sandbox_root, m)

    async def _provision_key(self, m: AgentManifest) -> AgentManifest:
        logger.info("Agent %s has no keys; generating RSA key pair locally", m.username)
        key_file = self._agent_keys_dir / f"{m.username}.pem"
        res: RegisterKeyResult = await register_new_local_key(
            self._control_plane, m.actor_id, key_file, rotate=False
        )
        return replace(m, has_keys=True, active_key_fingerprints=[res.fingerprint])

    async def _ensure_worker(self, m: AgentManifest, key_file: Path) -> None:
        spec = WorkerSpec.of(m)
        if m.actor_id in self._workers:
            if self._specs.get(m.actor_id) == spec:
                return
            logger.info("Agent %s configuration changed; restarting worker", m.username)
            self._retire(m.actor_id, stop=False)
        if m.actor_id in self._retiring:
            logger.info("Agent %s: waiting for the previous worker to finish", m.username)
            return
        logger.info("Starting worker for agent %s", m.username)
        new_worker = self._worker_factory(m, key_file)
        await new_worker.start()
        self._workers[m.actor_id] = new_worker
        self._specs[m.actor_id] = spec

    def _retire(self, actor_id: int, stop: bool) -> None:
        """Hand the agent's worker to a background task that drains it (waits for its turn) or
        stops it (cancels its turn); the next sync starts any replacement once it is done."""
        worker = self._workers.pop(actor_id, None)
        self._specs.pop(actor_id, None)
        if worker is None:
            return
        task = asyncio.create_task(
            self._release(actor_id, worker, stop), name=f"retire-agent-{actor_id}"
        )
        self._retiring[actor_id] = RetiringWorker(worker, task)

    async def _release(self, actor_id: int, worker: AgentWorker, stop: bool) -> None:
        try:
            await (self._stop_logged(worker) if stop else self._drain_logged(worker))
        finally:
            self._retiring.pop(actor_id, None)
            self._resync.set()

    def _schedule_runspace_cleanup(self, actor_id: int, username: str) -> None:
        if (
            self._stopping
            or actor_id in self._cleanup_tasks
            or actor_id in self._settled_runspace_cleanups
        ):
            return
        if not is_safe_username(username):
            logger.warning("Refusing runspace cleanup for unsafe username: %r", username)
            self._settled_runspace_cleanups.add(actor_id)
            return
        self._cleanup_tasks[actor_id] = asyncio.create_task(
            self._run_runspace_cleanup(actor_id, username),
            name=f"cleanup-runspace-{actor_id}",
        )

    async def _run_runspace_cleanup(self, actor_id: int, username: str) -> None:
        try:
            outcome = await asyncio.to_thread(cleanup_agent_runspace, self._sandbox_root, username)
            if outcome in (
                CleanupOutcome.REMOVED,
                CleanupOutcome.ABSENT,
                CleanupOutcome.REFUSED,
            ):
                self._settled_runspace_cleanups.add(actor_id)
        except Exception:
            logger.warning(
                "Best-effort runspace cleanup task failed for %s", username, exc_info=True
            )
        finally:
            self._cleanup_tasks.pop(actor_id, None)

    @staticmethod
    async def _stop_logged(worker: AgentWorker) -> None:
        try:
            await worker.stop()
        except Exception:
            logger.exception("Could not stop the worker of %s", worker.agent.actor.username)

    @staticmethod
    async def _drain_logged(worker: AgentWorker) -> None:
        try:
            await worker.drain()
        except Exception:
            logger.exception("Could not drain the worker of %s", worker.agent.actor.username)

    def _halt_unauthorized(self, error: UnauthorizedError) -> None:
        self._halt(
            f"The manager token was refused ({error}). Run 'taskmill login' and start"
            " 'taskmill up' again."
        )

    def _halt(self, reason: str) -> None:
        if self.halted.is_set():
            return
        logger.error("%s", reason)
        self.halted.set()
        for aid in list(self._workers):
            self._retire(aid, stop=False)

    async def _poll_loop(self) -> None:
        while not self._stopping and not self.halted.is_set():
            with suppress(TimeoutError):
                async with asyncio.timeout(self._fleet_poll_seconds):
                    await self._resync.wait()
            if self._stopping or self.halted.is_set():
                break
            self._resync.clear()
            try:
                await self.sync_once()
            except Exception as e:
                logger.error("Error in agent-manager poll sync: %s", e)

    async def _stream_loop(self) -> None:
        while not self._stopping and not self.halted.is_set():
            try:
                async for event in self._control_plane.stream():
                    if self._stopping or self.halted.is_set():
                        break
                    if event.kind == "fleet_changed":
                        logger.debug("fleet_changed received via SSE stream; triggering sync")
                        await self.sync_once()
                    elif event.kind == "work_changed":
                        if event.actor_id is not None and event.actor_id in self._workers:
                            logger.debug(
                                "work_changed received for actor %s; waking worker", event.actor_id
                            )
                            self._workers[event.actor_id].wake()
                    elif event.kind == "ticket_closed" and event.ticket_key:
                        busy_sandboxes = self._busy_sandboxes(event.ticket_key)
                        await asyncio.to_thread(
                            cleanup_ticket_workspace,
                            self._sandbox_root,
                            event.ticket_key,
                            busy_sandboxes,
                        )
                        if busy_sandboxes:
                            asyncio.create_task(
                                self._cleanup_when_idle(event.ticket_key),
                                name=f"cleanup-{event.ticket_key}",
                            )
            except asyncio.CancelledError:
                break
            except UnauthorizedError as error:
                self._halt_unauthorized(error)
            except UpgradeRequiredError as error:
                self._halt(str(error))
            except Exception as e:
                logger.warning("Agent manager SSE stream disconnected (%s); reconnecting in 5s", e)
                # Wakes sent while disconnected are lost; see the note in start().
                await asyncio.sleep(5.0)
                if not self._stopping:
                    with suppress(Exception):
                        await self.report_available_skills()
                        await self.sync_once()

    def _busy_sandboxes(self, ticket_key: str) -> set[Path]:
        return {
            w.agent.cwd
            for w in self._workers.values()
            if w.current is not None and w.current.ticket_key == ticket_key
        }

    async def _cleanup_when_idle(self, ticket_key: str) -> None:
        """Retry workspace cleanup once workers finish reporting the closing turn."""
        for _ in range(10):
            await asyncio.sleep(0.5)
            if self._stopping:
                return
            busy = self._busy_sandboxes(ticket_key)
            if not busy:
                await asyncio.to_thread(
                    cleanup_ticket_workspace, self._sandbox_root, ticket_key, busy
                )
                return
