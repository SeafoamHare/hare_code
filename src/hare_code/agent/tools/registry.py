"""ToolRegistry: turns every ToolUseBlock into a ToolResultBlock and never raises for a bad call.

`run` goes through these steps; each failure becomes a result with is_error, so the model
sees what went wrong and can try again:

1. look the tool up by name            unknown tool: grep. Available: read_file
2. validate the input                  invalid input for read_file: offset: Input should be ...
                                       the arguments of read_file are not a JSON object ...
   what it acts on (Tool.subject)      path is outside the workspace: ../x
   the context's Policy decides        read_file was not run: denied by rule read_file(**/.env).
                                       DENIED_BY_RULE_HINT
   ask for approval, if the tool needs it (below)
3. run it under the tool's timeout     read_file timed out after 30s. RERUN_SAFE
                                       (RERUN_CHECK for a tool that is not idempotent)
4. ToolError                           its message, verbatim
5. any other exception                 internal error in read_file: TypeError. NO_RETRY_HINT
                                       (the traceback goes to the log, not to the model)
6. cap the output at max_result_chars  ...[output truncated: 1234 more characters not shown]

Step 6 is a last line of defence; tools should page their own output (read_file does).
The tool's own code (its subject, what the approver is shown, the call itself) runs
through the context's Executor (agent/tools/executor.py); all the rest is done here. In a
session with a sandbox, the registry keeps only the declarations of the tools that run
there: their functions are replaced by one that raises (without_code), so no mistake in
this process can run them here (docs/design/cloud-native-phase5.md 3.1).

CancelledError is not caught: cancelling a turn still cancels the tool, or the wait for
its approval.

Whether a call runs is the context's Policy's to say (agent/policy.py,
docs/design/tool-policy.md): refused by a deny rule, run, or put to the context's
approver, a person. A call refused by a rule emits no approval events: its result says
why. A tool with needs_approval (its effect is ASK_FROM or more: write_file, bash, and any
tool that does not declare its effect) that is not refused shows up in `events` as
approval.requested and approval.resolved, between the call's tool.started and
tool.finished, whoever decided:

    by rule, session, mode   runs; the Policy allowed it without asking
    no approver              bash needs approval, and no one can approve it in this session
    deny                     bash was not run: the user denied it: use uv instead
    allow_session            runs; the same call of the same tool (its subject, or its
                             input) is then allowed for the rest of the session
"""

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from hare_code.agent.approval import DENIED, Approval, ApprovalRequest, Shown
from hare_code.agent.messages import INVALID_ARGUMENTS_KEY, ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Ruling, Subject, call_key
from hare_code.agent.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolSpec,
)
from hare_code.agent.tools.executor import Executor, LocalExecutor

if TYPE_CHECKING:
    from hare_code.agent.events import EventSink

log = logging.getLogger(__name__)

MAX_RESULT_CHARS = 50_000
SHOWN_ARGUMENT_CHARS = 200  # of arguments that were not JSON, in the error back
NO_RETRY_HINT = "This is a bug in the tool, not in your input; retrying will not help."

# After a call that stopped midway, whether running it again is safe: the tool's
# `idempotent` (docs/design/tool-safety.md 7).
RERUN_SAFE = "It is idempotent: running it again is safe."
RERUN_CHECK = "It may have partly completed: check what it did before you run it again."


def rerun_note(idempotent: bool) -> str:
    return RERUN_SAFE if idempotent else RERUN_CHECK


# After a refusal by one of the user's rules, so the model does not try bash instead.
DENIED_BY_RULE_HINT = "The user's rules do not allow this; do not try to do it another way."


def denied_by_rule(tool: str, rule: object) -> str:
    return f"{tool} was not run: denied by rule {rule}. {DENIED_BY_RULE_HINT}"


async def _not_here(*_: object) -> Any:
    raise RuntimeError("this tool's code runs in the session's sandbox, not in this process")


def without_code(tool: Tool[Any]) -> Tool[Any]:
    """What this process keeps of `tool` when the session has a sandbox: all of a tool that
    runs here, else only its declaration, and its subject and describe if they look at the
    input alone."""
    if tool.runs_in == "core":
        return tool
    if tool.input_only:
        return replace(tool, func=_not_here)
    return replace(
        tool,
        func=_not_here,
        subject=None if tool.subject is None else _not_here,
        describe=None if tool.describe is None else _not_here,
    )


