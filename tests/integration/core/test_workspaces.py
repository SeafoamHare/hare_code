"""GitCloner with a real git: what it clones, what it leaves when it cannot, and what
git gets of hare-core's environment (core.workspaces, docs/adr/0009-workspace-from-git.md).

The repos come from the git_host fixture (tests/conftest.py): a git server over https on
127.0.0.1, with a CA of its own.
"""

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hare_code.core.workspaces import CloneError, GitCloner, RepoSpec, check_repo

FILES = {"README.md": "a\nb\nc\n", "src/app.py": "print('hi')\n"}
URL = "https://example.com/r.git"


def cloner_for(git_host: Any, root: Path) -> GitCloner:
    """A cloner that trusts git_host, as hare-core does with GIT_SSL_CAINFO in HARE_BASH_ENV."""
    environ = {**os.environ, "GIT_SSL_CAINFO": str(git_host.ca_file)}
    return GitCloner(root, 20.0, ("GIT_SSL_CAINFO",), environ)


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def fake_git(tmp_path: Path, body: str) -> str:
    """A `git` that runs body (sh) instead; $7 is where a clone would go."""
    script = tmp_path / "fake-git"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return str(script)


async def test_the_default_branch_is_cloned_into_its_session_directory(
    git_host: Any, tmp_path: Path
) -> None:
    url = git_host.publish(FILES)
    root = tmp_path / "clones"

    cloned = await cloner_for(git_host, root).clone("s-1", check_repo(url))

    assert cloned.path == root / "s-1" / "repo"
    assert (cloned.path / "README.md").read_text() == "a\nb\nc\n"
    assert cloned.commit == git(cloned.path, "rev-parse", "HEAD")
    assert git(cloned.path, "branch", "--show-current") == "main"
    # What the model sees when it runs git status: a clean checkout.
    assert "nothing to commit, working tree clean" in git(cloned.path, "status")
    assert [p.name for p in (root / "s-1").iterdir()] == ["repo"]  # no staging left


@pytest.mark.parametrize("ref", ["v1", "other", "commit"])
async def test_a_ref_is_checked_out(git_host: Any, tmp_path: Path, ref: str) -> None:
    url = git_host.publish(FILES, tag="v1", branch=("other", {"README.md": "other\n"}))
    cloner = cloner_for(git_host, tmp_path / "clones")
    first = await cloner.clone("s-first", check_repo(url))
    asked = first.commit if ref == "commit" else ref

    cloned = await cloner.clone("s-1", check_repo(url, asked))

    readme = (cloned.path / "README.md").read_text()
    assert readme == ("other\n" if ref == "other" else "a\nb\nc\n")
    assert cloned.commit == git(cloned.path, "rev-parse", "HEAD")
    if ref == "other":  # a branch to work on, not a detached HEAD
        assert git(cloned.path, "branch", "--show-current") == "other"


@pytest.mark.parametrize(("missing", "reason"), [("repo", "not_found"), ("ref", "ref_not_found")])
async def test_what_does_not_exist_leaves_nothing(
    git_host: Any, tmp_path: Path, missing: str, reason: str
) -> None:
    url = git_host.publish(FILES)
    root = tmp_path / "clones"
    if missing == "repo":
        repo = check_repo(url.replace(".git", "-missing.git"))
    else:
        repo = check_repo(url, "nope")

    with pytest.raises(CloneError) as caught:
        await cloner_for(git_host, root).clone("s-1", repo)

    assert caught.value.reason == reason
    assert not (root / "s-1").exists()
    if missing == "ref":
        assert "'nope' is no branch, tag or commit" in str(caught.value)


async def test_a_server_it_does_not_trust_is_unreachable(git_host: Any, tmp_path: Path) -> None:
    url = git_host.publish(FILES)
    root = tmp_path / "clones"
    untrusting = GitCloner(root, 20.0, environ={**os.environ, "GIT_SSL_CAINFO": "/nope"})

    with pytest.raises(CloneError) as caught:
        await untrusting.clone("s-1", check_repo(url))

    assert caught.value.reason == "unreachable"
    assert not (root / "s-1").exists()


