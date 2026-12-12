"""What a session is built from, decided by Config: the LLM by name, and the system prompt.

`hare chat --local` and hare-core build sessions the same way, so this is shared by both
(hare_code.agent itself never reads Config).
"""

from typing import Literal

from hare_code.agent.echo_llm import EchoLLM
from hare_code.agent.llm import LLM
from hare_code.agent.openai_chat import HttpObserver, OpenAIChatLLM
from hare_code.config import Config

SYSTEM_PROMPT = (
    "You are hare, a coding agent. Use the tools to look at the workspace before you answer."
)

type LLMChoice = Literal["echo", "nim"]


def make_llm(
    choice: LLMChoice, model: str | None, config: Config, observe: HttpObserver | None = None
) -> tuple[LLM | None, str]:
    """The LLM `choice` names, and a name to show for it; None when its API key is missing.

    model: for nim, the model to use; None means config.nim_model. echo ignores it.
    observe: hears nim's HTTP attempts (OpenAIChatLLM); echo makes none.
    """
    if choice == "echo":
        return EchoLLM(), "fake LLM"
    model = model or config.nim_model
    if config.nim_api_key is None:
        return None, model
    llm = OpenAIChatLLM(
        api_key=config.nim_api_key.get_secret_value(),
        model=model,
        base_url=config.nim_base_url,
        observe=observe,
    )
    return llm, f"NIM {model}"
