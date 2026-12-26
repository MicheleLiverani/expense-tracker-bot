"""Tables, share calculation, balance and first-start seeding."""

from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import yaml
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Connection,
    Engine,
    ForeignKey,
    Numeric,
    String,
    create_engine,
    event,
    func,
    inspect,
    select,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Mapper,
    Session,
    mapped_column,
    relationship,
)

from expense_bot.config import Settings

SHARED = "shared"
PERSONAL = "personal"
PERSON_A = 1  # id of the reference person
PERSON_B = 2
CENT = Decimal("0.01")
MONEY = Numeric(10, 2)
MAX_AMOUNT = 10**8  # what a MONEY column can hold
FACTOR = Numeric(5, 4)


class Base(DeclarativeBase):
    """Base class of all tables."""


class Person(Base):
    """One of the two people, copied from the settings at every start."""

    __tablename__ = "people"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(100))
    emoji: Mapped[str] = mapped_column(String(16))

    def __str__(self) -> str:
        """Return the name, as shown in the admin page."""
        return self.name


class Category(Base):
    """A group of subcategories that are split in the same way."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    emoji: Mapped[str] = mapped_column(String(16), default="")
    share_factor: Mapped[Decimal] = mapped_column(FACTOR)
    subcategories: Mapped[list["Subcategory"]] = relationship(
        back_populates="category", passive_deletes="all"
    )

    __table_args__ = (CheckConstraint("share_factor BETWEEN 0 AND 1", "factor_in_range"),)

    def __str__(self) -> str:
        """Return the name, as shown in the admin page."""
        return self.name


class Subcategory(Base):
    """The label given to an expense."""

    __tablename__ = "subcategories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    emoji: Mapped[str] = mapped_column(String(16), default="")
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    category: Mapped[Category] = relationship(back_populates="subcategories")
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="subcategory", passive_deletes="all"
    )

    def __str__(self) -> str:
        """Return the name, as shown in the admin page."""
        return self.name


class Expense(Base):
    """A shared or personal expense. The share columns are always computed."""

    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    occurred_on: Mapped[date]
    description: Mapped[str] = mapped_column(String(200), default="")
    amount: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3))
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    person: Mapped[Person] = relationship()
    subcategory_id: Mapped[int] = mapped_column(ForeignKey("subcategories.id"))
    subcategory: Mapped[Subcategory] = relationship(back_populates="expenses")
    share_factor: Mapped[Decimal | None] = mapped_column(FACTOR)
    share_a: Mapped[Decimal | None] = mapped_column(MONEY)
    share_b: Mapped[Decimal | None] = mapped_column(MONEY)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("amount > 0", "expense_amount_positive"),
        CheckConstraint(f"kind IN ('{SHARED}', '{PERSONAL}')", "known_kind"),
    )


class Settlement(Base):
    """Money one person gave back to the other."""

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(primary_key=True)
    occurred_on: Mapped[date]
    amount: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3))
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    person: Mapped[Person] = relationship()
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("amount > 0", "settlement_amount_positive"),)


def split_amount(amount: Decimal, factor: Decimal) -> tuple[Decimal, Decimal]:
    """Split an amount between the two people.

    Parameters
    ----------
    amount : Decimal
        The total.
    factor : Decimal
        The part person A owes, from 0 to 1.

    Returns
    -------
    tuple[Decimal, Decimal]
        A's share, rounded half-up to the cent, and B's exact remainder.
    """
    share_a = (amount * factor).quantize(CENT, ROUND_HALF_UP)
    return share_a, amount - share_a


@event.listens_for(Expense, "before_insert")
@event.listens_for(Expense, "before_update")
def _compute_shares(_: Mapper[Any], connection: Connection, expense: Expense) -> None:
    """Keep the shares in line with the amount, whoever writes the expense."""
    if expense.kind != SHARED:
        expense.share_factor = expense.share_a = expense.share_b = None
        return
    moved = inspect(expense).attrs.subcategory_id.history.has_changes()
    factor = expense.share_factor
    if factor is None or moved:
        factor = connection.execute(
            select(Category.share_factor)
            .join(Subcategory)
            .where(Subcategory.id == expense.subcategory_id)
        ).scalar_one()
    expense.amount = Decimal(expense.amount).quantize(CENT, ROUND_HALF_UP)
    expense.share_factor = factor
    expense.share_a, expense.share_b = split_amount(expense.amount, factor)


def compute_balances(session: Session) -> dict[str, Decimal]:
    """Compute who owes whom, for each currency.

    Parameters
    ----------
    session : Session
        Open database session.

    Returns
    -------
    dict[str, Decimal]
        Positive when B owes A, negative when A owes B. Settled currencies are left out.
    """
    totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    for expense in session.scalars(select(Expense).filter_by(kind=SHARED)):
        owed = expense.share_b if expense.person_id == PERSON_A else -(expense.share_a or 0)
        totals[expense.currency] += owed or 0
    for payback in session.scalars(select(Settlement)):
        totals[payback.currency] += (
            payback.amount if payback.person_id == PERSON_A else -payback.amount
        )
    return {currency: total for currency, total in sorted(totals.items()) if total}


def make_engine(settings: Settings) -> Engine:
    """Open the expenses database.

    Parameters
    ----------
    settings : Settings
        Gives the file path.

    Returns
    -------
    Engine
        Engine whose connections enforce foreign keys and use WAL mode.
    """
    engine = create_engine(f"sqlite:///{settings.app.expenses_db}")

    @event.listens_for(engine, "connect")
    def _configure(connection: Any, _: Any) -> None:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")

    return engine


def init_db(engine: Engine, settings: Settings) -> None:
    """Create the tables, update the people, and load starter categories if there are none.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people and the folder that contains ``seed.yaml``.
    """
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        for row_id, person in ((PERSON_A, settings.people.a), (PERSON_B, settings.people.b)):
            session.merge(
                Person(id=row_id, telegram_id=person.id, name=person.name, emoji=person.emoji)
            )
        if session.scalar(select(func.count()).select_from(Category)):
            return
        seed = yaml.safe_load((settings.app.config_dir / "seed.yaml").read_text(encoding="utf-8"))
        session.add_all(
            Category(
                name=item["category"],
                emoji=item["emoji"],
                share_factor=Decimal(str(item["share_factor"])),
                subcategories=[Subcategory(**sub) for sub in item["subcategories"]],
            )
            for item in seed["categories"]
        )


def main() -> None:
    """Prepare the database before the bot and the admin page start."""
    settings = Settings.from_env()
    init_db(make_engine(settings), settings)


if __name__ == "__main__":
    main()
