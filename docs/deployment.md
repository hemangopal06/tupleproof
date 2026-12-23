# Running Tupleproof

## On one machine

```bash
docker compose up --build
```

Then open <http://localhost:8000>. This starts the API, one worker container with two check processes, a
PostgreSQL for the queue, and a second, throwaway PostgreSQL where counterexamples are replayed. The API and the
workers run as an ordinary user on a read-only filesystem.

More capacity is more workers: `docker compose up --scale worker=4`. [`.env.example`](../.env.example) has the settings that
`compose.yaml` passes on.

## Without containers

```bash
uv sync --extra server --extra mysql
(cd web && npm ci && npm run build)
TUPLEPROOF_WEB_DIR=web/dist uv run tupleproof serve
```

With no other settings the queue is a SQLite file and the server runs its own two workers. That suits a
laptop or a small team. For several machines, point them all at one PostgreSQL:

```bash
export TUPLEPROOF_DATABASE_URL=postgresql://user:password@host/tupleproof
uv run alembic upgrade head        # once per release
TUPLEPROOF_WORKERS=0 uv run tupleproof serve --host 0.0.0.0     # API only
uv run tupleproof worker                                        # on as many machines as needed
```

## On a hosting platform

[`render.yaml`](../render.yaml) describes the service for Render: in its dashboard choose *New > Blueprint*
and pick the repository. The plans named there cost money; check the price before you confirm. Any
platform that runs a Dockerfile works the same way. It needs a PostgreSQL, port 8000, the health check
`/readyz`, and `alembic upgrade head` before the first start.

## The demo that needs no server

The search half of the engine also runs inside the browser, on Python compiled to WebAssembly. That makes a
static site which can sit on GitHub Pages for free:

```bash
python scripts/build_browser_engine.py
(cd web && npm ci && npm run build:static)     # the site is in web/dist-static
```

[`pages.yml`](../.github/workflows/pages.yml) does this on every push once you switch it on; the steps are at
the top of the file. The solver does not run there, so the demo can find differences but only the full
version can prove there are none. The built-in examples show recorded proofs. The site carries copies of Pyodide
(MPL-2.0), DuckDB and sqlglot (both MIT).

## Settings

All are environment variables, and all have defaults.

| Variable | Default | |
|---|---|---|
| `TUPLEPROOF_DATABASE_URL` | a SQLite file | Queue and results. `postgres://` URLs work as providers hand them out. |
| `TUPLEPROOF_WORKERS` | 2 | Checks at a time in this process. 0 makes an API-only node. |
| `TUPLEPROOF_WORKER_MEMORY_MB` | 1024 | A check that needs more is stopped and answered with "no answer". A typical one uses 150. |
| `TUPLEPROOF_DEFAULT_SECONDS`, `_MAX_SECONDS` | 10, 30 | Time for one check. |
| `TUPLEPROOF_MAX_ROWS` | 6 | Largest table size anyone may ask a proof for. |
| `TUPLEPROOF_API_KEY_HASHES` | none | SHA-256 hashes of accepted keys, comma separated. Set it to require a key. |
| `TUPLEPROOF_REQUESTS_PER_MINUTE` | 30 | For each key or address, on each API node. |
| `TUPLEPROOF_MAX_QUEUED` | 200 | Beyond this the API answers 503. |
| `TUPLEPROOF_KEEP_DAYS` | 30 | Finished checks are deleted after this. |
| `TUPLEPROOF_REPLAY_POSTGRES`, `_MYSQL` | none | Scratch servers with the last word on queries in their own dialect: they confirm a difference, and are asked again before "no difference" is reported. |
| `TUPLEPROOF_CLIENT_IP_HEADER` | none | Behind a proxy, the header that carries the caller's address, such as `X-Real-IP`. Use one that the proxy overwrites, or callers can write their own and dodge the rate limit. |
| `TUPLEPROOF_STREAMS_PER_CLIENT` | 20 | Event streams one caller may hold open. |
| `TUPLEPROOF_MAX_CONNECTIONS` | 1000 | Connections one API process accepts. Beyond this it answers 503. |
| `TUPLEPROOF_CORS_ORIGINS` | none | Other sites that may call the API. |

To make an API key:

```bash
python -c "import secrets, hashlib; k = secrets.token_urlsafe(32); print(k, hashlib.sha256(k.encode()).hexdigest())"
```

Hand out the first value, sent as `X-API-Key`. Put the second in the setting.

## Watching it

| | |
|---|---|
| `GET /healthz` | The process answers. |
| `GET /readyz` | The database answers, and so do the workers inside this process. Names what is wrong if not. |
| `GET /metrics` | Prometheus: requests and queue length. For the checks that run inside this process also their verdicts, their time, and the workers stopped. It asks for no key, so don't let the proxy pass it on. |
| Logs | One JSON object per line, with a request id that is also in the `X-Request-Id` header. |

An API with `TUPLEPROOF_WORKERS=0`, as in `compose.yaml`, does not see the workers in other containers. The queue length
tells whether they keep up.

Queries are not written to the logs. They are stored with their results until `KEEP_DAYS` passes.
