# What a proof means, and what it leaves out

## The claim

> The two queries return the same rows, the same number of times each, on every database that has up
> to N rows in each table and obeys the schema.

- **N is in the report.** It is 4 unless you ask for something else, and lower if time runs out. Only two queries that are
  the same but for their spelling are said to match at any size, and no solver is needed for that. One row is not called a
  proof when more was asked for, because most
  mistakes in SQL need two. When a query counts rows against a number (`HAVING COUNT(*) >= 6`, `LIMIT 100`,
  `ROWS 29 PRECEDING`), that size is tried as well. If the solver cannot get there, it has to prove the same with a small
  number in place of the large one, and the report says so. Otherwise nothing is called proven.
- **Your constraints count.** `NOT NULL`, `PRIMARY KEY`, `UNIQUE`, `FOREIGN KEY` and `CHECK` narrow the
  databases that have to be covered. The report lists the ones the proof needs.
- **So do your types**, as far as the database enforces them. `VARCHAR(3)` never holds 'abcd', `INT UNSIGNED` is never
  negative, `DECIMAL(6, 2)` has at most two decimal places, and a MySQL `DATETIME` has no fraction of a second. That is
  why `created <= '2024-01-31 23:59:59'` and `created < '2024-02-01'` are the same in MySQL and not in PostgreSQL. If a
  proof needs such a rule, the report says so.
- **Row order** is compared when both queries sort. If only one sorts, the report says so.
- **Ties** are covered in one direction: every answer the rewrite may give is one the original may give. The report says
  so instead of "the same rows". The same goes for a column that MySQL or SQLite takes from any row of a group. MySQL does
  that only with `ONLY_FULL_GROUP_BY` switched off, which is not its default. The report names the column, and replays run
  with it switched off.
- **Errors** are separate. Data on which a query stops with an error (division by zero, a subquery with two
  rows) is left out, and the report says so. If one query can fail where the other runs, or relies on `AND` to
  avoid it, that is reported as something to know, not as a difference. In MySQL, `x - y` stops the query when the result
  is below zero and one of the two is `UNSIGNED`, as `ROW_NUMBER()` and `RANK()` are too. The report does not mention this
  for `DECIMAL UNSIGNED`, or where MySQL picks between numbers with and without a sign, as in `COALESCE`. Nor does it
  mention that PostgreSQL stops at a label that an `ENUM` does not have.

## Not modelled

Whatever of this could matter for a pair is named in its report, under "What the proof covers".

- **Numbers.** Overflow, NaN, infinity, negative zero, and digits that get lost. Arithmetic is exact, so
  `0.1 + 0.2 = 0.3` is true here, and `AVG(x) * 3 = SUM(x)` for three rows.
- **Quotients in MySQL.** MySQL computes with nine or more digits of a quotient. When it stores one, it keeps four more
  decimal places than the numerator has, and it stores one more often than it seems: for a subquery, a window function,
  `DISTINCT`, `GROUP BY`, `UNION` and sorting. So a stored average is not equal to the same average computed in place, and
  1 / 30000 and 1 / 40000 are the same to `COUNT(DISTINCT …)`. A query whose answer can depend on lost digits is not called
  proven, unless the other query loses them in the same way ([`quotients.py`](../src/tupleproof/quotients.py)). A MySQL
  server, if there is one, then shows them. Two things are taken for granted. Nine digits are enough to compare a quotient
  with a number, so `1 / 3000000000 > 0` is true here and false in MySQL. And two queries that group the same tables by the
  same columns, in the same order, do so in the same way.
- **Text.** Two ways of comparing are known: by character code, and MySQL's default, which ignores case and accents. In
  the second, letters that count as two (ß equals ss) and invisible characters are left out. MySQL's other `_ci`
  collations agree with its default on plain ASCII without blanks at the end, so for them a proof covers only that. A
  column that compares in any other way cannot be used: `_bin`, `_cs`, or a language in which `I` is not a capital `i`.
  The spaces that `CHAR(5)` adds are not modelled, and neither is that Redshift ignores blanks at the end.
- **Dates.** Years 1 to 9999. When a query takes dates apart (`EXTRACT`, `DATE_TRUNC`, months), only the years it mentions,
  one more on each side, and the reach of its intervals. The report gives the years. `TIMESTAMPTZ` is read as UTC, where
  every day has 24 hours. `TIME` is a time of day, though MySQL's can be longer. Next to a time of day, a date is its
  midnight in MySQL, so `day < '2024-01-31 12:00:00'` includes 31 January. `TIMESTAMPDIFF` counts whole months: from
  29 February 2024 to 28 February 2025 no year has passed.
- **Loose types.** SQLite stores what it is given, whatever the column says. The proof takes whole numbers in `INTEGER`
  and dates written YYYY-MM-DD for granted. A 2 in a `BOOLEAN` column, which MySQL and SQLite would store, is left out.
