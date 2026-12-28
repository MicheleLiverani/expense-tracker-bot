import asyncio
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy.orm import Session

from expense_bot.agent import Conversation
from expense_bot.config import Settings, load_texts
from expense_bot.db import Expense, Person, Subcategory, find_by_name, init_db, make_engine

CONFIG_DIR = Path(__file__).parent.parent / "config"


REQUIRED = {
    "TELEGRAM_BOT_TOKEN": "123:secret-token",
    "TELEGRAM_GROUP_ID": "-100",
    "PERSON_A_ID": "1",
    "PERSON_A_NAME": "Anna",
    "PERSON_B_ID": "2",
    "PERSON_B_NAME": "Bruno",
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
def talk(engine, settings, texts):
    """Run an async scenario against a Conversation stored in the test's data folder."""

    def _talk(model, scenario, settings=settings):
        async def run():
            path = str(settings.app.conversations_db)
            async with AsyncSqliteSaver.from_conn_string(path) as saver:
                return await scenario(Conversation(engine, settings, texts, model, saver))

        return asyncio.run(run())

    return _talk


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
    """Save an expense and return its id. Defaults to 20 EUR shared, paid by Anna."""

    def _add(amount="20.00", subcategory="Supermercato", person="Anna", **fields):
        values = {
            "kind": "shared",
            "description": "Eurospin",
            "occurred_on": date(2026, 12, 26),
        } | fields
        with Session(engine) as session, session.begin():
            sub = find_by_name(session, Subcategory, subcategory)
            payer = find_by_name(session, Person, person)
            expense = Expense(amount=Decimal(amount), subcategory=sub, person=payer, **values)
            session.add(expense)
            session.flush()
            return expense.id

    return _add
