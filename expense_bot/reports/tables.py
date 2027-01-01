"""Tables that answer a question in the chat, as the HTML of a rich message.

Our code chooses and writes every number. Telegram lists the tags it accepts on
https://core.telegram.org/bots/api#rich-html-style.
"""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from decimal import Decimal
from html import escape
from typing import Literal

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import REFERENCE, Settings, Texts
from expense_bot.db import Expense, Named, to_money
from expense_bot.formatting import format_money, format_name, format_number

SHOWN = 5  # expenses in sight. The others are in a section to open
LISTED = 50  # expenses in all: Telegram allows 500 blocks in a message
LONGEST_BAR = 12

type Table = tuple[str, str]  # what the model reads, and the HTML that people see
type Period = Literal["week", "month"]


def build_category_table(
    engine: Engine,
    settings: Settings,
    texts: Texts,
    owner: str | None,
    since: date,
    until: date,
    note: str = "",
    previous: tuple[date, date] | None = None,
) -> Table | None:
    """Show the total of each category, and the part of each person when they are shared.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    owner : str or None
        Whose personal expenses to show. None shows the shared ones.
    since, until : date
        First and last day, both included.
    note : str
        A line to write under the table.
    previous : tuple of date or None
        First and last day of a period to compare with. The difference from it takes the
        place of the parts.

    Returns
    -------
    Table or None
        None when there are no expenses.
    """

    def add_up(expenses: Sequence[Expense], earlier: Sequence[Expense]) -> list[str]:
        if previous:
            total = _sum(expenses)
            change = _format_change(settings, total - _sum(earlier))
            return [format_number(settings, total), change]
        parts = [[e.amount for e in expenses]]
        if owner is None:
            parts += [[e.share_reference for e in expenses], [e.share_other for e in expenses]]
        return [format_number(settings, sum(part, Decimal(0))) for part in parts]

    with Session(engine) as session:
        expenses = _load_expenses(session, settings, owner, since, until)
        if not expenses:
            return None
        categories = _group(expenses, lambda expense: expense.subcategory.category)
        earlier = _load_expenses(session, settings, owner, *previous) if previous else []
        before = dict(_group(earlier, lambda expense: expense.subcategory.category))
        # Without the categories of the other period only, the differences would not add up.
        categories += [(name, []) for name in before if name not in dict(categories)]
        names = settings.people.names if owner is None else ()
        columns = (texts.table_difference,) if previous else names
        rows = [
            [texts.table_category, texts.table_total, *columns],
            *([name, *add_up(found, before.get(name, []))] for name, found in categories),
            [texts.table_total, *add_up(expenses, earlier)],
        ]
        subcategories = _list_totals(settings, _group(expenses, lambda e: e.subcategory))
    period = _name_period(settings, texts, since, until)
    count = texts.table_count.format(count=len(expenses), currency=settings.locale.currency)
    html = (
        f"<h3>{escape(f'{_name_owner(texts, owner)}, {period}')}</h3>"
        + _draw_table(rows, strong=(0, len(rows) - 1))
        + (f"<p>{escape(note)}</p>" if note else "")
        + _draw_section(texts.table_subcategories, subcategories)
        + f"<footer>{escape(count)}</footer>"
    )
    totals = "; ".join(f"{name} {_sum(found):.2f}" for name, found in categories)
    return f"{_sum(expenses):.2f} {settings.locale.currency} in total. {totals}", html


def build_summary_table(
    engine: Engine,
    settings: Settings,
    texts: Texts,
    owner: str | None,
    period: Period,
    today: date,
) -> Table:
    """Show the categories of the last complete week or month, and the change from the one before.

    The shared ones show the change of each category too.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    owner : str or None
        Whose personal expenses to show. None shows the shared ones.
    period : Period
        Which one to show. Weeks start on Monday.
    today : date
        Any day of the week or month after.

    Returns
    -------
    Table
        Also when there are no expenses. Its text can take the place of the table.
    """
    since, until = _find_last(period, today)
    earlier = _find_last(period, since)
    with Session(engine) as session:
        total = _sum(_load_expenses(session, settings, owner, since, until))
        before = _sum(_load_expenses(session, settings, owner, *earlier))
    amount = f"{_format_change(settings, total - before)} {settings.locale.currency}"
    template = texts.table_change_week if period == "week" else texts.table_change_month
    change = template.format(amount=amount)
    title = f"{_name_owner(texts, owner)}, {_name_period(settings, texts, since, until)}"
    line = f"{texts.table_total}: {format_money(settings, total)}"
    previous = earlier if owner is None else None
    table = build_category_table(engine, settings, texts, owner, since, until, change, previous)
    empty = f"<h3>{escape(title)}</h3><p>{escape(line)}</p><p>{escape(change)}</p>"
    return f"{title}\n{line}\n{change}", table[1] if table else empty


