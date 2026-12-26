"""Middleware around LangChain's own approval step."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, cast

from langchain.agents import AgentState
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    ModelCallLimitMiddleware,
    ModelRequest,
    before_model,
    dynamic_prompt,
    wrap_tool_call,
)
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import RemoveMessage, ToolMessage, trim_messages
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from langgraph.types import Command
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import Settings
from expense_bot.db import Category
from expense_bot.queries import schema
from expense_bot.tools import WRITE_TOOLS, ChatContext, InvalidWrite, check_write

CANCELLED = "Cancelled by the user. Nothing was saved."


@before_model(can_jump_to=["end"])
def stop_after_decision(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
    """End the run once people have decided, because the card already shows the result."""
    results: list[ToolMessage] = []
    for message in reversed(state["messages"]):
        if not isinstance(message, ToolMessage):
            break
        results.append(message)
    cancelled = any(CANCELLED in str(m.content) for m in results)
    all_saved = all(m.name in WRITE_TOOLS and m.status == "success" for m in results)
    return {"jump_to": "end"} if results and (cancelled or all_saved) else None


def build_middleware(engine: Engine, settings: Settings) -> list[AgentMiddleware[Any, Any]]:
    """Build the middleware, in the order it must run.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives limits, people and the prompt files.

    Returns
    -------
    list[AgentMiddleware]
        Validation comes before approval, so nobody sees a card with invalid values.
    """

    @before_model
    def trim(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        kept = trim_messages(
            state["messages"],
            max_tokens=settings.limits.history_messages,
            token_counter=len,
            strategy="last",
            start_on="human",
        )
        if not kept or len(kept) == len(state["messages"]):
            return None
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]}

    @dynamic_prompt
    async def prompt(request: ModelRequest[ChatContext]) -> str:
        return build_prompt(engine, settings, request.runtime.context)

    @wrap_tool_call
    async def validate(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        call, tool = request.tool_call, request.tool
        if tool is None or call["name"] not in WRITE_TOOLS:
            return await handler(request)
        ctx = cast("ChatContext", request.runtime.context)
        try:
            args = check_write(engine, settings, ctx, tool, call["args"])
        except InvalidWrite as error:
            return ToolMessage(
                str(error), name=call["name"], tool_call_id=call["id"], status="error"
            )
        return await handler(request.override(tool_call={**call, "args": args}))

    return [
        stop_after_decision,
        trim,
        prompt,
        ModelCallLimitMiddleware(run_limit=settings.limits.max_model_calls, exit_behavior="error"),
        validate,
        HumanInTheLoopMiddleware(
            {name: {"allowed_decisions": ["approve", "reject"]} for name in WRITE_TOOLS},
            interrupt_mode="per_call",
        ),
    ]


def build_prompt(engine: Engine, settings: Settings, ctx: ChatContext) -> str:
    """Fill in the system prompt for one chat.

    Parameters
    ----------
    engine : Engine
        Gives the current categories.
    settings : Settings
        Gives people, language, currency and the prompt files.
    ctx : ChatContext
        The chat the message comes from.

    Returns
    -------
    str
        The complete system prompt.
    """
    person_a, person_b = settings.people.names
    today = settings.locale.today()
    with Session(engine) as session:
        categories = "\n".join(
            f"- {category.name}: {'; '.join(sub.name for sub in category.subcategories)}"
            for category in session.scalars(select(Category))
        )
    values = {
        "person_a": person_a,
        "person_b": person_b,
        "today": today.isoformat(),
        "yesterday": (today - timedelta(days=1)).isoformat(),
        "language": settings.locale.language,
        "currency": settings.locale.currency,
        "categories": categories,
        "schema": schema(),
        "sender": ctx.person,
    }
    folder = settings.app.config_dir
    chat = (folder / f"chat_{ctx.kind}.md").read_text(encoding="utf-8")
    prompt = (folder / "prompt.md").read_text(encoding="utf-8")
    return prompt.format(**values, chat=chat.format(**values))
