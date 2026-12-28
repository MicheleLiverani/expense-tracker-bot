"""Text of the approval cards."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from expense_bot.agent import Card
from expense_bot.config import Settings, Texts
from expense_bot.db import (
    PERSON_A,
    PERSON_B,
    PERSONAL,
    Named,
    Person,
    Subcategory,
    find_by_name,
    split_amount,
    to_money,
)
from expense_bot.tools import ChatContext


def render_card(
    engine: Engine, settings: Settings, texts: Texts, ctx: ChatContext, card: Card
) -> str:
    """Describe a write that waits for approval.

    Parameters
    ----------
    engine : Engine
        Gives emojis and share factors.
    settings : Settings
        Gives the format of amounts and dates.
    texts : Texts
        Gives the labels.
    ctx : ChatContext
        The chat the card is for.
    card : Card
        The write.

    Returns
    -------
    str
        Plain text, one fact per line.
    """
    args = card.args
    amount = to_money(args["amount"])
    price = f"{_format_money(settings, amount)} {settings.locale.currency}"
    day = date.fromisoformat(args["occurred_on"]).strftime(settings.locale.date_format)
    with Session(engine) as session:
        people = [session.get_one(Person, id_) for id_ in (PERSON_A, PERSON_B)]
        if card.tool == "add_settlement":
            payer, payee = sorted(people, key=lambda person: person.name != args["payer"])
            line = texts.settlement_line.format(
                payer=_format_name(payer), payee=_format_name(payee)
            )
            return f"{texts.settlement}\n{line}\n{price} · {day}"

        subcategory = find_by_name(session, Subcategory, args["subcategory"])
        what = " · ".join(filter(None, [_format_name(subcategory), args["description"]]))
        if ctx.kind == PERSONAL:
            return f"{texts.personal}\n{what}\n{price} · {day}"

        payer = find_by_name(session, Person, args["payer"])
        paid_by = texts.paid_by.format(name=_format_name(payer))
        shares = " / ".join(
            f"{_format_name(person)} {_format_money(settings, share)}"
            for person, share in zip(
                people, split_amount(amount, subcategory.category.share_factor), strict=True
            )
        )
        return f"{texts.shared}\n{what}\n{price} · {day} · {paid_by}\n{shares}"


def _format_name(row: Named) -> str:
    return f"{row.emoji} {row.name}".strip()


def _format_money(settings: Settings, amount: Decimal) -> str:
    marks = {",": settings.locale.thousands_separator, ".": settings.locale.decimal_separator}
    return f"{amount:,.2f}".translate(str.maketrans(marks))
