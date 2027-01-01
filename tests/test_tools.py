import shutil
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from langchain.tools import ToolRuntime
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.agent.tools import (
    READ_TOOLS_BY_KIND,
    WRITE_TOOLS,
    InvalidCallError,
    build_tools,
    check_write,
    is_allowed,
)
from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import Expense, Settlement, Subcategory
from tests.fakes import ANNA, BRUNO, GROUP

NEW = {
    "amount": 20,
    "subcategory": "Supermercato",
    "occurred_on": "2026-12-26",
    "description": "Eurospin",
}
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
            "show_category_totals",
            "show_expenses",
            "show_monthly_trend",
            "add_shared_expense",
            "add_settlement",
        },
        "personal": {
            "get_balance",
            "query_expenses",
            "export_personal_report",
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
    result = run(GROUP, "add_shared_expense", **SHARED)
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
    ("name", "args", "title"),
    [
        ("show_category_totals", {"scope": "shared"}, "Spese condivise, 01/12/2026 - 26/12/2026"),
        ("show_category_totals", {"scope": "Anna"}, "Spese personali di Anna, "),
        ("show_monthly_trend", {"scope": "shared", "months": 2}, "Spese condivise<"),
        ("show_expenses", {"scope": "shared", "category": "Supermercato"}, "e, Supermercato, 01/"),
        ("show_expenses", {"scope": "shared", "until": "2026-12-31"}, "condivise, dicembre 2026<"),
    ],
)
@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_show_tools_write_a_table(run, add, ctx, name, args, title):
    add()
    add(share_factor=Decimal(1))
    result = run(ctx, name, **args)
    last = args.get("until", "2026-12-26")
    table = Path(result.artifact)
    assert title in table.read_text(encoding="utf-8")
    period = "" if name == "show_monthly_trend" else f" from 2026-12-01 to {last}, both included"
    assert result.content.startswith(f"The table{period} is being sent. ")
    assert "<" not in result.content
    shutil.rmtree(table.parent)


def test_no_table_without_expenses(run):
    result = run(GROUP, "show_expenses", scope="shared")
    assert (result.content, result.artifact) == (
        "No expenses match from 2026-12-01 to 2026-12-26, both included. No table was sent.",
        None,
    )


def test_trend_ends_on_the_day_of_the_message(run, add):
    add(occurred_on=date(2025, 3, 5))
    result = run(replace(GROUP, today=date(2025, 3, 9)), "show_monthly_trend", scope="shared")
    assert "2025-03 20.00" in result.content
    shutil.rmtree(Path(result.artifact).parent)


@pytest.mark.parametrize(
    ("name", "args", "problem"),
    [
        ("show_expenses", {"scope": "Carla"}, "Unknown scope. Use one of: shared, Anna, Bruno"),
        ("show_expenses", {"scope": "shared", "category": "Spesa"}, "Unknown category. Use one"),
        ("show_monthly_trend", {"scope": "shared", "months": 13}, "months must be from 2 to 12"),
        ("show_monthly_trend", {"scope": "shared", "months": 1}, "months must be from 2 to 12"),
        ("show_category_totals", {"scope": "shared", "since": "2026-12-27"}, "The period starts"),
    ],
)
def test_wrong_question_is_explained(run, name, args, problem):
    with pytest.raises(InvalidCallError, match=problem):
        run(GROUP, name, **args)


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


@pytest.mark.parametrize(
    ("ctx", "name"), [(GROUP, "export_shared_report"), (ANNA, "export_personal_report")]
)
def test_model_knows_that_both_days_are_included(run, add, tools, ctx, name):
    for day in (9, 10, 20, 21):
        add(occurred_on=date(2026, 12, day), description=f"day {day}")
    result = run(ctx, name, since="2026-12-10", until="2026-12-20")
    sheet = openpyxl.load_workbook(result.artifact)["EUR"]
    listed = [cell.value for cell in sheet["B"] if str(cell.value).startswith("day")]
    assert listed == ["day 10", "day 20"]
    assert "from 2026-12-10 to 2026-12-20, both included" in result.content
    for argument in ("since", "until"):
        assert "included" in tools[name].args[argument]["description"]


@pytest.mark.parametrize(
    ("period", "days"),
    [
        ({}, "from 2026-12-01 to 2026-12-26"),
        ({"since": "2026-11-15"}, "from 2026-11-15 to 2026-12-26"),
        ({"until": "2026-11-15"}, "from 2026-11-01 to 2026-11-15"),
    ],
)
def test_default_period(run, period, days):
    assert f"{days}, both included" in run(GROUP, "export_shared_report", **period).content


@pytest.mark.parametrize(
    "period", [{"since": "2026-12-20", "until": "2026-12-10"}, {"since": "2027-01-01"}]
)
def test_period_that_ends_before_it_starts_is_explained(run, add, period):
    add()
    with pytest.raises(InvalidCallError, match="after its last day"):
        run(GROUP, "export_shared_report", **period)


@pytest.mark.parametrize(("ctx", "share"), [(ANNA, 12.8), (BRUNO, 7.2)])
def test_personal_report_is_the_one_of_the_sender(run, add, ctx, share):
    add()
    sheet = openpyxl.load_workbook(run(ctx, "export_personal_report").artifact)["EUR"]
    assert sheet["F1"].value == f"Quota {ctx.person}"
    assert sheet["F2"].value == share


def test_check_cleans_arguments(check):
    assert check(GROUP, "add_shared_expense", **SHARED, extra="x") == {
        "amount": 20.0,
        "subcategory": "Supermercato",
        "payer": "Bruno",
        "occurred_on": "2026-12-26",
        "description": "Eurospin",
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


@pytest.mark.parametrize("missing", [{}, {"description": ""}, {"description": " \n "}])
@pytest.mark.parametrize(
    ("ctx", "name"), [(GROUP, "add_shared_expense"), (ANNA, "add_personal_expense")]
)
def test_check_requires_description(check, ctx, name, missing):
    args = {key: value for key, value in SHARED.items() if key != "description"}
    with pytest.raises(InvalidCallError, match="description"):
        check(ctx, name, **args | missing)


def test_check_requires_date(check):
    with pytest.raises(InvalidCallError, match="occurred_on"):
        check(ANNA, "add_personal_expense", amount=5, subcategory="Hobby")


def test_check_keeps_description_on_one_line(check):
    args = SHARED | {"description": " Euro\n\nspin "}
    assert check(GROUP, "add_shared_expense", **args)["description"] == "Euro spin"
