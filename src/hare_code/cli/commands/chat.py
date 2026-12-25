"""`hare chat`: talk to the agent, in hare-core or (--local) in this process.

By default the session lives in hare-core: hare chat connects (--host, --port), asks for
a session in this directory, sends each line as a turn and prints the events that come
back. hare-core reads the API key and writes the session file, in its own
HARE_SESSION_DIR. --local runs the same AgentRunner right here instead, without
hare-core, and records where hare chat says.

The LLM is EchoLLM (a fake, no network) unless `--llm nim` picks a real model on NVIDIA
NIM; then every reply also shows the tokens it cost, and the session file records them:

    > How long is README.md?
      tokens  in 296  out 48 (reasoning 27)  cache read 0  cache write n/a
      -> read_file path=README.md

    $ hare chat
    hare chat: hare-core 127.0.0.1:7437, fake LLM, workspace /work. Ctrl+D quits, Ctrl+C ...
    hare: hare-core is recording to /Users/you/.hare/sessions/20261208-101530-s-1a2b3c4d.jsonl
    > How long is README.md?
      -> read_file path=README.md
      ok read_file  1ms
    (fake LLM) README.md: 120 lines

With piped input (`hare chat < questions.txt`) there is no prompt and each line is shown
as `> text`, so the output reads exactly like `hare replay` of the session.

bash (docs/design/bash.md): with --bash ask (the default unless HARE_BASH says otherwise)
each command the model wants to run is shown, and the chat asks y / a / n before it runs.
Through hare-core the answer goes back with tool.approve, so another client (hare tui) may
answer it first. With piped input nobody can answer, so every command is denied, saying to
use --bash allow; --bash off gives the model no bash at all. write_file and edit_file
(docs/design/files.md) are the same with --write: the chat shows the change as a diff.

Exit codes: 0 on Ctrl+D or end of input; 2 for a bad flag, an unwritable log or session
file, or a session hare-core refuses (missing API key, bad workspace); 1 when hare-core
cannot be reached or goes away, or another client closed the session; 130 on Ctrl+C at the
prompt. Ctrl+C during a turn only stops that turn, and a turn hare-core refuses (another
client's is running in this session) is reported and the chat goes on.

Closing the terminal (SIGHUP) or `kill` (SIGTERM) also closes the session in hare-core
before the chat ends, with exit code 129 or 143 (hare_code.cli.signals). --local has no
session there, so they simply end it.
"""

import argparse
import asyncio
import contextlib
import dataclasses
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable, Collection, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from hare_code import agent_setup
from hare_code.agent.events import (
    EventBus,
    Record,
    SessionResumed,
    SessionSettings,
    SessionStarted,
)
from hare_code.agent.llm import LLM
from hare_code.agent.mcp.hub import McpSnapshot
from hare_code.agent.recorder import FileInUseError, JsonlRecorder, session_files
from hare_code.agent.resume import Restored, ResumeError, open_to_resume
from hare_code.agent.runner import REPLAY_BUFFER_EVENTS, AgentRunner
from hare_code.agent.skills import SkillError, parse_skill_request
from hare_code.agent.tools import ToolContext
from hare_code.agent_setup import LLMChoice, make_llm, system_prompt, task_store
from hare_code.cli.approval_prompt import TerminalApprover, TerminalPrompt, no_terminal
from hare_code.cli.remote import Ask, RemoteSession
from hare_code.cli.render import TerminalRenderer
from hare_code.cli.signals import Ended, EndSignals, end_signals
from hare_code.config import Config, ConfigError
from hare_code.core.wire import wire_event
from hare_code.logs import configure_logging
from hare_code.protocol.commands import RepoSource, SessionCreateCommand, SessionResumeCommand
from hare_code.protocol.common import Decision
from hare_code.protocol.envelope import (
    CLONE_FAILED,
    INVALID_PARAMS,
    LLM_UNAVAILABLE,
    SESSION_NOT_FOUND,
    SESSION_OPEN,
)
from hare_code.protocol.events import ApprovalRequestedEvent, EventParams
from hare_code.rpc_client import AgentUnavailable, ClientError, RequestTooLarge, RpcCallError

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession

