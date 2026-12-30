"""Excel report of shared expenses and paybacks."""

from collections.abc import Sequence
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

from expense_bot.config import OTHER, REFERENCE, Settings, Texts
from expense_bot.db import Expense, Settlement, compute_balance

PAID_BY_REFERENCE = PatternFill("solid", fgColor="ADD8E6")
PAID_BY_OTHER = PatternFill("solid", fgColor="FFC0CB")
BOLD = Font(name="Calibri", size=11, bold=True)
CENTRED = Alignment(horizontal="center", vertical="center", wrap_text=True)
WRAPPED = Alignment(vertical="top", wrap_text=True)

DAY = "dd/mm/yyyy"
TEXT = "General"
MONEY = "#,##0.00"
PERCENT = "0.00%"
# Width in characters, number format and header colour, in the order of the headers.
COLUMNS = (
    (12, DAY, None),
    (40, TEXT, None),
    (11, MONEY, None),
    (9, PERCENT, None),
    (11, MONEY, PAID_BY_REFERENCE),
    (11, MONEY, PAID_BY_OTHER),
    (11, MONEY, PAID_BY_REFERENCE),
    (11, MONEY, PAID_BY_OTHER),
    (12, MONEY, PAID_BY_REFERENCE),
    (12, MONEY, PAID_BY_OTHER),
    (26, TEXT, None),
    (30, TEXT, None),
)


def build_report(
    engine: Engine, settings: Settings, texts: Texts, since: date, until: date
) -> Path | None:
    """Write the report.

    Each row gives what it adds to the balance: for an expense, what a person paid minus their
    share. The first row is the balance before the period, so every column adds up to the summary
    under the table, which ends with the balance after the last day.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people and the currency, which names the sheet.
    texts : Texts
        Gives the file name, the headers, the labels and the notes.
    since, until : date
        First and last day, both included.

    Returns
    -------
    Path or None
        The file, in its own temporary folder, or None when there is nothing to report.
    """
    with Session(engine) as session:
        # One transaction, so an edit on the admin page cannot fall between two reads.
        session.connection().exec_driver_sql("BEGIN")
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

        book = Workbook()
        sheet = book.worksheets[0]
        sheet.title = settings.locale.currency
        _append_header(sheet, settings, texts)
        label = _describe_balance(texts.report_opening, opening, settings, texts)
        _append_row(sheet, _list_change_cells(since, label, opening), bold=True)
        for entry in entries:
            _append_entry(sheet, entry, settings, texts)

        sheet.append([])
        label = _describe_balance(texts.report_closing, closing, settings, texts)
        for cells in (
            _list_change_cells(None, texts.report_opening, opening),
            _list_total_cells(expenses, texts),
            _list_change_cells(None, texts.report_settlements_total, repaid),
            _list_change_cells(until, label, closing),
        ):
            _append_row(sheet, cells, bold=True)

        sheet.append([])
        for note in texts.report_notes:
            sheet.append([None, note])

    path = Path(mkdtemp()) / texts.report_name.format(since=since, until=until)
    book.save(path)
    return path


def _append_header(sheet: Worksheet, settings: Settings, texts: Texts) -> None:
    """Add the header, and set up the columns and the printed page."""
    reference, other = settings.people.names
    sheet.append([h.format(reference=reference, other=other) for h in texts.report_headers])
    for cell, (width, _, fill) in zip(sheet[1], COLUMNS, strict=True):
        sheet.column_dimensions[cell.column_letter].width = width
        cell.font = BOLD
        cell.alignment = CENTRED
        if fill:
            cell.fill = fill
    sheet.freeze_panes = "A2"
    sheet.print_title_rows = "1:1"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0  # as many pages as needed
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)


def _append_entry(
    sheet: Worksheet, entry: Expense | Settlement, settings: Settings, texts: Texts
) -> None:
    """Add an expense or a payback, coloured by who paid."""
    by_reference = entry.person == REFERENCE
    fill = PAID_BY_REFERENCE if by_reference else PAID_BY_OTHER
    if isinstance(entry, Expense):
        _append_row(sheet, _list_expense_cells(entry), fill=fill)
        return
    reference, other = settings.people.names
    payer, payee = (reference, other) if by_reference else (other, reference)
    line = texts.settlement_line.format(payer=payer, payee=payee)
    label = f"{texts.report_settlement}: {line}"
    cells = _list_change_cells(entry.occurred_on, label, entry.balance_change)
    _append_row(sheet, cells, fill=fill, bold=True)


def _append_row(
    sheet: Worksheet, cells: list[object], fill: PatternFill | None = None, bold: bool = False
) -> None:
    """Add one row of the table or of the summary."""
    sheet.append(cells)
    for cell, (_, number_format, _) in zip(sheet[sheet.max_row], COLUMNS, strict=True):
        cell.number_format = number_format
        cell.alignment = WRAPPED
        if fill:
            cell.fill = fill
        if bold:
            cell.font = BOLD
        if cell.data_type == "f":  # text such as "=1+1" is not a formula
            cell.data_type = "s"


def _list_expense_cells(expense: Expense) -> list[object]:
    """Return the cells of an expense. The person who did not pay has an empty cell."""
    by_reference = expense.person == REFERENCE
    return [
        expense.occurred_on,
        ILLEGAL_CHARACTERS_RE.sub("", expense.description),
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
