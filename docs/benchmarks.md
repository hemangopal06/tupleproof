# Benchmarks

Three questions: how does it do on [pairs of queries that others collected](#public-query-pairs), what does it find in
[rewrites by language models](#rewrites-by-language-models), and does it understand
[the schemas that real projects have](#schemas-of-real-projects)?

## Public query pairs

The pairs come from the public [VeriEQL benchmark](https://github.com/VeriEQL/VeriEQL): 23,994 pairs that
LeetCode users wrote for the same problems, 397 rewrites made by the Apache Calcite optimiser, and 64 pairs from
research papers. Its licence (CC BY-NC-SA) does not allow the data to be copied here, so a script fetches it. The
[raw results](../bench/results) name each pair by its line in the benchmark's file. For a difference they hold the rows
that show it, not the queries.

Every table below is written by [`bench/summarize.py`](../bench/summarize.py) from the raw results.

<!-- results:start -->
|  | Pairs | Proven | Different | Tested only | No answer | Not valid SQL | Median time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| LeetCode | 2,000 | 1,151 | 744 | 19 | 4 | 82 | 1.16 s |
| Apache Calcite | 397 | 337 | 22 | 7 | 8 | 23 | 1.07 s |
| Research papers | 64 | 18 | 27 | 4 | 3 | 12 | 0.69 s |

LeetCode is a random sample of 2,000 of 21,955 pairs. A budget of 10 seconds per pair, 2 at a time on 2 CPU cores. All 793 differences in the data were reproduced on a real MySQL or PostgreSQL server.
<!-- results:end -->

- **Proven** means for every database with up to 5 rows per table, or as far as the solver got in the time, and never
  fewer than 2. The bounds reached are listed below.
- **Different** means reproduced on a real engine, on data that obeys the pair's constraints. Nothing is counted on the
  solver's word alone.
- **No answer** includes the pairs that Tupleproof refuses although the database takes them, such as those with `BIT_AND`.
- **Not valid SQL** are pairs that the database itself refuses as well ([`bench/valid.py`](../bench/valid.py) asks it). Most
  name tables or columns that do not exist. In LeetCode some lost their quotation marks when the benchmark was made, so a
  name such as `Employee's` cuts the query short.

Three of these pairs first came out as *tested*, because DuckDB and the prover disagreed about them. That led to a mistake
[in the translation to DuckDB](semantics.md#how-the-interpreter-is-checked). It was fixed, and the 86 pairs whose translation
changed were run again. Those three are proven now, and the other 83 results stayed as they were.

### How many rows does it take?

The proofs are bounded, so it matters how large a table has to be before a wrong rewrite shows itself. This counts the
rows in the largest table of each smallest example. For numbers such as `LIMIT 100`, which are
[replaced by small ones](architecture.md#numbers-that-small-tables-never-reach), it is the small example that counts.

<!-- rows:start -->
| Rows in the largest table | 0 | 1 | 2 | 3 | 4 | 5 | 6 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| LeetCode | 21 | 404 | 277 | 35 | 4 | 3 | 0 |
| Apache Calcite | 2 | 2 | 14 | 4 | 0 | 0 | 0 |
| Research papers | 0 | 12 | 6 | 5 | 2 | 0 | 2 |

And how far the proofs reached:

| Proven up to | any size | 2 rows | 3 rows | 4 rows | 5 rows | 6 rows |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| LeetCode | 107 | 65 | 111 | 62 | 790 | 16 |
| Apache Calcite | 16 | 0 | 5 | 8 | 308 | 0 |
| Research papers | 2 | 0 | 1 | 0 | 15 | 0 |
<!-- rows:end -->

This is evidence that small bounds catch most mistakes, not a guarantee. It says nothing about the pairs that were
proven up to a bound and would differ beyond it.

### Next to VeriEQL's own results

VeriEQL's authors publish what their tool said about the same pairs. The rows are this project's verdicts, the columns
theirs: *refuted* (they found a difference), *checked* (no difference up to the size they reached), *no result*.

<!-- verieql:start -->
| LeetCode | Refuted | Checked | No result |
| --- | ---: | ---: | ---: |
| Proven | 5 | 1,032 | 114 |
| Different | 293 | 319 | 132 |
| Tested | 0 | 6 | 13 |
| Unknown | 0 | 2 | 2 |
| Invalid | 0 | 1 | 81 |

| Apache Calcite | Refuted | Checked | No result |
| --- | ---: | ---: | ---: |
| Proven | 1 | 253 | 83 |
| Different | 3 | 3 | 16 |
| Tested | 0 | 2 | 5 |
| Unknown | 0 | 2 | 6 |
| Invalid | 0 | 1 | 22 |

| Research papers | Refuted | Checked | No result |
| --- | ---: | ---: | ---: |
| Proven | 1 | 17 | 0 |
| Different | 24 | 3 | 0 |
| Tested | 2 | 2 | 0 |
| Unknown | 0 | 3 | 0 |
| Invalid | 2 | 9 | 1 |
<!-- verieql:end -->

This is not a contest, and it would be unfair to read it as one:

- Their results are from an earlier run, on other hardware, with other time limits.
- *Different* here and *checked* there is no contradiction. Often the difference needs a larger table than they reached,
  or lies in how MySQL behaves rather than in standard SQL, such as ignoring letter case or adding numbers to dates.
- They set out to show that the method works on complex SQL, and it does. This project started from their paper.

#### Pairs where the two disagree

Seven pairs are proven here and refuted there. The published file has no counterexample for them, so there is nothing to
replay. [`bench/disputes.py`](../bench/disputes.py) settles the five from LeetCode without a solver: it builds every
database with up to three rows whose values come from a small set, runs both queries on all of them, and sends a sample to
MySQL.

<!-- disputes:start -->
| Pair (line in the file) | Databases tried | Differences | Also on MySQL | Differences there |
| --- | ---: | ---: | ---: | ---: |
| 20652 | 47,404 | 0 | 300 | 0 |
| 20897 | 47,404 | 0 | 300 | 0 |
| 20929 | 47,404 | 0 | 300 | 0 |
| 20974 | 47,404 | 0 | 300 | 0 |
| 21063 | 47,404 | 0 | 300 | 0 |
<!-- disputes:end -->

The other two can be settled by reading them. In the one from Calcite, `ANY_VALUE` may return any salary, and both queries
choose from the same ones. In the one from a paper, a `NATURAL JOIN` has made two columns equal, so `>=` between them says
the same as `=`.

### Read as the database reads them

A proof is about what the parser made of a query. If it groups `a = b < c` in another way than MySQL does, the proof is
about a different query. So [`bench/readings.py`](../bench/readings.py) gives every query to its own database twice: as it
was written, and as this project writes it after parsing, with parentheses around everything that stands inside something
else. `EXPLAIN` shows how the database understood each of them.

<!-- readings:start -->
It understood 24,023 of 24,037 pairs of texts the same way. The other 14 use `TO_DAYS`, `FIELD` or `DATE('...')`, which are spelled in another way on purpose. Left out are 59 texts that the database refuses and 821 that Tupleproof does.
<!-- readings:end -->

One answer from LeetCode is not among them, because it is refused now. It says `FULL JOIN product USING (product_id)`.
MySQL has no such join and does not complain. It takes `FULL` for a second name of the table before it, and runs an inner
join.

### Why the answers differ

The causes the explainer names, across all suites. "Other" means the queries simply ask for different things.

<!-- causes:start -->
| Cause | Pairs |
| --- | ---: |
| Not in null | 138 |
| Null comparison | 99 |
| Inner vs left join | 83 |
| Null handling | 78 |
| Count star vs column | 71 |
| Date plus number | 63 |
| Sum of nothing | 45 |
| Join fan out | 21 |
| Union vs union all | 14 |
| Left join where | 8 |
| Integer division | 8 |
| Missing distinct | 7 |
| Aggregate of nothing | 6 |
| One constant | 4 |
| Length in bytes | 2 |
| Lost tie breaker | 1 |
| Captured column | 1 |
| Boundary | 1 |
| Other | 143 |
<!-- causes:end -->

### Repeat it

It needs scratch servers for both databases. The LeetCode queries are written in capitals and their tables are not, so
MySQL has to ignore letter case in table names:

```bash
docker run --rm -d -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
docker run --rm -d -e MYSQL_ALLOW_EMPTY_PASSWORD=yes -p 3306:3306 mysql:8.0 --lower-case-table-names=1
```

Then, after `uv sync --all-extras` and in its environment (or with `uv run` in front of each `python`), with
`postgresql://postgres:postgres@localhost/postgres` and `mysql://root@localhost` for the dots:

```bash
bash bench/fetch.sh
python bench/run.py --suite literature --out bench/results/literature.jsonl --replay postgresql://...
python bench/run.py --suite calcite    --out bench/results/calcite.jsonl    --replay postgresql://...
python bench/run.py --suite leetcode   --out bench/results/leetcode.jsonl   --replay mysql://... --sample 2000
python bench/disputes.py bench/results/leetcode.jsonl --replay mysql://...
python bench/readings.py --postgres postgresql://... --mysql mysql://... --out bench/results/readings.json
python bench/summarize.py
```

`--sample` picks pairs at random with a fixed seed. Pairs are set aside before anything is checked when the benchmark
states a rule that `CREATE TABLE` cannot express, such as "seat numbers are consecutive": without the rule, a pair that
is meant to match can truly differ. The first line of each result file records the versions, the machine, and how many
pairs were set aside.

## Rewrites by language models

[`bench/llm/tasks.json`](../bench/llm/tasks.json) holds 40 everyday queries over a small shop schema, each with a goal
such as "replace NOT IN with something that uses an index". Two models rewrote all of them, twice with a
[casual request](../bench/llm/prompts/casual.txt) and twice with a [careful one](../bench/llm/prompts/careful.txt) that
adds a paragraph: return exactly the same rows, think about NULLs, duplicates, ties and empty tables. They were not told
that the answers would be checked. The models ran as sub-agents of Claude Code on 22 December 2026, under the names `haiku`
and `sonnet`, which stood for Claude Haiku 5.5 and Claude Sonnet 5.6 that day. The exact model ids were not recorded.

<!-- rewrites:start -->
| Rewrites that changed the results | Casual request | Careful request |
| --- | ---: | ---: |
| Claude Haiku 5.5 | 5 of 80, on 3 of 40 tasks (2 to 20%) | 0 of 80, on 0 of 40 tasks (0 to 9%) |
| Claude Sonnet 5.6 | 0 of 80, on 0 of 40 tasks (0 to 9%) | 0 of 80, on 0 of 40 tasks (0 to 9%) |

315 of the 320 rewrites were proven right. Those also ran on PostgreSQL with random data, 7,875 times in all, and never differed. Of the 5 wrong ones, 4 were reproduced there, and 1 returned a different number of columns. Sent back to the model with the counterexample, 4 were proven right at the second attempt.
<!-- rewrites:end -->

The percentages are exact 95% intervals for the share of *tasks* a model trips over. Two runs of the same task are not
independent, so counting rewrites instead would make the numbers look more certain than they are. Even no mistake in 40
tasks leaves room for a true share of 9%.

The last one was still wrong at the second attempt, and the checker caught that too. At the third the model built the
month out of text. The prover cannot follow that, so the verdict was *tested*: no difference found, and no proof.

What went wrong at first, all with the casual request to the smaller model:

- `NOT IN` became `NOT EXISTS`, which returns rows where `NOT IN` returns none because of a NULL in the list. Twice.
- `DATE_TRUNC('month', ...)` became the number of the month, and in the other run two columns, year and month.
- `INTERSECT` became a semi-join on `=`. `INTERSECT` matches NULL with NULL and `=` does not.

Today's models are good at this, and asking for identical results helps. A checker says which rewrites are the bad ones.
`NOT EXISTS` instead of `NOT IN` is common advice, and here it was wrong. This is a small sample of one kind of task, with
models from one company, so the rates say little about other work. Every prompt, answer and verdict is in
[`bench/llm`](../bench/llm). To judge the answers again:

```bash
python bench/llm/judge.py bench/llm/answers/*.json --replay postgresql://...
```

## Schemas of real projects

A proof takes the schema's word for what the data can be, so a schema that is misread makes a proof worthless. These are
the schema files of public projects, as they are in their repositories. Each was loaded into a real, empty database, and
[`bench/schemas.py`](../bench/schemas.py) compared what the database's own catalogue says with what the tool had read:
which columns there are and in which order, what each can hold, `NOT NULL`, primary and unique keys, foreign keys, and
how many `CHECK`s. (SQLite does not list `CHECK`s, and its columns hold anything.)

<!-- schemas:start -->
| Schema of | Database | Tables | Columns | Rules that agree | Left out | Not in the database |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| [GitLab](https://github.com/gitlabhq/gitlabhq/blob/d7b9a6176ab4e279465ba3ee09922cde2b74de47/db/structure.sql) | PostgreSQL | 1,472 | 14,867 | 31,019 | 461 | 0 |
| [OpenStreetMap](https://github.com/openstreetmap/openstreetmap-website/blob/0f3f838dc66e3a91899a37b4905b2311d0a55c94/db/structure.sql) | PostgreSQL | 56 | 381 | 858 | 0 | 0 |
| [MusicBrainz](https://github.com/metabrainz/musicbrainz-server/blob/4ce1fbd44e5c35a605a66fb9063833d5cff817b7/admin/sql/CreateTypes.sql) | PostgreSQL | 371 of 375 | 2,438 | 6,364 | 261 | 0 |
| [MediaWiki](https://github.com/wikimedia/mediawiki/blob/9d8a2c8d2ff54323bd44ee8475bbbd2b5c8430b6/sql/postgres/tables-generated.sql) | PostgreSQL | 66 | 400 | 871 | 0 | 0 |
| [MediaWiki](https://github.com/wikimedia/mediawiki/blob/9d8a2c8d2ff54323bd44ee8475bbbd2b5c8430b6/sql/mysql/tables-generated.sql) | MySQL | 66 | 400 | 590 | 0 | 0 |
| [MediaWiki](https://github.com/wikimedia/mediawiki/blob/9d8a2c8d2ff54323bd44ee8475bbbd2b5c8430b6/sql/sqlite/tables-generated.sql) | SQLite | 66 | 400 | 590 | 0 | 0 |
| [DolphinScheduler](https://github.com/apache/dolphinscheduler/blob/dc93c3296686dc9cdb0c78a73380eeb202864b4c/dolphinscheduler-dao/src/main/resources/sql/dolphinscheduler_postgresql.sql) | PostgreSQL | 66 | 632 | 1,028 | 0 | 0 |
| [DolphinScheduler](https://github.com/apache/dolphinscheduler/blob/dc93c3296686dc9cdb0c78a73380eeb202864b4c/dolphinscheduler-dao/src/main/resources/sql/dolphinscheduler_mysql.sql) | MySQL | 66 | 630 | 816 | 0 | 0 |
| [Roundcube](https://github.com/roundcube/roundcubemail/blob/0e94e9970215444ebb21269f1199ad9371e1ce2b/SQL/postgres.initial.sql) | PostgreSQL | 18 | 99 | 234 | 0 | 0 |
| [Roundcube](https://github.com/roundcube/roundcubemail/blob/0e94e9970215444ebb21269f1199ad9371e1ce2b/SQL/mysql.initial.sql) | MySQL | 18 | 100 | 227 | 0 | 0 |
| [Roundcube](https://github.com/roundcube/roundcubemail/blob/0e94e9970215444ebb21269f1199ad9371e1ce2b/SQL/sqlite.initial.sql) | SQLite | 18 | 99 | 240 | 0 | 0 |
| [Quartz](https://github.com/quartz-scheduler/quartz/blob/25e4884408db5b862a86e202f0a526abb0f696aa/quartz/src/main/resources/org/quartz/impl/jdbcjobstore/tables_postgres.sql) | PostgreSQL | 11 | 79 | 153 | 0 | 0 |
| [Quartz](https://github.com/quartz-scheduler/quartz/blob/25e4884408db5b862a86e202f0a526abb0f696aa/quartz/src/main/resources/org/quartz/impl/jdbcjobstore/tables_mysql_innodb.sql) | MySQL | 11 | 79 | 153 | 0 | 0 |
| [Pagila](https://github.com/devrimgunduz/pagila/blob/6ea53f812254c91a602f61c0ef62beca3fa676b1/pagila-schema.sql) | PostgreSQL | 69 | 461 | 1,031 | 110 | 0 |
| [Sakila](https://github.com/jOOQ/sakila/blob/e089a5b1ec9af0df7a9c6a5d47d49fa1736a4e84/mysql-sakila-db/mysql-sakila-schema.sql) | MySQL | 16 | 89 | 214 | 0 | 0 |
| [Sakila](https://github.com/jOOQ/sakila/blob/e089a5b1ec9af0df7a9c6a5d47d49fa1736a4e84/sqlite-sakila-db/sqlite-sakila-schema.sql) | SQLite | 16 | 89 | 214 | 0 | 0 |
| [Chinook](https://github.com/lerocha/chinook-database/blob/7f67772503d71ba90f19283c38e93923addb43fa/ChinookDatabase/DataSources/Chinook_PostgreSql.sql) | PostgreSQL | 11 | 64 | 127 | 0 | 0 |
| [Chinook](https://github.com/lerocha/chinook-database/blob/7f67772503d71ba90f19283c38e93923addb43fa/ChinookDatabase/DataSources/Chinook_MySql.sql) | MySQL | 11 | 64 | 127 | 0 | 0 |
| [Chinook](https://github.com/lerocha/chinook-database/blob/7f67772503d71ba90f19283c38e93923addb43fa/ChinookDatabase/DataSources/Chinook_Sqlite.sql) | SQLite | 11 | 64 | 127 | 0 | 0 |
| [Northwind](https://github.com/pthom/northwind_psql/blob/cd0ef28d66369fbe177778e604e4be0f153c9e5c/northwind.sql) | PostgreSQL | 14 | 92 | 162 | 0 | 0 |
| [Employees](https://github.com/datacharmer/test_db/blob/56a76a99ec409d70764319a97fa426f7ecaa1ffe/employees.sql) | MySQL | 6 | 24 | 66 | 0 | 0 |
| Together |  | 2,459 | 21,551 | 45,211 | 832 | 0 |

1,668 columns have a type that no proof can use, such as JSON or an array.
<!-- schemas:end -->

The last column is the one that matters. A rule that the tool believes in and the database does not have could carry a
false proof. A rule that was left out costs nothing but proofs: most of these are `CHECK`s that call a function, and keys
of partitions.

The first version could read one of these files. It expected a schema that somebody had typed for it, and real ones are
full of commands to `psql`, sequences, triggers, and types from extensions.

```bash
python bench/schemas.py --postgres postgresql://... --mysql mysql://... --out bench/results/schemas.json
```
