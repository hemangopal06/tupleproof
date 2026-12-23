"""In MySQL ``x - y`` is UNSIGNED if one of the two is. A query that gets below zero there stops with an error."""

from __future__ import annotations

import random

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.parse import parse_query
from tupleproof.schema import Schema
from tupleproof.symbolic.concrete import interpret

from .conftest import scaled

SCHEMA = Schema.from_ddl("CREATE TABLE t (id INT PRIMARY KEY, x INT UNSIGNED, y SMALLINT UNSIGNED, i INT)", "mysql")
#: Each can get below zero.
SUMS = [
    "x - y", "x - i", "i - x", "x + i", "x * i", "x - y + 5", "x - (y - 1)", "-x + y", "-x - i", "i DIV x", "i % x - 1",
    "x % 3 - 1", "x - 1.5", "ABS(x - y)", "x - y IS NULL", "CAST(x AS SIGNED) - y", "CAST(i AS UNSIGNED) - x",
    "CAST(x AS SIGNED) - CAST(y AS SIGNED)", "COALESCE(x, y) - 1", "IF(x > 1, x, y) - 2", "(y > 0) - x",
    "CASE WHEN x > 1 THEN x END - 2", "CASE WHEN x > y THEN x - y ELSE 0 END", "GREATEST(x, y) - 2",
    "NULLIF(x, 1) - 2", "FLOOR(x) - 1", "x / 2 - 1", "(x > 0) - 1", "id - ROW_NUMBER() OVER (ORDER BY id)",
    "i - RANK() OVER (ORDER BY id)", "NTILE(2) OVER (ORDER BY id) - 2", "x - LAG(x) OVER (ORDER BY id)",
    "MAX(x) OVER () - 2", "SUM(x) OVER () - 5", "(SELECT MAX(y) FROM t) - 1", "COUNT(*) OVER () - x",
    "SUM(x) OVER () - x", "x - SUM(y) OVER () * 2", "ABS(SUM(y) OVER ()) - 5 - x", "x - 3 * SUM(i) OVER ()",
]  # fmt: skip
#: Numbers with and without a sign meet here. The type of the result then depends on how large they can get.
MIXED = [
    "COALESCE(x, 0) - 1", "IF(x > 1, x, 0) - 2", "LEAST(x, 1) - 1", "x - LAG(x, 1, 0) OVER (ORDER BY id)",
    "y - COALESCE(x, 0)", "y - COALESCE(x, i)", "x - CASE WHEN x > y THEN x - y ELSE 0 END", "y - GREATEST(x, i)",
]  # fmt: skip
WHOLE = [
    "SELECT MAX(x) - MIN(y) AS a, COUNT(*) - 5 AS b, SUM(x) - 5 AS c FROM t",
    "SELECT q.r - 2 AS a FROM (SELECT ROW_NUMBER() OVER (ORDER BY id) AS r FROM t) q",
    "SELECT q.x - 2 AS a FROM (SELECT x FROM t UNION SELECT 1) q",
    "SELECT q.x - 2 AS a FROM (SELECT x FROM t UNION SELECT y FROM t) q",
    "SELECT id FROM t WHERE CASE WHEN x > y THEN x - y > 1 ELSE FALSE END",
    "SELECT COUNT(*) AS n FROM t GROUP BY x - y",
]


def test_a_real_mysql_stops_at_the_same_places(mysql_url: str) -> None:
    r, server, stopped = random.Random(4), replayers(mysql_url)[0], 0
    databases = [
        Database({"t": [(k, r.choice([0, 1, 2, 3, None]), r.choice([0, 1, 2]), r.choice([-1, 1, 4])) for k in ids]})
        for ids in (sorted(r.sample(range(4), r.randint(1, 3))) for _ in range(scaled(12)))
    ]
    texts = [f"SELECT id, {x} AS a FROM t" for x in SUMS + MIXED] + WHOLE
    queries = [parse_query(q, SCHEMA, "mysql") for q in texts]
    _, runs = server.many(SCHEMA, databases, queries)
    for db, results in zip(databases, runs, strict=True):
        for query, result in zip(queries, results, strict=True):
            assert result.ok or "UNSIGNED value is out of range" in (result.error or ""), (query.text, result.error)
            expected, mixed = bool(interpret(query, SCHEMA, db)[1]), any(x in query.text for x in MIXED)
            assert expected is not result.ok or (mixed and not expected), (query.text, db.rows, result)
            stopped += expected
    assert stopped > 100 * scaled(12) / 12


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("SELECT id FROM t WHERE x - y >= 0", "SELECT id FROM t WHERE x >= y"),
        (
            "SELECT id, i - ROW_NUMBER() OVER (ORDER BY id) AS d FROM t",
            "SELECT id, i - CAST(ROW_NUMBER() OVER (ORDER BY id) AS SIGNED) AS d FROM t",
        ),
    ],
)
def test_the_report_says_that_only_one_can_fail(a: str, b: str) -> None:
    report = check(SCHEMA, a, b, "mysql", Options(max_rows=2, seconds=20))
    assert report.verdict is Verdict.PROVEN, report.summary
    assert "The first query can fail with an UNSIGNED number below zero on data where the second runs fine." in (
        report.caveats
    )
