"""Schemas the way people have them: dumps, scripts, and years of ALTER TABLE.

``dumps/`` holds the output of the real ``pg_dump`` and ``mysqldump`` for tables with every oddity we could think of.
They go to this reader and to the real server. The server's catalogue is then the judge of what the reader made of
the text. ``bench/schemas.py`` does the same with the schema files of well-known projects.
"""

from __future__ import annotations

import random
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tupleproof import Verdict, check
from tupleproof.errors import InvalidInput
from tupleproof.parse import parse_query
from tupleproof.schema import Schema, Table

from .conftest import scaled

DUMPS = {d: (Path(__file__).parent / "dumps" / f"{d}.sql").read_text(encoding="utf-8") for d in ("postgres", "mysql")}


def _same(mine: Table, real: Table) -> None:
    ours, theirs = ([replace(c, refused="yes" * bool(c.refused)) for c in t.columns] for t in (mine, real))
    assert ours == theirs, mine.name
    assert set(map(frozenset, mine.keys)) == set(map(frozenset, real.keys)), mine.name
    assert set(mine.foreign_keys) == set(real.foreign_keys), mine.name
    assert len(mine.checks) == len(real.checks), mine.name


# ------------------------------------------------------------------ PostgreSQL


@pytest.fixture
def postgres(postgres_url: str) -> Iterator[Any]:
    """Run a script in a namespace of its own, and read back what the catalogue says."""
    import psycopg

    from tupleproof.engines.pg import LiveDatabase

    name = f"ddl_{secrets.token_hex(5)}"
    with psycopg.connect(postgres_url, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {name}")
        c.execute(f"SET search_path = {name}")

        def run(script: str) -> Schema:
            c.execute(script.replace("CONCURRENTLY", "").encode())  # not inside a transaction
            with LiveDatabase(postgres_url, name) as live:
                return live.schema()

        yield run
        c.execute(f"DROP SCHEMA {name} CASCADE")


def test_a_real_pg_dump(postgres: Any) -> None:
    mine = Schema.from_ddl(DUMPS["postgres"])
    script = re.sub(r"(?m)^\\.*$|^SELECT pg_catalog.*$|^CREATE SCHEMA .*$", "", DUMPS["postgres"]).replace("shop.", "")
    real = postgres(script)
    for name, table in mine.tables.items():
        _same(table, real[name])
    assert set(mine.tables) == {"people", "posts", "events", "events_2024", "base", "order items", "date"}
    assert "view" in mine.unread["recent"] and "inherits" in mine.unread["heir"]

    people, posts = mine["people"], mine["posts"]
    refused = {c.name: c.refused for c in people.columns if c.refused}
    assert set(refused) == {"nick", "tags", "meta"} and "any_case" in refused["nick"] and "TEXT[]" in refused["tags"]
    assert people.column("mood").labels == ("ok", "it's sad") and not people.column("id").nullable
    assert people.keys == (("id",), ("email",), ("full_name", "born"))  # not LOWER(email), and not where body IS NULL
    assert posts.keys == (("id",), ("author", "body")) and len(posts.checks) == 5
    assert not mine["base"].keys  # rows of ``heir`` show up in ``base`` and may repeat its ids
    told = {n.table for n in mine.notes}
    assert told == {"people", "posts", "base"}, mine.notes


@pytest.mark.parametrize(
    "changes",
    [
        "ALTER TABLE t ADD PRIMARY KEY (id); ALTER TABLE t ADD UNIQUE (x, y)",
        "ALTER TABLE t ADD CHECK (x > 0), ADD CONSTRAINT c CHECK (y IN (1, 2)), ADD COLUMN z VARCHAR(5) NOT NULL",
        "ALTER TABLE t ADD CHECK (x > 0) NOT VALID",
        "ALTER TABLE t ALTER COLUMN x SET NOT NULL, ALTER y DROP NOT NULL",
        "ALTER TABLE t ALTER COLUMN x TYPE BIGINT, ALTER COLUMN y SET DATA TYPE NUMERIC(6, 2) USING y * 2",
        "ALTER TABLE t ALTER COLUMN id SET NOT NULL; ALTER TABLE t ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY",
        "ALTER TABLE t ADD FOREIGN KEY (x) REFERENCES p (id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED",
        "ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (x, y) REFERENCES p (a, b)",
        "ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (x) REFERENCES p (id) NOT VALID",
        "ALTER TABLE t ADD EXCLUDE USING btree (x WITH =)",
        "CREATE UNIQUE INDEX i ON t USING btree (x, y DESC NULLS LAST) INCLUDE (id)",
        "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i ON t (x); CREATE UNIQUE INDEX ON t ((x + y))",
        "ALTER TABLE t SET (fillfactor = 70), ALTER COLUMN x SET STATISTICS 5; COMMENT ON TABLE t IS 'DROP TABLE t;'",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS key INT; ALTER TABLE t ADD index INT",
        "CREATE TABLE u (LIKE t); CREATE TABLE v (a INT, LIKE t INCLUDING DEFAULTS)",
        "CREATE DOMAIN small AS SMALLINT CHECK (VALUE > 0); ALTER TABLE t ADD COLUMN s small",
        "ALTER TYPE kind ADD VALUE 'c'",
    ],
)
def test_postgres_scripts(changes: str, postgres: Any) -> None:
    script = """
        CREATE TYPE kind AS ENUM ('a', 'b');
        CREATE TABLE p (id INT PRIMARY KEY, a INT, b INT, UNIQUE (a, b));
        CREATE TABLE t (id INT, x INT, y INT NOT NULL, k kind);
    """
    mine = Schema.from_ddl(script + changes)
    real = postgres(script + changes)
    assert set(mine.tables) == set(real.tables)
    for name, table in real.tables.items():
        if "ADD VALUE" in changes and name == "t":
            assert mine["t"].column("k").refused  # it has other values than it was made with
        elif "DOMAIN" in changes and name == "t":
            assert mine["t"].column("s").limits == (-32768, 32767)
        else:
            _same(mine[name], table)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("DROP CONSTRAINT c", "DROP CONSTRAINT c"),
        ("DROP COLUMN x", "DROP COLUMN x"),
        ("RENAME COLUMN x TO z", "RENAME COLUMN x TO z"),
        ("INHERIT p", "inherits"),
        ("ADD PRIMARY KEY (nowhere)", "unknown column, nowhere"),
        ("ALTER COLUMN k TYPE TEXT", "changes the type"),
        ("DO SOMETHING NEW", "DO SOMETHING NEW"),
    ],
)
def test_a_change_that_is_not_read_makes_one_table_unusable(change: str, why: str) -> None:
    schema = Schema.from_ddl(
        "CREATE TYPE kind AS ENUM ('a'); CREATE TABLE p (id INT PRIMARY KEY); "
        f"CREATE TABLE t (id INT, x INT, k kind, CONSTRAINT c CHECK (x > 0)); ALTER TABLE t {change}"
    )
    assert set(schema.tables) == {"p"}
    assert parse_query("SELECT id FROM p", schema)
    with pytest.raises(InvalidInput, match=re.escape(why)):
        parse_query("SELECT id FROM t", schema)