log = logging.getLogger(__name__)

EXIT_INTERRUPTED = 130
LOG_FILE_NAME = "hare-chat.log"

# Runs one turn to its end. Ctrl+C during it raises KeyboardInterrupt once it has stopped.
type RunTurn = Callable[[str], None]
# input(), or something that behaves like it: shows the prompt, returns the line.
type ReadLine = Callable[[str], str]


def run(args: argparse.Namespace, config: Config) -> int:
    """Without --local, cli.main has already checked --host, --port and --timeout."""
    if args.max_steps is not None and args.max_steps < 1:
        print(f"hare: --max-steps {args.max_steps}: must be at least 1", file=sys.stderr)
        return 2
    if args.resume is not None and args.workspace is not None:
        print("hare: --resume keeps the session's workspace: drop --workspace", file=sys.stderr)
        return 2
    if problem := repo_flags_problem(args):
        print(f"hare: {problem}", file=sys.stderr)
        return 2
    if not args.local and args.record is not None:
        print(
            "hare: --record FILE needs --local: hare-core writes its session files to its "
            "own HARE_SESSION_DIR (--no-record turns that off)",
            file=sys.stderr,
        )
        return 2
    return _local(args, config) if args.local else _remote(args, config)


def repo_flags_problem(args: argparse.Namespace) -> str | None:
    """What is wrong with --repo and --ref beside the other flags; None when nothing."""
    if args.ref is not None and args.repo is None:
        return "--ref picks what --repo checks out: give --repo too"
    if args.repo is None:
        return None
    if getattr(args, "local", False):
        return "--repo is cloned by hare-core: drop --local, or use --workspace"
    if args.workspace is not None:
        return "--repo is the session's workspace: drop --workspace"
    if getattr(args, "resume", None) is not None:
        return "--resume keeps the session's workspace: drop --repo"
    return None


# ---- through hare-core ----


def _remote(args: argparse.Namespace, config: Config) -> int:
    try:
        log_file = configure_logging(config, LOG_FILE_NAME, to_stream=False)
    except OSError as exc:
        print(f"hare: cannot write logs to {config.log_dir}: {exc}", file=sys.stderr)
        return 2
    interactive = sys.stdin.isatty()
    renderer = TerminalRenderer(sys.stdout, show_user_text=not interactive)
    loop_ending = _LoopEnding() if interactive else None
    sync_ending = None if interactive else EndSignals()
    prompt = TerminalPrompt(sys.stderr)

    def has_ended() -> bool:
        if loop_ending is not None:
            return loop_ending.received is not None
        assert sync_ending is not None
        return sync_ending.received is not None

    def show(params: EventParams) -> None:
        if not has_ended():  # else the terminal may be gone
            prompt.break_line()  # an answer from another client ends our question
            renderer(params.event)

    command = resume_command(args) if args.resume is not None else session_command(args)
    # One loop for the whole chat: the connection outlives every turn.
    ending_ctx: contextlib.AbstractContextManager[Any] = (
        sync_ending if sync_ending is not None else contextlib.nullcontext()
    )
    with asyncio.Runner() as loop, ending_ctx:
        if loop_ending is not None:
            loop_ending.install(loop.get_loop())
        # A signal during open() waits for it (at most three times --timeout): stopping
        # halfway could leave a session whose id never arrived.
        try:
            session = loop.run(
                RemoteSession.open(
                    args.host,
                    args.port,
                    command,
                    on_event=show,
                    timeout=args.timeout,
                    ask=_asker(prompt, interactive, renderer.label),
                    ws=args.ws,
                    open_timeout=config.clone_timeout_s + args.timeout if args.repo else None,
                )
            )
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return EXIT_INTERRUPTED
        except AgentUnavailable as exc:
            print(f"hare: {exc}; or chat without it: hare chat --local", file=sys.stderr)
            return 1
        except RpcCallError as exc:
            return _refused(exc)
        except ClientError as exc:
            print(f"hare: {exc}", file=sys.stderr)
            return 1

        def turn(text: str) -> None:
            # Only this turn failed, not the chat: sessions are shared, so another client
            # (hare tui) may be running a turn in this one.
            try:
                if loop_ending is not None:
                    loop.run(loop_ending.guard(session.run_turn(text), on_end=session.leave))
                else:
                    assert sync_ending is not None
                    loop.run(sync_ending.guard(session.run_turn(text), on_end=session.leave))
            except RpcCallError as exc:
                if exc.error.code == SESSION_NOT_FOUND:
                    raise
                print(f"hare: hare-core refused the turn: {exc.error.message}", file=sys.stderr)
            except RequestTooLarge as exc:
                print(f"hare: {exc}", file=sys.stderr)

        try:
            created = session.created
            if interactive:
                prompt_session = _make_prompt_session()
                print(
                    f"hare chat: hare-core {args.agent}, {created.llm_name}, "
                    f"workspace {created.workspace}. Ctrl+D quits, Ctrl+C stops a turn.",
                    file=sys.stderr,
                )
            if args.resume is not None:
                print(
                    f"hare: resumed {created.session_id} (workspace {created.workspace})",
                    file=sys.stderr,
                )
            if created.session_file is not None:
                print(f"hare: hare-core is recording to {created.session_file}", file=sys.stderr)
            log.info(
                "chat started",
                extra={
                    "agent": args.agent,
                    "session_id": created.session_id,
                    "llm": created.llm_name,
                    "workspace": created.workspace,
                    "session_file": created.session_file,
                    "log_file": str(log_file) if log_file else None,
                },
            )
            if interactive:
                assert loop_ending is not None
                read_line: ReadLine = _prompt_reader(loop, loop_ending, prompt_session)
            else:
                assert sync_ending is not None
                read_line = _reader_beside(loop, sync_ending.read_line)
            return _repl(turn, interactive, read_line)
        except Ended as exc:
            if interactive:
                _end_prompt_line()
            return exc.exit_code
        except RpcCallError:  # turn() lets only SESSION_NOT_FOUND through
            print("hare: another client closed this session in hare-core", file=sys.stderr)
            return 1
        except ClientError as exc:
            print(f"hare: lost the connection to hare-core: {exc}", file=sys.stderr)
            return 1
        finally:
            # A second Ctrl+C here only leaves the session behind in hare-core.
            with contextlib.suppress(KeyboardInterrupt):
                loop.run(session.aclose())


