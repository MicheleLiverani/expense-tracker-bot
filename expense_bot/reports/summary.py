"""The message that sums up the personal expenses of a week."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from operator import itemgetter

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import Settings, Texts
from expense_bot.db import Expense
from expense_bot.formatting import format_money, format_name


def build_weekly_summary(
    engine: Engine, settings: Settings, texts: Texts, person: str, today: date
) -> str:
    """Sum up the personal expenses of the last complete week, from Monday to Sunday.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people, and the format of amounts and dates.
    texts : Texts
        Gives the sentence.
    person : str
        Name of the person.
    today : date
        Any day of the week after.

    Returns
    -------
    str
        The total, the change from the week before, and the total of each category.
    """
    until = today - timedelta(days=today.isoweekday())
    since = until - timedelta(days=6)
    before = Decimal(0)
    totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    with Session(engine) as session:
        expenses = session.scalars(
            select(Expense)
            .where(Expense.is_personal, Expense.person == settings.people.get_role(person))
            .where(Expense.occurred_on.between(since - timedelta(days=7), until))
        )
        for expense in expenses:
            if expense.occurred_on < since:
                before += expense.amount
            else:
                totals[format_name(expense.subcategory.category)] += expense.amount

    total = sum(totals.values(), Decimal(0))
    sign = "+" if total > before else ""
    text = texts.weekly_summary.format(
        since=since.strftime(settings.locale.date_format),
        until=until.strftime(settings.locale.date_format),
        total=format_money(settings, total),
        change=sign + format_money(settings, total - before),
    )
    largest_first = sorted(totals.items(), key=itemgetter(1), reverse=True)
    lines = [f"{name}: {format_money(settings, amount)}" for name, amount in largest_first]
    return "\n".join([text, "", *lines]) if lines else text
