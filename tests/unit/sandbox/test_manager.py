"""SandboxManager with a Kubernetes API in memory (docs/design/cloud-native-phase5.md 3.5):
one Pod for a session however many ask, and none left however it ends."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.sandboxes import CORE_POD, TEMPLATE, FakeKubernetes, environ_of

from hare_code.agent.events import RecordingSink, SandboxChanged
from hare_code.agent.tools import ToolError
from hare_code.sandbox import manager as module
from hare_code.sandbox.client import Lease
from hare_code.sandbox.manager import SandboxError, SandboxManager, Settings
from hare_code.sandbox.template import CORE_LABEL, SESSION_LABEL, PodTemplate


class World:
    """A manager, its Kubernetes, and a clock. listening: whether runners listen yet."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.api = FakeKubernetes()
        self.api.add(CORE_POD)
        self.now = 0.0
        self.listening = True
        self.events: dict[str, RecordingSink] = {}
        (root / "token").write_text("t")
        self.settings = Settings(
            clone_dir=root, network_probe="10.0.0.1:443", max_sandboxes=2, start_timeout_s=5
        )
        self.manager = self.make()

    def make(self, **settings: Any) -> SandboxManager:
        return SandboxManager(
            self.api.pods_api(self.root / "token"),
            PodTemplate(TEMPLATE),
            replace(self.settings, **settings),
            core_pod=CORE_POD,
            clock=lambda: self.now,
        )

    async def use(
        self, session: str, during: Callable[[Lease], Awaitable[None]] | None = None
    ) -> str:
        """One step in the session's sandbox; the sandbox's token."""
        sink = self.events.setdefault(session, RecordingSink())
        workspace = self.root / session / "repo"
        async with self.manager._lease(session, workspace, sink) as lease:
            if during is not None:
                await during(lease)
            return lease.endpoint.token

    def said(self, session: str) -> list[tuple[str, str | None]]:
        return [
            (event.state, event.detail)
            for event in self.events[session].events
            if isinstance(event, SandboxChanged)
        ]

    async def until(self, true: Callable[[], object]) -> None:
        async with asyncio.timeout(3):
            while not true():
                await asyncio.sleep(0.002)

    async def until_no_sandbox(self) -> None:
        await self.until(lambda: not self.api.sandboxes and not self.manager._deleting)


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    world = World(tmp_path.resolve())

    async def connects(host: str, port: int) -> bool:
        return world.listening

    monkeypatch.setattr(module, "_connects", connects)
    monkeypatch.setattr(module, "POLL_S", 0.002)
    monkeypatch.setattr(module, "RETRY_S", 0.002)
    monkeypatch.setattr(module, "END_TIMEOUT_S", 0.05)
    await world.manager.start()
    yield world
    await world.manager.aclose()


# ---- starting ----


async def test_a_sandbox_is_made_when_first_needed_and_then_kept(world: World) -> None:
    world.manager.executor("s-1", world.root / "s-1" / "repo", RecordingSink())
    assert world.api.created == 0
    first = await world.use("s-1")
    assert await world.use("s-1") == first
    assert world.api.created == 1
    assert world.said("s-1") == [("starting", None), ("ready", None)]


async def test_what_the_runner_is_told(world: World) -> None:
    token = await world.use("s-1")
    (pod,) = world.api.sandboxes
    workspace = world.root / "s-1" / "repo"
    assert environ_of(pod) == {
        "HARE_SANDBOX_TOKEN": token,
        "HARE_SANDBOX_WORKSPACE": str(workspace),
        "HARE_SANDBOX_SESSION": "s-1",
        "HARE_SANDBOX_NETWORK_PROBE": "10.0.0.1:443",
        "HARE_SANDBOX_START_TIMEOUT": "5",
        "HARE_SANDBOX_PORT": "7439",
    }
    (mount,) = pod["spec"]["containers"][0]["volumeMounts"]
    assert (mount["mountPath"], mount["subPath"]) == (str(workspace), "s-1/repo")
    (owner,) = pod["metadata"]["ownerReferences"]
    assert owner["uid"] == f"uid-{CORE_POD}"


