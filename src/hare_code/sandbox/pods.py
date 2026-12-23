"""The little of the Kubernetes API that sandboxes need: create, get, list and delete Pods
in hare-core's own namespace (docs/design/cloud-native-phase5.md 3.4).

    pods = Pods.in_cluster(os.environ)
    await pods.create(manifest)
    pod = await pods.get("sandbox-s-1a2b3c4d-9f3e")     # None when there is no such Pod

Every failure is a PodsError. `refused` tells the API server's own "no" (RBAC, PodSecurity,
a quota, a bad manifest), which asking again will not change, from an API server that could
not be reached or is having trouble.
"""

import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
REQUEST_TIMEOUT_S = 10.0
MAX_REASON_CHARS = 300


class PodsError(Exception):
    """The API server did not do it. The message is short enough to show."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


@dataclass(frozen=True)
class Pod:
    """What a sandbox's Pod looks like from outside.

    ended: how it ended, in words, once it has; it never starts again (restartPolicy).
    waiting: what it still waits for ("ImagePullBackOff"), when Kubernetes says.
    last_words: the end of the log of a container that failed, for hare-core's own log
    only: it may be the model's words.
    """

    name: str
    uid: str
    ip: str | None = None
    ended: str | None = None
    waiting: str | None = None
    last_words: str | None = None

    @classmethod
    def parse(cls, manifest: Mapping[str, Any]) -> "Pod":
        metadata, status = manifest["metadata"], manifest.get("status") or {}
        containers = status.get("containerStatuses") or [{}]
        state = containers[0].get("state") or {}
        terminated = state.get("terminated")
        return cls(
            name=metadata["name"],
            uid=metadata["uid"],
            ip=status.get("podIP") or None,
            ended=_ended(status, terminated),
            waiting=_waiting(status, state.get("waiting") or {}),
            last_words=(terminated or {}).get("message"),
        )


def _ended(status: Mapping[str, Any], terminated: Mapping[str, Any] | None) -> str | None:
    # The Pod's reason first: an evicted Pod's container says ContainerStatusUnknown.
    if status.get("phase") in ("Failed", "Succeeded") and (reason := status.get("reason")):
        message = str(status.get("message") or "").strip()
        return _cut(f"{reason}: {message}" if message else str(reason))
    if terminated is not None:
        if terminated.get("reason") == "OOMKilled":
            return "it ran out of memory"
        return f"it exited with code {terminated.get('exitCode')}"
    return "it ended" if status.get("phase") in ("Failed", "Succeeded") else None


def _waiting(status: Mapping[str, Any], waiting: Mapping[str, Any]) -> str | None:
    if reason := waiting.get("reason"):
        return str(reason)
    for condition in status.get("conditions") or ():
        if condition.get("type") == "PodScheduled" and condition.get("status") == "False":
            return _cut(f"{condition.get('reason')}: {condition.get('message')}")
    return None


def _cut(text: str) -> str:
    return text if len(text) <= MAX_REASON_CHARS else f"{text[:MAX_REASON_CHARS]}..."


class Pods:
    """The Pods of one namespace."""

    def __init__(self, client: httpx.AsyncClient, namespace: str, token_file: Path) -> None:
        """client: its base_url is the API server's."""
        self._client = client
        self._path = f"/api/v1/namespaces/{namespace}/pods"
        self._token_file = token_file

    @classmethod
    def in_cluster(cls, environ: Mapping[str, str], account: Path = SERVICE_ACCOUNT) -> "Pods":
        """As the Pod's ServiceAccount. PodsError when this is not a Pod that has one."""
        host = environ.get("KUBERNETES_SERVICE_HOST", "")
        port = environ.get("KUBERNETES_SERVICE_PORT", "443")
        if not host:
            raise PodsError("not in a Kubernetes Pod: KUBERNETES_SERVICE_HOST is not set")
        try:
            namespace = (account / "namespace").read_text().strip()
            tls = ssl.create_default_context(cafile=account / "ca.crt")
        except OSError as exc:
            raise PodsError(f"cannot read the ServiceAccount in {account}: {exc}") from exc
        client = httpx.AsyncClient(
            base_url=f"https://{f'[{host}]' if ':' in host else host}:{port}",
            verify=tls,
            timeout=REQUEST_TIMEOUT_S,
            trust_env=False,  # no proxy between hare-core and its own cluster
        )
        return cls(client, namespace, account / "token")

    async def create(self, manifest: Mapping[str, Any]) -> None:
        await self._request("POST", self._path, json=manifest)

    async def get(self, name: str) -> Pod | None:
        found = await self._request("GET", f"{self._path}/{name}", missing_ok=True)
        return None if found is None else _parsed(found)

    async def list(self, labels: Mapping[str, str]) -> tuple[Pod, ...]:
        """The Pods with all of these labels, those being deleted included."""
        selector = ",".join(f"{key}={value}" for key, value in labels.items())
        found = await self._request("GET", self._path, params={"labelSelector": selector})
        assert found is not None
        return tuple(_parsed(item) for item in found.get("items") or ())

    async def delete(self, name: str, grace_s: int) -> None:
        """Ask for its end; get says when it is gone. Fine when there is no such Pod."""
        options = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "gracePeriodSeconds": grace_s,
        }
        await self._request("DELETE", f"{self._path}/{name}", json=options, missing_ok=True)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        missing_ok: bool = False,
    ) -> dict[str, Any] | None:
        try:
            token = self._token_file.read_text().strip()  # each time: kubelet rotates it
            response = await self._client.request(
                method,
                path,
                json=json,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        except (OSError, httpx.HTTPError) as exc:
            raise PodsError(
                f"cannot reach the Kubernetes API: {type(exc).__name__}: {_cut(str(exc))}"
            ) from exc
        status = response.status_code
        if status == httpx.codes.NOT_FOUND and missing_ok:
            return None
        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            if response.is_success:
                raise PodsError("the Kubernetes API gave an answer that is not JSON") from exc
            body = {}
        if not response.is_success:
            message = _cut(str(body.get("message") or response.reason_phrase))
            raise PodsError(
                f"the Kubernetes API refused (HTTP {status}): {message}",
                refused=400 <= status < 500 and status not in (408, 429),
            )
        return body


def _parsed(manifest: Mapping[str, Any]) -> Pod:
    try:
        return Pod.parse(manifest)
    except (KeyError, TypeError, AttributeError) as exc:
        raise PodsError(f"the Kubernetes API described a Pod oddly: {exc!r}") from exc
