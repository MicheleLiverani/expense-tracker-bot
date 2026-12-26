import pytest

from expense_bot.agent import Card
from expense_bot.cards import render_card
from expense_bot.config import Settings
from expense_bot.tools import ChatContext

GROUP = ChatContext("shared", "Anna")
ANNA = ChatContext("personal", "Anna")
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


def test_edit_amount(render, add):
    assert render(GROUP, "edit_expense", expense_id=add(), amount=45.0) == (
        "✏️ MODIFICA · 👥 CONDIVISA\n🛒 Supermercato · Eurospin\n"
        "20,00 EUR → 45,00 EUR\n👤 Anna 28,79 / 👤 Bruno 16,21"
    )


def test_edit_everything_else(render, add):
    text = render(
        GROUP,
        "edit_expense",
        expense_id=add(),
        subcategory="Ristoranti e Bar",
        description="Pizza",
        occurred_on="2026-12-25",
        payer="Bruno",
    )
    assert text.splitlines()[1:] == [
        "🛒 Supermercato · Eurospin → 🍽️ Ristoranti e Bar · Pizza",
        "26/12/2026 → 25/12/2026",
        "pagato da 👤 Anna → pagato da 👤 Bruno",
        "👤 Anna 10,00 / 👤 Bruno 10,00",
    ]


def test_edit_personal_has_no_shares(render, add):
    text = render(ANNA, "edit_expense", expense_id=add(kind="personal"), amount=5.0)
    assert text == ("✏️ MODIFICA · 🔒 PERSONALE\n🛒 Supermercato · Eurospin\n20,00 EUR → 5,00 EUR")


def test_rendering_an_edit_saves_nothing(render, add, engine):
    expense_id = add()
    render(GROUP, "edit_expense", expense_id=expense_id, amount=45.0)
    assert "20,00 EUR →" in render(GROUP, "edit_expense", expense_id=expense_id, amount=1.0)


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


def test_format_is_configurable(render, env):
    english = Settings.from_env(
        env | {"DECIMAL_SEPARATOR": ".", "THOUSANDS_SEPARATOR": ",", "DATE_FORMAT": "%Y-%m-%d"}
    )
    text = render(ANNA, "add_personal_expense", settings=english, **NEW | {"amount": 1234.5})
    assert text.endswith("1,234.50 EUR · 2026-12-26")
