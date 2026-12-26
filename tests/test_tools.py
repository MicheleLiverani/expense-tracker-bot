from datetime import date
from decimal import Decimal

import pytest
from langchain.tools import ToolRuntime
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from expense_bot.db import Expense, Settlement, Subcategory
from expense_bot.tools import (
    WRITE_TOOLS,
    ChatContext,
    InvalidWrite,
    build_tools,
    check_write,
)

GROUP = ChatContext("shared", "Anna")
ANNA = ChatContext("personal", "Anna")
BRUNO = ChatContext("personal", "Bruno")
NEW = {"amount": 20, "subcategory": "Supermercato", "occurred_on": "2026-12-26"}
SHARED = NEW | {"payer": "Bruno"}


@pytest.fixture
def tools(engine, settings, texts):
    def _tools(ctx):
        return {tool.name: tool for tool in build_tools(engine, settings, texts, ctx.kind)}

    return _tools


@pytest.fixture
def run(tools):
    def _run(ctx, name, **args):
        runtime = ToolRuntime(
            state={},
            context=ctx,
            config={},
            stream_writer=lambda _: None,
            tool_call_id="call",
            store=None,
        )
        call = {"type": "tool_call", "id": "call", "name": name, "args": args}
        tool = tools(ctx)[name]
        if "runtime" in tool.get_input_schema().model_fields:
            call["args"] = args | {"runtime": runtime}
        return tool.invoke(call)

    return _run


@pytest.fixture
def check(engine, settings, tools):
    def _check(ctx, name, **args):
        return check_write(engine, settings, ctx, tools(ctx)[name], args)

    return _check


@pytest.fixture
def rows(engine):
    def _rows(table=Expense):
        with Session(engine, expire_on_commit=False) as session:
            found = session.scalars(select(table)).all()
            for row in found:
                if hasattr(row, "person"):
                    row.person.name  # noqa: B018 - load it before the session closes
            return found

    return _rows


def test_toolsets(tools):
    read = {"get_balance", "query_expenses", "export_report"}
    assert set(tools(GROUP)) == read | {"add_shared_expense", "edit_expense", "add_settlement"}
    assert set(tools(ANNA)) == read | {"add_personal_expense", "edit_expense"}
    assert (set(tools(GROUP)) | set(tools(ANNA))) - read == WRITE_TOOLS


def test_model_cannot_see_the_context(tools):
    for ctx in (GROUP, ANNA):
        for tool in tools(ctx).values():
            assert "runtime" not in tool.tool_call_schema.model_fields


def test_add_shared(run, rows):
    result = run(GROUP, "add_shared_expense", **SHARED, description="Eurospin")
    assert result.status == "success"
    (saved,) = rows()
    assert (saved.kind, saved.person.name, saved.currency) == ("shared", "Bruno", "EUR")
    assert (saved.amount, saved.share_a) == (Decimal("20.00"), Decimal("12.80"))
    assert (saved.description, saved.occurred_on) == ("Eurospin", date(2026, 12, 26))


def test_add_personal_owner_from_context(run, rows):
    run(BRUNO, "add_personal_expense", **NEW)
    (saved,) = rows()
    assert (saved.kind, saved.person.name, saved.share_a) == ("personal", "Bruno", None)


def test_edit_changes_only_given_fields(run, rows, add):
    run(GROUP, "edit_expense", expense_id=add(), amount=45, subcategory="Ristoranti e Bar")
    (saved,) = rows()
    assert (saved.amount, saved.share_a) == (Decimal("45.00"), Decimal("22.50"))
    assert (saved.description, saved.person.name, saved.currency) == ("Eurospin", "Anna", "EUR")


def test_edit_can_clear_description(run, rows, add):
    run(GROUP, "edit_expense", expense_id=add(), description="")
    assert rows()[0].description == ""


def test_settlement(run, rows):
    run(GROUP, "add_settlement", payer="Bruno", amount=100, occurred_on="2026-12-26")
    (saved,) = rows(Settlement)
    assert (saved.person.name, saved.amount, saved.currency) == ("Bruno", Decimal("100.00"), "EUR")


