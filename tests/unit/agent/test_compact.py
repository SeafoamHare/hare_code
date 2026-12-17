"""The pure parts of compaction: budget, estimate, clearing, cut point, summary, transcript
(docs/design/compaction.md)."""

import asyncio
import json
from collections.abc import Sequence

import pytest

from hare_code.agent.compact import (
    CANCELLED,
    CHARS_PER_TOKEN,
    CLEAR_MIN_CHARS,
    KEEP_RESULTS,
    MIN_SUMMARIZED_PERCENT,
    OMITTED,
    RESULT_TRANSCRIPT_CHARS,
    SKIPPED,
    SUMMARY_MARK,
    SUMMARY_PROMPT,
    Budget,
    CompactionError,
    Compactor,
    LastCall,
    base_chars,
    clear_old_results,
    clear_results,
    compacted,
    cut_point,
    describe_call,
    estimate,
    message_chars,
    summarized_share,
    transcript,
    turn_starts,
)
from hare_code.agent.events import HistoryCleared, HistoryCompacted, RecordingSink
from hare_code.agent.llm import LLMReply, ScriptedLLM, Usage
from hare_code.agent.messages import (
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    assistant,
    user,
    validate_history,
)
from hare_code.agent.tools import ToolSpec

BIG = "x" * (CLEAR_MIN_CHARS + 100)
SEEN = [assistant("seen"), user("next")]  # the model has seen the results before these


def read(n: int) -> ToolUseBlock:
    return ToolUseBlock(id=f"t{n}", name="read_file", input={"path": f"f{n}.py"})


def result(n: int, content: str = BIG, *, is_error: bool = False) -> ToolResultBlock:
    return ToolResultBlock(tool_use_id=f"t{n}", content=content, is_error=is_error)


def reads(count: int, content: str = BIG) -> list[Message]:
    """One turn that reads `count` files one after another, ending on the last result."""
    history = [user("go")]
    for n in range(1, count + 1):
        history += [assistant(read(n)), user(result(n, content))]
    return history


def turns(*texts: str) -> list[Message]:
    """Finished turns with no tools, then the running turn's text: user, assistant, ..., user."""
    history: list[Message] = []
    for text in texts[:-1]:
        history += [user(text), assistant(f"answer to {text}")]
    return [*history, user(texts[-1])]


# ---- Budget


def test_budget_thresholds() -> None:
    budget = Budget(context_tokens=128_000, reply_tokens=4096)
    assert budget.usable == 123_904
    assert budget.clear_at == 74_342  # 60%
    assert budget.compact_at == 99_123  # 80%
    assert budget.transcript_chars == 61_952 * CHARS_PER_TOKEN


@pytest.mark.parametrize(("context", "reply"), [(4096, 4096), (1000, 4096), (8000, -1)])
def test_budget_needs_room_beyond_the_reply(context: int, reply: int) -> None:
    with pytest.raises(ValueError, match="context_tokens"):
        Budget(context_tokens=context, reply_tokens=reply)


# ---- estimate


def test_message_chars_counts_what_the_model_reads() -> None:
    call = ToolUseBlock(id="t1", name="bash", input={"command": "ls"})
    assert message_chars(assistant("abc", call)) == 3 + len("bash") + len('{"command": "ls"}')
    assert message_chars(user(result(1, "12345"), "hi")) == 7


def test_message_chars_counts_chinese_as_characters() -> None:
    call = ToolUseBlock(id="t1", name="x", input={"q": "中文"})
    assert message_chars(assistant(call)) == 1 + len('{"q": "中文"}')


def test_without_a_measured_call_the_whole_history_is_counted() -> None:
    history = [user("a" * 10), assistant("b" * 5), user("c")]
    assert estimate(history, None) == 8  # 16 characters, 2 a token
    assert estimate(history, None, base_chars=4) == 10
    assert estimate([user("abc")], None) == 2  # rounded up


