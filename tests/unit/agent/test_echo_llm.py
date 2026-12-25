"""EchoLLM: reads the files a message names, reports the results, otherwise echoes."""

from pathlib import Path

import pytest

from hare_code.agent.approval import allow_all
from hare_code.agent.compact import SUMMARY_PROMPT, compacted
from hare_code.agent.echo_llm import (
    COMMAND_DESCRIPTION,
    EDIT_DESCRIPTION,
    MAX_READS,
    PREFIX,
    WRITE_DESCRIPTION,
    EchoLLM,
    file_paths,
)
from hare_code.agent.loop import run_turn
from hare_code.agent.messages import (
    HistoryError,
    Message,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
)
from hare_code.agent.tools import (
    BASH,
    READ_FILE,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    default_tools,
    write_tools,
)

SPECS = [READ_FILE.spec()]


@pytest.mark.parametrize(
    ("text", "paths"),
    [
        ("hello there", []),
        ("How long is README.md?", ["README.md"]),
        ("Read README.md.", ["README.md"]),  # sentence punctuation is not part of the name
        ("README.md有幾行", ["README.md"]),  # CJK right after the name
        ("look at src/hare_code/config.py and docs/", ["src/hare_code/config.py", "docs/"]),
        ("a.md b.md a.md", ["a.md", "b.md"]),  # no repeats
        ("pi is 3.14, version 1.2.3", []),  # numbers are not files
        (".env and .gitignore", []),  # a leading dot alone does not make a name
        ("config/.env", ["config/.env"]),  # a "/" does
        (" ".join(f"f{n}.py" for n in range(9)), [f"f{n}.py" for n in range(MAX_READS)]),
    ],
)
def test_file_paths(text: str, paths: list[str]) -> None:
    assert file_paths(text) == paths


async def test_echoes_text_without_files() -> None:
    reply = await EchoLLM().complete(system="", messages=[user("hello")], tools=SPECS)
    assert reply.message == assistant(f"{PREFIX}You said: hello")
    assert reply.stop_reason == "end_turn"


async def test_asks_read_file_for_each_named_file() -> None:
    reply = await EchoLLM().complete(system="", messages=[user("a.md and b.md")], tools=SPECS)
    assert reply.message == assistant(
        ToolUseBlock(id="toolu_001", name="read_file", input={"path": "a.md"}),
        ToolUseBlock(id="toolu_002", name="read_file", input={"path": "b.md"}),
    )
    assert reply.stop_reason == "tool_use"


async def test_a_summary_call_gets_a_one_line_summary() -> None:
    reply = await EchoLLM().complete(
        system=SUMMARY_PROMPT, messages=[user("User: read README.md")], tools=[]
    )
    assert reply.message == assistant(f"{PREFIX}summary of 20 characters")


async def test_the_summary_at_the_start_of_a_message_is_not_what_the_user_said() -> None:
    history = compacted([user("one"), assistant("1"), user("hello")], "S", 2)
    reply = await EchoLLM().complete(system="", messages=history, tools=SPECS)
    assert reply.message == assistant(f"{PREFIX}You said: hello")


async def test_ids_go_on_from_the_newest_after_a_summary() -> None:
    kept = [
        user("Read a.md"),
        assistant(ToolUseBlock(id="toolu_007", name="read_file", input={"path": "a.md"})),
        user(ToolResultBlock(tool_use_id="toolu_007", content="     1\ta")),
        assistant("a.md: 1 lines"),
        user("Read b.md"),
    ]
    reply = await EchoLLM().complete(system="", messages=kept, tools=SPECS)
    assert [call.id for call in reply.message.tool_uses] == ["toolu_008"]


async def test_echoes_when_read_file_is_not_offered() -> None:
    reply = await EchoLLM().complete(system="", messages=[user("README.md")], tools=[])
    assert reply.message == assistant(f"{PREFIX}You said: README.md")


async def test_reports_each_result() -> None:
    asked = assistant(
        ToolUseBlock(id="t1", name="read_file", input={"path": "a.md"}),
        ToolUseBlock(id="t2", name="read_file", input={"path": "b.md"}),
        ToolUseBlock(id="t3", name="read_file", input={"path": "c.md"}),
        ToolUseBlock(id="t4", name="read_file", input={"path": "d.md"}),
    )
    results = user(
        ToolResultBlock(tool_use_id="t1", content="     1\tx\n     2\ty"),
        ToolResultBlock(
            tool_use_id="t2",
            content="     1\tx\n[lines 1-1 shown; more follow. Call read_file with offset=2 to continue.]",
        ),
        ToolResultBlock(tool_use_id="t3", content="(empty file)"),
        ToolResultBlock(tool_use_id="t4", content="file not found: d.md", is_error=True),
    )
    reply = await EchoLLM().complete(system="", messages=[user("go"), asked, results], tools=SPECS)
    assert reply.message.text == (
        f"{PREFIX}a.md: 2 lines\n"
        "b.md: more than 1 lines\n"
        "c.md: empty\n"
        "d.md: error: file not found: d.md"
    )


