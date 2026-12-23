# Tupleproof

**Did that SQL rewrite change the answer?** Give Tupleproof the old query and the new one. It either proves
they return the same rows, or shows you the smallest table where they don't.

<!-- Once the demo is on GitHub Pages (see docs/deployment.md), delete this line and the one below the link.
**[Try it in your browser](https://hemangopal06.github.io/tupleproof/)**, with nothing to install. Proofs need the full version.
-->

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/check-dark.png">
  <img alt="Two SQL queries side by side, the two rows of data on which they disagree, and what each returns" src="docs/images/check-light.png">
</picture>

That change looks harmless. The average moved into a `WITH` clause and nothing else is different. On MySQL, a product
that showed 0 stars now shows 1.

## Why

People rewrite queries to make them faster, clearer, or portable, and increasingly ask a language model to do it. A
query that is subtly wrong still runs and still returns plausible rows. Tests help only if someone thought of the row
that breaks it. This looks for that row.

It is also what stands between language models and your queries: two researchers at Microsoft
[count it among the big obstacles](https://www.vldb.org/cidrdb/papers/2026/p33-narasayya.pdf) to using the rewrites that
a model suggests.

## What you get

| Verdict | Meaning |
|---|---|
| **Proven** | A solver covered *every* database with up to N rows per table, NULLs and ties included. The report says what N is and which of your constraints the proof needs. |
| **Different** | The smallest data that shows it, reproduced on a real database engine. The reason in plain words. The missing constraint that would make the rewrite safe, as DDL, a dbt test and a query to run on your own data. |
| **Tested** | No difference in the databases that were tried, and no proof. The report says how many they were, and what stood in the way. |

## Try it

```bash
git clone https://github.com/hemangopal06/tupleproof && cd tupleproof
docker compose up --build        # http://localhost:8000
```

**On Windows without Docker**, double-click `start.bat`. It needs [Node.js](https://nodejs.org) to build the page once
and fetches everything else itself.

**On the command line**, with [uv](https://docs.astral.sh/uv/) and no Docker. This is the example in the picture:

```console
$ uv sync --all-extras
$ cd examples/average
$ uv run tupleproof check before.sql after.sql --schema schema.sql --dialect mysql --replay mysql://root@localhost

Different: 2 rows of data are enough to make the answers disagree.

MySQL rounds an average differently once it has left its query
A CAST written directly around AVG rounds a half to the even number, so 2.5
becomes 2. The same average read from a subquery is an ordinary decimal, and
there 2.5 becomes 3. ROUND(AVG(...)) gives 3 in both places. On this data the
first query returns 0 and the second returns 1.

reviews
product   stars
───────────────
1         0
1         1

First query returns
product   stars
───────────────
1         0

Second query returns
product   stars
───────────────
1         1

1625 ms, 200 databases tested, confirmed on MySQL 8.0.46 and DuckDB 2.0.1
```

`--replay` is optional. Without a server of your own dialect, a difference is confirmed on DuckDB, which is built in, and
so is SQLite for SQLite's own queries. With one, that server has the last word. It also runs what DuckDB cannot, and it
finds differences that a translation to DuckDB hides.

`schema.sql` can be what `pg_dump --schema-only`, `mysqldump --no-data` or SQLite's `.schema` prints, and `--db` reads the
schema from a live PostgreSQL. [The schema files of 12 public projects](docs/benchmarks.md#schemas-of-real-projects),
such as GitLab's 1,472 tables, were compared with what the databases themselves make of them.

**On pull requests.** Every changed `.sql` file is checked against its old version, dbt models included, and the
result is posted as a comment.

```yaml
# .github/workflows/sql.yml
on: pull_request
permissions: { contents: read, pull-requests: write }
jobs:
  sql:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with: { fetch-depth: 0 }
      - uses: hemangopal06/tupleproof@main
        with: { schema: db/schema.sql, dialect: postgres }
```

**For AI agents.** `tupleproof mcp` is an MCP server with one tool, `check_rewrite`. An agent that rewrites SQL can
check its own work, and gets back a counterexample it can learn from instead of a yes or no.

**Over HTTP.** `POST /api/v1/checks`, then follow `/api/v1/checks/{id}/events`. Interactive docs are at `/api/docs`.

**From Python.**

```python
from tupleproof import check

report = check(schema, original, rewrite, dialect="postgres")
report.verdict  # proven, different, tested or unknown
report.counterexample  # the tables, both results, and a script that reproduces them
report.fixes  # the least that would have to be true for the rewrite to be safe
```

## How it works

```mermaid
flowchart LR
  A[Original] --> S
  B[Rewrite] --> S[Try hundreds of<br/>small databases]
  S -- nothing found --> P[Prove it for 1, 2, 3...<br/>rows per table]
  S -- difference --> R[Replay on a<br/>real engine]
  P -- difference --> R
  P -- none exists --> Y([Proven])
  R --> M[Shrink the data,<br/>name the cause,<br/>find the fix] --> N([Different])
```

A table becomes a list of rows that may or may not exist, holding values nobody has chosen yet. The interpreter
runs both queries on it once, which covers every database of that size at the same time, and hands the
[Z3](https://github.com/Z3Prover/z3) solver one question: is there any way these results can differ? If Z3 says
no, that is a proof. If it says yes, it says how, and a real database gets to confirm it.

Some details worth reading about in [docs/architecture.md](docs/architecture.md):

- **More than one right answer.** `ORDER BY price LIMIT 1` may return either of two tied rows. A rewrite is accepted
  when every answer it can give is one the original could give, the question compiler verification asks.
- **The missing constraint.** Each plausible rule gets a switch, and the solver reports which switches the proof used.
- **`LIMIT 100` on four rows.** A proof for small tables says nothing about such a number. So the question is asked again
  with 2 in place of 100, and a difference counts once it also shows for 100, on 101 rows.
- **One bad query does not take the service with it.** Each check runs in a process of its own, with a time and a memory
  limit, and is killed and replaced when it overruns.

## Can it be trusted?

The whole thing rests on one claim: that the interpreter means by a query what the database means by it. So that
claim is tested the hard way. With known values the interpreter is an ordinary SQL engine, and random queries run
through it and through DuckDB, SQLite, PostgreSQL and MySQL side by side. Any disagreement fails the build. That
found real mistakes in what the code took SQL to mean:

- In MySQL, `day + 1` does not mean tomorrow. 31 January 2024 becomes the number 20240132.
- In PostgreSQL, `ROUND(7) / 2` is 3.5, although `7 / 2` is 3.
- In SQLite, an `INT PRIMARY KEY` can be NULL. An `INTEGER PRIMARY KEY` cannot.

It was not enough. Seven times, the next idea for breaking the prover found pairs that it took for the same and that are
not:

| What was tried | One thing that it found |
|---|---|
| A review with no other aim | The solver was told that every date lies in certain years. That rules out a NULL date, and a proof about databases that cannot exist proves anything. |
| A second one, armed with the manuals | How many decimal places MySQL writes after `COALESCE`. |
| [Breaking the code](scripts/mutation_test.py) at random places, to see which changes no test notices | `LEFT(price, 5)` and `LEFT(price + 0.000, 5)` were the same to it, because 1.50 and 1.500 are. |
| [Every type next to every other](tests/mixtures.py), wherever two values can meet | `COALESCE(price, '0')` is text in MySQL, where 10 sorts before 9. Each part of it had been right by itself. |
| [Odd spellings](tests/readings.py), run on the databases exactly as they are written | MySQL has no `FULL JOIN`. It takes `FULL` for a second name of the table before it. |
| A reader who had never seen it, typing in queries | `AVG(x) * 100` can be 33.3333 in MySQL. Take the average in a `WITH` clause first, and it is 33.3300. |
| A second one, told where the first had got through | A stored average is not even equal to itself there. Put the averages in a `WITH` clause, and the only department of a company [can earn more than the company's average](src/tupleproof/quotients.py). |

Some of them had passed every check that the program makes on itself. All are fixed, or named in the report where they
apply, and those that can be run on a real database are tests now, by hand in
[`test_false_proofs.py`](tests/test_false_proofs.py) and with the data that shows them in
[`hard_pairs.json`](tests/hard_pairs.json).

The opposite mistake is possible too. Without a server of the queries' own dialect, a difference is shown on DuckDB, by a
translation. One of those cut the decimal places off `SUM(a = b) / COUNT(*)`, and another took a NULL in
`(x, y) > (1, 2)` for a value. Equal queries came out as *different*, with the advice to run them on MySQL to be sure.

This is what the next mistake has to get past:

- The tests pin the solver's unknowns to known databases, which it has to admit and answer correctly.
- [Every supported feature](tests/features.sql) is written out and run on the real engines. Whatever they return, the
  solver has to think it possible.
- Before any proof is reported, the model has to match a real engine on a sample of databases. If it doesn't, the
  report says *tested*, not *proven*.
- Random samples miss what hides behind `WHERE code = 'X-17'`. So the solver makes some of them itself: rows that get
  past every condition in the two queries.
- A real server of the queries' own dialect, if there is one, is asked whether it accepts them as they are written.

[docs/semantics.md](docs/semantics.md) has the full table of where databases disagree, what a proof covers, and
what is not modelled.

### Results on public query pairs

Run on the [VeriEQL benchmark](https://github.com/VeriEQL/VeriEQL): pairs of queries that LeetCode users wrote for
the same problem, rewrites made by the Apache Calcite optimiser, and pairs from research papers.

<!-- benchmark:start -->
|  | Pairs | Proven | Different | Tested only | No answer | Not valid SQL | Median time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| LeetCode | 2,000 | 1,151 | 744 | 19 | 4 | 82 | 1.16 s |
| Apache Calcite | 397 | 337 | 22 | 7 | 8 | 23 | 1.07 s |
| Research papers | 64 | 18 | 27 | 4 | 3 | 12 | 0.69 s |

LeetCode is a random sample of 2,000 of 21,955 pairs. A budget of 10 seconds per pair, 2 at a time on 2 CPU cores. All 793 differences in the data were reproduced on a real MySQL or PostgreSQL server.
<!-- benchmark:end -->

### Rewrites by language models

Two models rewrote [40 everyday queries](bench/llm/tasks.json), each with a goal such as "replace NOT IN with something
that uses an index". The careful request added a paragraph asking for exactly the same rows.

<!-- rewrites:start -->
| Rewrites that changed the results | Casual request | Careful request |
| --- | ---: | ---: |
| Claude Haiku 5.5 | 5 of 80, on 3 of 40 tasks (2 to 20%) | 0 of 80, on 0 of 40 tasks (0 to 9%) |
| Claude Sonnet 5.6 | 0 of 80, on 0 of 40 tasks (0 to 9%) | 0 of 80, on 0 of 40 tasks (0 to 9%) |

315 of the 320 rewrites were proven right. Those also ran on PostgreSQL with random data, 7,875 times in all, and never differed. Of the 5 wrong ones, 4 were reproduced there, and 1 returned a different number of columns. Sent back to the model with the counterexample, 4 were proven right at the second attempt.
<!-- rewrites:end -->

The models are good at this. The tool says which few are the bad ones, before they are merged.

Both tables are written by [`bench/summarize.py`](bench/summarize.py) from the raw results.
[docs/benchmarks.md](docs/benchmarks.md) has the details, a comparison with VeriEQL's own results, and how to repeat it all.

## Limits

- Proofs are bounded. A rewrite that only breaks with more rows than the bound will pass. Most don't: see
  [the table sizes that were needed](docs/benchmarks.md#how-many-rows-does-it-take).
- Snowflake, BigQuery and Redshift follow their documentation and were not tested against the real services. Reports
  for them say so.
- Overflow, NaN, the last digits of a quotient, floating-point noise, time zones and unusual collations are not modelled. A
  report names the ones that could matter for its pair. [The full list](docs/semantics.md#not-modelled)
- It compares results, not speed.

## Related work

The idea is not new, and the research deserves the credit.

- [VeriEQL](https://arxiv.org/abs/2403.03193) (2024) is the closest: bounded checking with a solver, constraints
  and counterexamples. Its benchmark is the one used here.
- [SQLSolver](https://par.nsf.gov/biblio/10548354) and [QED](https://par.nsf.gov/biblio/10575735) prove equivalence
  for tables of *any* size, on the SQL they support. If your query fits, that is a stronger answer than this one.
- [Cosette](https://github.com/uwdb/Cosette) and [SPES](https://arxiv.org/abs/2004.00481) came earlier.

What this adds is the way from an answer to something you can use at work: every difference replayed on a real
engine, shrunk, explained, and paired with the constraint that would fix it, in the places where rewrites happen.

## Development

```bash
uv sync --all-extras
uv run pytest                                      # everything that needs no server
cd web && npm ci && npm test                       # the page, without a browser
npm run build && npx playwright install chromium && npm run e2e  # and in one
```

Point `TUPLEPROOF_TEST_POSTGRES` and `TUPLEPROOF_TEST_MYSQL` at scratch servers to include them, as CI does.
`TUPLEPROOF_TEST_SCALE=10` gives the randomised tests ten times as many cases.

| | |
|---|---|
| [docs/architecture.md](docs/architecture.md) | How it is built, and why |
| [docs/semantics.md](docs/semantics.md) | What a proof means, and where databases disagree |
| [docs/benchmarks.md](docs/benchmarks.md) | Results and how to repeat them |
| [docs/deployment.md](docs/deployment.md) | Running it, settings, monitoring |
| [SECURITY.md](SECURITY.md) | What is defended against, and how |

MIT licence. This is an AI-assisted portfolio project. The benchmark uses real historical data and hypothetical jobs. No utility or customer deployment is implied. The checks against real databases are how its output was held to account.
