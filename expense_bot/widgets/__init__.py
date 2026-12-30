"""Widgets: small interactive panels that show query results inside a private chat.

A widget is one HTML page that Telegram draws in a message, without network access. This module
chooses and formats every number, and the HTML files next to it only draw them. Telegram describes
what the HTML can use on https://core.telegram.org/bots/widgets.
"""

import json
import zlib
from calendar import monthrange
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any, TypedDict

from sqlalchemy import ColumnElement, Engine, and_, func, or_, select
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE, Role, Settings, Texts
from expense_bot.db import (
    Category,
    Expense,
    Named,
    Settlement,
    Subcategory,
    compute_balance,
    open_snapshot,
)

_FOLDER = Path(__file__).parent
_MAX_COMPRESSED_BYTES = 4096  # set by Telegram, after zlib at level 9
# Telegram cuts a widget at 600 pixels, so no view can have many rows.
_MAX_CATEGORIES = 8
_MAX_CATEGORIES_IN_TREND = 6
_MAX_NAME_CHARS = 40
_MAX_LISTED = 60


class Widget(TypedDict):
    """A widget to send. A plain dictionary, because the checkpointer stores it.

    The caption says the main number, for when there is no answer of the model to put there, or
    when Telegram refuses the widget.
    """

    html: str
    caption: str


def describe_balance(settings: Settings, balance: Decimal) -> str:
    """Tell the model who owes whom."""
    if not balance:
        return "Nobody owes anything"
    debtor, creditor = _order_by_debt(settings, balance)
    return f"{debtor} owes {creditor} {abs(balance):.2f} {settings.locale.currency}"


def build_category_totals(
    engine: Engine, settings: Settings, texts: Texts, owner: Role | None, since: date, until: date
) -> tuple[str, Widget | None]:
    """Show the total of each category. Tapping one opens its subcategories.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, the currency and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    owner : {"reference", "other"} or None
        Whose personal expenses to show. None shows the shared ones.
    since, until : date
        First and last day, both included.

    Returns
    -------
    tuple[str, Widget or None]
        What to tell the model, and the widget, or None when there is nothing to show.
    """
    with open_snapshot(engine) as session:
        expenses = _load_expenses(session, owner, since, until)
        if not expenses:
            return f"No expenses from {since} to {until}. No widget was sent.", None
        by_category = _group(expenses, lambda expense: expense.subcategory.category)
        categories = _add_up(by_category)
        parts = [
            _add_up(_group(found, lambda expense: expense.subcategory))
            for found in by_category.values()
        ]
    shown = _fold(categories, _MAX_CATEGORIES, texts)
    if len(categories) > _MAX_CATEGORIES:
        parts[_MAX_CATEGORIES - 1 :] = [categories[_MAX_CATEGORIES - 1 :]]

    total = _sum(expenses)
    title = f"{_name_scope(owner, settings, texts)} · {_name_period(since, until, settings, texts)}"
    rows = [
        [*bar, _build_bars(_fold(part, _MAX_CATEGORIES, texts), settings)]
        for bar, part in zip(_build_bars(shown, settings), parts, strict=True)
    ]
    data = {
        "title": title,
        "total": settings.locale.format_money(total),
        "currency": settings.locale.currency,
        "back": texts.widget_back,
        "rows": rows,
    }
    summary = (
        f"{_describe_scope(owner, settings)} from {since} to {until}: {total:.2f}"
        f" {settings.locale.currency} in total. {_list_amounts(categories)}"
    )
    return summary, _build_widget("categories", data, f"{title}: {_format_price(total, settings)}")


