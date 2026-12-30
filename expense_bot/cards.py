"""Text of the approval cards."""

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from expense_bot.config import PersonSettings, Settings, Texts
from expense_bot.db import (
    PERSONAL,
    Named,
    Subcategory,
    find_by_name,
    split_amount,
    to_money,
)
from expense_bot.tools import ChatContext


def render_card(
    engine: Engine, settings: Settings, texts: Texts, ctx: ChatContext, call: dict[str, Any]
) -> str:
    """Describe a write that waits for approval.

    Parameters
    ----------
    engine : Engine
        Gives emojis and share factors.
    settings : Settings
        Gives the people, and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    ctx : ChatContext
        The chat the card is for.
    call : dict[str, Any]
        The write, with the name of its tool and the checked arguments that will be saved.

    Returns
    -------
    str
        Plain text, one fact per line.
    """
    args = call["args"]
    amount = to_money(args["amount"])
    price = format_money(settings, amount)
    day = date.fromisoformat(args["occurred_on"]).strftime(settings.locale.date_format)
    people = settings.people.both
    with Session(engine) as session:
        if call["name"] == "add_settlement":
            payer, payee = people if people[0].name == args["payer"] else reversed(people)
            line = texts.settlement_line.format(payer=format_name(payer), payee=format_name(payee))
            return f"{texts.settlement}\n{line}\n{price} · {day}"

        subcategory = find_by_name(session, Subcategory, args["subcategory"])
        what = " · ".join(filter(None, [format_name(subcategory), args["description"]]))
        if ctx.kind == PERSONAL:
            return f"{texts.personal}\n{what}\n{price} · {day}"

        payer = next(person for person in people if person.name == args["payer"])
        paid_by = texts.paid_by.format(name=format_name(payer))
        shares = " / ".join(
            f"{format_name(person)} {_format_number(settings, share)}"
            for person, share in zip(
                people, split_amount(amount, subcategory.category.share_factor), strict=True
            )
        )
        return f"{texts.shared}\n{what}\n{price} · {day} · {paid_by}\n{shares}"


def format_name(named: Named | PersonSettings) -> str:
    """Return the name with its emoji, if it has one."""
    return f"{named.emoji} {named.name}".strip()


def format_money(settings: Settings, amount: Decimal) -> str:
    """Return the amount with its currency."""
    return f"{_format_number(settings, amount)} {settings.locale.currency}"


def _format_number(settings: Settings, amount: Decimal) -> str:
    marks = {",": settings.locale.thousands_separator, ".": settings.locale.decimal_separator}
    return f"{amount:,.2f}".translate(str.maketrans(marks))
