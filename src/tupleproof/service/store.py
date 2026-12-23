"""Checks and their results, in a table that doubles as the job queue.

There is no separate message broker. Workers claim jobs with ``FOR UPDATE SKIP LOCKED``: each takes
the oldest free row and passes over rows another worker holds, so any number of them can pull from
one table without waiting for each other. A claim is a lease with an expiry. If a worker dies, its
job becomes claimable again, and a job that has killed three workers is given up on.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Engine,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    create_engine,
    delete,
    event,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from .. import __version__

MAX_ATTEMPTS = 3

_UNFINISHED = text("status IN ('queued', 'running')")

metadata = MetaData()
checks = Table(
    "checks",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
    Column("status", String(10), nullable=False),
    Column("request", JSON, nullable=False),
    Column("progress", JSON),
    Column("report", JSON),
    Column("error", Text),
    Column("attempts", Integer, nullable=False, default=0),
    Column("client", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("lease_until", DateTime(timezone=True)),
    Index("ix_checks_queue", "status", "created_at"),
    Index("ix_checks_fingerprint", "fingerprint", "status"),
    # Two people asking the same thing at the same moment get one job, not two.
    Index("ux_checks_unfinished", "fingerprint", unique=True, sqlite_where=_UNFINISHED, postgresql_where=_UNFINISHED),
)


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def fingerprint(request: dict[str, Any], owner: str = "") -> str:
    """Identical questions to the same engine version share an answer, within one owner if there is one."""
    canonical = json.dumps({"v": __version__, "owner": owner, **request}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Job:
    id: str
    request: dict[str, Any]
    attempts: int


def driver_url(url: str) -> str:
    """Hosting providers hand out ``postgres://`` URLs, which name no driver. Ours is psycopg."""
    scheme, separator, rest = url.partition("://")
    return f"postgresql+psycopg://{rest}" if separator and scheme in ("postgres", "postgresql") else url


class Store:
    def __init__(self, url: str) -> None:
        self.sqlite = url.startswith("sqlite")
        options: dict[str, Any] = {"pool_pre_ping": True}
        if self.sqlite:
            options["connect_args"] = {"check_same_thread": False, "timeout": 15}
        self.engine: Engine = create_engine(driver_url(url), **options)
        if self.sqlite:
            _tune_sqlite(self.engine)

    def create_tables(self) -> None:
        """For tests and single-machine use. Deployments run the Alembic migrations instead."""
        metadata.create_all(self.engine)

    @contextmanager
    def _write(self) -> Iterator[Connection]:
        with self.engine.connect() as c:
            if self.sqlite:
                # Take the write lock up front, so two workers cannot claim the same row.
                c.execute(text("BEGIN IMMEDIATE"))
            try:
                yield c
                c.commit()
            except BaseException:
                c.rollback()
                raise

    def submit(self, request: dict[str, Any], client: str, owner: str = "") -> tuple[str, bool]:
        """Queue a check and return its id. The flag says a finished answer was reused."""
        try:
            return self._submit(request, client, fingerprint(request, owner))
        except IntegrityError:  # someone else queued the same question a moment ago: join theirs
            return self._submit(request, client, fingerprint(request, owner))

    def _submit(self, request: dict[str, Any], client: str, print_: str) -> tuple[str, bool]:
        with self._write() as c:
            found = c.execute(
                select(checks.c.id, checks.c.status)
                .where(checks.c.fingerprint == print_, checks.c.status.in_(("done", "queued", "running")))
                .order_by(checks.c.created_at.desc())
                .limit(1)
            ).first()
            if found is not None:
                return found.id, found.status == "done"
            id_ = str(uuid.uuid4())
            c.execute(
                insert(checks).values(
                    id=id_,
                    fingerprint=print_,
                    status="queued",
                    request=request,
                    attempts=0,
                    client=client,
                    created_at=now(),
                )
            )
            return id_, False

    def claim(self, lease_seconds: float) -> Job | None:
        """Take the oldest job that is waiting, or whose worker has gone silent."""
        t = now()
        free = or_(
            checks.c.status == "queued",
            and_(checks.c.status == "running", checks.c.lease_until < t),
        )
        with self._write() as c:
            query = select(checks).where(free).order_by(checks.c.created_at).limit(1)
            if not self.sqlite:
                query = query.with_for_update(skip_locked=True)
            row = c.execute(query).first()
            if row is None:
                return None
            if row.attempts >= MAX_ATTEMPTS:
                c.execute(
                    update(checks)
                    .where(checks.c.id == row.id)
                    .values(
                        status="failed",
                        error="This check stopped its worker three times and was given up on.",
                        finished_at=t,
                        lease_until=None,
                    )
                )
                return None
            c.execute(
                update(checks)
                .where(checks.c.id == row.id)
                .values(
                    status="running",
                    attempts=row.attempts + 1,
                    started_at=t,
                    lease_until=t + dt.timedelta(seconds=lease_seconds),
                )
            )
            return Job(row.id, row.request, row.attempts + 1)

    def note(self, id_: str, progress: dict[str, Any]) -> None:
        with self._write() as c:
            c.execute(update(checks).where(checks.c.id == id_).values(progress=progress))

    def finish(self, id_: str, report: dict[str, Any]) -> None:
        with self._write() as c:
            c.execute(
                update(checks)
                .where(checks.c.id == id_)
                .values(status="done", report=report, error=None, finished_at=now(), lease_until=None)
            )

    def fail(self, id_: str, error: str) -> None:
        with self._write() as c:
            c.execute(
                update(checks)
                .where(checks.c.id == id_)
                .values(status="failed", error=error, finished_at=now(), lease_until=None)
            )

    def get(self, id_: str) -> dict[str, Any] | None:
        with self.engine.connect() as c:
            row = c.execute(select(checks).where(checks.c.id == id_)).mappings().first()
            return dict(row) if row else None

    def waiting(self) -> int:
        with self.engine.connect() as c:
            return int(
                c.execute(select(func.count()).select_from(checks).where(checks.c.status == "queued")).scalar_one()
            )

    def purge(self, days: int) -> int:
        """Delete finished checks older than the retention period."""
        with self._write() as c:
            old = checks.c.created_at < now() - dt.timedelta(days=days)
            done = checks.c.status.in_(("done", "failed"))
            return int(c.execute(delete(checks).where(old, done)).rowcount)

    def ping(self) -> None:
        with self.engine.connect() as c:
            c.execute(select(1))


def _tune_sqlite(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _pragmas(connection: Any, _: Any) -> None:
        connection.isolation_level = None  # transactions are opened explicitly in ``_write``
        cursor = connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
