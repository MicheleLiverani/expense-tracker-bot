import json
import re
import zlib
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE
from expense_bot.db import Category, Settlement, Subcategory
from expense_bot.widgets import (
    build_balance,
    build_category_totals,
    build_expense_list,
    build_monthly_trend,
)

DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))
TODAY = date(2026, 12, 26)


@pytest.fixture
def show(engine, settings, texts):
    """Build a widget, and return the data it draws and its caption."""

    def _show(build, *args):
        _, widget = build(engine, settings, texts, *args)
        assert widget is not None
        assert len(widget["html"].encode()) <= 32768
        assert len(zlib.compress(widget["html"].encode(), 9)) <= 4096
        assert "$STYLE" not in widget["html"]
        (data,) = re.findall(r"const D=(.*),\$=id=>", widget["html"])
        return json.loads(data), widget["caption"]

    return _show


@pytest.fixture
def pay_back(engine):
    def _pay_back(amount, person=OTHER):
        with Session(engine) as session, session.begin():
            session.add(Settlement(amount=Decimal(amount), person=person, occurred_on=TODAY))

    return _pay_back


def test_category_totals(show, add):
    add("30.00")
    add("10.00", subcategory="Mercato locale")
    add("20.00", subcategory="Hobby", person=OTHER)
    add("99.00", person=OTHER, share_factor=Decimal(0))  # personal
    add("99.00", occurred_on=date(2026, 11, 30))
    data, caption = show(build_category_totals, None, *DECEMBER)
    assert caption == "Spese condivise · dicembre 2026: 60,00 EUR"
    assert data["title"] == "Spese condivise · dicembre 2026"
    assert (data["total"], data["currency"]) == ("60,00", "EUR")
    assert data["rows"] == [
        [
            "🛒 Spesa e Alimentari",
            "40,00",
            100.0,
            [["🛒 Supermercato", "30,00", 100.0], ["🥬 Mercato locale", "10,00", 33.3]],
        ],
        ["🎉 Tempo Libero e Svago", "20,00", 50.0, [["🎨 Hobby", "20,00", 100.0]]],
    ]


@pytest.mark.parametrize(("owner", "total"), [(REFERENCE, "5,00 EUR"), (OTHER, "7,00 EUR")])
def test_personal_expenses_of_one_person(show, add, owner, total):
    add()
    add("5.00", share_factor=Decimal(1))
    add("7.00", person=OTHER, share_factor=Decimal(0))
    data, _ = show(build_category_totals, owner, *DECEMBER)
    assert f"{data['total']} EUR" == total
    data, _ = show(build_expense_list, owner, *DECEMBER)
    assert data["filters"] == [["Tutte", total, ""]]


def test_smallest_categories_are_added_up(show, add, engine):
    with Session(engine) as session, session.begin():
        for i in range(10):
            sub = Subcategory(name=f"s{i}")
            session.add(Category(name=f"c{i}", share_factor=Decimal("0.5"), subcategories=[sub]))
    for i in range(10):
        add(f"{100 - i}.00", subcategory=f"s{i}")
    data, _ = show(build_category_totals, None, *DECEMBER)
    assert [row[0] for row in data["rows"]] == [*(f"c{i}" for i in range(7)), "Altro"]
    assert data["rows"][0][3] == [["s0", "100,00", 100.0]]
    assert data["rows"][-1][1] == "276,00"
    assert [row[:2] for row in data["rows"][-1][3]] == [
        ["c7", "93,00"],
        ["c8", "92,00"],
        ["c9", "91,00"],
    ]


def test_trend(show, add):
    add("100.00", occurred_on=date(2026, 10, 31))
    add("40.00", occurred_on=date(2026, 12, 1), subcategory="Hobby")
    add("99.00", occurred_on=date(2026, 12, 27))  # after today
    data, caption = show(build_monthly_trend, None, TODAY, 6)
    assert caption == "Spese condivise · ottobre 2026 - dicembre 2026: 140,00 EUR"
    assert [month[:3] + [month[4]] for month in data["months"]] == [
        ["ottobre 2026", "ott", "100,00 EUR", ""],
        ["novembre 2026", "nov", "0,00 EUR", "−100,00 su ottobre"],
        ["dicembre 2026", "dic", "40,00 EUR", "mese in corso"],
    ]
    assert data["months"][2][5] == [["🎉 Tempo Libero e Svago", "40,00"]]
    assert data["average"][0] == "media 50,00"  # without December
    assert data["start"] == 0
    assert [label for label, _ in data["grid"]] == ["0", "50", "100"]


def test_trend_counts_empty_months_after_the_first_expense_ever(show, add):
    for month in (1, 10, 11):
        add("100.00", occurred_on=date(2026, month, 5))
    add("99.00", occurred_on=date(2025, 1, 5), share_factor=Decimal(1))  # personal
    data, _ = show(build_monthly_trend, None, TODAY, 6)
    assert [month[1] for month in data["months"]] == ["lug", "ago", "set", "ott", "nov", "dic"]
    assert data["average"][0] == "media 40,00"
    data, _ = show(build_monthly_trend, None, TODAY, 12)
    assert (len(data["months"]), data["average"][0]) == (12, "media 27,27")


