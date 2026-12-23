"""The foundations: NULL logic, text codes, calendars, DDL, and what the parser lets through."""

from __future__ import annotations

import datetime as dt
import itertools
import sqlite3
import time
import uuid

import pytest
import z3
from hypothesis import given
from hypothesis import strategies as st

from tupleproof import Verdict, check
from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.engines.duck import Bench
from tupleproof.engines.lite import lock
from tupleproof.errors import InvalidInput
from tupleproof.parse import parse_query
from tupleproof.schema import Column, Schema, Table
from tupleproof.symbolic.calendar import Calendar, day_number, from_day_number
from tupleproof.symbolic.strings import Strings
from tupleproof.symbolic.value import FALSE, TRUE, UNKNOWN, Truth
from tupleproof.types import T

# ------------------------------------------------------------------ NULL logic

THREE = {True: TRUE, False: FALSE, None: UNKNOWN}


def _name(t: Truth) -> bool | None:
    return True if t.t else False if t.f else None


@pytest.mark.parametrize(("a", "b"), list(itertools.product([True, False, None], repeat=2)))
def test_and_or_not_follow_sql(a: bool | None, b: bool | None) -> None:
    both = False if a is False or b is False else None if a is None or b is None else True
    either = True if a or b else None if a is None or b is None else False
    assert _name(THREE[a] & THREE[b]) is both
    assert _name(THREE[a] | THREE[b]) is either
    assert _name(~THREE[a]) is (None if a is None else not a)


# ------------------------------------------------------------------------ text

WORDS = st.text(alphabet="abcXYZ019 _-é", max_size=6)


@given(st.lists(WORDS, max_size=8), WORDS, WORDS)
def test_text_codes_keep_the_order_of_the_text(literals: list[str], a: str, b: str) -> None:
    strings = Strings([*literals, a, b])
    assert (strings.code(a) < strings.code(b)) == (a < b)
    assert (strings.code(a) == strings.code(b)) == (a == b)


@given(st.lists(WORDS, min_size=1, max_size=6), st.lists(st.integers(0, 6_500), max_size=6))
def test_decoded_text_keeps_the_order_of_the_codes(literals: list[str], codes: list[int]) -> None:
    strings = Strings(literals)
    shown = strings.decode(codes)
    in_order = [shown[c] for c in sorted(set(codes))]
    if all("!" not in s for s in in_order):  # padding is used only when nothing readable fits
        assert in_order == sorted(in_order) and len(set(in_order)) == len(in_order)


def test_mysql_text_ignores_case_but_remembers_the_spelling() -> None:
    strings = Strings(["Paid", "open"], ignore_case=True)
    assert strings.code("PAID") == strings.code("paid")
    assert strings.decode([strings.code("paid")]) == {strings.code("paid"): "Paid"}


# -------------------------------------------------------------------- calendar


@given(st.dates(dt.date(2023, 1, 1), dt.date(2026, 12, 31)), st.integers(-14, 14))
def test_calendar_agrees_with_python(day: dt.date, months: int) -> None:
    n = day_number(day)
    assert from_day_number(n) == day
    calendar = Calendar(2023, 2026)
    x = z3.Int("x")
    parts = (calendar.year(x), calendar.month(x), calendar.day_of_month(x), calendar.written(x))
    solver = z3.Solver()
    solver.add(x == n, *[f for f in calendar.facts if f is not True])
    assert solver.check() == z3.sat
    model = solver.model()
    got = tuple(model.eval(p, model_completion=True).as_long() for p in parts)
    assert got == (day.year, day.month, day.day, int(day.strftime("%Y%m%d")))
    moved = calendar.add_months(n, months)
    total = day.year * 12 + day.month - 1 + months
    assert from_day_number(moved).year * 12 + from_day_number(moved).month - 1 == total


# ------------------------------------------------------------------------- DDL


