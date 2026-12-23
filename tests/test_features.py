"""SQL feature by feature: does the interpreter return what the real engine returns?

``test_semantics.py`` does this with random queries. They are good at combinations and bad at the rarer
features, which are written out by hand in ``features.sql``.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import random
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tupleproof.data import Database
from tupleproof.engines.lite import text_dates
from tupleproof.engines.results import same_rows
from tupleproof.errors import TupleproofError
from tupleproof.foreign import LACKS
from tupleproof.parse import parse_query
from tupleproof.schema import Schema
from tupleproof.symbolic.concrete import NotConcrete, allowed_answers, note_types

from .conftest import scaled
from .test_semantics import _dates_as_text, duckdb, server, sqlite

#: ``fine`` keeps fractions of a second. In MySQL a TIMESTAMP does not.
DDL = """
    CREATE TABLE t (
      id INTEGER PRIMARY KEY, g INT, x INT, y BIGINT, d DECIMAL(8, 2), f BOOLEAN, day DATE, tm TIME, s VARCHAR(20),
      ts TIMESTAMP, fine TIMESTAMP, e DOUBLE PRECISION
    );
    CREATE TABLE u (id INTEGER PRIMARY KEY, g INT, x INT, z INT)
"""
NUMBERS = [0, 1, 2, 3, -1]
POOLS: list[list[Any]] = [
    NUMBERS,
    NUMBERS,
    NUMBERS,
    [Decimal(x) for x in ("1.50", "2.50", "0.25", "-2.50", "3.00", "0.05")],
    [True, False],
    [dt.date(2024, 1, 31), dt.date(2024, 2, 29), dt.date(2023, 12, 31)],
    [dt.time(0), dt.time(12), dt.time(23, 59, 59)],
    ["ab", "Ab", "b", "", " b ", "a_c", "abc"],
    [dt.datetime(2024, 1, 31), dt.datetime(2024, 1, 31, 23, 45), dt.datetime(2023, 12, 31, 12, 0, 1)],
    [dt.datetime(2024, 1, 31, 10, 0, 0, 500_000), dt.datetime(1999, 12, 31, 23, 59, 59, 500_000),
     dt.datetime(2024, 1, 31, 10, 0, 0, 123_456), dt.datetime(2024, 2, 1)],
    [1.5, 3.0, -0.25, 0.1],
]  # fmt: skip


def schema_for(dialect: str) -> Schema:
    ddl = DDL.replace("fine TIMESTAMP", "fine DATETIME(6)") if dialect == "mysql" else DDL
    return Schema.from_ddl(ddl, dialect)


def queries(dialect: str) -> list[str]:
    found, wanted = [], False
    for line in (Path(__file__).parent / "features.sql").read_text(encoding="utf-8").splitlines():
        if line.startswith("--"):
            wanted = dialect in line.split()
        elif line and wanted:
            found.append(line.rstrip(";"))
    return found


def database(r: random.Random) -> Database:
    def row(k: int, pools: list[list[Any]]) -> tuple[Any, ...]:
        return (k + 1, *(None if r.random() < 0.25 else r.choice(p) for p in pools))

    t = [row(k, POOLS) for k in range(r.choice([0, 1, 2, 3, 4]))]
    return Database({"t": t, "u": [row(k, POOLS[:3]) for k in range(r.choice([0, 1, 2, 3]))]})


def engine_for(dialect: str, request: pytest.FixtureRequest) -> Any:
    if dialect in ("postgres", "mysql"):
        return server(request.getfixturevalue(f"{dialect}_url"))
    return sqlite if dialect == "sqlite" else duckdb


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite", "duckdb"])
def test_each_feature_against_its_engine(dialect: str, request: pytest.FixtureRequest) -> None:
    engine = engine_for(dialect, request)
    schema, r = schema_for(dialect), random.Random(5)
    compared, left_out = 0, []
    for text in queries(dialect):
        databases = [database(r) for _ in range(scaled(8))]
        q = parse_query(text, schema, dialect)
        try:
            note_types(q, schema, databases)
            for db, real in zip(databases, engine(schema, q, databases), strict=True):
                allowed = allowed_answers(q, schema, db)
                assert real.ok, f"{real.error}\n{text}"
                rows, answers = real.rows, allowed.answers
                if dialect == "sqlite":
                    rows, allowed.answers = _dates_as_text(rows), [_dates_as_text(a) for a in answers]
                assert allowed.includes(rows), f"\n{text}\n{db.rows}\ninterpreter: {answers}\nengine:      {real.rows}"
                compared += 1
        except (NotConcrete, TupleproofError) as e:
            left_out.append((text, str(e)))  # mostly text functions, see test_the_encoding_of_each_feature
    assert compared > 6 * len(queries(dialect)) * scaled(8) / 8 * 0.6, left_out


#: Here SQLite divides whole numbers or not, row by row. The report says that this was not proven, and why.
_DEPENDS_ON_THE_ROW = ("COALESCE(x, 1.5) / 2", "CAST(x AS DECIMAL(6,1)) / 4")


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite"])
def test_the_translation_to_duckdb_means_the_same(dialect: str, request: pytest.FixtureRequest) -> None:
    """The search runs on DuckDB. Without a server of the right kind, so does the last word on a difference."""
    engine, schema, r = engine_for(dialect, request), schema_for(dialect), random.Random(3)
    compared, refused = 0, []
    for text in queries(dialect):
        databases = [database(r) for _ in range(scaled(5))]
        q = parse_query(text, schema, dialect)
        with suppress(TupleproofError, NotConcrete):
            note_types(q, schema, databases)
        for db, real, ours in zip(databases, engine(schema, q, databases), duckdb(schema, q, databases), strict=True):
            assert real.ok, f"{real.error}\n{text}"
            if not ours.ok:
                refused.append(f"{text}: {ours.error}")
                break
            x, y = real.rows, ours.rows
            if dialect == "sqlite":
                y = text_dates(y)
            if not same_rows(x, y, tolerance=1e-3) and not any(part in text for part in _DEPENDS_ON_THE_ROW):
                with suppress(TupleproofError, NotConcrete):
                    if allowed_answers(q, schema, db).as_in(dialect).includes(y):
                        continue  # rows tie, and DuckDB took another one
                raise AssertionError(f"\n{text}\n{db.rows}\nreal:   {x}\nduckdb: {y}")
            compared += 1
    assert len(refused) <= 2, refused
    assert compared > 4 * len(queries(dialect)) * scaled(5) / 5


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "duckdb", "sqlite"])
def test_the_list_of_missing_functions(dialect: str, request: pytest.FixtureRequest) -> None:
    """A query is refused for a function on this list, so the database really has to lack it."""
    path = Path(__file__).parents[1] / "scripts" / "list_functions.py"
    spec = importlib.util.spec_from_file_location("list_functions", path)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    ask = getattr(script, f"ask_{dialect}")
    found = ask(request.getfixturevalue(f"{dialect}_url")) if dialect in ("postgres", "mysql") else ask()
    assert set(found) >= LACKS[dialect]  # an older version can lack more
