"""The overview table: one row per session in hare-core, from its SessionSummary."""

from collections.abc import Sequence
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


def lines(numbered: Sequence[tuple[int, SessionSummary]], watching: str | None) -> list[str]:
    """`/sessions`: a header, then a numbered row per session; `*` marks the watched one."""
    if not numbered:
        return ["(no sessions)"]
    header = ("", "#", *COLUMNS)
    body = [
        ("*" if summary.session_id == watching else "", str(number), *row(summary))
        for number, summary in numbered
    ]
    widths = [max(len(cells[i]) for cells in (header, *body)) for i in range(len(header))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(cells, widths, strict=True)).rstrip()
        for cells in (header, *body)
    ]
