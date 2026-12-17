"""PendingApprovals: the commands of one session that wait for a client's tool.approve.

    approvals = PendingApprovals(timeout_s=600)
    context = ToolContext(workspace, approver=approvals.ask)          # the agent asks...
    approvals.answer(call_id, Approval("allow", by="c3"))            # ...a client answers
    approvals.answer(call_id, Approval("allow", by="c3"), agent="1")  # ...for subagent 1

The agent emits approval.requested itself (agent/tools/registry.py), so every client
watching the session sees it; this only waits for the first answer. One that comes later,
or for a call nothing waits for, is not accepted (tool.approve's `accepted: false`).

A call is named by its agent and its id together: each agent's LLM picks its own ids, so
a subagent's call may have the same id as its parent's (docs/design/subagents.md 8.1).

Nobody answering within timeout_s is a deny, by "timeout": with no client watching, a
turn must not wait forever. A cancelled turn, or a closed session, cancels the wait, and
the command never runs (docs/design/bash.md 4.4).
"""

import asyncio

from hare_code.agent.approval import Approval, ApprovalRequest

type CallKey = tuple[str | None, str]
"""(agent, call_id): agent is None for the session's own agent."""


class PendingApprovals:
    def __init__(self, timeout_s: float) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self._timeout_s = timeout_s
        self._waiting: dict[CallKey, asyncio.Future[Approval]] = {}

    @property
    def waiting(self) -> frozenset[CallKey]:
        """The calls that wait for an answer."""
        return frozenset(self._waiting)

    async def ask(self, request: ApprovalRequest) -> Approval:
        """The Approver of a hare-core session: wait for answer(), or the timeout."""
        future: asyncio.Future[Approval] = asyncio.get_running_loop().create_future()
        key = (request.agent, request.call_id)
        self._waiting[key] = future
        try:
            async with asyncio.timeout(self._timeout_s):
                return await future
        except TimeoutError:
            return Approval(
                "deny", by="timeout", reason=f"no one approved it within {_span(self._timeout_s)}"
            )
        finally:
            self._waiting.pop(key, None)

    def answer(self, call_id: str, approval: Approval, *, agent: str | None = None) -> bool:
        """Give the answer for agent's call call_id; False when nothing waits for it."""
        future = self._waiting.pop((agent, call_id), None)
        if future is None or future.done():
            return False
        future.set_result(approval)
        return True


def _span(seconds: float) -> str:
    """600 -> 10m, 3600 -> 1h, 90 -> 90s."""
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds / 3600:g}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds / 60:g}m"
    return f"{seconds:g}s"
