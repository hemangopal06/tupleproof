"""Queries that make sense, and that their own database does not run. What is said about them has to be true."""

from __future__ import annotations

import pytest

from tupleproof import InvalidInput, Options, Verdict, check
from tupleproof.engines import replayers
from tupleproof.parse import parse_query
from tupleproof.refused import RESERVED, refusal
from tupleproof.schema import Schema

from . import readings
from .test_features import queries, schema_for

LIMITED, NAMELESS, HIDDEN = "LIMIT in a subquery", "every subquery in FROM needs a name", "after SELECT DISTINCT"
#: The query, and what is said about it. The tables are those of ``readings.py``.
MYSQL = [
    ("SELECT id FROM t WHERE id IN (SELECT id FROM t ORDER BY i LIMIT 1)", LIMITED),
    ("SELECT id FROM t WHERE id NOT IN ((SELECT x FROM q LIMIT 1) UNION (SELECT z FROM r LIMIT 1))", LIMITED),
    ("SELECT id FROM t WHERE id IN (WITH a AS (SELECT x FROM q) SELECT x FROM a LIMIT 1)", LIMITED),
    ("SELECT id FROM t WHERE i >= ALL (SELECT x FROM q LIMIT 2)", LIMITED),
    ("SELECT id FROM t WHERE i = SOME (SELECT x FROM q LIMIT 2)", LIMITED),
    ("SELECT id FROM t WHERE id = (SELECT x FROM q LIMIT 1)", None),
    ("SELECT id FROM t WHERE EXISTS (SELECT x FROM q LIMIT 1)", None),
    ("SELECT id FROM t WHERE id IN (SELECT x FROM (SELECT x FROM q LIMIT 1) a)", None),
    ("SELECT id FROM t WHERE id IN (WITH a AS (SELECT x FROM q LIMIT 1) SELECT x FROM a)", None),
    ("SELECT id FROM t WHERE id IN (SELECT x FROM q WHERE y = (SELECT z FROM r LIMIT 1))", None),
    ("SELECT COUNT(*) FROM (SELECT DISTINCT i FROM t)", NAMELESS),
    ("SELECT COUNT(*) FROM t JOIN (SELECT x FROM q UNION SELECT z FROM r) ON TRUE", NAMELESS),
    ("SELECT COUNT(*) FROM ((SELECT DISTINCT i FROM t))", NAMELESS),
    ("SELECT COUNT(*) FROM ((SELECT x FROM q) JOIN r ON TRUE)", NAMELESS),
    ("SELECT COUNT(*) FROM (r JOIN (SELECT x FROM q) ON TRUE)", NAMELESS),
    ("SELECT COUNT(*) FROM ((SELECT DISTINCT i FROM t)) a", None),
    ("SELECT COUNT(*) FROM ((SELECT x FROM q) a, (SELECT z FROM r) b)", None),
    ("SELECT COUNT(*) FROM (t JOIN q ON t.i = q.x)", None),
    ("SELECT id, RANK() OVER (ORDER BY i) AS rank FROM t", "rank is a reserved word"),
    ("SELECT id lead FROM t", "lead is a reserved word"),
    ("SELECT 1 FROM t AS groups", "groups is a reserved word"),
    ("WITH system AS (SELECT 1 AS a) SELECT 2", "system is a reserved word"),
    ("SELECT a.id FROM (SELECT id, i AS `rank` FROM t) a WHERE rank = 1", "rank is a reserved word"),
    ("SELECT a.rank FROM (SELECT id, i AS `rank` FROM t) a WHERE a.rank = 1", None),
    ("SELECT rank.id FROM t AS `rank`", None),
    ("SELECT id AS position, i AS 'rank', j AS value FROM t", None),
    ("SELECT 1 AS a FROM dual", None),
]
POSTGRES = [
    ("SELECT DISTINCT i FROM t ORDER BY j", HIDDEN),
    ("SELECT DISTINCT i FROM t GROUP BY i ORDER BY COUNT(*)", HIDDEN),
    ("SELECT 1 FROM (SELECT DISTINCT a.x FROM q a JOIN q b ON a.x = b.x ORDER BY b.x LIMIT 1) c", HIDDEN),
    ("SELECT DISTINCT i, j FROM t ORDER BY j, i", None),
    ("SELECT DISTINCT i AS j FROM t ORDER BY j", None),
    ("SELECT DISTINCT i + j AS a FROM t ORDER BY i + j, a, 1", None),
    ("SELECT DISTINCT * FROM q ORDER BY y", None),
    ("SELECT DISTINCT i, COUNT(*) FROM t GROUP BY i ORDER BY COUNT(*)", None),
    ("SELECT DISTINCT ON (i) i FROM t ORDER BY i, j", None),
    ("SELECT DISTINCT x FROM q JOIN r USING (x) ORDER BY q.x", None),
    ("SELECT COUNT(*) FROM (SELECT DISTINCT i FROM t)", None),
    ("SELECT id AS rank FROM t", None),
]
CASES = [("mysql", *c) for c in MYSQL] + [("postgres", *c) for c in POSTGRES]


