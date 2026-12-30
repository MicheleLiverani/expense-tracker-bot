"""Excel reports: one of the shared expenses and paybacks, one of what a person bears."""

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import mkdtemp

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE, Role, Settings, Texts
from expense_bot.db import Expense, Settlement, compute_balance

BOLD = Font(name="Calibri", size=11, bold=True)
CENTRED = Alignment(horizontal="center", vertical="center", wrap_text=True)
WRAPPED = Alignment(vertical="top", wrap_text=True)

DAY = "dd/mm/yyyy"
TEXT = "General"
MONEY = "#,##0.00"
PERCENT = "0.00%"
# Width in characters, number format and whose color the header has, in the order of the headers.
type Column = tuple[int, str, Role | None]
SHARED_COLUMNS: tuple[Column, ...] = (
    (12, DAY, None),
    (40, TEXT, None),
    (11, MONEY, None),
    (9, PERCENT, None),
    (11, MONEY, REFERENCE),
    (11, MONEY, OTHER),
    (11, MONEY, REFERENCE),
    (11, MONEY, OTHER),
    (12, MONEY, REFERENCE),
    (12, MONEY, OTHER),
    (26, TEXT, None),
    (30, TEXT, None),
)
PERSONAL_COLUMNS: tuple[Column, ...] = (
    (12, DAY, None),
    (40, TEXT, None),
    (16, TEXT, None),
    (11, MONEY, None),
    (9, PERCENT, None),
    (11, MONEY, None),
    (14, TEXT, None),
    (26, TEXT, None),
    (30, TEXT, None),
)


@dataclass(frozen=True)
class _Row:
    """A row of the table or of the summary, with one cell per column.

    It has the color of the person who paid, if there is one.
    """

    cells: Sequence[object]
    payer: str | None = None
    bold: bool = False


def build_shared_report(
    engine: Engine, settings: Settings, texts: Texts, since: date, until: date
) -> Path | None:
    """Write the report of the shared expenses and paybacks.

    Each row gives what it adds to the balance: for an expense, what a person paid minus their
    share. The first row is the balance before the period, so every column adds up to the summary
    under the table, which ends with the balance after the last day.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people with their colors, and the currency, which names the sheet.
    texts : Texts
        Gives the file name, the headers, the labels and the notes.
    since, until : date
        First and last day, both included.

    Returns
    -------
    Path or None
        The file, in its own temporary folder, or None when there is nothing to report.
    """
    with _open_snapshot(engine) as session:
        expenses = session.scalars(
            select(Expense)
            .where(Expense.occurred_on.between(since, until))
            .where(~Expense.is_personal)
        ).all()
        paybacks = session.scalars(
            select(Settlement).where(Settlement.occurred_on.between(since, until))
        ).all()
        entries = sorted([*expenses, *paybacks], key=lambda e: (e.occurred_on, e.created_at))
        if not entries:
            return None

        opening = compute_balance(session, before=since)
        repaid = sum(payback.balance_change for payback in paybacks)
        closing = opening + sum(entry.balance_change for entry in entries)
        first_label = _describe_balance(texts.report_opening, opening, settings, texts)
        last_label = _describe_balance(texts.report_closing, closing, settings, texts)
        rows = [_Row(_list_change_cells(since, first_label, opening), bold=True)]
        rows += [_build_entry_row(entry, settings, texts) for entry in entries]
        summary = [
            _list_change_cells(None, texts.report_opening, opening),
            _list_total_cells(expenses, texts),
            _list_change_cells(None, texts.report_settlements_total, repaid),
            _list_change_cells(until, last_label, closing),
        ]

    reference, other = settings.people.names
    return _write_file(
        name=texts.shared_report_name.format(since=since, until=until),
        settings=settings,
        columns=SHARED_COLUMNS,
        headers=[h.format(reference=reference, other=other) for h in texts.shared_report_headers],
        rows=rows,
        summary=summary,
        notes=texts.shared_report_notes,
    )


def build_personal_report(
    engine: Engine, settings: Settings, texts: Texts, person: str, since: date, until: date
) -> Path | None:
    """Write the report of every expense a person bears, whoever paid.

    It has their personal expenses and their share of the shared ones. An expense they paid but do
    not bear at all is left out, and so are paybacks.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people with their colors, and the currency, which names the sheet.
    texts : Texts
        Gives the file name, the headers, the labels and the notes.
    person : str
        Name of the person.
    since, until : date
        First and last day, both included.

    Returns
    -------
    Path or None
        The file, in its own temporary folder, or None when there is nothing to report.
    """
    role = settings.people.get_role(person)
    share = Expense.share_reference if role == REFERENCE else Expense.share_other
    with _open_snapshot(engine) as session:
        found = session.execute(
            select(Expense, share)
            .where(Expense.occurred_on.between(since, until))
            .where(share > 0)
            .order_by(Expense.occurred_on, Expense.created_at)
        ).all()
        if not found:
            return None

        rows = [
            _Row(
                _list_personal_cells(expense, role, due, settings, texts),
                expense.person,
            )
            for expense, due in found
        ]
        personal = sum(due for expense, due in found if expense.is_personal)
        total = sum(due for _, due in found)

    totals = (
        (texts.report_personal_total, personal),
        (texts.report_shared_total, total - personal),
        (texts.report_expenses_total, total),
    )
    return _write_file(
        name=texts.personal_report_name.format(since=since, until=until),
        settings=settings,
        columns=PERSONAL_COLUMNS,
        headers=[header.format(person=person) for header in texts.personal_report_headers],
        rows=rows,
        summary=[[None, label, *[None] * 3, due, *[None] * 3] for label, due in totals],
        notes=[note.format(person=person) for note in texts.personal_report_notes],
    )


