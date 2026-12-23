"""SQLite, for replaying counterexamples found in SQLite queries. It comes with Python, so it is always there."""

from __future__ import annotations

import datetime as dt
import math
import sqlite3
import time
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlglot import exp

from ..data import Database, parents_first, quoted
from ..errors import EngineError
from ..parse import Query
from ..schema import Column, Schema
from ..types import T
from .duck import BROKEN, to_sql
from .replay import Replayer
from .results import Result, Row

_SECONDS = 3.0
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def as_stored(v: Any) -> Any:
    """SQLite has no dates and no decimals. It keeps text and floating-point numbers."""
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    return float(v) if isinstance(v, Decimal) else v


def _affinity(c: Column) -> str:
    """What SQLite makes of the declared type. A DECIMAL column stores 3.00 as the integer 3, a REAL one as 3.0."""
    if c.type is T.TEXT:
        return "TEXT"
    if c.type is T.INT:
        return "INTEGER"
    return "REAL" if c.floating else "NUMERIC"


def lock(c: sqlite3.Connection, seconds: float = _SECONDS) -> None:
    """From now on this connection can only read, not for long, and nothing huge."""
    c.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 10_000_000)
    c.set_authorizer(lambda what, *_: sqlite3.SQLITE_OK if what in _ALLOWED else sqlite3.SQLITE_DENY)
    until = time.monotonic() + seconds
    c.set_progress_handler(lambda: time.monotonic() > until, 10_000)


class SQLiteReplay(Replayer):
    """Reproduces counterexamples in a database in memory, in which nothing but reading is allowed."""

    dialect = "sqlite"

    def many(
        self, schema: Schema, databases: Sequence[Database], queries: Sequence[Query], until: float = math.inf
    ) -> tuple[str, list[list[Result]]]:
        out: list[list[Result]] = []
        for db in databases:
            if out and time.monotonic() > until:
                break
            c = sqlite3.connect(":memory:")
            try:
                out.append(self._run(c, schema, db, queries, as_written=not out))
            finally:
                c.close()
        return f"SQLite {sqlite3.sqlite_version}", out

    def _run(
        self, c: sqlite3.Connection, schema: Schema, db: Database, queries: Sequence[Query], as_written: bool
    ) -> list[Result]:
        for name in parents_first(schema):
            t = schema[name]
            c.execute(
                f"CREATE TABLE {quoted(name)} ({', '.join(f'{quoted(x.name)} {_affinity(x)}' for x in t.columns)})"
            )
            marks = ", ".join("?" * len(t.columns))
            rows = [[as_stored(v) for v in row] for row in db.rows.get(name, [])]
            c.executemany(f"INSERT INTO {quoted(name)} VALUES ({marks})", rows)
        c.commit()
        lock(c)
        for t in schema.tables.values():
            for check in t.checks:
                test = f"SELECT 1 FROM {quoted(t.name)} WHERE NOT ({check.sql('sqlite')}) LIMIT 1"
                if c.execute(test).fetchone() is not None:
                    return [Result(error=BROKEN) for _ in queries]
        out = []
        for q in queries:
            try:
                found = c.execute(to_sql(_freeze_clock(q.raw, db.now), "sqlite"))
                names, answer = tuple(d[0] for d in found.description), tuple(found.fetchall())
            except (sqlite3.Error, EngineError) as e:
                out.append(Result(error=str(e)))
                continue
            out.append(Result(names, answer, complaint=_complaint(c, q.text) if as_written else None))
        return out


def _complaint(c: sqlite3.Connection, text: str) -> str | None:
    """Syntax and functions that SQLite does not know. It explains the query, and does not run it."""
    try:
        c.execute(f"EXPLAIN {text}")
    except sqlite3.Error as e:
        return str(e) if any(x in str(e) for x in ("syntax error", "unrecognized token", "no such function")) else None
    return None


def _freeze_clock(tree: exp.Expression, now: dt.datetime) -> exp.Expression:
    """Replace "now" by the counterexample's own. It is text here, and has to stay text."""

    def fix(n: exp.Expression) -> exp.Expression:
        if isinstance(n, exp.CurrentDate):
            return exp.Literal.string(now.date().isoformat())
        if isinstance(n, exp.CurrentTimestamp):
            return exp.Literal.string(now.replace(microsecond=0).isoformat(sep=" "))
        return n

    return tree.transform(fix)


def text_dates(rows: tuple[Row, ...]) -> tuple[Row, ...]:
    """Rows from the model or another engine, as SQLite would return them."""
    return tuple(tuple(as_stored(v) for v in row) for row in rows)
