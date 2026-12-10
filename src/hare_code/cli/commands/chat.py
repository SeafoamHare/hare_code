"""`hare chat --local`: talk to the agent loop in this process.

The session does not run in hare-core yet: --local runs an AgentRunner right here with
the built-in tools, the same class hare-core will run. Chatting through hare-core comes
in S2. The LLM is EchoLLM (a fake, no
network) unless `--llm nim` picks a real model on NVIDIA NIM; then every reply also shows
the tokens it cost, and the session file records them:

    > How long is README.md?
      tokens  in 296  out 48 (reasoning 27)  cache read 0  cache write n/a
      -> read_file path=README.md

    $ hare chat --local
    hare chat: local, fake LLM, workspace /path/to/project. Ctrl+D quits, Ctrl+C stops a turn.
    hare: recording to /Users/you/.hare/sessions/20261208-101530-4242.jsonl
    > How long is README.md?
      -> read_file path=README.md
      ok read_file  1ms
    (fake LLM) README.md: 120 lines

With piped input (`hare chat --local < questions.txt`) there is no prompt and each line
is shown as `> text`, so the output reads exactly like `hare replay` of the session.

Exit codes: 0 on Ctrl+D or end of input, 2 for a bad flag or an unwritable log or
session file, 130 on Ctrl+C at the prompt. Ctrl+C during a turn only stops that turn.
"""

import argparse
import asyncio
import contextlib
import importlib
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.events import Record
from hare_code.agent.llm import LLM
from hare_code.agent.openai_chat import OpenAIChatLLM
from hare_code.agent.recorder import JsonlRecorder
from hare_code.agent.runner import AgentRunner
from hare_code.agent.tools import ToolContext, ToolRegistry, default_tools
from hare_code.cli.render import TerminalRenderer
from hare_code.config import Config
from hare_code.core.wire import wire_event
from hare_code.logs import configure_logging

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are hare, a coding agent. Use the tools to look at the workspace before you answer."
)
EXIT_INTERRUPTED = 130


def run(args: argparse.Namespace, config: Config) -> int:
    if not args.local:
        print(
            "hare: chat through hare-core comes in S2; use `hare chat --local` for now",
            file=sys.stderr,
        )
        return 2
    if args.max_steps < 1:
        print(f"hare: --max-steps {args.max_steps}: must be at least 1", file=sys.stderr)
        return 2
    llm, llm_name = _make_llm(args, config)
    if llm is None:
        print(
            "hare: --llm nim needs an API key: set NVIDIA_API_KEY in the environment or .env",
            file=sys.stderr,
        )
        return 2
    try:
        context = ToolContext(args.workspace or Path.cwd())
    except ValueError as exc:
        print(f"hare: --workspace: {exc}", file=sys.stderr)
        return 2
    try:
        log_file = configure_logging(config, "hare-chat.log", to_stream=False)
    except OSError as exc:
        print(f"hare: cannot write logs to {config.log_dir}: {exc}", file=sys.stderr)
        return 2

    session_file = _session_file(args, config)
    try:
        recorder = JsonlRecorder(session_file) if session_file else None
    except OSError as exc:
        print(f"hare: cannot record to {session_file}: {exc}", file=sys.stderr)
        return 2

    interactive = sys.stdin.isatty()
    runner = AgentRunner(
        llm=llm,
        tools=ToolRegistry(default_tools(), context),
        system=SYSTEM_PROMPT,
        max_steps=args.max_steps,
        recorder=recorder,
    )
    renderer = TerminalRenderer(sys.stdout, show_user_text=not interactive)

    def show(record: Record) -> None:
        renderer(wire_event(record.event))  # what a client of hare-core would get

    runner.subscribe(show)
    if interactive:
        _enable_line_editing()
        print(
            f"hare chat: local, {llm_name}, workspace {context.workspace}. "
            "Ctrl+D quits, Ctrl+C stops a turn.",
            file=sys.stderr,
        )
    if recorder is not None:
        print(f"hare: recording to {recorder.path}", file=sys.stderr)
    log.info(
        "chat started",
        extra={
            "llm": llm_name,
            "workspace": str(context.workspace),
            "session_file": str(session_file) if session_file else None,
            "log_file": str(log_file) if log_file else None,
        },
    )

    try:
        return _repl(runner, interactive)
    finally:
        asyncio.run(runner.aclose())  # closes the session file


def _session_file(args: argparse.Namespace, config: Config) -> Path | None:
    if args.no_record:
        return None
    if args.record is not None:
        return Path(args.record)
    if config.session_dir is None:
        return None
    # The pid keeps two chats started in the same second apart.
    return config.session_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.jsonl"


def _make_llm(args: argparse.Namespace, config: Config) -> tuple[LLM | None, str]:
    """The LLM --llm asks for and a name for it; None when its API key is missing."""
    if args.llm == "echo":
        return EchoLLM(), "fake LLM"
    model = args.model or config.nim_model
    if config.nim_api_key is None:
        return None, model
    llm = OpenAIChatLLM(
        api_key=config.nim_api_key.get_secret_value(), model=model, base_url=config.nim_base_url
    )
    return llm, f"NIM {model}"


def _repl(runner: AgentRunner, interactive: bool) -> int:
    while True:
        try:
            text = input("> " if interactive else "")
        except EOFError:
            if interactive:
                print(file=sys.stderr)  # end the prompt line Ctrl+D left open
            return 0
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return EXIT_INTERRUPTED
        if not text.strip():
            continue
        try:
            asyncio.run(_turn(runner, text))
        except KeyboardInterrupt:
            # asyncio.run cancelled the turn: it showed turn.cancelled and left the history
            # valid, so the chat goes on.
            continue


async def _turn(runner: AgentRunner, text: str) -> None:
    """One turn, start to end. A failed turn does not raise: the runner logs it and the
    renderer shows turn.failed.

    Ctrl+C makes asyncio.run cancel this coroutine, then every task left, the turn's
    included, and wait for them; so turn.cancelled is shown before KeyboardInterrupt.
    """
    runner.start_turn(text)
    await runner.wait()


def _enable_line_editing() -> None:
    """Arrow keys and history for input(), where the platform has readline."""
    with contextlib.suppress(ImportError):
        importlib.import_module("readline")