def test_after_a_measured_call_only_what_came_since_is_counted() -> None:
    history = [user("a" * 1000), assistant("b" * 1000)]
    last = LastCall(tokens=700, length=len(history))
    history.append(user(result(1, "c" * 40)))
    assert estimate(history, last) == 700 + 20
    assert estimate(history, last, base_chars=10_000) == 720  # the measured call had it


def test_a_last_call_longer_than_the_history_is_ignored() -> None:
    history = [user("a" * 10)]
    assert estimate(history, LastCall(tokens=9999, length=5)) == 5


# ---- tier 1: clearing old tool results


def test_the_newest_results_are_kept() -> None:
    history = reads(8)
    cleared, ids, saved = clear_old_results(history, keep=6)
    assert ids == ("t1", "t2")
    assert cleared[2].tool_results[0].content == (
        f"[cleared to save context: read_file path=f1.py returned {len(BIG)} characters. "
        "Call it again if you need it.]"
    )
    assert [m.tool_results for m in cleared[6:]] == [m.tool_results for m in history[6:]]
    note = cleared[2].tool_results[0].content
    assert saved == 2 * (len(BIG) - len(note))
    validate_history(cleared)


def test_only_the_results_change() -> None:
    history = reads(3)
    cleared, _, _ = clear_old_results(history, keep=0)
    assert [m.tool_uses for m in cleared] == [m.tool_uses for m in history]
    assert [m.text for m in cleared] == [m.text for m in history]
    assert history == reads(3)  # the input is left as it was


def test_short_results_are_not_worth_clearing() -> None:
    history = reads(3, content="y" * CLEAR_MIN_CHARS)
    assert clear_old_results(history, keep=0) == (history, (), 0)


def test_an_error_stays_an_error() -> None:
    history = [user("go"), assistant(read(1)), user(result(1, is_error=True)), *SEEN]
    cleared, ids, _ = clear_old_results(history, keep=0)
    assert ids == ("t1",)
    assert cleared[2].tool_results[0].is_error


def test_what_is_cleared_is_not_cleared_again() -> None:
    once, _, _ = clear_old_results(reads(4), keep=0)
    assert clear_old_results(once, keep=0) == (once, (), 0)
    assert clear_results(once, ["t1", "t2"]) == (once, 0)


def test_the_recorded_ids_rebuild_the_same_history() -> None:
    # Resume has only the ids from history.cleared.
    history = reads(8)
    cleared, ids, saved = clear_old_results(history, keep=6)
    assert clear_results(history, ids) == (cleared, saved)


def test_an_unknown_id_is_passed_over() -> None:
    history = reads(2)
    assert clear_results(history, ["nope"]) == (history, 0)


def test_results_in_one_message_are_cleared_one_by_one() -> None:
    calls = [read(1), read(2)]
    history = [user("go"), assistant(*calls), user(result(1), result(2, "short")), *SEEN]
    cleared, ids, _ = clear_old_results(history, keep=0)
    assert ids == ("t1",)
    assert cleared[2].tool_results[0].content.startswith("[cleared to save context: read_file")
    assert cleared[2].tool_results[1].content == "short"


def test_results_the_model_has_not_seen_are_never_cleared() -> None:
    calls = [read(1), read(2), read(3)]
    history = [user("go"), assistant(*calls), user(result(1), result(2), result(3))]
    assert clear_old_results(history, keep=0) == (history, (), 0)
    history += [assistant("seen"), user("next")]
    _, ids, _ = clear_old_results(history, keep=0)
    assert ids == ("t1", "t2", "t3")


def test_keep_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match="keep"):
        clear_old_results(reads(1), keep=-1)


