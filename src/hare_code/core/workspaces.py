"""Where a session's workspace comes from when the client names a repo, not a path
(docs/adr/0009-workspace-from-git.md).

    repo = check_repo("https://github.com/octocat/Hello-World.git", ref=None)  # RepoError
    cloner = GitCloner(Path("/workspace"), timeout_s=120, extra_env=config.bash_env)
    cloned = await cloner.clone("s-1a2b3c4d", repo)                              # CloneError
    cloned.path    # /workspace/s-1a2b3c4d/repo: the session's workspace
    cloned.commit  # what was checked out, for `git diff <commit>` later

Each session gets its own clone in <root>/<session id>/repo: a subdirectory, because git
will not use a volume's root that another user owns (cloud-native-phase3 M3).

hare-core runs git for a remote user, so the clone keeps to these rules:

- https only: check_repo refuses any other scheme, and GIT_ALLOW_PROTOCOL holds git to
  https for redirects and submodules too. A URL never carries a user name or password:
  it is written to the session file and the log.
- Input never becomes a git option or setting: the URL and the ref are checked, and
  passed after `--`. No git config file is read (GIT_CONFIG_NOSYSTEM, GIT_CONFIG_GLOBAL).
- git gets none of hare-core's secrets: its environment is the bash tool's allowlist
  (agent.tools.shell.passed_environment), HARE_BASH_ENV included.
- Nothing of the repo runs: no submodules, and nothing is run after the clone.
- All or nothing: the clone goes to a staging directory and is renamed into place.
  Failing, timing out or being cancelled (hare-core shutting down) kills git and removes
  the whole <session id> directory.
"""

import asyncio
import contextlib
import errno
import logging
import os
import shutil
import signal
import subprocess
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from hare_code.agent.tools.shell import passed_environment

log = logging.getLogger(__name__)

REPO_DIR = "repo"
STAGING_DIR = ".clone"
MAX_URL_CHARS = 2048
MAX_REF_CHARS = 256
# How much of git's own message an error repeats: its last lines, never the whole of it.
GIT_MESSAGE_LINES = 3
GIT_MESSAGE_CHARS = 300

type CloneFailure = Literal[
    "not_found", "ref_not_found", "unreachable", "timeout", "no_space", "failed"
]


class RepoError(ValueError):
    """The repo a client asked for breaks a rule; the message says which."""


@dataclass(frozen=True)
class RepoSpec:
    """A repo that passed check_repo. ref None: the remote's default branch."""

    url: str
    ref: str | None = None


@dataclass(frozen=True)
class Cloned:
    path: Path
    commit: str


class CloneError(Exception):
    """The clone did not happen, and left nothing behind.

    reason: not_found (no such repo, or not public), ref_not_found, unreachable (DNS, TLS,
    connection), timeout, no_space (hare-core's disk is full), failed (anything else).
    """

    def __init__(self, reason: CloneFailure, message: str) -> None:
        super().__init__(message)
        self.reason: CloneFailure = reason


def check_repo(url: str, ref: str | None = None) -> RepoSpec:
    """The repo, if hare-core may clone it; RepoError says why not."""
    if len(url) > MAX_URL_CHARS:
        raise RepoError(f"the URL is longer than {MAX_URL_CHARS} characters")
    if _has_space_or_control(url):
        raise RepoError("the URL must not contain spaces or control characters")
    try:
        parts = urllib.parse.urlsplit(url)
        _ = parts.port  # raises ValueError for a port that is not a number
    except ValueError as exc:
        raise RepoError(f"the URL cannot be read: {exc}") from exc
    if parts.scheme.lower() != "https":
        raise RepoError("only https:// URLs can be cloned")
    if not parts.hostname:
        raise RepoError("the URL has no host")
    if parts.username is not None or parts.password is not None:
        raise RepoError("the URL must not carry a user name or password: only public repos")
    if parts.query or parts.fragment:
        raise RepoError("the URL must not have a query (?) or a fragment (#)")
    if ref is not None:
        if not ref:
            raise RepoError("the ref is empty: leave it out for the default branch")
        if len(ref) > MAX_REF_CHARS:
            raise RepoError(f"the ref is longer than {MAX_REF_CHARS} characters")
        if ref.startswith("-"):
            raise RepoError("the ref must not start with '-'")
        if _has_space_or_control(ref):
            raise RepoError("the ref must not contain spaces or control characters")
    return RepoSpec(url, ref)


