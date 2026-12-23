"""Exceptions with one meaning each, so callers never have to parse messages."""

from __future__ import annotations


class TupleproofError(Exception):
    """Base class for every error this package raises on purpose."""


class InvalidInput(TupleproofError):
    """The SQL or schema itself is wrong: a syntax error, an unknown column, an unsafe statement."""


class Unsupported(TupleproofError):
    """Valid SQL that the prover does not model.

    This is never swallowed. The checker falls back to testing on a real engine and says so in the
    report, because "I tested it" and "I proved it" are different claims.
    """

    def __init__(self, feature: str, detail: str | None = None) -> None:
        self.feature = feature
        self.detail = detail
        super().__init__(f"{feature}: {detail}" if detail else feature)


class BudgetExceeded(TupleproofError):
    """The time or size budget ran out before an answer was found."""


class EngineError(TupleproofError):
    """A real database engine rejected or failed to run a query."""