def test_describe_call_cuts_to_one_line() -> None:
    assert describe_call(read(1)) == "read_file path=f1.py"
    assert describe_call(ToolUseBlock(id="t", name="x", input={"n": 3, "on": True})) == (
        "x n=3 on=true"
    )
    assert describe_call(ToolUseBlock(id="t", name="bash", input={"command": "a\nb"})) == (
        "bash command=a..."
    )
    long = describe_call(ToolUseBlock(id="t", name="bash", input={"command": "z" * 500}))
    assert len(long) == 203
    assert long.endswith("...")
    assert describe_call(None) == "a tool call"


# ---- tier 2: where to cut


def test_cut_point_keeps_the_last_turns() -> None:
    history = turns("one", "two", "three", "four")
    assert turn_starts(history) == [0, 2, 4, 6]
    assert cut_point(history, keep_turns=2) == 4
    assert cut_point(history, keep_turns=1) == 6


def test_nothing_to_cut_without_a_finished_turn_before_the_kept_ones() -> None:
    assert cut_point(turns("one", "two"), keep_turns=2) is None
    assert cut_point(reads(5), keep_turns=1) is None  # one big turn


def test_cut_point_is_never_inside_a_turn() -> None:
    history = [*reads(3)[:-1], user(result(3), "next"), assistant("done"), user("last")]
    starts = turn_starts(history)
    assert starts == [0, 6, 8]
    assert cut_point(history, keep_turns=2) == 6


def test_the_running_turn_is_always_kept() -> None:
    with pytest.raises(ValueError, match="keep_turns"):
        cut_point(turns("one", "two"), keep_turns=0)


# ---- tier 2: putting the summary in


def test_the_summary_joins_the_first_kept_message() -> None:
    history = turns("one", "two", "three")
    kept_from = cut_point(history, keep_turns=2)
    assert kept_from == 2
    new = compacted(history, "## Goal\nsay hi", kept_from)
    assert new == [
        user(TextBlock(text=f"{SUMMARY_MARK}\n\n## Goal\nsay hi"), "two"),
        assistant("answer to two"),
        user("three"),
    ]
    validate_history(new)


def test_results_answering_a_summarized_call_go() -> None:
    # Turn one failed after a tool ran; turn two's text joined that result's message.
    history = [
        user("one"),
        assistant(read(1)),
        user(result(1), "two"),
        assistant("answer"),
        user("three"),
    ]
    new = compacted(history, "summary", cut_point(history, keep_turns=2) or 0)
    assert new[0] == user(TextBlock(text=f"{SUMMARY_MARK}\n\nsummary"), "two")
    validate_history(new)


def test_compacted_needs_the_start_of_a_later_turn() -> None:
    history = reads(2)
    with pytest.raises(ValueError, match="kept_from"):
        compacted(history, "s", 2)  # a message of tool results
    with pytest.raises(ValueError, match="kept_from"):
        compacted(turns("one", "two"), "s", 0)


def test_a_second_compaction_builds_on_the_first() -> None:
    history = compacted(turns("one", "two", "three"), "FIRST", 2)
    history += [assistant("answer to three"), user("four")]
    kept_from = cut_point(history, keep_turns=1)
    assert kept_from == 4
    text = transcript(history[:kept_from], max_chars=10_000)
    assert text == (
        "Summary so far:\nFIRST\n\n"
        "User: two\n\nAssistant: answer to two\n\nUser: three\n\nAssistant: answer to three"
    )
    again = compacted(history, "SECOND", kept_from)
    assert again == [user(TextBlock(text=f"{SUMMARY_MARK}\n\nSECOND"), "four")]


# ---- the transcript the summary is written from


def test_transcript_shows_each_kind_of_block() -> None:
    history = [
        user("read it"),
        assistant("Reading", read(1)),
        user(result(1, "a\nb")),
        assistant(ToolUseBlock(id="t2", name="bash", input={"command": "false"})),
        user(ToolResultBlock(tool_use_id="t2", content="exit 1", is_error=True)),
        assistant("done"),
    ]
    assert transcript(history, max_chars=10_000) == (
        "User: read it\n\n"
        "Assistant: Reading\nAssistant called: read_file path=f1.py\n\n"
        "Tool result (read_file path=f1.py):\na\nb\n\n"
        "Assistant called: bash command=false\n\n"
        "Tool error (bash command=false):\nexit 1\n\n"
        "Assistant: done"
    )


