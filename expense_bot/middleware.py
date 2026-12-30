"""Middleware of the agent: history, prompt, tools of the chat, limits and approval."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, cast

from langchain.agents import AgentState
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    ModelCallLimitMiddleware,
    ModelRequest,
    ModelResponse,
    ToolErrorMiddleware,
    before_agent,
    before_model,
    dynamic_prompt,
    wrap_model_call,
    wrap_tool_call,
)
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import AIMessage, AnyMessage, RemoveMessage, ToolMessage, trim_messages
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from langgraph.types import Command
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import Settings
from expense_bot.db import Category
from expense_bot.queries import describe_schema
from expense_bot.tools import WRITE_TOOLS, ChatContext, InvalidCallError, check_write, is_allowed

CANCELLED = "Cancelled by the user. Nothing was saved."
INTERRUPTED = "Interrupted. Check with query_expenses whether it was saved."

logger = logging.getLogger(__name__)


def is_cancelled(result: ToolMessage) -> bool:
    """Tell whether a tool call ended because a person cancelled it."""
    return CANCELLED in str(result.content)


@before_model(can_jump_to=["end"])
def stop_after_decision(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
    """End the run once people have decided, because the card already shows the result."""
    results: list[ToolMessage] = []
    for message in reversed(state["messages"]):
        if not isinstance(message, ToolMessage):
            break
        results.append(message)
    closed = any(is_cancelled(m) or m.content == INTERRUPTED for m in results)
    all_saved = all(m.name in WRITE_TOOLS and m.status == "success" for m in results)
    return {"jump_to": "end"} if results and (closed or all_saved) else None


@wrap_model_call
async def offer_allowed_tools(
    request: ModelRequest[ChatContext],
    handler: Callable[[ModelRequest[ChatContext]], Awaitable[ModelResponse]],
) -> ModelResponse:
    """Show the model only the tools of this kind of chat."""
    kind = request.runtime.context.kind
    tools = [t for t in request.tools if isinstance(t, dict) or is_allowed(t.name, kind)]
    return await handler(request.override(tools=tools))


def _explain_error(error: Exception, request: ToolCallRequest) -> str:
    """Tell the model what to correct, or only that the tool failed."""
    if isinstance(error, InvalidCallError):
        return str(error)
    logger.error("Tool %s failed", request.tool_call["name"], exc_info=error)
    return "The tool failed because of an internal error. Nothing was saved."


def _add_missing_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Give a result to tool calls that lost theirs, because providers require one."""
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    repaired: list[AnyMessage] = []
    for message in messages:
        repaired.append(message)
        if isinstance(message, AIMessage):
            repaired += [
                ToolMessage(INTERRUPTED, name=c["name"], tool_call_id=c["id"], status="error")
                for c in message.tool_calls
                if c["id"] not in answered
            ]
    return repaired


def build_middleware(engine: Engine, settings: Settings) -> list[AgentMiddleware[Any, Any]]:
    """Build the middleware, in the order it must run.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives model limits, people and the prompt files.

    Returns
    -------
    list[AgentMiddleware]
        Validation comes before approval, so nobody sees a card with invalid values.
    """

    # Once per message, not before every model call, so a long turn is never cut.
    @before_agent
    def trim(state: AgentState, runtime: Runtime) -> dict[str, Any]:
        kept = trim_messages(
            _add_missing_results(state["messages"]),
            max_tokens=settings.model.history_messages,
            token_counter=len,
            strategy="last",
            start_on="human",
        )
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]}

    @dynamic_prompt
    async def fill_prompt(request: ModelRequest[ChatContext]) -> str:
        return build_prompt(engine, settings, request.runtime.context)

    @wrap_model_call
    async def limit_time(
        request: ModelRequest[ChatContext],
        handler: Callable[[ModelRequest[ChatContext]], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        async with asyncio.timeout(settings.model.timeout_seconds):
            return await handler(request)

    @wrap_tool_call
    async def validate(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        call, tool = request.tool_call, request.tool
        ctx = cast("ChatContext", request.runtime.context)
        # The model can still call a tool it was not offered.
        if tool is None or not is_allowed(call["name"], ctx.kind):
            raise InvalidCallError("This tool does not exist in this chat.")
        # A cancelled write needs no check, and must be cancelled even if it is not valid now.
        if call["name"] not in WRITE_TOOLS or call["id"] in ctx.cancelled:
            return await handler(request)
        args = check_write(engine, settings, tool, call["args"])
        return await handler(request.override(tool_call={**call, "args": args}))

    return [
        stop_after_decision,
        trim,
        fill_prompt,
        offer_allowed_tools,
        ModelCallLimitMiddleware(run_limit=settings.model.max_calls, exit_behavior="error"),
        limit_time,
        ToolErrorMiddleware(_explain_error),
        validate,
        HumanInTheLoopMiddleware(
            {name: {"allowed_decisions": ["approve", "reject", "respond"]} for name in WRITE_TOOLS},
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
    reference, other = settings.people.names
    with Session(engine) as session:
        categories = "\n".join(
            f"- {category.name}: {'; '.join(sub.name for sub in category.subcategories)}"
            for category in session.scalars(select(Category))
        )
    values = {
        "reference_person": reference,
        "other_person": other,
        "today": ctx.today.isoformat(),
        "yesterday": (ctx.today - timedelta(days=1)).isoformat(),
        "language": settings.locale.language,
        "currency": settings.locale.currency,
        "categories": categories,
        "schema": describe_schema(),
        "sender": ctx.person,
    }
    folder = settings.app.config_dir
    chat = (folder / f"chat_{ctx.kind}.md").read_text(encoding="utf-8")
    prompt = (folder / "prompt.md").read_text(encoding="utf-8")
    return prompt.format(**values, chat=chat.format(**values))
