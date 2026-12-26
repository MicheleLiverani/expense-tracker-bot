"""Tools the agent can call, and the checks made before a write reaches a person."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool
from pydantic import Field, ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import Settings, Texts
from expense_bot.db import (
    CENT,
    MAX_AMOUNT,
    PERSONAL,
    SHARED,
    Expense,
    Person,
    Settlement,
    Subcategory,
    compute_balances,
)
from expense_bot.queries import run_query
from expense_bot.report import build_report

WRITE_TOOLS = frozenset({"add_shared_expense", "add_personal_expense", "add_settlement"})

Amount = Annotated[
    float, Field(gt=0, lt=MAX_AMOUNT, allow_inf_nan=False, description="Total, as a number")
]
Subcat = Annotated[str, Field(description="Exact name from the list of subcategories")]
Payer = Annotated[str, Field(description="Name of the person who paid")]
Day = Annotated[date, Field(description="YYYY-MM-DD")]
Description = Annotated[str, Field(max_length=200, description="Shop or short label")]
Currency = Annotated[str, Field(pattern="^[A-Z]{3}$", description="Code such as USD")]


@dataclass(frozen=True)
class ChatContext:
    """Where a message comes from. Set by the bot, never by the model.

    Parameters
    ----------
    kind : {"shared", "personal"}
        Kind of expense this chat records.
    person : str
        Name of the sender.
    today : date
        Day the message was sent, which can be before the day it is handled.
    cancelled : frozenset[str]
        Tool calls the person has just cancelled.
    """

    kind: Literal["shared", "personal"]
    person: str
    today: date
    cancelled: frozenset[str] = frozenset()


class InvalidWrite(Exception):
    """A write the model must correct. The message tells it how."""


def to_money(amount: float) -> Decimal:
    """Convert an amount from the model to cents precision."""
    return Decimal(str(amount)).quantize(CENT, ROUND_HALF_UP)


def find_subcategory(session: Session, name: str) -> Subcategory | None:
    """Return the subcategory with exactly this name."""
    return session.scalars(select(Subcategory).filter_by(name=name)).one_or_none()


def find_person(session: Session, name: str) -> Person:
    """Return the person with this name, which must exist."""
    return session.scalars(select(Person).filter_by(name=name)).one()


def build_tools(
    engine: Engine, settings: Settings, texts: Texts, kind: Literal["shared", "personal"]
) -> list[BaseTool]:
    """Build the tools for one kind of chat.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives people, currency and limits.
    texts : Texts
        Used by the Excel report.
    kind : {"shared", "personal"}
        Kind of chat.

    Returns
    -------
    list[BaseTool]
        Write tools first, then read tools.
    """
    default_currency = settings.locale.currency

    def save_expense(
        kind: str,
        person: str,
        amount: float,
        subcategory: str,
        occurred_on: date,
        description: str,
        currency: str | None,
    ) -> str:
        with Session(engine) as session, session.begin():
            expense = Expense(
                kind=kind,
                person=find_person(session, person),
                amount=to_money(amount),
                subcategory=find_subcategory(session, subcategory),
                occurred_on=occurred_on,
                description=description,
                currency=currency or default_currency,
            )
            session.add(expense)
            session.flush()
            return f"Saved with id {expense.id}"

    @tool
    def add_shared_expense(
        amount: Amount,
        subcategory: Subcat,
        payer: Payer,
        occurred_on: Day,
        description: Description = "",
        currency: Currency | None = None,
    ) -> str:
        """Propose a new shared expense. A person approves it before it is saved."""
        return save_expense(SHARED, payer, amount, subcategory, occurred_on, description, currency)

    @tool
    def add_personal_expense(
        amount: Amount,
        subcategory: Subcat,
        occurred_on: Day,
        runtime: ToolRuntime[ChatContext],
        description: Description = "",
        currency: Currency | None = None,
    ) -> str:
        """Propose a new personal expense of the sender. They approve it before it is saved."""
        person = runtime.context.person
        return save_expense(
            PERSONAL, person, amount, subcategory, occurred_on, description, currency
        )

    @tool
    def add_settlement(
        payer: Annotated[str, Field(description="Name of the person who gives the money back")],
        amount: Amount,
        occurred_on: Day,
        currency: Currency | None = None,
    ) -> str:
        """Propose a payback from one person to the other. It is not an expense."""
        with Session(engine) as session, session.begin():
            session.add(
                Settlement(
                    person=find_person(session, payer),
                    amount=to_money(amount),
                    occurred_on=occurred_on,
                    currency=currency or default_currency,
                )
            )
        return "Saved"

    @tool
    def get_balance() -> str:
        """Tell who owes whom, for each currency. Only shared expenses count."""
        a, b = settings.people.names
        with Session(engine) as session:
            totals = compute_balances(session)
        lines = [
            f"{b} owes {a} {total:.2f} {currency}"
            if total > 0
            else f"{a} owes {b} {-total:.2f} {currency}"
            for currency, total in totals.items()
        ]
        return "\n".join(lines) or "Nobody owes anything"

    @tool
    def query_expenses(
        sql: Annotated[str, Field(description="One SQLite SELECT statement")],
    ) -> str:
        """Read the expenses database, to answer questions."""
        return run_query(settings, sql)

    @tool(response_format="content_and_artifact")
    def export_report(
        runtime: ToolRuntime[ChatContext],
        since: Annotated[Day | None, Field(description="First day. Default: the 1st")] = None,
        until: Annotated[Day | None, Field(description="Last day. Default: today")] = None,
    ) -> tuple[str, str | None]:
        """Send the Excel file with shared expenses and paybacks of a period."""
        last = until or runtime.context.today
        first = since or last.replace(day=1)
        path = build_report(engine, settings, texts, first, last)
        if path is None:
            return f"No shared expenses from {first} to {last}. No file was sent.", None
        return f"The file from {first} to {last} is being sent.", str(path)

    writes: list[BaseTool] = (
        [add_shared_expense, add_settlement] if kind == SHARED else [add_personal_expense]
    )
    return [*writes, get_balance, query_expenses, export_report]


def check_write(
    engine: Engine, settings: Settings, tool: BaseTool, args: dict[str, Any]
) -> dict[str, Any]:
    """Check a write before a person sees it.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives people and the default currency.
    tool : BaseTool
        One of the write tools.
    args : dict[str, Any]
        Arguments written by the model.

    Returns
    -------
    dict[str, Any]
        Cleaned arguments, with defaults filled in.

    Raises
    ------
    InvalidWrite
        When the model must correct something.
    """
    schema: Any = tool.tool_call_schema
    try:
        clean = schema.model_validate(args).model_dump(mode="json", exclude_none=True)
    except ValidationError as error:
        problems = [f"{'.'.join(map(str, e['loc'][:1]))}: {e['msg']}" for e in error.errors()]
        raise InvalidWrite("Invalid arguments. " + "; ".join(problems)) from error

    if "description" in clean:
        clean["description"] = " ".join(clean["description"].split())
    if not to_money(clean["amount"]):
        raise InvalidWrite("Invalid arguments. amount: too small")
    names = settings.people.names
    if clean.get("payer", names[0]) not in names:
        raise InvalidWrite(f"Unknown payer. Use one of: {', '.join(names)}")

    with Session(engine) as session:
        if "subcategory" in clean and not find_subcategory(session, clean["subcategory"]):
            valid = "; ".join(session.scalars(select(Subcategory.name)))
            raise InvalidWrite(f"Unknown subcategory. Use one of: {valid}")
    return {"currency": settings.locale.currency} | clean