class ToolRegistry:
    """The tools of one session, bound to that session's ToolContext."""

    def __init__(
        self,
        tools: Iterable[Tool[Any]],
        context: ToolContext,
        *,
        max_result_chars: int = MAX_RESULT_CHARS,
    ) -> None:
        self._tools: dict[str, Tool[Any]] = {}
        self._context = context
        self._executor: Executor = context.executor or LocalExecutor()
        self._max_result_chars = max_result_chars
        for tool in tools:
            self.register(tool)

    @property
    def context(self) -> ToolContext:
        return self._context

    def register(self, tool: Tool[Any]) -> None:
        if tool.name in self._tools:
            raise ValueError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = without_code(tool) if self._context.sandboxed else tool

    def idempotent(self, name: str) -> bool:
        """Whether running the tool `name` twice is safe; False for a tool it does not have."""
        tool = self._tools.get(name)
        return tool is not None and tool.idempotent

    def specs(self) -> tuple[ToolSpec, ...]:
        """In registration order, so the LLM sees the same tool list on every call."""
        return tuple(tool.spec() for tool in self._tools.values())

    async def read_skill(self, name: str) -> str:
        """The session's skill `name`, as the model is given it, read where its files are
        (Executor.read_skill). SkillError when it has no such skill, or cannot read it."""
        return await self._executor.read_skill(name, self._context)

    async def run(
        self, call: ToolUseBlock, *, events: "EventSink | None" = None, turn: int = 1
    ) -> ToolResultBlock:
        """events and turn: where approval.requested and approval.resolved go, and the
        turn they belong to. The loop passes its own; None: nobody watches."""
        tool = self._tools.get(call.name)
        if tool is None:
            available = ", ".join(self._tools) or "none"
            return _error(call, f"unknown tool: {call.name}. Available: {available}")

        if set(call.input) == {INVALID_ARGUMENTS_KEY}:
            return _error(call, _not_json(tool.name, call.input[INVALID_ARGUMENTS_KEY]))
        try:
            args = tool.params_model.model_validate(call.input)
        except ValidationError as exc:
            return _error(call, f"invalid input for {tool.name}: {_describe(exc)}")

        try:
            subject = await self._executor.subject(tool, args, self._context)
        except ToolError as exc:
            return _error(call, str(exc))
        except Exception as exc:
            return _crashed(call, tool, exc)
        key = call_key(subject, call.input)
        ruling = self._context.policy.decide(tool, subject, key)
        if ruling.verdict == "deny":
            _log_refused(tool, call, ruling, subject)
            return _error(call, denied_by_rule(tool.name, ruling.rule))

        shown: Shown | None = None
        if tool.needs_approval:
            # Imported here: events imports llm, which imports this package.
            from hare_code.agent import events as agent_events

            try:
                shown = await self._executor.describe(tool, args, self._context) or _as_json(call)
            except ToolError as exc:  # it cannot succeed: say so, and ask nobody
                return _error(call, str(exc))
            except Exception as exc:
                return _crashed(call, tool, exc)
            sink = agent_events.NULL_SINK if events is None else events
            refused = await self._approve(tool, shown, ruling, key, call, sink, turn)
            if refused is not None:
                return refused

        deadline = asyncio.timeout(tool.timeout_s)
        try:
            async with deadline:
                output = await self._executor.run(
                    tool, args, self._context, call_id=call.id, turn=turn, shown=shown
                )
        except ToolError as exc:
            return _error(call, str(exc))
        except TimeoutError as exc:
            if deadline.expired():
                timed_out = f"{tool.name} timed out after {tool.timeout_s:g}s."
                return _error(call, f"{timed_out} {rerun_note(tool.idempotent)}")
            return _crashed(call, tool, exc)  # the tool raised TimeoutError itself
        except Exception as exc:
            return _crashed(call, tool, exc)
        return ToolResultBlock(tool_use_id=call.id, content=self._cap(output))

    async def _approve(
        self,
        tool: Tool[Any],
        shown: Shown,
        ruling: Ruling,
        key: str,
        call: ToolUseBlock,
        events: "EventSink",
        turn: int,
    ) -> ToolResultBlock | None:
        """Approve the call as the Policy ruled, asking the approver when it said ask;
        None when the tool may run, else the result to answer with."""
        from hare_code.agent import events as agent_events  # see run

        approver = self._context.approver
        if ruling.verdict == "ask" and approver is None:
            return _error(
                call, f"{tool.name} needs approval, and no one can approve it in this session"
            )
        events.emit(
            agent_events.ApprovalRequested(
                turn=turn,
                call_id=call.id,
                tool=tool.name,
                command=shown.command,
                description=shown.description,
                warnings=shown.warnings,
                diff=shown.diff,
            )
        )
        if ruling.verdict == "allow":
            # by rule, session or mode; for a rule, which one, as reason.
            assert ruling.by is not None
            reason = str(ruling.rule) if ruling.rule is not None else None
            approval = Approval("allow", by=ruling.by, reason=reason)
        else:
            assert approver is not None
            request = ApprovalRequest(
                turn,
                call.id,
                tool.name,
                shown.command,
                shown.description,
                shown.warnings,
                shown.diff,
            )
            try:
                approval = await approver(request)
            except Exception as exc:  # a bug in the approver: never run unapproved
                log.error("approver failed", extra={"tool": tool.name, "id": call.id}, exc_info=exc)
                approval = Approval(
                    "deny", by="error", reason=f"asking for approval failed: {type(exc).__name__}"
                )
        events.emit(
            agent_events.ApprovalResolved(
                turn=turn,
                call_id=call.id,
                decision=approval.decision,
                by=approval.by,
                reason=approval.reason,
            )
        )
        log.info(
            "tool approval",
            extra={
                "tool": tool.name,
                "id": call.id,
                "decision": approval.decision,
                "by": approval.by,
            },
        )
        if approval.decision == "deny":
            return _error(call, f"{tool.name} was not run: {approval.reason or DENIED}")
        if approval.decision == "allow_session":
            self._context.policy.remember(tool.name, key)
        return None

    def _cap(self, output: str) -> str:
        limit = self._max_result_chars
        if len(output) <= limit:
            return output
        hidden = len(output) - limit
        return f"{output[:limit]}\n...[output truncated: {hidden} more characters not shown]"


