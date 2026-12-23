"""Small random databases, aimed at where queries break.

Uniform random data almost never exposes a bug: two random dates are never equal, and nobody's
status is ``'refunded'``. So values are drawn from a short pool per column, built from the
constants in the two queries, the values on either side of them, NULL, and a few plain values that
all columns share so that joins find matches.
"""

from __future__ import annotations

import datetime as dt
import random
from collections.abc import Iterable, Iterator
from decimal import Decimal, InvalidOperation

from sqlglot import exp

from ..data import DEFAULT_CLOCK, DEFAULT_TODAY, Cell, Database, parents_first, violations
from ..folding import fold
from ..parse import Query
from ..schema import Column, Schema, Table
from ..symbolic.strings import successor
from ..types import T, to_decimal
from .telling import compares_bytes, readable_texts, telling_numbers, telling_texts, telling_times

_CLOCK = (dt.timedelta(0), dt.timedelta(hours=12), dt.timedelta(hours=23, minutes=59, seconds=59, microseconds=500_000))


class Generator:
    def __init__(self, schema: Schema, queries: Iterable[Query], seed: int = 0, max_rows: int = 4) -> None:
        queries = list(queries)
        self.schema = schema
        self.random = random.Random(seed)  # noqa: S311 - reproducible, not secret
        self.max_rows = max_rows
        self.order = parents_first(schema)
        trees = [q.raw for q in queries]
        trees += [c for t in schema.tables.values() for c in t.checks]
        self.pools = _pools(trees)
        numbers = telling_numbers([*trees, *(q.qualified for q in queries)])  # these carry notes on what becomes text
        #: Values on which the functions in the queries may differ. See ``telling.py``.
        self.telling: dict[T, list[Cell]] = {
            T.TEXT: [*telling_texts(trees)],
            T.INT: [*numbers],
            T.REAL: [Decimal(k) for k in numbers],
            T.TIME: [*telling_times(trees)],
        }
        if any(q.dialect.ignores_case for q in queries) and not compares_bytes(n for t in trees for n in t.walk()):
            spelled = {fold(str(x)): x for x in reversed([*self.pools[T.TEXT], *self.telling[T.TEXT]])}
            for texts in (self.pools, self.telling):
                texts[T.TEXT] = [x for x in texts[T.TEXT] if spelled[fold(str(x))] == x]
        self.readable = readable_texts(trees, schema, [d for d in self.pools[T.DATE][:12] if isinstance(d, dt.date)])
        self.allowed = {t.name: _allowed_values(t) for t in schema.tables.values()}
        #: Rows known to matter, for each table. See ``learn``.
        self.seeds: dict[str, list[tuple[Cell, ...]]] = {}

    def learn(self, db: Database) -> None:
        """Take rows of this database as a starting point from now on.

        ``WHERE price - 500 = 23456`` is never met by chance. The solver knows how to meet it.
        """
        for name, rows in db.rows.items():
            for row in rows:
                if all(c.holds(x) for c, x in zip(self.schema[name].columns, row, strict=True)):
                    seeds = self.seeds.setdefault(name, [])
                    if row not in seeds:
                        seeds.append(row)

    def databases(self, n: int) -> list[Database]:
        return [self.database() for _ in range(n)]

    def database(self) -> Database:
        """One database that satisfies the schema's NOT NULL, key and foreign key rules."""
        db = Database()
        null_rate = self.random.choice((0.0, 0.15, 0.4))
        # Small pools make duplicates and matches likely, which is where most bugs hide.
        spread = self.random.choice((2, 3, 6))
        big = self.random.random() < 0.5
        for name in self.order:
            t = self.schema[name]
            sizes: tuple[int, ...] = (0, 1, 1, 2, 2, 3, 4)
            if self.max_rows > 4 and big:
                sizes = (1, 2, self.max_rows - 1, self.max_rows, self.max_rows)
            size = self.random.choice(sizes)
            rows: list[tuple[Cell, ...]] = []
            for _ in range(size):
                for _attempt in range(8):
                    row = self._row(t, db, rows, null_rate, spread)
                    if row is not None and rows and self.random.random() < 0.3:
                        row = self._near_copy(self.random.choice(rows), row)
                    if row is not None and _keys_hold(t, rows, row):
                        rows.append(row)
                        break
            db.rows[name] = rows
        return db if not violations(self.schema, db) else Database()

    def _near_copy(self, old: tuple[Cell, ...], new: tuple[Cell, ...]) -> tuple[Cell, ...]:
        """An earlier row with at most one cell changed. Rows that almost agree are where grouping goes wrong."""
        changed = self.random.randrange(len(old) + 1)
        return tuple(b if k == changed else a for k, (a, b) in enumerate(zip(old, new, strict=True)))

    def _row(
        self, t: Table, db: Database, earlier: list[tuple[Cell, ...]], null_rate: float, spread: int
    ) -> tuple[Cell, ...] | None:
        r = self.random
        row: dict[str, Cell] = {}
        seeds = self.seeds.get(t.name)
        seed = r.choice(seeds) if seeds and r.random() < 0.6 else None
        for k, c in enumerate(t.columns):
            if seed is not None and r.random() < 0.7:
                row[c.name] = seed[k]
                continue
            if c.nullable and r.random() < null_rate:
                row[c.name] = None
                continue
            pool = self.allowed[t.name].get(c.name) or self.pools[c.type]
            if c.name not in self.allowed[t.name]:
                if (t.name, c.name) in self.readable and r.random() < 0.9:
                    pool = [*self.readable[t.name, c.name]]
                elif self.telling.get(c.type) and r.random() < 0.4:
                    pool = self.telling[c.type]
            pool = pool[: max(spread, 2)] if r.random() < 0.6 else pool
            value = r.choice(pool)
            if c.type is T.TS and value.time() == dt.time(0):
                clock = self.telling[T.TIME]
                if clock and r.random() < 0.5:
                    value = dt.datetime.combine(value.date(), r.choice(clock))
                else:
                    value += r.choice(_CLOCK)
            row[c.name] = _fitting(c, value, r)
        for f in t.foreign_keys:
            if any(row[c] is None for c in f.columns):
                continue
            # An employee's manager is another employee: a row stored earlier, or the row itself.
            itself = tuple(row[n] for n in t.names)
            parents = [*earlier, itself] if f.ref_table == t.name else db.rows.get(f.ref_table, [])
            if not parents:
                if all(t.column(c).nullable for c in f.columns):
                    row.update(dict.fromkeys(f.columns))
                    continue
                return None
            names = self.schema[f.ref_table].names
            parent = r.choice(parents)
            for column, ref in zip(f.columns, f.ref_columns, strict=True):
                row[column] = parent[names.index(ref)]
        return tuple(row[n] for n in t.names)


