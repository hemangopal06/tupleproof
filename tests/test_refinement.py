"""Ties: the prover's verdict against brute force.

When rows tie, a query has several right answers, and a rewrite is safe when each answer it can
give is one the original could give. Here that definition is applied literally. Every tiny
database is built, every way of breaking the ties is tried, and the result must be what the
prover said without trying any of them.
"""

from __future__ import annotations

import itertools
import random
import time

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.engines.duck import Bench
from tupleproof.errors import InvalidInput
from tupleproof.parse import parse_query
from tupleproof.prover import Answer, Prover
from tupleproof.schema import Schema
from tupleproof.symbolic.concrete import allowed_answers

from .conftest import scaled

DDL = "CREATE TABLE t (id INT PRIMARY KEY, g INT CHECK (g IN (1, 2)), x INT CHECK (x IN (1, 2)));"
SCHEMA = Schema.from_ddl(DDL)
KEYS = ["g", "x", "g, x", "g, id", "id", "x, g", "g DESC", "g DESC, id DESC", "x DESC NULLS LAST"]
VALUES = (None, 1, 2)
#: Every database with at most two rows, up to renaming ids.
DATABASES = [
    Database({"t": [(i + 1, *cells) for i, cells in enumerate(rows)]})
    for n in range(3)
    for rows in itertools.product(itertools.product(VALUES, VALUES), repeat=n)
]


def _query(r: random.Random) -> str:
    order = f"ORDER BY {r.choice(KEYS)}"
    maybe = r.choice([order, order, order, ""])
    out, n = r.choice(["id", "g", "x", "id, g"]), r.choice([1, 1, 2])
    function = r.choice(["ROW_NUMBER()", "ROW_NUMBER()", "RANK()", "DENSE_RANK()"])
    rank = f"{function} OVER ({r.choice(['', 'PARTITION BY g '])}{order})"
    return r.choice(
        [
            f"SELECT {out} FROM t {maybe} LIMIT {n}",
            f"SELECT {out} FROM t {maybe} LIMIT 1 OFFSET 1",
            f"SELECT {out} FROM (SELECT id, g, x, {rank} AS n FROM t) q WHERE n <= {n}",
            f"SELECT DISTINCT ON (g) {out} FROM t ORDER BY g, {r.choice(['x', 'id', 'x, id'])}",
            f"SELECT {out}, {rank} AS n FROM t",
            f"SELECT MIN({out.split(',')[0]}) FROM (SELECT * FROM t {maybe} LIMIT {n}) q",
            f"SELECT id, LAG(x) OVER ({order}) AS p FROM t",
            f"SELECT {out} FROM t WHERE id = (SELECT id FROM t {maybe} LIMIT 1)",
        ]
    )


def _pair(r: random.Random) -> tuple[str, str]:
    a = _query(r)
    if r.random() < 0.4:
        return a, _query(r)
    return a, a.replace("ORDER BY g", "ORDER BY g, id", 1) if r.random() < 0.5 else a.replace(", id", "", 1)


def test_prover_matches_brute_force() -> None:
    r = random.Random(3)
    tally = {"safe": 0, "unsafe": 0}
    while sum(tally.values()) < scaled(50):
        a, b = _pair(r)
        try:
            qa, qb = parse_query(a, SCHEMA), parse_query(b, SCHEMA)
        except InvalidInput:  # taking ", id" out can leave "DESC DESC" behind
            continue
        if len(qa.columns) != len(qb.columns):
            continue
        safe = all(
            allowed_answers(qa, SCHEMA, db).includes(answer)
            for db in DATABASES
            for answer in allowed_answers(qb, SCHEMA, db).answers
        )
        prover = Prover(SCHEMA, qa, qb, time.monotonic() + 60)
        said = all(prover.decide(bound).answer is Answer.SAME for bound in (1, 2))
        assert said == safe, f"brute force says {'safe' if safe else 'unsafe'}\n{a}\n{b}"
        tally["safe" if safe else "unsafe"] += 1
    assert min(tally.values()) >= min(5, scaled(5)), tally


def test_real_answers_are_always_allowed_ones() -> None:
    """Whatever DuckDB picks when rows tie, the interpreter must have listed it."""
    r = random.Random(4)
    ties = 0
    for _ in range(scaled(40)):
        q = parse_query(_query(r), SCHEMA)
        bench = Bench(SCHEMA, [q])
        for db in DATABASES:
            allowed = allowed_answers(q, SCHEMA, db)
            for rows in (db.rows["t"], db.rows["t"][::-1]):
                answer = bench.run(Database({"t": rows}))[0]
                assert allowed.includes(answer.rows), f"{q.text}\n{rows}\n{answer.rows}\n{allowed.answers}"
            ties += bool(allowed.reasons)
        bench.close()
    assert ties > 50, "the databases never made anything tie"