async def test_rejects_a_broken_history() -> None:
    with pytest.raises(HistoryError):
        await EchoLLM().complete(system="", messages=[user("a"), user("b")], tools=SPECS)


async def test_full_turns_with_real_tools(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("a\nb\nc\n")
    tools = ToolRegistry(default_tools(), ToolContext(tmp_path))
    history: list[Message] = []
    llm = EchoLLM()

    first = await run_turn(
        history, "How long is README.md?", llm=llm, tools=tools, system="", turn=1
    )
    second = await run_turn(history, "And nope.md?", llm=llm, tools=tools, system="", turn=2)

    assert first.text == f"{PREFIX}README.md: 3 lines"
    assert second.text == f"{PREFIX}nope.md: error: file not found: nope.md"
    ids = [call.id for message in history for call in message.tool_uses]
    assert ids == ["toolu_001", "toolu_002"]  # unique across turns


# ---- "$ command": bash ----


def _bash_specs() -> list[ToolSpec]:
    return [READ_FILE.spec(), BASH.spec()]


async def test_a_dollar_line_runs_bash() -> None:
    reply = await EchoLLM().complete(
        system="s", messages=[user("$ ls -la README.md")], tools=_bash_specs()
    )
    assert reply.message.tool_uses == (
        ToolUseBlock(
            id="toolu_001",
            name="bash",
            input={"command": "ls -la README.md", "description": COMMAND_DESCRIPTION},
        ),
    )


async def test_without_bash_a_dollar_line_is_text() -> None:
    reply = await EchoLLM().complete(system="s", messages=[user("$ ls")], tools=SPECS)
    assert reply.message.text == f"{PREFIX}You said: $ ls"


async def test_a_bash_result_is_reported_whole() -> None:
    call = ToolUseBlock(id="t1", name="bash", input={"command": "ls", "description": "d"})
    history = [
        user("$ ls"),
        assistant(call),
        user(ToolResultBlock(tool_use_id="t1", content="exit code 0\na\nb\n")),
    ]
    reply = await EchoLLM().complete(system="s", messages=history, tools=_bash_specs())
    assert reply.message.text == f"{PREFIX}exit code 0\na\nb"


# ---- "ls PATH": list_dir, "> PATH: text": write_file ----


def _file_specs() -> list[ToolSpec]:
    return [tool.spec() for tool in (*default_tools(), *write_tools())]


@pytest.mark.parametrize(
    ("text", "path"), [("ls", "."), ("ls src/", "src/"), (" ls  docs ", "docs")]
)
async def test_ls_lists_a_directory(text: str, path: str) -> None:
    reply = await EchoLLM().complete(system="s", messages=[user(text)], tools=_file_specs())
    assert reply.message.tool_uses == (
        ToolUseBlock(id="toolu_001", name="list_dir", input={"path": path}),
    )


async def test_a_write_line_creates_the_file() -> None:
    reply = await EchoLLM().complete(
        system="s", messages=[user("> notes/a.md: # Notes: first")], tools=_file_specs()
    )
    assert reply.message.tool_uses == (
        ToolUseBlock(
            id="toolu_001",
            name="write_file",
            input={
                "path": "notes/a.md",
                "description": WRITE_DESCRIPTION,
                "content": "# Notes: first",
            },
        ),
    )


async def test_an_edit_line_edits_the_file() -> None:
    reply = await EchoLLM().complete(
        system="s", messages=[user("~ notes/a.md: # Notes => # My: notes")], tools=_file_specs()
    )
    assert reply.message.tool_uses == (
        ToolUseBlock(
            id="toolu_001",
            name="edit_file",
            input={
                "path": "notes/a.md",
                "description": EDIT_DESCRIPTION,
                "old_string": "# Notes",
                "new_string": "# My: notes",
            },
        ),
    )


async def test_without_the_tools_ls_writes_and_edits_are_text() -> None:
    for text in ("ls", "> a.md: x", "~ a.md: x => y"):
        reply = await EchoLLM().complete(system="s", messages=[user(text)], tools=[])
        assert reply.message.text == f"{PREFIX}You said: {text}"


async def test_write_then_list_with_real_tools(tmp_path: Path) -> None:
    context = ToolContext(tmp_path, approver=allow_all)
    tools = ToolRegistry((*default_tools(), *write_tools()), context)
    history: list[Message] = []
    llm = EchoLLM()

    wrote = await run_turn(history, "> a.md: hello", llm=llm, tools=tools, system="", turn=1)
    listed = await run_turn(history, "ls", llm=llm, tools=tools, system="", turn=2)
    edited = await run_turn(history, "~ a.md: ell => ipp", llm=llm, tools=tools, system="", turn=3)

    assert wrote.text == f"{PREFIX}created a.md: 1 lines, 5 bytes"
    assert listed.text == f"{PREFIX}a.md  5"
    assert edited.text == f"{PREFIX}edited a.md: 1 replacement, 1 lines -> 1 lines"
    assert (tmp_path / "a.md").read_text() == "hippo"
