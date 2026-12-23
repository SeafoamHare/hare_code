"""A sandbox's Pod, from the template in HARE_SANDBOX_TEMPLATE.

The template is a Pod manifest in JSON, which the chart writes: the image, the resources and
the security settings are its to say. What makes the Pod one session's sandbox is filled in
here, and so is what sandboxes rely on (no ServiceAccount token, no restarts), whatever the
template says about it.
"""

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

CONTAINER = "sandbox"
WORKSPACE_VOLUME = "workspace"

CORE_LABEL = "hare-code/core"  # the hare-core Pod whose sandbox it is
SESSION_LABEL = "hare-code/session"


class TemplateError(ValueError):
    """The template cannot be read, or no sandbox can be made from it."""


@dataclass(frozen=True)
class Owner:
    """hare-core's own Pod: Kubernetes deletes the sandboxes once it is gone."""

    name: str
    uid: str


@dataclass(frozen=True)
class Sandbox:
    """What sets one sandbox's Pod apart. sub_path: its repo, within the workspace volume.
    environ: what the runner is told (sandbox.runner), its token included."""

    name: str
    session_id: str
    workspace: Path
    sub_path: PurePosixPath
    environ: Mapping[str, str] = field(repr=False)


class PodTemplate:
    def __init__(self, manifest: object) -> None:
        """TemplateError when it is not a Pod with a `sandbox` container and a `workspace`
        volume."""
        if not isinstance(manifest, dict) or manifest.get("kind") != "Pod":
            raise TemplateError("it is not a Pod manifest (kind: Pod)")
        spec = manifest.get("spec")
        if not isinstance(spec, dict):
            raise TemplateError("it has no spec")
        if _named(spec.get("containers"), CONTAINER) is None:
            raise TemplateError(f"it has no container named {CONTAINER}")
        if _named(spec.get("volumes"), WORKSPACE_VOLUME) is None:
            raise TemplateError(f"it has no volume named {WORKSPACE_VOLUME}")
        self._manifest = manifest

    @classmethod
    def load(cls, path: Path) -> "PodTemplate":
        try:
            return cls(json.loads(path.read_text(encoding="utf-8")))
        except OSError as exc:
            raise TemplateError(f"cannot read it: {exc.strerror}") from exc
        except TemplateError:
            raise
        except ValueError as exc:
            raise TemplateError(f"not valid JSON: {exc}") from exc

    def pod(self, sandbox: Sandbox, owner: Owner) -> dict[str, Any]:
        """The manifest of one sandbox's Pod."""
        manifest = copy.deepcopy(self._manifest)
        metadata = manifest.setdefault("metadata", {})
        metadata.pop("generateName", None)
        metadata["name"] = sandbox.name
        metadata["labels"] = {
            **(metadata.get("labels") or {}),
            CORE_LABEL: owner.name,
            SESSION_LABEL: sandbox.session_id,
        }
        metadata["ownerReferences"] = [
            {"apiVersion": "v1", "kind": "Pod", "name": owner.name, "uid": owner.uid}
        ]
        spec = manifest["spec"]
        spec["automountServiceAccountToken"] = False
        spec["restartPolicy"] = "Never"
        container = _named(spec["containers"], CONTAINER)
        assert container is not None
        # Why a runner failed: its Pod is deleted before anyone could read its log.
        container["terminationMessagePolicy"] = "FallbackToLogsOnError"
        kept = [e for e in container.get("env") or () if e.get("name") not in sandbox.environ]
        filled = [{"name": name, "value": value} for name, value in sandbox.environ.items()]
        container["env"] = kept + filled
        # The only mount of that volume: all of it holds every session's repo.
        mounts = [
            m for m in container.get("volumeMounts") or () if m.get("name") != WORKSPACE_VOLUME
        ]
        mount = {
            "name": WORKSPACE_VOLUME,
            "mountPath": str(sandbox.workspace),
            "subPath": str(sandbox.sub_path),
        }
        container["volumeMounts"] = [*mounts, mount]
        return manifest


def _named(items: object, name: str) -> dict[str, Any] | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and item.get("name") == name:
            return item
    return None