def shown_url(url: str) -> str:
    """The URL for an error message or a log line: never a user name or password, even
    one check_repo has just refused."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "(a URL that cannot be read)"
    if parts.username is None and parts.password is None:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit(parts._replace(netloc=f"***@{host}"))


@dataclass
class GitCloner:
    """Clones each session's repo into root, one directory per session.

    extra_env: more variable names git gets, as bash does (HARE_BASH_ENV), e.g. a CA for
    a git server with its own certificate (GIT_SSL_CAINFO).
    environ, git and protocols are for tests.
    """

    root: Path
    timeout_s: float
    extra_env: Iterable[str] = ()
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    git: str = "git"
    protocols: str = "https"

    def holds(self, workspace: Path) -> bool:
        """Whether workspace is one of this cloner's: under root, symbolic links resolved."""
        try:
            return workspace.resolve().is_relative_to(self.root.resolve())
        except OSError:
            return False

    async def clone(self, session_id: str, repo: RepoSpec) -> Cloned:
        """Clone repo for session_id and check out repo.ref; the workspace, and its commit.

        Takes at most timeout_s. CloneError when it fails; cancelled, it stops git and
        removes what it made, and so does any other failure.
        """
        home = self.root / session_id
        staging, target = home / STAGING_DIR, home / REPO_DIR
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            home.mkdir()  # not exist_ok: a session's directory is its own
        except OSError as exc:
            raise _os_failure(f"cannot make {home}", exc) from exc
        try:
            try:
                async with asyncio.timeout(self.timeout_s):
                    commit = await self._clone(repo, staging)
            except TimeoutError:
                raise CloneError(
                    "timeout",
                    f"the clone took longer than {self.timeout_s:g}s (HARE_CLONE_TIMEOUT)",
                ) from None
            try:
                staging.rename(target)
            except OSError as exc:
                raise _os_failure(f"cannot move the clone to {target}", exc) from exc
        except BaseException:
            remove_workspace(home)
            raise
        log.info(
            "repo cloned",
            extra={
                "session_id": session_id,
                "repo": shown_url(repo.url),
                "ref": repo.ref,
                "commit": commit,
            },
        )
        return Cloned(target, commit)

    def home(self, session_id: str) -> Path:
        """The directory clone makes for session_id, which remove_workspace removes."""
        return self.root / session_id

    async def _clone(self, repo: RepoSpec, staging: Path) -> str:
        checkout_later = ["--no-checkout"] if repo.ref is not None else []
        try:
            await self._git(
                "clone",
                "--quiet",
                "--no-recurse-submodules",
                *checkout_later,
                "--",
                repo.url,
                str(staging),
            )
        except _GitFailed as exc:
            raise exc.classified(repo, "not_found") from None
        if repo.ref is not None:
            try:
                # `--` after the ref: it names a revision, never a path. A remote branch
                # becomes a local one tracking it; a tag or a commit, a detached HEAD.
                await self._git("-C", str(staging), "checkout", "--quiet", repo.ref, "--")
            except _GitFailed as exc:
                raise exc.classified(repo, "ref_not_found") from None
        try:
            return (await self._git("-C", str(staging), "rev-parse", "HEAD")).strip()
        except _GitFailed as exc:
            raise exc.classified(repo, "failed") from None

    async def _git(self, *args: str) -> str:
        """Run git with the clone's environment; its stdout, or _GitFailed."""
        try:
            process = await asyncio.create_subprocess_exec(
                self.git,
                *args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._environment(),
                start_new_session=True,  # its own group: git starts helpers of its own
            )
        except FileNotFoundError:
            raise CloneError("failed", "git is not installed where hare-core runs") from None
        try:
            stdout, stderr = await process.communicate()
        except BaseException:
            _kill_group(process)
            with contextlib.suppress(ProcessLookupError):
                await process.wait()
            raise
        if process.returncode != 0:
            raise _GitFailed(stderr.decode(errors="replace"))
        return stdout.decode(errors="replace")

    def _environment(self) -> dict[str, str]:
        return {
            **passed_environment(self.environ, self.extra_env),
            "GIT_ALLOW_PROTOCOL": self.protocols,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            # git's messages in English, so _GitFailed can tell them apart.
            "LC_ALL": "C",
        }


def remove_workspace(home: Path) -> None:
    """Remove a session's clone directory, if it is there."""
    shutil.rmtree(home, ignore_errors=True)


class _GitFailed(Exception):
    def __init__(self, stderr: str) -> None:
        super().__init__(stderr)
        self.stderr = stderr

    def classified(self, repo: RepoSpec, otherwise: CloneFailure) -> CloneError:
        """What went wrong, from git's message; otherwise when it does not say.

        otherwise is the step's own failure: not_found for the clone, ref_not_found for
        the checkout.
        """
        text = self.stderr.lower()
        said = _last_lines(self.stderr)
        host = urllib.parse.urlsplit(repo.url).hostname
        if "no space left on device" in text:
            return CloneError("no_space", f"hare-core's disk is full: {said}")
        if any(sign in text for sign in _UNREACHABLE):
            return CloneError("unreachable", f"cannot reach {host}: {said}")
        if otherwise == "not_found" and any(sign in text for sign in _NOT_FOUND):
            return CloneError(
                "not_found", f"{shown_url(repo.url)} is not a public git repository: {said}"
            )
        if otherwise == "ref_not_found":
            return CloneError(
                "ref_not_found",
                f"{repo.ref!r} is no branch, tag or commit of {shown_url(repo.url)}: {said}",
            )
        return CloneError("failed", f"git failed: {said}")


_UNREACHABLE = (
    "could not resolve host",
    "failed to connect",
    "connection refused",
    "connection timed out",
    "ssl",
    "certificate",
)
# A private repo looks like a missing one: git would ask for a user name.
_NOT_FOUND = ("not found", "could not read username", "authentication failed")


def _last_lines(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    text = " / ".join(lines[-GIT_MESSAGE_LINES:]) or "(no message)"
    return text if len(text) <= GIT_MESSAGE_CHARS else text[: GIT_MESSAGE_CHARS - 1] + "…"


def _os_failure(what: str, exc: OSError) -> CloneError:
    if exc.errno == errno.ENOSPC:
        return CloneError("no_space", f"hare-core's disk is full: {what}")
    return CloneError("failed", f"{what}: {exc.strerror or exc}")


def _has_space_or_control(text: str) -> bool:
    return any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text)


def _kill_group(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
