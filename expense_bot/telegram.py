"""Telegram side of the bot: who may use it, cards and buttons."""

import asyncio
import logging
import shutil
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from typing import Any

import httpx
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import Engine
from telegram import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatAction, MessageLimit
from telegram.error import BadRequest, Conflict, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from expense_bot.agent import Conversation, Turn, build_model
from expense_bot.cards import render_card
from expense_bot.config import Settings, Texts, load_texts
from expense_bot.db import PERSONAL, SHARED, make_engine
from expense_bot.middleware import ModelFailure, check_prompts
from expense_bot.tools import ChatContext

logger = logging.getLogger(__name__)

message_filter = filters.UpdateType.MESSAGE & filters.TEXT
SAVE = "s"
CANCEL = "c"
RESEND_DELAYS = (5, 10)  # seconds to wait before each new attempt
TYPING_SECONDS = 4  # Telegram hides "typing" after 5


def create_chat_context(
    settings: Settings, chat_id: int, user_id: int, today: date
) -> ChatContext | None:
    """Decide whether a message is accepted, and what it can do.

    Parameters
    ----------
    settings : Settings
        Gives the group and the two people.
    chat_id : int
        Where the message or tap comes from.
    user_id : int
        Who sent it.
    today : date
        Day it was sent.

    Returns
    -------
    ChatContext or None
        None for anyone else and for any other chat.
    """
    names = {person.id: person.name for person in settings.people.both}
    # Anyone on Telegram can write to the bot. Only the two people may use it.
    if user_id not in names:
        return None
    # The group is where both people see and record shared expenses.
    if chat_id == settings.telegram.group_id:
        return ChatContext(chat_id, SHARED, names[user_id], today)
    # A private chat has the same id as the person, so nobody else reads the answers.
    if chat_id == user_id:
        return ChatContext(chat_id, PERSONAL, names[user_id], today)
    # Any other chat, such as a second group, could show expenses to outsiders.
    return None


