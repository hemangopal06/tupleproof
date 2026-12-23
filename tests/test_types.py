"""What a column can hold.

``code VARCHAR(3)`` never holds 'abcd', and a proof may rely on that. It may not rely on anything the type leaves
open. A DOUBLE is not always a multiple of 1/16, and a NUMERIC may have five decimal places. Both were assumed
once, to get counterexamples that are easy to read, and it led to false proofs.
"""

from __future__ import annotations

import datetime as dt
import secrets
import time
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.data import Database
from tupleproof.parse import parse_query
from tupleproof.prover import Prover
from tupleproof.schema import Schema

D = Decimal
WHOLE = [-(2**63), -(2**31) - 1, -(2**31), -32769, -32768, -129, -128, -1, 0, 1, 127, 128, 255, 256, 32767, 32768]
WHOLE += [65535, 65536, 8388607, 8388608, 2**24 - 1, 2**24, 2**31 - 1, 2**31, 2**32 - 1, 2**32, 2**63 - 1]
DECIMALS = [D(x) for x in ("0", "1", "-1", "0.5", "0.1", "0.05", "0.0625", "0.00001", "9.99", "99.9", "999.99", "1000")]
DECIMALS += [D("-999.99"), D("-1000"), D("99999"), D("100000")]
FLOATS = [D(x) for x in ("0", "0.5", "-2.25", "0.0625", "0.03125", "0.1", "1e-9", "123456.75")]
TEXTS = ["", "a", "ab", "abc", "abcd", "Straße"]
TIMES = [dt.time(0), dt.time(1, 2, 3), dt.time(1, 2, 3, 500_000), dt.time(1, 2, 3, 120_000), dt.time(1, 2, 3, 123_456)]
MOMENTS = [dt.datetime.combine(dt.date(2024, 2, 29), t) for t in [*TIMES, dt.time(1, 2, 3, 123_000)]]

