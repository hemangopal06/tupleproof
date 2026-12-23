"""Running the symbolic interpreter on known values.

With every value known, all formulas fold to constants and the interpreter becomes an ordinary,
slow SQL engine. That makes its semantics testable: on the same rows it must agree with DuckDB and
PostgreSQL. Every proof rests on this interpreter, so this is the test that matters most.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from typing import Any

from sqlglot import exp

from ..data import Database
from ..engines.results import same_rows
from ..errors import InvalidInput, TupleproofError, Unsupported
from ..parse import Query
from ..schema import Schema
from .blackbox import NotConcrete
from .calendar import Calendar, day_number, from_day_number
from .choice import Choice, Explore, Reason
from .interpreter import Interpreter
from .logic import is_const
from .relation import Relation, Row, absent
from .strings import NeedLiteral, Strings
from .value import T, V, default_of, encode, micros, stored

_EPOCH = dt.datetime(1970, 1, 1)


def decode(v: V, words: dict[int, str]) -> Any:
    if not isinstance(v.null, bool) or (not v.null and not is_const(v.val)):
        raise NotConcrete
    if v.null:
        return None
    if v.type is T.TEXT:
        return words[v.val]
    if v.type is T.DATE:
        return from_day_number(v.val)
    if v.type is T.TS:
        return _EPOCH + dt.timedelta(microseconds=v.val)
    if v.type is T.TIME:
        return (_EPOCH + dt.timedelta(microseconds=v.val)).time()
    if v.type is T.REAL:
        return Decimal(v.val.numerator) / Decimal(v.val.denominator) if isinstance(v.val, Fraction) else v.val
    return v.val


def interpret(
    query: Query, schema: Schema, db: Database, choice: Choice | None = None, types_only: bool = False
) -> tuple[list[tuple[Any, ...]], frozenset[str], bool]:
    """The query's rows on this database, why it could fail, and whether a tie decided it."""
    known = set(query.literals)
    for t in schema.tables.values():
        for r in db.rows.get(t.name, []):
            known |= {x for x, c in zip(r, t.columns, strict=True) if c.type is T.TEXT and x is not None}
    for _ in range(50):
        strings = Strings(known, ignore_case=query.dialect.ignores_case)
        try:
            return _run(query, schema, db, strings, choice, types_only)
        except NeedLiteral as e:
            known.add(e.text)
    raise Unsupported("too many computed strings")


@dataclass
class Allowed:
    """The answers SQL allows a query to give on one database."""

    answers: list[tuple[tuple[Any, ...], ...]]
    #: False when there were too many ways to break the ties to list them all.
    complete: bool
    #: What the query leaves open. Empty when there is only one answer.
    reasons: list[Reason]
    ignore_case: bool = False
    #: How far a number may be off. The model is exact, and a database keeps only so many digits of a quotient.
    tolerance: float = 1e-9

    def as_in(self, engine: str) -> Allowed:
        """The same answers in the form in which this engine returns them. SQLite returns dates as text."""
        if engine != "sqlite":
            return self
        from ..engines.lite import text_dates

        return replace(self, answers=[text_dates(a) for a in self.answers])

    def includes(self, rows: tuple[tuple[Any, ...], ...]) -> bool:
        return not self.complete or any(
            same_rows(rows, a, ignore_case=self.ignore_case, tolerance=self.tolerance) for a in self.answers
        )


def allowed_answers(query: Query, schema: Schema, db: Database, limit: int = 200) -> Allowed:
    """Break the ties on this database in every possible way and collect the results."""
    explore = Explore(limit)
    fold = query.dialect.ignores_case
    found: list[tuple[tuple[Any, ...], ...]] = []
    for _ in range(limit):
        rows, failed, _ = interpret(query, schema, db, explore)
        if failed:
            raise Unsupported("a query that stops with an error")
        if not any(same_rows(tuple(rows), a, ignore_case=fold) for a in found):
            found.append(tuple(rows))
        if not explore.advance():
            open_ = list(explore.reasons) if len(found) > 1 else []
            return Allowed(found, not explore.cut_short, open_, fold, query.dialect.tolerance)
    return Allowed(found, False, list(explore.reasons), fold, query.dialect.tolerance)


def _run(
    query: Query, schema: Schema, db: Database, strings: Strings, choice: Choice | None, types_only: bool
) -> tuple[list[tuple[Any, ...]], frozenset[str], bool]:
    if choice is not None:
        choice.made.clear()
    tables = {
        t.name: Relation(
            t.names,
            [
                Row(
                    True,
                    tuple(
                        stored(encode(x, c.type, strings), c, query.dialect) for x, c in zip(r, t.columns, strict=True)
                    ),
                )
                for r in db.rows.get(t.name, [])
            ]
            or [
                absent(
                    Row(True, tuple(stored(V(c.type, True, default_of(c.type)), c, query.dialect) for c in t.columns))
                )
            ],
        )
        for t in schema.tables.values()
    }
    facts: list[Any] = []
    interp = Interpreter(
        tables,
        schema,
        query.dialect,
        strings,
        Calendar(2015, 2030),
        facts,
        day_number(db.today),
        choice=choice,
        clock=micros(db.clock),
        types_only=types_only,
    )
    result = interp.run(query.qualified)
    words = strings.decode([strings.code(s) for s in strings.literals])
    if any(not isinstance(c, bool) for c in (*(c for _, c in interp.errors), *interp.ties)):
        raise NotConcrete
    rows = []
    for r in result.rows:
        if not isinstance(r.present, bool):
            raise NotConcrete
        if r.present:
            rows.append(tuple(decode(c, words) for c in r.cells))
    return rows, frozenset(why for why, c in interp.errors if c), any(interp.ties)


def note_types(query: Query, schema: Schema, samples: list[Database]) -> None:
    """Mark the places where a dialect's meaning depends on operand types.

    In PostgreSQL ``/`` drops the fraction for whole numbers, and 2.5 rounds to 2 or to 3 depending on
    how it is stored. In MySQL a date next to a number is read as a number. The types behind these
    depend on column widths and aggregates, which the interpreter already works out, so running it on
    a few databases settles every place it reaches. It leaves marks on the syntax tree, where the
    translation to DuckDB picks them up.
    """
    columns = [c for t in schema.tables.values() for c in t.columns]
    divides = query.dialect.integer_division and query.qualified.find(exp.Div) is not None
    dates = query.dialect.dates_are_numbers and any(c.type is T.DATE for c in columns)
    writes = query.qualified.find(exp.Round, exp.Cast, exp.TryCast, exp.Concat, exp.DPipe) is not None
    strict = query.dialect.keeps_stored_types or any(c.labels for c in columns)
    if not (divides or dates or strict or writes):  # there is less to find, and every check pays for the search
        samples = sorted(samples, key=lambda db: -db.size())[:3]
    for db in samples:
        try:
            interpret(query, schema, db, types_only=True)
        except InvalidInput:  # a comparison this database settles in a way nobody would expect
            raise
        except (NotConcrete, TupleproofError):
            pass
