"""SandboxManager: a sandbox Pod for each session that needs one, and none left behind
(docs/design/cloud-native-phase5.md 3.5).

    manager = SandboxManager(pods, template, settings, core_pod="hare-core-0")
    await manager.start()                                # deletes what an earlier run left
    executor = manager.executor("s-1", workspace, bus)   # makes no Pod yet
    ...
    manager.release("s-1")                               # the session closed
    await manager.aclose()                               # hare-core stops

The first step that needs a session's sandbox starts it, and those that come meanwhile wait
for the same one; the last of them to be cancelled cancels the start. A step holds a Lease
on it, and a sandbox nobody holds is deleted once it is idle for long enough, or when
another session needs its place.

Deleting always runs in a task of its own: whoever gives a sandbox up (a cancelled turn, a
closed session) does not wait. Its place is only free again once the Pod is gone.

A Pod may still outlive its session here, when the Kubernetes API cannot be reached to
delete it or hare-core is killed. So start, and then every SWEEP_S, deletes every Pod with
this hare-core's label that it does not know; and Kubernetes deletes them all when
hare-core's own Pod is gone (ownerReferences).
"""

import asyncio
import contextlib
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from hare_code.agent.events import EventSink, SandboxChanged, SandboxState
from hare_code.agent.tools.base import ToolError
from hare_code.core.auth import new_token
from hare_code.sandbox.client import Endpoint, Lease, SandboxExecutor
from hare_code.sandbox.pods import Pod, Pods, PodsError
from hare_code.sandbox.protocol import DEFAULT_SANDBOX_PORT
from hare_code.sandbox.template import CORE_LABEL, SESSION_LABEL, Owner, PodTemplate, Sandbox

log = logging.getLogger(__name__)

POLL_S = 1.0  # between two looks at a Pod; httpx logs a line for each
LISTEN_TIMEOUT_S = 1.0
RETRY_S = 1.0
STOP_GRACE_S = 2  # what Kubernetes gives the runner to stop its commands
DELETE_TIMEOUT_S = 30.0
READY_TIMEOUT_S = 30.0  # for start: the Kubernetes API may be away for a moment
CLOSE_TIMEOUT_S = 10.0
END_TIMEOUT_S = 3.0  # for Kubernetes to say how a sandbox ended
SWEEP_S = 60.0


class SandboxError(Exception):
    """The sandboxes cannot be managed; the message says why."""


@dataclass(frozen=True)
class Settings:
    """clone_dir: where the workspace volume is mounted here. network_probe: host:port that
    only the network rules keep a sandbox from (sandbox.probe)."""

    clone_dir: Path
    network_probe: str
    max_sandboxes: int = 3
    start_timeout_s: float = 60.0
    idle_s: float = 15 * 60
    port: int = DEFAULT_SANDBOX_PORT


@dataclass(eq=False)
class _Box:
    """One sandbox, from when it is asked for until its Pod is gone."""

    session_id: str
    name: str
    workspace: Path
    events: EventSink
    token: str = field(repr=False)
    start: asyncio.Task[Endpoint] | None = None
    creating: asyncio.Task[None] | None = None
    holders: int = 0  # the steps that use it, or wait for it
    last_used: float = 0.0
    waiting_for: str | None = None  # what Kubernetes said it waits for, for a timeout
    retired: bool = False
    ended: str | None = None

    @property
    def ready(self) -> bool:
        start = self.start
        return (
            start is not None and start.done() and not start.cancelled() and not (start.exception())
        )

    def say(self, state: SandboxState, detail: str | None = None) -> None:
        self.events.emit(SandboxChanged(state=state, detail=detail))


