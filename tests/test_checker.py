"""What a report promises, checked against the thing it describes."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace

import duckdb
import pytest
from sqlglot import exp

from tupleproof import InvalidInput, Options, Report, Verdict, check
from tupleproof.data import Database
from tupleproof.dialects import DIALECTS
from tupleproof.engines import replayers
from tupleproof.engines.replay import Replayer
from tupleproof.engines.results import Result
from tupleproof.gallery import EXAMPLES
from tupleproof.parse import parse_query
from tupleproof.prover import Answer, Outcome, Prover
from tupleproof.schema import Schema
from tupleproof.symbolic.interpreter import HANDLERS
from tupleproof.thresholds import _smaller

from .conftest import SHOP

FAST = Options(max_rows=3, seconds=20)
NOT_IN = (
    "SELECT id FROM customers WHERE id NOT IN (SELECT customer_id FROM orders)",
    "SELECT id FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
)


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda e: e.id)
def test_gallery(example) -> None:  # type: ignore[no-untyped-def]
    report = check(example.schema, example.a, example.b, example.dialect, Options(seconds=30))
    assert report.verdict is (Verdict.PROVEN if example.same else Verdict.DIFFERENT), report.summary
    assert (report.explanation.trap if report.explanation else None) == example.trap
    if report.counterexample:
        _script_shows_the_difference(report)
        assert sum(len(t.rows) for t in report.counterexample.tables) <= 4


def _script_shows_the_difference(report: Report) -> None:
    """The SQL handed to the user has to work when pasted into a fresh database."""
    assert report.counterexample is not None
    setup, first, second = report.counterexample.script.replace("-- second query", "-- first query").split(
        "-- first query"
    )
    c = duckdb.connect()
    c.execute(setup)
    a, b = (c.execute(q.partition("\n")[2]).fetchall() for q in (first, second))
    if report.dialect == "duckdb":
        assert sorted(map(str, a)) != sorted(map(str, b))


def test_counterexamples_are_minimal() -> None:
    """Take any row away and the two queries agree again."""
    report = check(SHOP, *NOT_IN, options=FAST)
    assert report.counterexample is not None
    tables = {t.name: t for t in report.counterexample.tables}
    assert {name: len(t.rows) for name, t in tables.items()} == {"customers": 1, "orders": 1}
    for without in tables:
        c = duckdb.connect()
        c.execute("CREATE TABLE customers (id INT, name TEXT, region TEXT)")
        c.execute("CREATE TABLE orders (id INT, customer_id INT, amount INT, status TEXT, day DATE)")
        for name, table in tables.items():
            for row in table.rows if name != without else []:
                places = ", ".join("?" * len(row))
                c.execute(f"INSERT INTO {name} ({', '.join(table.columns)}) VALUES ({places})", list(row))
        a, b = (c.execute(q).fetchall() for q in NOT_IN)
        assert a == b


def test_every_fix_is_enough_and_nothing_in_it_is_spare() -> None:
    pairs = [
        NOT_IN,
        ("SELECT COUNT(*) FROM orders", "SELECT COUNT(amount) FROM orders"),
        (
            "SELECT o.id FROM orders o LEFT JOIN customers c ON c.id = o.customer_id",
            "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id",
        ),
        ("SELECT status FROM orders", "SELECT DISTINCT status FROM orders"),
    ]
    for a, b in pairs:
        report = check(SHOP, a, b, options=FAST)
        assert report.verdict is Verdict.DIFFERENT and report.fixes, (a, b)
        for fix in report.fixes:
            ddl = [x.ddl for x in fix.assumptions]
            assert check(SHOP + "\n".join(ddl), a, b, options=FAST).verdict is Verdict.PROVEN, ddl
            for left_out in range(len(ddl) if len(ddl) > 1 else 0):
                partial = SHOP + "\n".join(d for k, d in enumerate(ddl) if k != left_out)
                assert check(partial, a, b, options=FAST).verdict is Verdict.DIFFERENT, (ddl, left_out)


def test_a_proof_names_the_constraints_it_needs_and_no_others() -> None:
    totals = (
        "SELECT c.id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.id) AS n FROM customers c",
        "SELECT c.id, COUNT(o.id) AS n FROM customers c LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.id",
    )
    proof = check(SHOP, *totals, options=FAST).proof
    assert proof is not None and proof.relied_on_exact
    assert proof.relied_on == ["customers.id is never NULL", "orders.id is never NULL", "customers.id is unique"]
    # Take away one that it names, and the rewrite is no longer safe.
    without = SHOP.replace("id INT PRIMARY KEY,\n  name", "id INT NOT NULL,\n  name")
    assert check(without, *totals, options=FAST).verdict is Verdict.DIFFERENT


def test_a_needed_row_count_is_reached_or_reported() -> None:
    a = "SELECT customer_id FROM orders GROUP BY customer_id HAVING COUNT(*) > 5"
    b = "SELECT customer_id FROM orders GROUP BY customer_id HAVING COUNT(*) >= 5"
    report = check(SHOP, a, b, options=Options(max_rows=2, seconds=20))
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert max(len(t.rows) for t in report.counterexample.tables) == 5
    beyond = check(SHOP, a.replace("5", "50"), a.replace("> 5", ">= 51"), options=Options(max_rows=2, seconds=10))
    assert beyond.verdict is Verdict.PROVEN and beyond.proof is not None
    assert any("With 2 and 3 in place of 50 and 51" in line for line in beyond.proof.scope), beyond.proof.scope


def test_unsupported_sql_is_tested_and_never_called_proven() -> None:
    a = "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount) FROM orders"
    report = check(
        SHOP, a, a.replace("FROM orders", "FROM orders WHERE amount IS NOT NULL"), options=Options(seconds=4)
    )
    assert report.verdict is Verdict.TESTED and report.databases_tested > 100
    assert "not a proof" in report.summary and report.proof is None


def test_a_new_error_is_mentioned() -> None:
    schema = "CREATE TABLE t (id INT PRIMARY KEY, a INT NOT NULL, b INT NOT NULL)"
    a = "SELECT id FROM t WHERE a = 0"
    report = check(schema, a, "SELECT id FROM t WHERE a = 0 AND 0 / b = 0", options=FAST)
    assert any("can fail with a division by zero" in c for c in report.caveats), report.caveats
    assert report.proof is not None and any("division by zero anywhere" in s for s in report.proof.scope)


def test_a_guard_that_sql_does_not_promise_to_check_first_is_mentioned() -> None:
    schema = "CREATE TABLE t (id INT PRIMARY KEY, a INT NOT NULL, b INT NOT NULL)"
    a = "SELECT id FROM t WHERE b <> 0 AND a = 0"
    risky, safe = "a / b = 0", "CASE WHEN b <> 0 THEN a / b = 0 END"
    for test, warned in ((risky, True), (safe, False)):
        report = check(schema, a, f"SELECT id FROM t WHERE b <> 0 AND {test} AND a = 0", options=FAST)
        assert report.verdict is Verdict.PROVEN
        assert any("SQL does not promise" in c for c in report.caveats) is warned, report.caveats


def test_same_query_in_other_words_holds_at_any_size() -> None:
    report = check(
        SHOP,
        "SELECT o.id FROM orders o WHERE 1 < o.amount AND o.id = 3",
        "select id from orders x where (3 = x.id) and x.amount > 1",
    )
    assert report.proof is not None and report.proof.bound == 0
    assert report.proof.scope == ["Holds for tables of any size."]


def test_different_shapes_and_mistakes() -> None:
    report = check(SHOP, "SELECT id, name FROM customers", "SELECT id FROM customers")
    assert report.verdict is Verdict.DIFFERENT and report.explanation is not None
    assert report.explanation.trap == "column-count"
    with pytest.raises(InvalidInput, match="second query"):
        check(SHOP, "SELECT 1", "SELEC 1")
    with pytest.raises(InvalidInput, match="Unknown dialect"):
        check(SHOP, "SELECT 1", "SELECT 1", dialect="oracle")


class _Stub(Replayer):
    """A server that returns these two numbers, whatever it is asked."""

    dialect = "postgres"

    def __init__(self, first: int, second: int) -> None:
        self.answer = [Result(("id",), ((n,),)) for n in (first, second)]
        self.asked = 0

    def many(
        self, schema: Schema, databases: Sequence[Database], queries: object, until: float = math.inf
    ) -> tuple[str, list[list[Result]]]:
        self.asked += len(databases)
        return "Stub 1.0", [self.answer for _ in databases]


def test_a_difference_that_the_real_server_denies_is_not_reported() -> None:
    server = _Stub(1, 1)
    report = check(SHOP, *NOT_IN, options=Options(max_rows=2, seconds=5, replay_on=(server,)))
    assert server.asked > 0 and report.verdict is Verdict.TESTED, report.summary
    assert report.reason == "Stub 1.0 and the prover disagree about what one of the queries returns."


def test_a_proof_that_holds_in_one_direction_says_so() -> None:
    """MySQL takes ``id`` from any row of the group. The rewrite settles on one of them, and that is all it proves."""
    ddl = "CREATE TABLE orders (id INT PRIMARY KEY, buyer INT NOT NULL, amount INT NOT NULL)"
    loose = "SELECT buyer, id, MAX(amount) AS m FROM orders GROUP BY buyer"
    settled = (
        "SELECT buyer, id, amount AS m FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY buyer ORDER BY amount DESC, id) "
        "AS n FROM orders) AS q WHERE n = 1"
    )
    report = check(ddl, loose, settled, "mysql", FAST)
    assert report.verdict is Verdict.PROVEN and report.proof is not None
    assert "one of the answers that the original may give" in report.summary
    assert any("takes id from any row" in s for s in report.proof.scope)
    assert any("first query" in s and "ONLY_FULL_GROUP_BY" in s for s in report.caveats)
    assert check(ddl, settled, loose, "mysql", FAST).verdict is Verdict.DIFFERENT
    # The key of a table settles its other columns, so nothing is loose here.
    report = check(ddl, "SELECT id, buyer FROM orders GROUP BY id", "SELECT id, buyer FROM orders", "mysql", FAST)
    assert report.verdict is Verdict.PROVEN and "the same rows" in report.summary and not report.caveats


def test_an_empty_database_can_be_enough() -> None:
    report = check(SHOP, "SELECT COUNT(*) FROM orders", "SELECT SUM(1) FROM orders", options=FAST)
    assert report.summary == "Different: an empty database is enough to make the answers disagree."


def test_equal_queries_do_not_differ_for_want_of_a_server() -> None:
    """Without one, a translation for DuckDB decides, and it once cut off the decimal places of ``SUM(n = m) / 2``.

    The interpreter does not work out STDDEV, so it cannot object.
    """
    a = "SELECT ROUND(SUM(n = m) / COUNT(*) * 100, 2) AS x, STDDEV(n) AS s FROM t"
    b = "SELECT ROUND(100 * SUM(n = m) / COUNT(*), 2) AS x, STDDEV(n) AS s FROM t"
    report = check("CREATE TABLE t (id INT PRIMARY KEY, n INT, m INT)", a, b, "mysql", FAST)
    assert report.verdict is Verdict.PROVEN, report.summary


def test_a_server_is_only_asked_about_its_own_dialect() -> None:
    server = _Stub(1, 1)
    report = check(SHOP, *NOT_IN, dialect="duckdb", options=Options(max_rows=2, seconds=5, replay_on=(server,)))
    assert server.asked == 0 and report.verdict is Verdict.DIFFERENT


def test_the_engine_that_the_queries_were_written_for_has_the_last_word(mysql_url: str) -> None:
    """DuckDB runs a translation, and there \\w is one of a to z, a digit or _. To MySQL an é is one, too."""
    a, b = r"SELECT 'é' REGEXP '^\\w$' AS t FROM orders", "SELECT 0 AS t FROM orders"
    options = Options(max_rows=2, seconds=3, replay_on=replayers(mysql_url))
    report = check(SHOP, a, b, "mysql", options)
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert [name.split()[0] for name in report.counterexample.confirmed_on] == ["MySQL"]
    assert sum(len(t.rows) for t in report.counterexample.tables) == 1, "it was made as small as it can be"
    alone = check(SHOP, a, b, "mysql", FAST)
    assert alone.verdict is Verdict.TESTED and "black box" in alone.summary


@pytest.mark.parametrize("how", ["ORDER BY id DESC", "ORDER BY amount, id", "ORDER BY status, id", ""])
def test_the_order_of_joined_texts_counts(how: str) -> None:
    joined = "SELECT customer_id, STRING_AGG(status, ', ' {}) AS s FROM orders GROUP BY customer_id"
    report = check(SHOP, joined.format("ORDER BY id"), joined.format(how), options=FAST)
    assert report.verdict is Verdict.DIFFERENT, report.summary


def test_a_query_that_only_its_own_engine_can_run(postgres_url: str) -> None:
    padded, bare = (f"SELECT TO_CHAR(day, '{f}') AS d FROM orders" for f in ("Day", "FMDay"))
    options = Options(max_rows=2, seconds=3, replay_on=replayers(postgres_url))
    report = check(SHOP, padded, bare, options=options)
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert [name.split()[0] for name in report.counterexample.confirmed_on] == ["PostgreSQL"]
    assert any("DuckDB cannot run" in c for c in report.caveats)
    quarter = "SELECT TO_CHAR(day, 'Q') AS q FROM orders", "SELECT EXTRACT(QUARTER FROM day)::text AS q FROM orders"
    report = check(SHOP, *quarter, options=options)
    assert report.verdict is Verdict.TESTED and "test databases on PostgreSQL" in report.summary
    assert check(SHOP, *quarter, options=replace(options, replay_on=())).verdict is Verdict.UNKNOWN


def test_nothing_is_called_the_same_before_the_real_server_was_asked() -> None:
    pair = (
        "SELECT name FROM customers WHERE name <> ''",
        "SELECT REVERSE(REVERSE(name)) FROM customers WHERE name <> ''",
    )
    quick = replace(FAST, seconds=4)
    report = check(SHOP, *pair, options=quick)
    assert report.verdict is Verdict.TESTED, report.summary
    same, other = _Stub(1, 1), _Stub(1, 2)
    report = check(SHOP, *pair, options=replace(quick, replay_on=(same,)))
    assert report.verdict is Verdict.TESTED and "more on Stub 1.0" in report.summary, report.summary
    report = check(SHOP, *pair, options=replace(quick, replay_on=(other,)))
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert report.counterexample.confirmed_on == ["Stub 1.0"]


def test_the_digits_that_mysql_drops_do_not_cost_a_proof(mysql_url: str) -> None:
    a, b = (f"SELECT id, amount / 3 AS v FROM orders WHERE {test}" for test in ("amount > 0", "NOT amount <= 0"))
    report = check(SHOP, a, b, "mysql", Options(max_rows=2, seconds=8, replay_on=replayers(mysql_url)))
    assert report.verdict is Verdict.PROVEN, report.summary


@pytest.mark.parametrize(
    ("dialect", "sql", "why"),
    [
        ("postgres", "SELECT id FROM orders WHERE day > DATE '2024-01-01' - INTERVAL 1 DAY", "syntax error"),
        ("mysql", "SELECT id FROM orders WHERE id::int > 1", "error in your SQL syntax"),
        ("sqlite", "SELECT id FROM orders WHERE id::int > 1", "unrecognized token"),
    ],
)
def test_a_query_that_only_the_parser_accepts(dialect: str, sql: str, why: str, request: pytest.FixtureRequest) -> None:
    """It would be translated into one that runs, and proven, although the query as it was written never runs."""
    urls = [] if dialect == "sqlite" else [request.getfixturevalue(f"{dialect}_url")]
    with pytest.raises(InvalidInput, match=f"does not accept the second query as it is written: .*{why}"):
        check(SHOP, "SELECT id FROM orders", sql, dialect, replace(FAST, replay_on=replayers(*urls)))


def test_asking_about_the_query_as_written_runs_nothing(postgres_url: str, mysql_url: str) -> None:
    """This is the only text of a stranger that reaches a database unread."""
    schema = Schema.from_ddl("CREATE TABLE t (x INT)", "postgres")
    q = replace(parse_query("SELECT x FROM t", schema), text="SELECT x FROM t; DROP TABLE t")
    data = [Database({"t": [(1,)]})] * 2
    _, runs = replayers(postgres_url)[0].many(schema, data, [q, q])
    assert [(r.ok, r.complaint is not None) for run in runs for r in run] == [(True, True)] * 2 + [(True, False)] * 2
    q = replace(parse_query("SELECT x FROM t", schema, "mysql"), text="SELECT x FROM t; DROP TABLE t")
    _, runs = replayers(mysql_url)[0].many(schema, data, [q, q])
    assert [(r.ok, r.complaint is not None) for run in runs for r in run] == [(True, True)] * 2 + [(True, False)] * 2


def test_a_quoted_number_sorts_as_text_in_mysql() -> None:
    first = "SELECT id FROM orders ORDER BY COALESCE(amount, {}), id LIMIT 1"
    report = check(SHOP, first.format("'0'"), first.format("0"), "mysql", FAST)
    assert report.verdict is Verdict.DIFFERENT, report.summary
    assert check(SHOP, first.format("'0'"), first.format("0"), "postgres", FAST).verdict is Verdict.PROVEN


@pytest.mark.parametrize("collation", ["utf8mb4_bin", "utf8mb4_general_ci"])  # the older ones ignore blanks at the end
def test_a_query_with_a_collation_of_its_own_is_tested(collation: str, mysql_url: str) -> None:
    a, b = (
        f"SELECT id FROM orders WHERE status COLLATE {collation} = 'paid'",
        "SELECT id FROM orders WHERE status = 'paid'",
    )
    report = check(SHOP, a, b, "mysql", Options(max_rows=2, seconds=4, replay_on=replayers(mysql_url)))
    assert report.verdict is Verdict.DIFFERENT, report.summary
    assert check(SHOP, a, b, "mysql", FAST).verdict is Verdict.UNKNOWN


def test_a_date_that_mysql_turned_into_text_is_still_that_date(mysql_url: str) -> None:
    a = "SELECT id, NULLIF(day, '2024-07-01') AS d FROM orders"
    b = "SELECT id, CASE WHEN day = '2024-07-01' THEN NULL ELSE day END AS d FROM orders"
    options = Options(max_rows=2, seconds=8, replay_on=replayers(mysql_url))
    assert check(SHOP, a, b, "mysql", options).verdict is Verdict.PROVEN


def test_a_proof_is_withdrawn_when_a_real_engine_contradicts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model of SQL could be wrong. If an engine shows that it is, nothing is called proven."""
    monkeypatch.setitem(HANDLERS, exp.Abs, (lambda i, n, ctx: i.value(n.this, ctx), HANDLERS[exp.Abs][1]))
    report = check(SHOP, "SELECT ABS(amount) FROM orders", "SELECT amount FROM orders", options=FAST)
    assert report.verdict is Verdict.TESTED, report.summary
    assert report.reason is not None and "DuckDB" in report.reason and "disagree" in report.reason


