"""Excel report of shared expenses and paybacks."""

from datetime import date
from pathlib import Path
from tempfile import mkdtemp

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE, Settings, Texts
from expense_bot.db import SHARED, Expense, Settlement

PAID_BY_REFERENCE = PatternFill("solid", fgColor="ADD8E6")
PAID_BY_OTHER = PatternFill("solid", fgColor="FFC0CB")
BOLD = Font(bold=True)


def build_report(
    engine: Engine, settings: Settings, texts: Texts, since: date, until: date
) -> Path | None:
    """Write the report.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people and the currency, which names the sheet.
    texts : Texts
        Gives the file name and the headers.
    since, until : date
        First and last day, both included.

    Returns
    -------
    Path or None
        The file, in its own temporary folder, or None when there is nothing to report.
    """
    with Session(engine) as session:
        entries = [
            *session.scalars(
                select(Expense)
                .where(Expense.occurred_on.between(since, until))
                .where(Expense.kind == SHARED)
            ),
            *session.scalars(
                select(Settlement).where(Settlement.occurred_on.between(since, until))
            ),
        ]
        if not entries:
            return None

        reference, other = settings.people.names
        book = Workbook()
        sheet = book.worksheets[0]
        sheet.title = settings.locale.currency
        sheet.append([h.format(reference=reference, other=other) for h in texts.report_headers])
        for entry in sorted(entries, key=lambda e: (e.occurred_on, e.created_at)):
            _append_entry(sheet, entry, texts)

    path = Path(mkdtemp()) / texts.report_name.format(since=since, until=until)
    book.save(path)
    return path


def _append_entry(sheet: Worksheet, entry: Expense | Settlement, texts: Texts) -> None:
    """Add one row, coloured by who paid."""
    paid = [entry.amount if entry.person == role else 0 for role in (REFERENCE, OTHER)]
    sheet.append([*_list_entry_cells(entry, texts), *paid])
    for cell in sheet[sheet.max_row]:
        cell.fill = PAID_BY_REFERENCE if entry.person == REFERENCE else PAID_BY_OTHER
        if isinstance(entry, Settlement):
            cell.font = BOLD
        if cell.data_type == "f":  # text such as "=1+1" is not a formula
            cell.data_type = "s"


def _list_entry_cells(entry: Expense | Settlement, texts: Texts) -> list[object]:
    """Return the cells from the date to the other person's share."""
    if isinstance(entry, Settlement):
        label = texts.report_settlement
        return [entry.occurred_on, None, entry.amount, None, label, None, None, None]
    return [
        entry.occurred_on,
        ILLEGAL_CHARACTERS_RE.sub("", entry.description),
        entry.amount,
        entry.subcategory.category.name,
        entry.subcategory.name,
        entry.share_factor,
        entry.share_reference,
        entry.share_other,
    ]
