"""The shortcut for "the same query written differently" claims a match on *any* data, so it has to be right.

It once renamed every table alias to t0, t1 and so on. A query that already had something called ``t0``
could then collide with a different query, and both were declared the same.
"""

from __future__ import annotations

import random

import pytest

from tupleproof import Verdict, check
from tupleproof.canonical import same_text
from tupleproof.engines.duck import Bench
from tupleproof.engines.results import differ
from tupleproof.errors import TupleproofError
from tupleproof.parse import Query, parse_query
from tupleproof.schema import Schema
from tupleproof.search.generate import Generator

from .conftest import scaled

TWO = "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT); CREATE TABLE u (id INT PRIMARY KEY, x INT, y INT)"

SAME = [
    ("SELECT a FROM t", "SELECT q.a AS total FROM t AS q"),
    ("SELECT a FROM t WHERE a = 1 AND (b = 2 OR b > 3)", "SELECT a FROM t WHERE (3 < b OR 2 = b) AND 1 = a"),
    ("SELECT a AS x, b AS y FROM t ORDER BY y, x LIMIT 1", "SELECT a AS y, b AS x FROM t ORDER BY x, y LIMIT 1"),
    ("SELECT t.a FROM t JOIN u ON t.id = u.id", "SELECT u.a FROM t AS u JOIN u AS t ON t.id = u.id"),
]

NOT_THE_SAME = {
    "a list of values has the name we would invent": (
        "SELECT t0.a FROM t AS q CROSS JOIN (VALUES (7)) AS t0(a)",
        "SELECT q.a FROM t AS q CROSS JOIN (VALUES (7)) AS t0(a)",
    ),
    "a lateral query has the name we would invent": (
        "SELECT t0.a FROM t AS q CROSS JOIN LATERAL (SELECT q.b AS a) AS t0",
        "SELECT q.a FROM t AS q CROSS JOIN LATERAL (SELECT q.b AS a) AS t0",
    ),
    "a nested query sorts by its own output": (
        "SELECT t.a AS p, q.r FROM t JOIN (SELECT x AS p, y AS r FROM u ORDER BY p LIMIT 1) q ON TRUE",
        "SELECT t.a AS r, q.r FROM t JOIN (SELECT x AS p, y AS r FROM u ORDER BY r LIMIT 1) q ON TRUE",
    ),
    "a nested query in a condition does": (
        "SELECT id AS p FROM t WHERE id IN (SELECT q.p FROM (SELECT x AS p, y AS r FROM u ORDER BY p LIMIT 1) q)",
        "SELECT id AS r FROM t WHERE id IN (SELECT q.p FROM (SELECT x AS p, y AS r FROM u ORDER BY r LIMIT 1) q)",
    ),
    "the sort follows a different output": (
        "SELECT a AS x, b AS y FROM t ORDER BY x LIMIT 1",
        "SELECT a AS y, b AS x FROM t ORDER BY x LIMIT 1",
    ),
    "the two sides of a self-join are swapped in one place": (
        "SELECT p.a FROM t p JOIN t q ON p.b = q.id",
        "SELECT q.a FROM t p JOIN t q ON p.b = q.id",
    ),
    "a guard moves behind the division it protects": (
        "SELECT id FROM t WHERE a <> 0 AND 10 / a > 1",
        "SELECT id FROM t WHERE 10 / a > 1 AND a <> 0",
    ),
}


def pair(ddl: str, a: str, b: str, dialect: str = "postgres") -> tuple[Schema, Query, Query]:
    schema = Schema.from_ddl(ddl, dialect)
    return schema, parse_query(a, schema, dialect), parse_query(b, schema, dialect)


@pytest.mark.parametrize(("a", "b"), SAME)
def test_the_same_query_is_recognised(a: str, b: str) -> None:
    _, x, y = pair(TWO, a, b)
    assert same_text(x, y)
    report = check(TWO, a, b)
    assert report.verdict is Verdict.PROVEN and report.proof and report.proof.bound == 0


@pytest.mark.parametrize(("a", "b"), NOT_THE_SAME.values(), ids=NOT_THE_SAME.keys())
def test_a_different_query_is_not(a: str, b: str) -> None:
    _, x, y = pair(TWO, a, b)
    assert not same_text(x, y)


def test_a_database_is_asked_even_then(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the comparison of texts were wrong again, running both queries would show it."""
    monkeypatch.setattr("tupleproof.checker.same_text", lambda a, b: True)
    assert check(TWO, "SELECT a FROM t", "SELECT b FROM t").verdict is Verdict.DIFFERENT


#: Names that mean something to somebody: the ones the shortcut used to invent, columns, tables, outputs.
NAMES = ["t0", "t1", "output 0", "p", "r", "t", "u", "a", "x", "\ue0000"]


def trap(shape: random.Random, names: random.Random) -> str:
    """A query where names can be confused. ``shape`` decides what it is made of, and ``names`` what
    everything is called and which table each column refers to."""
    one, two = (f'"{n}"' for n in names.sample(NAMES, 2))
    first, second = (f'"{n}"' for n in names.sample(NAMES, 2))
    inner = [f'"{n}"' for n in names.sample(NAMES, 2)]
    source, columns = shape.choice(
        [
            (f"CROSS JOIN (VALUES (7, 8), (9, 6)) AS {two}(a, b)", ["a", "b"]),
            (f"CROSS JOIN LATERAL (SELECT {one}.b AS a, {one}.a AS b) AS {two}", ["a", "b"]),
            (f"JOIN t AS {two} ON {one}.b = {two}.id", ["a", "b"]),
            (
                f"CROSS JOIN (SELECT x AS {inner[0]}, y AS {inner[1]} FROM u ORDER BY {names.choice(inner)} LIMIT 1)"
                f" AS {two}",
                inner,
            ),
        ]
    )
    place = shape.randrange(2)
    ours, theirs = f"{one}.{shape.choice('ab')}", f"{two}.{columns[place]}"
    picked = names.choice([(ours, theirs), (theirs, ours), (ours, ours)]) if columns == ["a", "b"] else (ours, theirs)
    tail = f" ORDER BY {names.choice([first, second])}, 1, 2 LIMIT 2" if shape.random() < 0.5 else ""
    return f"SELECT {picked[0]} AS {first}, {picked[1]} AS {second} FROM t AS {one} {source}{tail}"


def test_whatever_is_called_the_same_gives_the_same_rows() -> None:
    schema = Schema.from_ddl(TWO, "postgres")
    called_same = called_different = 0
    for n in range(scaled(1500)):
        a, b = trap(random.Random(n), random.Random(2 * n)), trap(random.Random(n), random.Random(2 * n + 1))
        try:
            x, y = parse_query(a, schema, "postgres"), parse_query(b, schema, "postgres")
        except TupleproofError:
            continue
        if not same_text(x, y):
            called_different += 1
            continue
        called_same += 1
        bench = Bench(schema, [x, y])
        try:
            for db in Generator(schema, [x, y], seed=n).databases(15):
                p, q = bench.run(db)
                assert not differ(p, q), f"\n{a}\n{b}\n{db.rows}"
        finally:
            bench.close()
    assert called_same > scaled(50) and called_different > scaled(300), (called_same, called_different)
