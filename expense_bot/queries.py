"""Read-only SQL for the agent."""

import sqlite3
from contextlib import closing
from time import monotonic

from sqlalchemy.dialects import sqlite
from sqlalchemy.schema import CreateTable

from expense_bot.config import Settings
from expense_bot.db import Base

_CHECK_EVERY = 10_000  # SQLite steps between two looks at the clock


def run_query(settings: Settings, sql: str) -> str:
    """Run one SELECT on the expenses database.

    The connection is read-only and cannot open other files, so a bad query can
    neither change data nor read the conversations.

    Parameters
    ----------
    settings : Settings
        Gives the file, the row limit and the time limit.
    sql : str
        The query.

    Returns
    -------
    str
        A header and one line per row, or a message that starts with ``Error``.
    """
    uri = f"{settings.app.expenses_db.absolute().as_uri()}?mode=ro"
    deadline = monotonic() + settings.limits.sql_timeout_seconds
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        connection.set_progress_handler(lambda: monotonic() > deadline, _CHECK_EVERY)
        try:
            cursor = connection.execute(sql)
            rows = cursor.fetchmany(settings.limits.sql_max_rows + 1)
        except sqlite3.Error as error:
            return f"Error: {error}"
    if cursor.description is None:
        return "Error: write one SELECT statement"
    if not rows:
        return "No rows"
    lines = [" | ".join(column[0] for column in cursor.description)]
    lines += [" | ".join(map(str, row)) for row in rows[: settings.limits.sql_max_rows]]
    if len(rows) > settings.limits.sql_max_rows:
        lines.append(f"(truncated to {settings.limits.sql_max_rows} rows)")
    return "\n".join(lines)


def describe_schema() -> str:
    """Return the CREATE TABLE statements, for the system prompt."""
    dialect = sqlite.dialect()
    return "\n".join(
        f"{str(CreateTable(table).compile(dialect=dialect)).strip()};"
        for table in Base.metadata.sorted_tables
    )