# ----------------------------------------------------------------------- MySQL


@pytest.fixture
def mysql(mysql_url: str) -> Iterator[Any]:
    """Run a script in a database of its own, and read back what SHOW CREATE TABLE prints."""
    import pymysql

    at, name = urlsplit(mysql_url), f"tupleproof_{secrets.token_hex(5)}"
    login = {"host": at.hostname, "port": at.port or 3306, "user": at.username, "password": at.password or ""}
    with pymysql.connect(**login, autocommit=True).cursor() as c:
        c.execute(f"CREATE DATABASE {name}")
        c.execute(f"USE {name}")

        def run(script: str) -> dict[str, dict[str, Any]]:
            for s in filter(str.strip, script.split(";\n")):
                c.execute(s)
            c.execute("SHOW FULL TABLES WHERE table_type = 'BASE TABLE'")
            names = [row[0] for row in c.fetchall()]
            shown, out = "", {}
            for table in names:
                c.execute(f"SHOW CREATE TABLE `{table}`")
                shown += c.fetchone()[1] + ";\n"
            for table, read in Schema.from_ddl(shown, "mysql").tables.items():
                c.execute(f"SHOW COLUMNS FROM `{table}`")
                columns = c.fetchall()
                assert [x.name for x in read.columns if x.hidden] == [r[0] for r in columns if "INVISIBLE" in r[5]]
                nullable = {row[0]: row[2] == "YES" for row in columns}
                c.execute(f"SHOW INDEX FROM `{table}` WHERE Non_unique = 0")
                keys: dict[str, set[str]] = {}
                for row in c.fetchall():
                    keys.setdefault(row[2], set()).add(row[4])
                out[table] = {"table": read, "nullable": nullable, "keys": set(map(frozenset, keys.values()))}
            return out

        yield run
        c.execute(f"DROP DATABASE {name}")


