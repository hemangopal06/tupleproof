"""Pairs written by hand, each to break one particular line of the checker.

``hard_pairs.json`` holds the schema, both queries, and data on which the real engine was asked, with its
answer: do they return different rows? Most of these pairs were once proven to match although they do not.
Where a proof is still given for a pair that differs, the report has to say that such data is left out.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb
import pytest

from tupleproof import InvalidInput, Options, Verdict, check
from tupleproof.engines import replayers
from tupleproof.engines.results import same_rows

PAIRS: list[dict[str, Any]] = json.loads((Path(__file__).parent / "hard_pairs.json").read_text(encoding="utf-8"))
OPTIONS = Options(max_rows=3, seconds=6, find_fixes=False)
#: Every tenth pair together, so that the work spreads over several processes.
PARTS = 10
Run = Callable[[str], Any]


@contextmanager
def postgres(url: str) -> Iterator[Run]:
    import psycopg

    with psycopg.connect(url) as c:
        name = f"pair_{secrets.token_hex(5)}"
        c.execute(f"CREATE SCHEMA {name}")
        c.execute(f"SET LOCAL search_path = {name}")
        yield lambda sql: _rows(c.execute(sql.encode()))
        c.rollback()


@contextmanager
def mysql(url: str) -> Iterator[Run]:
    import pymysql

    at = urlsplit(url)
    c = pymysql.connect(
        host=at.hostname, port=at.port or 3306, user=at.username or "", password=at.password or "", autocommit=True
    )
    name = f"tupleproof_pair_{secrets.token_hex(5)}"
    cursor = c.cursor()

    def run(sql: str) -> Any:
        cursor.execute(sql)
        return cursor.fetchall()

    run(f"CREATE DATABASE `{name}`")
    try:
        run(f"USE `{name}`")
        run("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
        yield run
    finally:
        run(f"DROP DATABASE `{name}`")
        c.close()


@contextmanager
def sqlite(_: str) -> Iterator[Run]:
    c = sqlite3.connect(":memory:")
    yield lambda sql: c.execute(sql).fetchall()
    c.close()


@contextmanager
def duck(_: str) -> Iterator[Run]:
    c = duckdb.connect(":memory:")
    yield lambda sql: c.execute(sql).fetchall()
    c.close()


def _rows(cursor: Any) -> Any:
    return cursor.fetchall() if cursor.description else []


ENGINES = {"postgres": postgres, "mysql": mysql, "sqlite": sqlite, "duckdb": duck}


def pairs(dialect: str) -> list[dict[str, Any]]:
    return [p for p in PAIRS if p["dialect"] == dialect and p["differs"] is not None]


@pytest.mark.parametrize("dialect", ENGINES)
def test_the_record_is_right(dialect: str, request: pytest.FixtureRequest) -> None:
    """Ask the real engine again. A new version may have changed its mind."""
    url = request.getfixturevalue(f"{dialect}_url") if dialect in ("postgres", "mysql") else ""
    for p in pairs(dialect):
        with ENGINES[dialect](url) as run:
            for statement in [*p["schema"].split(";"), *p["data"]]:
                if statement.strip():
                    run(statement)
            a, b = (tuple(map(tuple, run(p[q]))) for q in "ab")
        assert same_rows(a, b) is not p["differs"], (p["name"], a, b)


@pytest.mark.parametrize("part", range(PARTS))
def test_no_pair_that_differs_is_proven(part: int) -> None:
    for p in PAIRS[part::PARTS]:
        try:
            report = check(p["schema"], p["a"], p["b"], p["dialect"], OPTIONS)
        except InvalidInput:
            continue
        if report.verdict is Verdict.PROVEN and p["differs"]:
            assert report.proof is not None and "limit" in p, f"{p['name']}: {report.summary}"
            assert any(p["limit"] in line for line in report.proof.scope), (p["name"], report.proof.scope)


@pytest.mark.parametrize("part", range(PARTS))
@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_a_difference_is_one_on_the_real_server_too(dialect: str, part: int, request: pytest.FixtureRequest) -> None:
    """DuckDB stands in for the server when there is none, so its answers have to be the server's."""
    replay = replayers(request.getfixturevalue(f"{dialect}_url"))
    for p in [p for p in PAIRS if p["dialect"] == dialect][part::PARTS]:
        try:
            alone = check(p["schema"], p["a"], p["b"], dialect, OPTIONS)
            if alone.verdict is not Verdict.DIFFERENT:
                continue
            both = check(p["schema"], p["a"], p["b"], dialect, Options(**{**vars(OPTIONS), "replay_on": replay}))
        except InvalidInput:
            continue
        assert both.verdict is Verdict.DIFFERENT, f"{p['name']}: {both.summary}"
