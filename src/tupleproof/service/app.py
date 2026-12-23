"""The HTTP API and, when it has been built, the web interface."""

# No ``from __future__ import annotations`` here: FastAPI reads the route signatures at run time, and
# as strings they could not refer to names defined inside ``create_app``.
import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..dialects import DIALECTS
from ..errors import InvalidInput
from ..gallery import EXAMPLES
from ..isolate import Task, WorkerPool
from ..parse import MAX_SQL_CHARS
from .guard import RateLimit, Streams, client_of
from .logs import configure
from .metrics import QUEUED, REQUESTS
from .settings import Settings, get_settings
from .store import Store
from .worker import Runner

log = logging.getLogger("tupleproof.api")

DialectName = Literal["postgres", "duckdb", "mysql", "snowflake", "bigquery", "redshift", "sqlite"]


class CheckRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        json_schema_extra={
            "examples": [
                {
                    "schema": "CREATE TABLE t (id INT PRIMARY KEY, x INT);",
                    "a": "SELECT COUNT(*) FROM t",
                    "b": "SELECT COUNT(x) FROM t",
                }
            ]
        },
    )

    schema_sql: str = Field(
        alias="schema", min_length=1, max_length=100_000, description="CREATE TABLE statements, or a dump."
    )
    a: str = Field(min_length=1, max_length=MAX_SQL_CHARS, description="The original query.")
    b: str = Field(min_length=1, max_length=MAX_SQL_CHARS, description="The rewritten query.")
    dialect: DialectName = "postgres"
    max_rows: int = Field(default=4, ge=1, le=10, description="Prove for tables of up to this many rows.")
    seconds: float | None = Field(default=None, gt=0, description="Time budget.")


class CheckResponse(BaseModel):
    id: str
    status: Literal["queued", "running", "done", "failed"]
    request: dict[str, Any]
    progress: dict[str, Any] | None = None
    report: dict[str, Any] | None = None
    error: str | None = None


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure(settings.log_level)
    store = store or Store(settings.database_url)
    runner = Runner(store, settings)
    limiter = RateLimit(settings.requests_per_minute)
    streams = Streams(settings.streams_per_client)
    reader = Reader(settings.worker_memory_mb)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if store.sqlite:
            store.create_tables()
        runner.start()
        reader.start()
        try:
            yield
        finally:
            await run_in_threadpool(reader.stop)
            await run_in_threadpool(runner.stop)

    app = FastAPI(
        title="Tupleproof",
        version=__version__,
        summary="Proves two SQL queries return the same rows, or shows a small table where they don't.",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.store, app.state.runner = store, runner
    app.add_middleware(GZipMiddleware, minimum_size=1_000)
    if settings.origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.origins,
            allow_methods=["GET", "POST"],
            allow_headers=["content-type", "x-api-key"],
        )
    _add_edges(app, settings)
    _add_errors(app)

    def caller(request: Request) -> str:
        return client_of(request, settings)

    Caller = Annotated[str, Depends(caller)]

    @app.post("/api/v1/checks", status_code=202, tags=["checks"])
    async def submit(body: CheckRequest, client: Caller, response: Response) -> CheckResponse:
        """Queue a check. Asking the same question again returns the earlier answer."""
        wait = limiter.take(client)
        if wait:
            raise HTTPException(429, "Too many requests.", headers={"Retry-After": str(int(wait) + 1)})
        request = {
            "schema": body.schema_sql,
            "a": body.a,
            "b": body.b,
            "dialect": body.dialect,
            "max_rows": min(body.max_rows, settings.max_rows),
            "seconds": min(body.seconds or settings.default_seconds, settings.max_seconds),
        }
        if await run_in_threadpool(store.waiting) >= settings.max_queued:
            raise HTTPException(503, "The queue is full. Try again shortly.", headers={"Retry-After": "10"})
        # Mistakes in the SQL are reported now, not after a wait in the queue.
        await reader.read(request)
        id_, reused = await run_in_threadpool(store.submit, request, client, client if private else "")
        response.headers["Location"] = f"/api/v1/checks/{id_}"
        if reused:
            response.status_code = 200
        return await _load(id_, client)

    #: With API keys on, a check belongs to the key that asked. Without them, whoever has its id may read it.
    private = bool(settings.key_hashes)

    async def _load(id_: str, client: str) -> CheckResponse:
        row = await run_in_threadpool(store.get, id_)
        if row is None or (private and row["client"] != client):
            raise HTTPException(404, "No check has this id.")
        return CheckResponse(**{k: row[k] for k in ("id", "status", "request", "progress", "report", "error")})

    @app.get("/api/v1/checks/{check_id}", tags=["checks"])
    async def read(check_id: uuid.UUID, client: Caller) -> CheckResponse:
        return await _load(str(check_id), client)

    @app.get("/api/v1/checks/{check_id}/events", tags=["checks"])
    async def events(check_id: uuid.UUID, request: Request, client: Caller) -> StreamingResponse:
        """Progress as server-sent events, ending with the finished check."""
        await _load(str(check_id), client)
        if not streams.enter(client):
            raise HTTPException(429, "Too many open streams.", headers={"Retry-After": "5"})

        async def stream() -> AsyncIterator[str]:
            last: str | None = None
            deadline = time.monotonic() + settings.max_seconds * 4
            try:
                while time.monotonic() < deadline and not await request.is_disconnected():
                    check = await _load(str(check_id), client)
                    if check.status in ("done", "failed"):
                        yield f"event: result\ndata: {check.model_dump_json()}\n\n"
                        return
                    now = json.dumps({"status": check.status, "progress": check.progress})
                    if now != last:
                        last = now
                        yield f"event: progress\ndata: {now}\n\n"
                    await asyncio.sleep(0.1)
                yield "event: timeout\ndata: {}\n\n"
            finally:
                streams.leave(client)

        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    @app.get("/api/v1/examples", tags=["reference"])
    async def examples() -> list[dict[str, Any]]:
        return [e.to_dict() for e in EXAMPLES]

    @app.get("/api/v1/dialects", tags=["reference"])
    async def dialects() -> list[dict[str, str]]:
        return [{"name": d.name, "label": d.label} for d in DIALECTS.values()]

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        problems = []
        try:
            await run_in_threadpool(store.ping)
        except Exception:
            problems.append("database")
        if not runner.alive:
            problems.append("workers")
        return JSONResponse({"ready": not problems, "problems": problems}, 503 if problems else 200)

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        QUEUED.set(await run_in_threadpool(store.waiting))
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    _add_web(app, settings)
    return app


