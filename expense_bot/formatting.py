"""How names and amounts are written, everywhere people read them."""

from decimal import Decimal

from expense_bot.config import PersonSettings, Settings
from expense_bot.db import Named


def format_name(named: Named | PersonSettings) -> str:
    """Return the name with its emoji, if it has one."""
    return f"{named.emoji} {named.name}".strip()


def format_money(settings: Settings, amount: Decimal) -> str:
    """Return the amount with its currency."""
    return f"{format_number(settings, amount)} {settings.locale.currency}"


def format_number(settings: Settings, amount: Decimal) -> str:
    """Return the amount with the separators of the settings."""
    marks = {",": settings.locale.thousands_separator, ".": settings.locale.decimal_separator}
    return f"{amount:,.2f}".translate(str.maketrans(marks))
