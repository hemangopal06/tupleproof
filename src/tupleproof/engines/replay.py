"""What every engine that replays a difference can do."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..data import Database
from ..schema import Schema
from .results import Result

if TYPE_CHECKING:
    from ..parse import Query


class Replayer(ABC):
    """Runs queries in their own dialect on the engine they were written for."""

    #: The only dialect this engine is asked about.
    dialect: str

    @abstractmethod
    def many(
        self, schema: Schema, databases: Sequence[Database], queries: Sequence[Query], until: float = math.inf
    ) -> tuple[str, list[list[Result]]]:
        """The engine's name, and what the queries return on each database.

        Databases that are not reached by ``until``, a time of the monotonic clock, are missing at the end. The
        first one is always run.
        """

    def __call__(self, schema: Schema, db: Database, queries: Sequence[Query]) -> tuple[str, list[Result]]:
        name, results = self.many(schema, [db], queries)
        return name, results[0]
