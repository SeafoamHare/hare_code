"""What repos hare-core agrees to clone (core.workspaces, docs/adr/0009-workspace-from-git.md).

Cloning itself runs git: tests/integration/core/test_workspaces.py.
"""

import pytest

from hare_code.core.workspaces import RepoError, RepoSpec, check_repo, shown_url

URL = "https://github.com/octocat/Hello-World.git"


@pytest.mark.parametrize(
    ("url", "ref"),
    [
        (URL, None),
        (URL, "main"),
        (URL, "v1.2.3"),
        (URL, "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"),
        (URL, "feature/x"),
        ("HTTPS://example.com:8443/team/repo", None),
    ],
)
def test_a_public_https_repo_may_be_cloned(url: str, ref: str | None) -> None:
    assert check_repo(url, ref) == RepoSpec(url, ref)


@pytest.mark.parametrize(
    ("url", "says"),
    [
        ("file:///etc", "only https://"),
        ("/etc/passwd", "only https://"),
        ("ssh://git@github.com/octocat/Hello-World.git", "only https://"),
        ("git@github.com:octocat/Hello-World.git", "only https://"),
        ("ext::sh -c touch% /tmp/pwned", "spaces"),
        ("ext::sh", "only https://"),
        ("git://github.com/octocat/Hello-World.git", "only https://"),
        ("http://github.com/octocat/Hello-World.git", "only https://"),
        ("https:///no-host", "no host"),
        ("https://user:secret@github.com/o/r.git", "user name or password"),
        ("https://token@github.com/o/r.git", "user name or password"),
        ("https://github.com/o/r.git?x=1", "query"),
        ("https://github.com/o/r.git#main", "fragment"),
        ("https://github.com/o/r .git", "spaces"),
        ("https://github.com/o/r\n.git", "control"),
        ("https://github.com:port/o/r.git", "cannot be read"),
        ("https://github.com/" + "a" * 2048, "longer than"),
    ],
)
def test_anything_else_is_refused(url: str, says: str) -> None:
    with pytest.raises(RepoError, match=says):
        check_repo(url)


@pytest.mark.parametrize(
    ("ref", "says"),
    [
        ("", "empty"),
        ("--upload-pack=touch /tmp/pwned", "start with '-'"),
        ("-b", "start with '-'"),
        ("main extra", "spaces"),
        ("main\x00", "control"),
        ("x" * 257, "longer than"),
    ],
)
def test_a_ref_that_could_be_an_option_is_refused(ref: str, says: str) -> None:
    with pytest.raises(RepoError, match=says):
        check_repo(URL, ref)


def test_a_refused_url_never_repeats_a_password() -> None:
    url = "https://user:secret@github.com/o/r.git"
    with pytest.raises(RepoError) as caught:
        check_repo(url)
    assert "secret" not in str(caught.value)
    assert shown_url(url) == "https://***@github.com/o/r.git"
    assert shown_url("https://token@github.com/o/r.git") == "https://***@github.com/o/r.git"
    assert shown_url(URL) == URL
