"""The command line, the pull request reviewer, the agent tool and the browser build."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tupleproof import Options
from tupleproof.cli import app
from tupleproof.review import SKIP_MARK, Skipped, expand_dbt, review, reviews_to_markdown
from tupleproof.schema import Schema

from .conftest import SHOP

COUNT, COUNT_AMOUNT, COUNT_ID = (f"SELECT COUNT({x}) AS n FROM orders" for x in ("*", "amount", "id"))
runner = CliRunner()


@pytest.fixture
def ddl(tmp_path: Path) -> str:
    path = tmp_path / "schema.sql"
    path.write_text(SHOP)
    return str(path)


# ---------------------------------------------------------------- command line


def test_exit_codes(ddl: str) -> None:
    def code(*args: str) -> int:
        return runner.invoke(app, ["check", *args]).exit_code

    assert code(COUNT, COUNT_ID, "-s", ddl) == 0
    assert code(COUNT, COUNT_AMOUNT, "-s", ddl) == 1
    assert code(COUNT, "SELEC", "-s", ddl) == 2
    assert code(COUNT, COUNT_ID) == 2, "no schema"
    assert code("missing.sql", COUNT_ID, "-s", ddl) == 2
    median = "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount) FROM orders"
    assert code(median, median + " WHERE id = id", "-s", ddl, "-t", "2", "--strict") == 3


def test_output_formats(ddl: str, tmp_path: Path) -> None:
    (tmp_path / "a.sql").write_text(COUNT)
    args = ["check", str(tmp_path / "a.sql"), COUNT_AMOUNT, "-s", ddl]
    text = runner.invoke(app, args).stdout
    assert "Different: 1 row of data is enough" in text and "Safe if orders.amount is never NULL" in text
    report = json.loads(runner.invoke(app, [*args, "-f", "json"]).stdout)
    assert report["verdict"] == "different" and report["counterexample"]["confirmed_on"]
    markdown = runner.invoke(app, [*args, "-f", "markdown"]).stdout
    assert "| amount |" in markdown and "```sql" in markdown


def test_values_are_printed_as_they_are(ddl: str) -> None:
    """Square brackets mean styling to the terminal library, and most punctuation means something in Markdown."""
    value = "[/b][red]@octocat <img> ``` | *x*"
    args = ["check", f"SELECT id, '{value}' AS v FROM orders", "SELECT id, 'plain' AS v FROM orders", "-s", ddl]
    assert value in runner.invoke(app, args, env={"COLUMNS": "200"}).stdout
    markdown = runner.invoke(app, [*args, "-f", "markdown"]).stdout
    assert "```` " + value.replace("|", "\\|") + " ````" in markdown
    assert "````sql" in markdown and "| plain |" in markdown


def test_a_proof_can_be_exported(ddl: str) -> None:
    out = runner.invoke(app, ["proof", COUNT, COUNT_ID, "-s", ddl, "-r", "2"]).stdout
    assert "at most 2 rows per table" in out and "(check-sat)" in out


def test_reading_a_live_database_and_testing_the_assumption_on_it(postgres_url: str) -> None:
    import psycopg

    with psycopg.connect(postgres_url, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS tp_test CASCADE")
        c.execute("DROP TABLE IF EXISTS tp_live")
        c.execute("CREATE TABLE tp_live (id INT PRIMARY KEY, x NUMERIC(8, 2))")
        c.execute(
            "INSERT INTO tp_live SELECT n, CASE WHEN n % 10 = 0 THEN NULL ELSE n END FROM generate_series(1, 100) n"
        )
    try:
        shown = runner.invoke(app, ["schema", "--db", postgres_url]).stdout
        assert shown.startswith("CREATE TABLE tp_live") and "x numeric(8,2)" in shown
        text = runner.invoke(
            app, ["check", "SELECT COUNT(*) FROM tp_live", "SELECT COUNT(x) FROM tp_live", "--db", postgres_url]
        ).stdout
        assert "broken by 10 rows (100 rows checked)" in text
    finally:
        with psycopg.connect(postgres_url, autocommit=True) as c:
            c.execute("DROP TABLE tp_live")


# --------------------------------------------------------- pull request reviews


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "models").mkdir(parents=True)

    def git(*args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)

    def write(name: str, sql: str) -> None:
        (root / "models" / name).write_text(sql)

    git("init", "-b", "main")
    write("count.sql", "SELECT COUNT(*) AS n FROM {{ ref('orders') }}")
    write(
        "safe.sql", "{{ config(materialized='table') }}\nSELECT id FROM {{ source('shop', 'orders') }} WHERE amount > 1"
    )
    write("macro.sql", "SELECT {{ cents('amount') }} FROM {{ ref('orders') }}")
    write("moved.sql", "SELECT\n  id,\n  name,\n  region\nFROM {{ ref('customers') }}\nWHERE region = 'a'\n")
    write("meant.sql", "SELECT id FROM {{ ref('orders') }}")
    write("same.sql", "SELECT 1 AS x")
    git("add", "."), git("commit", "-m", "before")
    git("checkout", "-b", "change")
    write("count.sql", "SELECT COUNT(amount) AS n FROM {{ ref('orders') }}")
    write("safe.sql", "SELECT id FROM {{ source('shop', 'orders') }} WHERE NOT amount <= 1")
    write("macro.sql", "SELECT {{ cents('amount') }} AS c FROM {{ ref('orders') }}")
    git("mv", "models/moved.sql", "models/renamed.sql")
    write("renamed.sql", "SELECT\n  id,\n  name,\n  region\nFROM {{ ref('customers') }}\nWHERE 'a' = region\n")
    write("meant.sql", f"-- {SKIP_MARK}\nSELECT id FROM {{{{ ref('orders') }}}} WHERE amount > 0")
    write("new.sql", "SELECT 2 AS x")
    git("add", "."), git("commit", "-m", "after")
    return root


def test_reviewing_a_branch(repo: Path) -> None:
    files = {
        f.path: f for f in review(repo, "main", Schema.from_ddl(SHOP), "postgres", Options(max_rows=2, seconds=10))
    }
    assert set(files) == {f"models/{n}.sql" for n in ("count", "safe", "macro", "renamed", "meant")}
    assert files["models/count.sql"].failed
    assert not files["models/safe.sql"].failed and not files["models/renamed.sql"].failed
    assert "templating" in (files["models/macro.sql"].skipped or "")
    assert "marked" in (files["models/meant.sql"].skipped or "")
    comment = reviews_to_markdown(list(files.values()))
    assert (
        comment.startswith("<!-- tupleproof -->") and "1 of 3 rewritten queries can return different results" in comment
    )
    assert comment.index("models/count.sql") < comment.index("models/safe.sql"), "bad news comes first"


def test_the_base_cannot_smuggle_in_options(repo: Path) -> None:
    from tupleproof.errors import InvalidInput
    from tupleproof.review import changed_files

    with pytest.raises(InvalidInput, match="must be a branch"):
        changed_files(repo, "--output=/tmp/x", [])


def test_dbt_calls_become_table_names() -> None:
    assert (
        expand_dbt("{# note #}SELECT * FROM {{ ref('pkg', 'a') }} JOIN {{ source(\"s\", \"b\") }}")
        == "SELECT * FROM a JOIN b"
    )
    with pytest.raises(Skipped):
        expand_dbt("{% if x %} SELECT 1 {% endif %}")


# ------------------------------------------------------------------ agent tool


def test_an_agent_gets_something_it_can_act_on() -> None:
    from tupleproof.isolate import WorkerPool
    from tupleproof.mcp_server import build

    with WorkerPool(1) as pool:
        server = build(pool)

        def call(rewrite: str, **more: object) -> dict[str, object]:
            arguments = {"schema": SHOP, "original": COUNT, "rewrite": rewrite, "seconds": 5, **more}
            result = asyncio.run(server.call_tool("check_rewrite", arguments))
            return _structured(result)

        wrong = call(COUNT_AMOUNT)
        assert wrong["verdict"] == "different" and wrong["safe_if"] == [
            "orders.amount is never NULL (proven for up to 4 rows per table)"
        ]
        assert wrong["counterexample"]["tables"]["orders"][0]["amount"] is None  # type: ignore[index]
        right = call(COUNT_ID)
        assert right["verdict"] == "proven" and right["depends_on"] == ["orders.id is never NULL"]
        assert "could not be parsed" in str(call("SELECT FROM WHERE")["error"])
        assert "Unknown dialect" in str(call(COUNT_ID, dialect="oracle")["error"])


def _structured(result: object) -> dict[str, object]:
    found = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if found is None and isinstance(result, tuple):
        found = result[1]
    if found is None:
        content = getattr(result, "content", result)
        found = json.loads(content[0].text)  # type: ignore[index]
    return found.get("result", found) if isinstance(found, dict) else found  # type: ignore[return-value]


# --------------------------------------------------------------- browser build

_WITHOUT_SOLVER = """
import json, sys, types