def test_long_results_are_cut_in_the_transcript() -> None:
    content = "r" * (RESULT_TRANSCRIPT_CHARS + 50)
    text = transcript([user("go"), assistant(read(1)), user(result(1, content))], max_chars=10**6)
    assert text.endswith("r" * RESULT_TRANSCRIPT_CHARS + "\n[... 50 more characters]")


def test_cleared_results_read_as_their_note() -> None:
    history, _, _ = clear_old_results([*reads(1), *SEEN], keep=0)
    assert "[cleared to save context: read_file path=f1.py" in transcript(history, max_chars=10**6)


def test_the_oldest_go_first_when_it_is_too_long() -> None:
    history = turns("a" * 100, "b" * 100, "c" * 100)
    full = transcript(history, max_chars=10**6)
    text = transcript(history, max_chars=len(full) - 1)
    assert text.startswith(f"{OMITTED}\n\nAssistant: answer to {'a' * 100}")
    assert len(text) <= len(full) - 1
    assert text.endswith("c" * 100)


def test_the_earlier_summary_and_the_focus_stay_when_it_is_cut() -> None:
    history = compacted(turns("one", "two", "x" * 300), "FIRST", 2)
    text = transcript(history, max_chars=200, focus="the test names")
    assert text.startswith(f"Summary so far:\nFIRST\n\n{OMITTED}\n\n")
    assert text.endswith("\n\nKeep in particular: the test names")
    assert "x" * 300 not in text


def test_a_transcript_that_fits_says_nothing_is_left_out() -> None:
    text = transcript(turns("one", "two"), max_chars=10**6, focus="names")
    assert OMITTED not in text
    assert text == "User: one\n\nAssistant: answer to one\n\nUser: two\n\nKeep in particular: names"


# ---- Compactor: what the loop calls

NO_LLM = ScriptedLLM([])  # fails if called, and the failure would show in the events
# reads(8) is about 2505 tokens: over clear_at (2100), and under compact_at (2800) once
# t1 and t2 are cleared.
CLEAR_ONLY = Budget(context_tokens=3600, reply_tokens=100)
TIGHT = Budget(context_tokens=200, reply_tokens=100)  # clear_at 60 tokens, compact_at 80


def test_base_chars_are_the_system_prompt_and_the_tool_specs() -> None:
    spec = ToolSpec(name="x", description="d", input_schema={"type": "object"})
    assert base_chars("abc", [spec]) == 3 + len(json.dumps(spec.model_dump()))


async def test_below_clear_at_nothing_changes() -> None:
    compactor = Compactor(Budget(context_tokens=128_000, reply_tokens=4096))
    history, sink = reads(8), RecordingSink()
    assert await compactor.before_call(history, turn=1, llm=NO_LLM, events=sink) == []
    assert history == reads(8)
    assert sink.events == []


async def test_over_it_old_results_are_cleared_in_place() -> None:
    history, sink = reads(8), RecordingSink()
    same = history
    await Compactor(CLEAR_ONLY).before_call(history, turn=3, llm=NO_LLM, events=sink)
    expected, ids, saved = clear_old_results(reads(8), KEEP_RESULTS)
    assert history is same
    assert history == expected
    assert sink.events == [HistoryCleared(turn=3, call_ids=ids, chars_saved=saved)]


async def test_nothing_old_enough_to_clear_says_nothing() -> None:
    budget = Budget(context_tokens=3000, reply_tokens=100)  # clear_at 1740, compact_at 2320
    history, sink = reads(KEEP_RESULTS), RecordingSink()  # about 1879 tokens
    await Compactor(budget).before_call(history, turn=1, llm=NO_LLM, events=sink)
    assert history == reads(KEEP_RESULTS)
    assert sink.events == []


