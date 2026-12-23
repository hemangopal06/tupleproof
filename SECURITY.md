# Security

Tupleproof takes SQL from strangers and runs it on real databases. This page says what could go wrong, what
stops it, and what is left to you.

## What is defended against

| Threat | What stops it |
|---|---|
| **A query that writes, reads files, or calls something dangerous** | An allowlist. One `SELECT` over tables in the submitted schema, with functions known to do nothing but compute. Database and schema prefixes are dropped, so `mysql.user` can only mean a submitted table called `user`. `CHECK` constraints go through the same list. ([`allowlist.py`](src/tupleproof/allowlist.py)) |
| **SQL that the parser overlooks**, in a comment that MySQL runs, say | What runs is written anew from the parsed query, and never the text that came in. That text goes to a server only to be prepared, in a way that allows a single statement, and is never executed. |
| **SQL hidden in a table or column name** | Names with quotes, brackets, backslashes or semicolons are refused. Every engine also escapes the names it writes, so a name that got through would still be only a name. |
| **SQL hidden in a value** | PostgreSQL and MySQL do not agree on what a backslash means. Values are written the way each engine reads them, and tested on both. |
| **A query that never ends or eats all memory** | Each check runs in a process of its own with a time limit and a memory limit. One that overruns is killed and replaced, and the caller gets "no answer". Parsing has its own process with a shorter limit. |
| **Escape from the engine** | DuckDB runs in memory with file and network access off and its settings locked. SQLite, for its own dialect, gets a database in memory on which everything but reading is denied. The PostgreSQL in `compose.yaml` runs counterexamples as a role that may only create temporary tables in one empty database, on a network with no route to the queue or the internet. |
| **Filling the queue or the connections** | Limits on requests per caller, jobs waiting, event streams per caller, connections and body size. |
| **Reading someone else's queries** | Ids are random UUIDs. With API keys on, a check can be read only with the key that submitted it, and any other key gets the same 404 as for an id that does not exist. Keys are stored as SHA-256 hashes and compared in constant time. |
| **A page that runs someone's script** | A Content-Security-Policy that allows only the site's own scripts, and no HTML is ever built from a query. The interactive API docs at `/api/docs` are the exception: that page loads Swagger UI from cdn.jsdelivr.net. |
| **A pull request with a hostile file or branch name** | Names reach the action's script as data and are never pasted into it. It needs no secrets, so it can review pull requests from forks with the read-only token GitHub gives them. |
| **A break-in all the same** | The service's containers run as an ordinary user, on a read-only filesystem, without Linux capabilities. |

The tests for these are in [`tests/test_sql_basics.py`](tests/test_sql_basics.py),
[`tests/test_service.py`](tests/test_service.py), [`tests/test_isolate.py`](tests/test_isolate.py) and
[`tests/test_tools.py`](tests/test_tools.py). The container settings and the page's policy are not covered by a test
that attacks them.

## What is left to you

- **Never point a replay server at real data.** The replay runs SQL that someone else wrote. Give it an empty
  database and a role that owns nothing: [`deploy/replay.sql`](deploy/replay.sql) creates one for PostgreSQL. On MySQL
  the role needs `CREATE`, `DROP`, `INSERT`, `DELETE` and `SELECT` on databases named `tupleproof_%`, and nothing else.
- **Turn on API keys if queries are private.** Without keys, anyone who has the id of a check can read it.
- **Keep `/metrics` inside your network.** Like `/healthz` and `/readyz`, it asks for no key. It shows counts and
  timings, not queries.
- **Put TLS and a proxy in front**, and tell the service which header the proxy uses for the caller's address. Without
  that, everybody behind the proxy shares one rate limit.
- **Change the passwords** in `compose.yaml` before anyone but you can reach the machine.
- `--db` reads a schema from a live database. It opens a read-only session there and never runs your two queries. A
  read-only role is still the better guarantee.

The rate limit is kept in each API process, so several processes allow several times the rate. It stops one caller from
hogging the queue. It does not stop an attack from many addresses, which is a job for whatever stands in front.

## Found by attacking it

A review before the first release did nothing but look for ways in. These were real, and each now has a test:

1. A quotation mark in a column name ended the name, and the rest ran as SQL.
2. `CHECK` constraints skipped the allowlist, although they run on the same engines as the queries.
3. A valid key could read checks submitted with another key.
4. Callers could choose their own address for the rate limit by sending a header.
5. A long enough schema could keep the API busy parsing, for everyone.
6. A submitted table called `pg_settings` was looked up in PostgreSQL's own catalogue.

## Reporting a problem

Please use *Report a vulnerability* under the repository's **Security** tab, so that it stays private until it is fixed.
A query, a schema and what happened are enough.