def build_trend_table(
    engine: Engine, settings: Settings, texts: Texts, owner: str | None, today: date, months: int
) -> Table | None:
    """Show the total of each month up to the current one, and the average.

    The months before the very first expense are left out.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, and the format of amounts.
    texts : Texts
        Gives the labels.
    owner : str or None
        Whose personal expenses to show. None shows the shared ones.
    today : date
        The last day to count. Its month is not finished, so the average leaves it out.
    months : int
        How many months to show at most, the current one included.

    Returns
    -------
    Table or None
        None when there are no expenses.
    """
    since = today.replace(day=1)
    for _ in range(months - 1):
        since = (since - timedelta(days=1)).replace(day=1)
    with Session(engine) as session:
        expenses = _load_expenses(session, settings, owner, date.min, today)
        if not expenses or expenses[0].occurred_on < since:
            return None
        by_month: dict[date, list[Expense]] = {}
        # The months before the very first expense would lower the average.
        month = max(since, expenses[-1].occurred_on.replace(day=1))
        while month <= today:
            by_month[month] = [e for e in expenses if e.occurred_on.replace(day=1) == month]
            month = (month + timedelta(days=31)).replace(day=1)
        totals = {month: _sum(found) for month, found in by_month.items()}
        highest = max(totals, key=lambda month: totals[month])
        categories = _list_totals(
            settings, _group(by_month[highest], lambda e: e.subcategory.category)
        )

    *finished, current = totals
    rows = []
    for month, total in totals.items():
        label = texts.months[month.month - 1][:3]
        if month == current:
            label = texts.table_in_progress.format(month=label)
        # Any expense gets a bar, however short.
        bar = "█" * max(1, round(LONGEST_BAR * total / totals[highest])) if total else "–"
        rows.append([label, bar, format_number(settings, total)])
    html = f"<h3>{escape(_name_owner(texts, owner))}</h3>"
    html += _draw_table(rows, strong=(list(totals).index(highest),), left=2)
    summary = "Total of each month, the last one not finished: "
    summary += "; ".join(f"{month:%Y-%m} {total:.2f}" for month, total in totals.items())
    if finished:
        average = to_money(sum(totals[month] for month in finished) / Decimal(len(finished)))
        line = texts.table_average.format(amount=format_money(settings, average))
        html += f"<p>{escape(line)}</p>"
        summary += f". The finished months are {average:.2f} on average"
    title = texts.table_highest.format(month=f"{texts.months[highest.month - 1]} {highest.year}")
    return summary, html + _draw_section(title, categories)


def build_expense_table(
    engine: Engine,
    settings: Settings,
    texts: Texts,
    owner: str | None,
    since: date,
    until: date,
    label: str | None = None,
) -> Table | None:
    """List the expenses of a period from the newest, and their total.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    owner : str or None
        Whose personal expenses to show. None shows the shared ones.
    since, until : date
        First and last day, both included.
    label : str or None
        Name of the only category or subcategory to list. None lists everything.

    Returns
    -------
    Table or None
        None when there are no expenses.
    """
    with Session(engine) as session:
        expenses = [
            expense
            for expense in _load_expenses(session, settings, owner, since, until)
            if label in (None, expense.subcategory.name, expense.subcategory.category.name)
        ]
        if not expenses:
            return None
        rows = []
        for expense in expenses[:LISTED]:
            day = _name_day(texts, expense.occurred_on)
            if since.year != until.year:
                day += f" {expense.occurred_on:%y}"
            # Everybody pays their own personal expenses.
            payer = [_name_payer(settings, expense)] if owner is None else []
            amount = format_number(settings, expense.amount)
            rows.append([day, _name_expense(expense), *payer, amount])
    header = [texts.table_day, texts.table_expense]
    header += [texts.table_payer] if owner is None else []
    header += [settings.locale.currency]
    left = len(header) - 1  # only the amounts go to the right
    period = _name_period(settings, texts, since, until)
    title = ", ".join(filter(None, [_name_owner(texts, owner), label, period]))
    html = f"<h3>{escape(title)}</h3>" + _draw_table([header, *rows[:SHOWN]], (0,), left)
    if rows[SHOWN:]:
        html += _draw_section(texts.table_more, _draw_table(rows[SHOWN:], left=left))
    total = _sum(expenses)
    html += f"<p>{escape(f'{texts.table_total}: {format_money(settings, total)}')}</p>"
    if len(expenses) > LISTED:
        html += f"<footer>{escape(texts.table_newest.format(count=LISTED))}</footer>"
    return f"{len(expenses)} expenses, {total:.2f} {settings.locale.currency} in total", html