class SandboxManager:
    def __init__(
        self,
        pods: Pods,
        template: PodTemplate,
        settings: Settings,
        *,
        core_pod: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """core_pod: the name of the Pod this runs in."""
        self._pods = pods
        self._template = template
        self._settings = settings
        self._core_pod = core_pod
        self._clock = clock
        self._owner: Owner | None = None
        self._boxes: dict[str, _Box] = {}  # by session; those that may still be used
        self._taken: set[str] = set()  # the names of Pods that hold a place, till they are gone
        self._deleting: dict[str, tuple[str, asyncio.Task[None]]] = {}  # name -> session, task
        self._admission = asyncio.Lock()
        self._closed = False

    # ---- hare-core's own life ----

    async def start(self) -> None:
        """Find this Pod, and delete every sandbox an earlier run left, before any session
        starts. SandboxError when that cannot be done."""
        error = "it took too long"
        try:
            async with asyncio.timeout(READY_TIMEOUT_S):
                while True:
                    try:
                        me = await self._pods.get(self._core_pod)
                        if me is None:
                            raise SandboxError(
                                f"no Pod is named {self._core_pod}: hare-core must run in one, "
                                "whose hostname is its name"
                            )
                        self._owner = Owner(me.name, me.uid)
                        await self._clear({CORE_LABEL: me.name})
                        return
                    except PodsError as exc:
                        if exc.refused:
                            raise SandboxError(str(exc)) from exc
                        error = str(exc)
                        log.warning("sandboxes are not ready yet: %s", exc)
                    await asyncio.sleep(RETRY_S)
        except TimeoutError:
            raise SandboxError(f"not ready within {READY_TIMEOUT_S:g}s: {error}") from None

    async def run_forever(self) -> None:
        """Delete idle sandboxes, and those nobody knows, until cancelled."""
        idle_s = self._settings.idle_s
        next_sweep = self._clock() + SWEEP_S
        while True:
            await asyncio.sleep(min(SWEEP_S, max(idle_s / 4, 1.0)))
            self.reap()
            if self._clock() >= next_sweep:
                next_sweep = self._clock() + SWEEP_S
                try:
                    await self.sweep()
                except PodsError as exc:
                    log.warning("cannot look for lost sandboxes: %s", exc)

    def reap(self) -> None:
        """Give up every sandbox that has been idle for too long."""
        idle_s = self._settings.idle_s
        for box in tuple(self._boxes.values()):
            if box.ready and not box.holders and self._clock() - box.last_used >= idle_s:
                self._retire(box, "stopped", f"idle for {idle_s / 60:g} minutes")

    async def sweep(self) -> None:
        """Delete this hare-core's Pods that no session has."""
        for pod in await self._pods.list({CORE_LABEL: self._core_pod}):
            if pod.name not in self._taken:  # looked up now: the list may be older
                log.warning("deleting a sandbox nobody knows", extra={"pod": pod.name})
                await self._pods.delete(pod.name, STOP_GRACE_S)

    async def aclose(self) -> None:
        """Delete every sandbox, and wait for that, but not for ever."""
        self._closed = True
        for box in tuple(self._boxes.values()):
            self._retire(box)
        if tasks := {task for _, task in self._deleting.values()}:
            _, left = await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT_S)
            if left:  # their ownerReferences, or the next start, see to them
                log.warning("sandboxes not deleted in time", extra={"count": len(left)})
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)
        await self._pods.aclose()

    # ---- a session's sandbox ----

    def executor(self, session_id: str, workspace: Path, events: EventSink) -> SandboxExecutor:
        """What runs the session's tools. events: hears of its sandbox (SandboxChanged)."""
        return SandboxExecutor(lambda: self._lease(session_id, workspace, events))

    def release(self, session_id: str) -> None:
        """The session is closed: delete its sandbox, if it has one. Does not wait."""
        if (box := self._boxes.get(session_id)) is not None:
            self._retire(box)

    async def gone(self, session_id: str) -> None:
        """Return once the session has no sandbox left, not even one from before, so that
        this process may read its workspace. SandboxError when that cannot be made sure."""
        self.release(session_id)
        try:
            async with asyncio.timeout(DELETE_TIMEOUT_S):
                await self._alone(session_id)
        except TimeoutError:
            raise SandboxError("its earlier sandbox is still being deleted") from None
        except PodsError as exc:
            raise SandboxError(f"cannot tell whether its earlier sandbox is gone: {exc}") from exc

    @contextlib.asynccontextmanager
    async def _lease(
        self, session_id: str, workspace: Path, events: EventSink
    ) -> AsyncIterator[Lease]:
        box = self._boxes.get(session_id)
        if box is None:
            if self._closed:
                raise ToolError("hare-core is shutting down")
            box = _Box(session_id, _pod_name(session_id), workspace, events, new_token())
            self._boxes[session_id] = box
            box.start = asyncio.create_task(self._start(box))
        assert box.start is not None
        box.holders += 1
        try:
            if not box.start.done():
                # wait, not await: a cancel here is one step's, and others may wait too.
                await asyncio.wait({box.start})
            if box.start.cancelled():
                raise ToolError("the sandbox was stopped before it was ready")
            if (error := box.start.exception()) is not None:
                raise ToolError(str(error)) from None
            endpoint = box.start.result()
            held = box

            async def lost() -> str | None:
                return await self._lost(held)

            yield Lease(endpoint, lost)
        finally:
            box.holders -= 1
            box.last_used = self._clock()
            if not box.holders and not box.start.done():
                self._retire(box, "stopped", "cancelled as it started")

    async def _lost(self, box: _Box) -> str | None:
        """Give up a sandbox that is of no use any more; how it ended, if it has."""
        if box.retired:  # another step found out first
            return box.ended
        try:
            async with asyncio.timeout(END_TIMEOUT_S):
                while not box.retired:
                    pod = await self._pods.get(box.name)
                    if pod is None:
                        box.ended = "its Pod was deleted"
                        break
                    if pod.ended is not None:
                        _log_end(box, pod)
                        box.ended = pod.ended
                        break
                    await asyncio.sleep(POLL_S)
        except (TimeoutError, PodsError):
            pass  # it still runs, or there is no telling: it goes all the same
        finally:
            self._retire(box, "stopped", box.ended or "it stopped answering")
        return box.ended

    # ---- starting one ----

    async def _start(self, box: _Box) -> Endpoint:
        """Make the Pod and wait until its runner listens. ToolError when it does not."""
        limit_s = self._settings.start_timeout_s
        try:
            try:
                async with asyncio.timeout(limit_s):
                    return await self._started(box)
            except TimeoutError:
                why = f": {box.waiting_for}" if box.waiting_for else ""
                raise ToolError(f"the sandbox did not start within {limit_s:g}s{why}") from None
            except PodsError as exc:
                raise ToolError(f"the sandbox cannot be started: {exc}") from None
        except ToolError as exc:
            log.warning("sandbox failed to start: %s", exc, extra=_about(box))
            self._retire(box, "failed", str(exc))
            raise
        except BaseException:
            self._retire(box)
            raise

    async def _started(self, box: _Box) -> Endpoint:
        began = time.monotonic()
        await self._alone(box.session_id)
        await self._admit(box)
        box.say("starting")
        # A task of its own: a request that is cut short may or may not have made the Pod,
        # so _delete waits for its end.
        box.creating = asyncio.create_task(self._pods.create(self._manifest(box)))
        await asyncio.shield(box.creating)
        port = self._settings.port
        host = await self._listening(box, port)
        log.info(
            "sandbox ready",
            extra={**_about(box), "duration_ms": int((time.monotonic() - began) * 1000)},
        )
        box.say("ready")
        box.last_used = self._clock()
        return Endpoint(host, port, box.token)

    async def _admit(self, box: _Box) -> None:
        """Take one of the max_sandboxes places, from the longest idle one if need be."""
        async with self._admission:
            while len(self._taken) >= self._settings.max_sandboxes:
                going = {t for name, (_, t) in self._deleting.items() if name in self._taken}
                if not going:
                    idle = [b for b in self._boxes.values() if b.ready and not b.holders]
                    if not idle:
                        raise ToolError(
                            f"no sandbox is free: all {self._settings.max_sandboxes} are busy "
                            "(HARE_SANDBOX_MAX). Try again later"
                        )
                    oldest = min(idle, key=lambda b: b.last_used)
                    self._retire(oldest, "stopped", "another session needed its place")
                    continue
                await asyncio.wait(going, return_when=asyncio.FIRST_COMPLETED)
            self._taken.add(box.name)

    def _manifest(self, box: _Box) -> Mapping[str, object]:
        if self._owner is None:
            raise RuntimeError("start() the SandboxManager first")
        settings = self._settings
        environ = {
            "HARE_SANDBOX_TOKEN": box.token,
            "HARE_SANDBOX_WORKSPACE": str(box.workspace),
            "HARE_SANDBOX_SESSION": box.session_id,
            "HARE_SANDBOX_NETWORK_PROBE": settings.network_probe,
            "HARE_SANDBOX_START_TIMEOUT": f"{settings.start_timeout_s:g}",
            "HARE_SANDBOX_PORT": str(settings.port),
        }
        sub_path = box.workspace.relative_to(settings.clone_dir.resolve())
        sandbox = Sandbox(box.name, box.session_id, box.workspace, PurePosixPath(sub_path), environ)
        return self._template.pod(sandbox, self._owner)

    async def _listening(self, box: _Box, port: int) -> str:
        """Wait for the runner, which listens once its network is closed in; its address."""
        while True:
            try:
                pod = await self._pods.get(box.name)
            except PodsError as exc:
                if exc.refused:
                    raise
                box.waiting_for = str(exc)
            else:
                if pod is None:
                    raise ToolError("the sandbox was deleted before it was ready")
                if pod.ended is not None:
                    _log_end(box, pod)
                    raise ToolError(f"the sandbox ended before it was ready: {pod.ended}")
                box.waiting_for = pod.waiting
                if pod.ip is not None:
                    if await _connects(pod.ip, port):
                        return pod.ip
                    box.waiting_for = pod.waiting or "its runner does not listen yet"
            await asyncio.sleep(POLL_S)

    # ---- ending one ----

    def _retire(
        self, box: _Box, state: SandboxState | None = None, detail: str | None = None
    ) -> None:
        """No step gets this sandbox any more, and its Pod is deleted. state: tell the
        session; None when it is over, or knows. Again is harmless."""
        if box.retired:
            return
        box.retired = True
        if self._boxes.get(box.session_id) is box:
            del self._boxes[box.session_id]
        assert box.start is not None
        if not box.start.done() and box.start is not asyncio.current_task():
            box.start.cancel()
        self._deleting[box.name] = (box.session_id, asyncio.create_task(self._delete(box)))
        if state is not None:
            box.say(state, detail)
        log.info("sandbox given up", extra={**_about(box), "why": detail})

    async def _delete(self, box: _Box) -> None:
        try:
            assert box.start is not None
            await asyncio.gather(box.start, return_exceptions=True)
            if box.creating is None:
                return
            await asyncio.gather(box.creating, return_exceptions=True)
            async with asyncio.timeout(DELETE_TIMEOUT_S):
                while True:
                    try:
                        await self._end(box.name)
                        return
                    except PodsError as exc:
                        log.warning("cannot delete a sandbox yet: %s", exc, extra=_about(box))
                    await asyncio.sleep(RETRY_S)
        except TimeoutError:
            log.error("sandbox not deleted; the next sweep tries again", extra=_about(box))
        finally:
            self._taken.discard(box.name)
            self._deleting.pop(box.name, None)

    async def _end(self, name: str) -> None:
        """Delete a Pod and return once it is gone, its processes with it."""
        await self._pods.delete(name, STOP_GRACE_S)
        while await self._pods.get(name) is not None:
            await asyncio.sleep(POLL_S)

    async def _clear(self, labels: Mapping[str, str]) -> None:
        for pod in await self._pods.list(labels):
            log.info("deleting a sandbox an earlier run left", extra={"pod": pod.name})
            await self._end(pod.name)

    async def _alone(self, session_id: str) -> None:
        """Until the session has no sandbox left: never two in one workspace. Also asks
        Kubernetes, as a delete may have been given up for the sweep to do."""
        while tasks := {task for owner, task in self._deleting.values() if owner == session_id}:
            await asyncio.wait(tasks)
        await self._clear({CORE_LABEL: self._core_pod, SESSION_LABEL: session_id})


async def _connects(host: str, port: int) -> bool:
    try:
        async with asyncio.timeout(LISTEN_TIMEOUT_S):
            _, writer = await asyncio.open_connection(host, port)
    except OSError:  # a TimeoutError is one
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


def _pod_name(session_id: str) -> str:
    """A new one each time, so a Pod that is still being deleted is never taken for it."""
    label = re.sub(r"[^a-z0-9]+", "-", session_id.lower()).strip("-")
    return f"sandbox-{label}-{secrets.token_hex(3)}"


def _about(box: _Box) -> dict[str, str]:
    return {"session_id": box.session_id, "pod": box.name}


def _log_end(box: _Box, pod: Pod) -> None:
    log.warning("sandbox ended: %s", pod.ended, extra={**_about(box), "last_words": pod.last_words})