def test_trend_crosses_the_year(show, add):
    add(occurred_on=date(2026, 11, 5))
    data, _ = show(build_monthly_trend, None, date(2027, 1, 31), 3)
    assert [month[0] for month in data["months"]] == [
        "novembre 2026",
        "dicembre 2026",
        "gennaio 2027",
    ]


def test_trend_of_the_first_month_has_no_average(show, add):
    add()
    data, _ = show(build_monthly_trend, None, TODAY, 6)
    assert (len(data["months"]), data["average"]) == (1, None)


def test_expense_list(show, add):
    add("10.00", description="Primo", occurred_on=date(2026, 12, 1))
    add("20.00", description="", person=OTHER)
    data, caption = show(build_expense_list, None, *DECEMBER)
    assert caption == "Spese condivise · dicembre 2026: 30,00 EUR"
    assert data["rows"] == [
        ["26 dic", "🛒 Supermercato", "Bruno", "20,00", 2],
        ["1 dic", "🛒 Primo", "Anna · Supermercato", "10,00", 1],
    ]
    assert data["filters"] == [
        ["Tutte", "30,00 EUR", ""],
        ["Anna", "10,00 EUR", ""],
        ["Bruno", "20,00 EUR", ""],
    ]


def test_list_of_one_category_says_whose_expenses_they_are(engine, settings, texts, add):
    add()
    add("30.00", share_factor=Decimal(1))
    for owner, scope, told in (
        (None, "Spese condivise", "Shared expenses"),
        (REFERENCE, "Spese personali di Anna", "Personal expenses of Anna"),
    ):
        summary, widget = build_expense_list(
            engine, settings, texts, owner, *DECEMBER, "Supermercato"
        )
        assert widget is not None
        assert widget["caption"].startswith(f"{scope} · Supermercato · dicembre 2026: ")
        assert summary.startswith(f"{told}, only Supermercato")


def test_expense_list_over_two_years_shows_the_year(show, add):
    add()
    data, _ = show(build_expense_list, None, date(2026, 12, 1), date(2027, 1, 31))
    assert data["rows"][0][0] == "26 dic 26"


def test_long_list_fits_and_says_what_is_missing(show, add):
    # Descriptions that do not compress well.
    for i in range(80):
        text = "".join(chr(33 + (i * 37 + j * j * 13) % 90) for j in range(200))
        add(description=text, occurred_on=date(2026, 12, 1) + timedelta(days=i % 30))
    data, _ = show(build_expense_list, None, *DECEMBER)
    shown = len(data["rows"])
    assert 5 < shown < 80
    assert data["filters"] == [
        ["Tutte", "1.600,00 EUR", f"Mostrate {shown} spese su 80, dalle più recenti"],
        ["Anna", "1.600,00 EUR", f"Mostrate {shown} spese su 80, dalle più recenti"],
        ["Bruno", "0,00 EUR", ""],
    ]


def test_cut_list_explains_a_filter_without_rows(show, add):
    add("500.00", person=OTHER, occurred_on=date(2026, 12, 1))
    for _ in range(70):
        add()
    data, _ = show(build_expense_list, None, *DECEMBER)
    assert not any(row[4] == 2 for row in data["rows"])
    assert data["filters"][2] == [
        "Bruno",
        "500,00 EUR",
        "Mostrate 0 spese su 1, dalle più recenti",
    ]


def test_balance_adds_up(show, add, pay_back):
    add("100.00")
    add("50.00", person=OTHER, subcategory="Hobby")
    add("99.00", share_factor=Decimal(1))  # personal
    pay_back("20.00")
    data, caption = show(build_balance)
    assert caption == "Anna deve a Bruno: 8,98 EUR"
    assert data["bars"] == [["Chi ha pagato", 66.7], ["A chi toccava", 59.3]]
    assert data["rows"] == [
        ["Ha pagato", "100,00", "50,00"],
        ["La sua quota", "−88,98", "−61,02"],
        ["Rimborsi", "−20,00", "+20,00"],
        ["Saldo", "−8,98", "+8,98"],
    ]


def test_even_balance(show, add, pay_back):
    add()
    pay_back("7.20")
    data, caption = show(build_balance)
    assert (caption, data["total"]) == ("In pari", "0,00 EUR")


def test_paybacks_alone_have_no_bars(show, pay_back):
    pay_back("5.00")
    data, caption = show(build_balance)
    assert (caption, data["bars"]) == ("Anna deve a Bruno: 5,00 EUR", [])


@pytest.mark.parametrize(
    ("build", "args"),
    [
        (build_category_totals, (None, *DECEMBER)),
        (build_monthly_trend, (None, TODAY, 6)),
        (build_expense_list, (None, *DECEMBER)),
        (build_balance, ()),
    ],
)
def test_nothing_to_show(engine, settings, texts, build, args):
    summary, widget = build(engine, settings, texts, *args)
    assert widget is None
    assert "no widget was sent" in summary.lower()


def test_texts_cannot_become_html(engine, settings, texts, add):
    add(description="</script><b onclick='x()'>\"&$DATA")
    _, widget = build_expense_list(engine, settings, texts, None, *DECEMBER)
    assert widget is not None
    assert widget["html"].count("</script>") == 1
    assert "<b onclick" not in widget["html"]
    assert "&lt;/script&gt;&lt;b onclick=&#x27;x()&#x27;&gt;&quot;&amp;$DATA" in widget["html"]
