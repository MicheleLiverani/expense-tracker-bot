from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest
from sqlalchemy.orm import Session

from expense_bot.config import OTHER, REFERENCE, Settings
from expense_bot.db import Expense, Settlement, Subcategory, compute_balance, find_by_name
from expense_bot.report import _list_personal_cells, build_personal_report, build_shared_report

DAY = date(2026, 12, 26)


@pytest.fixture
def report(engine, settings, texts):
    def _report(since=date(2026, 12, 1), until=date(2026, 12, 31)):
        path = build_shared_report(engine, settings, texts, since, until)
        return path and openpyxl.load_workbook(path)

    return _report


@pytest.fixture
def personal_report(engine, settings, texts):
    def _personal_report(person="Anna", since=date(2026, 12, 1), until=date(2026, 12, 31)):
        path = build_personal_report(engine, settings, texts, person, since, until)
        return path and openpyxl.load_workbook(path)

    return _personal_report


@pytest.fixture
def pay_back(engine):
    """Save a payback. Defaults to one from the other person to the reference person."""

    def _pay_back(amount, person=OTHER, occurred_on=DAY):
        with Session(engine) as session, session.begin():
            session.add(Settlement(occurred_on=occurred_on, amount=Decimal(amount), person=person))

    return _pay_back


def read_sections(book):
    """Read the rows of the table, of the summary and of the notes, separated by empty rows."""
    found = [[]]
    for row in book["EUR"].iter_rows(values_only=True):
        if any(value is not None for value in row):
            found[-1].append(row)
        else:
            found.append([])
    table, summary, notes = found
    return table, summary, notes


@pytest.fixture
def sections(report):
    return lambda **period: read_sections(report(**period))


def move(day, description, amount):
    """Build a row that only changes the balance."""
    moment = day and datetime(day.year, day.month, day.day)
    return (moment, description, *[None] * 6, amount, -amount, None, None)


def test_report_contents(report, sections, add, pay_back):
    add("20.00", person=REFERENCE, occurred_on=date(2026, 12, 27))
    add("10.00", "Ristoranti e Bar", person=OTHER, description="Pizza", occurred_on=DAY)
    add("99.00", share_factor=Decimal(1), description="Segreto")
    add("99.00", person=OTHER, share_factor=Decimal(0), description="Segreto")
    assert report().sheetnames == ["EUR"]
    (header, _opening, pizza, shop), _summary, _notes = sections()
    assert header == (
        "Data",
        "Descrizione",
        "Totale",
        "% Anna",
        "Quota Anna",
        "Quota Bruno",
        "Pagato Anna",
        "Pagato Bruno",
        "Differenza Anna",
        "Differenza Bruno",
        "Categoria",
        "Sottocategoria",
    )
    assert pizza == (
        datetime(2026, 12, 26),
        "Pizza",
        10,
        0.5,
        5,
        5,
        None,
        10,
        -5,
        5,
        "Tempo Libero e Svago",
        "Ristoranti e Bar",
    )
    assert shop == (
        datetime(2026, 12, 27),
        "Eurospin",
        20,
        0.6398,
        12.8,
        7.2,
        20,
        None,
        7.2,
        -7.2,
        "Spesa e Alimentari",
        "Supermercato",
    )


def test_payback_says_who_paid_whom(sections, pay_back):
    pay_back("2.20", occurred_on=date(2026, 12, 27))
    pay_back("1.10", person=REFERENCE, occurred_on=date(2026, 12, 28))
    (_header, _opening, *paybacks), _summary, _notes = sections()
    assert paybacks == [
        move(date(2026, 12, 27), "Rimborso: Bruno → Anna", -2.2),
        move(date(2026, 12, 28), "Rimborso: Anna → Bruno", 1.1),
    ]


def test_balance_at_the_start_and_at_the_end(sections, add):
    add("20.00", occurred_on=date(2026, 11, 30))
    add("10.00", "Ristoranti e Bar", person=OTHER, occurred_on=date(2026, 12, 1))
    add("50.00", "Ristoranti e Bar", person=OTHER, occurred_on=date(2026, 12, 31))
    add("99.00", occurred_on=date(2027, 1, 1))
    (_header, opening, *_entries), summary, _notes = sections()
    assert opening == move(date(2026, 12, 1), "Saldo iniziale: Bruno deve a Anna", 7.2)
    assert summary[-1] == move(date(2026, 12, 31), "Saldo finale: Anna deve a Bruno", -22.8)


