"""Reads the schemas of public projects, and asks the databases themselves whether they were read correctly.

    python bench/schemas.py --postgres postgresql://postgres@127.0.0.1:5432/postgres \\
                            --mysql mysql://root@127.0.0.1:3306 --out bench/results/schemas.json

Each schema file is fetched at a fixed commit and loaded into a new, empty database. The catalogue then lists what
every table is like: its columns in order, what each can hold, NOT NULL, keys, foreign keys and the number of CHECKs.
The same file goes through ``Schema.from_ddl``, and both lists are compared.

The two ways of being wrong are not alike. A rule that only we have is an error, because a proof could rest on it. A
rule that only the database has was left out: the proof has to cover more data than there can be, and still holds.

Needs ``psql`` and ``mysql``, and users who may create databases. The databases are dropped at the end.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pymysql

from tupleproof.schema import Column, Schema
from tupleproof.types import T

HERE = Path(__file__).parent

#: Name, repository, commit, and the files for each database.
SOURCES: list[tuple[str, str, str, dict[str, list[str]]]] = [
    ("GitLab", "gitlabhq/gitlabhq", "d7b9a6176ab4e279465ba3ee09922cde2b74de47", {"postgres": ["db/structure.sql"]}),
    (
        "OpenStreetMap",
        "openstreetmap/openstreetmap-website",
        "0f3f838dc66e3a91899a37b4905b2311d0a55c94",
        {"postgres": ["db/structure.sql"]},
    ),
    (
        "MusicBrainz",
        "metabrainz/musicbrainz-server",
        "4ce1fbd44e5c35a605a66fb9063833d5cff817b7",
        {
            "postgres": [
                f"admin/sql/Create{x}.sql"
                for x in ("Types", "Tables", "Functions", "PrimaryKeys", "FKConstraints", "Constraints", "Indexes")
            ]
        },
    ),
    (
        "MediaWiki",
        "wikimedia/mediawiki",
        "9d8a2c8d2ff54323bd44ee8475bbbd2b5c8430b6",
        {d: [f"sql/{d}/tables-generated.sql"] for d in ("postgres", "mysql", "sqlite")},
    ),
    (
        "DolphinScheduler",
        "apache/dolphinscheduler",
        "dc93c3296686dc9cdb0c78a73380eeb202864b4c",
        {
            d: [f"dolphinscheduler-dao/src/main/resources/sql/dolphinscheduler_{x}.sql"]
            for d, x in (("postgres", "postgresql"), ("mysql", "mysql"))
        },
    ),
    (
        "Roundcube",
        "roundcube/roundcubemail",
        "0e94e9970215444ebb21269f1199ad9371e1ce2b",
        {d: [f"SQL/{d}.initial.sql"] for d in ("postgres", "mysql", "sqlite")},
    ),
    (
        "Quartz",
        "quartz-scheduler/quartz",
        "25e4884408db5b862a86e202f0a526abb0f696aa",
        {
            d: [f"quartz/src/main/resources/org/quartz/impl/jdbcjobstore/tables_{x}.sql"]
            for d, x in (("postgres", "postgres"), ("mysql", "mysql_innodb"))
        },
    ),
    (
        "Pagila",
        "devrimgunduz/pagila",
        "6ea53f812254c91a602f61c0ef62beca3fa676b1",
        {"postgres": ["pagila-schema.sql"]},
    ),
    (
        "Sakila",
        "jOOQ/sakila",
        "e089a5b1ec9af0df7a9c6a5d47d49fa1736a4e84",
        {d: [f"{d}-sakila-db/{d}-sakila-schema.sql"] for d in ("mysql", "sqlite")},
    ),
    (
        "Chinook",
        "lerocha/chinook-database",
        "7f67772503d71ba90f19283c38e93923addb43fa",
        {
            d: [f"ChinookDatabase/DataSources/Chinook_{x}.sql"]
            for d, x in (("postgres", "PostgreSql"), ("mysql", "MySql"), ("sqlite", "Sqlite"))
        },
    ),
    ("Northwind", "pthom/northwind_psql", "cd0ef28d66369fbe177778e604e4be0f153c9e5c", {"postgres": ["northwind.sql"]}),
    ("Employees", "datacharmer/test_db", "56a76a99ec409d70764319a97fa426f7ecaa1ffe", {"mysql": ["employees.sql"]}),
]

Fact = tuple[Any, ...]


@dataclass
class Facts:
    """What a set of tables is like, by table name."""

    columns: dict[str, list[str]] = field(default_factory=dict)
    rules: set[Fact] = field(default_factory=set)
    #: Columns that cannot be used: ours because we refuse them, the database's because of a type nobody models.
    unusable: set[tuple[str, str]] = field(default_factory=set)


# ------------------------------------------------------------------------ ours


def ours(schema: Schema) -> Facts:
    out = Facts()
    for t in schema.tables.values():
        out.columns[t.name] = list(t.names)
        for c in t.columns:
            if c.refused:
                out.unusable.add((t.name, c.name))
            else:
                out.rules.add(("holds", t.name, c.name, _holds(c)))
            if not c.nullable:
                out.rules.add(("not null", t.name, c.name))
        out.rules |= {("key", t.name, frozenset(k)) for k in t.keys}
        for f in t.foreign_keys:
            pairs = frozenset(zip(f.columns, f.ref_columns, strict=True))
            out.rules.add(("foreign key", t.name, f.ref_table, pairs))
        checks = len(t.checks) - sum(bool(c.labels) for c in t.columns)  # an ENUM is one as well here
        out.rules |= {("check", t.name, n) for n in range(checks)}
    return out


def _integer(bits: int, unsigned: bool = False) -> str:
    """The range of BIGINT is the one thing about a type that is never used: overflow is not modelled."""
    if bits == 64 and not unsigned:
        return "integer"
    low, high = (0, 2**bits - 1) if unsigned else (-(2 ** (bits - 1)), 2 ** (bits - 1) - 1)
    return f"integer from {low} to {high}"


def _holds(c: Column) -> str:
    if c.labels:
        return f"one of {', '.join(c.labels)}"
    if c.uuid:
        return "uuid"
    if c.type is T.INT:
        return "integer" if c.limits is None else f"integer from {c.limits[0]} to {c.limits[1]}"
    if c.type is T.REAL:
        if c.declared == "DOUBLE PRECISION":
            return "floating point" + " from 0" * (c.limits is not None)
        number = f"decimal({c.digits}, {c.scale})" if c.digits else "decimal"
        return number + " from 0" * (c.limits is not None)
    if c.type is T.TEXT:
        return "text" if c.length is None else f"text up to {c.length}"
    if c.type in (T.TS, T.TIME):
        return f"{c.type.value} in steps of {c.tick} µs" + " in UTC" * c.zoned
    return c.type.value


# ------------------------------------------------------------------ PostgreSQL

PG_COLUMNS = """
SELECT table_name, column_name, is_nullable, data_type, character_maximum_length, numeric_precision, numeric_scale,
       datetime_precision, udt_schema, udt_name
