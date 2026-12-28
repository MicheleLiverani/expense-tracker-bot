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
from expense_bot.db import PERSONAL, SHARED, Kind
from expense_bot.middleware import CANCELLED, build_middleware, is_cancelled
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
    call_id : str
        The tool call that proposed the write.
    tool : str
        Name of the write tool.
    args : dict[str, Any]
        Checked arguments, exactly as they will be saved.
    """

    id: str
    call_id: str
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
        self._chats: dict[int, Kind] = {
            settings.telegram.group_id: SHARED,
            settings.people.reference.id: PERSONAL,
            settings.people.other.id: PERSONAL,
        }
        self._agents: dict[Kind, Any] = {
            kind: create_agent(
                model,
                build_tools(engine, settings, texts, kind),
                middleware=build_middleware(engine, settings),
                context_schema=ChatContext,
                checkpointer=saver,
            )
            for kind in (SHARED, PERSONAL)
        }

    async def get_open_cards(self, ctx: ChatContext) -> list[Card]:
        """Return the cards of this chat that nobody has decided yet."""
        state = await self._get_state(ctx.chat_id, ctx.kind)
        return [
            Card(
                id=item.id,
                call_id=item.value["tool_call_id"],
                tool=item.value["name"],
                args=item.value["args"],
            )
            for item in state.interrupts
        ]

    async def cancel_open_cards(self, ctx: ChatContext) -> list[Card]:
        """Cancel every open card of this chat, and return them."""
        cards = await self.get_open_cards(ctx)
        if cards:
            await self._resume(ctx, cards, approve=False)
        return cards

    async def answer_message(self, ctx: ChatContext, text: str) -> Turn:
        """Handle a new message. Open cards must be cancelled first.

        Parameters
        ----------
        ctx : ChatContext
            The chat and the sender.
        text : str
            The message.

        Returns
        -------
        Turn
            The answer, the new cards, or both.
        """
        content = f"{ctx.person}: {text}" if ctx.kind == SHARED else text
        messages = await self._run(ctx, {"messages": [HumanMessage(content)]}, "exit")
        return _build_turn(messages, await self.get_open_cards(ctx))

    async def decide_card(
        self, ctx: ChatContext, card_id: str, approve: bool
    ) -> tuple[Outcome, Turn] | None:
        """Save or cancel one card.

        Parameters
        ----------
        ctx : ChatContext
            The chat, and the person who decides.
        card_id : str
            The card.
        approve : bool
            Whether to save it.

        Returns
        -------
        tuple[Outcome, Turn] or None
            What happened and what to show next, or None when the card is not open here.
        """
        open_before = {card.id: card for card in await self.get_open_cards(ctx)}
        card = open_before.get(card_id)
        if card is None:
            return None
        try:
            messages = await self._resume(ctx, [card], approve)
        except Exception:
            # The card may be decided even if the model failed afterwards.
            state = await self._get_state(ctx.chat_id, ctx.kind)
            outcome = _find_outcome(state.values["messages"], card.call_id)
            if outcome is None:
                raise
            logger.exception("The model failed after a decision")
            return outcome, Turn(reply=self._error, cards=[], reports=[])
        new = [c for c in await self.get_open_cards(ctx) if c.id not in open_before]
        return _find_outcome(messages, card.call_id) or "failed", _build_turn(messages, new)

    async def compact_storage(self) -> None:
        """Drop old steps from storage, keeping recent messages and open cards."""
        for chat_id, kind in self._chats.items():
            state = await self._get_state(chat_id, kind)
            messages = state.values.get("messages")
            if messages and not state.interrupts:
                await self._saver.adelete_thread(str(chat_id))
                await self._agents[kind].aupdate_state(
                    _build_run_config(chat_id), {"messages": messages}, as_node="__start__"
                )

    async def _get_state(self, chat_id: int, kind: Kind) -> StateSnapshot:
        return await self._agents[kind].aget_state(_build_run_config(chat_id))

    async def _resume(self, ctx: ChatContext, cards: list[Card], approve: bool) -> list[AnyMessage]:
        """Continue after the same decision on each card."""
        decision = {"type": "approve"} if approve else {"type": "reject", "message": CANCELLED}
        if not approve:
            ctx = replace(ctx, cancelled=frozenset(card.call_id for card in cards))
        step = Command(resume={card.id: decision for card in cards})
        return await self._run(ctx, step, "sync")

    async def _run(
        self, ctx: ChatContext, step: Any, durability: Literal["sync", "exit"]
    ) -> list[AnyMessage]:
        """Run the agent. "sync" stores every step, so a restart cannot repeat a save."""
        result = await self._agents[ctx.kind].ainvoke(
            step, _build_run_config(ctx.chat_id), context=ctx, durability=durability
        )
        return result["messages"]


def _build_run_config(chat_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(chat_id)}}


def _find_outcome(messages: list[AnyMessage], tool_call_id: str) -> Outcome | None:
    """Read the result of a card, if it has one."""
    for message in messages:
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            if message.status == "success":
                return "saved"
            return "cancelled" if is_cancelled(message) else "failed"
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