@pytest.mark.parametrize(
    ("dialect", "ddl", "said"),
    [
        ("postgres", "FOREIGN KEY (a, b) REFERENCES p (a, b) MATCH FULL)", "MATCH FULL on t is read as MATCH SIMPLE"),
        ("postgres", "UNIQUE NULLS NOT DISTINCT (a))", "NULLS NOT DISTINCT on t was left out"),
        ("postgres", "c CHAR(3))", "The spaces that CHAR adds are not modelled"),
        ("postgres", "c INT GENERATED ALWAYS AS (a + 1) STORED)", "t.c is a generated column"),
        ("postgres", "c INT); ALTER TABLE t ADD CHECK (c > 0) NOT VALID", "NOT VALID constraint on t was left out"),
        ("postgres", "c INT); CREATE UNIQUE INDEX i ON t (c) WHERE c > 0", "partial unique index on t was left out"),
        ("postgres", "c INT REFERENCES elsewhere (id))", "foreign key from t to elsewhere was left out"),
        ("mysql", "c INT REFERENCES p (a))", "Write FOREIGN KEY (c) REFERENCES p instead"),
        ("mysql", "FOREIGN KEY (a, b) REFERENCES p (a, b)) ENGINE=MyISAM", "MyISAM"),
    ],
)
def test_what_is_left_out_of_a_schema_is_said(dialect: str, ddl: str, said: str) -> None:
    before = "CREATE TABLE p (a INT, b INT, PRIMARY KEY (a, b)); CREATE TABLE t (a INT, b INT, "
    notes = Schema.from_ddl(before + ddl, dialect).notes_on({"t"})
    assert any(said in n for n in notes), notes


def test_written_ddl_reads_back_the_same(shop: Schema) -> None:
    assert Schema.from_ddl(shop.to_ddl()).tables == shop.tables


@pytest.mark.parametrize(
    ("ddl", "message"),
    [
        ("SELECT 1", "no CREATE TABLE"),
        ("CREATE TABLE t (a INT, a INT)", "defined twice"),
        ("CREATE TABLE t (a INT, PRIMARY KEY (b))", "unknown column, b"),
        ("CREATE TABLE t (a INT); DROP TABLE t", "the schema drops it again"),
        ("CREATE TABLE t AS SELECT 1 AS a", "its columns are not listed"),
        ("CREATE TABLE t (a INT", "a parenthesis is not closed"),
    ],
)
def test_bad_ddl_is_refused_with_a_reason(ddl: str, message: str) -> None:
    with pytest.raises(InvalidInput, match=message):
        Schema.from_ddl(ddl)


# ------------------------------------------------------------------- hostile SQL


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE customers",
        "DELETE FROM customers",
        "INSERT INTO customers VALUES (1, 'x', 'y')",
        "SELECT 1; DROP TABLE customers",
        "WITH gone AS (DELETE FROM customers RETURNING *) SELECT * FROM gone",
        "SELECT * INTO stolen FROM customers",
        "SELECT * FROM customers FOR UPDATE",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_sleep(1000)",
        "SELECT lo_import('/etc/passwd')",
        "SELECT * FROM dblink('host=evil', 'select 1') AS t (x int)",
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_text('/etc/passwd')",
        "SELECT * FROM '/etc/passwd'",
        "SELECT * FROM pg_catalog.pg_shadow",
        "SELECT * FROM information_schema.tables",
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT nextval('s')",
        "SELECT getenv('HOME')",
        "SELECT current_setting('data_directory')",
        "COPY customers TO '/tmp/out'",
        "COPY customers TO PROGRAM 'curl evil'",
        "ATTACH '/tmp/x.db'",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "INSTALL httpfs",
        "LOAD httpfs",
        "CALL pg_terminate_backend(1)",
        "EXPLAIN ANALYZE SELECT * FROM customers",
        "SELECT * FROM customers WHERE id = $1",
        "",
        "   ",
        "SELECT " + "(" * 400 + "1" + ")" * 400,
        "SELECT '" + "x" * 30_000 + "'",
    ],
    ids=lambda s: s[:40] or "empty",
)
@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "mysql"])
def test_anything_but_a_plain_query_is_refused(shop: Schema, sql: str, dialect: str) -> None:
    with pytest.raises(InvalidInput):
        parse_query(sql, shop, dialect)


@pytest.mark.parametrize(
    ("dialect", "sql", "name"),
    [
        ("postgres", "SELECT IFNULL(city, 'x') FROM customers", "IFNULL"),
        ("postgres", "SELECT id FROM orders WHERE YEAR (day) = 2024", "YEAR"),
        ("mysql", "SELECT STRING_AGG(city, ',') FROM customers", "STRING_AGG"),
        ("sqlite", "SELECT LEFT(city, 1) FROM customers", "LEFT"),
        ("duckdb", "SELECT FIND_IN_SET('a', city) FROM customers", "FIND_IN_SET"),
    ],
)
def test_a_function_of_another_database_is_refused(shop: Schema, dialect: str, sql: str, name: str) -> None:
    """The parser would translate it, and a query that does not even run would be proven."""
    with pytest.raises(InvalidInput, match=f"calls {name}, a function that"):
        parse_query(sql, shop, dialect)