def _fitting(c: Column, value: Cell, r: random.Random) -> Cell:
    """The value as the column would store it, or a small one if it does not fit."""
    if c.type is T.REAL and c.scale is not None:
        value = to_decimal(value, c.scale)
    if c.tick > 1:
        value = value.replace(microsecond=value.microsecond // c.tick * c.tick)
    if c.holds(value):
        return value
    if c.type is T.TEXT:
        return value[: c.length]
    small: Cell = r.choice((0, 1, 2))
    if c.type is T.REAL:
        small = Decimal(small)
    return small if c.holds(small) else type(small)(0)


def _keys_hold(t: Table, rows: list[tuple[Cell, ...]], new: tuple[Cell, ...]) -> bool:
    for key in t.keys:
        at = [t.names.index(c) for c in key]
        k = tuple(new[i] for i in at)
        if None not in k and any(tuple(r[i] for i in at) == k for r in rows):
            return False
    return True


def _allowed_values(t: Table) -> dict[str, list[Cell]]:
    """``CHECK (status IN (...))`` tells us exactly what a column may hold."""
    out: dict[str, list[Cell]] = {}
    for check in t.checks:
        node = check
        while isinstance(node, exp.Paren):
            node = node.this
        listed = isinstance(node, exp.In) and isinstance(node.this, exp.Column) and bool(node.expressions)
        if listed and all(isinstance(e, exp.Literal) for e in node.expressions):
            kind = t.column(node.this.name).type
            if kind is T.TEXT:
                out[node.this.name] = [e.name for e in node.expressions]
            elif kind is T.INT:
                out[node.this.name] = [int(e.name) for e in node.expressions]
    return out


def _pools(trees: list[exp.Expression]) -> dict[T, list[Cell]]:
    numbers: list[Decimal] = []
    words: list[str] = []
    days: list[dt.date] = []
    moments: list[dt.datetime] = []
    for tree in trees:
        for n in tree.find_all(exp.Literal):
            if not n.is_string:
                try:
                    numbers.append(Decimal(n.name))
                except InvalidOperation:
                    continue
                continue
            words.append(n.name)
            try:
                when = dt.datetime.fromisoformat(n.name.strip())
            except ValueError:
                continue
            days.append(when.date())
            moments.append(when.replace(tzinfo=None))
    ints: list[Cell] = [1, 2, 0, 3]
    decimals: list[Cell] = [Decimal(1), Decimal(2), Decimal(0), Decimal("1.5")]
    for x in numbers:
        if abs(x) >= 2**62:
            continue
        if abs(x) >= 10**12:
            ints += [int(x)]  # too large for the DECIMAL(18, 4) that decimals are tested as
            continue
        near = [x, x + 1, x - 1]
        ints += [int(v) for v in near if v == int(v)]
        decimals += near
        if x != int(x):
            ints += [int(x), int(x) + 1]
    ints += [-1, 4]
    text: list[Cell] = ["a", "b"]
    for w in words:
        text.append(w)
        if "%" in w or "_" in w:
            text += [w.replace("%", "").replace("_", "a"), w.replace("%", "x").replace("_", "b")]
            prefix = w.split("%")[0].split("_")[0]
            if prefix:
                text.append(successor(prefix))
        elif w:
            text += [w.lower(), w.upper()]
    text += ["", "c"]
    one = dt.timedelta(days=1)
    dates: list[Cell] = [dt.date(2024, 1, 1), dt.date(2024, 1, 2)]
    days += _days_asked_for(trees)
    moments += [dt.datetime(d.year, d.month, d.day) for d in _days_asked_for(trees)]
    for d in days:
        if dt.date(2, 1, 1) < d < dt.date(9998, 1, 1):
            dates += [d, d + one, d - one]
    dates += [dt.date(2024, 1, 31), dt.date(2024, 2, 29), dt.date(2023, 12, 31), DEFAULT_TODAY, DEFAULT_TODAY - one]
    stamps: list[Cell] = [dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 2)]
    for m in moments:
        if 2 < m.year < 9998:
            stamps += [m, m + one, m - one, m + dt.timedelta(seconds=1)]
    stamps += [dt.datetime(2024, 1, 31), dt.datetime(2024, 2, 29), dt.datetime.combine(DEFAULT_TODAY, dt.time())]
    if any(t.find(exp.CurrentTimestamp, exp.CurrentDatetime, exp.Localtimestamp) for t in trees):
        now = dt.datetime.combine(DEFAULT_TODAY, DEFAULT_CLOCK)
        stamps += [now, now - dt.timedelta(seconds=1), now + dt.timedelta(seconds=1)]
    return {
        T.INT: _unique(ints),
        T.REAL: _unique(decimals),
        T.TEXT: _unique(text),
        T.DATE: _unique(dates),
        T.TS: _unique(stamps),
        T.TIME: [dt.time(0), dt.time(12), dt.time(23, 59, 59)],
        T.BOOL: [True, False],
    }


