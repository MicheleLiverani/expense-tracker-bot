import inspect
from datetime import date
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from expense_bot.tools import ChatContext

TODAY = date(2026, 12, 26)
GROUP = ChatContext(-100, "shared", "Anna", TODAY)
ANNA = ChatContext(1, "personal", "Anna", TODAY)
BRUNO = ChatContext(2, "personal", "Bruno", TODAY)


class ScriptedModel(BaseChatModel):
    """Answers with the next item of the script.

    An exception is raised, and an async function is awaited to get the answer. Like real
    providers, it refuses a history where a tool call has no result right after it.
    """

    script: list[Any]
    seen: list[Any] = []
    offered: list[Any] = []

    def __init__(self, *script):
        super().__init__(script=list(script), seen=[], offered=[])

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.offered.append({tool.name for tool in tools})
        return self

    def _generate(self, *args, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        check_history(messages)
        self.seen.append(messages)
        answer = self.script.pop(0)
        if inspect.iscoroutinefunction(answer):
            answer = await answer()
        if isinstance(answer, Exception):
            raise answer
        message = AIMessage(answer) if isinstance(answer, str) else answer
        return ChatResult(generations=[ChatGeneration(message=message)])


def check_history(messages):
    """Fail when a tool call is not followed by its result, or the other way round."""
    waiting = set()
    for message in messages:
        if message.type == "tool":
            assert message.tool_call_id in waiting, "tool result without a call"
            waiting.remove(message.tool_call_id)
            continue
        assert not waiting, "tool call without a result"
        if message.type == "ai":
            waiting = {call["id"] for call in message.tool_calls}
    assert not waiting, "tool call without a result"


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