def build_monthly_trend(
    engine: Engine, settings: Settings, texts: Texts, owner: Role | None, today: date, months: int
) -> tuple[str, Widget | None]:
    """Show the total of each month up to the current one. Tapping one opens its categories.

    Months before the very first expense are left out, and later months without expenses count as
    zero. The average leaves the current month out, because it is not finished.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, the currency and the format of amounts.
    texts : Texts
        Gives the labels and the names of the months.
    owner : {"reference", "other"} or None
        Whose personal expenses to show. None shows the shared ones.
    today : date
        The last day to count.
    months : int
        How many months to show, the current one included.

    Returns
    -------
    tuple[str, Widget or None]
        What to tell the model, and the widget, or None when there is nothing to show.
    """
    since = _go_back(today, months - 1)
    with open_snapshot(engine) as session:
        expenses = _load_expenses(session, owner, since, today)
        if not expenses:
            return f"No expenses from {since} to {today}. No widget was sent.", None
        oldest = session.scalars(select(func.min(Expense.occurred_on)).where(_is_of(owner))).one()
        by_month: dict[date, list[Expense]] = {
            month: []
            for month in (_go_back(today, back) for back in reversed(range(months)))
            if month >= oldest.replace(day=1)
        }
        for expense in expenses:
            by_month[expense.occurred_on.replace(day=1)].append(expense)
        totals = {month: _sum(found) for month, found in by_month.items()}
        categories = {
            month: _add_up(_group(by_month[month], lambda expense: expense.subcategory.category))
            for month in totals
        }

    finished = list(totals.values())[:-1]
    average = sum(finished, Decimal(0)) / len(finished) if finished else None
    highest = max(totals, key=lambda month: totals[month])
    title = _name_scope(owner, settings, texts)
    data = _build_trend_data(totals, categories, average, highest, title, settings, texts)
    period = f"{_name_month(min(totals), texts)} - {_name_month(today, texts)}"
    caption = f"{title} · {period}: {_format_price(sum(totals.values(), Decimal(0)), settings)}"
    scope = _describe_scope(owner, settings)
    summary = f"{scope}, total per month, the last one not finished: " + "; ".join(
        f"{month:%Y-%m} {total:.2f}" for month, total in totals.items()
    )
    if average is not None:
        summary += f". Average of the finished months: {average:.2f}"
    return f"{summary}. In {settings.locale.currency}.", _build_widget("trend", data, caption)


def build_expense_list(
    engine: Engine,
    settings: Settings,
    texts: Texts,
    owner: Role | None,
    since: date,
    until: date,
    label: str | None = None,
) -> tuple[str, Widget | None]:
    """List expenses from the newest, in pages. Shared ones can be filtered by who paid.

    A long list leaves out the oldest expenses, and says so. The totals count all of them.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, the currency and the format of amounts and dates.
    texts : Texts
        Gives the labels.
    owner : {"reference", "other"} or None
        Whose personal expenses to show. None shows the shared ones.
    since, until : date
        First and last day, both included.
    label : str or None
        Exact name of the only category or subcategory to list. None lists everything.

    Returns
    -------
    tuple[str, Widget or None]
        What to tell the model, and the widget, or None when there is nothing to show.
    """
    with open_snapshot(engine) as session:
        expenses = _load_expenses(session, owner, since, until, label)
        if not expenses:
            return f"No expenses from {since} to {until}. No widget was sent.", None
        with_year = since.year != until.year
        rows = [
            _build_list_row(expense, owner, with_year, settings, texts)
            for expense in expenses[:_MAX_LISTED]
        ]

    total = _sum(expenses)
    groups = [(texts.widget_everyone, expenses)]
    if owner is None:  # personal expenses are all paid by their owner
        groups += [
            (name, [expense for expense in expenses if expense.person == role])
            for name, role in zip(settings.people.names, (REFERENCE, OTHER), strict=True)
        ]
    parts = [_name_scope(owner, settings, texts), label]
    title = " · ".join(filter(None, [*parts, _name_period(since, until, settings, texts)]))
    caption = f"{title}: {_format_price(total, settings)}"

    def build(shown: int) -> Widget:
        kept = {expense.id for expense in expenses[:shown]}
        filters = []
        for name, group in groups:
            count = sum(expense.id in kept for expense in group)
            cut = count < len(group)
            note = texts.widget_newest.format(shown=count, count=len(group)) if cut else ""
            filters.append([name, _format_price(_sum(group), settings), note])
        data = {"title": title, "filters": filters, "rows": rows[:shown]}
        return _build_widget("expenses", data, caption)

    shown = len(rows)
    while not _fits(widget := build(shown)) and shown > 1:
        shown = shown * 4 // 5
    scope = _describe_scope(owner, settings) + (f", only {label}" if label else "")
    summary = f"{scope}, from {since} to {until}: {len(expenses)}, {total:.2f} in total"
    summary += "".join(f"; {name} paid {_sum(group):.2f}" for name, group in groups[1:])
    return f"{summary}. In {settings.locale.currency}.", widget