def _find_last(period: Period, day: date) -> tuple[date, date]:
    """Return the first and last day of the last week or month that ended before a day."""
    if period == "week":
        until = day - timedelta(days=day.isoweekday())
        return until - timedelta(days=6), until
    until = day - timedelta(days=day.day)
    return until.replace(day=1), until


def _load_expenses(
    session: Session, settings: Settings, owner: str | None, since: date, until: date
) -> Sequence[Expense]:
    """Return the shared expenses, or the personal ones of a person, from the newest."""
    query = (
        select(Expense)
        .where(Expense.occurred_on.between(since, until))
        .order_by(Expense.occurred_on.desc(), Expense.created_at.desc(), Expense.id.desc())
    )
    if owner is None:
        return session.scalars(query.where(~Expense.is_personal)).all()
    role = settings.people.get_role(owner)
    return session.scalars(query.where(Expense.is_personal, Expense.person == role)).all()


def _group(
    expenses: Iterable[Expense], get_group: Callable[[Expense], Named]
) -> list[tuple[str, list[Expense]]]:
    """Return the name and the expenses of each group. The highest total comes first."""
    groups: defaultdict[str, list[Expense]] = defaultdict(list)
    for expense in expenses:
        groups[format_name(get_group(expense))].append(expense)
    return sorted(groups.items(), key=lambda group: _sum(group[1]), reverse=True)


def _sum(expenses: Iterable[Expense]) -> Decimal:
    return sum((expense.amount for expense in expenses), Decimal(0))


def _format_change(settings: Settings, change: Decimal) -> str:
    return ("+" if change > 0 else "") + format_number(settings, change)


def _name_owner(texts: Texts, owner: str | None) -> str:
    return texts.table_shared if owner is None else texts.table_personal.format(person=owner)


def _name_expense(expense: Expense) -> str:
    """Return the description, or the subcategory for old expenses that have none."""
    subcategory = expense.subcategory
    return f"{subcategory.emoji} {expense.description or subcategory.name}".strip()


def _name_payer(settings: Settings, expense: Expense) -> str:
    reference, other = settings.people.names
    return reference if expense.person == REFERENCE else other


def _name_day(texts: Texts, day: date) -> str:
    return f"{day.day} {texts.months[day.month - 1][:3]}"


def _name_period(settings: Settings, texts: Texts, since: date, until: date) -> str:
    """Return the month, or both days when the period is not exactly one month."""
    if since.day == 1 and until == since.replace(day=monthrange(since.year, since.month)[1]):
        return f"{texts.months[since.month - 1]} {since.year}"
    return " - ".join(day.strftime(settings.locale.date_format) for day in (since, until))


def _draw_table(rows: Iterable[Sequence[str]], strong: Sequence[int] = (), left: int = 1) -> str:
    """Draw rows of text. The strong ones stand out, and the first columns go to the left."""
    html = ""
    for number, row in enumerate(rows):
        tag = "th" if number in strong else "td"
        cells = (
            f'<{tag} align="{"left" if column < left else "right"}">{escape(text)}</{tag}>'
            for column, text in enumerate(row)
        )
        html += f"<tr>{''.join(cells)}</tr>"
    return f"<table bordered striped compact>{html}</table>"


def _draw_section(title: str, html: str) -> str:
    """Put some HTML in a section that opens with a tap."""
    return f"<details><summary>{escape(title)}</summary>{html}</details>"


def _draw_list(lines: Iterable[str]) -> str:
    return f"<ul>{''.join(f'<li>{escape(line)}</li>' for line in lines)}</ul>"


def _list_totals(settings: Settings, groups: Iterable[tuple[str, list[Expense]]]) -> str:
    """List the total of each group."""
    return _draw_list(f"{name}: {format_number(settings, _sum(found))}" for name, found in groups)
