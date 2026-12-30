"""The LangChain agent: how it is built, run and stored."""

import asyncio
from dataclasses import replace
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, GraphOutput
from sqlalchemy import Engine

from expense_bot.agent.middleware import ModelFailure, build_middleware, is_cancelled
from expense_bot.agent.tools import ChatContext, build_tools
from expense_bot.config import Settings, Texts

type Agent = CompiledStateGraph[Any, ChatContext, Any, Any]
Outcome = Literal["saved", "cancelled", "failed"]


def build_model(settings: Settings) -> BaseChatModel:
    """Create the chat model named in the settings."""
    model = settings.model
    # The package of OpenRouter counts in milliseconds, the others in seconds.
    unit = 1000 if model.name.startswith("openrouter:") else 1
    options: dict[str, Any] = {
        "timeout": model.timeout_seconds * unit,
        "temperature": model.temperature,
    }
    if model.api_key:
        options["api_key"] = model.api_key
    if model.base_url:
        options["base_url"] = model.base_url
    return init_chat_model(model.name, **options)


def build_agent(
    engine: Engine,
    settings: Settings,
    texts: Texts,
    model: BaseChatModel,
    saver: BaseCheckpointSaver,
) -> Agent:
    """Build the agent, which has one conversation per chat.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        All settings.
    texts : Texts
        Used by the Excel reports.
    model : BaseChatModel
        The language model.
    saver : BaseCheckpointSaver
        Stores recent messages and open cards, so they survive a restart.

    Returns
    -------
    Agent
        The agent. A write that waits for a decision is one of its interrupts.
    """
    return create_agent(
        model,
        build_tools(engine, settings, texts),
        middleware=build_middleware(engine, settings),
        context_schema=ChatContext,
        checkpointer=saver,
    )


def build_thread(chat_id: int) -> RunnableConfig:
    """Return the config that selects the conversation of a chat."""
    return {"configurable": {"thread_id": str(chat_id)}}


async def run_agent(
    agent: Agent, settings: Settings, ctx: ChatContext, step: dict[str, Any] | Command
) -> GraphOutput:
    """Run the agent until it answers or needs a decision.

    Parameters
    ----------
    agent : Agent
        The agent.
    settings : Settings
        Gives the time limit and the limit of model calls.
    ctx : ChatContext
        The chat, and the person who writes or decides.
    step : dict[str, Any] or Command
        New messages, or decisions on open cards.

    Returns
    -------
    GraphOutput
        The messages of the conversation, and the cards that are open.

    Raises
    ------
    ModelFailure
        If the model fails in a way we expect.
    """
    limits = settings.model
    deadline = asyncio.get_running_loop().time() + limits.timeout_seconds
    try:
        return await agent.ainvoke(
            step,
            build_thread(ctx.chat_id),
            context=replace(ctx, deadline=deadline),
            # After a decision every step is stored at once, so a restart does not save twice.
            durability="sync" if isinstance(step, Command) else "exit",
            version="v2",
        )
    except ModelCallLimitExceededError as error:
        raise ModelFailure("too_long", f"more than {limits.max_calls} calls") from error


def find_outcome(messages: list[AnyMessage], tool_call_id: str) -> Outcome | None:
    """Read the result of a card, if it has one."""
    # From the newest, because some models use the same ids again in later answers.
    for message in reversed(messages):
        if isinstance(message, AIMessage) and tool_call_id in {c["id"] for c in message.tool_calls}:
            return None
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            if message.status == "success":
                return "saved"
            return "cancelled" if is_cancelled(message) else "failed"
    return None


async def compact_storage(agent: Agent, saver: BaseCheckpointSaver, settings: Settings) -> None:
    """Drop old steps from storage, keeping recent messages and open cards."""
    for chat_id in (settings.telegram.group_id, *(p.id for p in settings.people.both)):
        thread = build_thread(chat_id)
        state = await agent.aget_state(thread)
        messages = state.values.get("messages")
        if messages and not state.interrupts:
            await saver.adelete_thread(str(chat_id))
            await agent.aupdate_state(thread, {"messages": messages}, as_node="__start__")