def build_balance(engine: Engine, settings: Settings, texts: Texts) -> tuple[str, Widget | None]:
    """Show who owes whom, and how the shared expenses and the paybacks lead there.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the people, the currency and the format of amounts.
    texts : Texts
        Gives the labels.

    Returns
    -------
    tuple[str, Widget or None]
        What to tell the model, and the widget, or None when nothing is saved yet.
    """
    with open_snapshot(engine) as session:
        expenses = session.scalars(select(Expense).where(~Expense.is_personal)).all()
        paybacks = session.scalars(select(Settlement)).all()
        balance = compute_balance(session)
        summary = describe_balance(settings, balance)
        if not (expenses or paybacks):
            return f"{summary}. Nothing is saved yet, so no widget was sent.", None
        paid = [_sum(e for e in expenses if e.person == role) for role in (REFERENCE, OTHER)]
        shares = [
            sum((e.share_reference for e in expenses), Decimal(0)),
            sum((e.share_other for e in expenses), Decimal(0)),
        ]
        repaid = sum((payback.balance_change for payback in paybacks), Decimal(0))

    title = texts.report_even.capitalize()
    if balance:
        debtor, creditor = _order_by_debt(settings, balance)
        title = texts.report_debt.format(debtor=debtor, creditor=creditor)
    price = _format_price(abs(balance), settings)
    data = {
        "title": title,
        "total": price,
        "names": settings.people.names,
        "bars": [
            [label, _compute_percent(parts[0], sum(parts, Decimal(0)))]
            for label, parts in ((texts.widget_who_paid, paid), (texts.widget_who_owed, shares))
            if any(parts)
        ],
        "rows": [
            [texts.widget_paid, *(settings.locale.format_money(amount) for amount in paid)],
            [texts.widget_share, *(_format_change(-share, settings) for share in shares)],
            [texts.widget_paybacks, *(_format_change(c, settings) for c in (repaid, -repaid))],
            [texts.widget_balance, *(_format_change(c, settings) for c in (balance, -balance))],
        ],
    }
    return summary, _build_widget("balance", data, f"{title}: {price}" if balance else title)


def _load_expenses(
    session: Session, owner: Role | None, since: date, until: date, label: str | None = None
) -> Sequence[Expense]:
    """Return the shared expenses, or the personal ones of a person, from the newest."""
    query = (
        select(Expense)
        .where(Expense.occurred_on.between(since, until))
        .where(_is_of(owner))
        .order_by(Expense.occurred_on.desc(), Expense.created_at.desc(), Expense.id.desc())
    )
    if label is not None:
        query = (
            query.join(Expense.subcategory)
            .join(Subcategory.category)
            .where(or_(Category.name == label, Subcategory.name == label))
        )
    return session.scalars(query).all()


def _is_of(owner: Role | None) -> ColumnElement[bool]:
    """Select the personal expenses of a person, or the shared ones."""
    if owner is None:
        return ~Expense.is_personal
    return and_(Expense.is_personal, Expense.person == owner)


