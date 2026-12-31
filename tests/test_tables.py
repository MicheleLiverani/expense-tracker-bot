import re
from datetime import date, timedelta
from decimal import Decimal
from html import unescape

import pytest
from sqlalchemy.orm import Session

from expense_bot.config import OTHER
from expense_bot.db import Subcategory, find_by_name
from expense_bot.reports.tables import (
    build_category_table,
    build_expense_table,
    build_summary_table,
    build_trend_table,
)

FIRST, LAST = date(2026, 12, 1), date(2026, 12, 31)
HALF = {"share_factor": Decimal("0.5")}
OF_ANNA = {"share_factor": Decimal(1)}
OF_BRUNO = {"person": OTHER, "share_factor": Decimal(0)}


@pytest.fixture
def build(engine, settings, texts):
    def _build(build_table, *args):
        return build_table(engine, settings, texts, *args)

    return _build


def read_rows(html):
    """Return the cells of every table row."""
    rows = re.findall(r"<tr>(.*?)</tr>", html)
    return [[unescape(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row)] for row in rows]


def test_categories_of_the_shared_expenses(build, add):
    add("100.00", "Affitto", **HALF)
    add("20.01", "Supermercato", **HALF)
    add("30.00", "Bolletta Luce", person=OTHER, **HALF)
    add("7.00", "Hobby", **OF_ANNA)
    add("9.00", occurred_on=date(2027, 1, 1))
    summary, html = build(build_category_table, None, FIRST, LAST)
    assert "<h3>Spese condivise, dicembre 2026</h3>" in html
    assert read_rows(html) == [
        ["Categoria", "Totale", "Anna", "Bruno"],
        ["🏠 Spese di Casa (Fisse)", "130,00", "65,00", "65,00"],
        ["🛒 Spesa e Alimentari", "20,01", "10,01", "10,00"],
        ["Totale", "150,01", "75,01", "75,00"],
    ]
    assert re.findall(r"<li>(.*?)</li>", html) == [
        "🏠 Affitto: 100,00",
        "💡 Bolletta Luce: 30,00",
        "🛒 Supermercato: 20,01",
    ]
    assert "Numero di spese: 3." in html
    assert "150.01 EUR" in summary
    assert "🏠 Spese di Casa (Fisse) 130.00" in summary


@pytest.mark.parametrize(("person", "total"), [("Anna", "7,00"), ("Bruno", "5,00")])
def test_categories_of_one_person(build, add, person, total):
    add("100.00", **HALF)
    add("7.00", "Hobby", **OF_ANNA)
    add("5.00", "Hobby", **OF_BRUNO)
    _, html = build(build_category_table, person, FIRST, date(2026, 12, 30))
    assert f"<h3>Spese personali di {person}, 01/12/2026 - 30/12/2026</h3>" in html
    assert read_rows(html) == [
        ["Categoria", "Totale"],
        ["🎉 Tempo Libero e Svago", total],
        ["Totale", total],
    ]


def test_highest_category_comes_first(build, add):
    add("10.00", "Hobby", **HALF)
    add("30.00", "Supermercato", **HALF)
    add("20.00", "Affitto", **HALF)
    _, html = build(build_category_table, None, FIRST, LAST)
    assert [row[1] for row in read_rows(html)[1:]] == ["30,00", "20,00", "10,00", "60,00"]


def test_names_from_the_admin_page_and_texts_are_escaped(engine, settings, texts, add):
    add("10.00", "Hobby", **HALF)
    with Session(engine) as session, session.begin():
        find_by_name(session, Subcategory, "Hobby").name = "Giochi <b> & arte"
    texts = texts.model_copy(update={"table_subcategories": "Voci & <i>"})
    table = build_category_table(engine, settings, texts, None, FIRST, LAST)
    assert table
    _, html = table
    assert "<summary>Voci &amp; &lt;i&gt;</summary>" in html
    assert "Giochi &lt;b&gt; &amp; arte: 10,00</li>" in html


def test_average_is_rounded_half_up(build, add):
    add("10.00", occurred_on=date(2026, 10, 1), **HALF)
    add("10.01", occurred_on=date(2026, 11, 1), **HALF)
    summary, html = build(build_trend_table, None, LAST, 3)
    assert "Media dei mesi finiti: 10,01 EUR" in html
    assert "10.01 on average" in summary


