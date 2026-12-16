"""One real turn on NVIDIA NIM: the model must call read_file, then answer, and both
replies must carry token usage. Costs a few thousand tokens.

    make live          (uv run pytest -m live_api)

Needs NVIDIA_API_KEY in the environment or in the repository's .env, and fails without
it: this test only runs when asked for by name, so a skip would pass for a success.
HARE_NIM_MODEL picks another model.
"""

import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from hare_code.agent.events import LLMReplied, RecordingSink
from hare_code.agent.loop import run_turn
from hare_code.agent.messages import Message
from hare_code.agent.openai_chat import OpenAIChatLLM
from hare_code.agent.tools import ToolContext, ToolRegistry, default_tools
from hare_code.config import Config

pytestmark = pytest.mark.live_api

REPO_ENV = Path(__file__).parents[2] / ".env"


def _setting(name: str) -> str | None:
    return os.environ.get(name) or dotenv_values(REPO_ENV).get(name)


async def test_a_real_turn_reads_a_file_and_reports_usage(tmp_path: Path) -> None:
    api_key = _setting("NVIDIA_API_KEY")
    if not api_key:
        pytest.fail("NVIDIA_API_KEY is not set, in the environment or in .env")
    model = _setting("HARE_NIM_MODEL") or Config().nim_model
    (tmp_path / "notes.txt").write_text("".join(f"line {n}\n" for n in range(1, 8)))
    sink = RecordingSink()
    history: list[Message] = []

    final = await run_turn(
        history,
        "How many lines does notes.txt have? Read it with the tool, then answer with the number.",
        llm=OpenAIChatLLM(api_key=api_key, model=model),
        tools=ToolRegistry(default_tools(), ToolContext(tmp_path)),
        system="You are a coding agent. Always use the tools to look at files.",
        events=sink,
        turn=1,
    )

    replies = [event for event in sink.events if isinstance(event, LLMReplied)]
    assert replies[0].stop_reason == "tool_use"
    assert replies[0].message.tool_uses[0].name == "read_file"
    assert replies[-1].stop_reason == "end_turn"
    assert "7" in final.text
    for reply in replies:
        assert reply.usage is not None
        assert reply.usage.input_tokens > 0
        assert reply.usage.output_tokens > 0
        assert reply.usage.cache_write_tokens is None  # Chat Completions never reports it