def resume_command(args: argparse.Namespace) -> SessionResumeCommand:
    """The session.resume hare chat --resume asks for: only the flags given change the
    recorded settings."""
    return SessionResumeCommand(
        session_id=args.resume or None,  # --resume alone: the newest not open
        llm=args.llm,
        model=args.model,
        max_steps=args.max_steps,
        bash=args.bash,
        write=args.write,
    )


def session_command(args: argparse.Namespace) -> SessionCreateCommand:
    """The session.create that hare chat's or hare tui's flags ask for."""
    repo = args.repo
    return SessionCreateCommand(
        # Absolute: hare-core would read a relative path against its own cwd.
        workspace=None if repo else str((args.workspace or Path.cwd()).absolute()),
        repo=RepoSource(url=repo, ref=args.ref) if repo else None,
        llm=args.llm or "echo",
        model=args.model or None,  # --model "": the configured one, as with --local
        max_steps=args.max_steps,  # None: hare-core's HARE_MAX_STEPS
        record=not args.no_record,
        bash=args.bash,  # None: hare-core's HARE_BASH
        write=args.write,  # None: hare-core's HARE_WRITE
    )


def _asker(prompt: TerminalPrompt, interactive: bool, label: Callable[[str], str]) -> Ask:
    """How hare chat answers approval.requested: ask the terminal, or say nobody can."""

    async def ask(request: ApprovalRequestedEvent) -> tuple[Decision, str | None]:
        if not interactive:
            return "deny", no_terminal(request.tool)
        return await prompt.ask(
            request.tool, None if request.agent is None else label(request.agent)
        )

    return ask