SIZED: dict[str, list[tuple[str, list[Any]]]] = {
    "postgres": [
        *((t, WHOLE) for t in ("SMALLINT", "INT", "BIGINT")),
        *((t, DECIMALS) for t in ("NUMERIC", "NUMERIC(5)", "NUMERIC(5, 2)", "DECIMAL(4, 1)", "NUMERIC(2, 3)")),
        *((t, FLOATS) for t in ("DOUBLE PRECISION", "FLOAT(53)")),
        *((t, TEXTS) for t in ("TEXT", "VARCHAR(3)", "VARCHAR")),
        *((t, MOMENTS) for t in ("TIMESTAMP", "TIMESTAMP(0)", "TIMESTAMP(3)")),
        *((t, TIMES) for t in ("TIME", "TIME(0)", "TIME(2)")),
    ],
    "mysql": [
        *((t, WHOLE) for t in ("TINYINT", "TINYINT(1)", "SMALLINT", "MEDIUMINT", "INT", "INT(3)", "BIGINT")),
        *((f"{t} UNSIGNED", WHOLE) for t in ("TINYINT", "SMALLINT", "MEDIUMINT", "INT")),
        *((t, DECIMALS) for t in ("DECIMAL", "DECIMAL(5)", "NUMERIC(5, 2)", "DECIMAL(5, 2) UNSIGNED")),
        *((t, FLOATS) for t in ("DOUBLE", "FLOAT(53)")),
        *((t, TEXTS) for t in ("TEXT", "TEXT(3)", "VARCHAR(3)", "CHAR")),
        *((t, MOMENTS) for t in ("DATETIME", "DATETIME(3)", "DATETIME(6)", "TIMESTAMP")),
        *((t, TIMES) for t in ("TIME", "TIME(2)", "TIME(6)")),
    ],
    "duckdb": [
        *((t, WHOLE) for t in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UTINYINT", "USMALLINT", "UINTEGER")),
        *((t, DECIMALS) for t in ("DECIMAL", "DECIMAL(5)", "DECIMAL(5, 2)")),
        *((t, FLOATS) for t in ("DOUBLE",)),
        *((t, TEXTS) for t in ("VARCHAR", "VARCHAR(3)", "CHAR(3)")),
        *((t, MOMENTS) for t in ("TIMESTAMP", "TIMESTAMP(0)", "TIMESTAMP(1)", "TIMESTAMP(3)", "TIMESTAMP(4)")),
        ("DATETIME", MOMENTS),
    ],
}  # fmt: skip


class Engine:
    """The real thing: which of these values does a column of this type give back unchanged?"""

    def __init__(self, dialect: str, request: pytest.FixtureRequest) -> None:
        self.mark = "%s"
        if dialect == "duckdb":
            import duckdb

            self.mark, self.error, self.cursor = "?", duckdb.Error, duckdb.connect()
        elif dialect == "postgres":
            import psycopg

            connection = psycopg.connect(request.getfixturevalue("postgres_url"), autocommit=True)
            self.error, self.cursor = psycopg.Error, connection.cursor()
        else:
            import pymysql

            at = urlsplit(request.getfixturevalue("mysql_url"))
            login = {"host": at.hostname, "port": at.port or 3306, "user": at.username, "password": at.password or ""}
            self.error, self.cursor = pymysql.Error, pymysql.connect(**login, autocommit=True).cursor()
            place = f"tupleproof_{secrets.token_hex(6)}"
            self.cursor.execute(f"CREATE DATABASE {place}")
            request.addfinalizer(lambda: self.cursor.execute(f"DROP DATABASE {place}"))
            self.cursor.execute(f"USE {place}")

    def keeps(self, kind: str, values: list[Any]) -> list[bool]:
        run, out = self.cursor.execute, []
        run(f"CREATE TEMPORARY TABLE sized (n INT, x {kind})")
        for n, x in enumerate(values):
            try:
                run(f"INSERT INTO sized VALUES ({self.mark}, {self.mark})", (n, float(x) if values is FLOATS else x))
            except self.error:
                out.append(False)
                continue
            run(f"SELECT x FROM sized WHERE n = {n}")
            ((back,),) = self.cursor.fetchall()
            if isinstance(back, dt.timedelta):
                back = (dt.datetime(1970, 1, 1) + back).time()
            out.append(D(repr(back)) == x if isinstance(back, float) else back == x)
        run("DROP TABLE sized")
        return out


@pytest.mark.parametrize("dialect", list(SIZED))
def test_a_value_fits_exactly_if_the_engine_keeps_it(dialect: str, request: pytest.FixtureRequest) -> None:
    engine = Engine(dialect, request)
    for kind, values in SIZED[dialect]:
        schema = Schema.from_ddl(f"CREATE TABLE t (id INT PRIMARY KEY, x {kind})", dialect)
        column = schema["t"].column("x")
        kept = engine.keeps(kind, values)
        assert [column.holds(x) for x in values] == kept, (kind, list(zip(values, kept, strict=True)))

        # The solver has to rule out what does not fit, and nothing else.
        q = parse_query("SELECT id, x FROM t WHERE x IS NOT NULL", schema, dialect)
        words = frozenset(x for x in values if isinstance(x, str))
        prover = Prover(schema, q, q, time.monotonic() + 60, words)
        prover.spelled_out.add(1)
        for x, fits in zip(values, kept, strict=True):
            if column.type.value == "text" and dialect == "mysql" and not fits:
                continue  # not used, because one letter can equal two there
            assert prover.admits(1, Database({"t": [(1, x)]})) == fits, (kind, x)


def _verdict(kind: str, a: str, b: str, dialect: str = "postgres") -> tuple[Verdict, list[str]]:
    ddl = f"CREATE TABLE t (id INT PRIMARY KEY, x {kind})"
    one, two = (f"SELECT id FROM t WHERE {w}" for w in (a, b))
    r = check(ddl, one, two, dialect, Options(seconds=8))
    return r.verdict, r.proof.relied_on if r.proof is not None else []


@pytest.mark.parametrize(
    ("dialect", "kind", "a", "b", "reason"),
    [
        ("mysql", "DATETIME", "x > '2024-01-31 23:59:59'", "x >= '2024-02-01'", "no fraction of a second"),
        ("mysql", "INT UNSIGNED", "x >= 0", "x IS NOT NULL", "between 0 and 4294967295"),
        ("mysql", "DECIMAL(6, 0)", "x > 5", "x >= 6", "no fraction and 6 digits"),
        ("mysql", "DECIMAL(6, 2) UNSIGNED", "x <> 0", "x > 0", "at least 0"),
        ("postgres", "SMALLINT", "x > 40000", "x > 50000", "between -32768 and 32767"),
        ("postgres", "VARCHAR(3)", "x = 'abcdef'", "x = 'abcde'", "at most 3 characters"),
        ("postgres", "NUMERIC(4, 2)", "x > 99.99", "x > 100", "at most 2 decimal places and 4 digits"),
        ("snowflake", "NUMBER(38, 0)", "x > 5", "x >= 6", "no fraction"),
        (
            "postgres",
            "TIMESTAMP(3)",
            "x > '2024-01-01 00:00:00'",
            "x >= '2024-01-01 00:00:00.001'",
            "at most 3 digits of a second",
        ),
    ],
)
def test_a_proof_may_rest_on_a_type_and_then_says_so(dialect: str, kind: str, a: str, b: str, reason: str) -> None:
    verdict, relied_on = _verdict(kind, a, b, dialect)
    assert verdict is Verdict.PROVEN
    assert any(reason in r for r in relied_on), relied_on


def test_a_type_is_not_mentioned_when_the_proof_does_without() -> None:
    verdict, relied_on = _verdict("SMALLINT", "x > 3 AND x > 5", "x > 5")
    assert verdict is Verdict.PROVEN and relied_on == []


@pytest.mark.parametrize(
    ("dialect", "kind", "a", "b"),
    [
        ("postgres", "NUMERIC", "x * 100000 = 1", "1 = 0"),
        ("postgres", "DOUBLE PRECISION", "x * 100000 = 1", "1 = 0"),
        ("postgres", "FLOAT(24)", "x > 0", "x >= 1"),
        ("mysql", "DOUBLE", "x * 1024 = 1", "1 = 0"),
        ("mysql", "DATETIME(6)", "x > '2024-01-31 23:59:59'", "x >= '2024-02-01'"),
        ("mysql", "TEXT(3)", "x = 'abcdef'", "1 = 0"),
        ("mysql", "VARCHAR(1)", "x = 'ss'", "1 = 0"),  # the letter ß
        ("bigquery", "SMALLINT", "x > 40000", "1 = 0"),
        ("snowflake", "INT", "x > 3000000000", "1 = 0"),
        ("duckdb", "VARCHAR(3)", "x = 'abcdef'", "1 = 0"),
        ("duckdb", "TIMESTAMP(1)", "x > '2024-01-01 00:00:00'", "x >= '2024-01-01 00:00:00.1'"),
        ("sqlite", "SMALLINT", "x > 40000", "1 = 0"),
        ("sqlite", "DECIMAL(10, 2)", "x * 1000 = 1", "1 = 0"),
        ("sqlite", "VARCHAR(3)", "x = 'abcdef'", "1 = 0"),
    ],
)
def test_nothing_is_taken_from_a_type_that_does_not_promise_it(dialect: str, kind: str, a: str, b: str) -> None:
    assert _verdict(kind, a, b, dialect)[0] is not Verdict.PROVEN


@pytest.mark.parametrize(
    ("dialect", "kind", "a", "b"),
    [
        ("mysql", "DATETIME", "x <= '2024-01-31 23:59:59'", "x < '2024-02-01'"),
        ("mysql", "INT UNSIGNED", "x > -1", "x >= 0 OR x < 0"),
        ("postgres", "SMALLINT", "x < 40000", "x < 50000"),
    ],
)  # fmt: skip
def test_no_difference_is_reported_on_data_that_cannot_be_stored(dialect: str, kind: str, a: str, b: str) -> None:
    assert _verdict(kind, a, b, dialect)[0] is Verdict.PROVEN


def test_a_check_that_stops_with_an_error_keeps_the_row_out() -> None:
    """PostgreSQL does not store x = 0 here: it fails to divide. Behind an OR it never gets there."""
    a, b = "SELECT id FROM t WHERE x = 0", "SELECT id FROM t WHERE 1 = 0"
    ddl = "CREATE TABLE t (id INT PRIMARY KEY, x INT NOT NULL CHECK ({}))"
    assert check(ddl.format("10 / x < 20"), a, b).verdict is Verdict.PROVEN
    assert check(ddl.format("x = 0 OR 10 / x < 20"), a, b).verdict is Verdict.DIFFERENT


def test_a_check_is_read_in_its_own_dialect() -> None:
    """3 / 2 is 1 in PostgreSQL and 1.5 in MySQL."""
    ddl = "CREATE TABLE t (id INT PRIMARY KEY, x INT NOT NULL CHECK (x / 2 = 1))"
    a, b = "SELECT id FROM t WHERE x = 3", "SELECT id FROM t WHERE 1 = 0"
    assert check(ddl, a, b, "postgres").verdict is Verdict.DIFFERENT
    assert check(ddl, a, b, "mysql").verdict is Verdict.PROVEN


@pytest.mark.parametrize("kind", ["NUMERIC(40, 5)", "NUMERIC", "NUMERIC(200, 100)", "DOUBLE PRECISION"])
def test_very_long_numbers_do_not_get_in_the_way(kind: str) -> None:
    """Python's decimals have 28 digits unless told otherwise, and then it raises an error."""
    big = "100000000000000000000000000000.5"
    assert _verdict(kind, f"x > {big}", f"x >= {big}")[0] is not Verdict.PROVEN
    assert _verdict(kind, f"x = {big}", f"NOT x <> {big}")[0] is Verdict.PROVEN


def test_a_long_check_is_read_in_a_moment() -> None:
    either = " OR ".join(f"x / {k} = {k}" for k in range(2, 30))
    ddl = f"CREATE TABLE t (id INT PRIMARY KEY, x INT CHECK ({either}))"
    r = check(ddl, "SELECT id FROM t WHERE x > 3", "SELECT id FROM t WHERE NOT x <= 3")
    assert r.verdict is Verdict.PROVEN and r.milliseconds < 20_000