def test_balance_of_zero_names_nobody(sections, add, pay_back):
    add("20.00")
    pay_back("7.20")
    (_header, opening, *_entries), summary, _notes = sections()
    assert opening == move(date(2026, 12, 1), "Saldo iniziale: in pari", 0)
    assert summary[-1] == move(date(2026, 12, 31), "Saldo finale: in pari", 0)


def test_summary_explains_the_final_balance(sections, add, pay_back):
    add("500.00", "Ristoranti e Bar", occurred_on=date(2026, 11, 30))
    add("20.00")
    add("30.00")
    add("10.00", "Ristoranti e Bar", person=OTHER)
    pay_back("8.00")
    pay_back("3.00", person=REFERENCE)
    _table, summary, _notes = sections()
    assert summary == [
        move(None, "Saldo iniziale", 250),
        (None, "Totale spese", 60, None, 36.99, 23.01, 50, 10, 13.01, -13.01, None, None),
        move(None, "Totale rimborsi", -5),
        move(date(2026, 12, 31), "Saldo finale: Bruno deve a Anna", 258.01),
    ]


def test_every_column_adds_up_to_its_total(sections, engine, add, pay_back):
    add("33.33", occurred_on=date(2026, 11, 15))
    pay_back("5.00", person=REFERENCE, occurred_on=date(2026, 11, 16))
    add("84.35", person=OTHER)
    add("38.51", "Ristoranti e Bar")
    pay_back("40.00")
    pay_back("12.34", person=REFERENCE)
    (_header, *rows), (_opening, spent, _repaid, closing), _notes = sections()

    def add_up(column):
        return float(sum(Decimal(str(row[column] or 0)) for row in rows))

    assert [add_up(column) for column in (2, 4, 5, 6, 7)] == [spent[2], *spent[4:8]]
    assert (add_up(8), add_up(9)) == closing[8:10]
    with Session(engine) as session:
        assert closing[8] == float(compute_balance(session))


def test_edit_during_the_export_is_not_half_seen(sections, engine, add, monkeypatch):
    moved = add("100.00", "Ristoranti e Bar", occurred_on=date(2026, 11, 30))
    add("20.00", "Ristoranti e Bar")

    def edit_then_compute(session, before):
        with Session(engine) as admin, admin.begin():
            admin.get_one(Expense, moved).occurred_on = date(2026, 12, 1)
        return compute_balance(session, before)

    monkeypatch.setattr("expense_bot.report.compute_balance", edit_then_compute)
    _table, (opening, *_totals, closing), _notes = sections()
    assert (opening[8], closing[8]) == (50, 60)


def test_totals_without_paybacks(sections, add):
    add()
    _table, summary, _notes = sections()
    assert summary[2] == move(None, "Totale rimborsi", 0)


def test_first_possible_day_as_start(report, add):
    add()
    assert report(since=date.min)["EUR"]["I2"].value == 0


def test_notes_explain_the_sign_and_what_is_missing(sections, add):
    add()
    _table, _summary, notes = sections()
    sign, paybacks, missing = [row[1] for row in notes]
    assert "deve ricevere" in sign
    assert "deve dare" in sign
    assert "rimborsi" in paybacks
    assert "Non incluse" in missing


def test_colour_tells_who_paid(report, add, pay_back):
    add(occurred_on=date(2026, 12, 1))
    add(person=OTHER, occurred_on=date(2026, 12, 2))
    pay_back("5.00", occurred_on=date(2026, 12, 3))
    sheet = report()["EUR"]
    colours = [sheet[cell].fill.fgColor.rgb for cell in ("E1", "F1", "A3", "A4", "A5")]
    anna, bruno = colours[:2]
    assert anna != bruno
    assert colours[2:] == [anna, bruno, bruno]
    assert [sheet[cell].font.bold for cell in ("A1", "B2", "B3", "B5")] == [True, True, False, True]
    assert {sheet[cell].font.name for cell in ("A1", "B2", "B3", "B5")} == {"Calibri"}


