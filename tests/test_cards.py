from datetime import date

import pytest

from expense_bot.agent import Card
from expense_bot.cards import render_card
from expense_bot.config import Settings
from expense_bot.tools import ChatContext

TODAY = date(2026, 12, 26)
GROUP = ChatContext("shared", "Anna", TODAY)
ANNA = ChatContext("personal", "Anna", TODAY)
NEW = {
    "amount": 20.0,
    "subcategory": "Supermercato",
    "occurred_on": "2026-12-26",
    "description": "Eurospin",
    "currency": "EUR",
}


@pytest.fixture
def render(engine, settings, texts):
    def _render(ctx, tool, settings=settings, **args):
        return render_card(engine, settings, texts, ctx, Card("id", tool, args))

    return _render


def test_shared_card(render):
    assert render(GROUP, "add_shared_expense", **NEW, payer="Anna") == (
        "👥 CONDIVISA\n🛒 Supermercato · Eurospin\n"
        "20,00 EUR · 26/12/2026 · pagato da 👤 Anna\n👤 Anna 12,80 / 👤 Bruno 7,20"
    )


def test_personal_card(render):
    assert render(ANNA, "add_personal_expense", **NEW) == (
        "🔒 PERSONALE\n🛒 Supermercato · Eurospin\n20,00 EUR · 26/12/2026"
    )


def test_card_without_description(render):
    lines = render(ANNA, "add_personal_expense", **NEW | {"description": ""}).splitlines()
    assert lines[1] == "🛒 Supermercato"


def test_settlement_card(render):
    text = render(
        GROUP,
        "add_settlement",
        payer="Bruno",
        amount=1234.5,
        occurred_on="2026-12-26",
        currency="EUR",
    )
    assert text == "🤝 RIMBORSO\n👤 Bruno → 👤 Anna\n1.234,50 EUR · 26/12/2026"


def test_settlement_card_rounds_like_the_save(render):
    args = {"payer": "Bruno", "occurred_on": "2026-12-26", "currency": "EUR"}
    assert "10,13 EUR" in render(GROUP, "add_settlement", amount=10.125, **args)


def test_format_is_configurable(render, env):
    english = Settings.from_env(
        env | {"DECIMAL_SEPARATOR": ".", "THOUSANDS_SEPARATOR": ",", "DATE_FORMAT": "%Y-%m-%d"}
    )
    text = render(ANNA, "add_personal_expense", settings=english, **NEW | {"amount": 1234.5})
    assert text.endswith("1,234.50 EUR · 2026-12-26")
