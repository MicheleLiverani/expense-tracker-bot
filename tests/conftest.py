from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.config import Settings, load_texts
from expense_bot.db import Expense, Person, Subcategory, init_db, make_engine

CONFIG_DIR = Path(__file__).parent.parent / "config"


@pytest.fixture
def env(tmp_path):
    """Only the required variables, plus test paths."""
    return {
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
        "DATA_DIR": str(tmp_path),
        "CONFIG_DIR": str(CONFIG_DIR),
    }


@pytest.fixture
def settings(env):
    return Settings.from_env(env)


@pytest.fixture
def texts(settings):
    return load_texts(settings.app.config_dir)


@pytest.fixture
def engine(settings):
    engine = make_engine(settings)
    init_db(engine, settings)
    yield engine
    engine.dispose()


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

    def _add(amount="20.00", subcategory="Supermercato", **fields):
        values = {
            "kind": "shared",
            "person": "Anna",
            "currency": "EUR",
            "description": "Eurospin",
            "occurred_on": date(2026, 12, 26),
        } | fields
        with Session(engine) as session, session.begin():
            sub = session.scalars(select(Subcategory).filter_by(name=subcategory)).one()
            values["person"] = session.scalars(
                select(Person).filter_by(name=values["person"])
            ).one()
            expense = Expense(amount=Decimal(amount), subcategory=sub, **values)
            session.add(expense)
            session.flush()
            return expense.id

    return _add
