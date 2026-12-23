"""The interpreter must agree with real databases.

Every proof rests on ``symbolic/interpreter.py`` meaning by a query what the database means by it.
With known values instead of unknown ones, the same code is an ordinary SQL engine, so it can be
run next to DuckDB, SQLite, PostgreSQL and MySQL on the same rows. This test found that MySQL reads
``day + 1`` as a sum of digits, which had made wrong proofs possible.
"""

from __future__ import annotations

import datetime as dt
import random
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.engines.duck import Bench
from tupleproof.engines.results import Result
from tupleproof.errors import InvalidInput, TupleproofError, Unsupported
from tupleproof.parse import Query, parse_query
from tupleproof.schema import Schema
from tupleproof.search.generate import Generator
from tupleproof.symbolic.concrete import NotConcrete, allowed_answers, note_types

from . import widegen
from .conftest import SHOP, scaled
from .sqlgen import NUMBERS, NumberGen, SqlGen

Engine = Callable[[Schema, Query, list[Database]], Iterator[Result]]


def duckdb(schema: Schema, q: Query, databases: list[Database]) -> Iterator[Result]:
    bench = Bench(schema, [q])
    try:
        for db in databases:
            yield bench.run(db)[0]
    finally:
        bench.close()


def sqlite(schema: Schema, q: Query, databases: list[Database]) -> Iterator[Result]:
    c = sqlite3.connect(":memory:")
    for t in schema.tables.values():
        c.execute(f"CREATE TABLE {t.name} ({', '.join(t.names)})")
    for db in databases:
        for t in schema.tables.values():
            c.execute(f"DELETE FROM {t.name}")
            marks = ", ".join("?" * len(t.columns))
            c.executemany(f"INSERT INTO {t.name} VALUES ({marks})", [[_sqlite(v) for v in r] for r in db.rows[t.name]])
        try:
            yield Result(rows=tuple(c.execute(q.text).fetchall()))
        except sqlite3.Error as e:
            yield Result(error=str(e))


def _sqlite(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (dt.date, dt.time)) else float(v) if isinstance(v, Decimal) else v


def _dates_as_text(rows: Iterable[tuple[Any, ...]]) -> tuple[tuple[Any, ...], ...]:
    """SQLite has no dates. It stores the text, and gives it back."""
    return tuple(tuple(v.isoformat() if isinstance(v, (dt.date, dt.time)) else v for v in r) for r in rows)


def server(url: str) -> Engine:
    def run(schema: Schema, q: Query, databases: list[Database]) -> Iterator[Result]:
        for db in databases:
            yield replayers(url)[0](schema, db, [q])[1][0]

    return run


def compare(
    engine: Engine, dialect: str, queries: int, databases: int, seed: int, kind: str = "shop"
) -> dict[str, int]:
    """Put random queries to the engine and the interpreter, and insist on the same answers."""
    ddl, write = {
        "shop": (SHOP, SqlGen),
        "numbers": (NUMBERS, NumberGen),
        "wide": (widegen.ddl(dialect), widegen.WideGen),
    }[kind]
    schema = Schema.from_ddl(ddl, dialect)
    seen = {"compared": 0, "queries": 0, "with ties": 0, "skipped": 0}
    for n in range(queries):
        text = write(seed + n, dialect).query()
        try:
            q = parse_query(text, schema, dialect)
        except InvalidInput as e:
            pytest.fail(f"The generator wrote a query the parser refuses: {e}\n{text}")
        small = schema.restricted_to(q.tables)
        dbs = Generator(small, [q], seed=n).databases(databases)
        if kind == "wide":
            r = random.Random(n)
            dbs = [widegen.database(r) for _ in range(databases)]
            for db in dbs:
                db.rows = {t: db.rows[t] for t in small.tables}
        note_types(q, small, dbs)
        try:
            for db, real in zip(dbs, engine(small, q, dbs), strict=True):
                try:
                    allowed = allowed_answers(q, small, db)
                except Unsupported as e:
                    if "stops with an error" in str(e):
                        assert not real.ok, f"only the interpreter fails\n{text}\n{db.rows}"
                        continue
                    raise
                assert real.ok, f"{real.error}\n{text}"
                if engine is sqlite:
                    allowed = replace(allowed, answers=[_dates_as_text(a) for a in allowed.answers])
                assert allowed.includes(real.rows), (
                    f"\n{text}\n{db.rows}\ninterpreter: {allowed.answers}\nengine:      {real.rows}"
                )
                seen["compared"] += 1
                seen["with ties"] += bool(allowed.reasons)
            seen["queries"] += 1
        except (NotConcrete, TupleproofError):
            seen["skipped"] += 1
    # What stays unknown in the model on purpose, such as the result of LOWER, cannot be compared. The whole
    # grammar uses more of that than a shop's queries do.
    assert seen["skipped"] < 3 + queries * (0.2 if kind == "wide" else 0.1), f"too much was skipped: {seen}"
    return seen


def test_against_duckdb() -> None:
    assert compare(duckdb, "duckdb", scaled(150), 12, 0)["compared"] > 1_000 * min(1, scaled(150) / 150)


def test_postgres_queries_translated_for_duckdb() -> None:
    compare(duckdb, "postgres", scaled(150), 12, 10_000)


def test_mysql_queries_translated_for_duckdb() -> None:
    compare(duckdb, "mysql", scaled(150), 12, 20_000)


def test_against_sqlite() -> None:
    compare(sqlite, "sqlite", scaled(200), 12, 30_000)


def test_against_postgres(postgres_url: str) -> None:
    compare(server(postgres_url), "postgres", scaled(60), 6, 40_000)


def test_against_mysql(mysql_url: str) -> None:
    compare(server(mysql_url), "mysql", scaled(40), 5, 50_000)


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "mysql"])
def test_arithmetic_against_duckdb(dialect: str) -> None:
    compare(duckdb, dialect, scaled(150), 12, 60_000, "numbers")


def test_arithmetic_against_sqlite() -> None:
    compare(sqlite, "sqlite", scaled(150), 12, 70_000, "numbers")


def test_arithmetic_against_postgres(postgres_url: str) -> None:
    compare(server(postgres_url), "postgres", scaled(80), 6, 80_000, "numbers")


def test_arithmetic_against_mysql(mysql_url: str) -> None:
    compare(server(mysql_url), "mysql", scaled(60), 5, 90_000, "numbers")


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "mysql", "sqlite"])
def test_the_whole_grammar_against_duckdb(dialect: str) -> None:
    compare(duckdb, dialect, scaled(250), 4, 100_000, "wide")


def test_the_whole_grammar_against_sqlite() -> None:
    compare(sqlite, "sqlite", scaled(250), 4, 110_000, "wide")


def test_the_whole_grammar_against_postgres(postgres_url: str) -> None:
    compare(server(postgres_url), "postgres", scaled(200), 4, 120_000, "wide")


def test_the_whole_grammar_against_mysql(mysql_url: str) -> None:
    compare(server(mysql_url), "mysql", scaled(120), 4, 130_000, "wide")