class Missing:
    def __getattr__(self, name): return Missing()
    def __call__(self, *a, **k): raise AssertionError("the search reached for the solver")
    def __mul__(self, other): return self
    def __setitem__(self, k, v): pass

z3, z3core = types.ModuleType("z3"), types.ModuleType("z3.z3core")
z3.__getattr__ = z3core.__getattr__ = lambda name: Missing()
z3.main_ctx = lambda: types.SimpleNamespace(ref=lambda: None)  # read once, when the package loads
z3.z3core = z3core
sys.modules["z3"], sys.modules["z3.z3core"] = z3, z3core

from tupleproof.browser import run
from tupleproof.gallery import EXAMPLES
for e in [*(e for e in EXAMPLES if not e.same), *[e for e in EXAMPLES if e.same][:2]]:
    request = {"schema": e.schema, "a": e.a, "b": e.b, "dialect": e.dialect}
    r = json.loads(run(json.dumps(request), lambda _: None))["report"]
    assert r["verdict"] == ("tested" if e.same else "different"), (e.id, r["summary"])
    assert (r["explanation"] or {}).get("trap") == e.trap, e.id

# And for SQL of every other kind: any answer will do, as long as there is one.
from tests import widegen
for dialect in ("postgres", "mysql", "sqlite", "duckdb"):
    for n in range(5):
        g = widegen.WideGen(7000 + n, dialect)
        request = {"schema": widegen.ddl(dialect), "a": g.query(), "b": g.query(), "dialect": dialect}
        answer = json.loads(run(json.dumps(request), lambda _: None))
        assert answer.get("report", {}).get("verdict") != "proven", request
enum = "CREATE TYPE mood AS ENUM ('sad', 'ok'); CREATE TABLE t (id INT PRIMARY KEY, m mood)"
request = {"schema": enum, "a": "SELECT id FROM t WHERE m = 'ok'", "b": "SELECT id FROM t", "dialect": "postgres"}
assert json.loads(run(json.dumps(request), lambda _: None))["report"]["verdict"] == "different"
print("fine")
"""


def test_the_browser_build_never_needs_the_solver() -> None:
    """WebAssembly pages have no Z3. Differences must still be found, and nothing may be called proven."""
    done = subprocess.run(
        [sys.executable, "-c", _WITHOUT_SOLVER],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=Path(__file__).parent.parent,
    )
    assert done.stdout.strip() == "fine", done.stderr[-2000:]