@contextmanager
def _open_snapshot(engine: Engine) -> Generator[Session]:
    """Read in one transaction, so an edit on the admin page cannot fall between two reads."""
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        yield session


def _write_file(
    *,
    name: str,
    settings: Settings,
    columns: Sequence[Column],
    headers: Sequence[str],
    rows: Sequence[_Row],
    summary: Sequence[Sequence[object]],
    notes: Sequence[str],
) -> Path:
    """Write the table, the summary under it and the notes, in a new temporary folder."""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = settings.locale.currency
    # Excel takes six hexadecimal digits, without the # and the transparency.
    fills: dict[str, PatternFill] = {
        role: PatternFill("solid", fgColor=person.color.as_hex("long")[1:7])
        for role, person in zip((REFERENCE, OTHER), settings.people.both, strict=True)
    }
    _append_header(sheet, columns, headers, fills)
    for row in rows:
        _append_row(sheet, columns, row, fills)
    sheet.append([])
    for cells in summary:
        _append_row(sheet, columns, _Row(cells, bold=True), fills)
    sheet.append([])
    for note in notes:
        sheet.append([None, note])

    path = Path(mkdtemp()) / name
    book.save(path)
    return path


def _append_header(
    sheet: Worksheet,
    columns: Sequence[Column],
    headers: Sequence[str],
    fills: Mapping[str, PatternFill],
) -> None:
    """Add the header, and set up the columns and the printed page."""
    sheet.append(headers)
    for cell, (width, _, owner) in zip(sheet[1], columns, strict=True):
        sheet.column_dimensions[cell.column_letter].width = width
        cell.font = BOLD
        cell.alignment = CENTRED
        if owner:
            cell.fill = fills[owner]
    sheet.freeze_panes = "A2"
    sheet.print_title_rows = "1:1"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0  # as many pages as needed
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)


def _append_row(
    sheet: Worksheet, columns: Sequence[Column], row: _Row, fills: Mapping[str, PatternFill]
) -> None:
    """Add one row of the table or of the summary."""
    sheet.append([ILLEGAL_CHARACTERS_RE.sub("", c) if isinstance(c, str) else c for c in row.cells])
    for cell, (_, number_format, _) in zip(sheet[sheet.max_row], columns, strict=True):
        cell.number_format = number_format
        cell.alignment = WRAPPED
        if row.payer:
            cell.fill = fills[row.payer]
        if row.bold:
            cell.font = BOLD
        if cell.data_type == "f":  # text such as "=1+1" is not a formula
            cell.data_type = "s"


def _build_entry_row(entry: Expense | Settlement, settings: Settings, texts: Texts) -> _Row:
    """Return the row of an expense or a payback, coloured by who paid."""
    if isinstance(entry, Expense):
        return _Row(_list_shared_cells(entry), entry.person)
    reference, other = settings.people.names
    payer, payee = (reference, other) if entry.person == REFERENCE else (other, reference)
    line = texts.settlement_line.format(payer=payer, payee=payee)
    label = f"{texts.report_settlement}: {line}"
    cells = _list_change_cells(entry.occurred_on, label, entry.balance_change)
    return _Row(cells, entry.person, bold=True)


def _list_shared_cells(expense: Expense) -> list[object]:
    """Return the cells of the shared report. The person who did not pay has an empty cell."""
    by_reference = expense.person == REFERENCE
    return [
        expense.occurred_on,
        expense.description,
        expense.amount,
        expense.share_factor,
        expense.share_reference,
        expense.share_other,
        expense.amount if by_reference else None,
        None if by_reference else expense.amount,
        expense.balance_change,
        -expense.balance_change,
        expense.subcategory.category.name,
        expense.subcategory.name,
    ]


def _list_personal_cells(
    expense: Expense, role: Role, due: Decimal, settings: Settings, texts: Texts
) -> list[object]:
    """Return the cells of the report of the person with this role, who bears the due part."""
    reference, other = settings.people.names
    return [
        expense.occurred_on,
        expense.description,
        texts.personal if expense.is_personal else texts.shared,
        expense.amount,
        expense.share_factor if role == REFERENCE else 1 - expense.share_factor,
        due,
        reference if expense.person == REFERENCE else other,
        expense.subcategory.category.name,
        expense.subcategory.name,
    ]


def _list_change_cells(day: date | None, label: str, change: Decimal | int) -> list[object]:
    """Return the cells of a row that is not spending: a balance, or paybacks."""
    return [day, label, *[None] * 6, change, -change, None, None]


def _list_total_cells(expenses: Sequence[Expense], texts: Texts) -> list[object]:
    """Return the sums of the expenses."""
    paid = [sum(e.amount for e in expenses if e.person == role) for role in (REFERENCE, OTHER)]
    change = sum(e.balance_change for e in expenses)
    return [
        None,
        texts.report_expenses_total,
        sum(e.amount for e in expenses),
        None,
        sum(e.share_reference for e in expenses),
        sum(e.share_other for e in expenses),
        *paid,
        change,
        -change,
        None,
        None,
    ]


def _describe_balance(label: str, balance: Decimal, settings: Settings, texts: Texts) -> str:
    """Add to a label who owes whom."""
    if not balance:
        return f"{label}: {texts.report_even}"
    reference, other = settings.people.names
    debtor, creditor = (other, reference) if balance > 0 else (reference, other)
    return f"{label}: {texts.report_debt.format(debtor=debtor, creditor=creditor)}"
