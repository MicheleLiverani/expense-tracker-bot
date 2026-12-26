"""Excel report of shared expenses and paybacks."""

from collections import defaultdict
from datetime import date
from pathlib import Path
from tempfile import mkdtemp

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.config import Settings, Texts
from expense_bot.db import PERSON_A, PERSON_B, SHARED, Expense, Settlement

PAID_BY_A = PatternFill("solid", fgColor="ADD8E6")
PAID_BY_B = PatternFill("solid", fgColor="FFC0CB")
BOLD = Font(bold=True)


def build_report(
    engine: Engine, settings: Settings, texts: Texts, since: date, until: date
) -> Path | None:
    """Write the report, with one sheet per currency.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives the two people.
    texts : Texts
        Gives the file name and the headers.
    since, until : date
        First and last day, both included.

    Returns
    -------
    Path or None
        The file, in its own temporary folder, or None when there is nothing to report.
    """
    a, b = settings.people.names
    sheets: defaultdict[str, list[Expense | Settlement]] = defaultdict(list)
    with Session(engine) as session:
        for table in (Expense, Settlement):
            query = select(table).where(table.occurred_on.between(since, until))
            if table is Expense:
                query = query.where(Expense.kind == SHARED)
            for entry in session.scalars(query):
                sheets[entry.currency].append(entry)
        if not sheets:
            return None

        book = Workbook()
        book.remove(book.worksheets[0])
        for currency, entries in sorted(sheets.items()):
            sheet = book.create_sheet(currency)
            sheet.append([header.format(a=a, b=b) for header in texts.report_headers])
            for entry in sorted(entries, key=lambda e: (e.occurred_on, e.created_at)):
                paid = [
                    entry.amount if entry.person_id == person else 0
                    for person in (PERSON_A, PERSON_B)
                ]
                sheet.append([*_list_entry_cells(entry, texts), *paid])
                row = sheet[sheet.max_row]
                for cell in row:
                    cell.fill = PAID_BY_A if entry.person_id == PERSON_A else PAID_BY_B
                    if isinstance(entry, Settlement):
                        cell.font = BOLD
                    if cell.data_type == "f":  # text such as "=1+1" is not a formula
                        cell.data_type = "s"

    name = texts.report_name.format(since=since, until=until)
    path = Path(mkdtemp()) / name
    book.save(path)
    return path


def _list_entry_cells(entry: Expense | Settlement, texts: Texts) -> list[object]:
    """Return the cells from the date to B's share."""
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
        entry.share_a,
        entry.share_b,
    ]
