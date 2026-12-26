from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class ScriptedModel(BaseChatModel):
    """Answers with the next item of the script. An exception in the script is raised."""

    script: list[Any]
    seen: list[Any] = []

    def __init__(self, *script):
        super().__init__(script=list(script), seen=[])

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        answer = self.script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        message = AIMessage(answer) if isinstance(answer, str) else answer
        return ChatResult(generations=[ChatGeneration(message=message)])


_ids = iter(range(10**6))


def calls(*items):
    """Build a model answer from (tool name, arguments) pairs."""
    return AIMessage(
        "", tool_calls=[{"name": n, "args": a, "id": f"call-{next(_ids)}"} for n, a in items]
    )


def shared(amount=20, **changes):
    """Build one add_shared_expense call."""
    args = {
        "amount": amount,
        "subcategory": "Supermercato",
        "payer": "Anna",
        "occurred_on": "2026-12-26",
        "description": "Eurospin",
    }
    return "add_shared_expense", args | changes


def query(sql="SELECT 1"):
    """Build one query_expenses call."""
    return "query_expenses", {"sql": sql}
