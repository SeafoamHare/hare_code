"""Agent loop: conversation history, the LLM seam, tools, and one turn of call-LLM-run-tools.

Depends on nothing else in hare_code. Both `hare chat --local` and hare-core drive it from
the outside, so core and cli depend on agent and never the other way round.
"""
