import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from expense_bot.agent.queries import describe_schema, run_query
from expense_bot.config import Settings
from expense_bot.db import Expense


def count(engine):
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(Expense))


def test_select(settings, add):
    add()
    result = run_query(settings, "SELECT description, amount FROM expenses")
    assert result == "description | amount\nEurospin | 20"


def test_no_rows(settings, engine):
    assert run_query(settings, "SELECT id FROM expenses") == "No rows"


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM expenses",
        "UPDATE expenses SET amount = 1",
        "DROP TABLE expenses",
        "ATTACH '{conversations}' AS c",
        "SELECT 1; SELECT 2",
        "SELECT nothing FROM nowhere",
        "",
    ],
)
def test_writes_and_tricks_refused(settings, engine, add, sql):
    add()
    result = run_query(settings, sql.format(conversations=settings.app.conversations_db))
    assert result.startswith("Error")
    assert count(engine) == 1


def test_database_cannot_be_copied(settings, engine, tmp_path):
    """SQLite allows this even on a read-only connection."""
    copy = tmp_path / "copy.db"
    assert run_query(settings, f"VACUUM INTO '{copy}'").startswith("Error")
    assert not copy.exists()


def test_row_cap(env, add):
    for _ in range(3):
        add()
    capped = Settings.from_env(env | {"SQL_MAX_ROWS": "2"})
    lines = run_query(capped, "SELECT id FROM expenses ORDER BY id").splitlines()
    assert lines[:3] == ["id", "1", "2"]
    assert "truncated" in lines[3]
    exact = Settings.from_env(env | {"SQL_MAX_ROWS": "3"})
    assert "truncated" not in run_query(exact, "SELECT id FROM expenses")


def test_timeout(env, engine):
    quick = Settings.from_env(env | {"SQL_TIMEOUT_SECONDS": "1"})
    endless = (
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT count(*) FROM n"
    )
    assert run_query(quick, endless).startswith("Error")


def test_schema_lists_every_table():
    statements = describe_schema()
    for table in ("categories", "subcategories", "expenses", "settlements"):
        assert f"CREATE TABLE {table}" in statements