async def test_sessions_do_not_share(world: World) -> None:
    assert await world.use("s-1") != await world.use("s-2")
    assert len(world.api.sandboxes) == 2


async def test_all_who_ask_at_once_get_the_same_one(world: World) -> None:
    tokens = await asyncio.gather(*(world.use("s-1") for _ in range(5)))
    assert len(set(tokens)) == 1
    assert world.api.created == 1


async def test_one_of_two_giving_up_does_not_stop_the_start(world: World) -> None:
    world.listening = False
    one, two = (asyncio.create_task(world.use("s-1")) for _ in range(2))
    await world.until(lambda: world.api.sandboxes)
    one.cancel()
    await asyncio.wait({one})
    world.listening = True
    await two
    assert (one.cancelled(), world.api.created) == (True, 1)


async def test_the_last_one_giving_up_leaves_no_pod(world: World) -> None:
    world.listening = False
    tasks = [asyncio.create_task(world.use("s-1")) for _ in range(2)]
    await world.until(lambda: world.api.sandboxes)
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks)
    await world.until_no_sandbox()
    assert world.said("s-1")[-1] == ("stopped", "cancelled as it started")


async def test_a_cancel_while_the_pod_is_being_made_leaves_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request is on its way: a delete that overtook it would find nothing."""
    create, asked, go = world.manager._pods.create, asyncio.Event(), asyncio.Event()

    async def slow(manifest: Any) -> None:
        asked.set()
        await go.wait()
        await create(manifest)

    monkeypatch.setattr(world.manager._pods, "create", slow)
    task = asyncio.create_task(world.use("s-1"))
    await asked.wait()
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    assert task.cancelled()  # at once, without waiting for the request
    go.set()
    await world.until_no_sandbox()
    assert world.api.created == 1


async def test_closing_the_session_while_it_starts_leaves_no_pod(world: World) -> None:
    world.listening = False
    task = asyncio.create_task(world.use("s-1"))
    await world.until(lambda: world.api.sandboxes)
    world.manager.release("s-1")
    with pytest.raises(ToolError, match="stopped before it was ready"):
        await task
    await world.until_no_sandbox()


async def test_a_sandbox_that_never_listens(world: World) -> None:
    world.manager = world.make(start_timeout_s=0.05)
    await world.manager.start()
    world.listening = False
    with pytest.raises(ToolError, match=r"did not start within 0.05s: its runner does not listen"):
        await world.use("s-1")
    await world.until_no_sandbox()
    assert world.said("s-1")[-1][0] == "failed"

    world.listening = True  # and the next call may do better
    await world.use("s-1")


async def test_a_timeout_says_what_the_pod_waits_for(world: World) -> None:
    def pulling(pod: dict[str, Any]) -> None:
        state = {"waiting": {"reason": "ImagePullBackOff"}}
        pod["status"] = {"phase": "Pending", "containerStatuses": [{"state": state}]}

    world.api.on_create = pulling
    world.manager = world.make(start_timeout_s=0.05)
    await world.manager.start()
    with pytest.raises(ToolError, match=r"did not start within 0.05s: ImagePullBackOff"):
        await world.use("s-1")


async def test_a_runner_that_exits_as_it_starts(world: World) -> None:
    def exits(pod: dict[str, Any]) -> None:
        state = {"terminated": {"exitCode": 1, "message": "rules not in force"}}
        pod["status"] = {"phase": "Failed", "containerStatuses": [{"state": state}]}

    world.api.on_create = exits
    with pytest.raises(ToolError, match="ended before it was ready: it exited with code 1"):
        await world.use("s-1")
    await world.until_no_sandbox()


async def test_a_refused_pod_is_an_error(world: World) -> None:
    world.api.refuse["POST"] = (403, "exceeded quota: sandboxes")
    with pytest.raises(ToolError, match=r"cannot be started: .*exceeded quota: sandboxes"):
        await world.use("s-1")


async def test_no_kubernetes_api_no_sandbox(world: World) -> None:
    world.api.down = True
    with pytest.raises(ToolError, match="cannot reach the Kubernetes API"):
        await world.use("s-1")
    world.api.down = False
    await world.use("s-1")


# ---- how many ----


async def test_the_longest_idle_one_makes_room(world: World) -> None:
    world.api.stop_s = 0.05  # it takes a moment to go, and holds its place till then
    for session in ("s-1", "s-2"):
        world.now += 1
        await world.use(session)
    world.now += 1
    await world.use("s-1")
    await world.use("s-3")
    left = {pod["metadata"]["labels"][SESSION_LABEL] for pod in world.api.sandboxes}
    assert left == {"s-1", "s-3"}
    assert world.said("s-2")[-1] == ("stopped", "another session needed its place")
    assert world.api.most == 2


async def test_one_in_use_does_not_make_room(world: World) -> None:
    async def another(_: Lease) -> None:
        async def third(_: Lease) -> None:
            with pytest.raises(ToolError, match="no sandbox is free: all 2 are busy"):
                await world.use("s-3")

        await world.use("s-2", third)

    await world.use("s-1", another)
    await world.use("s-3")  # now there is one


async def test_many_at_once_never_go_over(world: World) -> None:
    world.api.stop_s = 0.01
    got = await asyncio.gather(*(world.use(f"s-{n}") for n in range(6)), return_exceptions=True)
    assert world.api.most <= 2
    assert all(isinstance(result, str | ToolError) for result in got)


# ---- ending ----


async def test_an_idle_one_goes_and_the_next_call_makes_another(world: World) -> None:
    first = await world.use("s-1")
    world.now += 14 * 60
    world.manager.reap()
    assert await world.use("s-1") == first  # and that counts as use
    world.now += 14 * 60
    world.manager.reap()
    assert world.api.sandboxes
    world.now += 60
    world.manager.reap()
    await world.until_no_sandbox()
    assert world.said("s-1")[-1] == ("stopped", "idle for 15 minutes")
    assert await world.use("s-1") != first


async def test_one_in_use_is_not_idle(world: World) -> None:
    async def long(_: Lease) -> None:
        world.now += 3600
        world.manager.reap()
        assert len(world.api.sandboxes) == 1

    await world.use("s-1", long)


async def test_the_next_one_waits_until_the_last_one_is_gone(world: World) -> None:
    world.api.stop_s = 0.05
    await world.use("s-1")
    world.manager.release("s-1")
    await world.use("s-1")
    assert (world.api.created, world.api.most) == (2, 1)  # never two in one workspace


async def test_how_a_lost_sandbox_ended(world: World) -> None:
    async def killed(lease: Lease) -> None:
        (pod,) = world.api.sandboxes
        state = {"terminated": {"reason": "OOMKilled", "exitCode": 137}}
        pod["status"] = {"phase": "Failed", "containerStatuses": [{"state": state}]}
        both = list(await asyncio.gather(lease.lost(), lease.lost()))  # two calls ran in it
        assert both == ["it ran out of memory"] * 2

    first = await world.use("s-1", killed)
    assert world.said("s-1")[-1] == ("stopped", "it ran out of memory")
    assert await world.use("s-1") != first
    assert len(world.api.sandboxes) == 1


async def test_one_that_says_nothing_goes_too(world: World) -> None:
    async def hangs(lease: Lease) -> None:
        assert await lease.lost() is None

    await world.use("s-1", hangs)
    await world.until_no_sandbox()
    assert world.said("s-1")[-1] == ("stopped", "it stopped answering")


async def test_closing_deletes_them_all(world: World) -> None:
    world.api.stop_s = 0.05
    await world.use("s-1")
    world.listening = False
    starting = asyncio.create_task(world.use("s-2"))
    await world.until(lambda: len(world.api.sandboxes) == 2)
    await world.manager.aclose()
    assert world.api.sandboxes == []
    with pytest.raises(ToolError):
        await starting
    with pytest.raises(ToolError, match="shutting down"):
        await world.use("s-1")


async def test_closing_does_not_wait_for_ever(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "CLOSE_TIMEOUT_S", 0.05)
    await world.use("s-1")
    world.api.down = True
    async with asyncio.timeout(2):
        await world.manager.aclose()


# ---- those nobody knows ----


async def test_start_deletes_what_an_earlier_run_left(world: World) -> None:
    world.api.stop_s = 0.05
    world.api.add("sandbox-old", {CORE_LABEL: CORE_POD})
    world.api.add("sandbox-of-another", {CORE_LABEL: "hare-core-1"})
    await world.make().start()
    assert [pod["metadata"]["name"] for pod in world.api.sandboxes] == ["sandbox-of-another"]


async def test_start_waits_for_the_api_but_not_for_ever(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.api.down = True
    starting = asyncio.create_task(world.make().start())
    await asyncio.sleep(0.02)
    assert not starting.done()
    world.api.down = False
    await starting

    world.api.down = True
    monkeypatch.setattr(module, "READY_TIMEOUT_S", 0.03)
    with pytest.raises(SandboxError, match=r"not ready within 0.03s: cannot reach"):
        await world.make().start()


async def test_start_does_not_ask_again_after_a_no(world: World) -> None:
    world.api.refuse["GET"] = (403, "pods is forbidden")
    with pytest.raises(SandboxError, match="pods is forbidden"):
        await world.make().start()


async def test_start_outside_its_pod(world: World) -> None:
    del world.api.pods[CORE_POD]
    with pytest.raises(SandboxError, match="no Pod is named hare-core-0"):
        await world.make().start()


async def test_a_sweep_leaves_those_in_use(world: World) -> None:
    await world.use("s-1")
    world.api.add("sandbox-lost", {CORE_LABEL: CORE_POD})
    await world.manager.sweep()
    (left,) = world.api.sandboxes
    assert left["metadata"]["labels"][SESSION_LABEL] == "s-1"


async def test_one_that_could_not_be_deleted_is_swept_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "DELETE_TIMEOUT_S", 0.03)
    await world.use("s-1")
    world.api.refuse["DELETE"] = (500, "etcd is away")
    world.manager.release("s-1")
    await world.until(lambda: not world.manager._deleting)
    assert len(world.api.sandboxes) == 1
    del world.api.refuse["DELETE"]
    await world.manager.sweep()
    assert world.api.sandboxes == []


async def test_one_that_could_not_be_deleted_is_not_joined_by_another(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "DELETE_TIMEOUT_S", 0.03)
    await world.use("s-1")
    world.api.refuse["DELETE"] = (500, "etcd is away")
    world.manager.release("s-1")
    await world.until(lambda: not world.manager._deleting)
    with pytest.raises(ToolError, match="etcd is away"):
        await world.use("s-1")
    assert (world.api.created, len(world.api.sandboxes)) == (1, 1)
    del world.api.refuse["DELETE"]
    await world.use("s-1")
    assert (world.api.created, world.api.most) == (2, 1)


async def test_gone_is_only_true_once_it_is(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.api.stop_s = 0.05
    await world.use("s-1")
    world.api.add("sandbox-old", {CORE_LABEL: CORE_POD, SESSION_LABEL: "s-1"})
    world.api.add("sandbox-other", {CORE_LABEL: CORE_POD, SESSION_LABEL: "s-2"})
    await world.manager.gone("s-1")
    assert [pod["metadata"]["name"] for pod in world.api.sandboxes] == ["sandbox-other"]

    world.api.down = True
    with pytest.raises(SandboxError, match="cannot tell whether its earlier sandbox is gone"):
        await world.manager.gone("s-1")
    world.api.down = False
    world.api.stop_s = 60
    world.api.add("sandbox-stuck", {CORE_LABEL: CORE_POD, SESSION_LABEL: "s-1"})
    monkeypatch.setattr(module, "DELETE_TIMEOUT_S", 0.03)
    with pytest.raises(SandboxError, match="still being deleted"):
        await world.manager.gone("s-1")
