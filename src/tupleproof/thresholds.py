"""Numbers in a query that only matter once a table has that many rows.

``HAVING COUNT(*) > 20`` is never true on a table with four rows. So a proof for tables of up to four rows says
nothing about it, and a rewrite to ``>= 20`` passes. Nor does it say anything about ``LIMIT 100``, ``LAG(x, 30)`` or
``ROWS BETWEEN 29 PRECEDING AND CURRENT ROW``.

The way out is to ask the same question with smaller numbers. If 2 in place of 20 makes the queries differ, the data
that shows it is grown until it shows it for 20 as well. If 2 makes no difference, that is worth as much as the proof
for small tables.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator
from dataclasses import replace
from decimal import Decimal

from sqlglot import exp

from .data import Cell, Database, violations
from .parse import Query
from .schema import Column, Schema, Table
from .types import T

#: Numbers up to this size can stand in for larger ones.
SMALL = 7
#: The largest number for which data is grown.
GROWN = 5_000

_COUNTING = (exp.Count, exp.CountIf, exp.RowNumber, exp.Rank, exp.DenseRank)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def rows_needed(queries: Iterable[Query]) -> int:
    """One more than the largest number of rows that either query is sensitive to, or 0 if there is none."""
    found = [int(n.name) for q in queries for n in _row_counts(q.qualified)]
    return max(found) + 1 if any(found) else 0


def with_smaller_numbers(a: Query, b: Query) -> tuple[Query, Query, dict[int, int]] | None:
    """The same queries with small numbers of rows in place of the large ones, and what each stands for."""
    found = {int(n.name) for q in (a, b) for tree in (q.raw, q.qualified) for n in _row_counts(tree)} - {0}
    small = _smaller(sorted(found))
    if small is None:
        return None
    made = []
    for q in (a, b):
        raw, qualified = q.raw.copy(), q.qualified.copy()
        counts = [_row_counts(raw), _row_counts(qualified)]
        if sorted(n.name for n in counts[0]) != sorted(n.name for n in counts[1]):
            return None
        for n in (*counts[0], *counts[1]):
            n.set("this", str(small.get(int(n.name), 0)))
        text = raw.sql(dialect=q.dialect.name, pretty=True, comments=False)
        made.append(replace(q, text=text, raw=raw, qualified=qualified))
    return made[0], made[1], {less: more for more, less in small.items() if less != more}


def _smaller(numbers: list[int]) -> dict[int, int] | None:
    """In the same order, and neighbours stay neighbours. 10, 20, 21 and 30 become 2, 4, 5 and 6, so that
    ``LIMIT 10 OFFSET 20`` still takes rows 21 to 30."""
    for small, unit in ((s, n + d) for s in (2, 3) for d in (0, -1, 1) for n in reversed(numbers) if n + d > 2):
        made = {}
        for n in numbers:
            times, rest = (n + 1) // unit, (n + 1) % unit - 1
            if rest > 1:
                break
            made[n] = times * small + rest
        values = list(made.values())
        in_order = len(made) == len(numbers) and values == sorted(set(values)) and values[-1] <= SMALL
        if in_order and all(less >= min(n, 2) for n, less in made.items()):  # LIMIT 1 is a case of its own
            return made
    made, at, last = {}, 0, 0
    for n in numbers:  # no common unit
        at += min(n - last, 2)
        made[n], last = at, n
    return made if numbers and at <= SMALL else None


def _row_counts(tree: exp.Expression) -> list[exp.Literal]:
    """Every constant in the tree that is held against a number of rows."""
    counted = {
        e.alias
        for e in tree.find_all(exp.Alias)
        if (e.this.find(*_COUNTING) and not isinstance(e.this, (exp.Div, exp.Round))) or _adds_ones(e.this)
    }
    found: list[exp.Expression | None] = []
    for node in tree.walk():
        if isinstance(node, (exp.Limit, exp.Offset)):
            found.append(node.expression)
        elif isinstance(node, exp.Fetch):
            found.append(node.args.get("count"))
        elif isinstance(node, _COMPARISONS):
            found += [b for a, b in ((node.left, node.right), (node.right, node.left)) if _counts(a, counted)]
        elif isinstance(node, exp.Between) and _counts(node.this, counted):
            found += [node.args["low"], node.args["high"]]
        elif isinstance(node, exp.In) and _counts(node.this, counted):
            found += node.expressions
        elif isinstance(node, (exp.Lag, exp.Lead, exp.NthValue)):
            found.append(node.args.get("offset"))
        elif isinstance(node, exp.Ntile):
            found.append(node.this)
        elif isinstance(node, exp.WindowSpec) and str(node.args.get("kind")).upper() in ("ROWS", "GROUPS"):
            found += [x for x in (node.args.get("start"), node.args.get("end")) if isinstance(x, exp.Expression)]
    return [n for n in found if isinstance(n, exp.Literal) and not n.is_string and n.name.isdigit()]


def _counts(node: exp.Expression, counted: set[str]) -> bool:
    while isinstance(node, (exp.Paren, exp.Window, exp.Coalesce, exp.Subquery)):
        node = node.this
    if isinstance(node, exp.Select) and len(node.expressions) == 1:
        node = node.expressions[0].unalias()
    return isinstance(node, _COUNTING) or (isinstance(node, exp.Column) and node.name in counted) or _adds_ones(node)


def _adds_ones(node: exp.Expression) -> bool:
    """``SUM(CASE WHEN paid THEN 1 ELSE 0 END)``, or ``SUM(paid = 1)`` in MySQL: another way to count."""
    while isinstance(node, (exp.Paren, exp.Window, exp.Coalesce)):
        node = node.this
    if not isinstance(node, exp.Sum):
        return False
    given = node.this.unnest()
    if isinstance(given, exp.If):
        results = [given.args.get("true"), given.args.get("false")]
    elif isinstance(given, exp.Case):
        results = [*(branch.args["true"] for branch in given.args["ifs"]), given.args.get("default")]
    else:
        return isinstance(given, exp.Predicate) or (isinstance(given, exp.Literal) and given.name == "1")
    return all(r is None or isinstance(r, exp.Null) or r.name in ("0", "1") for r in results)


# --------------------------------------------------------------- growing data


def grown(schema: Schema, db: Database, stands_for: dict[int, int]) -> Iterator[Database]:
    """Databases with more rows like one of these, for each large number that a small one stood for."""
    more = sorted({many - few for few, many in stands_for.items() if many <= GROWN}, reverse=True)[:3]
    for extra in more:
        for everywhere in (False, True):
            for name, rows in db.rows.items():
                for row in rows:
                    for first in (True, False):
                        copies = _like(schema[name], rows, row, extra, first, everywhere)
                        if copies is None:
                            continue
                        larger = db.copy()
                        larger.rows[name] = [*copies, *rows] if first else [*rows, *copies]
                        if not violations(schema, larger):
                            yield larger


def _like(
    t: Table, rows: list[tuple[Cell, ...]], row: tuple[Cell, ...], count: int, first: bool, everywhere: bool
) -> list[tuple[Cell, ...]] | None:
    """Copies of a row that differ in their keys, or in every column that is not a reference. They sort before all
    others or after them. None if a key cannot be varied."""
    refers = {name for f in t.foreign_keys for name in f.columns}
    free = [c for c in t.columns if c.name not in refers and c.type is not T.BOOL and not c.labels]
    vary = {c.name for c in free if everywhere and row[t.names.index(c.name)] is not None}
    for key in t.keys:
        if vary.isdisjoint(key):
            column = next((c for kind in (T.INT, T.DATE, T.TS, T.REAL, T.TEXT) for c in free
                           if c.name in key and c.type is kind), None)  # fmt: skip
            if column is None:
                return None
            vary.add(column.name)
    fresh = {}
    for k, c in enumerate(t.columns):
        if c.name in vary:
            values = _fresh(c, [r[k] for r in rows if r[k] is not None], count, first)
            if values is None:
                return None
            fresh[k] = values
    return [tuple(fresh[k][n] if k in fresh else x for k, x in enumerate(row)) for n in range(count)]


def _fresh(c: Column, taken: list[Cell], count: int, first: bool) -> list[Cell] | None:
    """New values in ascending order, all below or all above the ones there are."""
    edge = (min if first else max)(taken) if taken else {T.INT: 0, T.REAL: Decimal(0)}.get(c.type)
    steps = range(-count, 0) if first else range(1, count + 1)
    if c.type is T.TEXT:
        out: list[Cell] = [f"{'' if first else edge or ''}{n:0{len(str(count))}d}" for n in range(1, count + 1)]
    elif edge is None:
        return None
    else:
        try:
            out = [edge + (dt.timedelta(days=n) if isinstance(edge, dt.date) else n) for n in steps]  # type: ignore[operator]
        except (OverflowError, TypeError):  # a time of day cannot be moved, and a date only so far
            return None
    return out if c.holds(out[0]) and c.holds(out[-1]) else None
