"""The agent, and the conversation that Telegram talks to."""

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command, StateSnapshot
from sqlalchemy import Engine

from expense_bot.config import Settings, Texts
from expense_bot.db import PERSONAL, SHARED
from expense_bot.middleware import CANCELLED, build_middleware
from expense_bot.tools import ChatContext, build_tools

logger = logging.getLogger(__name__)

Outcome = Literal["saved", "cancelled", "failed"]


@dataclass(frozen=True)
class Card:
    """A write that waits for a decision.

    Parameters
    ----------
    id : str
        Identifies the card when a button is tapped.
    tool : str
        Name of the write tool.
    args : dict[str, Any]
        Checked arguments, exactly as they will be saved.
    """

    id: str
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Turn:
    """What to show after a message or a decision."""

    reply: str | None
    cards: list[Card]
    reports: list[Path]


def build_model(settings: Settings) -> BaseChatModel:
    """Create the chat model named in the settings."""
    # OpenRouter's client counts in milliseconds and gives up after 5 seconds by default.
    options: dict[str, Any] = {
        "timeout": settings.limits.model_timeout_seconds * 1000,
        "temperature": settings.model.temperature,
    }
    if settings.model.base_url:
        options["base_url"] = settings.model.base_url
    return init_chat_model(settings.model.name, **options)


class Conversation:
    """One conversation per chat, with cards that survive a restart.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        All settings.
    texts : Texts
        Used by the Excel report and when the model fails.
    model : BaseChatModel
        The language model.
    saver : BaseCheckpointSaver
        Stores recent messages and open cards.
    """

    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        texts: Texts,
        model: BaseChatModel,
        saver: BaseCheckpointSaver,
    ) -> None:
        self._saver = saver
        self._error = texts.error
        self._chats = {
            settings.telegram.group_id: SHARED,
            settings.people.a.id: PERSONAL,
            settings.people.b.id: PERSONAL,
        }
        self._agents: dict[str, Any] = {
            kind: create_agent(
                model,
                build_tools(engine, settings, texts, kind),
                middleware=build_middleware(engine, settings),
                context_schema=ChatContext,
                checkpointer=saver,
            )
            for kind in (SHARED, PERSONAL)
        }

    async def get_open_cards(self, chat_id: int, ctx: ChatContext) -> list[Card]:
        """Return the cards of this chat that nobody has decided yet."""
        return _extract_cards(await self._agents[ctx.kind].aget_state(_build_run_config(chat_id)))

    async def cancel_open_cards(self, chat_id: int, ctx: ChatContext) -> list[Card]:
        """Cancel every open card of this chat, and return them."""
        state = await self._agents[ctx.kind].aget_state(_build_run_config(chat_id))
        cards = {item.id: item.value["tool_call_id"] for item in state.interrupts}
        if not cards:
            return []
        ctx = replace(ctx, cancelled=frozenset(cards.values()))
        await self._run(chat_id, ctx, Command(resume=dict.fromkeys(cards, _REJECT)), "sync")
        return _extract_cards(state)

    async def answer_message(self, chat_id: int, ctx: ChatContext, text: str) -> Turn:
        """Handle a new message. Open cards must be cancelled first.

        Parameters
        ----------
        chat_id : int
            Telegram chat id.
        ctx : ChatContext
            Kind of chat and sender.
        text : str
            The message.

        Returns
        -------
        Turn
            The answer, the new cards, or both.
        """
        content = f"{ctx.person}: {text}" if ctx.kind == SHARED else text
        messages = await self._run(chat_id, ctx, {"messages": [HumanMessage(content)]}, "exit")
        return _build_turn(messages, await self.get_open_cards(chat_id, ctx))

    async def decide_card(
        self, chat_id: int, ctx: ChatContext, card_id: str, approve: bool
    ) -> tuple[Outcome, Turn] | None:
        """Save or cancel one card.

        Parameters
        ----------
        chat_id : int
            Telegram chat id.
        ctx : ChatContext
            Kind of chat, and the person who decides.
        card_id : str
            The card.
        approve : bool
            Whether to save it.

        Returns
        -------
        tuple[Outcome, Turn] or None
            What happened and what to show next, or None when the card is not open here.
        """
        state = await self._agents[ctx.kind].aget_state(_build_run_config(chat_id))
        open_before = {item.id: item.value["tool_call_id"] for item in state.interrupts}
        if card_id not in open_before:
            return None
        call_id = open_before[card_id]
        if not approve:
            ctx = replace(ctx, cancelled=frozenset({call_id}))
        step = Command(resume={card_id: {"type": "approve"} if approve else _REJECT})
        try:
            messages = await self._run(chat_id, ctx, step, "sync")
        except Exception:
            # The card may be decided even if the model failed afterwards.
            state = await self._agents[ctx.kind].aget_state(_build_run_config(chat_id))
            outcome = _find_outcome(state.values["messages"], call_id)
            if outcome is None:
                raise
            logger.exception("The model failed after a decision")
            return outcome, Turn(reply=self._error, cards=[], reports=[])
        new = [c for c in await self.get_open_cards(chat_id, ctx) if c.id not in open_before]
        return _find_outcome(messages, call_id) or "failed", _build_turn(messages, new)

    async def compact_storage(self) -> None:
        """Drop old steps from storage, keeping recent messages and open cards."""
        for chat_id, kind in self._chats.items():
            agent, config = self._agents[kind], _build_run_config(chat_id)
            state = await agent.aget_state(config)
            messages = state.values.get("messages")
            if messages and not state.interrupts:
                await self._saver.adelete_thread(str(chat_id))
                await agent.aupdate_state(config, {"messages": messages}, as_node="__start__")

    async def _run(
        self, chat_id: int, ctx: ChatContext, step: Any, durability: Literal["sync", "exit"]
    ) -> list[AnyMessage]:
        """Run the agent. "sync" stores every step, so a restart cannot repeat a save."""
        result = await self._agents[ctx.kind].ainvoke(
            step, _build_run_config(chat_id), context=ctx, durability=durability
        )
        return result["messages"]


_REJECT = {"type": "reject", "message": CANCELLED}


def _build_run_config(chat_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(chat_id)}}


def _extract_cards(state: StateSnapshot) -> list[Card]:
    return [
        Card(id=item.id, tool=item.value["name"], args=item.value["args"])
        for item in state.interrupts
    ]


def _find_outcome(messages: list[AnyMessage], tool_call_id: str) -> Outcome | None:
    """Read the result of a card, if it has one."""
    for message in messages:
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            if message.status == "success":
                return "saved"
            return "cancelled" if CANCELLED in str(message.content) else "failed"
    return None


def _build_turn(messages: list[AnyMessage], cards: list[Card]) -> Turn:
    """Collect what the messages after the last human one produced."""
    last = messages[-1]
    is_answer = isinstance(last, AIMessage) and not last.tool_calls
    reports: list[Path] = []
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            break
        # Files are deleted once sent, so they are never sent twice.
        if (
            isinstance(message, ToolMessage)
            and message.artifact
            and Path(message.artifact).exists()
        ):
            reports.insert(0, Path(message.artifact))
    return Turn(reply=(last.text or None) if is_answer else None, cards=cards, reports=reports)
