"""The command line."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

from . import __version__
from .checker import Options, check
from .engines import replayers
from .errors import InvalidInput, TupleproofError
from .render import to_markdown, to_terminal
from .report import Report, Verdict
from .schema import Schema

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Prove that two SQL queries return the same rows, or get a small table where they don't.",
)
out = Console()
err = Console(stderr=True)
# It reports what it cannot parse on its own as well. What matters of that is in the messages here.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

SchemaFile = Annotated[
    Path | None, typer.Option("--schema", "-s", help="CREATE TABLE statements, or a dump of the schema.")
]
DbUrl = Annotated[
    str | None,
    typer.Option(
        "--db", help="PostgreSQL to read the schema from and test assumptions on. Read-only.", envvar="TUPLEPROOF_DB"
    ),
]
Dialect = Annotated[str, typer.Option("--dialect", "-d", help="SQL dialect of the queries.")]
Rows = Annotated[int, typer.Option("--rows", "-r", min=1, max=10, help="Prove for tables of up to this many rows.")]
Seconds = Annotated[float, typer.Option("--seconds", "-t", min=0.5, help="Time budget per check.")]
Replay = Annotated[
    list[str] | None,
    typer.Option(
        "--replay",
        help="Scratch server to confirm differences on: a postgresql:// or mysql:// URL. Can be repeated.",
        envvar="TUPLEPROOF_REPLAY",
    ),
]


def _read(value: str) -> str:
    """A query given as a file, as ``-`` for standard input, or as SQL text."""
    if value == "-":
        return sys.stdin.read()
    if "\n" not in value and len(value) < 1_000 and Path(value).is_file():
        return Path(value).read_text(encoding="utf-8")
    if value.endswith(".sql") and " " not in value:
        raise InvalidInput(f"File not found: {value}")
    return value


def _stop(e: Exception) -> NoReturn:
    err.print("[red]Error:[/red]", escape(str(e)), highlight=False)
    raise typer.Exit(2) from e


def _load_schema(path: Path | None, db: str | None, dialect: str) -> Schema:
    if path is not None:
        return Schema.from_ddl(path.read_text(encoding="utf-8"), dialect)
    if db is not None:
        from .engines.pg import LiveDatabase

        with LiveDatabase(db) as live:
            return live.schema()
    raise InvalidInput("Say what the tables look like with --schema FILE or --db URL.")


def _options(rows: int, seconds: float, replay: list[str] | None) -> Options:
    return Options(max_rows=rows, seconds=seconds, replay_on=replayers(*(replay or [])))


@app.command("check")
def check_command(
    a: Annotated[str, typer.Argument(metavar="ORIGINAL", help="File, '-', or SQL text.")],
    b: Annotated[str, typer.Argument(metavar="REWRITE", help="File, '-', or SQL text.")],
    schema: SchemaFile = None,
    db: DbUrl = None,
    dialect: Dialect = "postgres",
    rows: Rows = 4,
    seconds: Seconds = 10,
    replay: Replay = None,
    format_: Annotated[str, typer.Option("--format", "-f", help="text, json or markdown.")] = "text",
    strict: Annotated[bool, typer.Option(help="Fail unless the queries are proven to match.")] = False,
) -> None:
    """Compare two queries. Exits 0 if no difference was found, 1 if they differ, 2 on bad input."""
    try:
        report = check(_load_schema(schema, db, dialect), _read(a), _read(b), dialect, _options(rows, seconds, replay))
        if db is not None and report.fixes:
            from .engines.pg import LiveDatabase

            with LiveDatabase(db) as live:
                live.verify(report.fixes)
    except (TupleproofError, OSError) as e:
        _stop(e)
    _show(report, format_)
    if report.verdict is Verdict.DIFFERENT:
        raise typer.Exit(1)
    if strict and report.verdict is not Verdict.PROVEN:
        raise typer.Exit(3)


def _show(report: Report, format_: str) -> None:
    if format_ == "json":
        print(json.dumps(report.to_dict(), indent=2))
    elif format_ == "markdown":
        print(to_markdown(report))
    else:
        to_terminal(report, out)


@app.command()
def review(
    base: Annotated[str, typer.Option(help="Branch or commit to compare with.")] = "origin/main",
    paths: Annotated[list[str] | None, typer.Argument(help="Limit the review to these paths.")] = None,
    schema: SchemaFile = None,
    db: DbUrl = None,
    dialect: Dialect = "postgres",
    rows: Rows = 4,
    seconds: Seconds = 10,
    replay: Replay = None,
    output: Annotated[Path | None, typer.Option(help="Write the Markdown report here.")] = None,
) -> None:
    """Check every SQL file changed since BASE, dbt models included. For pull requests."""
    from .review import review as run_review
    from .review import reviews_to_markdown

    try:
        files = run_review(
            Path.cwd(), base, _load_schema(schema, db, dialect), dialect, _options(rows, seconds, replay), paths or []
        )
    except (TupleproofError, OSError) as e:
        _stop(e)
    text = reviews_to_markdown(files)
    if output:
        output.write_text(text + "\n", encoding="utf-8")
    print(text)
    if any(f.failed for f in files):
        raise typer.Exit(1)


@app.command()
def proof(
    a: Annotated[str, typer.Argument(metavar="ORIGINAL")],
    b: Annotated[str, typer.Argument(metavar="REWRITE")],
    schema: SchemaFile = None,
    db: DbUrl = None,
    dialect: Dialect = "postgres",
    rows: Rows = 3,
    seconds: Seconds = 60,
) -> None:
    """Print the exact question given to the solver, as SMT-LIB, so another solver can check it."""
    import time

    from .parse import parse_query
    from .prover import Prover

    try:
        s = _load_schema(schema, db, dialect)
        qa, qb = (parse_query(_read(q), s, dialect) for q in (a, b))
        small = s.restricted_to(qa.tables | qb.tables, set(qa.reads | qb.reads))
        print(Prover(small, qa, qb, time.monotonic() + seconds).smtlib(rows))
    except (TupleproofError, OSError) as e:
        _stop(e)


@app.command("schema")
def schema_command(db: DbUrl = None) -> None:
    """Print the schema of a live PostgreSQL database as CREATE TABLE statements."""
    from .engines.pg import LiveDatabase

    try:
        if db is None:
            raise InvalidInput("Say which database with --db URL.")
        with LiveDatabase(db) as live:
            script, s = live.ddl(), live.schema()
    except TupleproofError as e:
        _stop(e)
    print(script)
    for text in dict.fromkeys([*(n.text for n in s.notes), *s.unread.values()]):
        err.print("Note:", text, highlight=False, markup=False)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API and web interface."""
    import uvicorn

    from .service.settings import get_settings

    limit = get_settings().max_connections
    app = "tupleproof.service.app:create_app"
    uvicorn.run(app, factory=True, host=host, port=port, access_log=False, limit_concurrency=limit)


@app.command()
def worker() -> None:
    """Run checks from the shared queue without serving HTTP. Start as many as you need."""
    import signal

    from .service.logs import configure
    from .service.settings import get_settings
    from .service.store import Store
    from .service.worker import Runner

    settings = get_settings()
    configure(settings.log_level)
    runner = Runner(Store(settings.database_url), settings)
    signal.signal(signal.SIGTERM, lambda *_: runner.stop())
    runner.start()
    try:
        runner.wait()
    except KeyboardInterrupt:
        runner.stop()


@app.command()
def mcp(
    http: Annotated[bool, typer.Option(help="Serve over HTTP instead of standard input and output.")] = False,
    port: int = 8001,
) -> None:
    """Run the MCP server, so that AI agents can check their own SQL rewrites."""
    from .mcp_server import build

    server = build()
    if http:
        server.run("streamable-http", port=port)
    else:
        server.run("stdio")


@app.command()
def version() -> None:
    """Print the version."""
    print(__version__)


if __name__ == "__main__":
    app()