@pytest.mark.parametrize(
    ("dialect", "sql"),
    [
        ("postgres", "WITH month(m) AS (SELECT id FROM orders), year (y) AS (SELECT m FROM month) SELECT y FROM year"),
        ("postgres", "SELECT 'YEAR(day)' AS note FROM orders -- not DATEDIFF(a, b)"),
        ("postgres", "SELECT CAST(day AS TIMESTAMP(3)) FROM orders"),
        ("mysql", "SELECT CONVERT(day, DATETIME(6)) FROM orders WHERE (id > 1) XOR (id > 2)"),
    ],
)
def test_what_only_looks_like_such_a_function(shop: Schema, dialect: str, sql: str) -> None:
    parse_query(sql, shop, dialect)


@pytest.mark.parametrize(
    "check",
    [
        "pg_sleep(2) IS NULL",
        "(SELECT COUNT(*) FROM t) < 5",
        "EXISTS (SELECT 1 FROM t)",
        "x IN (SELECT x FROM t)",
        "pg_read_file('/etc/passwd') IS NOT NULL",
        "getenv('HOME') = 'x'",
        "current_setting('data_directory') = 'x'",
        "SUM(x) > 0",
        "ROW_NUMBER() OVER () = 1",
        "nowhere > 1",
    ],
)
def test_a_check_constraint_is_held_to_the_same_rules_as_a_query(check: str) -> None:
    """It runs on the same databases. An independent review found that it was not being looked at.

    One that is not allowed is left out, so it is never run, and the report says so.
    """
    for ddl in (
        f"CREATE TABLE t (x INT, CHECK ({check}))",
        f"CREATE TABLE t (x INT CHECK ({check}))",
        f"CREATE TABLE t (x INT); ALTER TABLE t ADD CONSTRAINT c CHECK ({check})",
    ):
        try:
            schema = Schema.from_ddl(ddl)
        except InvalidInput:  # it names a column that does not exist
            continue
        assert not schema["t"].checks and any("CHECK on t was left out" in n for n in schema.notes_on({"t"}))


#: Each of these ends the name early if it is pasted between quotation marks as it is.
HOSTILE_NAMES = [
    'x" INT); CREATE TABLE stolen AS SELECT 42 AS a; CREATE TABLE "z" ("y',
    "x` INT); CREATE TABLE stolen (a INT); CREATE TABLE `z` (`y",
    'x"; SELECT 1; --',
    "x\\",
    "x\x00y",
    "x\ny",
    "x" * 64,
    "",
]


@pytest.mark.parametrize("name", HOSTILE_NAMES, ids=lambda n: repr(n[:12]))
def test_names_that_are_more_than_names_are_refused(name: str) -> None:
    quoted_ = name.replace('"', '""')
    with pytest.raises(InvalidInput):
        Schema.from_ddl(f'CREATE TABLE t (id INT, "{quoted_}" INT)')
    with pytest.raises(InvalidInput):
        Schema.from_ddl(f'CREATE TABLE "{quoted_}" (id INT)')


@pytest.mark.parametrize("name", [n for n in HOSTILE_NAMES if n and "\x00" not in n], ids=lambda n: repr(n[:12]))
def test_engines_escape_names_even_if_one_gets_through(name: str) -> None:
    """The first line of defence is refusing them. This is the second, tried without the first."""
    schema = Schema.of([Table("t", (Column("id", T.INT), Column(name, T.INT)))])
    q = parse_query("SELECT id FROM t", schema)
    bench = Bench(schema, [q])
    assert bench.run(Database({"t": [(1, 2)]}))[0].rows == ((1,),)
    tables = {r[0] for r in bench.c.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    assert tables == {"t"}


def test_postgres_escapes_names_even_if_one_gets_through(postgres_url: str) -> None:
    evil = 'x" INT); SELECT pg_sleep(5); CREATE TEMP TABLE "z" ("y'
    schema = Schema.of([Table("t", (Column("id", T.INT), Column(evil, T.INT)))])
    started = time.monotonic()
    _, results = replayers(postgres_url)[0](
        schema, Database({"t": [(1, 2)]}), [parse_query("SELECT id FROM t", schema)]
    )
    assert results[0].rows == ((1,),) and time.monotonic() - started < 3


def test_a_table_named_like_a_system_view_is_the_submitted_one(postgres_url: str) -> None:
    """PostgreSQL looks in its catalogue first, unless told otherwise."""
    schema = Schema.from_ddl("CREATE TABLE pg_settings (name TEXT, setting TEXT)")
    q = parse_query("SELECT setting FROM pg_catalog.pg_settings WHERE name = 'data_directory'", schema)
    _, results = replayers(postgres_url)[0](schema, Database({"pg_settings": [("data_directory", "mine")]}), [q])
    assert results[0].rows == (("mine",),)


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "duckdb"])
def test_text_cannot_end_its_own_literal(dialect: str, request: pytest.FixtureRequest) -> None:
    """Backslashes escape in MySQL and not in the others, so the same characters need different spelling."""
    schema = Schema.from_ddl("CREATE TABLE t (id INT, s TEXT)", dialect)
    backslash = "\\\\" if dialect == "mysql" else "\\"
    query = f"SELECT '{backslash}' AS a, ' OR 1 = 1 -- ' AS b, 'it''s' AS c, s FROM t"
    q = parse_query(query, schema, dialect)
    db = Database({"t": [(1, "\\' OR 1=1 --")]})
    engines = [lambda s, d, qs: ("duckdb", Bench(s, qs).run(d))]
    if dialect != "duckdb":
        engines.append(replayers(request.getfixturevalue(f"{dialect}_url"))[0])
    for engine in engines:
        assert engine(schema, db, [q])[1][0].rows == (("\\", " OR 1 = 1 -- ", "it's", "\\' OR 1=1 --"),)


