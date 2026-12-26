from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from expense_bot.db import (
    Category,
    Expense,
    Settlement,
    Subcategory,
    balances,
    init_db,
    split,
)

D = Decimal


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


def shares(expense):
    return expense.share_factor, expense.share_a, expense.share_b


def subcategory(session, name):
    return session.scalars(select(Subcategory).filter_by(name=name)).one()


def test_split_remainder_goes_to_b():
    assert split(D("20.00"), D("0.6398")) == (D("12.80"), D("7.20"))
    assert split(D("0.01"), D("0.5")) == (D("0.01"), D("0.00"))


def test_seed_once(engine, settings, session):
    count = select(func.count()).select_from(Subcategory)
    assert session.scalar(count) == 57
    subcategory(session, "Supermercato").name = "Spesa"
    session.commit()
    init_db(engine, settings)
    assert session.scalar(count) == 57
    assert subcategory(session, "Spesa").category.name == "Spesa e Alimentari"


def test_database_uses_wal(engine):
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"


def test_shared_shares_computed_on_insert(session, add):
    assert shares(session.get(Expense, add())) == (D("0.6398"), D("12.80"), D("7.20"))


def test_personal_has_no_shares(session, add):
    assert shares(session.get(Expense, add(kind="personal"))) == (None, None, None)


def test_amount_edit_recomputes(session, add):
    expense = session.get(Expense, add())
    expense.amount = D("30.00")
    session.commit()
    assert shares(expense) == (D("0.6398"), D("19.19"), D("10.81"))


def test_category_factor_change_keeps_old_expense(session, add):
    expense = session.get(Expense, add())
    expense.subcategory.category.share_factor = D("0.5")
    session.commit()
    assert shares(expense) == (D("0.6398"), D("12.80"), D("7.20"))
    expense.amount = D("30.00")
    session.commit()
    assert shares(expense) == (D("0.6398"), D("19.19"), D("10.81"))


def test_moving_subcategory_applies_new_factor(session, add):
    expense = session.get(Expense, add())
    expense.subcategory = subcategory(session, "Ristoranti e Bar")
    session.commit()
    assert shares(expense) == (D("0.5"), D("10.00"), D("10.00"))


def test_kind_change_sets_or_clears_shares(session, add):
    expense = session.get(Expense, add())
    expense.kind = "personal"
    session.commit()
    assert shares(expense) == (None, None, None)
    expense.kind = "shared"
    session.commit()
    assert shares(expense) == (D("0.6398"), D("12.80"), D("7.20"))


def test_balance(session, settings, add):
    add("20.00", "Supermercato", person="Anna")
    add("10.00", "Ristoranti e Bar", person="Bruno")
    add("99.00", kind="personal")
    assert balances(session, settings) == {"EUR": D("2.20")}

    payback = Settlement(
        occurred_on=date(2026, 12, 27), amount=D("2.20"), currency="EUR", person="Bruno"
    )
    session.add(payback)
    session.commit()
    assert balances(session, settings) == {}

    add("10.00", "Ristoranti e Bar", currency="USD", person="Bruno")
    assert balances(session, settings) == {"USD": D("-5.00")}


@pytest.mark.parametrize("amount", ["0", "-5"])
def test_non_positive_amount_rejected(session, add, amount):
    with pytest.raises(IntegrityError):
        add(amount)
    session.add(
        Settlement(occurred_on=date.today(), amount=D(amount), currency="EUR", person="Anna")
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_unknown_kind_rejected(add):
    with pytest.raises(IntegrityError):
        add(kind="other")


def test_deleting_used_category_or_subcategory_refused(session, add):
    expense = session.get(Expense, add())
    for used in (expense.subcategory, expense.subcategory.category):
        session.delete(used)
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
    assert session.get(Expense, expense.id).subcategory.name == "Supermercato"
    assert session.scalar(select(func.count()).select_from(Category)) == 11