@pytest.mark.parametrize(("dialect", "sql", "why"), CASES)
def test_what_is_said(dialect: str, sql: str, why: str | None) -> None:
    found = refusal(parse_query(sql, Schema.from_ddl(readings.DDL, dialect), dialect))
    assert found is None if why is None else found is not None and why in found, found


@pytest.mark.parametrize(("dialect", "cases"), [("mysql", MYSQL), ("postgres", POSTGRES)])
def test_the_database_says_the_same(dialect: str, cases: list[tuple[str, str]], request: pytest.FixtureRequest) -> None:
    run, close, errors = readings.as_written(dialect, request.getfixturevalue(f"{dialect}_url"))
    wrong: list[str] = []
    try:
        for sql, why in cases:
            try:
                run(sql)
            except errors as e:
                wrong += [f"{sql}: {e}"] if why is None else []
            else:
                wrong += [f"{sql}: it runs"] if why is not None else []
        if dialect == "mysql":
            words = run("SELECT LOWER(word) FROM information_schema.keywords WHERE reserved = 1")
            assert {w for (w,) in words} == RESERVED
    finally:
        close()
    assert wrong == []


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_with_a_server_its_own_words_are_shown(dialect: str, request: pytest.FixtureRequest) -> None:
    options = Options(max_rows=1, replay_on=replayers(request.getfixturevalue(f"{dialect}_url")))
    words = {LIMITED: "LIMIT & IN", NAMELESS: "must have its own alias", HIDDEN: "must appear in select list"}
    for sql, why in MYSQL if dialect == "mysql" else POSTGRES:
        if why is not None:
            with pytest.raises(InvalidInput, match=f"does not accept the first query.*{words.get(why, 'syntax')}"):
                check(readings.DDL, sql, sql + " ", dialect, options)


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_nothing_is_said_about_a_query_that_runs(dialect: str) -> None:
    schema = schema_for(dialect)  # test_features.py runs each of them on the real engine
    said = {q: refusal(parse_query(q, schema, dialect)) for q in queries(dialect)}
    assert {q: why for q, why in said.items() if why} == {}


def test_the_report_mentions_it() -> None:
    schema, options = "CREATE TABLE t (id INT PRIMARY KEY, i INT)", Options(max_rows=2)
    a, b = "SELECT id FROM t WHERE id IN (SELECT id FROM t ORDER BY id LIMIT 1)", "SELECT id FROM t ORDER BY id LIMIT 1"
    report = check(schema, a, b, "mysql", options)
    assert report.verdict is Verdict.PROVEN
    assert any(c.startswith("MySQL refuses the first query as it is written: it does not") for c in report.caveats)
    both = check(schema, "SELECT id AS rank FROM t", "SELECT id + 0 AS rank FROM t", "mysql", options)
    assert [c for c in both.caveats if "both queries" in c and "backticks" in c], both.caveats
    fine = check(schema, "SELECT id AS rank FROM t", "SELECT id + 0 AS rank FROM t", "postgres", options)
    assert not any("refuses" in c for c in fine.caveats)