- **Digits of `REAL` and `FLOAT`.** Casting to a number of single precision drops digits. That is a black box.
- **Promises.** BigQuery, Snowflake and Redshift do not enforce keys, and SQLite enforces foreign keys only after a
  `PRAGMA`. The proof takes your word for them. A constraint that PostgreSQL marks `NOT VALID` is ignored.
- **The order in which** `STRING_AGG` and `GROUP_CONCAT` join their texts, when the query does not give one or rows tie in
  the one it gives.
- **Concurrent writes.** A query sees one state of the data.

Sorting an `ENUM` or comparing it by size is refused. Databases use the order of its labels for that.

## What is read of a schema

Whatever `pg_dump --schema-only`, `mysqldump --no-data` or SQLite's `.schema` prints, or an `init.sql` that has grown for
years, with its `ALTER TABLE`s, triggers and rows. No parser knows all of that. What happens to a part that is not
understood depends on what it could mean:

- **It can only limit the data:** an exclusion constraint, a `CHECK` that calls a function, a unique index with a `WHERE`.
  It is left out. The proof then covers more data than there can be, and still holds.
- **It is a column,** of the type `JSONB` or `vector(3)`, say. A query that reads it is refused. Others are not.
- **It could change the table:** `INHERITS`, `PARTITION OF`, a column that is renamed later. The table cannot be used.