def test_a_real_mysqldump(mysql: Any) -> None:
    mine = Schema.from_ddl(DUMPS["mysql"], "mysql")
    script = DUMPS["mysql"].split("--\n-- Temporary view")[0]
    script = re.sub(r"(?s)DELIMITER ;;.*?DELIMITER ;", "", script)
    # Parents first, which mysqldump leaves to a setting.
    real = mysql(script)
    assert set(mine.tables) == set(real) == {"people", "posts", "log", "old", "order items"}
    for name, table in mine.tables.items():
        assert {c.name: c.nullable for c in table.columns if not c.refused} == {
            c: n for c, n in real[name]["nullable"].items() if not table.column(c).refused
        }
        assert set(map(frozenset, table.keys)) == real[name]["keys"]
    people, posts = mine["people"], mine["posts"]
    assert {c.name for c in people.columns if c.refused} == {"meta", "flags", "pic", "place", "secret"}
    assert people.column("mood").labels == ("ok", "it's sad") and people.column("id").limits == (0, 2**64 - 1)
    assert people.column("city").collation == "utf8mb4_unicode_ci" and not people.column("email").collation
    assert mine["old"].column("x").collation == "latin1_swedish_ci"
    assert len(posts.checks) == 2  # the third one is NOT ENFORCED, in a comment that MySQL obeys
    assert "view" in mine.unread["recent"] and "x" not in mine.tables  # made by a trigger


@pytest.mark.parametrize(
    "changes",
    [
        "ALTER TABLE t ADD PRIMARY KEY (id), ADD KEY k (x), ADD UNIQUE KEY u (y, x);\n"
        "ALTER TABLE t MODIFY id INT NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=5",
        "ALTER TABLE t ADD COLUMN z VARCHAR(5) NOT NULL AFTER id, ADD COLUMN w INT FIRST",
        "ALTER TABLE t MODIFY COLUMN x BIGINT UNSIGNED NOT NULL AFTER y, CHANGE y y DECIMAL(5, 1) NULL",
        "ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (x) REFERENCES p (id), ADD CHECK (y > 0)",
        "ALTER TABLE t ADD CHECK (y > 0) NOT ENFORCED",
        "ALTER TABLE t ADD UNIQUE INDEX u (s(3)), COMMENT = 'x', ENGINE = InnoDB",
        "CREATE UNIQUE INDEX i ON t (x, y)",
        "ALTER TABLE t ADD COLUMN b VARCHAR(9) BINARY, ADD COLUMN c TEXT CHARACTER SET latin1",
        "ALTER TABLE t ADD visible INT COMMENT 'is INVISIBLE', MODIFY x INT INVISIBLE, ADD z INT NOT NULL VISIBLE",
    ],
)
def test_mysql_scripts(changes: str, mysql: Any) -> None:
    script = "CREATE TABLE p (id INT PRIMARY KEY);\nCREATE TABLE t (id INT, x INT, y INT NOT NULL, s VARCHAR(20));\n"
    mine = Schema.from_ddl(script + changes, "mysql")["t"]
    real = mysql(script + changes)["t"]
    _same(mine, real["table"])
    assert {c.name: c.nullable for c in mine.columns} == real["nullable"]
    assert [c.name for c in mine.columns] == list(real["nullable"])
    assert set(map(frozenset, mine.keys)) == real["keys"]


def test_other_collations_hold_for_plain_text_only() -> None:
    """In Swedish å is a letter of its own, and all of MySQL's older collations ignore blanks at the end."""
    ddl = "CREATE TABLE t (id INT PRIMARY KEY, x VARCHAR(20) COLLATE utf8mb4_swedish_ci, y VARCHAR(20) COLLATE {})"
    a, b = "SELECT id FROM t WHERE x = 'Mia'", "SELECT id FROM t WHERE x = 'mia'"
    r = check(ddl.format("utf8mb4_bin"), a, b, "mysql")
    assert r.verdict is Verdict.PROVEN and r.proof is not None
    assert any("utf8mb4_swedish_ci is plain ASCII and has no blanks at the end" in line for line in r.proof.scope)
    with pytest.raises(InvalidInput, match="its own rules for letters"):
        check(ddl.format("utf8mb4_bin"), "SELECT id FROM t WHERE x = 'å'", b, "mysql")
    for odd in ("utf8mb4_bin", "utf8mb4_tr_0900_ai_ci", "utf8mb4_0900_bin", "latin5_turkish_ci"):
        with pytest.raises(InvalidInput, match=f"its collation {odd} is not modelled"):
            check(ddl.format(odd), "SELECT y FROM t", "SELECT y FROM t", "mysql")


# ------------------------------------------------------------------ and the rest