def _refused(exc: RpcCallError) -> int:
    """hare-core would not create (or resume) the session: say which flag to change."""
    error = exc.error
    data = error.data if isinstance(error.data, dict) else {}
    session_id = data.get("session_id")
    if error.code == SESSION_OPEN:
        print(
            f"hare: session {session_id} is open in hare-core: watch it with hare tui (/watch)",
            file=sys.stderr,
        )
        return 2
    if error.code == SESSION_NOT_FOUND:
        what = f"session {session_id}" if session_id else "session"
        print(f"hare: hare-core has no {what} to resume", file=sys.stderr)
        return 2
    if error.code == CLONE_FAILED:
        print(f"hare: --repo: {error.message}", file=sys.stderr)
        return 2
    for flag in ("bash", "write"):  # above what hare-core lets a remote client ask for
        if error.code == INVALID_PARAMS and flag in data and "error" in data:
            print(f"hare: --{flag} {data[flag]}: {data['error']}", file=sys.stderr)
            return 2
    if error.code == INVALID_PARAMS and "repo" in data:
        print(f"hare: --repo: {data.get('error', error.message)}", file=sys.stderr)
        return 2
    if error.code == INVALID_PARAMS and "workspace" not in data and "error" in data:
        what = f" {session_id}" if session_id else ""
        print(f"hare: cannot resume{what}: {data['error']}", file=sys.stderr)
        return 2
    if error.code == LLM_UNAVAILABLE:
        print(f"hare: --llm {error.message}", file=sys.stderr)
        return 2
    if error.code == INVALID_PARAMS and isinstance(error.data, dict) and "workspace" in error.data:
        print(f"hare: --workspace: {error.data.get('error', error.message)}", file=sys.stderr)
        return 2
    print(f"hare: hare-core refused the session: {error.message}", file=sys.stderr)
    return 1


# ---- in this process (--local) ----


def _local(args: argparse.Namespace, config: Config) -> int:
    resumed: tuple[JsonlRecorder, Restored] | None = None
    if args.resume is not None:
        resumed = _open_to_resume(args, config)
        if resumed is None:
            return 2
    recorder = resumed[0] if resumed else None
    try:
        return _run_local(args, config, resumed)
    finally:
        # Closed already by the runner, unless the chat ended before it had one.
        if recorder is not None:
            recorder.close()


def _open_to_resume(
    args: argparse.Namespace, config: Config
) -> tuple[JsonlRecorder, Restored] | None:
    """The file --resume names, locked and restored; None, said why, when it cannot be.

    --resume alone: the newest file in session_dir that no other hare process records to.
    """
    if args.resume:
        return _open_file_to_resume(Path(args.resume))
    files = session_files(config.session_dir)
    for path in files:
        try:
            return open_to_resume(path, tail_size=REPLAY_BUFFER_EVENTS)
        except (FileInUseError, FileNotFoundError):  # open elsewhere, or gone since listed
            continue
        except ResumeError as exc:
            print(f"hare: cannot resume {path}: {exc}", file=sys.stderr)
            return None
        except OSError as exc:
            print(f"hare: cannot resume {path}: {exc.strerror}", file=sys.stderr)
            return None
    if files:
        print(
            f"hare: every session in {config.session_dir} is in use by another hare process",
            file=sys.stderr,
        )
    else:
        print(f"hare: no session to resume in {config.session_dir}", file=sys.stderr)
    return None


