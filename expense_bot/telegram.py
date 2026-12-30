"""Telegram side of the bot: who may use it, cards and buttons."""

import asyncio
import logging
import shutil
from contextlib import AsyncExitStack, suppress
from datetime import UTC, date, datetime
from itertools import batched
from typing import Any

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
from telegram.constants import MessageLimit
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from expense_bot.agent import Conversation, Turn, build_model
from expense_bot.cards import render_card
from expense_bot.config import Settings, Texts, load_texts
from expense_bot.db import PERSONAL, SHARED, make_engine
from expense_bot.tools import ChatContext

logger = logging.getLogger(__name__)

message_filter = filters.UpdateType.MESSAGE & filters.TEXT
SAVE = "s"
CANCEL = "c"
RESEND_DELAYS = (5, 10)  # seconds to wait before each new attempt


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
        for card in await self._conversation.cancel_open_cards(ctx):
            # A card with an unknown outcome is still open, but it may be saved: keep its mark.
            self._marks.setdefault(card.id, self._texts.cancelled)
            # Take the Telegram message that shows the card. After a restart there is none.
            if sent := self._card_messages.pop(card.id, None):
                # Mark it as cancelled, which also removes its buttons. If Telegram refuses the
                # edit, go on: the card is cancelled anyway.
                with suppress(TelegramError):
                    await sent.edit_text(f"{sent.text}\n\n{self._texts.cancelled}")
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
            result = await self._conversation.decide_card(ctx, card_id, approve=action == SAVE)
        except Exception:
            if action != SAVE:
                raise  # nothing was saved, so the general error is right
            logger.exception("Nobody knows whether a card was saved")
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
        except Exception:
            logger.exception("The answer after a decision failed")
            if outcome == "failed":
                text = self._texts.error
            else:
                template = self._texts.missing_cards if turn.cards else self._texts.partial
                text = template.format(card=_add_mark(query, mark))
            await self._send_surely(chat, text, context)

    async def on_error(self, update: object, context: Any) -> None:
        """Log a failure, and tell the person when there is one."""
        logger.error("Update failed", exc_info=context.error)
        if update is None:
            return
        if allowed := self._get_allowed_chat(update):
            chat, _ = allowed
            await chat.send_message(self._texts.error)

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
    application = Application.builder().token(token).post_init(start).post_shutdown(stop).build()
    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