def _log_refused(
    tool: Tool[Any], call: ToolUseBlock, ruling: Ruling, subject: Subject | None
) -> None:
    log.info(
        "tool policy",
        extra={
            "tool": tool.name,
            "id": call.id,
            "decision": ruling.verdict,
            "by": ruling.by,
            "rule": str(ruling.rule),
            "subject": subject.text if subject is not None else None,
        },
    )


def _error(call: ToolUseBlock, message: str) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=call.id, content=message, is_error=True)


def _crashed(call: ToolUseBlock, tool: Tool[Any], exc: Exception) -> ToolResultBlock:
    # A bug, not something the model can fix: details go to the log, not to the model.
    # The hint keeps the model from repeating the same call until the step limit.
    log.error("tool crashed", extra={"tool": tool.name, "id": call.id}, exc_info=exc)
    return _error(call, f"internal error in {tool.name}: {type(exc).__name__}. {NO_RETRY_HINT}")


def _as_json(call: ToolUseBlock) -> Shown:
    """What a tool without describe() shows the person: its input, as sent."""
    return Shown(json.dumps(call.input, ensure_ascii=False, sort_keys=True), "")


def _not_json(tool: str, raw: object) -> str:
    """What the model is told when its arguments were not a JSON object at all."""
    text = str(raw)
    shown = f"{text[:SHOWN_ARGUMENT_CHARS]}..." if len(text) > SHOWN_ARGUMENT_CHARS else text
    return f"the arguments of {tool} are not a JSON object (cut off?): {shown}"


def _describe(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_url=False):
        where = ".".join(str(part) for part in error["loc"]) or "input"
        parts.append(f"{where}: {error['msg']}")
    return "; ".join(parts)
