"""Tables, share calculation, balance and first-start seeding."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

import yaml
from sqlalchemy import (
    CheckConstraint,
    ColumnElement,
    Computed,
    Connection,
    Engine,
    ForeignKey,
    Numeric,
    String,
    case,
    create_engine,
    event,
    func,
    inspect,
    select,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Mapper,
    Session,
    mapped_column,
    relationship,
)

from expense_bot.config import OTHER, REFERENCE, Settings

Kind = Literal["shared", "personal"]
SHARED: Kind = "shared"
PERSONAL: Kind = "personal"
CENT = Decimal("0.01")
MONEY = Numeric(10, 2)
MAX_AMOUNT = 10**8  # what a MONEY column can hold
FACTOR = Numeric(5, 4)
FACTOR_STEP = Decimal("0.0001")  # the smallest step a FACTOR column can hold
FACTOR_RANGE = "share_factor BETWEEN 0 AND 1"
# With these factors the payer bears the whole expense, which makes it personal.
PERSONAL_FACTOR: dict[str, Decimal] = {REFERENCE: Decimal(1), OTHER: Decimal(0)}
KNOWN_PERSON = f"person IN ('{REFERENCE}', '{OTHER}')"

# The same half-up rounding as split_amount, in whole cents because SQLite rounds floats.
SHARE_REFERENCE = (
    "(CAST(ROUND(amount * 100) AS INTEGER) * CAST(ROUND(share_factor * 10000) AS INTEGER)"
    " + 5000) / 10000 / 100.0"
)


class Base(DeclarativeBase):
    """Base class of all tables."""


class Named:
    """Columns of the tables whose rows are shown by name."""

    name: Mapped[str] = mapped_column(String(100))
    emoji: Mapped[str] = mapped_column(String(16), default="")

    def __str__(self) -> str:
        """Return the name, as shown in the admin page."""
        return self.name


class Category(Named, Base):
    """A group of subcategories that are split in the same way.

    The share factor is the part the reference person owes, from 0 to 1.
    """

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    share_factor: Mapped[Decimal] = mapped_column(FACTOR)
    subcategories: Mapped[list["Subcategory"]] = relationship(
        back_populates="category", passive_deletes="all"
    )

    __table_args__ = (CheckConstraint(FACTOR_RANGE, "factor_in_range"),)


class Subcategory(Named, Base):
    """The label given to an expense."""

    __tablename__ = "subcategories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    category: Mapped[Category] = relationship(back_populates="subcategories")
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="subcategory", passive_deletes="all"
    )


class Entry:
    """Columns that expenses and paybacks have in common.

    The person is a role, "reference" or "other". The settings say who that is.
    """

    id: Mapped[int] = mapped_column(primary_key=True, sort_order=-1)
    occurred_on: Mapped[date]
    amount: Mapped[Decimal] = mapped_column(MONEY)
    person: Mapped[str] = mapped_column(String(9), active_history=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Expense(Entry, Base):
    """A shared or personal expense.

    It keeps the share factor of its day. SQLite calculates the shares when they are read.
    It is personal when the person who paid bears all of it.
    """

    __tablename__ = "expenses"

    description: Mapped[str] = mapped_column(String(200), default="")
    subcategory_id: Mapped[int] = mapped_column(ForeignKey("subcategories.id"))
    subcategory: Mapped[Subcategory] = relationship(back_populates="expenses")
    share_factor: Mapped[Decimal] = mapped_column(FACTOR)
    share_reference: Mapped[Decimal] = mapped_column(
        MONEY, Computed(SHARE_REFERENCE, persisted=False)
    )
    share_other: Mapped[Decimal] = mapped_column(
        MONEY, Computed("ROUND(amount - share_reference, 2)", persisted=False)
    )

    __table_args__ = (
        CheckConstraint("amount > 0", "expense_amount_positive"),
        CheckConstraint(FACTOR_RANGE, "expense_factor_in_range"),
        CheckConstraint(KNOWN_PERSON, "known_expense_person"),
    )

    @hybrid_property
    def is_personal(self) -> bool:
        """Whether the person who paid bears all of it. Works in queries too."""
        return self.share_factor == PERSONAL_FACTOR.get(self.person)

    @is_personal.inplace.expression
    @classmethod
    def _is_personal_in_sql(cls) -> ColumnElement[bool]:
        return cls.share_factor == case(PERSONAL_FACTOR, value=cls.person)

    @property
    def balance_change(self) -> Decimal:
        """What this adds to the balance: the part of the person who did not pay."""
        return self.share_other if self.person == REFERENCE else -self.share_reference


class Settlement(Entry, Base):
    """Money one person gave back to the other."""

    __tablename__ = "settlements"

    __table_args__ = (
        CheckConstraint("amount > 0", "settlement_amount_positive"),
        CheckConstraint(KNOWN_PERSON, "known_settlement_person"),
    )

    @property
    def balance_change(self) -> Decimal:
        """What this adds to the balance."""
        return self.amount if self.person == REFERENCE else -self.amount


def find_by_name[T: Named](session: Session, table: type[T], name: str) -> T:
    """Return the row with exactly this name, which must exist."""
    return session.scalars(select(table).filter_by(name=name)).one()


def to_money(amount: Decimal | float) -> Decimal:
    """Round an amount half-up to the cent."""
    return Decimal(str(amount)).quantize(CENT, ROUND_HALF_UP)


def split_amount(amount: Decimal, factor: Decimal) -> tuple[Decimal, Decimal]:
    """Split an amount between the two people.

    Parameters
    ----------
    amount : Decimal
        The total.
    factor : Decimal
        The part the reference person owes, from 0 to 1.

    Returns
    -------
    tuple[Decimal, Decimal]
        The reference person's share, rounded half-up to the cent, and the other person's
        exact remainder.
    """
    share = to_money(amount * factor)
    return share, amount - share


@event.listens_for(Expense, "before_insert")
@event.listens_for(Expense, "before_update")
def _set_share_factor(_: Mapper[Any], connection: Connection, expense: Expense) -> None:
    """Copy the factor of the category, so changing it later keeps old expenses as they are.

    A factor given by hand stays. A personal expense stays personal when its subcategory or the
    person who paid changes.
    """
    expense.amount = to_money(expense.amount)
    fields = inspect(expense).attrs
    if expense.share_factor is not None:
        if fields.share_factor.history.has_changes():
            expense.share_factor = expense.share_factor.quantize(FACTOR_STEP, ROUND_HALF_UP)
            return
        old_person = next(iter(fields.person.history.deleted or ()), expense.person)
        if expense.share_factor == PERSONAL_FACTOR[old_person]:
            expense.share_factor = PERSONAL_FACTOR[expense.person]
            return
    if expense.share_factor is None or fields.subcategory_id.history.has_changes():
        expense.share_factor = connection.execute(
            select(Category.share_factor)
            .join(Subcategory)
            .where(Subcategory.id == expense.subcategory_id)
        ).scalar_one()


def compute_balance(session: Session, before: date | None = None) -> Decimal:
    """Compute what the other person owes the reference person. Negative means the opposite.

    Personal expenses add nothing, because nobody owes a part of them.

    Parameters
    ----------
    session : Session
        Reads the expenses database.
    before : date or None
        Count only what happened before this day. None counts everything.

    Returns
    -------
    Decimal
        The balance.
    """
    entries = [*session.scalars(select(Expense)), *session.scalars(select(Settlement))]
    return sum(
        (e.balance_change for e in entries if before is None or e.occurred_on < before),
        Decimal(0),
    )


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
    # Errors are logged, and must not show amounts and descriptions.
    engine = create_engine(f"sqlite:///{settings.app.expenses_db}", hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _configure(connection: Any, _: Any) -> None:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")

    return engine


@contextmanager
def open_snapshot(engine: Engine) -> Generator[Session]:
    """Read in one transaction, so an edit on the admin page cannot fall between two reads."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        yield session


def init_db(engine: Engine, settings: Settings) -> None:
    """Create the tables, and load starter categories if there are none.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the folder that contains ``seed.yaml``.

    Raises
    ------
    SystemExit
        If the file was made by an older version, whose table cannot store new expenses.
    """
    Base.metadata.create_all(engine)
    if "kind" in {column["name"] for column in inspect(engine).get_columns("expenses")}:
        raise SystemExit(
            f"{settings.app.expenses_db} was made by an older version, with a kind column in "
            "expenses. Convert it, or delete it if it has no real data."
        )
    with Session(engine) as session, session.begin():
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