class Bot:
    """Connect Telegram updates to the conversation.

    Updates from anyone but the two people, or from any other chat, are ignored. A new
    message cancels the cards still open in its chat.

    Parameters
    ----------
    engine : Engine
        The expenses database, used to draw cards.
    settings : Settings
        Gives the people, the group, the message limit and the timezone.
    texts : Texts
        Button labels, card marks and fixed replies.
    conversation : Conversation
        Answers messages, and saves or cancels cards.
    """

    def __init__(
        self, engine: Engine, settings: Settings, texts: Texts, conversation: Conversation
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._texts = texts
        self._conversation = conversation
        self._card_messages: dict[str, Message] = {}  # open cards, to mark them when superseded
        self._marks: dict[str, str] = {}  # decided cards, to repeat the outcome on a second tap

    async def on_message(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Cancel open cards, then answer a new message."""
        allowed = self._get_allowed_chat(update)
        message = update.effective_message
        # Ignore strangers, other chats, and updates without text. They get no reply.
        if allowed is None or message is None or not message.text:
            return
        chat, ctx = allowed
        limit = self._settings.limits.max_message_chars
        # Refuse a message that is too long, before it cancels cards or reaches the model.
        if len(message.text) > limit:
            await chat.send_message(self._texts.too_long.format(max=limit))
            return
        async with _show_typing(chat):
            await self._cancel_open_cards(ctx)
            turn = await self._conversation.answer_message(ctx, message.text)
        await self._send_turn(chat, ctx, turn)

    async def on_tap(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Save or cancel a card.

        After a tap on save, the person is never told to try again: it could save twice.
        """
        allowed = self._get_allowed_chat(update)
        query = update.callback_query
        if allowed is None or query is None or not query.data:
            return
        chat, ctx = allowed
        action, card_id = query.data.split(":", 1)
        # The card was already decided, but its buttons were still visible: two quick taps, or
        # a failed edit. Repeat the outcome.
        if mark := self._marks.get(card_id):
            with suppress(TelegramError):
                await query.answer(mark)
            with suppress(TelegramError):
                await query.edit_message_text(_add_mark(query, mark))
            return
        try:
            async with _show_typing(chat):
                result = await self._conversation.decide_card(ctx, card_id, approve=action == SAVE)
        except Exception as error:
            if action != SAVE:
                raise  # nothing was saved, so the person can try again
            _log_failure(error, ctx)
            await self._show_outcome(chat, query, card_id, self._texts.unknown_outcome, context)
            return
        # Telegram refuses answers to old taps. The decision counts anyway.
        with suppress(TelegramError):
            await query.answer(None if result else self._texts.already_decided)
        # Decided before a restart, so the outcome is no longer in memory.
        if result is None:
            with suppress(TelegramError):
                await query.edit_message_reply_markup(None)
            return
        outcome, turn = result
        mark = {
            "saved": self._texts.saved,
            "cancelled": self._texts.cancelled,
            "failed": self._texts.not_saved,
        }[outcome]
        await self._show_outcome(chat, query, card_id, mark, context)
        try:
            if turn.failure:
                raise turn.failure
            await self._send_turn(chat, ctx, turn)
        except Exception as error:
            _log_failure(error, ctx)
            if outcome == "failed":
                text = self._explain(error)
            else:
                template = self._texts.missing_cards if turn.cards else self._texts.partial
                text = template.format(card=_add_mark(query, mark))
            await self._report_failure(chat, ctx, text, context)

    async def on_error(self, update: object, context: Any) -> None:
        """Log a failure, and tell the person when there is one."""
        allowed = self._get_allowed_chat(update) if update else None
        if allowed is None:
            _log_failure(context.error)
            return
        chat, ctx = allowed
        _log_failure(context.error, ctx)
        await self._report_failure(chat, ctx, self._explain(context.error), context)

    async def _report_failure(
        self, chat: Chat, ctx: ChatContext, text: str, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Tell the person about a failure, and let the model know what they read."""
        await self._send_surely(chat, text, context)
        try:
            await self._conversation.record_reply(ctx, text)
        except Exception as error:  # they have their answer, and a second one could contradict it
            _log_failure(error, ctx)

    def _get_allowed_chat(self, update: Any) -> tuple[Chat, ChatContext] | None:
        """Return the chat and its context, or None if this person or chat is not allowed."""
        chat, user = update.effective_chat, update.effective_user
        if chat is None or user is None:
            return None
        # Messages wait on Telegram while the bot is off, so the clock can be a day ahead.
        # For a tap this is the date of the card, which Telegram leaves out when it is old.
        message = update.effective_message
        sent = message.date if message else datetime.now(UTC)
        today = self._settings.locale.get_local_day(sent)
        ctx = create_chat_context(self._settings, chat.id, user.id, today)
        if ctx is None:  # a stranger, or a wrong id in the settings
            logger.info("Refused user %s in chat %s", user.id, chat.id)
            return None
        return chat, ctx

    def _explain(self, error: Exception) -> str:
        """Say what happened and what to do next."""
        if not isinstance(error, ModelFailure):
            return self._texts.error
        if error.reset:
            time = _format_reset(self._settings, error.reset, datetime.now(UTC))
            return self._texts.model_limit.format(time=time)
        return getattr(self._texts, f"model_{error.reason}")

    async def _cancel_open_cards(self, ctx: ChatContext) -> None:
        """Cancel the open cards of a chat, and mark them."""
        for card in await self._conversation.cancel_open_cards(ctx):
            # A card with an unknown outcome is still open, but it may be saved: keep its mark.
            self._marks.setdefault(card.id, self._texts.cancelled)
            # Take the Telegram message that shows the card. After a restart there is none.
            if sent := self._card_messages.pop(card.id, None):
                # Mark it as cancelled, which also removes its buttons. If Telegram refuses the
                # edit, go on: the card is cancelled anyway.
                with suppress(TelegramError):
                    await sent.edit_text(f"{sent.text}\n\n{self._texts.cancelled}")

    async def _show_outcome(
        self,
        chat: Chat,
        query: CallbackQuery,
        card_id: str,
        mark: str,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Mark a decided card, or send a marked copy of it when that fails."""
        self._card_messages.pop(card_id, None)
        self._marks[card_id] = mark
        text = _add_mark(query, mark)
        try:
            await query.edit_message_text(text)  # also removes the buttons
        except TelegramError:
            await self._send_surely(chat, text, context)

    async def _send_surely(self, chat: Chat, text: str, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Send a text that matters more than a duplicate, trying again in the background."""
        try:
            await chat.send_message(text)
        except TelegramError:
            context.application.create_task(_send_later(chat, text))

    async def _send_turn(self, chat: Chat, ctx: ChatContext, turn: Turn) -> None:
        """Send the files, the answer and the new cards."""
        try:
            for report in turn.reports:
                with report.open("rb") as file:
                    await chat.send_document(file, filename=report.name)
        finally:
            for report in turn.reports:
                shutil.rmtree(report.parent)
        for part in batched(turn.reply or "", MessageLimit.MAX_TEXT_LENGTH):
            await chat.send_message("".join(part))
        for card in turn.cards:
            text = render_card(self._engine, self._settings, self._texts, ctx, card)
            buttons = [
                InlineKeyboardButton(self._texts.save, callback_data=f"{SAVE}:{card.id}"),
                InlineKeyboardButton(self._texts.cancel, callback_data=f"{CANCEL}:{card.id}"),
            ]
            self._card_messages[card.id] = await chat.send_message(
                text, reply_markup=InlineKeyboardMarkup([buttons])
            )


def _log_failure(error: Exception, ctx: ChatContext | None = None) -> None:
    """Log one line for a failure we expect, and the full traceback for any other."""
    match error:
        case ModelFailure():
            needs_a_person = error.reason in ("credit", "refused", "setup")
            level = logging.ERROR if needs_a_person else logging.WARNING
            logger.log(level, "Model %s (chat %s)", error, ctx.kind if ctx else "unknown")
        case Conflict():
            logger.error("Another bot is running with the same token")
        # Telegram's library counts a request that Telegram refuses as a network error.
        case NetworkError() if not isinstance(error, BadRequest):
            cause = type(error.__cause__ or error).__name__
            logger.warning("Telegram not reachable: %s", cause)
        case _:
            logger.error("Update failed", exc_info=error)


def _format_reset(settings: Settings, reset: datetime, now: datetime) -> str:
    """Write when a limit ends, with the date if it is not today."""
    locale = settings.locale
    # The seconds are not shown, so round up: trying again too early fails.
    moment = (reset + timedelta(seconds=59)).astimezone(locale.timezone)
    if moment.date() == locale.get_local_day(now):
        return f"{moment:%H:%M}"
    return f"{moment:%H:%M} del {moment.strftime(locale.date_format)}"


@asynccontextmanager
async def _show_typing(chat: Chat) -> AsyncGenerator[None]:
    """Show that the bot is working, until the block ends."""
    task = asyncio.create_task(_repeat_typing(chat))
    try:
        yield
    finally:
        task.cancel()


async def _repeat_typing(chat: Chat) -> None:
    while True:
        with suppress(TelegramError):
            await chat.send_action(ChatAction.TYPING)
        await asyncio.sleep(TYPING_SECONDS)


def _add_mark(query: CallbackQuery, mark: str) -> str:
    """Return the text of the tapped card and its outcome. Telegram leaves out old cards."""
    text = getattr(query.message, "text", None)
    return f"{text}\n\n{mark}" if text else mark


async def _send_later(chat: Chat, text: str) -> None:
    """Send a text again after each delay, until it arrives."""
    for delay in RESEND_DELAYS:
        await asyncio.sleep(delay)
        with suppress(TelegramError):
            await chat.send_message(text)
            return
    logger.warning("Telegram not reachable: a message was not delivered")


def build_request() -> HTTPXRequest:
    """Build a client for Telegram that repeats connections that never opened.

    Returns
    -------
    HTTPXRequest
        A message cannot arrive twice, because only the connection is repeated.
    """
    return HTTPXRequest(httpx_kwargs={"transport": httpx.AsyncHTTPTransport(retries=3)})


def main() -> None:
    """Run the bot until it is stopped."""
    settings = Settings.from_env()
    logging.basicConfig(
        level=settings.app.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for name in ("httpx", "httpcore"):  # their lower levels can log the bot token
        logging.getLogger(name).setLevel(logging.WARNING)
    texts = load_texts(settings.app.config_dir)
    model = build_model(settings)
    engine = make_engine(settings)
    check_prompts(engine, settings)
    resources = AsyncExitStack()

    async def start(application: Application) -> None:
        saver = await resources.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(settings.app.conversations_db))
        )
        conversation = Conversation(engine, settings, texts, model, saver)
        await conversation.compact_storage()
        bot = Bot(engine, settings, texts, conversation)
        application.add_handler(MessageHandler(message_filter, bot.on_message))
        application.add_handler(CallbackQueryHandler(bot.on_tap))
        application.add_error_handler(bot.on_error)
        logger.info("Bot started")

    async def stop(_: Application) -> None:
        await resources.aclose()

    token = settings.telegram.bot_token.get_secret_value()
    application = (
        Application.builder()
        .token(token)
        .request(build_request())
        .get_updates_request(build_request())
        .post_init(start)
        .post_shutdown(stop)
        .build()
    )
    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
