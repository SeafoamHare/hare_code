"""The overview table: one row per session in hare-core, from its SessionSummary."""

from typing import Final

from hare_code.protocol.common import SessionSummary

COLUMNS: Final = ("session", "state", "turns", "last", "tokens", "llm", "workspace")


def row(summary: SessionSummary) -> tuple[str, ...]:
    """The cells of one session's row, in COLUMNS order."""
    usage = summary.usage
    tokens = "-" if usage is None else f"in {usage.input_tokens} out {usage.output_tokens}"
    return (
        summary.session_id,
        summary.state,
        str(summary.turns),
        summary.last_outcome or "-",
        tokens,
        summary.llm_name,
        summary.workspace,
    )
