"""The solver's version of a query must agree with the known answers.

``test_semantics.py`` runs the interpreter on known values. A proof uses the same interpreter on unknown
ones, together with facts about dates, text and rounding that are only needed there. One fact too many and a
perfectly good database is ruled out, without a word, and the proof does not hold for it.

So here the unknowns are pinned to one known database at a time. The solver's assumptions have to allow it,
and the rows they lead to have to be the right ones.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any

import pytest
import z3

from tupleproof.data import Database, violations
from tupleproof.engines.results import Result, same_rows
from tupleproof.errors import BudgetExceeded, TupleproofError, Unsupported
from tupleproof.parse import Query, parse_query
from tupleproof.prover import Encoding, Prover
from tupleproof.schema import Schema
from tupleproof.symbolic.arithmetic import definitions
from tupleproof.symbolic.concrete import NotConcrete, allowed_answers, decode, note_types
from tupleproof.symbolic.logic import is_const
from tupleproof.symbolic.value import V

from . import test_features, widegen
from .conftest import scaled

DIALECTS = ["postgres", "mysql", "sqlite", "duckdb"]
Engine = Callable[[Schema, Query, list[Database]], list[Result]]


def _rows(e: Encoding, model: z3.ModelRef, words: dict[int, str]) -> tuple[tuple[Any, ...], ...]:
    """The first query's result in the solver's answer."""

    def known(x: Any) -> Any:
        if is_const(x):
            return x
        v = model.eval(x, model_completion=True)
        return z3.is_true(v) if z3.is_bool(v) else v.as_long() if z3.is_int_value(v) else v.as_fraction()

    return tuple(
        tuple(decode(V(c.type, known(c.null), known(c.val)), words) for c in row.cells)
        for row in e.a.rows
        if known(row.present)
    )


def _agree(
    text: str, schema: Schema, dialect: str, databases: list[Database], engine: Engine | None = None
) -> tuple[int, int]:
    """How many of the databases the solver allowed, and on how many its answer could be compared."""
    q, allowed, answered = parse_query(text, schema, dialect), 0, 0
    small = schema.restricted_to(q.tables)
    for db in databases:
        db.rows = {t: db.rows[t] for t in small.tables}
    words = frozenset(x for db in databases for *_, x in db.cells() if isinstance(x, str))
    prover = Prover(small, q, q, time.monotonic() + 20, words)
    prover.spelled_out.add(3)  # try every fact that any proof might use
    try:
        note_types(q, small, databases)
        e = prover.encode(3)
    except (Unsupported, BudgetExceeded):
        return 0, 0
    real = list(engine(small, q, databases)) if engine else []
    for k, db in enumerate(databases):
        if e.db.calendar.used and not prover.window.covers(db):
            continue  # outside the years that the report names
        if real and real[k].ok and e.errors[0] is False:
            rows = real[k].rows
            assert prover.admits(3, db, [rows, rows], slack=1e-3), f"not thought possible\n{text}\n{db.rows}\n{rows}"
            answered += e.ties is False
        assert not violations(small, db)
        try:
            right = allowed_answers(q, small, db)
        except (NotConcrete, TupleproofError):
            right = None
        if right is None and not e.abstracted:
            continue  # the query stops with an error here
        assert prover.admits(3, db), f"ruled out without a reason\n{text}\n{db.rows}"
        allowed += 1
        if right is None or right.reasons or e.ties is not False:
            continue
        s = prover.solver(e, *e.db.pinned_to(db), *definitions(e.nonlinear))
        if prover.ask(s, limit=5.0) != z3.sat:
            continue
        codes = e.db.strings.placed(words | set(e.db.strings.literals))
        rows = _rows(e, s.model(), {code: word for word, code in codes.items()})
        assert same_rows(rows, right.answers[0], ignore_case=q.dialect.ignores_case, tolerance=1e-6), (
            f"\n{text}\n{db.rows}\nsolver: {rows}\nright:  {right.answers[0]}"
        )
        answered += not real
    return allowed, answered


@pytest.mark.parametrize("dialect", DIALECTS)
def test_the_encoding_allows_every_database_and_gives_its_answer(dialect: str) -> None:
    schema = Schema.from_ddl(widegen.ddl(dialect), dialect)
    counts = []
    for n in range(scaled(120)):
        r = random.Random(n)
        text = widegen.WideGen(700_000 + n, dialect).query()
        counts.append(_agree(text, schema, dialect, [widegen.database(r) for _ in range(3)]))
    allowed, answered = map(sum, zip(*counts, strict=True))
    assert allowed > scaled(200) and answered > scaled(120), (allowed, answered)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_the_encoding_of_each_feature(dialect: str, request: pytest.FixtureRequest) -> None:
    """And what a real engine returns has to be possible, also where a function is a black box to the solver."""
    engine = test_features.engine_for(dialect, request)
    schema, r, counts = test_features.schema_for(dialect), random.Random(9), []
    for text in test_features.queries(dialect):
        databases = [test_features.database(r) for _ in range(12)]
        some = [db for db in databases if 1 <= len(db.rows["t"]) <= 3 and len(db.rows["u"]) <= 3][:3]
        counts.append(_agree(text, schema, dialect, some, engine))
    without = [text for text, (_, n) in zip(test_features.queries(dialect), counts, strict=True) if not n]
    assert len(without) < 0.3 * len(counts), without  # rows tie, so that several answers are right


@pytest.mark.parametrize("dialect", DIALECTS)
def test_what_real_engines_return_is_possible(dialect: str, request: pytest.FixtureRequest) -> None:
    """Random queries full of functions that are black boxes to the solver, nested in each other."""
    engine, schema = test_features.engine_for(dialect, request), Schema.from_ddl(widegen.ddl(dialect), dialect)
    counts = []
    for n in range(scaled(60)):
        r = random.Random(n)
        text = widegen.WideGen(900_000 + n, dialect, boxes=True).query()
        counts.append(_agree(text, schema, dialect, [widegen.database(r) for _ in range(3)], engine))
    assert sum(answered for _, answered in counts) > scaled(100)


def test_a_fact_that_rules_out_a_database_is_noticed() -> None:
    """The check above can fail: here is an assumption of the kind that once made wrong proofs possible."""
    schema = Schema.from_ddl("CREATE TABLE t (id INT PRIMARY KEY, day DATE)")
    q = parse_query("SELECT id, EXTRACT(MONTH FROM MAX(day) OVER (PARTITION BY id)) AS m FROM t", schema)
    db = Database({"t": [(1, None)]})
    prover = Prover(schema, q, q, time.monotonic() + 20)
    assert prover.admits(1, db)
    e = prover.encode(1)
    e.db.facts += [e.db.calendar.covers(day) for day in e.db.calendar.followed()]
    assert not prover.admits(1, db)


def _to(places: int, rule: str) -> Callable[[Fraction], Fraction]:
    step = Decimal(1).scaleb(-places)
    return lambda x: Fraction((Decimal(x.numerator) / Decimal(x.denominator)).quantize(step, rounding=rule))


@pytest.mark.parametrize(
    ("op", "whole", "real"),
    [
        ("times", True, lambda x, y: x * y),
        ("over", False, lambda x, y: Fraction(x, y) if y else None),
        ("div_int", True, lambda x, y: int(Fraction(x, y)) if y else None),  # towards zero
    ],
)
def test_exact_arithmetic_has_one_answer(op: str, whole: bool, real: Callable[[int, int], Any]) -> None:
    """The definitions that replace a black box allow the right result and no other."""
    sort = z3.IntSort() if whole else z3.RealSort()
    x, y, out = z3.Consts("x y out", sort)
    for a in range(-7, 8):
        for b in range(-3, 4):
            want = real(a, b)
            if want is None:
                continue
            s = z3.Solver()
            s.add(x == a, y == b, *definitions([(op, x, y, out)]))
            right = z3.IntVal(want) if whole else z3.RealVal(want)
            assert s.check(out == right) == z3.sat, (a, op, b)
            assert s.check(out != right) == z3.unsat, (a, op, b, s.model())


@pytest.mark.parametrize(("op", "rule"), [("round", ROUND_HALF_UP), ("round_even", ROUND_HALF_EVEN)])
@pytest.mark.parametrize("places", [0, 1, 2])
def test_exact_rounding_has_one_answer(op: str, rule: str, places: int) -> None:
    x, out = z3.Reals("x out")
    for n in range(-60, 61):
        value = Fraction(n, 8 * 10**places)  # halves, quarters and eighths of the last digit that is kept
        right = z3.RealVal(_to(places, rule)(value))
        s = z3.Solver()
        s.add(x == z3.RealVal(value), *definitions([(op, x, places, out)]))
        assert s.check(out == right) == z3.sat, (op, value)
        assert s.check(out != right) == z3.unsat, (op, value)