The report names what was left out of the tables it is about, and a refusal gives the reason.
[Real schema files](benchmarks.md#schemas-of-real-projects) were compared with what the databases themselves make of them.

## SQL that gets no verdict

- **What the database does not have.** The parser knows the SQL of thirty databases and accepts `DATEDIFF` in a PostgreSQL
  query. PostgreSQL does not, so nothing should be said about it. [Lists](../src/tupleproof/foreign.py) of the functions
  that each database lacks, made by asking it, catch that. If a server is attached, it also has to accept both queries
  exactly as they are written. Without one, a query with other SQL of a foreign dialect can still get a verdict.
- **What the database refuses, though it is clear what it means:** in MySQL a `LIMIT` in a subquery after `IN`, a subquery
  in `FROM` without a name, or `AS rank`; in PostgreSQL a `SELECT DISTINCT` that is sorted by a column it does not return.
  With a server attached there is no verdict. Without one, the report says that the database refuses the query as it is
  written ([`refused.py`](../src/tupleproof/refused.py)).
- **What can be read in two ways.** `a = b < c` compares `a = b` first in MySQL and `b < c` first in SQLite. Write the
  parentheses. The same goes for `/*! ... */`, which only MySQL runs, and for `*` over a table with an `INVISIBLE` column.

## SQL that can be tested but not proven

These run on DuckDB, so differences are still found. The report then says "tested", never "proven":
recursive `WITH`, `ARRAY_AGG`, `PERCENTILE_CONT`, window frames that are offset by a value (`RANGE BETWEEN 3 PRECEDING`),
`FETCH ... WITH TIES`, `AT TIME ZONE`, `COLLATE`, `LAG` without `ORDER BY` or with `IGNORE NULLS`, a text column compared
with numbers, and a few rarer forms. The message names what was not understood.

Text functions (`LENGTH`, `SUBSTRING`, `REPLACE`, ...), regular expressions, logarithms, `STDDEV`, `STRING_AGG` and casts to
text are black boxes: a rewrite that leaves them alone can be proven, one that relies on what they compute cannot. The
search still finds most of the differences there, because it tries [values that show what a function
does](architecture.md#what-the-search-tries). Even "equal inputs give equal outputs" needs care. 1.5 and 1.50 are equal and are written differently, so what goes into such a
function is the text, with as many decimal places as the dialect writes. Where that number is not certain, nothing is
proven. And MySQL counts 'Café' and 'cafe' as equal although their lengths in bytes differ.

## Where databases disagree

A checker that ignores dialects proves things about a language nobody runs. These rules are modelled.
The ones marked ● were found or corrected by running the interpreter next to the real engine. Every cell was
run on PostgreSQL 16, MySQL 8.0, DuckDB 2.0 and SQLite 3.

| Expression | PostgreSQL | MySQL | DuckDB | SQLite |
|---|---|---|---|---|
| `7 / 2` | 3 | 3.5 | 3.5 | 3 |
| `5 = 3 < 2` | error | true ● | error | false |
| `COALESCE(10, '0') < COALESCE(9, '0')` | false | true ● | false | false |
| `x = '1.5'` when `x` is the whole number 2 | error | false | true ● | false |
| `b = 'true'` when `b` is true | true | false ● | true | false ● |
| `ROUND(7) / 2` | 3.5 ● | 3.5 | 3.5 | 3.5 ● |
| `CAST(2.5 AS INTEGER)`, decimal | 3 | 3 | 3 | 2 ● |
| `CAST(2.5 AS INTEGER)`, floating-point | 2 ● | 2 ● | 2 ● | 2 ● |
| `CAST(AVG(x) AS ...)` when the average is 2.5 | 3 | 2 ● | 2 ● | 2 |
| the same average, cast after a subquery | 3 | 3 ● | 2 ● | 2 |
| `day + 1` on 31 January 2024 | 1 February | 20240132 ● | 1 February | refused |
| `'Paid' = 'paid'` | false | true ● | false | false |
| `'Café' = 'cafe'` | false | true ● | false | false |
| `'Paid' LIKE 'paid'` | false | true ● | false | true |
| `'PAID'` matches the pattern `^[a-z]+$` | no | yes ● | no | no such function |
| `LENGTH('é')` | 1 | 2 ● | 1 | 1 |
| `TIME(at) = '12:00'` at noon, `at::time` in PostgreSQL | true | false ● | true | false |
| `SUM(x) / 2` for a sum of 7, `x` an INT | 3 | 3.5 | 3.5 | 3 |
| the same, `x` a BIGINT | 3.5 ● | 3.5 | 3.5 | 3 |
| `STDDEV(x)` | of a sample | of the whole ● | of a sample | |
| `1 / 0` | error | NULL | infinity | NULL |
| `5 % 0` | error | NULL | error | NULL |
| `POWER(0, -1)` | error | error ● | infinity | infinity |
| `LN(0)` | error | NULL ● | minus infinity | NULL ● |
| `CAST('1.5' AS INTEGER)` | error | 1 ● | 2 | 1 ● |
| `CAST('hello' AS DATE)` | error | NULL ● | error | 0 |
| `CAST('2024-07-01' AS DATE)` | 1 July | 1 July | 1 July | 2024 ● |
| `day = '2024-07-01 00:00:00'` on that day | true | true | true | false ● |
| the seconds of `00:00:59.5` | 59.5 ● | 59 | 59 | |
| `(NULL, 1) = (2, 1)` | NULL | NULL | false ● | NULL |
| `'a' \|\| 'b'` | 'ab' | 0 | 'ab' | 'ab' |
| `CONCAT('a', NULL)` | 'a' | NULL | 'a' | 'a' ● |
| `CONCAT('', TRUE)` | 't' ● | '1' | 'true' | '1' |
| `SUBSTRING('abc', 0, 2)` | 'a' | '' ● | 'a' | 'a' |
| `SUBSTRING('abc', -1)` | 'abc' | 'c' | 'c' | 'c' |
| `GREATEST(1, NULL)` | 1 | NULL | 1 | no such function. `MAX(1, NULL)` is NULL |
| `NULL` in `ORDER BY x` | last | first | last | first |
| `SELECT g, x ... GROUP BY g` | error | any row's `x` | error | any row's `x` |
| `SELECT g, id, MAX(x) ... GROUP BY g` | error | any row's `id` | error | the `id` of the row with the largest `x` ● |
| `x IN (SELECT x ... GROUP BY g)` | error | `GROUP BY` ignored, every `x` counts ● | error | one `x` per group |
| `(SELECT x FROM t)` as a value, with two rows | error | error | error | the first row ● |
| `FROM a FULL JOIN b USING (id)` | a full join | an inner join ● | a full join | a full join |
| `FROM a, b RIGHT JOIN c ON ...` | `b` meets `c` first ● | `b` meets `c` first ● | `b` meets `c` first ● | left to right |
| `id INT PRIMARY KEY` holds NULL | never | never | never | yes, unless it says `INTEGER` ● |

Three of these are worth a closer look, because they turn a tidy refactoring into a different answer:

- **MySQL rounds an average by where the cast is written.** `CAST(AVG(stars) AS SIGNED)` gives 2 for an
  average of 2.5. Move the average into a subquery and cast it there, and it gives 3. Seen on MySQL 8.0.46.
- **In MySQL, a quoted number turns its neighbours into text.** `COALESCE(price, '0')` is text, so 10 sorts before 9, and
  the `MAX` of 9 and 10 is 9. The same goes for `CASE`, `IF` and `GREATEST`. PostgreSQL reads the quoted value as a number.
- **SQLite decides per value.** A `DECIMAL` column stores 3.00 as the whole number 3, and then `price / 2`
  is 1. The answer depends on the row, so dividing such a column is not proven, and the report says why.

One disagreement was a mistake of MySQL's own, still there in 8.0.46. `(1, NULL) NOT IN ((-1, 'paid'), (10, NULL))` is
true, and MySQL agrees when it stands in the `SELECT` list. In the `WHERE` after a `LEFT JOIN` that supplies the NULL, the
row is lost, because the optimizer turns the join into an inner one:

```sql
CREATE TABLE emp (id INT PRIMARY KEY, dept INT);
CREATE TABLE dep (id INT, name VARCHAR(20));
INSERT INTO emp VALUES (1, 1);

SELECT e.id, (e.id, d.name) NOT IN ((-1, 'paid'), (10, NULL)) AS kept          -- 1, 1
FROM emp e LEFT JOIN dep d ON d.id = e.dept;

SELECT e.id FROM emp e LEFT JOIN dep d ON d.id = e.dept                        -- no rows
WHERE (e.id, d.name) NOT IN ((-1, 'paid'), (10, NULL));
```

`IN` [once had the same problem](https://bugs.mysql.com/bug.php?id=51598). For such a pair the report says that MySQL and
the prover disagree, and nothing is called proven.

Snowflake, BigQuery and Redshift follow their documentation. They could not be tested against the real
thing, and every report for them says so.

## How the interpreter is checked

1. **Against real engines.** Random queries run on the same small databases in the interpreter and in
   DuckDB, SQLite, PostgreSQL and MySQL. Any disagreement fails the build. One generator writes what people
   write. Another, [`tests/widegen.py`](../tests/widegen.py), is a grammar of nearly everything that is supported,
   nested at random. `tests/test_semantics.py`. Random queries are poor at the rarer features, so those are written out in
   [`tests/features.sql`](../tests/features.sql). There the translation to DuckDB is compared as well, because the search
   runs on it.
2. **In combination.** Two features can each be right and wrong together. So every type meets every other in every place
   where two values can: comparisons, arithmetic, `CASE`, `COALESCE`, `IN`, `UNION`, and sorting by the result. Every
   function and every cast is tried on every type as well. That is 370,304 expressions on the four databases
   ([`tests/mixtures.py`](../tests/mixtures.py)). A build runs a sample, and `TUPLEPROOF_TEST_SCALE=100` runs all of them.
3. **As it is written.** A proof is about what the parser made of a text. So operators, joins and set operations in a row
   without parentheses, comments and odd literals are run on the databases exactly as they stand, and have to give what
   the interpreter gives ([`tests/readings.py`](../tests/readings.py)). For queries that other people wrote,
   [the databases were asked how they understand them](benchmarks.md#read-as-the-database-reads-them).
4. **As the solver sees it.** A proof uses the interpreter on unknown values, plus facts about dates, text and types that
   only the solver needs. One fact too many rules out databases without a word. So the unknowns are pinned to known
   databases, which the solver's assumptions have to allow and answer correctly, and what the real engines return has to
   be possible even where a function is a black box. `tests/test_encoding.py`. What it believes
   about a column's type is compared value by value with what the engines accept (`tests/test_types.py`), and what it
   reads in a dump with the catalogue of the database that loads it (`tests/test_ddl.py`).
5. **Against its own past.** Every way of getting a false proof that has been found is a test.
   `tests/test_false_proofs.py`, and [`tests/hard_pairs.json`](../tests/hard_pairs.json): pairs that turn on a detail of
   some database, each with the data that shows it and what the real engine returned.
6. **Against brute force.** For random pairs that involve ties, every database with up to two rows and
   every way of breaking the ties is tried, and the result has to match the prover's.
   `tests/test_refinement.py`
7. **Against a second solver.** The exact question given to Z3 also goes to cvc5. `tests/test_proofs.py`.
   To do this for any pair: `tupleproof proof before.sql after.sql --schema schema.sql | cvc5`
8. **Against mistakes made on purpose.** [`scripts/mutation_test.py`](../scripts/mutation_test.py) breaks the code at random
   places and lists the changes that no test notices. Those that change a result have a test now. The features written out
   for that purpose turned up false proofs as well. Repairing one of them made another, which the random queries found. One
   more came up while adding `REGEXP_REPLACE`: MySQL counts 'Café' and 'cafe' as equal, and `[a-z]` matches only one of
   them.
9. **At run time.** A difference is reported only if a real engine reproduces it. Before a proof is reported, the
   model has to give a real engine's answers on up to 24 databases that the proof covers, and the solver has to
   admit a sample of them, together with those answers. Random data never gets behind `WHERE price - 500 = 23456`, so the
   solver makes rows that do, one for every condition in the two queries. If any of this fails, no proof is claimed.

Without a server of the queries' own dialect, that real engine is DuckDB, and it runs a translation. The model has to agree
with the difference, too. Where a query uses something that the model cannot follow, nothing stands between a mistake in
the translation and a wrong *different*, so the report says that the difference was seen on DuckDB only and how to check
it. One such mistake was found by looking at the three pairs out of 2,000 in the benchmark on which DuckDB and the prover
disagreed: `SUM(a = b) / COUNT(*)` lost its decimal places.
