"""Sandboxes for tests: a Lease on one that is there already, and a Kubernetes API that
keeps its Pods in memory."""

import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from hare_code.sandbox.client import Endpoint, Lease, Locate
from hare_code.sandbox.pods import Pods

NAMESPACE = "hare"
CORE_POD = "hare-core-0"

TEMPLATE: dict[str, Any] = {
    "apiVersion": "v1",
    "kind": "Pod",
    "metadata": {"labels": {"app": "hare-sandbox"}},
    "spec": {
        "containers": [{"name": "sandbox", "image": "hare", "command": ["hare-sandbox"]}],
        "volumes": [{"name": "workspace", "persistentVolumeClaim": {"claimName": "w"}}],
    },
}


def leased(locate: Callable[[], Awaitable[Endpoint]]) -> Locate:
    """What a SandboxExecutor needs, from a function that says where the sandbox is."""

    async def lost() -> str | None:
        return None

    @contextlib.asynccontextmanager
    async def lease() -> AsyncIterator[Lease]:
        yield Lease(await locate(), lost)

    return lease


def at(endpoint: Endpoint) -> Locate:
    async def locate() -> Endpoint:
        return endpoint

    return leased(locate)


@dataclass
class FakeKubernetes:
    """The Pods of one namespace, behind httpx.

    on_create: hears each new Pod, and may set its status as the kubelet would; by default it
    runs, at 127.0.0.1. on_delete: hears its end. A deleted Pod is there for stop_s more.
    before_request: hears of each request first, to bring the Pods' status up to date.
    down: every request fails, as when the API server is away. refuse: method -> (HTTP
    status, message). requests: what was asked, as "POST pods" or "DELETE pods/<name>".
    """

    on_create: Callable[[dict[str, Any]], None] | None = None
    on_delete: Callable[[dict[str, Any]], None] | None = None
    before_request: Callable[[], None] | None = None
    stop_s: float = 0.0
    down: bool = False
    refuse: dict[str, tuple[int, str]] = field(default_factory=dict)
    pods: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    tokens: set[str] = field(default_factory=set)
    created: int = 0
    most: int = 0  # Pods at once
    _gone_at: dict[str, float] = field(default_factory=dict)

    def add(self, name: str, labels: dict[str, str] | None = None) -> dict[str, Any]:
        pod = {
            "metadata": {"name": name, "uid": f"uid-{name}", "labels": labels or {}},
            "status": {"phase": "Running", "podIP": "127.0.0.1"},
        }
        self.pods[name] = pod
        return pod

    @property
    def sandboxes(self) -> list[dict[str, Any]]:
        """All but hare-core's own Pod."""
        self._bury()
        return [pod for name, pod in self.pods.items() if name != CORE_POD]

    def pods_api(self, token_file: Path) -> Pods:
        client = httpx.AsyncClient(
            base_url="https://k8s.test", transport=httpx.MockTransport(self._handle)
        )
        return Pods(client, NAMESPACE, token_file)

    def _bury(self) -> None:
        for name, when in tuple(self._gone_at.items()):
            if time.monotonic() >= when:
                del self._gone_at[name]
                self.pods.pop(name, None)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self._bury()
        if self.before_request is not None:
            self.before_request()
        root = f"/api/v1/namespaces/{NAMESPACE}/"
        assert request.url.path.startswith(root)
        path = request.url.path.removeprefix(root)
        self.requests.append(f"{request.method} {path}")
        self.tokens.add(request.headers["Authorization"])
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if request.method in self.refuse:
            status, message = self.refuse[request.method]
            return httpx.Response(status, json={"kind": "Status", "message": message})
        name = path.partition("/")[2]
        if request.method == "POST":
            return self._create(json.loads(request.content))
        if not name:
            wanted = dict(p.split("=") for p in request.url.params["labelSelector"].split(","))
            found = [
                pod
                for pod in self.pods.values()
                if wanted.items() <= pod["metadata"].get("labels", {}).items()
            ]
            return httpx.Response(200, json={"items": found})
        if (pod := self.pods.get(name)) is None:
            return httpx.Response(404, json={"message": f'pods "{name}" not found'})
        if request.method == "DELETE" and name not in self._gone_at:
            self._gone_at[name] = time.monotonic() + self.stop_s
            if self.on_delete is not None:
                self.on_delete(pod)
        return httpx.Response(200, json=pod)

    def _create(self, manifest: dict[str, Any]) -> httpx.Response:
        name = manifest["metadata"]["name"]
        assert name not in self.pods
        pod = {**manifest, "status": {"phase": "Running", "podIP": "127.0.0.1"}}
        pod["metadata"]["uid"] = f"uid-{name}"
        self.pods[name] = pod
        self.created += 1
        self.most = max(self.most, len(self.sandboxes))
        if self.on_create is not None:
            self.on_create(pod)
        return httpx.Response(201, json=pod)


def environ_of(pod: dict[str, Any]) -> dict[str, str]:
    """What the sandbox's container is started with."""
    (container,) = pod["spec"]["containers"]
    return {variable["name"]: variable["value"] for variable in container["env"]}
