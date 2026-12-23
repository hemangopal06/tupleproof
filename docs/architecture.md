# Architecture

## The system

```mermaid
flowchart LR
  subgraph entry [Ways in]
    web[Web page]
    cli[Command line]
    pr[Pull-request action]
    agent[AI agent over MCP]
  end
  subgraph service [Service]
    api[API<br/>validates, queues, streams progress]
    queue[(PostgreSQL or SQLite<br/>results and job queue)]
    worker[Workers]
  end
  subgraph process [One killable process per check]
    engine[Checker]
    duck[(DuckDB<br/>in memory)]
    z3[Z3 solver]
  end
  replay[(Scratch PostgreSQL<br/>and MySQL)]

  web --> api
  api <--> queue
  worker <--> queue
  worker --> engine
  cli --> engine
  pr --> engine
  agent --> engine
  engine --- duck
  engine --- z3
  engine -. confirms differences .-> replay
```

The checker is a library with no knowledge of the service. The web page, command line, pull-request
action and agent tool are thin layers over one function: `check(schema, original, rewrite, dialect)`.

## One check

```mermaid
flowchart TD
  parse[Read both queries<br/>allowlist, resolve names] --> same{Same query in<br/>other words?}
  same -- yes --> proven
  same -- no --> search[Try hundreds of small databases on DuckDB]
  search -- difference --> replay
  search -- none --> prove[Ask the solver about every database<br/>with 1 row per table, then 2, 3, ...]
  prove -- difference --> replay{A real engine<br/>agrees?}
  prove -- none up to the limit --> ties{Can rows tie?}
  ties -- no --> depends
  ties -- yes --> refine[Can the rewrite give an answer<br/>the original never could?]
  refine -- yes --> replay
  refine -- no --> depends[Which constraints<br/>does the proof need?]
  depends --> audit{Does the model match a real<br/>engine on a sample?}
  audit -- yes --> proven([Proven])
  audit -- no --> withdrawn
  prove -- out of time or unsupported SQL --> more[Search with the time left] --> tested([Tested, not proven])
  replay -- no --> withdrawn([Tested, no proof claimed])
  replay -- yes --> shrink[Shrink the data] --> explain[Name the cause] --> fix[Find the least that<br/>would make it safe] --> different([Different])
```