def _group(
    expenses: Iterable[Expense], get_group: Callable[[Expense], Named]
) -> dict[Named, list[Expense]]:
    """Return the expenses of each group. The group with the highest total comes first."""
    groups: defaultdict[Named, list[Expense]] = defaultdict(list)
    for expense in expenses:
        groups[get_group(expense)].append(expense)
    return dict(sorted(groups.items(), key=lambda item: _sum(item[1]), reverse=True))


def _add_up(groups: dict[Named, list[Expense]]) -> list[tuple[str, Decimal]]:
    """Return the name and the total of each group."""
    return [(_name(group), _sum(expenses)) for group, expenses in groups.items()]


def _sum(expenses: Iterable[Expense]) -> Decimal:
    return sum((expense.amount for expense in expenses), Decimal(0))


def _fold(totals: list[tuple[str, Decimal]], limit: int, texts: Texts) -> list[tuple[str, Decimal]]:
    """Add up the smallest groups in one row when there are more than the limit."""
    if len(totals) <= limit:
        return totals
    rest = sum((total for _, total in totals[limit - 1 :]), Decimal(0))
    return [*totals[: limit - 1], (texts.widget_other_categories, rest)]


def _build_bars(totals: list[tuple[str, Decimal]], settings: Settings) -> list[list[Any]]:
    """Return the name, the amount and the length in percent of each bar."""
    longest = max(total for _, total in totals)
    return [
        [name, settings.locale.format_money(total), _compute_percent(total, longest)]
        for name, total in totals
    ]


def _build_trend_data(
    totals: dict[date, Decimal],
    categories: dict[date, list[tuple[str, Decimal]]],
    average: Decimal | None,
    highest: date,
    title: str,
    settings: Settings,
    texts: Texts,
) -> dict[str, Any]:
    """Return what the trend widget draws. Heights are in percent of the chart."""
    top = totals[highest] * Decimal("1.12")  # leaves room above the highest column
    bars, before = [], None
    for month, total in totals.items():
        if month == max(totals):
            change = texts.widget_in_progress
        elif before is not None:
            change = texts.widget_change.format(
                change=_format_change(total - totals[before], settings),
                month=texts.widget_months[before.month - 1],
            )
        else:
            change = ""
        rows = [
            [name, settings.locale.format_money(amount)]
            for name, amount in _fold(categories[month], _MAX_CATEGORIES_IN_TREND, texts)
        ]
        height = _compute_percent(total, top)
        short = texts.widget_months[month.month - 1][:3]
        price = _format_price(total, settings)
        bars.append([_name_month(month, texts), short, price, height, change, rows])
        before = month
    line = None
    if average is not None:
        label = texts.widget_average.format(amount=settings.locale.format_money(average))
        line = [label, _compute_percent(average, top)]
    grid = [
        [settings.locale.format_money(tick)[:-3], _compute_percent(tick, top)]
        for tick in _choose_ticks(totals[highest])
    ]
    start = list(totals).index(highest)
    return {"title": title, "months": bars, "average": line, "grid": grid, "start": start}


def _build_list_row(
    expense: Expense, owner: Role | None, with_year: bool, settings: Settings, texts: Texts
) -> list[Any]:
    """Return the day, the two lines of text, the amount and who paid, as a filter number."""
    month = texts.widget_months[expense.occurred_on.month - 1][:3]
    day = f"{expense.occurred_on.day} {month}"
    if with_year:
        day += f" {expense.occurred_on:%y}"
    subcategory = expense.subcategory
    payer = 1 if expense.person == REFERENCE else 2
    details = [settings.people.names[payer - 1]] if owner is None else []
    if expense.description:
        details.append(_shorten(subcategory.name))
    title = f"{subcategory.emoji} {_shorten(expense.description or subcategory.name)}".strip()
    amount = settings.locale.format_money(expense.amount)
    return [day, title, " · ".join(details), amount, payer]