def test_trend_leaves_the_current_month_out_of_the_average(build, add):
    add("500.00", occurred_on=date(2026, 7, 31))  # before the first month, so August counts
    add("60.00", occurred_on=date(2026, 9, 1), **HALF)
    add("120.00", "Hobby", occurred_on=date(2026, 11, 30), **HALF)
    add("1.00", occurred_on=date(2026, 12, 1), **HALF)
    add("70.00", occurred_on=date(2026, 12, 20), **HALF)  # after today
    summary, html = build(build_trend_table, None, date(2026, 12, 15), 5)
    assert read_rows(html) == [
        ["ago", "–", "0,00"],
        ["set", "█" * 6, "60,00"],
        ["ott", "–", "0,00"],
        ["nov", "█" * 12, "120,00"],
        ["dic, in corso", "█", "1,00"],
    ]
    assert "Media dei mesi finiti: 45,00 EUR" in html
    assert "<summary>novembre 2026, il mese più alto</summary>" in html
    assert re.findall(r"<li>(.*?)</li>", html) == ["🎉 Tempo Libero e Svago: 120,00"]
    assert "2026-10 0.00" in summary
    assert "45.00 on average" in summary


def test_trend_across_the_year_without_a_finished_month(build, add):
    add("10.00", occurred_on=date(2025, 12, 31), **HALF)
    add("20.00", occurred_on=date(2026, 1, 1), **HALF)
    _, html = build(build_trend_table, None, date(2026, 1, 1), 2)
    assert [row[0] for row in read_rows(html)] == ["dic", "gen, in corso"]
    _, html = build(build_trend_table, None, date(2025, 12, 31), 2)
    assert [row[0] for row in read_rows(html)] == ["dic, in corso"]
    assert "Media" not in html


def test_expenses_from_the_newest(build, add):
    for day in range(1, 8):
        add(f"{day}.00", "Hobby", occurred_on=date(2026, 12, day), description="", **HALF)
    add("3.50", person=OTHER, occurred_on=LAST, description="<b>Coop & 'figli'", **HALF)
    summary, html = build(build_expense_table, None, FIRST, LAST)
    rows = read_rows(html)
    assert rows[:3] == [
        ["Data", "Spesa", "Chi", "EUR"],
        ["31 dic", "🛒 <b>Coop & 'figli'", "Bruno", "3,50"],
        ["7 dic", "🎨 Hobby", "Anna", "7,00"],
    ]
    assert "<b>Coop" not in html
    first, rest = html.split("<details>")
    assert (first.count("<tr>"), rest.count("<tr>")) == (6, 3)
    assert "<p>Totale: 31,50 EUR</p>" in html
    assert "8 expenses" in summary
    assert "31.50 EUR" in summary


@pytest.mark.parametrize("label", ["Supermercato", "Spesa e Alimentari"])
def test_expenses_of_one_category_of_a_person(build, add, label):
    add("4.00", **OF_ANNA)
    add("5.00", "Hobby", **OF_ANNA)
    _, html = build(build_expense_table, "Anna", FIRST, LAST, label)
    assert f"<h3>Spese personali di Anna, {label}, dicembre 2026</h3>" in html
    assert read_rows(html) == [["Data", "Spesa", "EUR"], ["26 dic", "🛒 Eurospin", "4,00"]]
    assert "<details>" not in html


def test_long_list_says_what_is_missing(build, add):
    for number in range(60):
        add("1.00", occurred_on=LAST - timedelta(days=number), **HALF)
    _, html = build(build_expense_table, None, date(2025, 1, 1), LAST)
    rows = read_rows(html)
    assert len(rows) == 51
    assert rows[1][0] == "31 dic 26"  # two years, so the year is needed
    assert "Mostrate le 50 più recenti." in html
    assert "Totale: 60,00 EUR" in html


def test_list_of_fifty_hides_nothing(build, add):
    for number in range(50):
        add("1.00", description=f"n. {number}", **HALF)
    _, html = build(build_expense_table, None, FIRST, LAST)
    rows = read_rows(html)
    assert (len(rows), rows[1][1]) == (51, "🛒 n. 49")  # the last one saved on that day
    assert "Mostrate" not in html


