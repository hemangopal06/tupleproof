"""PostgreSQL: the second opinion, and the place where the user's real data lives.

Two separate jobs with two separate levels of trust:

* ``PostgresReplay`` rebuilds a counterexample in a scratch database and runs both queries there.
  Everything happens in temporary tables inside a transaction that is always rolled back.
* ``LiveDatabase`` connects to a database the user cares about. It is read-only, it never runs the
  user's queries, and it runs only two kinds of statement: catalogue lookups to learn the schema,
  and the counting queries that say whether an assumption holds.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

import psycopg
from psycopg import sql
from sqlglot import exp

from ..data import Database, insert_script, parents_first, quoted
from ..errors import EngineError, InvalidInput
from ..parse import Query, is_cte
from ..report import Fix
from ..schema import Column, Note, Schema
from ..types import T
from .duck import BROKEN, _freeze_clock, to_sql
from .replay import Replayer
from .results import Result

_STATEMENT_TIMEOUT_MS = 3_000


def _first_line(e: Exception) -> str:
    return str(e).split("\n")[0][:300]


def _type(c: Column) -> str:
    if c.type is T.TEXT:
        return f'{c.sql} COLLATE "C"'
    return "NUMERIC" if c.type is T.REAL and not c.declared else c.sql  # keeps 1.5 and 1.50 apart, as the original does


class PostgresReplay(Replayer):
    """Reproduces counterexamples on PostgreSQL. Use a scratch database and an unprivileged role."""

    dialect = "postgres"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._name: str | None = None

    def many(
        self, schema: Schema, databases: Sequence[Database], queries: Sequence[Query], until: float = math.inf
    ) -> tuple[str, list[list[Result]]]:
        out: list[list[Result]] = []
        try:
            with psycopg.connect(self.dsn, connect_timeout=5) as c:
                c.autocommit = False
                name = f"PostgreSQL {c.info.server_version // 10000}.{c.info.server_version % 10000}"
                for db in databases:
                    if out and time.monotonic() > until:
                        break
                    try:
                        out.append(self._run(c, schema, db, queries, as_written=not out))
                    finally:
                        c.rollback()
                return name, out
        except psycopg.Error as e:
            raise EngineError(f"PostgreSQL could not replay the counterexample. {_first_line(e)}") from e

    def _run(
        self, c: psycopg.Connection[Any], schema: Schema, db: Database, queries: Sequence[Query], as_written: bool
    ) -> list[Result]:
        cur = c.cursor()
        cur.execute(f"SET LOCAL statement_timeout = {_STATEMENT_TIMEOUT_MS}")
        cur.execute("SET LOCAL timezone = 'UTC'")
        for name in parents_first(schema):
            columns = ", ".join(f"{quoted(x.name)} {_type(x)}" for x in schema[name].columns)
            cur.execute(f"CREATE TEMP TABLE {quoted(name)} ({columns}) ON COMMIT DROP")
        # Temporary tables only, so a query cannot reach anything that already lives in this database. They are
        # named in full. Otherwise a submitted table called pg_settings would be read from the catalogue, or with
        # the two the other way round, one called date would take the place of the type.
        cur.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        script = insert_script(schema, db, "pg_temp.")
        if script:
            cur.execute(script)
        for t in schema.tables.values():
            for check in t.checks:
                try:
                    with c.transaction():
                        test = f"NOT ({check.sql('postgres')})"
                        cur.execute(f"SELECT 1 FROM pg_temp.{quoted(t.name)} WHERE {test} LIMIT 1")
                        broken = cur.fetchone() is not None
                except psycopg.DataError:  # it cannot be computed for some row, which is then not stored
                    broken = True
                if broken:
                    return [Result(error=BROKEN) for _ in queries]
        out = []
        for q in queries:
            tree = _freeze_clock(q.raw, db.now)
            for table in list(tree.find_all(exp.Table)):
                if not is_cte(table):
                    table.set("db", exp.to_identifier("pg_temp"))
            try:
                text = to_sql(tree, "postgres")
                with c.transaction():
                    cur.execute(text)
                    names = tuple(d.name for d in cur.description or [])
                    rows = tuple(cur.fetchall())
            except (psycopg.Error, EngineError) as e:
                out.append(Result(error=_first_line(e), complaint=_complaint(c, q.text) if as_written else None))
                continue
            out.append(Result(names, rows, complaint=_complaint(c, q.text) if as_written else None))
        return out


def _complaint(c: psycopg.Connection[Any], text: str) -> str | None:
    """Syntax and functions that PostgreSQL does not know, or an ORDER BY that SELECT DISTINCT does not go with.

    The query is prepared, and never runs.

    Other errors are no news. The tables here are temporary and have simpler types than the real ones.
    """
    try:
        with c.transaction(force_rollback=True):
            c.execute("PREPARE as_written AS " + text, prepare=True)  # sent in a way that allows one statement only
            c.execute("DEALLOCATE as_written")
    except (
        psycopg.errors.SyntaxError,
        psycopg.errors.UndefinedFunction,
        psycopg.errors.InvalidColumnReference,
    ) as e:
        return str(e.diag.message_primary)[:300]
    except psycopg.Error:
        return None
    return None


class LiveDatabase:
    """A read-only view of a user's PostgreSQL database."""

    def __init__(self, dsn: str, namespace: str = "public") -> None:
        self.namespace = namespace
        try:
            self.c = psycopg.connect(dsn, connect_timeout=5, autocommit=True)
            self.c.execute("SET default_transaction_read_only = on")
            self.c.execute(f"SET statement_timeout = {_STATEMENT_TIMEOUT_MS * 10}")
            # The catalogue first. A table called text would otherwise take the place of the type.
            self.c.execute(sql.SQL("SET search_path = pg_catalog, {}").format(sql.Identifier(namespace)))
        except psycopg.Error as e:
            raise EngineError(f"Could not connect to PostgreSQL. {_first_line(e)}") from e

    def ddl(self) -> str:
        """What the catalogue says about the data, as a script. So a live database is read just like a dump."""
        where = {"schema": self.namespace}
        tables: dict[str, list[str]] = {}
        try:
            for table, entry in self.c.execute(_COLUMNS, where):
                tables.setdefault(table, []).append(entry)
            for table, entry in self.c.execute(_CONSTRAINTS, where):
                tables[table].append(entry)
            types = [t for (t,) in self.c.execute(_TYPES, where)]
        except psycopg.Error as e:
            raise EngineError(f"Could not read the catalogue. {_first_line(e)}") from e
        if not tables:
            raise InvalidInput(f"No tables were found in schema {self.namespace}.")
        script = types
        if any(" COLLATE loose" in e for entries in tables.values() for e in entries):
            script.append("CREATE COLLATION loose (deterministic = false);")
        script += ["CREATE TABLE {} (\n  {}\n);".format(t, ",\n  ".join(entries)) for t, entries in tables.items()]
        return "\n".join(script)

    def schema(self) -> Schema:
        schema = Schema.from_ddl(self.ddl(), "postgres")
        views = [name.lower() for (name,) in self.c.execute(_VIEWS, {"schema": self.namespace})]
        notes = [Note(v, f"{v} is a view. It is read as a table that may hold any rows.") for v in views]
        return replace(schema, notes=(*schema.notes, *notes))

    def verify(self, fixes: list[Fix]) -> None:
        """Fill in, for every assumption, how many real rows break it."""
        for fix in fixes:
            for a in fix.assumptions:
                with suppress(psycopg.Error):
                    a.violations = self._number(a.probe)
                    a.rows_checked = self._number(
                        sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(a.table)).as_string(self.c)
                    )

    def _number(self, query: str) -> int:
        row = self.c.execute(query).fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        self.c.close()

    def __enter__(self) -> LiveDatabase:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