def test_real_answers_on_postgres_are_allowed_too(postgres_url: str) -> None:
    r = random.Random(5)
    postgres = replayers(postgres_url)[0]
    for _ in range(scaled(12)):
        q = parse_query(_query(r), SCHEMA)
        for db in r.sample(DATABASES, 12):
            answer = postgres(SCHEMA, db, [q])[1][0]
            assert allowed_answers(q, SCHEMA, db).includes(answer.rows), f"{q.text}\n{db.rows}\n{answer.rows}"


#: Queries that MySQL accepts and answers with whichever row it likes.
LOOSE = [
    "SELECT g, x FROM t GROUP BY g",
    "SELECT id, MAX(x) FROM t",
    "SELECT id, MAX(x) FROM t GROUP BY g",
    "SELECT x FROM t WHERE id IN (SELECT id FROM t GROUP BY g)",
    "SELECT x FROM t WHERE id NOT IN (SELECT id FROM t GROUP BY g)",
    "SELECT x FROM t WHERE id IN (SELECT id FROM t GROUP BY g HAVING COUNT(*) > 1)",
    "SELECT x FROM t WHERE id IN (SELECT id FROM (SELECT id FROM t GROUP BY g) q)",
    "SELECT x FROM t WHERE EXISTS (SELECT id FROM t u WHERE u.g = t.g GROUP BY g)",
    "SELECT x FROM t WHERE id = (SELECT id FROM t GROUP BY g LIMIT 1)",
    "SELECT id, LAG(x) OVER (ORDER BY g) FROM t",
    "SELECT id FROM (SELECT * FROM t ORDER BY x) q GROUP BY g",
    "SELECT g, x FROM t GROUP BY g HAVING x > 1",
    "SELECT a.id, b.id FROM t a JOIN t b ON a.g = b.g GROUP BY a.g",
    "SELECT id, x FROM t GROUP BY id",
]


def test_real_answers_on_mysql_are_allowed_too(mysql_url: str) -> None:
    mysql = replayers(mysql_url)[0]
    schema = Schema.from_ddl(DDL, "mysql")
    r = random.Random(6)
    for text in LOOSE:
        q = parse_query(text, schema, "mysql")
        for db in r.sample(DATABASES, min(len(DATABASES), scaled(12))):
            answer = mysql(schema, db, [q])[1][0]
            assert answer.ok, f"{text}\n{answer.error}"
            assert allowed_answers(q, schema, db).includes(answer.rows), f"{text}\n{db.rows}\n{answer.rows}"


LOST = ("SELECT id FROM t ORDER BY g, id LIMIT 1", "SELECT id FROM t ORDER BY g LIMIT 1")


@pytest.mark.parametrize(
    ("original", "rewrite", "same"),
    [
        (*LOST, False),
        (*LOST[::-1], True),  # adding a tie-breaker is fine
        ("SELECT id, ROW_NUMBER() OVER (ORDER BY g) FROM t", "SELECT id, RANK() OVER (ORDER BY g) FROM t", False),
        ("SELECT id FROM t ORDER BY g LIMIT 1", "SELECT id FROM t WHERE g = (SELECT MIN(g) FROM t)", False),
        (
            "SELECT id FROM t ORDER BY g LIMIT 1",
            "SELECT id FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY g) AS n FROM t) q WHERE n = 1",
            True,
        ),
        ("SELECT id, ROW_NUMBER() OVER () FROM t", "SELECT id, 1 FROM t", False),
    ],
)
def test_familiar_cases(original: str, rewrite: str, same: bool) -> None:
    report = check(DDL, original, rewrite, options=Options(max_rows=2, seconds=30))
    assert report.verdict is (Verdict.PROVEN if same else Verdict.DIFFERENT), report.summary
    if same:
        assert report.proof is not None and report.proof.ties_covered


def test_losing_the_tie_breaker_is_explained_and_fixable() -> None:
    report = check(DDL, *LOST, options=Options(max_rows=2, seconds=30))
    assert report.counterexample is not None and report.counterexample.on_tie
    assert report.explanation is not None and report.explanation.trap == "lost-tie-breaker"
    assert [a.sentence for a in report.fixes[0].assumptions] == ["t.g is never repeated or NULL"]
    assert "may return something the original never does" in report.summary


def test_mysql_picks_any_row_for_a_column_that_is_not_grouped() -> None:
    strict, loose = "SELECT g, MIN(x) FROM t GROUP BY g", "SELECT g, x FROM t GROUP BY g"
    lost = check(DDL, strict, loose, "mysql", Options(max_rows=2, seconds=30))
    assert lost.verdict is Verdict.DIFFERENT
    assert lost.explanation is not None and "neither grouped nor aggregated" in lost.explanation.detail
    assert check(DDL, loose, strict, "mysql", Options(max_rows=2, seconds=30)).verdict is Verdict.PROVEN
