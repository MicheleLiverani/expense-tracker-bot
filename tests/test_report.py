from datetime import date
from decimal import Decimal

import openpyxl
import pytest
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import Settlement
from expense_bot.report import build_report

DAY = date(2026, 12, 26)


@pytest.fixture
def report(engine, settings, texts):
    def _report(since=date(2026, 12, 1), until=date(2026, 12, 31)):
        path = build_report(engine, settings, texts, since, until)
        return path and openpyxl.load_workbook(path)

    return _report


def test_report_contents(report, engine, add):
    add("20.00", person=REFERENCE, occurred_on=date(2026, 12, 27))
    add("10.00", "Ristoranti e Bar", person=OTHER, description="Pizza", occurred_on=DAY)
    add("99.00", share_factor=Decimal(1), description="Segreto")
    add("99.00", person=OTHER, share_factor=Decimal(0), description="Segreto")
    with Session(engine) as session, session.begin():
        session.add(
            Settlement(
                occurred_on=date(2026, 12, 28),
                amount=Decimal("2.20"),
                person=OTHER,
            )
        )
    book = report()
    assert book.sheetnames == ["EUR"]
    header, pizza, shop, payback = book["EUR"].iter_rows()
    assert [c.value for c in header][6:] == [
        "Importo Anna",
        "Importo Bruno",
        "Pagato Anna",
        "Pagato Bruno",
    ]
    assert [c.value for c in pizza][1:6] == [
        "Pizza",
        10,
        "Tempo Libero e Svago",
        "Ristoranti e Bar",
        0.5,
    ]
    assert [c.value for c in shop][1:] == [
        "Eurospin",
        20,
        "Spesa e Alimentari",
        "Supermercato",
        0.6398,
        12.8,
        7.2,
        20,
        0,
    ]
    assert shop[0].value.date() == date(2026, 12, 27)
    assert [c.value for c in payback][1:] == [None, 2.2, None, "Rimborso", *[None] * 3, 0, 2.2]
    assert payback[0].font.bold
    assert not shop[0].font.bold
    assert shop[0].fill.fgColor.rgb != pizza[0].fill.fgColor.rgb
    assert payback[0].fill.fgColor.rgb == pizza[0].fill.fgColor.rgb


def test_file_name(engine, settings, texts, add):
    add()
    path = build_report(engine, settings, texts, DAY, DAY)
    assert path
    assert path.name == "spese_2026-12-26_2026-12-26.xlsx"


def test_report_dates_inclusive(report, add):
    add(occurred_on=DAY)
    assert report(DAY, DAY)
    assert report(date(2026, 12, 27), date(2026, 12, 31)) is None
    assert report(date(2026, 12, 1), date(2026, 12, 25)) is None


def test_control_characters_do_not_break_the_report(report, add):
    add(description="Euro\x07spin")
    assert report()["EUR"]["B2"].value == "Eurospin"


def test_empty_period_returns_none(report, add):
    add(share_factor=Decimal(1))
    assert report() is None


def test_group_expense_borne_by_its_payer_is_left_out(report, add):
    add(subcategory="Ritenute d'Acconto", person=REFERENCE)
    assert report() is None
    add(subcategory="Ritenute d'Acconto", person=OTHER)
    assert report()["EUR"].max_row == 2


def test_text_starting_with_equals_is_not_a_formula(report, add):
    add(description="=1+1")
    cell = report()["EUR"]["B2"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")
