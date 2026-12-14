"""list_dir and write_file as a user meets them: real `hare chat` and `hare-core` processes.

EchoLLM stands in for the model: `> PATH: text` writes a file, `ls PATH` lists a directory
(docs/design/files.md 8).
"""

import re
import subprocess
from collections.abc import Callable
from pathlib import Path

type RunHare = Callable[..., subprocess.CompletedProcess[str]]
type StartAgent = Callable[..., subprocess.Popen[str]]


def untimed(text: str) -> str:
    return re.sub(r"\d+ms", "Nms", text)


def test_a_piped_chat_writes_a_file_then_lists_it(run_hare: RunHare, tmp_path: Path) -> None:
    chat = run_hare("chat", "--local", "--write", "allow", stdin="> notes/a.md: hello\nls notes\n")
    assert chat.returncode == 0, chat.stderr
    assert untimed(chat.stdout) == (
        "> > notes/a.md: hello\n"
        "  -> write_file path=notes/a.md description=Write the file the user asked for "
        "content=hello\n"
        "  ? write_file wants to: Write the file the user asked for\n"
        "    write notes/a.md\n"
        "    --- /dev/null\n"
        "    +++ notes/a.md\n"
        "    @@ -0,0 +1 @@\n"
        "    +hello\n"
        "    ! creates directories: notes/\n"
        "  approved (--write allow)\n"
        "  ok write_file  Nms\n"
        "(fake LLM) created notes/a.md: 1 lines, 5 bytes\n"
        "\n"
        "> ls notes\n"
        "  -> list_dir path=notes\n"
        "  ok list_dir  Nms\n"
        "(fake LLM) notes/a.md  5\n"
        "\n"
    )
    assert (tmp_path / "notes" / "a.md").read_text() == "hello"
    (session,) = (tmp_path / "sessions").glob("*.jsonl")
    replay = run_hare("replay", str(session))
    assert untimed(replay.stdout) == untimed(chat.stdout)


def test_without_write_allow_a_piped_chat_denies(run_hare: RunHare, tmp_path: Path) -> None:
    chat = run_hare("chat", "--local", "--write", "ask", stdin="> a.md: x\n")
    assert chat.returncode == 0, chat.stderr
    assert "  denied (terminal): no one can approve writes" in chat.stdout
    assert "--write allow" in chat.stdout
    assert not (tmp_path / "a.md").exists()


def test_write_off_gives_the_model_no_write_file(run_hare: RunHare, tmp_path: Path) -> None:
    chat = run_hare("chat", "--local", "--write", "off", stdin="> a.md: x\n")
    assert chat.returncode == 0, chat.stderr
    assert "write_file" not in chat.stdout  # the model was never offered it
    assert "  -> read_file path=a.md\n" in chat.stdout  # so the line just names a file
    assert not (tmp_path / "a.md").exists()


def test_through_hare_core_writes_follow_its_hare_write(
    start_agent: StartAgent, free_port: Callable[[], int], run_hare: RunHare, tmp_path: Path
) -> None:
    port = free_port()
    start_agent(port=port, env={"HARE_WRITE": "allow"})
    chat = run_hare("chat", "--port", str(port), stdin="> b.md: from hare-core\n")
    assert chat.returncode == 0, chat.stderr
    assert "  approved (--write allow)\n" in chat.stdout
    assert (tmp_path / "b.md").read_text() == "from hare-core"
