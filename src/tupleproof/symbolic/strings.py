"""Text as ordered integers.

String solvers are slow, and SQL rarely needs one: queries compare text for equality and order far
more often than they look inside it. So every literal in the two queries gets an integer code, in
alphabetical order, with a wide gap after each one. Any other text a database might hold falls
into one of those gaps. Equality and ordering on codes then agree with equality and ordering on
the real strings, which is all that a comparison can observe.

``LIKE 'abc%'`` is an ordering question too: it means ``'abc' <= x < 'abd'``.
"""

from __future__ import annotations

from bisect import bisect
from collections.abc import Iterable

from ..folding import fold

GAP = 1000
_LETTERS = "abcdefghijklmnopqrstuvwxyz"


class NeedLiteral(Exception):
    """A string turned up that was not interned in advance. The caller adds it and starts again."""

    def __init__(self, text: str) -> None:
        self.text = text
        super().__init__(text)


def successor(prefix: str) -> str:
    """The smallest string greater than everything starting with ``prefix``."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


class Strings:
    """An order-preserving map between strings and integers, valid for one check."""

    def __init__(
        self, literals: Iterable[str] = (), given: Iterable[str] | None = None, ignore_case: bool = False
    ) -> None:
        literals = sorted(literals)
        self.ignore_case = ignore_case
        #: How a literal was first spelled, for showing it again.
        self._spelling = {self.fold(s): s for s in reversed(literals)}
        self._sorted = sorted({"", *map(self.fold, literals)})
        #: The literals the queries actually contain, without ones added along the way.
        self.given = sorted(self._sorted if given is None else {self.fold(s) for s in given})
        self._codes = {s: i * GAP for i, s in enumerate(self._sorted)}

    def fold(self, text: str) -> str:
        """Text as the database compares it: MySQL's default collation ignores letter case and accents."""
        return fold(text) if self.ignore_case else text

    @property
    def literals(self) -> list[str]:
        return self._sorted

    def code(self, text: str) -> int:
        text = self.fold(text)
        try:
            return self._codes[text]
        except KeyError:
            raise NeedLiteral(text) from None

    def placed(self, texts: Iterable[str]) -> dict[str, int]:
        """A code for any text at all, by its folded form: in the right gap, and in the right order there."""
        out: dict[str, int] = {}
        between: dict[int, list[str]] = {}
        for text in sorted({self.fold(t) for t in texts}):
            if text in self._codes:
                out[text] = self._codes[text]
            else:
                between.setdefault(bisect(self._sorted, text) - 1, []).append(text)
        for slot, members in between.items():
            step = GAP // (len(members) + 1)
            out |= {text: slot * GAP + k * step for k, text in enumerate(members, 1)}
        return out

    def decode(self, codes: Iterable[int]) -> dict[int, str]:
        """Pick a readable string for every code, keeping the order of the codes."""
        out: dict[int, str] = {}
        gaps: dict[int, list[int]] = {}
        for c in sorted(set(codes)):
            slot, offset = divmod(max(c, 0), GAP)
            if slot >= len(self._sorted):
                slot, offset = len(self._sorted) - 1, c - (len(self._sorted) - 1) * GAP
            if offset == 0:
                out[c] = self._spelling.get(self._sorted[slot], self._sorted[slot])
            else:
                gaps.setdefault(slot, []).append(c)
        for slot, members in gaps.items():
            low = self._sorted[slot]
            high = self._sorted[slot + 1] if slot + 1 < len(self._sorted) else None
            for c, text in zip(members, _between(low, high, len(members)), strict=True):
                out[c] = text
        return out


def _between(low: str, high: str | None, n: int) -> list[str]:
    """``n`` distinct strings strictly between two neighbours, in order, short ones first."""

    def fits(s: str) -> bool:
        return s > low and (high is None or s < high)

    simple = [s for s in _LETTERS if fits(s)]
    if len(simple) >= n:
        return simple[:n]
    alphabet = "0123456789" + _LETTERS
    longer = [low + a for a in alphabet] + [low + a + b for a in alphabet for b in alphabet]
    pool = sorted({s for s in longer if fits(s)} | set(simple))
    if len(pool) >= n:
        return pool[:n]
    # Two literals so close together that nothing readable fits. Pad with a low character; if even
    # that is out of range, replaying the counterexample on a real engine will reject it.
    return pool + [low + "!" * (i + 1) for i in range(n - len(pool))]
