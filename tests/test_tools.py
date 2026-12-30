from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from langchain.tools import ToolRuntime
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import Expense, Settlement, Subcategory
from expense_bot.tools import (
    READ_TOOLS_BY_KIND,
    WRITE_TOOLS,
    InvalidCallError,
    build_tools,
    check_write,
    is_allowed,
)
from tests.fakes import ANNA, BRUNO, GROUP

NEW = {"amount": 20, "subcategory": "Supermercato", "occurred_on": "2026-12-26"}
SHARED = NEW | {"payer": "Bruno"}


@pytest.fixture
def tools(engine, settings, texts):
    return {tool.name: tool for tool in build_tools(engine, settings, texts)}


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
        tool = tools[name]
        if "runtime" in tool.get_input_schema().model_fields:
            call["args"] = args | {"runtime": runtime}
        return tool.invoke(call)

    return _run


@pytest.fixture
def check(engine, settings, tools):
    def _check(ctx, name, **args):
        return check_write(engine, settings, tools[name], args)

    return _check


@pytest.fixture
def rows(engine):
    def _rows(table=Expense):
        with Session(engine, expire_on_commit=False) as session:
            return session.scalars(select(table)).all()

    return _rows


def test_toolsets(tools):
    assert set(tools) == WRITE_TOOLS.union(*READ_TOOLS_BY_KIND.values())
    allowed = {ctx.kind: {n for n in tools if is_allowed(n, ctx.kind)} for ctx in (GROUP, ANNA)}
    assert allowed == {
        "shared": {
            "get_balance",
            "query_expenses",
            "export_shared_report",
            "add_shared_expense",
            "add_settlement",
        },
        "personal": {
            "query_expenses",
            "export_personal_report",
            "show_balance",
            "show_category_totals",
            "show_expenses",
            "show_monthly_trend",
            "add_personal_expense",
        },
    }


@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_unlisted_tool_is_refused(ctx):
    assert not is_allowed("no_such_tool", ctx.kind)


def test_model_cannot_see_the_context(tools):
    for tool in tools.values():
        assert "runtime" not in tool.tool_call_schema.model_fields


def test_add_shared(run, rows):
    result = run(GROUP, "add_shared_expense", **SHARED, description="Eurospin")
    assert result.status == "success"
    (saved,) = rows()
    assert (saved.is_personal, saved.person) == (False, OTHER)
    assert (saved.amount, saved.share_reference) == (Decimal("20.00"), Decimal("12.80"))
    assert (saved.description, saved.occurred_on) == ("Eurospin", date(2026, 12, 26))


@pytest.mark.parametrize(("ctx", "person"), [(ANNA, REFERENCE), (BRUNO, OTHER)])
def test_add_personal_owner_from_context(run, rows, ctx, person):
    run(ctx, "add_personal_expense", **NEW)
    (saved,) = rows()
    assert (saved.is_personal, saved.person) == (True, person)


def test_settlement(run, rows):
    args = {"payer": "Bruno", "amount": 100, "occurred_on": "2026-12-26"}
    run(GROUP, "add_settlement", **args)
    (saved,) = rows(Settlement)
    assert (saved.person, saved.amount) == (OTHER, Decimal("100.00"))


def test_get_balance(run, add):
    assert "Nobody" in run(GROUP, "get_balance").content
    add()
    assert run(ANNA, "get_balance").content == "Bruno owes Anna 7.20 EUR"
    add(person=OTHER)
    assert run(GROUP, "get_balance").content == "Anna owes Bruno 5.60 EUR"


def test_query(run, add):
    add()
    assert "Eurospin" in run(ANNA, "query_expenses", sql="SELECT description FROM expenses").content


@pytest.mark.parametrize(
    ("ctx", "name", "file"),
    [
        (GROUP, "export_shared_report", "spese_condivise_2026-12-01_2026-12-26.xlsx"),
        (ANNA, "export_personal_report", "mie_spese_2026-12-01_2026-12-26.xlsx"),
    ],
)
def test_report_tools(run, add, ctx, name, file):
    result = run(ctx, name)
    assert result.artifact is None
    assert "No file was sent" in result.content
    add()
    assert Path(run(ctx, name).artifact).name == file  # from the 1st to today
    november = {"since": "2026-11-01", "until": "2026-11-30"}
    assert run(ctx, name, **november).artifact is None


