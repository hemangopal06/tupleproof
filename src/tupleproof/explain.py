"""Saying *why* two queries differ, in words a tired analyst can use.

The shrinker does the hard part. It has already tried to replace every NULL with a plain value and
to delete every row, so whatever is still in the counterexample has to be there. A surviving NULL
*is* the cause. Two surviving rows with the same key *are* the cause. This module reads those clues
together with the shape of the queries and names the trap.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlglot import exp

from .assumptions import _origin, _sources
from .data import Database
from .engines.results import Result, only_in, plain
from .parse import Query
from .quotients import depends_on_lost_digits
from .report import Explanation, Fix
from .schema import Schema
from .symbolic.choice import Reason
from .symbolic.concrete import Allowed
from .symbolic.interpreter import _aggregates
from .types import T


@dataclass
class Clues:
    """What is left in the minimal counterexample."""

    nulls: list[tuple[str, str]]
    repeated: list[tuple[str, str]]
    empty: list[str]
    afternoon: list[tuple[str, str]]
    texts: list[str]
    #: Only the queries' own database shows the difference, and DuckDB does not.
    only_at_home: bool


def _clues(schema: Schema, db: Database, only_at_home: bool) -> Clues:
    nulls, repeated, afternoon = [], [], []
    texts: list[str] = []
    for t in schema.tables.values():
        rows = db.rows.get(t.name, [])
        for k, c in enumerate(t.columns):
            values = [r[k] for r in rows]
            if None in values:
                nulls.append((t.name, c.name))
            present = [v for v in values if v is not None]
            texts += [v for v in present if isinstance(v, str)]
            if len(set(present)) < len(present):
                repeated.append((t.name, c.name))
            if c.type is T.TS and any(isinstance(v, dt.datetime) and v.time() != dt.time(0) for v in present):
                afternoon.append((t.name, c.name))
    empty = [t for t in schema.tables if not db.rows.get(t)]
    return Clues(nulls, repeated, empty, afternoon, texts, only_at_home)


def explain(
    schema: Schema,
    a: Query,
    b: Query,
    db: Database,
    results: tuple[Result, Result],
    fixes: list[Fix],
    order_only: bool,
    allowed: tuple[Allowed | None, Allowed | None] | None = None,
    only_at_home: bool = False,
) -> Explanation:
    """``allowed`` is given when the difference depends on a tie: what each query may answer."""
    clues = _clues(schema, db, only_at_home)
    effect = _effect(results, order_only)
    if allowed is not None and allowed[1] is not None and allowed[1].reasons:
        return _open_tie(b, allowed[0], allowed[1].reasons[0], effect)
    for trap in _TRAPS:
        found = trap(schema, a, b, clues, results)
        if found is not None:
            title, detail, name = found
            return Explanation(title, f"{detail} {effect}", name)
    if order_only:
        return Explanation("The rows come back in a different order", effect)
    if fixes and fixes[0].assumptions:
        needed = " and ".join(x.sentence for x in fixes[0].assumptions)
        return Explanation("The queries match only under a condition", f"They agree if {needed}. {effect}")
    return Explanation("The queries ask different questions", effect)


def _open_tie(b: Query, original: Allowed | None, open_: Reason, effect: str) -> Explanation:
    """The rewrite lets the database choose where the original did not."""
    if open_.kind == "group":
        title = "The rewrite returns a column from an arbitrary row"
        cause = (
            f"{open_.keys} is neither grouped nor aggregated, so {b.dialect.label} may take it from any row of the "
            "group, and the rows of a group do not all agree."
        )
    elif open_.keys:
        title = "The rewrite does not settle which of two tied rows comes first"
        cause = f"Two rows are equal on {open_.keys}, so the second query may put either one first."
    else:
        title = "The rewrite does not say which row comes first"
        cause = "Nothing in the second query puts the rows in order, so the database may take any of them."
    if original is not None and not original.reasons:
        cause += " The first query always gives the same answer."
    return Explanation(title, f"{cause} {effect}", "lost-tie-breaker")


def _effect(results: tuple[Result, Result], order_only: bool) -> str:
    a, b = results
    if order_only:
        return "On this data both queries return the same rows, but not in the same order."
    if len(a.rows) == len(b.rows) == 1 and len(a.rows[0]) == len(b.rows[0]):
        pairs = [(x, y) for x, y in zip(a.rows[0], b.rows[0], strict=True) if plain(x) != plain(y)]
        if len(pairs) == 1:
            first, second = map(_show, pairs[0])
            return f"On this data the first query returns {first} and the second returns {second}."
    if len(a.rows) == len(b.rows) and (apart := len(only_in(a.rows, b.rows))):
        some = "they" if len(a.rows) == 1 else "all of them" if apart == len(a.rows) else f"{apart} of them"
        return f"On this data both return {_rows(len(a.rows))}, and {some} differ{'s' * (some == '1 of them')}."
    return f"On this data the first query returns {_rows(len(a.rows))} and the second returns {_rows(len(b.rows))}."


def _rows(n: int) -> str:
    return "no rows" if n == 0 else "1 row" if n == 1 else f"{n} rows"


def _show(v: object) -> str:
    if isinstance(v, str):
        return f"'{v}'"
    return "NULL" if v is None else str(plain(v)) if not isinstance(v, dt.date) else str(v)


# ---------------------------------------------------------------------- traps

Found = tuple[str, str, str] | None


def _both(a: Query, b: Query) -> Iterator[Query]:
    yield a
    yield b


def _count(q: Query, kind: type[exp.Expression]) -> int:
    return sum(1 for _ in q.qualified.find_all(kind))


_NEARLY = ({exp.GT, exp.GTE}, {exp.LT, exp.LTE})


def _one_spot(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """The same query, but for ``>`` in place of ``>=`` or 29 in place of 30."""
    nodes = [list(q.qualified.walk()) for q in _both(a, b)]
    if len(nodes[0]) != len(nodes[1]):
        return None
    spots = [(x, y) for x, y in zip(*nodes, strict=True) if type(x) is not type(y) or _own(x) != _own(y)]
    if len(spots) != 1:
        return None
    x, y = spots[0]
    if {type(x), type(y)} in _NEARLY:
        keeps = "second" if isinstance(y, (exp.GTE, exp.LTE)) else "first"
        edge = next((side for side in (x.right, x.left) if isinstance(side.unnest(), exp.Literal)), None)
        what = f"exactly {edge.unnest().sql(a.dialect.name)}" if edge is not None else "two equal values"
        return (
            f"Only the {keeps} query lets {what} through",
            f"{_code(x, a)} and {_code(y, b)} agree on everything else.",
            "boundary",
        )
    if isinstance(x, exp.Literal) and isinstance(y, exp.Literal):
        return (
            f"One query says {x.sql(a.dialect.name)} and the other {y.sql(b.dialect.name)}",
            "Apart from that they are the same.",
            "one-constant",
        )
    return None


def _own(n: exp.Expression) -> list[object]:
    """What a node says itself, without its parts."""
    return [v for v in n.args.values() if not isinstance(v, (exp.Expression, list)) and v is not None]


def _code(n: exp.Expression, q: Query) -> str:
    bare = n.copy()
    columns = list(bare.find_all(exp.Column))
    for column in columns if len({x.name for x in columns}) == len(columns) else ():
        column.set("table", None)
    return bare.sql(q.dialect.name)


def _filter_and_limit(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    def limits_first(q: Query) -> bool:
        inner = [s for s in q.qualified.find_all(exp.Select) if s.args.get("limit") and s is not q.qualified]
        return bool(inner) and any(s.args.get("where") and s not in inner for s in q.qualified.find_all(exp.Select))

    def filters_first(q: Query) -> bool:
        return any(s.args.get("where") and s.args.get("limit") for s in q.qualified.find_all(exp.Select))

    for one, other, who in ((a, b, "first"), (b, a, "second")):
        if limits_first(one) and filters_first(other) and not limits_first(other):
            return (
                "The filter has moved to the other side of the LIMIT",
                f"The {who} query takes its rows and then filters them. The other filters first and reaches further.",
                "filter-and-limit",
            )
    return None


def _not_in(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    for q in _both(a, b):
        for n in q.qualified.find_all(exp.In):
            negated = isinstance(n.parent, exp.Not) or n.args.get("negate")
            sub = n.args.get("query")
            inner = sub.this if isinstance(sub, exp.Subquery) else None
            if not negated or not isinstance(inner, exp.Select):
                continue
            origin = _origin(inner.selects[0].unalias(), inner, schema)
            if origin in c.nulls:
                column = ".".join(origin)
                return (
                    "NOT IN returns nothing once the list contains a NULL",
                    f"{column} is NULL in one row. SQL cannot tell whether that unknown value equals the one "
                    "being tested, so NOT IN is never true for any row.",
                    "not-in-null",
                )
    return None


def _captured(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """A bare column name in a subquery that the author meant for the outer query.

    SQL looks for a name in the subquery's own tables first, so ``WHERE customer_id = id`` inside a
    subquery over orders means ``orders.id``, whatever ``customers`` has to offer.
    """
    caught = [_capture_in(schema, q) for q in _both(a, b)]
    if bool(caught[0]) == bool(caught[1]):
        return None
    name, inner, outer = caught[0] or caught[1]  # type: ignore[misc]
    return (
        "A column in the subquery is not the one it looks like",
        f"Inside the subquery, {name} without a table name means {inner}.{name}, not {outer}.{name}. The subquery "
        f"ignores the outer row, so its test gives the same result for all of them. Write {outer}.{name} in full.",
        "captured-column",
    )


def _capture_in(schema: Schema, q: Query) -> tuple[str, str, str] | None:
    for select in q.raw.find_all(exp.Select):
        parent = select.parent_select
        if parent is None or not select.find_ancestor(exp.Exists, exp.In, exp.EQ, exp.NEQ):
            continue
        inner, outer = set(_sources(select, schema).values()), _sources(parent, schema).values()
        for x in select.find_all(exp.EQ):
            if x.parent_select is not select or not all(isinstance(s, exp.Column) for s in (x.left, x.right)):
                continue
            sides = [_origin_raw(s, select, schema) for s in (x.left, x.right)]
            if not all(sides) or not all(s[0] in inner for s in sides if s):
                continue
            for column in (x.left, x.right):
                here = [t for t in inner if column.name in schema[t].names]
                there = [t for t in outer if column.name in schema[t].names]
                if not column.table and here and there and there[0] != here[0]:
                    return column.name, here[0], there[0]
                if not column.table and here and there and x.left.name == x.right.name:
                    return column.name, here[0], there[0]
    return None


def _origin_raw(c: exp.Column, select: exp.Select, schema: Schema) -> tuple[str, str] | None:
    sources = _sources(select, schema)
    if c.table:
        return (sources[c.table], c.name) if c.table in sources else None
    return next(((t, c.name) for t in sources.values() if c.name in schema[t].names), None)


def _outer_join_undone(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """LEFT JOIN in both, but one filters the joined table in WHERE instead of ON."""

    def undone(q: Query) -> str | None:
        for s in q.qualified.find_all(exp.Select):
            right = {j.this.alias_or_name for j in s.args.get("joins") or [] if j.side == "LEFT"}
            where = s.args.get("where")
            if not right or where is None:
                continue
            for x in where.find_all(exp.Column):
                if x.table in right and not isinstance(x.parent, exp.Is) and not x.find_ancestor(exp.Coalesce):
                    return _sources(s, schema).get(x.table, x.table)
        return None

    ta, tb = undone(a), undone(b)
    if bool(ta) != bool(tb) and any(j.side == "LEFT" for q in _both(a, b) for j in q.qualified.find_all(exp.Join)):
        table = ta or tb
        return (
            "A WHERE filter on the joined table undoes the LEFT JOIN",
            f"Rows without a match have NULLs in every {table} column, and the WHERE clause throws those rows "
            "away. In the ON clause the same condition would keep them.",
            "left-join-where",
        )
    return None


def _inner_or_outer(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    def outer(q: Query) -> int:
        return sum(1 for j in q.qualified.find_all(exp.Join) if j.side)

    if (outer(a) == 0) != (outer(b) == 0) and (_count(a, exp.Join) and _count(b, exp.Join)):
        which = "second" if outer(a) else "first"
        return (
            "An inner join drops rows that have no match",
            f"The {which} query uses a plain JOIN, so a row with nothing to join to disappears. "
            "The other query keeps it with an outer join.",
            "inner-vs-left-join",
        )
    return None


def _count_star(schema: Schema, a: Query, b: Query, c: Clues, r: tuple[Result, Result]) -> Found:
    def stars(q: Query) -> tuple[int, int]:
        counts = list(q.qualified.find_all(exp.Count))
        star = sum(1 for n in counts if isinstance(n.this, (exp.Star, exp.Literal)))
        plain_ = sum(1 for n in counts if isinstance(n.this, exp.Column))
        return star, plain_

    (sa, pa), (sb, pb) = stars(a), stars(b)
    if (sa > sb and pb > pa) or (sb > sa and pa > pb):
        return (
            "COUNT(*) counts rows, COUNT(column) skips NULLs",
            "The two only agree when the counted column has a value in every row. After an outer join, "
            "a row without a match still counts as one for COUNT(*).",
            "count-star-vs-column",
        )
    return None


def _date_plus_number(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """MySQL only: ``day + 1`` is arithmetic on digits, not on the calendar."""

    def spot(q: Query) -> exp.Expression | None:
        sums = q.qualified.find_all(exp.Add, exp.Sub)
        return next((n for n in sums if any(s.meta.get("date_as_number") for s in (n.left, n.right))), None)

    found = [spot(q) for q in _both(a, b)]
    if bool(found[0]) == bool(found[1]):
        return None
    return (
        f"{a.dialect.label} adds 1 to a date as if it were a number",
        "The date 31 January 2024 becomes the number 20240131, and adding 1 gives 20240132, which is no date. It works "
        "until the last day of a month. Write + INTERVAL 1 DAY instead.",
        "date-plus-number",
    )


def _cut_quotient(schema: Schema, a: Query, b: Query, c: Clues, results: tuple[Result, Result]) -> Found:
    """``AVG(x) * 100`` is 33.3333, and 33.3300 if the average was stored on the way."""
    cut = depends_on_lost_digits(schema, a, b)
    if cut is None or not (c.only_at_home or _nearly_the_same(*results)):
        return None
    return (
        f"{a.dialect.label} cuts a quotient short when it stores or rounds one",
        "It keeps four more decimal places than the number that was divided, so 1 / 3 becomes 0.3333. A stored average "
        "is not equal to one that was not stored, and computing with it loses more digits. The place in the "
        f"{cut[0]} query: {cut[1]}.",
        "cut-quotient",
    )


def _nearly_the_same(x: Result, y: Result) -> bool:
    def close(p: Any, q: Any) -> bool:
        numbers = all(isinstance(v, (int, float, Decimal)) for v in (p, q))
        return math.isclose(p, q, rel_tol=1e-3) if numbers else p == q

    pairs = zip(sorted(x.rows, key=str), sorted(y.rows, key=str), strict=False)
    return len(x.rows) == len(y.rows) and all(close(p, q) for r, s in pairs for p, q in zip(r, s, strict=True))


def _rounding(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """2.5 is halfway between 2 and 3, and which one it becomes depends on how the number is stored."""

    def rules(q: Query) -> set[str]:
        nodes = q.qualified.find_all(exp.Cast, exp.TryCast, exp.Round)
        return {n.meta["rounding"] for n in nodes if "rounding" in n.meta}

    if not rules(a) or not rules(b) or rules(a) == rules(b):
        return None
    casts = [n for q in _both(a, b) for n in q.qualified.find_all(exp.Cast)]
    if a.dialect.casts_look_inside and any(isinstance(n.this.unnest(), exp.Avg) for n in casts):
        return (
            f"{a.dialect.label} rounds an average differently once it has left its query",
            "A CAST written directly around AVG rounds a half to the even number, so 2.5 becomes 2. The same average "
            "read from a subquery is an ordinary decimal, and there 2.5 becomes 3. ROUND(AVG(...)) gives 3 in both "
            "places.",
            "average-cast",
        )
    return (
        "A half is rounded up in one query and to the even number in the other",
        f"In {a.dialect.label} a floating-point 2.5 becomes 2, and a decimal 2.5 becomes 3. The queries do not store "
        "the number the same way when they round it.",
        "rounding-half",
    )


def _null_matches_null(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """INTERSECT and EXCEPT compare whole rows, and there NULL equals NULL."""
    sets = [q.qualified.find(exp.Intersect, exp.Except) for q in _both(a, b)]
    if bool(sets[0]) == bool(sets[1]) or not c.nulls:
        return None
    word = type(sets[0] or sets[1]).__name__.upper()
    which = "first" if sets[0] else "second"
    column = ".".join(c.nulls[0])
    return (
        f"{word} treats two NULLs as equal, and = does not",
        f"{column} is NULL here. The {which} query uses {word}, which matches NULL with NULL. A join or an = in the "
        "other query never does. IS NOT DISTINCT FROM would.",
        "null-set-operation",
    )


def _duplicates(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    def removes(q: Query) -> tuple[int, int]:
        unions = list(q.qualified.find_all(exp.Union))
        dedup = sum(1 for u in unions if u.args.get("distinct"))
        plain_ = sum(1 for s in q.qualified.find_all(exp.Select) if s.args.get("distinct"))
        return dedup, plain_

    (ua, da), (ub, db_) = removes(a), removes(b)
    if ua != ub:
        return (
            "UNION removes duplicate rows, UNION ALL keeps them",
            "One query uses UNION and the other does not, so a row that appears twice is returned once or twice.",
            "union-vs-union-all",
        )
    others = (exp.AggFunc, exp.Intersect, exp.Except)  # which remove duplicates without saying DISTINCT
    if da != db_ and not any(q.qualified.find(*others) for q in _both(a, b)):
        return (
            "One query removes duplicates and the other keeps them",
            "DISTINCT appears in only one of the queries, so repeated rows come back a different number of times.",
            "missing-distinct",
        )
    return None


def _fan_out(schema: Schema, a: Query, b: Query, c: Clues, r: tuple[Result, Result]) -> Found:
    """A joined table has two rows for one key, and something downstream adds them up."""

    def joined_on(q: Query) -> set[tuple[str, str]]:
        """Columns that a stored table is joined on. A subquery that groups by the column is not one."""
        out = set()
        for s in q.qualified.find_all(exp.Select):
            sources = _sources(s, schema)
            if s.args.get("joins"):
                sides = [side for x in s.find_all(exp.EQ) if x.parent_select is s for side in (x.left, x.right)]
                out |= {(sources[n.table], n.name) for n in sides if isinstance(n, exp.Column) and n.table in sources}
        return out

    in_a, in_b = joined_on(a), joined_on(b)
    more = in_a if _count(a, exp.Join) > _count(b, exp.Join) else in_b
    only_one = in_a ^ in_b if _count(a, exp.Join) == _count(b, exp.Join) else more
    for table, column in c.repeated:
        if (table, column) in only_one and not any(k == (column,) for k in schema[table].keys):
            added = any(q.qualified.find(exp.Sum, exp.Count, exp.Avg) for q in _both(a, b))
            effect = "adds it up more than once" if added else "returns it more than once"
            return (
                "The join repeats rows",
                f"Two rows in {table} share the same {column}, so each row they join to appears twice, "
                f"and the query {effect}.",
                "join-fan-out",
            )
    return None


def _last_day(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    if not c.afternoon:
        return None
    bounded = any(
        isinstance(x, (exp.Between, exp.LTE)) for q in _both(a, b) for x in q.qualified.find_all(exp.Between, exp.LTE)
    )
    if bounded:
        table, column = c.afternoon[0]
        return (
            "The date range stops at midnight, so most of its last day is missing",
            f"{table}.{column} holds a time of day. A bare date as the upper limit means 00:00 on that date, so "
            "anything later that day falls outside it. Use < with the following day instead.",
            "date-range-end",
        )
    return None


def _ties(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    def picks_one(q: Query) -> str:
        """How the query singles out one of several tied rows, if it does."""
        if any(w.args.get("order") for n in q.qualified.find_all(exp.RowNumber) if (w := n.find_ancestor(exp.Window))):
            return "ROW_NUMBER"
        if any(s.args.get("limit") and s.args.get("order") for s in q.qualified.find_all(exp.Select)):
            return "LIMIT"
        distinct = (s.args.get("distinct") for s in q.qualified.find_all(exp.Select))
        return "DISTINCT ON" if any(d is not None and d.args.get("on") for d in distinct) else ""

    def keeps_all(q: Query) -> bool:
        return q.qualified.find(exp.Rank, exp.DenseRank, exp.Max, exp.Min, exp.Exists, exp.GT, exp.LT) is not None

    (one, other) = (picks_one(a), b) if picks_one(a) else (picks_one(b), a)
    if one and not picks_one(other) and keeps_all(other) and c.repeated and not c.nulls:
        return (
            "Ties are handled differently",
            f"Two rows tie on the sort column. {one} singles one of them out, while the other query treats them alike.",
            "ties",
        )
    return None


def _nulls_in_order(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    for q in _both(a, b):
        for w in q.qualified.find_all(exp.Ordered):
            s = w.find_ancestor(exp.Select)
            origin = _origin(w.this, s, schema) if s is not None else None
            if origin in c.nulls and w.args.get("desc") and w.args.get("nulls_first"):
                return (
                    "NULL sorts first in descending order",
                    f"{'.'.join(origin)} is NULL in one row, and {a.dialect.label} puts NULLs first when sorting "
                    "with DESC. The 'latest' row is therefore the one with no value. Add NULLS LAST.",
                    "nulls-first-desc",
                )
    return None


def _whole_division(schema: Schema, a: Query, b: Query, c: Clues, r: tuple[Result, Result]) -> Found:
    def whole(q: Query) -> bool:
        return any(n.meta.get("integer_division") for n in q.qualified.find_all(exp.Div))

    if whole(a) != whole(b) and not c.nulls:
        cells = [v for x in (*r[0].rows, *r[1].rows) for v in x]
        if any(isinstance(plain(v), float) for v in cells):
            return (
                "Dividing two whole numbers drops the fraction",
                f"In {a.dialect.label}, 3 / 2 is 1. Multiply by 1.0 or cast one side to DECIMAL to keep the fraction.",
                "integer-division",
            )
    return None


def _empty_sum(schema: Schema, a: Query, b: Query, c: Clues, r: tuple[Result, Result]) -> Found:
    cells = [(x, y) for p, q in zip(r[0].rows, r[1].rows, strict=False) for x, y in zip(p, q, strict=False)]
    mixed = [(x, y) for x, y in cells if (x is None) != (y is None)]
    zero_or_null = any({plain(x), plain(y)} == {None, 0} for x, y in mixed)
    if zero_or_null and any(q.qualified.find(exp.Sum) for q in _both(a, b)):
        return (
            "SUM of nothing is NULL, not 0",
            "With no rows to add up, SUM returns NULL. One query ends up with 0 here and the other with NULL.",
            "sum-of-nothing",
        )
    return None


def _grand_total(schema: Schema, a: Query, b: Query, c: Clues, r: tuple[Result, Result]) -> Found:
    if sorted((len(r[0].rows), len(r[1].rows))) != [0, 1]:
        return None
    one = a if len(r[0].rows) == 1 else b
    tree = one.qualified
    if isinstance(tree, exp.Select) and not tree.args.get("group") and any(_aggregates(tree)):
        return (
            "An aggregate over nothing is still a row",
            "Without GROUP BY, functions like MAX and SUM always return one row, holding NULL when there was "
            "nothing to work on. The other query returns no row at all.",
            "aggregate-of-nothing",
        )
    return None


def _text_functions(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    """TRIM, LOWER or LENGTH in one query and not in the other, and a text in the data that shows it."""
    if c.nulls:
        return None

    def only(kinds: tuple[type[exp.Expression], ...]) -> str | None:
        there = [any(q.qualified.find_all(*kinds)) for q in _both(a, b)]
        return None if there[0] == there[1] else "first" if there[0] else "second"

    in_bytes = [any(n.args.get("binary") for n in q.qualified.find_all(exp.Length)) for q in _both(a, b)]
    for text in c.texts:
        if in_bytes[0] != in_bytes[1] and not text.isascii():
            return (
                f"LENGTH counts bytes in {a.dialect.label}, not characters",
                f"{_show(text)} has {_things(len(text), 'character')} and takes {_things(len(text.encode()), 'byte')}. "
                "CHAR_LENGTH counts characters.",
                "length-in-bytes",
            )
        if text != text.strip() and (who := only((exp.Trim,))):
            return (
                f"Only the {who} query removes the blanks around a text",
                f"{_show(text)} has one at its {'start' if text != text.lstrip() else 'end'}, so TRIM changes it.",
                "blanks",
            )
        if text != text.lower() and (who := only((exp.Lower, exp.Upper, exp.ILike))):
            return (
                f"Only the {who} query ignores upper and lower case",
                f"To {a.dialect.label}, {_show(text)} and {_show(text.lower())} are different texts.",
                "letter-case",
            )
    return None


def _things(n: int, thing: str) -> str:
    return f"{n} {thing}" if n == 1 else f"{n} {thing}s"


def _null_comparison(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    compared: set[tuple[str, str]] = set()
    for q in _both(a, b):
        for s in q.qualified.find_all(exp.Select):
            for x in s.find_all(exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.In, exp.Between, exp.Like):
                for col in x.find_all(exp.Column):
                    o = _origin(col, s, schema)
                    if o:
                        compared.add(o)
    for table, column in c.nulls:
        if (table, column) in compared:
            return (
                "A comparison with NULL is neither true nor false",
                f"{table}.{column} is NULL in one row. Any =, <> or < test against it is UNKNOWN, and WHERE only "
                "keeps rows whose test is true. The two queries handle that row differently.",
                "null-comparison",
            )
    return None


def _null_value(schema: Schema, a: Query, b: Query, c: Clues, _: tuple[Result, Result]) -> Found:
    if not c.nulls:
        return None
    table, column = c.nulls[0]
    return (
        "The queries treat a NULL differently",
        f"{table}.{column} is NULL in one row, and only one of the queries allows for that.",
        "null-handling",
    )


_TRAPS = (
    _cut_quotient,
    _one_spot,
    _filter_and_limit,
    _date_plus_number,
    _rounding,
    _captured,
    _not_in,
    _nulls_in_order,
    _last_day,
    _count_star,
    _outer_join_undone,
    _inner_or_outer,
    _whole_division,
    _null_matches_null,
    _duplicates,
    _ties,
    _grand_total,
    _empty_sum,
    _fan_out,
    _text_functions,
    _null_comparison,
    _null_value,
)