def test_one_row_is_not_enough_for_a_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Prover.differ_at

    def slow(self: Prover, bound: int, *extra: object, **options: bool) -> Outcome:
        return Outcome(Answer.UNKNOWN) if bound > 1 else real(self, bound, *extra, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(Prover, "differ_at", slow)
    pair = ("SELECT id FROM orders WHERE amount > 1", "SELECT id FROM orders WHERE 1 < amount AND id IS NOT NULL")
    report = check(SHOP, *pair, options=FAST)
    assert report.verdict is Verdict.TESTED and "one row" in report.summary
    assert check(SHOP, *pair, options=Options(max_rows=1, seconds=5)).verdict is Verdict.PROVEN  # as asked


def test_text_that_only_a_check_mentions() -> None:
    ddl = "CREATE TABLE t (id INT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('view', 'like')))"
    report = check(ddl, "SELECT id FROM t", "SELECT id FROM t WHERE kind IN ('like', 'view')", options=FAST)
    assert report.verdict is Verdict.PROVEN and report.proof is not None
    assert any("CHECK" in a for a in report.proof.relied_on), report.proof.relied_on


def test_dividing_a_rounded_whole_number() -> None:
    a, b = "SELECT ROUND(amount) / 2 FROM orders", "SELECT amount / 2 FROM orders"
    assert check(SHOP, a, b, "postgres", FAST).verdict is Verdict.DIFFERENT  # ROUND makes it a double: 3.5 against 3
    assert check(SHOP, a, b, "mysql", FAST).verdict is Verdict.PROVEN


def test_mysql_rounds_an_average_by_where_it_is_cast(mysql_url: str) -> None:
    a = "SELECT CAST(AVG(amount) AS SIGNED) AS n FROM orders GROUP BY customer_id"
    b = "SELECT CAST(m AS SIGNED) AS n FROM (SELECT AVG(amount) AS m FROM orders GROUP BY customer_id) q"
    options = Options(max_rows=2, seconds=8, replay_on=replayers(mysql_url))
    report = check(SHOP, a, b, "mysql", options)
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert "MySQL" in report.counterexample.confirmed_on[0]


def test_a_join_that_repeats_rows_is_named_even_if_both_queries_join() -> None:
    schema = """
        CREATE TABLE orders (id INT PRIMARY KEY, amount INT NOT NULL);
        CREATE TABLE refunds (id INT PRIMARY KEY, order_id INT NOT NULL REFERENCES orders (id), amount INT NOT NULL);
    """
    a = """
        WITH refunded AS (SELECT order_id, SUM(amount) AS amount FROM refunds GROUP BY order_id)
        SELECT SUM(o.amount - COALESCE(r.amount, 0)) FROM orders o LEFT JOIN refunded r ON r.order_id = o.id
    """
    b = "SELECT SUM(o.amount - COALESCE(r.amount, 0)) FROM orders o LEFT JOIN refunds r ON r.order_id = o.id"
    report = check(schema, a, b, options=FAST)
    assert report.explanation is not None and report.explanation.trap == "join-fan-out"
    fix = report.fixes[0].assumptions[0]
    assert fix.sentence == "refunds.order_id is never repeated", "it is declared NOT NULL already"
    assert "NOT NULL" not in fix.ddl and "IS NULL" not in fix.probe and "not_null" not in fix.dbt


def test_intersect_matches_null_with_null() -> None:
    a = "SELECT customer_id FROM orders WHERE status = 'a' INTERSECT SELECT customer_id FROM orders WHERE status = 'b'"
    b = """
        SELECT DISTINCT x.customer_id FROM orders x WHERE x.status = 'a'
        AND EXISTS (SELECT 1 FROM orders y WHERE y.customer_id = x.customer_id AND y.status = 'b')
    """
    report = check(SHOP, a, b, options=FAST)
    assert report.explanation is not None and report.explanation.trap == "null-set-operation"
    same = b.replace("y.customer_id = x.customer_id", "y.customer_id IS NOT DISTINCT FROM x.customer_id")
    assert check(SHOP, a, same, options=FAST).verdict is Verdict.PROVEN


def test_mysql_drops_an_idle_group_by() -> None:
    a = "SELECT id FROM orders WHERE id IN (SELECT id FROM orders GROUP BY customer_id)"
    assert check(SHOP, a, "SELECT id FROM orders", "mysql", FAST).verdict is Verdict.PROVEN
    assert check(SHOP, a, "SELECT id FROM orders", "sqlite", FAST).verdict is Verdict.DIFFERENT


def test_mysql_adds_digits_to_dates() -> None:
    ddl = "CREATE TABLE logins (player INT, day DATE, PRIMARY KEY (player, day))"
    a = "SELECT x.player FROM logins x JOIN logins y ON y.player = x.player AND y.day = x.day + INTERVAL 1 DAY"
    b = "SELECT x.player FROM logins x JOIN logins y ON y.player = x.player AND y.day = x.day + 1"
    report = check(ddl, a, b, "mysql", FAST)
    assert report.explanation is not None and report.explanation.trap == "date-plus-number"
    assert check(ddl, a.replace("1 DAY", "'1' DAY"), b, "postgres", FAST).verdict is Verdict.PROVEN


def test_mysql_ignores_letter_case_and_postgres_does_not() -> None:
    a, b = "SELECT id FROM orders WHERE status = 'PAID'", "SELECT id FROM orders WHERE LOWER(status) = 'paid'"
    assert check(SHOP, a, b, "mysql", FAST).verdict is Verdict.PROVEN
    assert check(SHOP, a, b, "postgres", FAST).verdict is Verdict.DIFFERENT


def test_dialects_that_were_not_tested_say_so() -> None:
    report = check(SHOP, "SELECT id FROM orders", "SELECT id FROM orders WHERE id > 0 OR id <= 0", "snowflake", FAST)
    assert any("not tested against Snowflake" in c for c in report.caveats)


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_every_dialect_works_from_end_to_end(dialect: str) -> None:
    schema = SHOP.replace("INT PRIMARY", "INTEGER PRIMARY")  # in SQLite, only that spelling rules out NULL
    assert check(schema, *NOT_IN, dialect=dialect, options=FAST).verdict is Verdict.DIFFERENT
    a = """
        SELECT c.name, COUNT(*) AS n FROM customers c JOIN orders o ON o.customer_id = c.id
        WHERE NOT (o.amount <= 2) GROUP BY c.name
    """
    b = """
        SELECT c.name, COUNT(o.id) AS n FROM orders o, customers c
        WHERE o.amount > 2 AND o.customer_id = c.id GROUP BY c.name
    """
    assert check(schema, a, b, dialect=dialect, options=FAST).verdict is Verdict.PROVEN


def test_whether_both_sort_the_same_way_is_settled() -> None:
    schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT, x INT)"
    one, other = "SELECT id, x FROM t ORDER BY x, id", "SELECT id, x FROM t ORDER BY x, id, x + 1"
    same = check(schema, one, other, options=FAST)
    assert same.verdict is Verdict.PROVEN and not any("sort" in c for c in same.caveats), same.caveats
    turned = check(schema, "SELECT id FROM t ORDER BY id", "SELECT id FROM t ORDER BY id DESC", options=FAST)
    assert turned.verdict is Verdict.DIFFERENT and turned.counterexample and turned.counterexample.order_only