async def test_after_a_call_the_providers_count_decides() -> None:
    compactor = Compactor(CLEAR_ONLY)
    history, sink = reads(8), RecordingSink()
    compactor.replied(history, Usage(input_tokens=1990, output_tokens=10))
    await compactor.before_call(history, turn=1, llm=NO_LLM, events=sink)
    assert sink.events == []  # 2000 tokens, however many characters
    history += [assistant(read(9)), user(result(9))]  # about 313 tokens more
    await compactor.before_call(history, turn=1, llm=NO_LLM, events=sink)
    # By characters, what is left after clearing (about 2250 tokens of characters, plus)
    # would not matter here; the provider's count less what was cleared is about 1940.
    assert [e.call_ids for e in sink.events] == [("t1", "t2", "t3")]  # type: ignore[union-attr]


async def test_what_clearing_saved_comes_off_the_providers_count() -> None:
    # English-like text the provider counts at 4 characters a token, not 2. Recounted by
    # characters after clearing, it would look over compact_at and a summary be tried.
    history = [*turns("one", "two")[:-1], *reads(9, content="e" * 2000)]
    budget = Budget(context_tokens=7100, reply_tokens=100)  # clear_at 4200, compact_at 5600
    compactor, sink = Compactor(budget), RecordingSink()
    compactor.replied(history, Usage(input_tokens=5000, output_tokens=0))
    await compactor.before_call(history, turn=2, llm=NO_LLM, events=sink)
    assert estimate(history, None) >= budget.compact_at
    # t1-t3 saved about 5700 characters: at 4 a token, about 1420 off 5000.
    assert [type(e).__name__ for e in sink.events] == ["HistoryCleared"]


async def test_a_call_that_counted_nothing_leaves_the_characters_to_decide() -> None:
    compactor = Compactor(CLEAR_ONLY)
    history, sink = reads(8), RecordingSink()
    compactor.replied(history, None)
    await compactor.before_call(history, turn=1, llm=NO_LLM, events=sink)
    assert len(sink.events) == 1


async def test_before_any_call_the_system_prompt_and_tools_count_too() -> None:
    budget = Budget(context_tokens=10_000, reply_tokens=100)  # clear_at: 5940 tokens
    history = reads(7, content="y" * (CLEAR_MIN_CHARS + 1))
    assert estimate(history, None) < budget.clear_at
    quiet, loud = RecordingSink(), RecordingSink()
    await Compactor(budget).before_call(list(history), turn=1, llm=NO_LLM, events=quiet)
    await Compactor(budget).before_call(history, turn=1, llm=NO_LLM, events=loud, base_chars=10_000)
    assert quiet.events == []
    assert [e.call_ids for e in loud.events if isinstance(e, HistoryCleared)] == [("t1",)]


# ---- Compactor: summarizing

STEP = Usage(input_tokens=500, output_tokens=40)
LONG = "a" * 300  # 150 tokens: over TIGHT's compact_at by itself


def three_turns() -> list[Message]:
    return turns(LONG, "b", "c")


async def test_a_summary_replaces_the_earlier_turns() -> None:
    history, sink = three_turns(), RecordingSink()
    llm = ScriptedLLM([assistant("## Goal\nsay hi")], usage=STEP)
    spent = await Compactor(TIGHT).before_call(history, turn=3, llm=llm, events=sink)

    assert history == compacted(three_turns(), "## Goal\nsay hi", 2)
    assert spent == [STEP]
    [call] = llm.calls
    assert call.system == SUMMARY_PROMPT
    assert call.tools == ()
    assert call.messages == (user(transcript(three_turns()[:2], max_chars=TIGHT.transcript_chars)),)
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert (event.summary, event.error, event.kept_from, event.turns_summarized) == (
        "## Goal\nsay hi",
        None,
        2,
        1,
    )
    assert event.tokens_before == estimate(three_turns(), None)
    assert event.tokens_after == estimate(history, None)
    assert event.usage == STEP


