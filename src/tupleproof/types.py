"""The type families the whole package shares."""

from __future__ import annotations

from decimal import Decimal, localcontext
from enum import StrEnum
from fractions import Fraction


class T(StrEnum):
    """The type families the prover distinguishes. Widths and precisions are not modelled."""

    INT = "integer"
    REAL = "decimal"
    TEXT = "text"
    DATE = "date"
    TS = "timestamp"
    TIME = "time"
    BOOL = "boolean"
    INTERVAL = "interval"
    NULL = "null"


def to_decimal(x: Decimal | Fraction | int, places: int) -> Decimal:
    """Rounded to this many places, however large it is. By default Python gives up at 29 digits."""
    with localcontext(prec=400):
        exact = Fraction(x)
        return round(Decimal(exact.numerator) / Decimal(exact.denominator), places)