def test_names_resolve_the_way_sql_scopes_them(shop: Schema) -> None:
    q = parse_query("WITH orders AS (SELECT * FROM orders WHERE amount > 1) SELECT * FROM orders", shop)
    assert q.tables == {"orders"} and q.columns == shop["orders"].names
    with pytest.raises(InvalidInput, match="does not define: nowhere"):
        parse_query("SELECT * FROM nowhere", shop)
    with pytest.raises(InvalidInput, match="does not fit the schema"):
        parse_query("SELECT wrong FROM orders", shop)


def test_an_output_inside_an_expression_in_order_by() -> None:
    """``ORDER BY total`` is the output, and ``ORDER BY total + 1`` looks for a column. PostgreSQL stops there."""
    schema = Schema.from_ddl("CREATE TABLE t (id INT, x INT)", "postgres")
    parse_query("SELECT x + 1 AS total FROM t ORDER BY total", schema, "postgres")
    with pytest.raises(InvalidInput, match="knows the output total only by itself"):
        parse_query("SELECT x + 1 AS total FROM t ORDER BY total + 1", schema, "postgres")
    parse_query("SELECT x + 1 AS total FROM t ORDER BY total + 1", schema, "mysql")
    parse_query("SELECT -x AS x FROM t ORDER BY x + 1", schema, "postgres")  # the column of the table


def test_sqlite_can_only_read() -> None:
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE t (x)")
    c.execute("INSERT INTO t VALUES (1)")
    c.commit()
    lock(c, seconds=0.5)
    assert c.execute("SELECT MAX(x) FROM t").fetchall() == [(1,)]
    for forbidden in ("ATTACH 'other.db' AS other", "INSERT INTO t VALUES (2)", "DROP TABLE t", "PRAGMA database_list"):
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(forbidden).fetchall()
    with pytest.raises(sqlite3.DataError):
        c.execute("SELECT LENGTH(ZEROBLOB(100000000))").fetchall()
    endless = "WITH RECURSIVE n (x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT COUNT(*) FROM n"
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        c.execute(endless).fetchall()


def test_a_difference_in_sqlite_is_shown_by_sqlite() -> None:
    schema = "CREATE TABLE t (id INTEGER PRIMARY KEY, price DECIMAL(8, 2), day DATE CHECK (day > '2020-01-01'))"
    report = check(schema, "SELECT price / 2 AS half FROM t", "SELECT price * 0.5 AS half FROM t", "sqlite")
    assert report.verdict is not Verdict.PROVEN  # 3.00 is stored as 3, and 3 / 2 is 1
    report = check(schema, "SELECT day FROM t WHERE day <= CURRENT_DATE", "SELECT day FROM t", "sqlite")
    assert report.counterexample is not None and report.counterexample.confirmed_on[0].startswith("SQLite 3.")


@pytest.mark.parametrize("spelled", ["{}", "{{{}}}", "{}-", None])
def test_a_uuid_can_be_written_in_many_ways(spelled: str | None) -> None:
    """PostgreSQL turns them all into one."""
    one = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")
    text = one.hex.upper() if spelled is None else spelled.format(one).strip("-")
    schema = Schema.from_ddl("CREATE TABLE t (id INT, u UUID)")
    query = parse_query(f"SELECT id FROM t WHERE u = '{text}'", schema, "postgres")
    assert query.literals == {str(one)}