@pytest.mark.parametrize(("ctx", "share"), [(ANNA, 12.8), (BRUNO, 7.2)])
def test_personal_report_is_the_one_of_the_sender(run, add, ctx, share):
    add()
    sheet = openpyxl.load_workbook(run(ctx, "export_personal_report").artifact)["EUR"]
    assert sheet["F1"].value == f"Quota {ctx.person}"
    assert sheet["F2"].value == share


@pytest.mark.parametrize("name", ["show_category_totals", "show_expenses", "show_monthly_trend"])
def test_widget_scope(run, add, name):
    add()
    add(person=OTHER, share_factor=Decimal(0), description="Regalo")
    captions = [run(ANNA, name, scope=scope).artifact["caption"] for scope in ("shared", "Bruno")]
    assert captions[0].startswith("Spese condivise")
    assert captions[1].startswith("Spese personali di Bruno")
    assert run(ANNA, name, scope="Anna").artifact is None
    with pytest.raises(InvalidCallError, match="shared, Anna, Bruno"):
        run(ANNA, name, scope="Carla")


def test_widget_period_starts_on_the_first(run, add):
    add(occurred_on=date(2026, 11, 30))
    assert run(ANNA, "show_expenses", scope="shared").artifact is None
    november = {"since": "2026-11-01", "until": "2026-11-30"}
    result = run(ANNA, "show_expenses", scope="shared", **november)
    assert result.artifact["caption"] == "Spese condivise · novembre 2026: 20,00 EUR"


@pytest.mark.parametrize("name", ["show_expenses", "show_category_totals"])
def test_widget_of_a_reversed_period_is_explained(run, name):
    with pytest.raises(InvalidCallError, match="after its last day"):
        run(ANNA, name, scope="shared", since="2026-12-20", until="2026-12-10")


def test_widget_of_one_category(run, add):
    add()
    add(subcategory="Hobby", description="Colori")
    for category in ("Supermercato", "Spesa e Alimentari"):
        html = run(ANNA, "show_expenses", scope="shared", category=category).artifact["html"]
        assert "Eurospin" in html and "Colori" not in html
    with pytest.raises(InvalidCallError, match="Spesa e Alimentari.*Supermercato"):
        run(ANNA, "show_expenses", scope="shared", category="Pizza")


@pytest.mark.parametrize("months", [1, 13])
def test_trend_explains_how_many_months(run, months):
    with pytest.raises(InvalidCallError, match="from 2 to 12"):
        run(ANNA, "show_monthly_trend", scope="shared", months=months)


def test_check_cleans_arguments(check):
    assert check(GROUP, "add_shared_expense", **SHARED, extra="x") == {
        "amount": 20.0,
        "subcategory": "Supermercato",
        "payer": "Bruno",
        "occurred_on": "2026-12-26",
        "description": "",
    }


def test_check_lists_valid_subcategories(check, rows):
    with pytest.raises(InvalidCallError) as error:
        check(GROUP, "add_shared_expense", **SHARED | {"subcategory": "Pizza"})
    assert all(sub.name in str(error.value) for sub in rows(Subcategory))


def test_check_lists_people(check):
    for name in ("add_shared_expense", "add_settlement"):
        with pytest.raises(InvalidCallError, match="Anna.*Bruno"):
            check(GROUP, name, **SHARED | {"payer": "Carla"})


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"amount": 0}, "amount"),
        ({"amount": -1}, "amount"),
        ({"amount": float("nan")}, "amount"),
        ({"amount": 0.001}, "amount"),
        ({"amount": 1e30}, "amount"),
        ({"amount": "tanto"}, "amount"),
        ({"occurred_on": "2026-02-31"}, "occurred_on"),
        ({"description": "x" * 201}, "description"),
    ],
)
def test_check_names_the_bad_field(check, bad, message):
    with pytest.raises(InvalidCallError, match=message):
        check(GROUP, "add_shared_expense", **SHARED | bad)


def test_check_requires_date(check):
    with pytest.raises(InvalidCallError, match="occurred_on"):
        check(ANNA, "add_personal_expense", amount=5, subcategory="Hobby")


def test_check_keeps_description_on_one_line(check):
    args = SHARED | {"description": " Euro\n\nspin "}
    assert check(GROUP, "add_shared_expense", **args)["description"] == "Euro spin"
