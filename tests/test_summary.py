from datetime import date
from decimal import Decimal

import pytest

from expense_bot.config import OTHER
from expense_bot.reports.summary import build_weekly_summary

MONDAY = date(2026, 12, 28)


@pytest.fixture
def summary(engine, settings, texts):
    def _summary(person="Anna", today=MONDAY):
        return build_weekly_summary(engine, settings, texts, person, today)

    return _summary


@pytest.fixture
def spend(add):
    """Save a personal expense of the reference person."""

    def _spend(amount, day, subcategory="Hobby", **fields):
        add(amount, subcategory, occurred_on=day, **{"share_factor": Decimal(1)} | fields)

    return _spend


def test_total_change_and_categories(summary, spend):
    spend("80.00", date(2026, 12, 15))
    spend("30.00", date(2026, 12, 21))
    spend("1000.10", date(2026, 12, 22), "Supermercato")
    spend("20.00", date(2026, 12, 27), "Ristoranti e Bar")
    assert summary() == (
        "📅 Le tue spese personali dal 21/12/2026 al 27/12/2026\n"
        "Totale: 1.050,10 EUR (+970,10 EUR rispetto alla settimana prima)\n\n"
        "🛒 Spesa e Alimentari: 1.000,10 EUR\n"
        "🎉 Tempo Libero e Svago: 50,00 EUR"
    )


def test_weeks_start_on_monday_and_end_on_sunday(summary, spend):
    for day, amount in ((13, "1"), (14, "2"), (20, "4"), (21, "8"), (27, "16"), (28, "32")):
        spend(amount, date(2026, 12, day))
    assert "Totale: 24,00 EUR (+18,00 EUR " in summary()
    assert summary(today=date(2027, 1, 3)) == summary()


def test_only_personal_expenses_of_the_person_count(summary, spend):
    day = date(2026, 12, 22)
    spend("10.00", day)
    spend("5.00", day, share_factor=None)
    spend("7.00", day, person=OTHER, share_factor=Decimal(0))
    assert "Totale: 10,00 EUR" in summary()
    assert "Totale: 7,00 EUR" in summary("Bruno")


def test_week_without_expenses(summary, spend):
    spend("12.00", date(2026, 12, 20))
    assert summary() == (
        "📅 Le tue spese personali dal 21/12/2026 al 27/12/2026\n"
        "Totale: 0,00 EUR (-12,00 EUR rispetto alla settimana prima)"
    )