async def test_with_only_two_turns_the_running_one_alone_is_kept() -> None:
    history, sink = turns(LONG, "b"), RecordingSink()
    await Compactor(TIGHT).before_call(
        history, turn=2, llm=ScriptedLLM([assistant("S")]), events=sink
    )
    assert history == compacted(turns(LONG, "b"), "S", 2)


async def test_alone_in_its_turn_the_results_are_cleared_harder_instead() -> None:
    history, sink = reads(8), RecordingSink()
    assert await Compactor(TIGHT).before_call(history, turn=1, llm=NO_LLM, events=sink) == []
    assert [e.call_ids for e in sink.events] == [  # type: ignore[union-attr]
        ("t1", "t2"),
        ("t3", "t4", "t5", "t6"),
    ]


async def test_a_failed_summary_leaves_the_history_as_it_was() -> None:
    history, sink = three_turns(), RecordingSink()
    spent = await Compactor(TIGHT).before_call(history, turn=3, llm=NO_LLM, events=sink)
    assert history == three_turns()
    assert spent == []
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert event.summary is None
    assert event.error is not None and event.error.startswith("ScriptExhaustedError: ")
    assert (event.tokens_after, event.usage) == (None, None)


async def test_an_empty_summary_is_a_failure_but_still_cost_something() -> None:
    history, sink = three_turns(), RecordingSink()
    llm = ScriptedLLM([assistant("  \n")], usage=STEP)
    spent = await Compactor(TIGHT).before_call(history, turn=3, llm=llm, events=sink)
    assert history == three_turns()
    assert spent == [STEP]
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert (event.error, event.usage) == ("the LLM wrote no summary", STEP)


async def test_after_two_failures_in_a_row_it_stops_trying() -> None:
    compactor, llm = Compactor(TIGHT), ScriptedLLM([])
    for _ in range(4):
        await compactor.before_call(three_turns(), turn=3, llm=llm, events=RecordingSink())
    assert len(llm.calls) == 2


async def test_a_success_starts_the_count_again() -> None:
    compactor = Compactor(TIGHT)
    script = [assistant(" "), assistant("S"), assistant(" "), assistant(" "), assistant("S")]
    llm = ScriptedLLM(script)
    for _ in range(5):
        await compactor.before_call(three_turns(), turn=3, llm=llm, events=RecordingSink())
    assert len(llm.calls) == 4  # fail, succeed, fail, fail, then no more


async def test_a_cancel_while_summarizing_leaves_the_history_as_it_was() -> None:
    asked = asyncio.Event()

    class Hangs:
        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            asked.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    history, sink = three_turns(), RecordingSink()
    task = asyncio.create_task(
        Compactor(TIGHT).before_call(history, turn=3, llm=Hangs(), events=sink)
    )
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert history == three_turns()
    assert sink.events == []


# ---- compact: asked for, between turns ----

ROOMY = Budget(context_tokens=128_000, reply_tokens=100)  # far from any threshold


def finished(*texts: str) -> list[Message]:
    """Finished turns with no tools: the history between turns."""
    history = turns(*texts)
    return [*history, assistant(f"answer to {texts[-1]}")]


async def test_compact_summarizes_every_turn_but_the_last_whatever_the_estimate() -> None:
    history, sink = finished(LONG, LONG, "c"), RecordingSink()
    llm = ScriptedLLM([assistant("S")], usage=STEP)

    await Compactor(ROOMY).compact(history, llm=llm, events=sink, focus="the API")

    assert history == compacted(finished(LONG, LONG, "c"), "S", 4)
    [call] = llm.calls
    assert call.messages == (
        user(
            transcript(
                finished(LONG, LONG, "c")[:4], max_chars=ROOMY.transcript_chars, focus="the API"
            )
        ),
    )
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert (event.turn, event.summary, event.kept_from, event.turns_summarized, event.focus) == (
        None,
        "S",
        4,
        2,
        "the API",
    )
    assert event.usage == STEP