@pytest.mark.parametrize(
    ("reference", "other", "expected"),
    [
        ("#C6EFCE", "ffeb9c", ["00c6efce", "00ffeb9c"]),
        ("lightyellow", "#CEF", ["00ffffe0", "00cceeff"]),
        ("#C6EFCE80", "pink", ["00c6efce", "00ffc0cb"]),  # Excel gets no transparency
    ],
)
def test_colors_come_from_the_settings(env, engine, texts, add, reference, other, expected):
    colors = {"REFERENCE_PERSON_COLOR": reference, "OTHER_PERSON_COLOR": other}
    settings = Settings.from_env(env | colors)
    add(occurred_on=date(2026, 12, 1))
    add(person=OTHER, occurred_on=date(2026, 12, 2))
    period = date(2026, 12, 1), date(2026, 12, 31)
    shared = build_shared_report(engine, settings, texts, *period)
    personal = build_personal_report(engine, settings, texts, "Anna", *period)
    assert shared and personal
    for path, cells in (
        (shared, ("E1", "F1", "G1", "H1", "I1", "J1", "A3", "A4")),
        (personal, ("A2", "A3")),
    ):
        sheet = openpyxl.load_workbook(path)["EUR"]
        found = [sheet[cell].fill.fgColor.rgb for cell in cells]
        assert found == expected * (len(cells) // 2)


def test_cells_are_readable(report, add):
    add(description="Una descrizione molto lunga " * 5)
    sheet = report()["EUR"]
    assert sheet["A3"].number_format == "dd/mm/yyyy"
    assert sheet["D3"].number_format == "0.00%"
    assert {sheet[f"{column}3"].number_format for column in "CEFGHIJ"} == {"#,##0.00"}
    assert sheet["B3"].alignment.wrap_text
    assert sheet.column_dimensions["B"].width >= 30


def test_header_stays_visible_and_columns_fit_one_page(report, add):
    add()
    sheet = report()["EUR"]
    assert sheet.freeze_panes == "A2"
    assert sheet.print_title_rows == "$1:$1"
    assert sheet.page_setup.orientation == "landscape"
    assert sheet.sheet_properties.pageSetUpPr.fitToPage
    assert (sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight) == (1, 0)


def test_file_name(engine, settings, texts, add):
    add()
    path = build_shared_report(engine, settings, texts, DAY, DAY)
    assert path
    assert path.name == "spese_condivise_2026-12-26_2026-12-26.xlsx"


def test_report_dates_inclusive(report, add):
    add(occurred_on=DAY)
    assert report(DAY, DAY)
    assert report(date(2026, 12, 27), date(2026, 12, 31)) is None
    assert report(date(2026, 12, 1), date(2026, 12, 25)) is None


def test_paybacks_on_the_first_and_last_day_are_included(sections, pay_back):
    for day, amount in ((9, "1.00"), (10, "2.00"), (20, "4.00"), (21, "8.00")):
        pay_back(amount, occurred_on=date(2026, 12, day))
    (_header, opening, *paybacks), summary, _notes = sections(
        since=date(2026, 12, 10), until=date(2026, 12, 20)
    )
    assert [row[0].day for row in paybacks] == [10, 20]
    # Paid by the other person, so each one lowers the balance. The 9th is before the period.
    assert [opening[8], summary[-1][8]] == [-1, -7]


def test_control_characters_do_not_break_the_report(report, add):
    add(description="Euro\x07spin")
    assert report()["EUR"]["B3"].value == "Eurospin"


def test_empty_period_returns_none(report, add):
    add(share_factor=Decimal(1))
    assert report() is None


def test_group_expense_borne_by_its_payer_is_left_out(report, sections, add):
    add(subcategory="Ritenute d'Acconto", person=REFERENCE)
    assert report() is None
    add(subcategory="Ritenute d'Acconto", person=OTHER)
    (_header, _opening, *entries), _summary, _notes = sections()
    assert len(entries) == 1


def test_text_starting_with_equals_is_not_a_formula(report, add):
    add(description="=1+1")
    cell = report()["EUR"]["B3"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")


@pytest.fixture
def one_of_each(add):
    """Save a shared expense paid by each person, and a personal expense of each."""
    add("20.00", occurred_on=date(2026, 12, 1))
    add("10.00", "Ristoranti e Bar", OTHER, description="Pizza", occurred_on=date(2026, 12, 2))
    add("30.00", "Hobby", share_factor=Decimal(1), description="Libro")
    add("40.00", "Hobby", OTHER, share_factor=Decimal(0), description="Regalo")


FOOD = ("Spesa e Alimentari", "Supermercato")
BAR = ("Tempo Libero e Svago", "Ristoranti e Bar")
HOBBY = ("Tempo Libero e Svago", "Hobby")


@pytest.mark.parametrize(
    ("person", "rows", "totals"),
    [
        (
            "Anna",
            [
                (datetime(2026, 12, 1), "Eurospin", "shared", 20, 0.6398, 12.8, "Anna", *FOOD),
                (datetime(2026, 12, 2), "Pizza", "shared", 10, 0.5, 5, "Bruno", *BAR),
                (datetime(2026, 12, 26), "Libro", "personal", 30, 1, 30, "Anna", *HOBBY),
            ],
            [30, 17.8, 47.8],
        ),
        (
            "Bruno",
            [
                (datetime(2026, 12, 1), "Eurospin", "shared", 20, 0.3602, 7.2, "Anna", *FOOD),
                (datetime(2026, 12, 2), "Pizza", "shared", 10, 0.5, 5, "Bruno", *BAR),
                (datetime(2026, 12, 26), "Regalo", "personal", 40, 1, 40, "Bruno", *HOBBY),
            ],
            [40, 12.2, 52.2],
        ),
    ],
)
def test_personal_report_has_everything_a_person_bears(
    personal_report, one_of_each, texts, person, rows, totals
):
    (header, *entries), summary, _notes = read_sections(personal_report(person))
    assert header == (
        "Data",
        "Descrizione",
        "Tipo",
        "Totale",
        f"% {person}",
        f"Quota {person}",
        "Pagato da",
        "Categoria",
        "Sottocategoria",
    )
    labels = {"shared": texts.shared, "personal": texts.personal}
    assert entries == [(*row[:2], labels[row[2]], *row[3:]) for row in rows]
    assert summary == [
        (None, label, None, None, None, total, None, None, None)
        for label, total in zip(
            ["Totale spese personali", "Totale quote condivise", "Totale spese"],
            totals,
            strict=True,
        )
    ]


def test_expense_paid_for_the_other_is_only_in_the_report_of_who_bears_it(personal_report, add):
    add("99.00", "Ritenute d'Acconto", OTHER)
    (_header, entry), _summary, _notes = read_sections(personal_report("Anna"))
    assert entry[3:7] == (99, 1, 99, "Bruno")
    assert personal_report("Bruno") is None


def test_personal_report_without_expenses_is_none(personal_report, add, pay_back):
    pay_back("5.00")
    add(person=OTHER, share_factor=Decimal(0))
    assert personal_report("Anna") is None


def test_personal_report_is_sorted_by_day_and_includes_both_ends(personal_report, add):
    for day in (31, 1, 15):
        add(description=str(day), occurred_on=date(2026, 12, day))
    add(occurred_on=date(2026, 11, 30))
    add(occurred_on=date(2027, 1, 1))
    (_header, *entries), _summary, _notes = read_sections(personal_report())
    assert [entry[1] for entry in entries] == ["1", "15", "31"]


def test_edit_during_the_personal_export_is_not_half_seen(
    personal_report, engine, add, monkeypatch
):
    moved = add(subcategory="Hobby")

    def edit_then_list(*args):
        with Session(engine) as admin, admin.begin():
            hobby = find_by_name(admin, Subcategory, "Hobby")
            admin.get_one(Expense, moved).subcategory = find_by_name(
                admin, Subcategory, "Supermercato"
            )
            admin.flush()
            admin.delete(hobby)
        return _list_personal_cells(*args)

    monkeypatch.setattr("expense_bot.report._list_personal_cells", edit_then_list)
    (_header, entry), _summary, _notes = read_sections(personal_report())
    assert entry[7:] == HOBBY


def test_personal_report_formats_and_colours(report, personal_report, one_of_each):
    shared, personal = report()["EUR"], personal_report()["EUR"]
    assert [personal[f"{column}2"].number_format for column in "ADEF"] == [
        "dd/mm/yyyy",
        "#,##0.00",
        "0.00%",
        "#,##0.00",
    ]
    anna, bruno = (shared[cell].fill.fgColor.rgb for cell in ("E1", "F1"))
    assert [personal[f"A{row}"].fill.fgColor.rgb for row in (2, 3, 4)] == [anna, bruno, anna]


def test_personal_report_says_what_it_includes(personal_report, add):
    add()
    _table, _summary, notes = read_sections(personal_report("Bruno"))
    (included,) = [row[1] for row in notes]
    assert "Bruno" in included
    assert "chiunque abbia pagato" in included


def test_personal_report_file_name(engine, settings, texts, add):
    add()
    path = build_personal_report(engine, settings, texts, "Anna", DAY, DAY)
    assert path
    assert path.name == "mie_spese_2026-12-26_2026-12-26.xlsx"