def test_a_window_can_need_two_columns_together_to_be_unique() -> None:
    first = "SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY g ORDER BY x{}) AS n FROM t) q WHERE n = 1"
    schema = "CREATE TABLE t (id INT PRIMARY KEY, g INT NOT NULL, x INT NOT NULL)"
    report = check(schema, first.format(", id"), first.format(""), options=Options(max_rows=2, seconds=10))
    assert report.verdict is Verdict.DIFFERENT
    assert "(g, x) in t never repeats" in [a.sentence for f in report.fixes for a in f.assumptions], report.fixes


COUNTED = """
    CREATE TABLE t (id INT PRIMARY KEY, g INT, y INT, x INT);
    CREATE TABLE u (id INT PRIMARY KEY, name TEXT);
    CREATE TABLE v (id INT PRIMARY KEY, u_id INT NOT NULL REFERENCES u (id), amount INT);
"""


@pytest.mark.parametrize(
    ("a", "b", "size"),
    [
        (
            "SELECT * FROM (SELECT * FROM t ORDER BY id LIMIT 100) q WHERE y = 1",
            "SELECT * FROM t WHERE y = 1 ORDER BY id LIMIT 100",
            101,
        ),
        ("SELECT g FROM t GROUP BY g HAVING COUNT(*) > 20", "SELECT g FROM t GROUP BY g HAVING COUNT(*) >= 20", 20),
        (
            "SELECT id, AVG(x) OVER (ORDER BY id ROWS BETWEEN 29 PRECEDING AND CURRENT ROW) AS v FROM t",
            "SELECT id, AVG(x) OVER (ORDER BY id ROWS BETWEEN 30 PRECEDING AND CURRENT ROW) AS v FROM t",
            31,
        ),
        (
            "SELECT id, LAG(x, 30) OVER (ORDER BY id) AS v FROM t",
            "SELECT id, LAG(x, 31) OVER (ORDER BY id) AS v FROM t",
            31,
        ),
        ("SELECT * FROM t ORDER BY id LIMIT 1000", "SELECT * FROM t ORDER BY id LIMIT 1001", 1001),
        (
            "SELECT u.id FROM u JOIN v ON v.u_id = u.id GROUP BY u.id HAVING COUNT(*) >= 50",
            "SELECT u.id FROM u JOIN v ON v.u_id = u.id GROUP BY u.id HAVING COUNT(DISTINCT v.amount) >= 50",
            51,
        ),
        (
            "SELECT u_id FROM v GROUP BY u_id HAVING SUM(CASE WHEN amount > 5 THEN 1 ELSE 0 END) > 25",
            "SELECT u_id FROM v GROUP BY u_id HAVING SUM(CASE WHEN amount > 5 THEN 1 ELSE 0 END) >= 25",
            25,
        ),
    ],
)
def test_a_number_that_small_tables_never_reach(a: str, b: str, size: int) -> None:
    """The proof for four rows would hold, and say nothing."""
    report = check(COUNTED, a, b, options=FAST)
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None, report.summary
    assert sum(len(t.rows) for t in report.counterexample.tables) <= 5
    assert all("in place of" in x for x in (report.summary, report.counterexample.script, report.counterexample.note))
    _script_shows_the_difference(report)
    told = next(c for c in report.caveats if "own numbers" in c)
    grown_to = int(told.split("a database of ")[1].split(" rows")[0].replace(",", ""))
    assert size <= grown_to <= size + 3, told


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "SELECT id FROM t ORDER BY id LIMIT 10 OFFSET 20",
            "SELECT id FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS n FROM t) q WHERE n BETWEEN 21 AND 30",
        ),
        (
            "SELECT g, COUNT(*) AS n FROM t GROUP BY g HAVING COUNT(*) > 100000",
            "SELECT * FROM (SELECT g, COUNT(*) AS n FROM t GROUP BY g) q WHERE n > 100000",
        ),
    ],
)
def test_a_proof_says_that_it_used_smaller_numbers(a: str, b: str) -> None:
    report = check(COUNTED, a, b, options=FAST)
    assert report.verdict is Verdict.PROVEN and report.proof is not None, report.summary
    assert any("in place of" in line for line in report.proof.scope), report.proof.scope