FROM information_schema.columns JOIN information_schema.tables USING (table_schema, table_name)
WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name, ordinal_position"""
PG_KEYS = """
SELECT t.relname, array_agg(a.attname ORDER BY k.ord), count(*), i.indnkeyatts
FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_namespace n ON n.oid = t.relnamespace
CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(num, ord)
JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.num
WHERE n.nspname = %s AND i.indisunique AND i.indisvalid AND i.indpred IS NULL AND k.ord <= i.indnkeyatts
GROUP BY i.indexrelid, t.relname, i.indnkeyatts"""
PG_FOREIGN = """
SELECT t.relname, p.relname, array_agg(a.attname ORDER BY k.ord), array_agg(b.attname ORDER BY k.ord)
FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid JOIN pg_class p ON p.oid = c.confrelid
JOIN pg_namespace n ON n.oid = t.relnamespace AND n.oid = p.relnamespace
CROSS JOIN LATERAL unnest(c.conkey, c.confkey) WITH ORDINALITY AS k(x, y, ord)
JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.x
JOIN pg_attribute b ON b.attrelid = p.oid AND b.attnum = k.y
WHERE c.contype = 'f' AND c.convalidated AND n.nspname = %s GROUP BY c.oid, t.relname, p.relname"""
PG_CHECKS = """
SELECT t.relname, count(*) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE c.contype = 'c' AND c.convalidated AND n.nspname = %s GROUP BY t.relname"""
PG_INTEGERS = {"smallint": 16, "integer": 32, "bigint": 64}


def from_postgres(c: psycopg.Connection[Any], space: str) -> Facts:
    enums: dict[str, list[str]] = {}
    for name, label in c.execute(
        "SELECT typname, enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = enumtypid ORDER BY enumsortorder"
    ):
        enums.setdefault(name, []).append(label)

    def holds(kind: str, length: int | None, digits: int, scale: int, places: int, udt: str) -> str | None:
        if kind in PG_INTEGERS:
            return _integer(PG_INTEGERS[kind])
        if kind == "numeric":
            return "decimal" if digits is None else f"decimal({digits}, {scale})"
        if kind in ("text", "character varying", "character"):
            return "text" if length is None else f"text up to {length}"
        if kind.startswith(("timestamp", "time ")):
            steps = f"in steps of {10 ** (6 - places)} µs"
            if kind == "time with time zone":
                return None
            zone = " in UTC" * (kind == "timestamp with time zone")
            return f"{'timestamp' if kind.startswith('timestamp') else 'time'} {steps}{zone}"
        if kind == "USER-DEFINED" and udt in enums:
            return f"one of {', '.join(enums[udt])}"
        known = {"boolean", "date", "uuid"}
        return "floating point" if kind in ("real", "double precision") else kind if kind in known else None

    out = Facts()
    for table, column, null, kind, length, digits, scale, places, _, udt in c.execute(PG_COLUMNS, (space,)):
        _add(out, table, column, holds(kind, length, digits, scale, places, udt), null == "YES")
    for table, names, found, wanted in c.execute(PG_KEYS, (space,)):
        if found == wanted:  # otherwise part of it is an expression
            out.rules.add(("key", table.lower(), frozenset(x.lower() for x in names)))
    for table, parent, a, b in c.execute(PG_FOREIGN, (space,)):
        out.rules.add(("foreign key", table.lower(), parent.lower(), _pairs(a, b)))
    for table, n in c.execute(PG_CHECKS, (space,)):
        out.rules |= {("check", table.lower(), i) for i in range(n)}
    return out


def load_postgres(url: str, script: str) -> Iterable[Facts]:
    """One result for each schema in the script, since a name can occur in several of them."""
    name = "tupleproof_bench"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {name}")
        admin.execute(f"CREATE DATABASE {name}")
        there = urlsplit(url)._replace(path=f"/{name}").geturl()
        # A few types and functions belong to extensions or newer versions. Stand-ins keep their tables.
        script = re.sub(r"(?m)^\\.*$|^(BEGIN|COMMIT);\s*$|^(CREATE|DROP) DATABASE.*$", "", _without_rows(script))
        for a, b in ((" COLLATE musicbrainz", ""), ("uuidv7()", "gen_random_uuid()"), (" CUBE", " TEXT")):
            script = script.replace(a, b)
        subprocess.run(["psql", "-q", "-X", there], input=script, capture_output=True, text=True, check=False)
        with psycopg.connect(there, autocommit=True) as c:
            query = "SELECT DISTINCT table_schema FROM information_schema.tables WHERE table_type = 'BASE TABLE'"
            for (space,) in c.execute(query).fetchall():
                if space not in ("pg_catalog", "information_schema"):
                    yield from_postgres(c, space)
        admin.execute(f"DROP DATABASE {name}")


def _without_rows(script: str) -> str:
    return re.sub(r"(?ims)^COPY\s[^;]*\bFROM\s+stdin\b[^;]*;.*?^\\\.\s*?$", "", script)


# ----------------------------------------------------------------------- MySQL

MY_COLUMNS = """
SELECT table_name, column_name, is_nullable, data_type, character_maximum_length, numeric_precision, numeric_scale,
       datetime_precision, column_type, collation_name