class Reader:
    """Parses submissions in a process of its own.

    Parsing holds Python's global lock, so a large text would stop this process from answering anyone
    else. One at a time is plenty: a normal submission takes a few milliseconds.
    """

    def __init__(self, memory_mb: int) -> None:
        self._memory_mb = memory_mb
        self._pool: WorkerPool | None = None
        self._turn = asyncio.Semaphore(1)

    def start(self) -> None:
        self._pool = WorkerPool(1, self._memory_mb)

    def stop(self) -> None:
        if self._pool is not None:
            self._pool.close()

    async def read(self, request: dict[str, Any]) -> None:
        assert self._pool is not None
        try:
            async with asyncio.timeout(10):
                await self._turn.acquire()
        except TimeoutError:
            raise HTTPException(503, "Too busy. Try again shortly.", headers={"Retry-After": "5"}) from None
        try:
            task = Task(request["schema"], request["a"], request["b"], request["dialect"])
            await run_in_threadpool(self._pool.validate, task)
        finally:
            self._turn.release()


def _add_edges(app: FastAPI, settings: Settings) -> None:
    """Body limit, request ids, logging, metrics and security headers for every request."""

    @app.middleware("http")
    async def edges(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        started = time.monotonic()
        id_ = uuid.uuid4().hex[:12]
        length = request.headers.get("content-length", "0")
        if request.method == "POST" and (not length.isdigit() or int(length) > settings.max_body_bytes):
            response: Response = _problem(413, "The request body is too large.")
        elif request.method == "POST" and "transfer-encoding" in request.headers:
            response = _problem(411, "The request needs a Content-Length header.")
        else:
            response = await call_next(request)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        REQUESTS.labels(request.method, route, response.status_code).inc()
        response.headers["X-Request-Id"] = id_
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith("/api/docs"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
        if route not in ("/healthz", "/readyz", "/metrics"):
            log.info(
                "request",
                extra={
                    "request": id_,
                    "method": request.method,
                    "route": route,
                    "status": response.status_code,
                    "ms": int((time.monotonic() - started) * 1000),
                },
            )
        return response


def _problem(status: int, detail: str, headers: Any = None) -> JSONResponse:
    """Errors in the standard ``application/problem+json`` shape."""
    body = {"type": "about:blank", "status": status, "detail": detail}
    return JSONResponse(body, status, headers=headers, media_type="application/problem+json")


def _add_errors(app: FastAPI) -> None:
    @app.exception_handler(InvalidInput)
    async def invalid(_: Request, e: InvalidInput) -> JSONResponse:
        return _problem(422, str(e))

    @app.exception_handler(StarletteHTTPException)
    async def http(_: Request, e: StarletteHTTPException) -> JSONResponse:
        return _problem(e.status_code, str(e.detail), e.headers)

    @app.exception_handler(RequestValidationError)
    async def fields(_: Request, e: RequestValidationError) -> JSONResponse:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"][1:])
        said = first["msg"]
        if first["type"] == "string_too_long":
            said = f"at most {first['ctx']['max_length']:,} characters."
            said += " Leave out the tables that the queries do not read." * (where == "schema")
        return _problem(422, f"{where}: {said}" if where else said)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, e: Exception) -> JSONResponse:
        log.error("unhandled error", exc_info=e)
        return _problem(500, "Something went wrong. It has been logged.")


def _add_web(app: FastAPI, settings: Settings) -> None:
    root = settings.web_dir
    if root is None or not (root / "index.html").is_file():
        return
    app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def web(path: str) -> Response:
        if path.startswith("api/"):
            return _problem(404, "Not found.")
        file = (root / path).resolve()
        if path and file.is_relative_to(root.resolve()) and file.is_file():
            return FileResponse(file)
        return FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})