def test_nothing_to_show(build, add):
    add(**OF_BRUNO)
    assert build(build_category_table, None, FIRST, LAST) is None
    assert build(build_expense_table, "Anna", FIRST, LAST) is None
    assert build(build_expense_table, "Bruno", FIRST, LAST, "Hobby") is None
    assert build(build_trend_table, None, LAST, 6) is None
    add(occurred_on=date(2026, 1, 1))
    assert build(build_trend_table, None, LAST, 6) is None


MONDAY = date(2026, 12, 28)


def test_week_of_the_shared_expenses(build, add):
    add("15.00", "Affitto", occurred_on=date(2026, 12, 14), **HALF)
    add("10.00", occurred_on=date(2026, 12, 20), **HALF)
    add("20.00", occurred_on=date(2026, 12, 21), **HALF)
    add("30.50", "Hobby", person=OTHER, occurred_on=date(2026, 12, 27), **HALF)
    add("99.00", occurred_on=MONDAY, **HALF)
    add("7.00", occurred_on=date(2026, 12, 22), **OF_ANNA)
    text, html = build(build_summary_table, None, "week", MONDAY)
    assert "<h3>Spese condivise, 21/12/2026 - 27/12/2026</h3>" in html
    assert read_rows(html) == [
        ["Categoria", "Totale", "Differenza"],
        ["🎉 Tempo Libero e Svago", "30,50", "+30,50"],
        ["🛒 Spesa e Alimentari", "20,00", "+10,00"],
        ["🏠 Spese di Casa (Fisse)", "0,00", "-15,00"],
        ["Totale", "50,50", "+25,50"],
    ]
    assert "<p>+25,50 EUR rispetto alla settimana prima</p>" in html
    assert text == (
        "Spese condivise, 21/12/2026 - 27/12/2026\n"
        "Totale: 50,50 EUR\n"
        "+25,50 EUR rispetto alla settimana prima"
    )


@pytest.mark.parametrize(("person", "total"), [("Anna", "7,00"), ("Bruno", "5,00")])
def test_week_of_one_person(build, add, person, total):
    day = {"occurred_on": date(2026, 12, 21)}
    add("100.00", **HALF, **day)
    add("7.00", **OF_ANNA, **day)
    add("5.00", **OF_BRUNO, **day)
    _, html = build(build_summary_table, person, "week", date(2027, 1, 3))  # a Sunday, not over yet
    assert f"<h3>Spese personali di {person}, 21/12/2026 - 27/12/2026</h3>" in html
    assert read_rows(html)[-1] == ["Totale", total]


def test_week_without_expenses(build, add):
    add("12.00", occurred_on=date(2026, 12, 14), **OF_ANNA)
    text, html = build(build_summary_table, "Anna", "week", MONDAY)
    assert "<h3>Spese personali di Anna, 21/12/2026 - 27/12/2026</h3>" in html
    for shown in (text, html):
        assert "Totale: 0,00 EUR" in shown
        assert "-12,00 EUR rispetto alla settimana prima" in shown


def test_month_of_the_shared_expenses(build, add):
    add("99.00", occurred_on=date(2026, 12, 31), **HALF)
    add("10.00", occurred_on=date(2027, 1, 1), **HALF)
    add("20.00", occurred_on=date(2027, 1, 31), **HALF)
    add("5.00", occurred_on=date(2027, 2, 1), **HALF)
    add("28.00", occurred_on=date(2027, 2, 28), **HALF)
    add("77.00", occurred_on=date(2027, 3, 1), **HALF)
    text, html = build(build_summary_table, None, "month", date(2027, 3, 1))
    assert "<h3>Spese condivise, febbraio 2027</h3>" in html
    assert read_rows(html)[-1] == ["Totale", "33,00", "+3,00"]
    assert "<p>+3,00 EUR rispetto al mese prima</p>" in html
    assert text.endswith("+3,00 EUR rispetto al mese prima")


def test_month_before_january_is_in_the_other_year(build, add):
    add("4.00", occurred_on=date(2026, 11, 30), **OF_ANNA)
    add("6.00", occurred_on=date(2026, 12, 1), **OF_ANNA)
    text, _ = build(build_summary_table, "Anna", "month", date(2027, 1, 15))  # sent late
    assert text == (
        "Spese personali di Anna, dicembre 2026\nTotale: 6,00 EUR\n+2,00 EUR rispetto al mese prima"
    )