FROM information_schema.columns JOIN information_schema.tables USING (table_schema, table_name)
WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name, ordinal_position"""
MY_KEYS = """
SELECT table_name, GROUP_CONCAT(column_name), COUNT(*) = COUNT(column_name) FROM information_schema.statistics
WHERE table_schema = %s AND non_unique = 0 GROUP BY table_name, index_name"""
MY_FOREIGN = """
SELECT table_name, referenced_table_name, GROUP_CONCAT(column_name ORDER BY ordinal_position),
       GROUP_CONCAT(referenced_column_name ORDER BY ordinal_position)
FROM information_schema.key_column_usage WHERE table_schema = %s AND referenced_table_name IS NOT NULL
GROUP BY table_name, constraint_name, referenced_table_name"""
MY_CHECKS = """
SELECT table_name, COUNT(*) FROM information_schema.table_constraints
WHERE table_schema = %s AND constraint_type = 'CHECK' AND enforced = 'YES' GROUP BY table_name"""
MY_INTEGERS = {"tinyint": 8, "smallint": 16, "mediumint": 24, "int": 32, "bigint": 64}


def load_mysql(url: str, script: str) -> Iterable[Facts]:
    at, name = urlsplit(url), "tupleproof_bench"
    c = pymysql.connect(
        host=at.hostname or "127.0.0.1", port=at.port or 3306, user=at.username or "root",
        password=at.password or "", autocommit=True, charset="utf8mb4",
    ).cursor()  # fmt: skip

    def rows(query: str) -> Iterable[tuple[Any, ...]]:
        c.execute(query, (name,))
        return c.fetchall()

    c.execute(f"DROP DATABASE IF EXISTS {name}")
    c.execute(f"CREATE DATABASE {name}")
    # The script must stay in this database and must not look for its data files.
    script = re.sub(r"(?im)^\s*(CREATE\s+(DATABASE|SCHEMA)|DROP\s+(DATABASE|SCHEMA)|USE)\b[^;]*;", "", script)
    script = re.sub(r"(?im)^\s*source .*$", "", script)
    login = ["-h", at.hostname or "127.0.0.1", "-P", str(at.port or 3306), "-u", at.username or "root"]
    login += [f"--password={at.password}"] if at.password else []
    command = ["mysql", *login, "--force", "--default-character-set=utf8mb4", name]
    subprocess.run(command, input=script, capture_output=True, text=True, check=False)
    out = Facts()
    for table, column, null, kind, length, digits, scale, places, full, collation in rows(MY_COLUMNS):
        what: str | None = None
        unsigned = "unsigned" in full
        if full == "tinyint(1)":
            what = "tinyint(1)"  # also what BOOLEAN turns into
        elif kind in MY_INTEGERS:
            what = _integer(MY_INTEGERS[kind], unsigned)
        elif kind == "enum":
            what = "one of " + ", ".join(x.replace("''", "'") for x in re.findall(r"'((?:[^']|'')*)'", full))
        elif kind in ("varchar", "char", "text", "tinytext", "mediumtext", "longtext"):
            what = f"text up to {length}" if kind in ("varchar", "char") else "text"
            what = what if collation and collation.endswith("_ci") else None
        elif kind == "decimal":
            what = f"decimal({digits}, {scale})" + " from 0" * unsigned
        elif kind in ("float", "double"):
            what = "floating point" + " from 0" * unsigned
        elif kind in ("datetime", "timestamp", "time"):
            what = f"{'time' if kind == 'time' else 'timestamp'} in steps of {10 ** (6 - places)} µs"
            what += " in UTC" * (kind == "timestamp")  # unlike DATETIME, it is one point in time
        elif kind in ("date", "year"):
            what = {"date": "date", "year": "integer from 0 to 2155"}[kind]
        _add(out, table, column, what, null == "YES")
    for table, names, whole in rows(MY_KEYS):
        if whole:
            out.rules.add(("key", table.lower(), frozenset(names.lower().split(","))))
    for table, parent, a, b in rows(MY_FOREIGN):
        out.rules.add(("foreign key", table.lower(), parent.lower(), _pairs(a.split(","), b.split(","))))
    for table, n in rows(MY_CHECKS):
        out.rules |= {("check", table.lower(), i) for i in range(n)}
    c.execute(f"DROP DATABASE {name}")
    yield out


# ---------------------------------------------------------------------- SQLite


def load_sqlite(_: str, script: str) -> Iterable[Facts]:
    """SQLite keeps no types to compare with. It stores anything anywhere."""
    c = sqlite3.connect(":memory:")
    c.executescript(script)
    out = Facts()
    query = "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    for table, text in c.execute(query).fetchall():
        info = c.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
        key = [name.lower() for _, name, *_, at, _ in sorted(info, key=lambda r: r[5]) if at]
        for _, column, kind, not_null, _, at, _ in info:
            row_id = len(key) == 1 and at and kind.upper() == "INTEGER"
            never = not_null or row_id or (at and "WITHOUT ROWID" in text.upper())
            _add(out, table, column, "not compared", not never)
        if key:
            out.rules.add(("key", table.lower(), frozenset(key)))
        for _, index, unique, _, partial in c.execute(f'PRAGMA index_list("{table}")').fetchall():
            names = [n for _, _, n in c.execute(f'PRAGMA index_info("{index}")')]
            if unique and not partial and None not in names:
                out.rules.add(("key", table.lower(), frozenset(n.lower() for n in names)))
        foreign: dict[int, tuple[str, list[str], list[str]]] = {}
        for i, _, parent, a, b, *_ in c.execute(f'PRAGMA foreign_key_list("{table}")'):
            at_ = foreign.setdefault(i, (parent.lower(), [], []))
            at_[1].append(a)
            at_[2].append(b or "")
        for parent, a, b in foreign.values():
            out.rules.add(("foreign key", table.lower(), parent, _pairs(a, b)))
    yield out


# ---------------------------------------------------------------------- compare


def _pairs(a: Iterable[str], b: Iterable[str]) -> frozenset[tuple[str, str]]:
    return frozenset((x.lower(), y.lower()) for x, y in zip(a, b, strict=True))


def _add(out: Facts, table: str, column: str, holds: str | None, nullable: bool) -> None:
    table, column = table.lower(), column.lower()
    out.columns.setdefault(table, []).append(column)
    if holds is None:
        out.unusable.add((table, column))
    else:
        out.rules.add(("holds", table, column, holds))
    if not nullable:
        out.rules.add(("not null", table, column))


def compare(mine: Facts, theirs: Facts, dialect: str) -> tuple[list[Fact], list[Fact], list[Fact]]:
    """The rules both have, those only we have, and those only the database has."""
    tables = mine.columns.keys() & theirs.columns.keys()
    skipped = mine.unusable | theirs.unusable

    def counted(r: Fact) -> bool:
        if r[0] in ("holds", "not null") and (r[1], r[2]) in skipped:
            return False
        if r[0] == "check" and dialect == "sqlite":  # it lists everything but these
            return False
        # A foreign key to a table that the server refused to create cannot be there.
        return r[1] in tables and not (r[0] == "foreign key" and r[2] not in theirs.columns)

    def same(r: Fact) -> Fact:
        if r[0] == "holds" and dialect == "sqlite":
            return (*r[:3], "not compared")
        if r[0] == "holds" and dialect == "mysql" and r[3] in ("integer from -128 to 127", "boolean"):
            return (*r[:3], "tinyint(1)")
        if r[0] == "foreign key" and dialect == "sqlite":  # it does not say which columns a bare REFERENCES means
            return (*r[:3], frozenset(a for a, _ in r[3]))
        return r

    a, b = ({same(r) for r in side.rules if counted(r)} for side in (mine, theirs))
    a |= {("columns", t, tuple(mine.columns[t])) for t in tables}
    b |= {("columns", t, tuple(theirs.columns[t])) for t in tables}
    return list(a & b), list(a - b), list(b - a)


def fetch(repository: str, commit: str, dialect: str, paths: list[str]) -> str:
    kept = HERE / "data" / "schemas" / f"{repository.replace('/', '-')}-{commit[:12]}-{dialect}.sql"
    if not kept.exists():
        parts = []
        for path in paths:
            with urllib.request.urlopen(f"https://raw.githubusercontent.com/{repository}/{commit}/{path}") as r:
                parts.append(r.read().decode("utf-8-sig", errors="replace"))
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text("\n".join(parts), encoding="utf-8")
    return kept.read_text(encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--postgres", help="URL of a server where the user may create databases")
    p.add_argument("--mysql", help="URL of a server where the user may create databases")
    p.add_argument("--out", type=Path)
    p.add_argument("--show", type=int, default=5, help="how many differences to print per file")
    args = p.parse_args()
    load: dict[str, Callable[[str, str], Iterable[Facts]]] = {
        "postgres": load_postgres, "mysql": load_mysql, "sqlite": load_sqlite,
    }  # fmt: skip
    urls = {"postgres": args.postgres, "mysql": args.mysql, "sqlite": "memory"}
    results: list[dict[str, Any]] = []
    for name, repository, commit, files in SOURCES:
        for dialect, paths in files.items():
            if not urls[dialect]:
                continue
            script = fetch(repository, commit, dialect, paths)
            schema = Schema.from_ddl(script, dialect)
            mine, count = ours(schema), Counter[str]()
            seen: set[str] = set()
            wrong: list[Fact] = []
            left_out: list[Fact] = []
            # Tables of the same name in several schemas: compare with the one that is most like ours.
            best: dict[str, tuple[list[Fact], list[Fact], list[Fact]]] = {}
            for theirs in load[dialect](urls[dialect], script):
                seen |= theirs.columns.keys()
                both, a, b = compare(mine, theirs, dialect)
                for t in theirs.columns.keys() & mine.columns.keys():
                    these = ([r for r in both if r[1] == t], [r for r in a if r[1] == t], [r for r in b if r[1] == t])
                    if t not in best or len(these[1]) + len(these[2]) < len(best[t][1]) + len(best[t][2]):
                        best[t] = these
            for both, a, b in best.values():
                count.update(r[0] for r in both)
                wrong += a
                left_out += b
            result = {
                "project": name, "dialect": dialect, "repository": repository, "commit": commit, "files": paths,
                "bytes": len(script.encode()), "tables": len(seen), "tables_read": len(best),
                "columns": sum(len(mine.columns[t]) for t in best),
                "columns_refused": sum((t in best) for t, _ in mine.unusable),
                "rules_right": dict(sorted(count.items())), "rules_wrong": len(wrong), "rules_left_out": len(left_out),
            }  # fmt: skip
            results.append(result)
            print(f"{name:17} {dialect:9} {len(best):5} of {len(seen):5} tables {result['columns']:6} columns", end=" ")
            print(f"{count.total():6} rules right, {len(wrong)} wrong, {len(left_out)} left out", flush=True)
            for t in sorted(seen - best.keys())[: args.show]:
                print("      not read:", schema.unread.get(t, t))
            for title, some in (("wrong", wrong), ("left out", left_out)):
                for r in sorted(some, key=str)[: args.show]:
                    print(f"      {title}:", *r)
    if args.out:
        args.out.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    total = Counter[str]()
    for one in results:
        total["rules right"] += sum(one["rules_right"].values())
        total.update({k: one[k] for k in ("tables", "tables_read", "columns", "columns_refused")})
        total.update({k: one[k] for k in ("rules_wrong", "rules_left_out")})
    print(len(results), "files", dict(total))


if __name__ == "__main__":
    main()
