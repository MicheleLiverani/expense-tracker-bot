"""Tools the agent can call, and the checks made before a write reaches a person."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path
from tempfile import mkdtemp
from typing import Annotated, Any

from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool
from pydantic import Field, StringConstraints, ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.agent.queries import run_query
from expense_bot.config import Settings, Texts
from expense_bot.db import (
    MAX_AMOUNT,
    PERSONAL,
    PERSONAL_FACTOR,
    SHARED,
    Category,
    Expense,
    Kind,
    Settlement,
    Subcategory,
    compute_balance,
    find_by_name,
    to_money,
)
from expense_bot.reports.excel import build_personal_report, build_shared_report
from expense_bot.reports.tables import (
    Table,
    build_category_table,
    build_expense_table,
    build_trend_table,
)

_READ_ANYWHERE = frozenset(
    {
        "get_balance",
        "query_expenses",
        "show_category_totals",
        "show_expenses",
        "show_monthly_trend",
    }
)
READ_TOOLS_BY_KIND: dict[Kind, frozenset[str]] = {
    SHARED: _READ_ANYWHERE | {"export_shared_report"},
    PERSONAL: _READ_ANYWHERE | {"export_personal_report"},
}
WRITE_TOOLS_BY_KIND: dict[Kind, frozenset[str]] = {
    SHARED: frozenset({"add_shared_expense", "add_settlement"}),
    PERSONAL: frozenset({"add_personal_expense"}),
}
WRITE_TOOLS = frozenset[str]().union(*WRITE_TOOLS_BY_KIND.values())

Amount = Annotated[
    float, Field(ge=0.01, lt=MAX_AMOUNT, allow_inf_nan=False, description="Total, as a number")
]
Subcat = Annotated[str, Field(description="Exact name from the list of subcategories")]
Payer = Annotated[str, Field(description="Name of the person who paid")]
Day = Annotated[date, Field(description="YYYY-MM-DD")]
Since = Annotated[
    Day | None, Field(description="First day, included. Default: the 1st of the month of until")
]
Until = Annotated[Day | None, Field(description="Last day, included. Default: today")]
Scope = Annotated[
    str, Field(description="'shared', or the name of a person for their personal expenses")
]
Description = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    Field(description="Shop, or else what was paid for, in the words of the message"),
]


@dataclass(frozen=True)
class ChatContext:
    """Where a message comes from. Set by the bot, never by the model.

    Parameters
    ----------
    chat_id : int
        Telegram chat id.
    kind : {"shared", "personal"}
        Kind of expense this chat records.
    person : str
        Name of the sender.
    today : date
        Day the message was sent, which can be before the day it is handled.
    cancelled : frozenset[str]
        Tool calls the person has just cancelled.
    deadline : float or None
        When to stop waiting for the model, in the time of the event loop.
    """

    chat_id: int
    kind: Kind
    person: str
    today: date
    cancelled: frozenset[str] = frozenset()
    deadline: float | None = None


class InvalidCallError(Exception):
    """A tool call the model must correct. The message tells it how."""


def is_allowed(tool_name: str, kind: Kind) -> bool:
    """Tell whether a kind of chat can use a tool. A tool that is not listed is refused."""
    return tool_name in READ_TOOLS_BY_KIND[kind] | WRITE_TOOLS_BY_KIND[kind]


def _choose_period(today: date, since: date | None, until: date | None) -> tuple[date, date]:
    """Fill in the days the model left out, and refuse a period that ends before it starts."""
    last = until or today
    first = since or last.replace(day=1)
    if first > last:
        raise InvalidCallError(f"The period starts on {first}, after its last day, {last}")
    return first, last


def _export_report(
    build: Callable[[date, date], Path | None], today: date, since: date | None, until: date | None
) -> tuple[str, str | None]:
    """Build a report, and return what to tell the model and the file to send, if any."""
    first, last = _choose_period(today, since, until)
    path = build(first, last)
    if path is None:
        return f"Nothing to report from {first} to {last}, both included. No file was sent.", None
    return f"The file from {first} to {last}, both included, is being sent.", str(path)


def _send_table(
    table: Table | None, period: tuple[date, date] | None = None
) -> tuple[str, str | None]:
    """Write a table to a file, and return what to tell the model and the file, if any."""
    # The model may have left the days out, and would not know which ones the answer is about.
    days = f" from {period[0]} to {period[1]}, both included" if period else ""
    if table is None:
        return f"No expenses match{days}. No table was sent.", None
    summary, html = table
    path = Path(mkdtemp()) / "table.html"
    path.write_text(html, encoding="utf-8")
    return f"The table{days} is being sent. {summary}", str(path)


def build_tools(engine: Engine, settings: Settings, texts: Texts) -> list[BaseTool]:
    """Build the tools for every kind of chat.

    The write tools expect arguments that went through `check_write`.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives people, currency and limits.
    texts : Texts
        Used by the Excel reports and the tables.

    Returns
    -------
    list[BaseTool]
        Write tools first, then read tools.
    """

    def get_owner(scope: str) -> str | None:
        valid = [SHARED, *settings.people.names]
        if scope not in valid:
            raise InvalidCallError(f"Unknown scope. Use one of: {', '.join(valid)}")
        return None if scope == SHARED else scope

    def save_expense(
        person: str,
        amount: float,
        subcategory: str,
        occurred_on: date,
        description: str,
        personal: bool = False,
    ) -> str:
        role = settings.people.get_role(person)
        with Session(engine) as session, session.begin():
            session.add(
                Expense(
                    person=role,
                    amount=to_money(amount),
                    subcategory=find_by_name(session, Subcategory, subcategory),
                    occurred_on=occurred_on,
                    description=description,
                    # None takes the factor of the category.
                    share_factor=PERSONAL_FACTOR[role] if personal else None,
                )
            )
        return "Saved"

    @tool
    def add_shared_expense(
        amount: Amount,
        subcategory: Subcat,
        payer: Payer,
        occurred_on: Day,
        description: Description,
    ) -> str:
        """Propose a new shared expense. A person approves it before it is saved."""
        return save_expense(payer, amount, subcategory, occurred_on, description)

    @tool
    def add_personal_expense(
        amount: Amount,
        subcategory: Subcat,
        occurred_on: Day,
        description: Description,
        runtime: ToolRuntime[ChatContext],
    ) -> str:
        """Propose a new personal expense of the sender. They approve it before it is saved."""
        person = runtime.context.person
        return save_expense(person, amount, subcategory, occurred_on, description, personal=True)

    @tool
    def add_settlement(
        payer: Annotated[str, Field(description="Name of the person who gives the money back")],
        amount: Amount,
        occurred_on: Day,
    ) -> str:
        """Propose a payback: money one person gives to the other. It is not an expense."""
        with Session(engine) as session, session.begin():
            session.add(
                Settlement(
                    person=settings.people.get_role(payer),
                    amount=to_money(amount),
                    occurred_on=occurred_on,
                )
            )
        return "Saved"

    @tool
    def get_balance() -> str:
        """Tell who owes whom now, from all the shared expenses and paybacks."""
        reference, other = settings.people.names
        with Session(engine) as session:
            balance = compute_balance(session)
        if not balance:
            return "Nobody owes anything"
        debtor, creditor = (other, reference) if balance > 0 else (reference, other)
        return f"{debtor} owes {creditor} {abs(balance):.2f} {settings.locale.currency}"

    @tool
    def query_expenses(
        sql: Annotated[str, Field(description="One SQLite SELECT statement")],
    ) -> str:
        """Read the expenses database, to answer questions that no other tool answers."""
        return run_query(settings, sql)

    @tool(response_format="content_and_artifact")
    def export_shared_report(
        runtime: ToolRuntime[ChatContext], since: Since = None, until: Until = None
    ) -> tuple[str, str | None]:
        """Send the Excel file with shared expenses and paybacks of a period.

        It also has what each person owes and paid in the period, and the balance at its start
        and at its end.
        """
        build = partial(build_shared_report, engine, settings, texts)
        return _export_report(build, runtime.context.today, since, until)

    @tool(response_format="content_and_artifact")
    def export_personal_report(
        runtime: ToolRuntime[ChatContext], since: Since = None, until: Until = None
    ) -> tuple[str, str | None]:
        """Send the Excel file with every expense the sender bears in a period.

        It has their personal expenses and their share of the shared ones, whoever paid. It has no
        paybacks and no balance.
        """
        build = partial(build_personal_report, engine, settings, texts, runtime.context.person)
        return _export_report(build, runtime.context.today, since, until)

    @tool(response_format="content_and_artifact")
    def show_category_totals(
        scope: Scope, runtime: ToolRuntime[ChatContext], since: Since = None, until: Until = None
    ) -> tuple[str, str | None]:
        """Send a table with the spending of a period, by category and subcategory."""
        first, last = _choose_period(runtime.context.today, since, until)
        owner = get_owner(scope)
        table = build_category_table(engine, settings, texts, owner, first, last)
        return _send_table(table, (first, last))

    @tool(response_format="content_and_artifact")
    def show_monthly_trend(
        scope: Scope,
        runtime: ToolRuntime[ChatContext],
        months: Annotated[
            int, Field(description="How many months, from 2 to 12, this one included")
        ] = 6,
    ) -> tuple[str, str | None]:
        """Send a table with the spending of each of the last months, and their average."""
        if not 2 <= months <= 12:
            raise InvalidCallError("months must be from 2 to 12")
        today = runtime.context.today
        owner = get_owner(scope)
        return _send_table(build_trend_table(engine, settings, texts, owner, today, months))

    @tool(response_format="content_and_artifact")
    def show_expenses(
        scope: Scope,
        runtime: ToolRuntime[ChatContext],
        since: Since = None,
        until: Until = None,
        category: Annotated[
            str | None, Field(description="Exact name of the only category or subcategory")
        ] = None,
    ) -> tuple[str, str | None]:
        """Send a table with the expenses of a period one by one, and their total."""
        first, last = _choose_period(runtime.context.today, since, until)
        if category:
            with Session(engine) as session:
                valid = [
                    n for t in (Category, Subcategory) for n in session.scalars(select(t.name))
                ]
            if category not in valid:
                raise InvalidCallError(f"Unknown category. Use one of: {'; '.join(valid)}")
        owner = get_owner(scope)
        table = build_expense_table(engine, settings, texts, owner, first, last, category or None)
        return _send_table(table, (first, last))

    return [
        add_shared_expense,
        add_settlement,
        add_personal_expense,
        get_balance,
        query_expenses,
        export_shared_report,
        export_personal_report,
        show_category_totals,
        show_monthly_trend,
        show_expenses,
    ]


def check_write(
    engine: Engine, settings: Settings, tool: BaseTool, args: dict[str, Any]
) -> dict[str, Any]:
    """Check a write before a person sees it.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people.
    tool : BaseTool
        One of the write tools.
    args : dict[str, Any]
        Arguments written by the model.

    Returns
    -------
    dict[str, Any]
        Cleaned arguments.

    Raises
    ------
    InvalidCallError
        When the model must correct something.
    """
    schema: Any = tool.tool_call_schema
    try:
        clean = schema.model_validate(args).model_dump(mode="json", exclude_none=True)
    except ValidationError as error:
        problems = [f"{e['loc'][0]}: {e['msg']}" for e in error.errors()]
        raise InvalidCallError("Invalid arguments. " + "; ".join(problems)) from error

    if "description" in clean:
        clean["description"] = " ".join(clean["description"].split())
    names = settings.people.names
    if clean.get("payer", names[0]) not in names:
        raise InvalidCallError(f"Unknown payer. Use one of: {', '.join(names)}")

    if "subcategory" in clean:
        with Session(engine) as session:
            valid = session.scalars(select(Subcategory.name)).all()
        if clean["subcategory"] not in valid:
            raise InvalidCallError(f"Unknown subcategory. Use one of: {'; '.join(valid)}")
    return clean