def _open_file_to_resume(path: Path) -> tuple[JsonlRecorder, Restored] | None:
    """The session file --resume FILE names, locked and restored; None, said why, when not."""
    try:
        return open_to_resume(path, tail_size=REPLAY_BUFFER_EVENTS)
    except FileNotFoundError:
        print(f"hare: no such session file: {path}", file=sys.stderr)
    except FileInUseError:
        print(f"hare: {path} is in use by another hare process", file=sys.stderr)
    except ResumeError as exc:
        print(f"hare: cannot resume {path}: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"hare: cannot resume {path}: {exc.strerror}", file=sys.stderr)
    return None


def _run_local(
    args: argparse.Namespace, config: Config, resumed: tuple[JsonlRecorder, Restored] | None
) -> int:
    if resumed is None:
        pid = os.getpid()
        choice: LLMChoice = args.llm or "echo"
        settings = SessionSettings(
            session_id=f"local-{pid}",
            workspace=str(args.workspace or Path.cwd()),
            llm=choice,
            model=agent_setup.model_name(choice, args.model, config),
            bash=args.bash or config.bash,
            write=args.write or config.write,
            max_steps=args.max_steps or config.max_steps,
            # The pid keeps two chats started in the same second apart.
            task_list=agent_setup.session_name(str(pid)),
            subagents=config.subagents,
        )
        restored = None
    else:
        restored = resumed[1]
        settings = agent_setup.resumed_settings(
            restored.settings,
            config,
            llm=args.llm,
            model=args.model,
            bash=args.bash,
            write=args.write,
            max_steps=args.max_steps,
        )
    llm, llm_name = _make_llm(settings.llm, settings.model, config)
    if llm is None:
        print(
            "hare: --llm nim needs an API key: set NVIDIA_API_KEY in the environment or .env",
            file=sys.stderr,
        )
        return 2
    interactive = sys.stdin.isatty()
    prompt = TerminalPrompt(sys.stderr)
    renderer = TerminalRenderer(sys.stdout, show_user_text=not interactive)
    bash, write = settings.bash, settings.write
    try:
        rules = agent_setup.load_rules(config)
        servers = agent_setup.load_mcp_config(config)
    except ConfigError as exc:
        print(f"hare: invalid config: {exc}", file=sys.stderr)
        return 2
    shell = agent_setup.shell(config, bash, settings.session_id)
    name = settings.task_list
    try:
        tasks = task_store(config, name) if name is not None else None
        context = ToolContext(
            Path(settings.workspace),
            tasks=tasks,
            shell=shell,
            approver=TerminalApprover(prompt, interactive=interactive, label=renderer.label),
            policy=agent_setup.policy(rules, {"bash": bash, "write_file": write}),
        )
    except ValueError as exc:
        where = "the session's workspace" if resumed else "--workspace"
        print(f"hare: {where}: {exc}", file=sys.stderr)
        return 2
    try:
        log_file = configure_logging(config, LOG_FILE_NAME, to_stream=False)
    except OSError as exc:
        print(f"hare: cannot write logs to {config.log_dir}: {exc}", file=sys.stderr)
        return 2

    if resumed is not None:
        recorder: JsonlRecorder | None = resumed[0]
    else:
        assert name is not None
        session_file = _session_file(args, config, name)
        try:
            recorder = JsonlRecorder(session_file) if session_file else None
        except OSError as exc:
            print(f"hare: cannot record to {session_file}: {exc}", file=sys.stderr)
            return 2

    settings = settings.model_copy(
        update={
            "workspace": str(context.workspace),
            "task_list": name if tasks is not None else None,
        }
    )
    opening = (
        SessionStarted(**settings.model_dump())
        if restored is None
        else SessionResumed(**settings.model_dump())
    )
    memory = agent_setup.load_memory(
        config.instructions, config.memory_dir, context.workspace, rules
    )
    skills = agent_setup.load_skills(config.skills_dir, context.workspace, rules)
    context = dataclasses.replace(context, memory=memory, skills=skills)
    # Its own thread and loop: the servers outlive each turn's asyncio.run (mcp.md 6).
    hub = agent_setup.mcp_hub(config, servers)
    try:
        hub.start()
        runner = _local_runner(
            config, settings, context, llm, recorder, opening, restored, hub.snapshot(rules)
        )
    except BaseException:
        hub.close()
        raise

    def show(record: Record) -> None:
        prompt.break_line()
        renderer(wire_event(record.event))  # what a client of hare-core gets

    # From the opening on: what the session read (memory.loaded) is shown first.
    runner.subscribe(show, since_seq=runner.opening_seq)
    read_line: ReadLine = input
    if interactive:
        read_line = _make_prompt_session().prompt
        print(
            f"hare chat: local, {llm_name}, workspace {context.workspace}. "
            "Ctrl+D quits, Ctrl+C stops a turn.",
            file=sys.stderr,
        )
    if restored is not None:
        print(
            f"hare: resumed {settings.session_id} ({restored.turns} turns, "
            f"workspace {context.workspace})",
            file=sys.stderr,
        )
    if recorder is not None:
        print(f"hare: recording to {recorder.path}", file=sys.stderr)
    log.info(
        "chat started",
        extra={
            "agent": "local",
            "llm": llm_name,
            "bash": bash,
            "write": write,
            "workspace": str(context.workspace),
            "session_file": str(recorder.path) if recorder else None,
            "resumed": restored is not None,
            "log_file": str(log_file) if log_file else None,
        },
    )
    listed = {f.name for f in skills.listed}

    def turn(text: str) -> None:
        # Ctrl+C makes asyncio.run cancel _turn, then every task left, the turn's
        # included, and wait for them; so turn.cancelled is shown before KeyboardInterrupt.
        asyncio.run(_turn(runner, text, listed))

    try:
        return _repl(turn, interactive, read_line)
    finally:
        try:
            asyncio.run(runner.aclose())  # closes the session file
        finally:
            hub.close()


def _local_runner(
    config: Config,
    settings: SessionSettings,
    context: ToolContext,
    llm: LLM,
    recorder: JsonlRecorder | None,
    opening: SessionStarted | SessionResumed,
    restored: Restored | None,
    mcp: McpSnapshot,
) -> AgentRunner:
    """The local chat's session, from what _run_local has read and checked."""
    tasks, shell, memory, skills = context.tasks, context.shell, context.memory, context.skills
    assert memory is not None and skills is not None
    write = settings.write
    bus = EventBus(last_seq=restored.last_seq if restored else 0)
    return AgentRunner(
        llm=llm,
        tools=agent_setup.tool_registry(
            config,
            context,
            llm=llm,
            events=bus,
            write=write != "off",
            subagents=settings.subagents,
            # Each turn has its own asyncio.run, which cancels what is left when it ends.
            background=False,
            restored=restored,
            mcp=mcp.tools,
        ),
        system=system_prompt(
            tasks=tasks is not None,
            bash=shell is not None,
            write=write != "off",
            memory=memory,
            skills=skills,
            subagents=settings.subagents,
            mcp=bool(mcp.tools),
        ),
        bus=bus,
        max_steps=settings.max_steps,
        recorder=recorder,
        opening=opening,
        memory=memory.event(),
        skills=skills.event(),
        mcp=mcp.event(),
        restored=restored,
        compactor=agent_setup.compactor(config),
    )


async def _turn(runner: AgentRunner, text: str, skills: Collection[str] = ()) -> None:
    """One turn, start to end. A failed turn does not raise: the runner logs it and the
    renderer shows turn.failed. `/name words` with `name` one of `skills` asks for that
    skill (docs/design/skills.md 6.2)."""
    request = parse_skill_request(text, skills)
    try:
        if request is None:
            await runner.start_turn(text)
        else:
            await runner.start_turn(request[1], skill=request[0])
    except SkillError as exc:  # the skill's file changed or went since the session began
        print(f"hare: {exc}", file=sys.stderr)
        return
    await runner.wait()


def _session_file(args: argparse.Namespace, config: Config, name: str) -> Path | None:
    if args.no_record:
        return None
    if args.record is not None:
        return Path(args.record)
    if config.session_dir is None:
        return None
    return config.session_dir / f"{name}.jsonl"


def _make_llm(choice: LLMChoice, model: str | None, config: Config) -> tuple[LLM | None, str]:
    """The LLM the session uses and a name for it; None when its API key is missing."""
    return make_llm(choice, model, config)


# ---- shared ----


def _repl(turn: RunTurn, interactive: bool, read_line: ReadLine) -> int:
    while True:
        try:
            text = read_line("> " if interactive else "")
        except EOFError:
            if interactive:
                _end_prompt_line()
            return 0
        except KeyboardInterrupt:
            print(file=sys.stderr)
            return EXIT_INTERRUPTED
        if not text.strip():
            continue
        try:
            turn(text)
        except KeyboardInterrupt:
            # The turn showed turn.cancelled and left the history valid: the chat goes on.
            continue


def _end_prompt_line() -> None:
    """Start a new line after a prompt nobody answered."""
    with contextlib.suppress(OSError):  # a closed terminal also ends the input
        print(file=sys.stderr)


class _QuietTerminal:
    """stdout for prompt_toolkit: once a write fails (the terminal is gone), later writes
    do nothing so prompt_toolkit can finish tearing down without raising OSError."""

    def __init__(self, file: TextIO) -> None:
        self._file = file
        self._gone = False
        self.encoding = file.encoding
        self.errors = file.errors

    def write(self, text: str) -> int:
        if not self._gone:
            try:
                self._file.write(text)
            except OSError:
                self._gone = True
        return len(text)

    def flush(self) -> None:
        if not self._gone:
            try:
                self._file.flush()
            except OSError:
                self._gone = True

    def fileno(self) -> int:
        return self._file.fileno()

    def isatty(self) -> bool:
        return not self._gone and self._file.isatty()


class _LoopEnding:
    """SIGHUP and SIGTERM on an asyncio loop, for interactive `hare chat` with prompt_toolkit.

    prompt_toolkit installs a SIGWINCH handler via loop.add_signal_handler(), which owns
    signal.set_wakeup_fd() and would displace EndSignals' pipe. Registering SIGHUP and
    SIGTERM on the same loop avoids that conflict and keeps every wait inside the loop.
    """

    def __init__(self) -> None:
        self.received: signal.Signals | None = None
        self._stop: Callable[[signal.Signals], None] | None = None

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        for sig in end_signals():
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._on_signal, sig)

    def _on_signal(self, sig: signal.Signals) -> None:
        if self.received is not None:
            return
        self.received = sig
        if self._stop is not None:
            self._stop(sig)

    async def guard[T](
        self,
        work: Coroutine[Any, Any, T],
        *,
        on_end: Callable[[], None] | None = None,
        stop_with: Callable[[signal.Signals], None] | None = None,
    ) -> T:
        """Await `work`. A signal runs stop_with (or on_end + cancel) and raises Ended."""
        task = asyncio.current_task()
        assert task is not None

        def stop(sig: signal.Signals) -> None:
            if stop_with is not None:
                stop_with(sig)
            else:
                if on_end is not None:
                    on_end()
                task.cancel()

        self._stop = stop
        try:
            if self.received is not None:
                work.close()
                raise Ended(self.received)
            return await work
        except asyncio.CancelledError:
            if self.received is not None:
                raise Ended(self.received) from None
            raise  # Ctrl+C
        finally:
            self._stop = None


