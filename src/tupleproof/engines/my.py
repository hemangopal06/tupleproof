"""MySQL, for replaying counterexamples found in MySQL queries.

MySQL cannot read a temporary table twice in one query, so each replay gets a database of its own
that is dropped again afterwards. The role needs rights on databases named ``tupleproof_%`` and
nothing else.
"""

from __future__ import annotations

import datetime as dt
import math
import secrets
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

import pymysql
from pymysql.constants import ER
from sqlglot import exp

from ..data import Database, parents_first, quoted
from ..errors import EngineError
from ..parse import Query
from ..schema import Column, Schema
from ..types import T
from .duck import BROKEN, _freeze_clock, to_sql
from .replay import Replayer
from .results import Result

_TYPES = {
    T.INT: "BIGINT",
    T.TEXT: "VARCHAR(255)",
    T.DATE: "DATE",
    T.TS: "DATETIME",
    T.TIME: "TIME",
    T.BOOL: "BOOLEAN",
}
_STATEMENT_TIMEOUT_MS = 3_000
#: Why MySQL refuses a query, whatever is in the tables.
_REFUSALS = (ER.PARSE_ERROR, ER.SP_DOES_NOT_EXIST, ER.DERIVED_MUST_HAVE_ALIAS, ER.NOT_SUPPORTED_YET)


def _first_line(e: Exception) -> str:
    return str(e.args[-1] if e.args else e).split("\n")[0][:300]


def _type(c: Column) -> str:
    if c.floating:
        return "DOUBLE"
    if c.type is T.REAL:
        scale = 4 if c.scale is None else c.scale
        return f"DECIMAL({min(max(30, scale + 20), 65)}, {scale})"
    if c.type is T.INT:
        return f"{'BIGINT' if c.wide else 'INT'}{' UNSIGNED' * c.unsigned}"
    if c.type in (T.TS, T.TIME):  # the number of digits shows when the value is written as text
        return f"{_TYPES[c.type]}({7 - len(str(c.tick))})"
    return _TYPES[c.type]


class MySQLSession:
    """One scratch database with the schema's tables, reused for many small sets of rows."""

    def __init__(self, dsn: dict[str, Any], schema: Schema) -> None:
        self.schema = schema
        self.order = parents_first(schema)
        self.name = f"tupleproof_{secrets.token_hex(6)}"
        try:
            self.c = pymysql.connect(**dsn, connect_timeout=5, autocommit=True)
            self.cursor = self.c.cursor()
            self.version = f"MySQL {'.'.join(self.c.get_server_info().split('-')[0].split('.')[:3])}"
            # Accept what the MySQL dialect here accepts, including columns that are not grouped.
            self.cursor.execute("SET SESSION sql_mode = 'STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'")
            self.cursor.execute(f"SET SESSION max_execution_time = {_STATEMENT_TIMEOUT_MS}")
            self.cursor.execute(f"CREATE DATABASE `{self.name}`")
            self.cursor.execute(f"USE `{self.name}`")
            for t in self.order:
                columns = ", ".join(f"{quoted(c.name, '`')} {_type(c)}" for c in schema[t].columns)
                self.cursor.execute(f"CREATE TABLE {quoted(t, '`')} ({columns})")
        except pymysql.Error as e:
            raise EngineError(f"MySQL could not replay the counterexample. {_first_line(e)}") from e

    def run(self, db: Database, queries: Sequence[Query], as_written: bool = False) -> list[Result]:
        try:
            for t in self.order:
                self.cursor.execute(f"DELETE FROM {quoted(t, '`')}")
                rows = db.rows.get(t, [])
                if rows:
                    marks = ", ".join(["%s"] * len(rows[0]))
                    self.cursor.executemany(f"INSERT INTO {quoted(t, '`')} VALUES ({marks})", rows)
            for table in self.schema.tables.values():
                for check in table.checks:
                    test = f"SELECT 1 FROM {quoted(table.name, '`')} WHERE NOT ({check.sql('mysql')}) LIMIT 1"
                    self.cursor.execute(test)
                    if self.cursor.fetchone():
                        return [Result(error=BROKEN) for _ in queries]
        except pymysql.Error as e:
            raise EngineError(f"MySQL could not load the rows. {_first_line(e)}") from e
        out = [self._one(_freeze_clock(q.raw, db.now)) for q in queries]
        if as_written:
            out = [replace(r, complaint=self._complaint(q.text)) for q, r in zip(queries, out, strict=True)]
        return out

    def _one(self, tree: exp.Expression) -> Result:
        try:
            self.cursor.execute(to_sql(tree, "mysql"))
            names = tuple(d[0] for d in self.cursor.description or ())
            return Result(names, tuple(tuple(_cell(v) for v in r) for r in self.cursor.fetchall()))
        except (pymysql.Error, EngineError) as e:
            return Result(error=_first_line(e))

    def _complaint(self, text: str) -> str | None:
        """What MySQL does not know or support. The query is prepared, and never runs."""
        try:
            self.cursor.execute("PREPARE as_written FROM %s", (text,))
        except pymysql.Error as e:
            return str(e.args[1])[:300] if e.args[0] in _REFUSALS else None
        return None

    def close(self) -> None:
        with suppress(pymysql.Error):
            self.cursor.execute(f"DROP DATABASE IF EXISTS `{self.name}`")
        with suppress(pymysql.Error):
            self.c.close()


def _cell(v: Any) -> Any:
    if isinstance(v, dt.timedelta):
        return (dt.datetime(1970, 1, 1) + v).time()
    return v


class MySQLReplay(Replayer):
    """Reproduces counterexamples on MySQL. Use a server you do not mind creating databases on."""

    dialect = "mysql"

    def __init__(self, host: str = "127.0.0.1", port: int = 3306, user: str = "tupleproof", password: str = "") -> None:
        self.dsn: dict[str, Any] = {"host": host, "port": port, "user": user, "password": password}

    def many(
        self, schema: Schema, databases: Sequence[Database], queries: Sequence[Query], until: float = math.inf
    ) -> tuple[str, list[list[Result]]]:
        session = MySQLSession(self.dsn, schema)
        out: list[list[Result]] = []
        try:
            for db in databases:
                if out and time.monotonic() > until:
                    break
                out.append(session.run(db, queries, as_written=not out))
            return session.version, out
        finally:
            session.close()


__all__ = ["MySQLReplay", "MySQLSession"]
