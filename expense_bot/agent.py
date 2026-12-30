"""The agent, and the conversation that Telegram talks to."""

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from langchain.agents import create_agent
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command, StateSnapshot
from sqlalchemy import Engine

from expense_bot.config import Settings, Texts
from expense_bot.db import SHARED
from expense_bot.middleware import (
    CANCELLED,
    INTERRUPTED,
    ModelFailure,
    build_middleware,
    is_cancelled,
)
from expense_bot.tools import ChatContext, build_tools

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
    """What to show after a message or a decision.

    Parameters
    ----------
    reply : str or None
        The answer of the model.
    cards : list[Card]
        New writes to decide.
    reports : list[Path]
        Files to send, and then delete.
    failure : Exception or None
        Why the rest is missing, when the model failed after a decision.
    """

    reply: str | None
    cards: list[Card]
    reports: list[Path]
    failure: Exception | None = None


def build_model(settings: Settings) -> BaseChatModel:
    """Create the chat model named in the settings."""
    # OpenRouter's client counts in milliseconds and gives up after 5 seconds by default.
    options: dict[str, Any] = {
        "timeout": settings.model.timeout_seconds * 1000,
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
        Used by the Excel reports and when the model fails.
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
        self._uncertain: set[str] = set()  # open cards that may already be saved
        self._unanswered: dict[int, str] = {}  # what each chat read when a request failed
        self._limits = settings.model
        self._chat_ids = (
            settings.telegram.group_id,
            settings.people.reference.id,
            settings.people.other.id,
        )
        self._agent: Any = create_agent(
            model,
            build_tools(engine, settings, texts),
            middleware=build_middleware(engine, settings),
            context_schema=ChatContext,
            checkpointer=saver,
        )

    async def get_open_cards(self, ctx: ChatContext) -> list[Card]:
        """Return the cards of this chat that nobody has decided yet."""
        state = await self._get_state(ctx.chat_id)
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
        new: list[AnyMessage] = [HumanMessage(content)]
        if told := self._unanswered.pop(ctx.chat_id, None):
            new.insert(0, AIMessage(told))
        messages = await self._run(ctx, {"messages": new}, "exit")
        turn = _build_turn(messages, await self.get_open_cards(ctx))
        # The model can answer nothing, or make a call too broken to run. Do not stay silent.
        if not (turn.reply or turn.cards or turn.reports):
            self.record_reply(ctx, self._error)
            return replace(turn, reply=self._error)
        return turn

    def record_reply(self, ctx: ChatContext, text: str) -> None:
        """Remember what the person read instead of an answer of the model.

        It goes in the history before their next message. Without it the model would not know why
        their last request failed.

        Parameters
        ----------
        ctx : ChatContext
            The chat.
        text : str
            What the person read.
        """
        self._unanswered[ctx.chat_id] = text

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
        except Exception as error:
            if approve:
                self._uncertain.add(card_id)
            # The card may be decided even if the model failed afterwards.
            state = await self._get_state(ctx.chat_id)
            outcome = _find_outcome(state.values["messages"], card.call_id)
            if outcome is None:
                raise
            return outcome, Turn(reply=None, cards=[], reports=[], failure=error)
        still_open = await self.get_open_cards(ctx)
        # An older failure would come after this result, as if the save had failed.
        if not still_open:
            self._unanswered.pop(ctx.chat_id, None)
        new = [c for c in still_open if c.id not in open_before]
        return _find_outcome(messages, card.call_id) or "failed", _build_turn(messages, new)

    async def compact_storage(self) -> None:
        """Drop old steps from storage, keeping recent messages and open cards."""
        for chat_id in self._chat_ids:
            state = await self._get_state(chat_id)
            messages = state.values.get("messages")
            if messages and not state.interrupts:
                await self._saver.adelete_thread(str(chat_id))
                await self._agent.aupdate_state(
                    _build_run_config(chat_id), {"messages": messages}, as_node="__start__"
                )

    async def _get_state(self, chat_id: int) -> StateSnapshot:
        return await self._agent.aget_state(_build_run_config(chat_id))

    async def _resume(self, ctx: ChatContext, cards: list[Card], approve: bool) -> list[AnyMessage]:
        """Continue after the same decision on each card."""
        if not approve:
            ctx = replace(ctx, cancelled=frozenset(card.call_id for card in cards))
        step = Command(resume={card.id: self._build_decision(card, approve) for card in cards})
        return await self._run(ctx, step, "sync")

    def _build_decision(self, card: Card, approve: bool) -> dict[str, str]:
        """Write a decision for LangChain. The model reads the message of a refusal."""
        if approve:
            return {"type": "approve"}
        # A rejection would tell the model that the person cancelled it.
        if card.id in self._uncertain:
            return {"type": "respond", "message": INTERRUPTED}
        return {"type": "reject", "message": CANCELLED}

    async def _run(
        self, ctx: ChatContext, step: Any, durability: Literal["sync", "exit"]
    ) -> list[AnyMessage]:
        """Run the agent. "sync" stores every step, so a restart cannot repeat a save."""
        deadline = asyncio.get_running_loop().time() + self._limits.timeout_seconds
        try:
            result = await self._agent.ainvoke(
                step,
                _build_run_config(ctx.chat_id),
                context=replace(ctx, deadline=deadline),
                durability=durability,
            )
        except ModelCallLimitExceededError as error:
            raise ModelFailure("too_long", f"more than {self._limits.max_calls} calls") from error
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
    start = max(i for i, message in enumerate(messages) if isinstance(message, HumanMessage))
    files = [
        Path(m.artifact) for m in messages[start:] if isinstance(m, ToolMessage) and m.artifact
    ]
    # Files are deleted once sent, so they are never sent twice.
    reports = [file for file in files if file.exists()]
    return Turn(reply=(last.text or None) if is_answer else None, cards=cards, reports=reports)
