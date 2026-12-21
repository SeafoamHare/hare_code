"""`hare chat --repo`: a real hare-core clones the repo for the session (HARE_CLONE_DIR),
and the chat happens in the clone (docs/adr/0009-workspace-from-git.md).

The repo comes from the git_host fixture (tests/conftest.py): https on 127.0.0.1, whose CA
hare-core trusts through GIT_SSL_CAINFO in HARE_BASH_ENV, as an operator would.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]


def test_a_chat_in_a_repo_and_its_resume(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    run_hare: RunHare,
    git_host: Any,
    tmp_path: Path,
) -> None:
    url = git_host.publish({"README.md": "one\ntwo\n"})
    clones = tmp_path / "clones"
    port = free_port()
    start_agent(
        port=port,
        env={"HARE_CLONE_DIR": str(clones), "HARE_WRITE": "allow", **git_host.env},
    )

    chat = run_hare(
        "chat", "--port", str(port), "--repo", url,
        stdin="How long is README.md?\n> notes.txt: mine\n",
    )  # fmt: skip
    (session,) = clones.iterdir()
    resumed = run_hare(
        "chat", "--port", str(port), "--resume", session.name,
        stdin="How long is notes.txt?\n",
    )  # fmt: skip

    assert chat.returncode == 0, chat.stderr
    assert "README.md: 2 lines" in chat.stdout
    assert (session / "repo" / "notes.txt").read_text() == "mine"
    assert resumed.returncode == 0, resumed.stderr
    assert "notes.txt: 1 lines" in resumed.stdout  # the same clone, not a new one
    assert [p.name for p in clones.iterdir()] == [session.name]


def test_a_repo_that_is_not_there(
    start_agent: StartAgent,
    free_port: Callable[[], int],
    run_hare: RunHare,
    git_host: Any,
    tmp_path: Path,
) -> None:
    clones = tmp_path / "clones"
    port = free_port()
    start_agent(port=port, env={"HARE_CLONE_DIR": str(clones), **git_host.env})

    result = run_hare("chat", "--port", str(port), "--repo", f"{git_host.url}/nothing.git")

    assert result.returncode == 2
    assert "hare: --repo: " in result.stderr
    assert "is not a public git repository" in result.stderr
    assert list(clones.iterdir()) == []