async def test_compact_clears_old_tool_results_first() -> None:
    history = [*reads(KEEP_RESULTS + 1), assistant("done"), user("next"), assistant("ok")]
    sink = RecordingSink()

    await Compactor(ROOMY).compact(history, llm=ScriptedLLM([assistant("S")]), events=sink)

    cleared, summarized = sink.events
    assert isinstance(cleared, HistoryCleared)
    assert (cleared.turn, cleared.call_ids) == (None, ("t1",))
    assert isinstance(summarized, HistoryCompacted)
    assert summarized.turn is None


@pytest.mark.parametrize(
    "history", [[], finished("a"), turns("a")], ids=["empty", "one", "running"]
)
async def test_compact_with_no_earlier_turn_is_refused(history: list[Message]) -> None:
    sink = RecordingSink()
    compactor = Compactor(ROOMY)

    with pytest.raises(CompactionError, match="nothing to compact yet"):
        compactor.turns_to_summarize(history)
    with pytest.raises(CompactionError):
        await compactor.compact(history, llm=NO_LLM, events=sink)
    assert sink.events == []


def test_turns_to_summarize_counts_all_but_the_last() -> None:
    assert Compactor(ROOMY).turns_to_summarize(finished("a", "b", "c")) == 2


async def test_a_failed_compact_says_so_and_leaves_the_history() -> None:
    history, sink = finished("a", "b"), RecordingSink()

    await Compactor(ROOMY).compact(history, llm=ScriptedLLM([assistant("  ")]), events=sink)

    assert history == finished("a", "b")
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert (event.turn, event.summary, event.error) == (None, None, "the LLM wrote no summary")


async def test_a_cancelled_compact_says_so() -> None:
    """In a turn, turn.cancelled says it; between turns, nothing else would."""
    asked = asyncio.Event()

    class Hangs:
        async def complete(
            self, *, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
        ) -> LLMReply:
            asked.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    history, sink = finished("a", "b"), RecordingSink()
    task = asyncio.create_task(Compactor(ROOMY).compact(history, llm=Hangs(), events=sink))
    await asked.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert history == finished("a", "b")
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert (event.turn, event.summary, event.error, event.usage) == (None, None, CANCELLED, None)


async def test_a_compact_that_works_lets_automatic_summaries_run_again() -> None:
    compactor, sink = Compactor(TIGHT), RecordingSink()
    for _ in range(2):  # two failures in a row stop them
        await compactor.before_call(
            three_turns(), turn=3, llm=ScriptedLLM([assistant("")]), events=sink
        )
    assert await compactor.before_call(three_turns(), turn=3, llm=NO_LLM, events=sink) == []

    await compactor.compact(finished(LONG, "b"), llm=ScriptedLLM([assistant("S")]), events=sink)

    history = three_turns()
    await compactor.before_call(history, turn=3, llm=ScriptedLLM([assistant("S2")]), events=sink)
    assert history == compacted(three_turns(), "S2", 2)


# ---- summaries that would not make room

# The turn before the kept ones is 210 characters; the mark and this summary come to 250.
NOT_SMALLER = "s" * 100


def one_short_turn() -> list[Message]:
    return turns("x" * 100, "b", "c")  # about 112 tokens: past TIGHT's compact_at


async def test_a_summary_no_smaller_is_not_used_and_the_automatic_ones_stop() -> None:
    history, sink = one_short_turn(), RecordingSink()
    compactor = Compactor(TIGHT)
    llm = ScriptedLLM([assistant(NOT_SMALLER)], usage=STEP)

    spent = await compactor.before_call(history, turn=3, llm=llm, events=sink)

    assert history == one_short_turn()
    assert spent == [STEP]  # it was asked for, so it cost something
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    before = estimate(one_short_turn(), None)
    after = estimate(compacted(one_short_turn(), NOT_SMALLER, 2), None)
    assert after >= before
    assert event.error == (
        f"the summary came out no smaller (~{before} -> ~{after} tokens)"
        "; no more automatic summaries"
    )
    # One is enough: the next would come out no smaller either.
    assert await compactor.before_call(one_short_turn(), turn=4, llm=NO_LLM, events=sink) == []
    assert len(sink.events) == 1


