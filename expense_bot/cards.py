"""Text of the approval cards."""

from datetime import date
from decimal import Decimal

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from expense_bot.agent import Card
from expense_bot.config import Settings, Texts
from expense_bot.db import PERSON_A, PERSON_B, SHARED, Expense, Person, Subcategory, split
from expense_bot.tools import ChatContext, edit_values, find_person


def render_card(
    engine: Engine, settings: Settings, texts: Texts, ctx: ChatContext, card: Card
) -> str:
    """Describe a write that waits for approval.

    Parameters
    ----------
    engine : Engine
        Gives emojis, share factors and the expense to edit.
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
    kind = texts.shared if ctx.kind == SHARED else texts.personal
    with Session(engine) as session, session.no_autoflush:
        # Nothing is ever committed here, so changing objects is only a preview.
        if card.tool == "add_settlement":
            payer = find_person(session, card.args["payer"])
            payee = session.get_one(Person, PERSON_B if payer.id == PERSON_A else PERSON_A)
            line = texts.settlement_line.format(payer=_name(payer), payee=_name(payee))
            amount = _money(settings, Decimal(str(card.args["amount"])))
            day = _day(settings, date.fromisoformat(card.args["occurred_on"]))
            return f"{texts.settlement}\n{line}\n{amount} {card.args['currency']} · {day}"

        new = edit_values(session, card.args)
        if card.tool == "edit_expense":
            expense = session.get_one(Expense, card.args["expense_id"])
            moved = "subcategory" in new and new["subcategory"] is not expense.subcategory
            factor = None if moved else expense.share_factor
            before = _facts(settings, texts, expense)
            old_shares = _shares(settings, session, expense, factor)
            for attribute, value in new.items():
                setattr(expense, attribute, value)
            after = _facts(settings, texts, expense)
            lines = [_change(before[0], after[0])]
            lines += [
                _change(old, new)
                for old, new in zip(before[1:], after[1:], strict=True)
                if old != new
            ]
            shares = _shares(settings, session, expense, factor)
            lines += shares if shares != old_shares else []
            text = "\n".join([f"{texts.edit} · {kind}", *lines])
        else:
            expense = Expense(kind=ctx.kind, **new)
            what, *facts = _facts(settings, texts, expense)
            shares = _shares(settings, session, expense, None)
            text = "\n".join([kind, what, " · ".join(facts), *shares])
        session.rollback()
    return text


def _facts(settings: Settings, texts: Texts, expense: Expense) -> list[str]:
    """Return what it is, the amount, the day and, for shared expenses, who paid."""
    facts = [
        " · ".join(filter(None, [_label(expense.subcategory), expense.description])),
        f"{_money(settings, expense.amount)} {expense.currency}",
        _day(settings, expense.occurred_on),
    ]
    if expense.kind == SHARED:
        facts.append(texts.paid_by.format(name=_name(expense.person)))
    return facts


def _shares(
    settings: Settings, session: Session, expense: Expense, factor: Decimal | None
) -> list[str]:
    """Return the line with both shares, or nothing for a personal expense."""
    if expense.kind != SHARED:
        return []
    if factor is None:
        factor = expense.subcategory.category.share_factor
    parts = zip((PERSON_A, PERSON_B), split(expense.amount, factor), strict=True)
    return [
        " / ".join(
            f"{_name(session.get_one(Person, person))} {_money(settings, share)}"
            for person, share in parts
        )
    ]


def _change(old: str, new: str) -> str:
    return old if old == new else f"{old} → {new}"


def _label(subcategory: Subcategory) -> str:
    return f"{subcategory.emoji} {subcategory.name}".strip()


def _name(person: Person) -> str:
    return f"{person.emoji} {person.name}"


def _day(settings: Settings, day: date) -> str:
    return day.strftime(settings.locale.date_format)


def _money(settings: Settings, amount: Decimal) -> str:
    marks = {",": settings.locale.thousands_separator, ".": settings.locale.decimal_separator}
    return f"{amount:,.2f}".translate(str.maketrans(marks))
