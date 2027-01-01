from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import (
    PERSONAL_FACTOR,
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


def test_database_of_an_older_version_is_refused(engine, settings):
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE expenses ADD COLUMN kind VARCHAR(8)")
    with pytest.raises(SystemExit, match="older version"):
        init_db(engine, settings)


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
        "person": REFERENCE,
        "occurred_on": date(2026, 12, 26),
        "subcategory_id": subcategory.id,
        "description": "Eurospin",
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


@pytest.mark.parametrize(
    ("person", "expected"),
    [(REFERENCE, (D(1), D("20.00"), D("0.00"))), (OTHER, (D(0), D("0.00"), D("20.00")))],
)
def test_personal_is_borne_by_the_payer(session, add, person, expected):
    expense = session.get(Expense, add(person=person, share_factor=PERSONAL_FACTOR[person]))
    assert expense.is_personal
    assert shares(expense) == expected
    assert compute_balance(session) == 0


@pytest.mark.parametrize(
    ("person", "factor", "personal"),
    [
        (REFERENCE, "1", True),
        (OTHER, "0", True),
        (REFERENCE, "0", False),
        (OTHER, "1", False),
        (REFERENCE, "0.9999", False),
        (OTHER, "0.0001", False),
    ],
)
def test_is_personal_agrees_in_python_and_sql(session, add, person, factor, personal):
    expense = session.get(Expense, add(person=person, share_factor=D(factor)))
    assert expense.is_personal is personal
    assert session.scalars(select(Expense).where(Expense.is_personal)).all() == (
        [expense] if personal else []
    )


def test_full_factor_is_owed_when_the_other_person_pays(session, add):
    add("20.00", person=OTHER, share_factor=D(1))
    assert compute_balance(session) == D("-20.00")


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


@pytest.mark.parametrize("person", [REFERENCE, OTHER])
def test_moving_subcategory_keeps_personal(session, add, person):
    factor = PERSONAL_FACTOR[person]
    expense = session.get(Expense, add(person=person, share_factor=factor))
    expense.subcategory = find_by_name(session, Subcategory, "Ristoranti e Bar")
    session.commit()
    assert expense.is_personal


@pytest.mark.parametrize(("old", "new"), [(REFERENCE, OTHER), (OTHER, REFERENCE)])
@pytest.mark.parametrize("subcategory", ["Supermercato", "Ristoranti e Bar"])
def test_changing_the_payer_keeps_personal(session, add, old, new, subcategory):
    expense = session.get(Expense, add(person=old, share_factor=PERSONAL_FACTOR[old]))
    session.commit()  # forgets the loaded values, so the old payer must be read again
    expense.person = new
    expense.subcategory = find_by_name(session, Subcategory, subcategory)
    session.commit()
    assert expense.is_personal
    assert compute_balance(session) == 0


def test_changing_the_payer_keeps_a_shared_factor(session, add):
    expense = session.get(Expense, add())
    expense.person = OTHER
    session.commit()
    assert shares(expense) == (D("0.6398"), D("12.80"), D("7.20"))


def test_factor_is_rounded_to_what_the_column_holds(session, add):
    expense = session.get(Expense, add(share_factor=D("0.99999")))
    assert expense.is_personal
    assert session.scalars(select(Expense).where(Expense.is_personal)).all() == [expense]


def test_factor_edited_with_the_payer_is_kept(session, add):
    expense = session.get(Expense, add(share_factor=D(1)))
    expense.person = OTHER
    expense.share_factor = D("0.5")
    session.commit()
    assert expense.share_factor == D("0.5")


def test_factor_edited_with_the_subcategory_is_kept(session, add):
    expense = session.get(Expense, add())
    expense.subcategory = find_by_name(session, Subcategory, "Ristoranti e Bar")
    expense.share_factor = D("0.25")
    session.commit()
    assert expense.share_factor == D("0.25")


def test_empty_factor_means_the_category_one(session, add):
    expense = session.get(Expense, add(share_factor=D(1)))
    expense.share_factor = None
    session.commit()
    assert shares(expense) == (D("0.6398"), D("12.80"), D("7.20"))


def test_balance(session, add):
    add("20.00", "Supermercato", person=REFERENCE)
    add("10.00", "Ristoranti e Bar", person=OTHER)
    add("99.00", share_factor=D(1))
    add("99.00", person=OTHER, share_factor=D(0))
    assert compute_balance(session) == D("2.20")

    payback = Settlement(occurred_on=date(2026, 12, 27), amount=D("2.20"), person=OTHER)
    session.add(payback)
    session.commit()
    assert compute_balance(session) == 0

    add("10.00", "Ristoranti e Bar", person=OTHER)
    assert compute_balance(session) == D("-5.00")


def test_balance_before_a_day(session, add):
    add("20.00", occurred_on=date(2026, 12, 1))
    add("20.00", occurred_on=date(2026, 12, 2))
    session.add(Settlement(occurred_on=date(2026, 12, 1), amount=D("1.00"), person=OTHER))
    session.add(Settlement(occurred_on=date(2026, 12, 2), amount=D("1.00"), person=OTHER))
    session.commit()
    assert compute_balance(session, before=date(2026, 12, 1)) == 0
    assert compute_balance(session, before=date(2026, 12, 2)) == D("6.20")
    assert compute_balance(session) == D("12.40")


@pytest.mark.parametrize("amount", ["0", "-5"])
def test_non_positive_amount_rejected(session, add, amount):
    with pytest.raises(IntegrityError):
        add(amount)
    session.add(Settlement(occurred_on=date.today(), amount=D(amount), person=OTHER))
    with pytest.raises(IntegrityError):
        session.commit()


@pytest.mark.parametrize("factor", ["-0.1", "1.1"])
def test_factor_out_of_range_rejected(add, factor):
    with pytest.raises(IntegrityError):
        add(share_factor=D(factor))


def test_every_expense_column_is_mandatory(engine):
    columns = inspect(engine).get_columns("expenses")
    assert [column["name"] for column in columns if column["nullable"]] == []


def test_expense_without_description_rejected(session):
    subcategory = find_by_name(session, Subcategory, "Supermercato")
    day = date(2026, 12, 26)
    session.add(Expense(occurred_on=day, amount=D(1), person=REFERENCE, subcategory=subcategory))
    with pytest.raises(IntegrityError, match="description"):
        session.commit()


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
