"""The parser's reading of a text against the database's own. See ``readings.py``."""

from __future__ import annotations

import random
from dataclasses import replace
from itertools import islice

import pytest

from tupleproof.engines.lite import text_dates
from tupleproof.errors import InvalidInput, TupleproofError
from tupleproof.parse import parse_query
from tupleproof.schema import Schema
from tupleproof.symbolic.concrete import NotConcrete, allowed_answers, note_types

from . import readings
from .conftest import scaled

DIALECTS = ["postgres", "mysql", "duckdb", "sqlite"]


def compare(dialect: str, request: pytest.FixtureRequest, texts: list[str], at_least: float) -> None:
    """Run each text as it is. Where the engine has an answer and the interpreter too, it has to be the same."""
    schema, db = Schema.from_ddl(readings.DDL, dialect), readings.rows()
    url = request.getfixturevalue(f"{dialect}_url") if dialect in ("postgres", "mysql") else None
    run, close, errors = readings.as_written(dialect, url)
    agreed = 0
    try:
        for text in texts:
            try:
                rows = tuple(tuple(row) for row in run(text))
            except errors:
                continue
            try:
                q = parse_query(text, schema, dialect)
                note_types(q, schema, [db])
                allowed = allowed_answers(q, schema, db)
            except (NotConcrete, TupleproofError, OverflowError):
                continue  # refused, or left out with a word about it
            if dialect == "sqlite":  # a date is text there
                allowed, rows = replace(allowed, answers=[text_dates(a) for a in allowed.answers]), text_dates(rows)
            assert allowed.includes(rows), f"\n{text}\ninterpreter: {allowed.answers[0]}\nengine:      {rows}"
            agreed += 1
    finally:
        close()
    assert agreed >= at_least * len(texts), f"only {agreed} of {len(texts)} were compared"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_operators_without_parentheses(dialect: str, request: pytest.FixtureRequest) -> None:
    texts = list(islice(readings.operators(dialect, random.Random(6)), scaled(1_500)))
    compare(dialect, request, texts, 0.02 if dialect == "postgres" else 0.1)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_clauses_in_a_row(dialect: str, request: pytest.FixtureRequest) -> None:
    compare(dialect, request, list(readings.statements()), 0.4)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_spellings(dialect: str, request: pytest.FixtureRequest) -> None:
    compare(dialect, request, readings.SPELLINGS[dialect], 0.6)


@pytest.mark.parametrize(
    ("dialect", "sql", "why"),
    [
        ("mysql", "SELECT i FROM t WHERE i = j < k", "Put parentheses around one of them"),
        ("sqlite", "SELECT i FROM t WHERE i = j IN (1, 2)", "Put parentheses around one of them"),
        ("postgres", "SELECT i FROM t WHERE i NOT BETWEEN 1 AND 3 < b", "Put parentheses around one of them"),
        ("mysql", "SELECT i FROM t /*! WHERE i > 1 */", "a comment that MySQL runs"),
        ("mysql", "SELECT /*+ SET_VAR(sql_mode='') */ i FROM t", "SET_VAR"),
        ("mysql", "SELECT x FROM q FULL JOIN r USING (x)", "FULL JOIN, which MySQL does not have"),
        ("postgres", "SELECT x FROM q SEMI JOIN r USING (x)", "SEMI JOIN, which PostgreSQL does not have"),
        ("mysql", "SELECT i FROM t WHERE s = _binary'A'", "INTRODUCER|not allowed|_binary"),
    ],
)
def test_what_the_parser_misreads_is_refused(dialect: str, sql: str, why: str) -> None:
    schema = Schema.from_ddl(readings.DDL, dialect)
    with pytest.raises((InvalidInput, TupleproofError), match=why):
        allowed_answers(parse_query(sql, schema, dialect), schema, readings.rows())


@pytest.mark.parametrize(
    "where",
    [
        "i = 1 AND j BETWEEN 1 AND 3 AND k = 2 OR i < j",
        "CASE WHEN i = 1 THEN j = 2 WHEN i > j THEN b ELSE k = 3 END = TRUE",
        "i = j IS NULL OR (i = j) < k",
        "i <= j AND j <= k AND NOT i = k AND i IN (1, 2) AND j IN (SELECT j FROM t WHERE i = j)",
        "i IS NULL AND j IS NOT NULL AND s LIKE 'a%' AND NOT s LIKE 'b%'",
        "(SELECT COUNT(*) FROM q JOIN r ON q.x = r.x LEFT JOIN u ON u.x = r.x WHERE q.y = r.z GROUP BY q.y = 1) = 2",
        "(SELECT SUM(x) OVER (PARTITION BY x = y ORDER BY x < y) = 1 FROM q LIMIT 1) IS NOT NULL",
        "i < 3 = b AND i = j = TRUE",
    ],
)
def test_ordinary_comparisons_are_not(where: str) -> None:
    parse_query(f"SELECT i = 1 AS a, j < 2, s FROM t WHERE {where}", Schema.from_ddl(readings.DDL, "mysql"), "mysql")