def test_a_number_that_cannot_be_reached_is_no_proof() -> None:
    a, b = (f"SELECT g FROM t GROUP BY g HAVING COUNT(*) {sign} 1000000" for sign in (">", ">="))
    report = check(COUNTED, a, b, options=FAST)
    assert report.verdict is Verdict.TESTED and "with 2 in place of 1,000,000" in report.summary, report.summary


@pytest.mark.parametrize(
    ("numbers", "small"),
    [
        ([100], [2]),
        ([100, 101], [2, 3]),
        ([10, 20, 21, 30], [2, 4, 5, 6]),  # LIMIT 10 OFFSET 20 still takes rows 21 to 30
        ([1, 100], [1, 2]),
        ([7, 365], [2, 4]),
        ([6, 7, 13, 14], [2, 3, 5, 6]),
        ([1, 2, 3, 10, 50], [1, 2, 3, 5, 7]),
    ],
)
def test_small_numbers_keep_their_order_and_their_neighbours(numbers: list[int], small: list[int]) -> None:
    assert _smaller(numbers) == dict(zip(numbers, small, strict=True))


@pytest.mark.parametrize(
    ("a", "b", "trap"),
    [
        ("SELECT id FROM orders WHERE amount > 100", "SELECT id FROM orders WHERE amount >= 100", "boundary"),
        ("SELECT id FROM orders WHERE status = 'paid'", "SELECT id FROM orders WHERE status = 'open'", "one-constant"),
    ],
)
def test_the_one_spot_where_two_queries_differ_is_named(a: str, b: str, trap: str) -> None:
    report = check(SHOP, a, b, options=FAST)
    assert report.explanation is not None and report.explanation.trap == trap, report.explanation
