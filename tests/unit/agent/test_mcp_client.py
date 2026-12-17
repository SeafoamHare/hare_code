"""The parts of McpClient that need no server: its environment and reading a listed tool."""

from hare_code.agent.mcp.client import ListedTool, _listed, server_environment


def test_a_server_gets_bashs_allowlist_and_its_own_env() -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/home/someone",
        "LC_ALL": "C",
        "NVIDIA_API_KEY": "nvapi-secret",
        "GITHUB_TOKEN": "ghp-not-asked-for",
    }

    env = server_environment({"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp-asked-for"}, environ)

    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/someone",
        "LC_ALL": "C",
        "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp-asked-for",
    }


def test_its_own_env_wins() -> None:
    assert server_environment({"PATH": "/opt/bin"}, {"PATH": "/usr/bin"}) == {"PATH": "/opt/bin"}


def test_a_listed_tool_keeps_what_the_adapter_needs() -> None:
    entry = {
        "name": "search",
        "title": "Search",
        "description": "find things",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
        "icons": [],
    }
    assert _listed(entry) == ListedTool(
        name="search",
        input_schema={"type": "object"},
        title="Search",
        description="find things",
        annotations={"readOnlyHint": True},
    )


def test_odd_fields_are_dropped_and_its_schema_is_kept_as_sent() -> None:
    entry = {"name": "x", "inputSchema": None, "title": 3, "annotations": "yes"}
    assert _listed(entry) == ListedTool(name="x", input_schema=None)


def test_a_tool_that_cannot_be_used_says_why() -> None:
    assert _listed("echo") == "?: not an object"
    assert _listed({"inputSchema": {}}) == "?: no name"
    assert _listed({"name": "x"}) == "x: no inputSchema"
