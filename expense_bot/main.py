"""Start the bot: read the settings, build its parts and listen to Telegram."""

import logging
from contextlib import AsyncExitStack
from typing import cast

import httpx
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, JobQueue, MessageHandler
from telegram.request import HTTPXRequest

from expense_bot.agent.agent import build_agent, build_model, compact_storage
from expense_bot.agent.middleware import check_prompts
from expense_bot.chat.bot import Bot, message_filter
from expense_bot.config import Settings, load_texts
from expense_bot.db import make_engine

logger = logging.getLogger(__name__)

MONDAY = 1  # the library counts from Sunday
LATE = {"misfire_grace_time": None}  # late is better than never


def build_request() -> HTTPXRequest:
    """Build a client for Telegram that repeats connections that never opened.

    Returns
    -------
    HTTPXRequest
        A message cannot arrive twice, because only the connection is repeated.
    """
    return HTTPXRequest(httpx_kwargs={"transport": httpx.AsyncHTTPTransport(retries=3)})


def plan_summaries(queue: JobQueue, bot: Bot, settings: Settings) -> None:
    """Add the weekly and monthly summaries of every chat, unless they are switched off.

    Parameters
    ----------
    queue : JobQueue
        Where to add them.
    bot : Bot
        Sends them.
    settings : Settings
        Gives the chats, what is switched on, and the times.
    """
    summaries, timezone = settings.summaries, settings.locale.timezone
    # A private chat has the same id as the person. The group is for both.
    chats = {person.id: person.name for person in settings.people.both}
    for chat_id, person in (chats | {settings.telegram.group_id: None}).items():
        if summaries.weekly:
            queue.run_daily(
                bot.send_summary,
                summaries.weekly_time.replace(tzinfo=timezone),
                days=(MONDAY,),
                chat_id=chat_id,
                data=("week", person),
                job_kwargs=LATE,
            )
        if summaries.monthly:
            queue.run_monthly(
                bot.send_summary,
                summaries.monthly_time.replace(tzinfo=timezone),
                day=1,
                chat_id=chat_id,
                data=("month", person),
                job_kwargs=LATE,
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
    check_prompts(engine, settings)
    resources = AsyncExitStack()

    async def start(application: Application) -> None:
        saver = await resources.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(settings.app.conversations_db))
        )
        agent = build_agent(engine, settings, texts, model, saver)
        await compact_storage(agent, saver, settings)
        bot = Bot(engine, settings, texts, agent)
        application.add_handler(MessageHandler(message_filter, bot.on_message))
        application.add_handler(CallbackQueryHandler(bot.on_tap))
        application.add_error_handler(bot.on_error)
        plan_summaries(cast("JobQueue", application.job_queue), bot, settings)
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
