"""A small, concrete database: what a counterexample is made of."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .types import T

if TYPE_CHECKING:
    from .schema import Schema

Cell = Any  # None | int | Decimal | str | date | datetime | time | bool

DEFAULT_TODAY = dt.date(2026, 1, 15)
#: Not midnight, or ``NOW()`` and ``CURRENT_DATE`` would look like the same thing.
DEFAULT_CLOCK = dt.time(9, 30, 15)


@dataclass
class Database:
    """Rows for each table, plus the date and time the queries see as "now"."""

    rows: dict[str, list[tuple[Cell, ...]]] = field(default_factory=dict)
    today: dt.date = DEFAULT_TODAY
    clock: dt.time = DEFAULT_CLOCK

    @property
    def now(self) -> dt.datetime:
        return dt.datetime.combine(self.today, self.clock)

    def size(self) -> int:
        return sum(len(r) for r in self.rows.values())

    def copy(self) -> Database:
        return Database({t: list(r) for t, r in self.rows.items()}, self.today, self.clock)

    def cells(self) -> Iterator[tuple[str, int, int, Cell]]:
        for t, rows in self.rows.items():
            for i, row in enumerate(rows):
                for j, cell in enumerate(row):
                    yield t, i, j, cell

    def key(self) -> tuple[Any, ...]:
        return tuple((t, tuple(r)) for t, r in sorted(self.rows.items())), self.today, self.clock


def sql_literal(v: Cell) -> str:
    """A constant that PostgreSQL and DuckDB both read back unchanged."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, Decimal)):
        return format(v, "f") if isinstance(v, Decimal) else str(v)
    if isinstance(v, dt.datetime):
        return f"TIMESTAMP '{v.isoformat(sep=' ')}'"
    if isinstance(v, dt.date):
        return f"DATE '{v.isoformat()}'"
    if isinstance(v, dt.time):
        return f"TIME '{v.isoformat()}'"
    return "'" + str(v).replace("'", "''") + "'"


_RESERVED = frozenset(
    """
    all analyse analyze and any array as asc asymmetric authorization between binary both case cast
    check collate collation column concurrently constraint create cross current_date current_role
    current_time current_timestamp current_user default deferrable desc distinct do else end except
    false fetch for foreign freeze from full grant group having ilike in initially inner intersect
    into is isnull join lateral leading left like limit localtime localtimestamp natural not notnull
    null offset on only or order outer overlaps pivot placing primary qualify references returning
    right select session_user similar some symmetric table tablesample then to trailing true union
    unique unpivot user using variadic verbose when where window with
    """.split()
)


def quoted(name: str, mark: str = '"') -> str:
    """A name between quotation marks, for statements that nobody reads."""
    return mark + name.replace(mark, mark * 2) + mark


def ident(name: str) -> str:
    """A name as SQL needs it: quoted only when it has to be, so scripts stay readable."""
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name) and name not in _RESERVED:
        return name
    return quoted(name)


def idents(names: Iterable[str]) -> str:
    return ", ".join(ident(n) for n in names)


def insert_script(schema: Schema, db: Database, place: str = "") -> str:
    """``INSERT`` statements that recreate the database, parents before children."""
    out = []
    for name in parents_first(schema):
        rows = db.rows.get(name)
        if rows:
            table = schema[name]
            values = ",\n  ".join("(" + ", ".join(sql_literal(c) for c in r) + ")" for r in rows)
            out.append(f"INSERT INTO {place}{ident(name)} ({idents(table.names)}) VALUES\n  {values};")
    return "\n".join(out)


def parents_first(schema: Schema) -> list[str]:
    """Tables ordered so that foreign keys point backwards where possible."""
    done: list[str] = []
    waiting = list(schema.tables)
    while waiting:
        ready = [t for t in waiting if all(f.ref_table in done or f.ref_table == t for f in schema[t].foreign_keys)]
        ready = ready or waiting[:1]  # a cycle: any order will do
        done += ready
        waiting = [t for t in waiting if t not in ready]
    return done


def violations(schema: Schema, db: Database) -> list[str]:
    """Which types, NOT NULLs, keys and foreign keys the database breaks. CHECKs run on the engine."""
    out = []
    for t in schema.tables.values():
        rows = db.rows.get(t.name, [])
        at = {n: k for k, n in enumerate(t.names)}
        for c in t.columns:
            values = [r[at[c.name]] for r in rows]
            if not c.nullable and None in values:
                out.append(f"{t.name}.{c.name} is NULL")
            if any(x is not None and not c.holds(x) for x in values):
                out.append(f"{t.name}.{c.name} holds a value that its type does not")
        for key in t.keys:
            seen = set()
            for r in rows:
                k = tuple(r[at[c]] for c in key)
                if None not in k:
                    if k in seen:
                        out.append(f"{t.name} repeats {', '.join(key)}")
                        break
                    seen.add(k)
        for f in t.foreign_keys:
            parent = schema[f.ref_table]
            pat = {n: k for k, n in enumerate(parent.names)}
            known = {tuple(r[pat[c]] for c in f.ref_columns) for r in db.rows.get(parent.name, [])}
            for r in rows:
                k = tuple(r[at[c]] for c in f.columns)
                if None not in k and k not in known:
                    out.append(f"{t.name} refers to a missing {parent.name}")
                    break
    return out


def simple_value(t: T, n: int, today: dt.date = DEFAULT_TODAY) -> Cell:
    """The ``n``-th plainest value of a type, for making counterexamples easy to read."""
    if t is T.INT:
        return n
    if t is T.REAL:
        return Decimal(n)
    if t is T.TEXT:
        return "abcdefghijklmnopqrstuvwxyz"[n % 26]
    if t is T.DATE:
        return dt.date(2024, 1, 1 + n % 28)
    if t is T.TS:
        return dt.datetime(2024, 1, 1 + n % 28)
    if t is T.TIME:
        return dt.time(n % 24)
    return bool(n % 2)
