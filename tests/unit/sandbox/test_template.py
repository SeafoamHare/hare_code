import copy
import json
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from tests.sandboxes import TEMPLATE

from hare_code.sandbox.template import Owner, PodTemplate, Sandbox, TemplateError

OWNER = Owner("hare-core-0", "uid-1")
SANDBOX = Sandbox(
    name="sandbox-s-1-abc",
    session_id="s-1",
    workspace=Path("/workspace/s-1/repo"),
    sub_path=PurePosixPath("s-1/repo"),
    environ={"HARE_SANDBOX_TOKEN": "secret"},
)


def test_a_pod_is_one_sessions() -> None:
    before = copy.deepcopy(TEMPLATE)
    pod = PodTemplate(TEMPLATE).pod(SANDBOX, OWNER)
    assert before == TEMPLATE  # the next one starts from the same
    assert pod["metadata"]["name"] == "sandbox-s-1-abc"
    assert pod["metadata"]["labels"] == {
        "app": "hare-sandbox",
        "hare-code/core": "hare-core-0",
        "hare-code/session": "s-1",
    }
    (owner,) = pod["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["name"], owner["uid"]) == ("Pod", "hare-core-0", "uid-1")
    (container,) = pod["spec"]["containers"]
    assert container["env"] == [{"name": "HARE_SANDBOX_TOKEN", "value": "secret"}]
    assert container["volumeMounts"] == [
        {"name": "workspace", "mountPath": "/workspace/s-1/repo", "subPath": "s-1/repo"}
    ]


def test_what_sandboxes_rely_on_is_not_the_templates_to_say() -> None:
    template: dict[str, Any] = copy.deepcopy(TEMPLATE)
    template["spec"] |= {"automountServiceAccountToken": True, "restartPolicy": "Always"}
    template["spec"]["containers"][0] |= {
        "env": [{"name": "HARE_SANDBOX_TOKEN", "value": "same"}, {"name": "LANG", "value": "C"}],
        "volumeMounts": [
            {"name": "workspace", "mountPath": "/workspace"},  # every session's repo
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    }
    spec = PodTemplate(template).pod(SANDBOX, OWNER)["spec"]
    assert (spec["automountServiceAccountToken"], spec["restartPolicy"]) == (False, "Never")
    (container,) = spec["containers"]
    assert {e["name"]: e["value"] for e in container["env"]} == {
        "HARE_SANDBOX_TOKEN": "secret",
        "LANG": "C",
    }
    assert [m["mountPath"] for m in container["volumeMounts"]] == ["/tmp", "/workspace/s-1/repo"]


def test_the_token_is_not_shown() -> None:
    assert "secret" not in repr(SANDBOX)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("{", "not valid JSON"),
        ("[]", "not a Pod manifest"),
        (json.dumps({"kind": "Pod"}), "no spec"),
        (json.dumps({"kind": "Pod", "spec": {"containers": []}}), "no container named sandbox"),
        (
            json.dumps({"kind": "Pod", "spec": {"containers": [{"name": "sandbox"}]}}),
            "no volume named workspace",
        ),
    ],
)
def test_a_template_that_is_no_use(tmp_path: Path, text: str, error: str) -> None:
    path = tmp_path / "pod.json"
    path.write_text(text)
    with pytest.raises(TemplateError, match=error):
        PodTemplate.load(path)


def test_a_template_that_is_not_there(tmp_path: Path) -> None:
    with pytest.raises(TemplateError, match="cannot read it"):
        PodTemplate.load(tmp_path / "none")
