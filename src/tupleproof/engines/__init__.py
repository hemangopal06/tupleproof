"""Real database engines. DuckDB is always there; servers are added by URL."""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from ..errors import InvalidInput

if TYPE_CHECKING:
    from .replay import Replayer


def built_in(dialect: str) -> tuple[Replayer, ...]:
    """The real engine of this dialect, if it needs no server."""
    if dialect == "sqlite":
        with suppress(ImportError):  # Python can be built without it, and the one in the browser is
            from .lite import SQLiteReplay

            return (SQLiteReplay(),)
    return ()


def replayers(*urls: str | None) -> tuple[Replayer, ...]:
    """Servers that must confirm a difference: ``postgresql://...`` or ``mysql://...``."""
    out: list[Replayer] = []
    for url in filter(None, urls):
        kind = urlsplit(url).scheme.split("+")[0]
        if kind in ("postgresql", "postgres"):
            from .pg import PostgresReplay

            out.append(PostgresReplay(url))
        elif kind == "mysql":
            from .my import MySQLReplay

            parts = urlsplit(url)
            out.append(
                MySQLReplay(
                    parts.hostname or "127.0.0.1",
                    parts.port or 3306,
                    unquote(parts.username or "root"),
                    unquote(parts.password or ""),
                )
            )
        else:
            raise InvalidInput("Replay servers must be postgresql:// or mysql:// URLs.")
    return tuple(out)
