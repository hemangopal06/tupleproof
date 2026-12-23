"""Asks each database which of the functions that the parser knows it lacks.

    python scripts/list_functions.py postgresql://... mysql://... > src/tupleproof/foreign.py

The parser accepts ``DATEDIFF(a, b)`` in a PostgreSQL query and would even translate it, so without this list such a
query could be "proven", although PostgreSQL refuses to run it. A test compares the list with the servers.
"""

from __future__ import annotations

import sqlite3
import sys
import textwrap
from collections.abc import Callable
from contextlib import suppress
from urllib.parse import unquote, urlsplit

import duckdb
import psycopg
import pymysql
import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError

from tupleproof.allowlist import ALLOWED_FUNCTIONS

#: Enough different arguments to tell "there is no such function" from "not with these arguments".
ARGUMENTS = (
    "()", "(1)", "('a')", "(1, 2)", "('a', 'b')", "('a', 1)", "(1, 2, 3)", "('a', 'b', 'c')", "(day)",
    "(DAY, day, day)", "(YEAR FROM day)", "('a' IN ('b'))", "(1 AS CHAR)", "(day, INTERVAL 1 DAY)",
    "() OVER (ORDER BY day)", "(1) OVER (ORDER BY day)", "(1, 1) OVER (ORDER BY day)",
    "(0.5) WITHIN GROUP (ORDER BY day)",
)  # fmt: skip
#: These are read by ``parse.py`` itself.
OWN = {"NOW", "LOCALTIME", "TODAY", "ADDDATE", "SUBDATE", "WEEKDAY", "FIELD"}
#: A bracket may also follow these where they are operators and types.
NO_FUNCTIONS = {"XOR", "EXISTS", "TIME", "TIMESTAMP", "DATETIME"}


def names(dialect: str) -> list[str]:
    """The functions that the parser reads and the prover takes in."""
    parser = Dialect.get_or_raise(dialect).parser_class
    out = set(OWN)
    for name in {str(x).upper() for x in (*parser.FUNCTIONS, *parser.FUNCTION_PARSERS)}:
        for given in ("a", "a, b", "a, b, c"):
            with suppress(SqlglotError):
                call = sqlglot.parse_one(f"SELECT {name}({given})", read=dialect).selects[0].unnest()
                if type(call).__name__ in ALLOWED_FUNCTIONS and isinstance(call, exp.Func):
                    out.add(name)
    return sorted(out - NO_FUNCTIONS)


def lacks(dialect: str, run: Callable[[str], str | None]) -> list[str]:
    """``run`` tries a query and says why it failed, or None."""
    absent = ("no such function", "does not exist", "with name", "syntax error", "SQL syntax", "Parser Error")
    absent += ("No database selected",)  # MySQL, looking for a function that somebody has defined

    def missing(name: str) -> bool:
        tries = (run(f"SELECT {name}{given} FROM (SELECT CURRENT_DATE AS day) q") for given in ARGUMENTS)
        return all(why is not None and any(x in why for x in absent) for why in tries)

    return [n for n in names(dialect) if missing(n)]


def ask_postgres(url: str) -> list[str]:
    with psycopg.connect(url, autocommit=True) as c:

        def run(sql: str) -> str | None:
            try:
                c.execute(sql)  # type: ignore[arg-type]
            except psycopg.Error as e:
                return str(e)
            return None

        rows = c.execute("SELECT proname FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace")
        have = {name.upper() for (name,) in rows}
        return [n for n in lacks("postgres", run) if n not in have]


def ask_mysql(url: str) -> list[str]:
    parts = urlsplit(url)
    host, user, password = (
        parts.hostname or "127.0.0.1",
        unquote(parts.username or "root"),
        unquote(parts.password or ""),
    )
    with pymysql.connect(host=host, port=parts.port or 3306, user=user, password=password) as c, c.cursor() as cursor:

        def run(sql: str) -> str | None:
            try:
                cursor.execute(sql)
            except pymysql.Error as e:
                return str(e)
            return None

        return lacks("mysql", run)


def ask_duckdb() -> list[str]:
    c = duckdb.connect()

    def run(sql: str) -> str | None:
        try:
            c.execute(sql)
        except duckdb.Error as e:
            return str(e)
        return None

    return lacks("duckdb", run)


def ask_sqlite() -> list[str]:
    c = sqlite3.connect(":memory:")

    def run(sql: str) -> str | None:
        try:
            c.execute(sql)
        except sqlite3.Error as e:
            return str(e)
        return None

    return lacks("sqlite", run)


def write(found: dict[str, list[str]]) -> str:
    out = ['"""Functions that the parser knows from other databases, and that this one lacks.', ""]
    out += ["Written by ``scripts/list_functions.py``, which asks the databases.", '"""', "", "LACKS = {"]
    for dialect, absent in found.items():
        out.append(f'    "{dialect}": frozenset(')
        out += ['        """', *textwrap.wrap(" ".join(absent), 110, initial_indent=" " * 8, subsequent_indent=" " * 8)]
        out += ['        """.split()', "    ),"]
    return "\n".join([*out, "}", ""])


if __name__ == "__main__":
    postgres, mysql = sys.argv[1:]
    print(
        write(
            {
                "postgres": ask_postgres(postgres),
                "mysql": ask_mysql(mysql),
                "duckdb": ask_duckdb(),
                "sqlite": ask_sqlite(),
            }
        ),
        end="",
    )
