import asyncio
import shutil
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import openrouter
import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy.orm import Session

from expense_bot.agent.agent import build_agent, build_model
from expense_bot.chat.bot import Bot
from expense_bot.config import REFERENCE, Settings, load_texts
from expense_bot.db import Expense, Subcategory, find_by_name, init_db, make_engine
from tests.fakes import Phone

CONFIG_DIR = Path(__file__).parent.parent / "config"


REQUIRED = {
    "TELEGRAM_BOT_TOKEN": "123:secret-token",
    "TELEGRAM_GROUP_ID": "-100",
    "REFERENCE_PERSON_ID": "1",
    "REFERENCE_PERSON_NAME": "Anna",
    "OTHER_PERSON_ID": "2",
    "OTHER_PERSON_NAME": "Bruno",
    "MODEL": "openrouter:vendor/model",
    "ADMIN_USER": "admin",
    "ADMIN_PASSWORD": "admin-password",
    "ADMIN_SECRET": "admin-secret",
    "CONFIG_DIR": str(CONFIG_DIR),
}


@pytest.fixture
def env(tmp_path):
    """Only the required variables, plus test paths."""
    return REQUIRED | {"DATA_DIR": str(tmp_path)}


@pytest.fixture
def settings(env):
    return Settings.from_env(env)


@pytest.fixture
def texts(settings):
    return load_texts(settings.app.config_dir)


@pytest.fixture(scope="session")
def seeded_db(tmp_path_factory):
    """Seed one database per run. Copying it is much faster than seeding for each test."""
    folder = tmp_path_factory.mktemp("seeded")
    settings = Settings.from_env(REQUIRED | {"DATA_DIR": str(folder)})
    engine = make_engine(settings)
    init_db(engine, settings)
    engine.dispose()
    return settings.app.expenses_db


@pytest.fixture
def engine(settings, seeded_db):
    shutil.copy(seeded_db, settings.app.expenses_db)
    engine = make_engine(settings)
    yield engine
    engine.dispose()


@pytest.fixture
def play(engine, settings, texts):
    """Run an async scenario against a Bot that stores its chats in the test's data folder."""

    def _play(model, scenario, settings=settings):
        async def run():
            path = str(settings.app.conversations_db)
            async with AsyncSqliteSaver.from_conn_string(path) as saver:
                agent = build_agent(engine, settings, texts, model, saver)
                return await scenario(Bot(engine, settings, texts, agent))

        return asyncio.run(run())

    return _play


@pytest.fixture
def talk(play):
    """Run an async scenario against a Phone, to write and tap like a person."""

    def _talk(model, scenario, **options):
        return play(model, lambda bot: scenario(Phone(bot)), **options)

    return _talk


@pytest.fixture
def lose_results(monkeypatch):
    """Make a Bot unable to store what a tool did, as when the disk is full."""

    @contextmanager
    def _lose_results(bot):
        saver = bot._agent.checkpointer
        broken = AsyncMock(side_effect=OSError("disk full"))
        with monkeypatch.context() as patch:
            patch.setattr(saver, "aput", broken)
            patch.setattr(saver, "aput_writes", broken)
            yield

    return _lose_results


@pytest.fixture
def provider(settings, monkeypatch):
    """Build the real OpenRouter model on a fake server, which gives one response per request."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    monkeypatch.setattr("expense_bot.agent.middleware.RETRY_DELAY_SECONDS", 0)

    def _provider(*responses):
        waiting = list(responses)

        def respond(_):
            response = waiting.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        model = build_model(settings)
        router = openrouter.OpenRouter(api_key="key", async_client=client)
        monkeypatch.setattr(model, "client", router)
        return model, waiting

    return _provider


@pytest.fixture
def refuse_inserts(engine):
    """Make the database refuse every new expense."""
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER refuse BEFORE INSERT ON expenses "
            "BEGIN SELECT RAISE(ABORT, 'refused by test'); END"
        )


@pytest.fixture
def add(engine):
    """Save an expense and return its id. Defaults to 20 EUR shared, paid by the reference person."""

    def _add(amount="20.00", subcategory="Supermercato", person=REFERENCE, **fields):
        values = {
            "description": "Eurospin",
            "occurred_on": date(2026, 12, 26),
        } | fields
        with Session(engine) as session, session.begin():
            sub = find_by_name(session, Subcategory, subcategory)
            expense = Expense(amount=Decimal(amount), subcategory=sub, person=person, **values)
            session.add(expense)
            session.flush()
            return expense.id

    return _add
