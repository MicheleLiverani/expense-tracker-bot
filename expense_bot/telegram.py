"""Telegram side of the bot: who may use it, cards and buttons."""

import logging
import shutil
from contextlib import suppress
from datetime import UTC, date, datetime
from typing import Any

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import Engine
from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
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

    async def on_message(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Cancel open cards, then answer a new message."""
        # Verify that the sender and the chat are allowed, and get the chat and its context.
        allowed = self._get_allowed_chat(update)
        # Take the message out of the update.
        message = update.effective_message
        # Ignore strangers, other chats, and updates without text. They get no reply.
        if allowed is None or message is None or not message.text:
            return
        # Separate where to reply (chat) from who is writing, where and on which day (ctx).
        chat, ctx = allowed
        # Read the maximum message length from the settings.
        limit = self._settings.limits.max_message_chars
        # Refuse a message that is too long, before it cancels cards or reaches the model.
        if len(message.text) > limit:
            await chat.send_message(self._texts.too_long.format(max=limit))
            return
        # Cancel the cards still open in this chat, and go through them one by one.
        for card in await self._conversation.cancel_open_cards(ctx):
            # Take the Telegram message that shows the card. After a restart there is none.
            if sent := self._card_messages.pop(card.id, None):
                # Mark it as cancelled, which also removes its buttons. If Telegram refuses the
                # edit, go on: the card is cancelled anyway.
                with suppress(TelegramError):
                    await sent.edit_text(f"{sent.text}\n\n{self._texts.cancelled}")
        # Let the agent handle the text. The turn holds its reply, new cards and files.
        turn = await self._conversation.answer_message(ctx, message.text)
        # Send all of that to the chat.
        await self._send_turn(chat, ctx, turn)

    async def on_tap(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Save or cancel a card."""
        allowed = self._get_allowed_chat(update)
        query = update.callback_query
        if allowed is None or query is None or not query.data:
            return
        chat, ctx = allowed
        action, card_id = query.data.split(":", 1)
        result = await self._conversation.decide_card(ctx, card_id, approve=action == SAVE)
        self._card_messages.pop(card_id, None)
        # No result means the card was already saved or cancelled, but its buttons were still
        # visible: two quick taps, a failed edit, or a restart. Say so, then remove them.
        # Telegram refuses answers to old taps. The decision counts anyway.
        with suppress(TelegramError):
            await query.answer(None if result else self._texts.already_decided)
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
        text = getattr(query.message, "text", None)
        try:
            await query.edit_message_text(f"{text}\n\n{mark}" if text else mark)
        except TelegramError:
            await chat.send_message(mark)
        await self._send_turn(chat, ctx, turn)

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

    async def _send_turn(self, chat: Chat, ctx: ChatContext, turn: Turn) -> None:
        """Send the files, the answer and the new cards."""
        try:
            for report in turn.reports:
                with report.open("rb") as file:
                    await chat.send_document(file, filename=report.name)
        finally:
            for report in turn.reports:
                shutil.rmtree(report.parent)
        size = MessageLimit.MAX_TEXT_LENGTH
        reply = turn.reply or ""
        for start in range(0, len(reply), size):
            await chat.send_message(reply[start : start + size])
        for card in turn.cards:
            text = render_card(self._engine, self._settings, self._texts, ctx, card)
            buttons = [
                InlineKeyboardButton(self._texts.save, callback_data=f"{SAVE}:{card.id}"),
                InlineKeyboardButton(self._texts.cancel, callback_data=f"{CANCEL}:{card.id}"),
            ]
            self._card_messages[card.id] = await chat.send_message(
                text, reply_markup=InlineKeyboardMarkup([buttons])
            )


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
    conversation_saver = AsyncSqliteSaver.from_conn_string(str(settings.app.conversations_db))

    async def start(application: Application) -> None:
        conversation = Conversation(
            engine, settings, texts, model, await conversation_saver.__aenter__()
        )
        await conversation.compact_storage()
        bot = Bot(engine, settings, texts, conversation)
        application.add_handler(MessageHandler(message_filter, bot.on_message))
        application.add_handler(CallbackQueryHandler(bot.on_tap))
        application.add_error_handler(bot.on_error)
        logger.info("Bot started")

    async def stop(_: Application) -> None:
        await conversation_saver.__aexit__(None, None, None)

    token = settings.telegram.bot_token.get_secret_value()
    application = Application.builder().token(token).post_init(start).post_shutdown(stop).build()
    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
