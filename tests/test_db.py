from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import (
    Category,
    Expense,
    Settlement,
    Subcategory,
    compute_balance,
    find_by_name,
    init_db,
    split_amount,
)

D = Decimal


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


def shares(expense):
    return expense.share_factor, expense.share_reference, expense.share_other


def test_split_remainder_goes_to_the_other_person():
    assert split_amount(D("20.00"), D("0.6398")) == (D("12.80"), D("7.20"))
    assert split_amount(D("0.01"), D("0.5")) == (D("0.01"), D("0.00"))


def test_seed_once(engine, settings, session):
    count = select(func.count()).select_from(Subcategory)
    assert session.scalar(count) == 48
    find_by_name(session, Subcategory, "Supermercato").name = "Spesa"
    session.commit()
    init_db(engine, settings)
    assert session.scalar(count) == 48
    assert find_by_name(session, Subcategory, "Spesa").category.name == "Spesa e Alimentari"


def test_no_income_or_fallback_in_seed(session):
    names = set(session.scalars(select(Category.name))) | set(
        session.scalars(select(Subcategory.name))
    )
    assert not names & {"Entrate (Lorde)", "Stipendio Base", "Spese Non Categorizzate"}


def test_database_uses_wal(engine):
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"


def test_shared_shares_computed_on_insert(session, add):
    assert shares(session.get(Expense, add())) == (D("0.6398"), D("12.80"), D("7.20"))


def test_shares_are_not_stored(engine):
    columns = {column["name"]: column for column in inspect(engine).get_columns("expenses")}
    for name in ("share_reference", "share_other"):
        assert columns[name]["computed"]["persisted"] is False


def test_database_rounds_like_split_amount(session):
    subcategory = find_by_name(session, Subcategory, "Supermercato")
    common = {
        "kind": "shared",
        "person": REFERENCE,
        "occurred_on": date(2026, 12, 26),
        "subcategory_id": subcategory.id,
    }
    cents = [*range(1, 3001), 7500, 6500, 21500, 9_999_999_999]
    factors = [D(f) for f in ("0", "0.1255", "0.25", "0.333", "0.5", "0.6398", "0.645", "1")]
    session.execute(
        insert(Expense),
        [common | {"amount": D(c) / 100, "share_factor": f} for c in cents for f in factors],
    )
    columns = (Expense.amount, Expense.share_factor, Expense.share_reference, Expense.share_other)
    rows = session.execute(select(*columns)).all()
    assert len(rows) == len(cents) * len(factors)
    assert [r for r in rows if split_amount(r[0], r[1]) != (r[2], r[3])] == []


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
    expense.subcategory = find_by_name(session, Subcategory, "Ristoranti e Bar")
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


def test_balance(session, add):
    add("20.00", "Supermercato", person=REFERENCE)
    add("10.00", "Ristoranti e Bar", person=OTHER)
    add("99.00", kind="personal")
    assert compute_balance(session) == D("2.20")

    payback = Settlement(occurred_on=date(2026, 12, 27), amount=D("2.20"), person=OTHER)
    session.add(payback)
    session.commit()
    assert compute_balance(session) == 0

    add("10.00", "Ristoranti e Bar", person=OTHER)
    assert compute_balance(session) == D("-5.00")


@pytest.mark.parametrize("amount", ["0", "-5"])
def test_non_positive_amount_rejected(session, add, amount):
    with pytest.raises(IntegrityError):
        add(amount)
    session.add(Settlement(occurred_on=date.today(), amount=D(amount), person=OTHER))
    with pytest.raises(IntegrityError):
        session.commit()


def test_unknown_kind_rejected(add):
    with pytest.raises(IntegrityError):
        add(kind="unknown")


def test_unknown_person_rejected(session, add):
    with pytest.raises(IntegrityError):
        add(person="Anna")
    session.add(Settlement(occurred_on=date.today(), amount=D(1), person="Anna"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_used_category_or_subcategory_refused(session, add):
    expense = session.get(Expense, add())
    for used in (expense.subcategory, expense.subcategory.category):
        session.delete(used)
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
    assert session.get(Expense, expense.id).subcategory.name == "Supermercato"
    assert session.scalar(select(func.count()).select_from(Category)) == 10
