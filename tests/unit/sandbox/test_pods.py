"""Pods against a Kubernetes API in memory, and what it makes of a Pod's status."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.sandboxes import FakeKubernetes

from hare_code.sandbox.pods import MAX_REASON_CHARS, Pod, Pods, PodsError


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text("first\n")
    return path


async def test_a_pod_from_create_to_gone(token_file: Path) -> None:
    api = FakeKubernetes()
    pods = api.pods_api(token_file)
    await pods.create({"metadata": {"name": "a", "labels": {"x": "1"}}})
    await pods.create({"metadata": {"name": "b", "labels": {"x": "2"}}})
    found = await pods.get("a")
    assert found == Pod("a", "uid-a", ip="127.0.0.1")
    assert await pods.list({"x": "1"}) == (found,)
    await pods.delete("a", 2)
    assert await pods.get("a") is None
    await pods.delete("a", 2)  # it is gone already: fine


async def test_the_token_is_read_again_for_each_request(token_file: Path) -> None:
    api = FakeKubernetes()
    pods = api.pods_api(token_file)
    await pods.get("a")
    token_file.write_text("rotated")
    await pods.get("a")
    assert api.tokens == {"Bearer first", "Bearer rotated"}


@pytest.mark.parametrize(
    ("status", "refused"), [(403, True), (422, True), (429, False), (408, False), (500, False)]
)
async def test_a_no_is_told_from_trouble(token_file: Path, status: int, refused: bool) -> None:
    api = FakeKubernetes(refuse={"POST": (status, "x" * 5000)})
    with pytest.raises(PodsError, match=f"HTTP {status}") as failed:
        await api.pods_api(token_file).create({"metadata": {"name": "a"}})
    assert failed.value.refused is refused
    assert len(str(failed.value)) < MAX_REASON_CHARS + 100


async def test_an_api_server_that_is_away(token_file: Path) -> None:
    api = FakeKubernetes(down=True)
    with pytest.raises(PodsError, match="cannot reach the Kubernetes API") as failed:
        await api.pods_api(token_file).get("a")
    assert not failed.value.refused


async def test_a_missing_token_is_an_error_too(tmp_path: Path) -> None:
    with pytest.raises(PodsError, match="FileNotFoundError"):
        await FakeKubernetes().pods_api(tmp_path / "none").get("a")


@pytest.mark.parametrize("body", [b"<html>", b"[]", json.dumps({"metadata": {}}).encode()])
async def test_an_answer_that_is_no_use(token_file: Path, body: bytes) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    client = httpx.AsyncClient(base_url="https://k8s.test", transport=transport)
    with pytest.raises(PodsError):
        await Pods(client, "hare", token_file).get("a")


def test_outside_a_cluster_there_are_none(tmp_path: Path) -> None:
    with pytest.raises(PodsError, match="KUBERNETES_SERVICE_HOST is not set"):
        Pods.in_cluster({})
    with pytest.raises(PodsError, match="cannot read the ServiceAccount"):
        Pods.in_cluster({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}, tmp_path)


def pod(**status: Any) -> Pod:
    return Pod.parse({"metadata": {"name": "a", "uid": "u"}, "status": status})


def container(**state: Any) -> list[dict[str, Any]]:
    return [{"name": "sandbox", "state": state}]


def test_how_a_pod_ended() -> None:
    assert pod(phase="Running", podIP="10.0.0.9") == Pod("a", "u", ip="10.0.0.9")
    assert Pod.parse({"metadata": {"name": "a", "uid": "u"}}).ended is None

    oom = pod(
        phase="Failed",
        containerStatuses=container(terminated={"reason": "OOMKilled", "exitCode": 137}),
    )
    assert oom.ended == "it ran out of memory"

    evicted = pod(
        phase="Failed",
        reason="Evicted",
        message='Usage of EmptyDir volume "tmp" exceeds the limit "1Gi". ',
        containerStatuses=container(
            terminated={"reason": "ContainerStatusUnknown", "exitCode": 137}
        ),
    )
    assert evicted.ended == 'Evicted: Usage of EmptyDir volume "tmp" exceeds the limit "1Gi".'

    failed = pod(
        phase="Running",  # the Pod's phase may lag behind its container
        containerStatuses=container(terminated={"exitCode": 1, "message": "cannot listen"}),
    )
    assert (failed.ended, failed.last_words) == ("it exited with code 1", "cannot listen")
    assert pod(phase="Failed").ended == "it ended"


def test_what_a_pod_waits_for() -> None:
    pulling = pod(
        phase="Pending", containerStatuses=container(waiting={"reason": "ImagePullBackOff"})
    )
    assert (pulling.waiting, pulling.ended) == ("ImagePullBackOff", None)
    unscheduled = pod(
        phase="Pending",
        conditions=[
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "Insufficient cpu",
            }
        ],
    )
    assert unscheduled.waiting == "Unschedulable: Insufficient cpu"