def _build_widget(name: str, data: dict[str, Any], caption: str) -> Widget:
    """Put the data in one of the HTML files."""
    html = (_FOLDER / f"{name}.html").read_text(encoding="utf-8")
    style = (_FOLDER / "base.css").read_text(encoding="utf-8")
    # Every text is escaped here, so a description can never become a tag or end the script.
    values = json.dumps(_escape(data), ensure_ascii=False, separators=(",", ":"))
    return {"html": html.replace("$STYLE", style).replace("$DATA", values), "caption": caption}


def _escape(value: Any) -> Any:
    """Escape every text inside nested lists and dictionaries."""
    if isinstance(value, str):
        return escape(value)
    if isinstance(value, dict):
        return {key: _escape(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_escape(item) for item in value]
    return value


def _fits(widget: Widget) -> bool:
    """Tell whether Telegram accepts the size of a widget."""
    return len(zlib.compress(widget["html"].encode(), 9)) <= _MAX_COMPRESSED_BYTES


def _order_by_debt(settings: Settings, balance: Decimal) -> tuple[str, str]:
    """Return who owes, then who is owed. The balance cannot be zero."""
    reference, other = settings.people.names
    return (other, reference) if balance > 0 else (reference, other)


def _choose_ticks(top: Decimal) -> list[Decimal]:
    """Return zero and up to three round amounts, none above the top."""
    step = Decimal(1)
    while step * 4 <= top:
        # 1, 2, 5, 10, 20, 50 and so on.
        step *= Decimal("2.5") if str(step.normalize()).startswith("2") else 2
    return [step * i for i in range(4) if step * i <= top]


def _compute_percent(part: Decimal, whole: Decimal) -> float:
    """Return a part in percent, with one decimal. Nothing out of nothing is zero."""
    return round(float(part / whole * 100), 1) if whole else 0


def _go_back(day: date, months: int) -> date:
    """Return the first day of the month that many months before."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month + 1, 1)


def _name(named: Named) -> str:
    """Return the emoji and the name, short enough for one row."""
    return f"{named.emoji} {_shorten(named.name)}".strip()


def _shorten(text: str) -> str:
    return text if len(text) <= _MAX_NAME_CHARS else f"{text[: _MAX_NAME_CHARS - 1]}…"


def _name_scope(owner: Role | None, settings: Settings, texts: Texts) -> str:
    """Say whose expenses these are."""
    if owner is None:
        return texts.widget_shared
    person = settings.people.reference if owner == REFERENCE else settings.people.other
    return texts.widget_personal.format(person=person.name)


def _describe_scope(owner: Role | None, settings: Settings) -> str:
    """Tell the model whose expenses these are."""
    if owner is None:
        return "Shared expenses"
    person = settings.people.reference if owner == REFERENCE else settings.people.other
    return f"Personal expenses of {person.name}"


def _name_month(day: date, texts: Texts) -> str:
    return f"{texts.widget_months[day.month - 1]} {day.year}"


def _name_period(since: date, until: date, settings: Settings, texts: Texts) -> str:
    """Return the month, or both days when the period is not exactly one month."""
    last_day = since.replace(day=monthrange(since.year, since.month)[1])
    if since.day == 1 and until == last_day:
        return _name_month(since, texts)
    days = [day.strftime(settings.locale.date_format) for day in (since, until)]
    return " - ".join(dict.fromkeys(days))


def _format_price(amount: Decimal, settings: Settings) -> str:
    return f"{settings.locale.format_money(amount)} {settings.locale.currency}"


def _format_change(change: Decimal, settings: Settings) -> str:
    """Write an amount with its sign, unless it is zero."""
    sign = "+" if change > 0 else "−" if change < 0 else ""
    return f"{sign}{settings.locale.format_money(abs(change))}"


def _list_amounts(totals: list[tuple[str, Decimal]]) -> str:
    return "; ".join(f"{name} {total:.2f}" for name, total in totals)
