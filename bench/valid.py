"""Is a pair that Tupleproof refuses valid SQL? The database decides, not the tool.

Without this, whatever the tool cannot read would be filed under "not valid SQL", and its share of answers
would look better than it is. Both texts are prepared on a real server, exactly as they are in the benchmark,
and never run.
"""

from __future__ import annotations

import secrets
from urllib.parse import unquote, urlsplit

import psycopg
import pymysql

import verieql
from tupleproof.data import quoted
from tupleproof.types import T

_POSTGRES = {
    T.INT: "INTEGER", T.REAL: "NUMERIC", T.TEXT: "TEXT", T.DATE: "DATE", T.TS: "TIMESTAMP", T.TIME: "TIME",
    T.BOOL: "BOOLEAN",
}  # fmt: skip
_MYSQL = {**_POSTGRES, T.REAL: "DECIMAL(20, 6)", T.TEXT: "VARCHAR(200)", T.TS: "DATETIME"}


def taken_by_the_database(case: verieql.Case, url: str) -> bool:
    return _by_mysql(case, url) if url.startswith("mysql") else _by_postgres(case, url)


def _by_postgres(case: verieql.Case, url: str) -> bool:
    with psycopg.connect(url, prepare_threshold=None) as c:  # one transaction, rolled back below
        c.execute("CREATE SCHEMA tupleproof_valid")
        c.execute("SET LOCAL search_path TO tupleproof_valid")
        for t in case.schema.tables.values():
            c.execute(f"CREATE TABLE {quoted(t.name)} ({_columns(t.columns, _POSTGRES)})")
        try:
            for text in (case.a, case.b):
                c.execute("PREPARE as_written AS " + text)
                c.execute("DEALLOCATE as_written")
        except psycopg.Error:
            return False
        finally:
            c.rollback()
    return True


def _by_mysql(case: verieql.Case, url: str) -> bool:
    at = urlsplit(url)
    c = pymysql.connect(
        host=at.hostname, port=at.port or 3306, user=unquote(at.username or "root"), password=unquote(at.password or "")
    )
    name = f"tupleproof_{secrets.token_hex(6)}"
    with c, c.cursor() as k:
        k.execute(f"CREATE DATABASE {name}")
        try:
            k.execute(f"USE {name}")
            k.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
            for t in case.schema.tables.values():
                k.execute(f"CREATE TABLE {quoted(t.name, '`')} ({_columns(t.columns, _MYSQL, '`')})")
            for text in (case.a, case.b):
                k.execute("PREPARE as_written FROM %s", (text,))
                k.execute("DEALLOCATE PREPARE as_written")
        except pymysql.Error:
            return False
        finally:
            k.execute(f"DROP DATABASE {name}")
    return True


def _columns(columns: tuple, kinds: dict[T, str], mark: str = '"') -> str:  # type: ignore[type-arg]
    return ", ".join(f"{quoted(c.name, mark)} {kinds[c.type]}" for c in columns)