async def test_no_smaller_is_judged_by_characters_on_both_sides() -> None:
    """The provider counts English at about 4 characters a token, the estimate at 2: a
    measured `before` against an estimated `after` would call a summary that halved the
    characters no smaller."""
    history, sink = three_turns(), RecordingSink()
    compactor = Compactor(TIGHT)
    compactor.replied(history[:-1], Usage(input_tokens=60, output_tokens=25))  # 85: past 80

    await compactor.before_call(
        history, turn=3, llm=ScriptedLLM([assistant("## Goal\nsay hi")]), events=sink
    )

    assert history == compacted(three_turns(), "## Goal\nsay hi", 2)
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert event.tokens_before == 86  # the 85 counted, and c since
    assert event.tokens_after is not None and event.tokens_after > 86  # yet it made room


async def test_a_compact_no_smaller_is_not_used_but_automatic_ones_go_on() -> None:
    compactor, sink = Compactor(TIGHT), RecordingSink()
    history = finished("a", "b")

    await compactor.compact(history, llm=ScriptedLLM([assistant("S")]), events=sink)

    assert history == finished("a", "b")
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    assert event.error is not None
    assert event.error.startswith("the summary came out no smaller (~")
    assert "automatic" not in event.error
    history = three_turns()
    await compactor.before_call(history, turn=3, llm=ScriptedLLM([assistant("S2")]), events=sink)
    assert history == compacted(three_turns(), "S2", 2)


def test_summarized_share_is_of_everything_each_call_sends() -> None:
    # aaaa and its answer: 18 characters; b, its answer and c: 13; with 69 of base, 100.
    assert summarized_share(turns("aaaa", "b", "c"), 2, base_chars=69) == (18, 69)
    assert summarized_share([], 0, base_chars=0) == (0, 0)


async def test_too_little_to_summarize_is_skipped_and_said_once() -> None:
    """The context is mostly the system prompt and the tool specs: a summary of the turns
    could not make room, so none is asked for. Said once, not before every call."""
    compactor, sink = Compactor(TIGHT), RecordingSink()
    for turn in (3, 4):
        history = turns("a", "b", "c")
        spent = await compactor.before_call(
            history, turn=turn, llm=NO_LLM, events=sink, base_chars=1000
        )
        assert (spent, history) == ([], turns("a", "b", "c"))

    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    share, base_share = summarized_share(turns("a", "b", "c"), 2, base_chars=1000)
    assert share < MIN_SUMMARIZED_PERCENT
    assert (event.turn, event.summary, event.kept_from, event.turns_summarized) == (3, None, 2, 1)
    assert event.error == (
        f"{SKIPPED}the earlier turns are {share}% of each call, too little to summarize; "
        f"the system prompt and tool specs are {base_share}%: "
        "is the context (200 tokens) the model's?"
    )


async def test_a_skip_asks_about_the_context_only_when_the_base_alone_fills_it() -> None:
    sink = RecordingSink()
    # The kept turn, not the base, fills it: a long running turn after a short one.
    history = turns("a", "c" * 400)
    await Compactor(TIGHT).before_call(history, turn=2, llm=NO_LLM, events=sink)
    [event] = sink.events
    assert isinstance(event, HistoryCompacted)
    share, base_share = summarized_share(turns("a", "c" * 400), 2, base_chars=0)
    assert event.error == (
        f"{SKIPPED}the earlier turns are {share}% of each call, too little to summarize; "
        f"the system prompt and tool specs are {base_share}%"
    )