def test_database_failure_is_error_message(run, rows, monkeypatch):
    def broken(*_):
        raise OperationalError("insert", {}, Exception("disk full"))

    monkeypatch.setattr(Session, "flush", broken)
    result = run(GROUP, "add_shared_expense", **SHARED)
    assert result.status == "error"
    monkeypatch.undo()
    assert rows() == []


def test_get_balance(run, add):
    assert "Nobody" in run(GROUP, "get_balance").content
    add()
    assert run(ANNA, "get_balance").content == "Bruno owes Anna 7.20 EUR"
    add(person="Bruno", currency="USD")
    assert "Anna owes Bruno 12.80 USD" in run(GROUP, "get_balance").content


def test_query(run, add):
    add()
    assert "Eurospin" in run(ANNA, "query_expenses", sql="SELECT description FROM expenses").content


def test_report_tool(run, add):
    period = {"since": "2026-12-01", "until": "2026-12-31"}
    assert run(GROUP, "export_report", **period).artifact is None
    add()
    path = run(ANNA, "export_report", **period).artifact
    assert path.endswith(".xlsx")


def test_check_cleans_arguments(check):
    assert check(GROUP, "add_shared_expense", **SHARED, extra="x") == {
        "amount": 20.0,
        "subcategory": "Supermercato",
        "payer": "Bruno",
        "occurred_on": "2026-12-26",
        "description": "",
        "currency": "EUR",
    }


def test_check_lists_valid_subcategories(check, rows):
    with pytest.raises(InvalidWrite) as error:
        check(GROUP, "add_shared_expense", **SHARED | {"subcategory": "Pizza"})
    assert all(sub.name in str(error.value) for sub in rows(Subcategory))


def test_check_lists_people(check):
    for name in ("add_shared_expense", "add_settlement"):
        with pytest.raises(InvalidWrite, match="Anna.*Bruno"):
            check(GROUP, name, **SHARED | {"payer": "Carla"})


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"amount": 0}, "amount"),
        ({"amount": -1}, "amount"),
        ({"amount": float("nan")}, "amount"),
        ({"amount": 0.001}, "amount"),
        ({"amount": "tanto"}, "amount"),
        ({"occurred_on": "2026-02-31"}, "occurred_on"),
        ({"currency": "euro"}, "currency"),
        ({"description": "x" * 201}, "description"),
    ],
)
def test_check_names_the_bad_field(check, bad, message):
    with pytest.raises(InvalidWrite, match=message):
        check(GROUP, "add_shared_expense", **SHARED | bad)


def test_check_requires_date(check):
    with pytest.raises(InvalidWrite, match="occurred_on"):
        check(ANNA, "add_personal_expense", amount=5, subcategory="Hobby")


def test_check_edit_scope(check, add):
    shared, personal = add(), add(kind="personal", person="Anna")
    assert check(GROUP, "edit_expense", expense_id=shared, amount=5)["amount"] == 5
    assert check(ANNA, "edit_expense", expense_id=personal, amount=5)["amount"] == 5
    for ctx, expense_id in ((ANNA, shared), (BRUNO, personal), (GROUP, personal)):
        with pytest.raises(InvalidWrite, match="cannot be edited"):
            check(ctx, "edit_expense", expense_id=expense_id, amount=5)
    with pytest.raises(InvalidWrite, match="id"):
        check(GROUP, "edit_expense", expense_id=999, amount=5)


def test_check_edit_needs_a_change(check, add):
    shared, personal = add(), add(kind="personal")
    for args in ({}, {"amount": 20, "payer": "Anna", "occurred_on": "2026-12-26"}):
        with pytest.raises(InvalidWrite, match="Nothing"):
            check(GROUP, "edit_expense", expense_id=shared, **args)
    with pytest.raises(InvalidWrite, match="payer"):
        check(ANNA, "edit_expense", expense_id=personal, payer="Bruno")
