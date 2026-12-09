"""Agent loop: conversation history, the LLM seam, tools, and one turn of call-LLM-run-tools.

Depends on nothing else in hare_code. S1 drives it directly with a fake LLM; S2 has a
hare-core handler call it, so core depends on agent and never the other way round.
"""