async def test_git_itself_refuses_any_protocol_but_https(git_host: Any, tmp_path: Path) -> None:
    """Behind check_repo, GIT_ALLOW_PROTOCOL: a file:// URL that got past it still fails."""
    url = git_host.publish(FILES)
    local = git_host.root / url.rsplit("/", 1)[1]
    root = tmp_path / "clones"

    with pytest.raises(CloneError) as caught:
        await cloner_for(git_host, root).clone("s-1", RepoSpec(f"file://{local}"))

    assert "not allowed" in str(caught.value)
    assert not (root / "s-1").exists()


async def test_git_gets_none_of_hare_cores_secrets(tmp_path: Path) -> None:
    seen = tmp_path / "env"
    environ = {
        "PATH": os.environ["PATH"],
        "HOME": "/home/hare",
        "LC_CTYPE": "C.UTF-8",
        "NVIDIA_API_KEY": "nvapi-secret",
        "HARE_TOKEN": "token-secret",
        "GIT_SSL_CAINFO": "/ca.pem",
        "GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/evil'",
    }
    cloner = GitCloner(
        tmp_path / "clones",
        20.0,
        ("GIT_SSL_CAINFO",),
        environ,
        git=fake_git(tmp_path, f'env > "{seen}"; exit 1'),
    )

    with pytest.raises(CloneError):
        await cloner.clone("s-1", check_repo(URL))

    text = seen.read_text()
    env = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    assert "NVIDIA_API_KEY" not in env
    assert "HARE_TOKEN" not in env
    assert "GIT_CONFIG_PARAMETERS" not in env  # no git setting comes from hare-core's env
    assert "secret" not in text
    assert env["GIT_SSL_CAINFO"] == "/ca.pem"  # named in HARE_BASH_ENV
    assert env["HOME"] == "/home/hare"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull


async def test_the_url_comes_after_double_dash(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    cloner = GitCloner(
        tmp_path / "clones", 20.0, git=fake_git(tmp_path, f'echo "$@" >> "{calls}"; exit 1')
    )

    with pytest.raises(CloneError):
        await cloner.clone("s-1", check_repo(URL, "main"))

    assert calls.read_text().splitlines()[0] == (
        f"clone --quiet --no-recurse-submodules --no-checkout -- {URL} {tmp_path}/clones/s-1/.clone"
    )


async def test_a_clone_that_takes_too_long_is_stopped_and_removed(tmp_path: Path) -> None:
    root = tmp_path / "clones"
    marker = tmp_path / "started"
    cloner = GitCloner(
        root, 0.5, git=fake_git(tmp_path, f'mkdir -p "$7"; touch "{marker}"; sleep 30')
    )

    with pytest.raises(CloneError) as caught:
        await cloner.clone("s-1", check_repo(URL))

    assert caught.value.reason == "timeout"
    assert "HARE_CLONE_TIMEOUT" in str(caught.value)
    assert marker.exists()
    assert not (root / "s-1").exists()


async def test_a_cancelled_clone_is_stopped_and_removed(tmp_path: Path) -> None:
    root = tmp_path / "clones"
    marker = tmp_path / "started"
    cloner = GitCloner(
        root, 30.0, git=fake_git(tmp_path, f'mkdir -p "$7"; touch "{marker}"; sleep 30')
    )
    task = asyncio.create_task(cloner.clone("s-1", check_repo(URL)))
    async with asyncio.timeout(5):
        while not marker.exists():
            await asyncio.sleep(0.02)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not (root / "s-1").exists()


async def test_without_git_it_says_so(tmp_path: Path) -> None:
    cloner = GitCloner(tmp_path / "clones", 5.0, git=str(tmp_path / "no-git"))

    with pytest.raises(CloneError, match="git is not installed"):
        await cloner.clone("s-1", check_repo(URL))

    assert not (tmp_path / "clones" / "s-1").exists()


def test_holds_only_what_is_under_its_root(tmp_path: Path) -> None:
    root = tmp_path / "clones"
    (root / "s-1" / "repo").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (root / "s-2").symlink_to(tmp_path / "elsewhere")
    cloner = GitCloner(root, 5.0)

    assert cloner.holds(root / "s-1" / "repo")
    assert not cloner.holds(tmp_path / "elsewhere")
    assert not cloner.holds(root / ".." / "elsewhere")
    assert not cloner.holds(root / "s-2")  # a link out of the root