def _make_prompt_session() -> "PromptSession[str]":
    """Interactive line editor (arrow keys, history) without C readline/libedit.

    Imported lazily so `hare ping`, `hare replay`, and piped `hare chat` do not pay
    prompt_toolkit's import time.
    """
    from prompt_toolkit import PromptSession
    from prompt_toolkit.output.vt100 import Vt100_Output

    return PromptSession(output=Vt100_Output.from_pty(_QuietTerminal(sys.stdout)))  # type: ignore[arg-type]


def _reader_beside(loop: asyncio.Runner, read_line: ReadLine) -> ReadLine:
    """read_line, while `loop` goes on in another thread.

    Whoever writes to the pipe may take minutes over the next line, and hare-core drops a
    WebSocket that has not answered its ping within 20 seconds. read_line stays in the main
    thread, the only one a signal can interrupt.
    """

    def read(prompt: str) -> str:
        running = loop.get_loop()
        # daemon: a second Ctrl+C may cut the join short, and must not keep the process.
        beside = threading.Thread(target=running.run_forever, name="chat-loop", daemon=True)
        beside.start()
        try:
            return read_line(prompt)
        finally:
            running.call_soon_threadsafe(running.stop)
            beside.join()  # the caller runs the loop next

    return read


def _prompt_reader(
    loop: asyncio.Runner, ending: _LoopEnding, prompt_session: "PromptSession[str]"
) -> ReadLine:
    """Read one line via prompt_toolkit on `loop`, ending cleanly on SIGHUP/SIGTERM."""

    def read_line(prompt_text: str) -> str:
        async def ask() -> str:
            task = asyncio.current_task()
            assert task is not None

            def stop_prompt(sig: signal.Signals) -> None:
                app = prompt_session.app
                if app.is_running and app.future is not None and not app.future.done():
                    app.exit(exception=Ended(sig))
                else:
                    task.cancel()

            return await ending.guard(
                prompt_session.prompt_async(prompt_text), stop_with=stop_prompt
            )

        return loop.run(ask())

    return read_line