def test_tables_nobody_can_read_do_not_stand_in_the_way() -> None:
    schema = Schema.from_ddl(
        """
        CREATE TABLE good (id INT PRIMARY KEY, area GEOMETRY(Point, 4326), v vector(3), n INT CHECK (n ~ 'x'));
        CREATE TABLE filled AS SELECT * FROM good;
        CREATE TABLE twice (a INT); CREATE TABLE twice (a INT);
        CREATE TABLE part PARTITION OF good FOR VALUES IN (1);
        CREATE VIEW shown AS SELECT 1;
        INSERT INTO good VALUES (1, NULL, NULL, 'a;b)(');
        """
    )
    assert set(schema.tables) == {"good"} and set(schema.unread) == {"filled", "twice", "part", "shown"}
    assert parse_query("SELECT id, n FROM good", schema)
    for sql, why in {
        "SELECT * FROM good": "GEOMETRY",
        "SELECT v FROM good": "VECTOR(3)",
        "SELECT a FROM twice": "defines it twice",
        "SELECT id FROM filled": "not listed",
        "SELECT 1 FROM shown": "is a view",
        "SELECT 1 FROM nowhere": "does not define: nowhere",
    }.items():
        with pytest.raises(InvalidInput, match=re.escape(why)):
            parse_query(sql, schema)
    r = check(schema, "SELECT id FROM good", "SELECT id FROM good WHERE id IS NOT NULL")
    assert r.verdict is Verdict.PROVEN and r.caveats and all("good" in c for c in r.caveats), r.caveats


def test_only_what_concerns_the_queries_is_said() -> None:
    schema = "CREATE TABLE a (id INT, c CHAR(3)); CREATE TABLE b (id INT, c CHAR(3))"
    r = check(schema, "SELECT id FROM a", "SELECT id FROM a WHERE 1 = 1")
    assert sum("CHAR" in c for c in r.caveats) == 1 and any(c.startswith("a.c is read as VARCHAR.") for c in r.caveats)


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite", "duckdb", "snowflake", "bigquery"])
def test_damaged_scripts_are_read_or_refused_but_never_crash(dialect: str) -> None:
    r = random.Random(1)
    text = DUMPS["mysql" if dialect in ("mysql", "bigquery") else "postgres"]
    pieces = [
        "'",
        '"',
        "`",
        "(",
        ")",
        ";",
        ",",
        "$$",
        "/*",
        "*/",
        "--",
        "\\",
        "\n",
        " ",
        "CREATE TABLE t (",
        "\x00",
        "é",
    ]
    for _ in range(scaled(150)):
        start = r.randrange(len(text))
        damaged = list(text[start : start + r.choice([200, 2000, 8000])])
        for _ in range(r.choice([1, 3, 20])):
            at = r.randrange(len(damaged))
            damaged[at : at + r.choice([0, 1, 5])] = r.choice(pieces)
        try:
            Schema.from_ddl("".join(damaged), dialect)
        except InvalidInput:
            continue


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite"])
@pytest.mark.parametrize(
    "text",
    [
        "'" * 100_001, "\\'" * 60_000, "'\\" * 60_000, '"' * 100_001, "/*" * 60_000, "(" * 100_000, "$a$" * 40_000,
        "$" * 99_999,
        "CREATE TABLE t (" + "(" * 50_000, "CREATE TABLE t (a INT" + ", b INT" * 15_000, "CREATE " * 20_000,
        "CREATE TABLE t (a INT, CHECK (" + "a > 0 AND " * 9_000 + "a > 0))", "CREATE UNIQUE INDEX " + "x." * 50_000,
        "ALTER TABLE t " + "ADD COLUMN x INT, " * 9_000, "DROP TABLE " + "a, " * 50_000, "\\x\n" * 50_000,
        "CREATE TABLE " + "a." * 50_000 + "b (x INT)", "DELIMITER x\n" * 20_000, "COPY t FROM stdin;\n" * 9_000,
    ],
    ids=lambda t: repr(t[:18]),
)  # fmt: skip
def test_no_script_takes_forever(dialect: str, text: str) -> None:
    started = time.monotonic()
    with suppress(InvalidInput):
        Schema.from_ddl(text, dialect)
    assert time.monotonic() - started < 10


def test_an_invisible_column_is_not_in_the_star() -> None:
    """MySQL can add a key like this one by itself. Counted as part of ``*``, it would make every row distinct."""
    schema = Schema.from_ddl("CREATE TABLE t (k INT AUTO_INCREMENT PRIMARY KEY INVISIBLE, x INT)", "mysql")
    for sql in ("SELECT * FROM t", "SELECT u.* FROM t AS u", "SELECT x FROM t NATURAL JOIN t AS u"):
        with pytest.raises(InvalidInput, match=r"t\.k is INVISIBLE"):
            parse_query(sql, schema, "mysql")
    parse_query("SELECT k, COUNT(*) FROM t GROUP BY k", schema, "mysql")