#: NOT NULL is only a promise on a foreign table, and does not cover older rows when it is not validated.
_COLUMNS = """
SELECT quote_ident(c.relname),
       quote_ident(a.attname) || ' ' || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN NOT l.collisdeterministic THEN ' COLLATE loose' ELSE '' END
       || CASE WHEN a.attnotnull AND c.relkind <> 'f' AND NOT EXISTS (
              SELECT 1 FROM pg_constraint k
              WHERE k.conrelid = c.oid AND k.contype::text = 'n' AND NOT k.convalidated AND a.attnum = ANY (k.conkey))
          THEN ' NOT NULL' ELSE '' END
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_collation l ON l.oid = a.attcollation
WHERE n.nspname = %(schema)s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY c.relname, a.attnum
"""

_TYPES = """
WITH used AS (
    SELECT DISTINCT a.atttypid AS oid FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %(schema)s)
SELECT format('CREATE TYPE %%I AS ENUM (%%s);', t.typname,
              string_agg(quote_literal(e.enumlabel), ', ' ORDER BY e.enumsortorder))
FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid JOIN used ON used.oid = t.oid
GROUP BY t.oid, t.typname
UNION ALL
SELECT format('CREATE DOMAIN %%I AS %%s;', t.typname, format_type(t.typbasetype, t.typtypmod))
FROM pg_type t JOIN used ON used.oid = t.oid WHERE t.typtype = 'd'
ORDER BY 1
"""

_VIEWS = """
SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %(schema)s AND c.relkind IN ('v', 'm')
"""

#: Without rules that older rows may break, and without those that do not bind the rows of tables that inherit.
_CONSTRAINTS = """
WITH heirs AS (
    SELECT i.inhparent AS oid FROM pg_inherits i JOIN pg_class d ON d.oid = i.inhrelid WHERE NOT d.relispartition)
SELECT quote_ident(c.relname),
       CASE WHEN x.indisprimary THEN 'PRIMARY KEY (' ELSE 'UNIQUE (' END
       || (SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY u.pos)
           FROM unnest(x.indkey::int2[]) WITH ORDINALITY u(num, pos)
           JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = u.num
           WHERE u.pos <= x.indnkeyatts) || ')'
FROM pg_index x
JOIN pg_class c ON c.oid = x.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %(schema)s AND x.indisunique AND x.indisvalid AND x.indpred IS NULL AND x.indexprs IS NULL
  AND c.oid NOT IN (SELECT oid FROM heirs)
UNION ALL
SELECT quote_ident(c.relname), pg_get_constraintdef(k.oid)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %(schema)s AND k.convalidated AND (
      (k.contype = 'f' AND c.oid NOT IN (SELECT oid FROM heirs) AND k.confrelid NOT IN (SELECT oid FROM heirs))
   OR (k.contype = 'c' AND NOT (k.connoinherit AND c.oid IN (SELECT oid FROM heirs))))
ORDER BY 1, 2
"""