def _days_asked_for(trees: list[exp.Expression]) -> list[dt.date]:
    """``EXTRACT(MONTH FROM day) = 7`` is never true for dates in January, so offer one in July. The same
    for years, and for dates one interval away from today."""
    out: list[dt.date] = []
    today = DEFAULT_TODAY
    for tree in trees:
        for part in tree.find_all(exp.Extract, exp.Year, exp.Month, exp.Quarter, exp.Day):
            unit = part.name.upper() if isinstance(part, exp.Extract) else type(part).__name__.upper()
            test = part.find_ancestor(exp.Predicate)
            numbers = [int(n.name) for n in test.find_all(exp.Literal) if n.name.isdigit()] if test is not None else []
            for n in numbers:
                if unit == "YEAR" and 2 < n < 9990:
                    out.append(dt.date(n, 1, 1))
                elif unit == "MONTH" and 1 <= n <= 12:
                    out.append(dt.date(2024, n, 1))
                elif unit == "QUARTER" and 1 <= n <= 4:
                    out.append(dt.date(2024, 3 * n - 2, 1))
                elif unit == "DAY" and 1 <= n <= 31:
                    out.append(dt.date(2024, 1, n))
        if tree.find(exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentDatetime, exp.Localtimestamp) is None:
            continue
        for months, days in _intervals(tree):
            for sign in (-1, 1):
                y, m = divmod(today.year * 12 + today.month - 1 + sign * months, 12)
                if 2 < y < 9990:
                    out.append(dt.date(y, m + 1, today.day) + sign * dt.timedelta(days=days))
    return out


def _intervals(tree: exp.Expression) -> Iterator[tuple[int, int]]:
    """Each interval as months and days, however it is written."""
    for n in tree.walk():
        if not isinstance(n, exp.Interval) and n.args.get("unit") is None:
            continue
        amount, unit = n.this if isinstance(n, exp.Interval) else n.expression, n.args.get("unit")
        if not isinstance(amount, exp.Literal):
            continue
        number, _, word = amount.name.strip().partition(" ")
        name = (unit.name if unit is not None else word).upper().rstrip("S")
        if number.lstrip("-").isdigit() and abs(int(number)) < 5_000:
            k = abs(int(number))
            months = {"YEAR": 12 * k, "QUARTER": 3 * k, "MONTH": k}.get(name)
            days = {"WEEK": 7 * k, "DAY": k}.get(name)
            if months is not None or days is not None:
                yield months or 0, days or 0


def _unique(xs: list[Cell]) -> list[Cell]:
    return list(dict.fromkeys(xs))