The first step is the easiest to trust and should not be. The parser, [sqlglot](https://github.com/tobymao/sqlglot),
reads the SQL of thirty databases with one grammar. Where that grammar is wrong about one of them, everything after it is
right about another query, and nothing notices: the engines are given what the parser understood, too. So what it is known
to misread is refused ([`reading.py`](../src/tupleproof/reading.py)), and the server of the queries' own dialect, if there
is one, is asked whether it accepts the text as it was written. The text is prepared for that, and never run.

Search and proof cover for each other. Search runs any SQL that DuckDB can run, but it can only find
differences. The solver can show there are none, but it understands less SQL. Whichever finds a
difference first, a database has to reproduce it before it is reported.

Most tests run on DuckDB, because it needs no server and tries thousands of small databases a second. For the other
dialects it runs a translation, and a translation can hide a difference: in a regular expression, `\w` matches an é in
MySQL and not in DuckDB. It can also invent one. So when a server of the queries' own dialect is attached, no difference
counts that it does not show. Whatever the solver suspects and DuckDB does not show is tried there too, and so is a sample
of random databases before the answer is "no difference found". Queries that DuckDB cannot run at all are tested on that
server alone.

### What the search tries

Values at random almost never show a mistake: two random dates are never equal, and nobody's status is `'refunded'`. So
the values come from the queries: their constants and what lies right next to them, a few plain values that all columns
share so that joins find matches, and NULL.

That was not enough. Asked about `TRIM(name)` and `name`, an earlier version answered "no difference in 200,400 test
databases", and not one of the names in them had a blank. So now there are also values that show a function at work
([`search/telling.py`](../src/tupleproof/search/telling.py)): a text with a blank at its end for `TRIM`, one of exactly
three characters for `LENGTH(code) > 3`, the number 9 for `SQRT(n) > 3`, and for a regular expression some texts that it
matches and some that it just misses. Where a query reads a text as a number, most texts are numbers, because the query
would stop at any other. The solver adds rows that get past each condition in the two queries (`Prover.telling`).

Without the solver that is all there is, as on the demo page. It still finds most mistakes within the first 400
databases.

### How the proof works

A table becomes a list of possible rows. Each has a flag for "this row exists" and, in every cell, a
pair of unknowns: "is it NULL?" and "what is it otherwise?". The interpreter in
[`symbolic/interpreter.py`](../src/tupleproof/symbolic/interpreter.py) runs a query on such tables
and never branches on data. `WHERE` adds a condition to each row's flag. A join of 3 and 4 possible
rows has 12 possible rows, each present when both sides are and the condition holds. The result is a
list of possible rows whose flags and values are formulas.

Two results differ if some row appears in one more often than in the other. That is one more formula,
and Z3 looks for values that make it true. "Unsatisfiable" means no database of that size exists on
which the queries differ. That is the proof.

With known values instead of unknowns, the same code is an ordinary SQL engine. So it can be run next
to DuckDB, SQLite, PostgreSQL and MySQL and has to give the same answers. See
[semantics.md](semantics.md) for what that turned up.

### What the solver may be told

The solver knows arithmetic. It does not know that February is short, or what `LOWER` does. Such things are added as
facts, and facts are where proofs go wrong without a sound. "Every date lies between 2023 and 2026" looks innocent. But a
NULL date is stored as NULL plus a meaningless number, that number is not a day in 2023, and so the fact rules out every
database with a NULL date in it. A proof over the rest is worthless, and it still says "unsatisfiable".

So there is one rule: **a fact may describe a result, and may never narrow down an input.** Whatever the input is, some
result has to satisfy it. There are two kinds of exception, and the report prints both: limits that are wanted, such as the
years of stored dates, and what the schema really guarantees, such as "at most three characters".

The rule was written after the first mistakes of this kind, and one more was found long after. To get counterexamples
that are easy to read, the solver is asked for decimals with four places and floats that are multiples of 1/16. When there
were none, the answer "no difference" was taken for a proof. It now has to be asked again without that wish
(`Prover._attempts`).

Two checks enforce the rule. In the tests, the unknowns are pinned to thousands of known databases, which the
assumptions have to allow ([`tests/test_encoding.py`](../tests/test_encoding.py)). And before any proof is reported, the
same is done for a sample of databases for that very pair, next to a comparison of the model's answers with a real
engine's (`_Check.audit` in [`checker.py`](../src/tupleproof/checker.py)). Both times, what the engine returned has to be
possible in the solver's eyes as well ([`symbolic/answers.py`](../src/tupleproof/symbolic/answers.py)). Only that catches
a wrong fact about a black box, whose result the model cannot compute. A sample is only as good as its data, so part of
it is made by the solver: for every condition in either query, rows that meet it (`Prover.telling`).

### Keeping the solver fast

- Multiplying two unknowns, dividing by one, `ROUND`, and text functions become black boxes: equal
  inputs give equal outputs, and nothing else is assumed. If the queries match for *any* function in
  that place, they match for the real one. Only when that is not enough is the real definition added.
  The danger is in "equal": 1.5 and 1.50 are, and `LENGTH` tells them apart. So numbers and times are
  turned into text first, by a black box that knows how many decimal places it writes (`as_text`).
- A count over `n` possible rows is between 0 and `n`, so `AVG` becomes a choice between `n` divisions
  by constants.
- Text is an integer code that keeps alphabetical order. The solver never sees a string.
- "Are these two values the same?" is built once per pair of values. A join of five tables with four
  rows has half a million pairs of rows but only a handful of pairs of values.
- Of the schema, only the columns and tables that the queries touch take part, and what those depend on. What is dropped
  has to be possible to fill in again for *any* data in the rest, or a proof would cover data that cannot exist and a
  counterexample could be impossible. A column with `UNIQUE` can be filled in, one with `UNIQUE` and
  `CHECK (x IN (1, 2))` cannot, so it stays (`_Relevant` in [`schema.py`](../src/tupleproof/schema.py)).
  [`tests/test_relevant.py`](../tests/test_relevant.py) lets the solver look for data that cannot be completed. On the
  1,472 tables of GitLab, checks that took 3 to 11 seconds now take one or less.

### Numbers that small tables never reach

A filter that moves out of a subquery with `LIMIT 100` changes the answer, but not on a table with four rows. The same
goes for `COUNT(*) > 20`, `LAG(price, 30)` and `ROWS BETWEEN 29 PRECEDING AND CURRENT ROW`. A proof for four rows holds
there and says nothing. An earlier version still called such pairs proven, with a caveat at the end of the report.

Up to 8, the prover goes to the size at which the number starts to matter. Beyond that, both queries are asked about once
more with small numbers in place of the large ones ([`thresholds.py`](../src/tupleproof/thresholds.py)). The small ones
keep their order and their neighbours: 10, 20, 21 and 30 become 2, 4, 5 and 6, so `LIMIT 10 OFFSET 20` still takes rows 21
to 30.

- If that makes the queries **differ**, the data is grown. Rows like the ones in the small example are added until it
  also shows the difference for 100. Only then does it count. The report shows the small example, because three rows are
  easier to read than 101.
- If they **match**, there is a proof for the queries as they are, on small tables, and one with the small numbers. The
  report names both.
- If **neither** can be settled, the answer is "tested", not "proven".

### When SQL has more than one right answer

`ORDER BY price LIMIT 1` has two right answers when two rows share the lowest price. Comparing one
arbitrary choice with another would call a query different from itself. So the question becomes the one
compiler verification asks: *can the rewrite give an answer that the original never could?* The solver
picks how the rewrite breaks its ties, and the original has to be able to follow. See
[`symbolic/choice.py`](../src/tupleproof/symbolic/choice.py). Adding a tie-breaker passes. Losing one
does not.

### Finding the missing constraint

Each plausible rule ("`orders.customer_id` is never NULL", "`email` is unique") gets a switch. The
solver proves the rewrite safe with all of them on, and reports which switches it used. Dropping them
one at a time leaves the smallest set. The same trick, run on the constraints a schema already has,
says which of them a proof depends on.

## One web request

```mermaid
sequenceDiagram
  participant B as Browser
  participant A as API
  participant R as Parsing process
  participant Q as Queue table
  participant W as Worker
  participant P as Check process
  B->>A: POST /api/v1/checks
  A->>A: key, rate limit, size, queue length
  A->>R: can this be read?
  R-->>A: yes, or what is wrong with it
  A->>Q: insert, or find the same question
  A-->>B: 202 and an id
  B->>A: GET /checks/{id}/events
  W->>Q: claim the oldest job (SKIP LOCKED), with a lease
  W->>P: run
  P-->>W: progress
  W->>Q: progress
  Q-->>B: progress, as server-sent events
  P-->>W: report
  W->>Q: finished
  Q-->>B: result
```

## Decisions

| Decision | Why | What it costs |
|---|---|---|
| Prove up to a bound, not for all sizes | Works on the SQL people write: windows, outer joins, NULLs, `NOT IN`. When it fails, it fails with data. | A rewrite that breaks only beyond the bound is missed. The report always states the bound. Numbers such as the 100 in `LIMIT 100` are [asked about separately](#numbers-that-small-tables-never-reach). |
| A real database has the last word | The model of SQL could be wrong, and has been. If an engine contradicts it, no proof is claimed. | A replay for every difference, up to 24 sample databases for every proof, and up to 200 when there is no proof. |
| Processes, not threads | A solver call can take unbounded time or memory, and a thread cannot be killed. | About 150 MB for each worker. |
| The queue is a database table | `FOR UPDATE SKIP LOCKED` lets any number of workers share one table. No broker to run. A crashed worker's lease expires and another takes the job. | Not for thousands of jobs a second. A check takes hundreds of milliseconds, so the queue is never the bottleneck. |
| Limit the data segment, not the address space | DuckDB reserves over a gigabyte of addresses that it never touches. `RLIMIT_AS` stopped healthy checks; `RLIMIT_DATA` counts memory in use. | Linux only. On Windows a check is only stopped when its time is up. |
| An allowlist for SQL | Strangers type the queries. One read-only statement over known tables, with functions known to be harmless. [SECURITY.md](../SECURITY.md) has the rest. | A harmless function that is not on the list is refused until it is added. |
| Parse in a process of its own | Parsing holds Python's global lock, and a long text can take seconds. In the API's own process that would hold up everyone. | Another 150 MB, and a few milliseconds for each submission. |

## Where things are

| Path | What it does |
|---|---|
| `checker.py` | The whole check, in order. Start reading here. |
| `parse.py`, `dialects.py` | From text to resolved queries. Where dialects disagree. |
| `reading.py`, `foreign.py`, `refused.py` | Texts that the parser would misread, the functions that each database lacks, and what it does not run. |
| `ddl.py`, `schema.py` | From a script or a dump to tables, and which of them matter to a pair. |
| `allowlist.py` | What SQL from a stranger may contain. |
| `folding.py`, `quotients.py` | When MySQL counts two texts as equal, and where an answer depends on the digits that it cuts off a quotient. |
| `symbolic/` | The interpreter: `scalar.py` for expressions, `quoted.py` for values in quotes, `aggregates.py` for groups and windows, `interpreter.py` for the rest. |
| `prover.py` | Builds the formulas and asks Z3. |
| `assumptions.py` | Missing constraints, and the ones a proof needs. |
| `search/` | Random databases that aim at the constants and functions in the queries, and the shrinker. |
| `engines/` | DuckDB, SQLite, PostgreSQL and MySQL. |
| `explain.py` | From a minimal example to a reason in words. |
| `isolate.py`, `service/` | Killable workers, queue, API. |
| `review.py`, `mcp_server.py`, `cli.py` | The other ways in. |
| `web/` | The page. `web/src/engine/worker.ts` runs the Python search inside the browser. |
