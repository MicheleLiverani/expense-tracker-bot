import asyncio
import inspect
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from telegram.error import TimedOut

from expense_bot.agent.tools import ChatContext

TODAY = date(2026, 12, 26)
NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)
GROUP = ChatContext(-100, "shared", "Anna", TODAY)
ANNA = ChatContext(1, "personal", "Anna", TODAY)
BRUNO = ChatContext(2, "personal", "Bruno", TODAY)
CONTEXT = SimpleNamespace(application=SimpleNamespace(create_task=asyncio.create_task))
PERSONAL_ARGS = {
    "amount": 20,
    "subcategory": "Hobby",
    "occurred_on": "2026-12-26",
    "description": "Libreria",
}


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
            # Providers get the malformed calls too.
            waiting = {call["id"] for call in message.tool_calls + message.invalid_tool_calls}
    assert not waiting, "tool call without a result"


def answered(text):
    """Build a response of OpenRouter with an answer of the model."""
    choice = {
        "index": 0,
        "finish_reason": "stop",
        "message": {"role": "assistant", "content": text},
    }
    body = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "vendor/model",
        "system_fingerprint": None,
        "choices": [choice],
    }
    return httpx.Response(200, json=body)


def refused(code, metadata=None, status=None, headers=None):
    """Build an error of OpenRouter. During an answer, errors come with status 200."""
    error = {"code": code, "message": "secret detail", "metadata": metadata or {}}
    content = json.dumps({"error": error})
    headers = {"content-type": "application/json"} | (headers or {})
    return httpx.Response(status or code, content=content, headers=headers)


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


class FakeChat:
    """Stands in for a Telegram chat and records what people would see."""

    def __init__(self, chat_id):
        self.id = chat_id
        self.sent = []
        self.files = []
        self.tables = []
        self.table_error = None
        self.failures = []  # raised by the next messages, one each. None lets one pass
        self.actions = []

    async def send_message(self, text, **options):
        if self.failures and (failure := self.failures.pop(0)):
            raise failure
        message = SimpleNamespace(text=text, date=NOW, buttons=options.pop("reply_markup", None))
        message.options = options

        async def edit_text(text, reply_markup=None):
            message.text, message.buttons = text, reply_markup

        async def edit_reply_markup(reply_markup=None):
            message.buttons = reply_markup

        message.edit_text = edit_text
        message.edit_reply_markup = edit_reply_markup
        self.sent.append(message)
        return message

    async def send_action(self, action):
        self.actions.append(action)
        raise TimedOut  # must be ignored

    async def send_document(self, document, filename):
        self.files.append((filename, document.read(2)))

    def get_bot(self):
        return self

    async def do_api_request(self, endpoint, api_kwargs):
        """Stand in for the bot of the library, for what it has no method for."""
        assert (endpoint, api_kwargs["chat_id"]) == ("sendRichMessage", self.id)
        if self.table_error:
            raise self.table_error
        assert api_kwargs["rich_message"].pop("skip_entity_detection")
        self.tables.append(api_kwargs["rich_message"].pop("html"))
        assert not api_kwargs["rich_message"]

    @property
    def texts(self):
        return [message.text for message in self.sent]


def written(chat, user, text, date=NOW):
    return SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=user),
        effective_message=SimpleNamespace(text=text, date=date),
        callback_query=None,
    )


def tapped(chat, user, message, button):
    data = message.buttons.inline_keyboard[0][button].callback_data
    # Telegram sends the card as it was when the button was tapped.
    shown = SimpleNamespace(text=message.text)
    query = SimpleNamespace(data=data, message=shown, answer=AsyncMock())
    query.edit_message_text = message.edit_text
    query.edit_message_reply_markup = message.edit_reply_markup
    return SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=user),
        effective_message=message,
        callback_query=query,
    )


class Phone:
    """Writes and taps like a person, and gives back what the bot sent."""

    def __init__(self, bot):
        self.bot = bot
        self.chats = {}

    async def write(self, ctx, text):
        """Send a message to the chat of this context, as its sender."""
        return await self._send(ctx, self.bot.on_message, lambda c, user: written(c, user, text))

    async def tap(self, ctx, card, button=0):
        """Tap the first button of a card, which saves it, or the second, which cancels it."""
        return await self._send(ctx, self.bot.on_tap, lambda c, user: tapped(c, user, card, button))

    async def _send(self, ctx, handler, build_update):
        chat = self.chats.setdefault(ctx.chat_id, FakeChat(ctx.chat_id))
        known = len(chat.sent)
        update = build_update(chat, {"Anna": 1, "Bruno": 2}[ctx.person])
        try:
            await handler(update, CONTEXT)
        except Exception as error:  # Application does the same
            await self.bot.on_error(update, SimpleNamespace(error=error, **vars(CONTEXT)))
        return chat.sent[known:]


def read(messages):
    """Return the texts of some messages."""
    return [message.text for message in messages]
