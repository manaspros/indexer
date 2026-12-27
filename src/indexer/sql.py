"""Reading many rows from SQLite as one value.

Python's sqlite3 gives up and retakes the interpreter lock for every row. With thousands of rows per search,
searches running at the same time spend more time waiting for the lock than working.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any


def rows_at_once(db: sqlite3.Connection, columns: str, rest: str, values: Any = ()) -> list[list[Any]]:
    """SELECT columns, then `rest` from FROM on, in no promised order. For text and whole numbers only:
    JSON rounds other numbers."""
    [(rows,)] = db.execute(f"SELECT json_group_array(json_array({columns})) {rest}", values)
    return json.loads(rows)


def joined(column: str) -> str:
    """An aggregate that puts a column's blobs end to end, in the order other aggregates see the rows."""
    return f"CAST(group_concat({column}, '') AS BLOB)"
