"""Functions the prover does not look inside.

All it knows about a black box is that equal inputs give equal outputs. That is enough to prove any
rewrite that leaves the call alone, and since it holds for every function, it holds for the real one.

Z3 has this idea built in, as uninterpreted functions, but combined with arithmetic it is slow to
notice that two inputs are equal. So each call gets an unknown of its own and the rule is written
out for every pair of calls. On ``ROUND(AVG(x), 0)`` over three rows that turned a timeout at
twenty seconds into an answer in 0.3.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

import z3

from .logic import Bool, all_, eq, implies

#: With more calls than this the pairs outnumber everything else, so Z3's own way is used instead.
MAX_PAIRED = 60


class NotConcrete(Exception):
    """A black box was reached while running on known values, so the result is not a known value."""


@dataclass
class BlackBoxes:
    """Every black-box call made while encoding one pair of queries."""

    _calls: dict[str, dict[tuple[int, ...], tuple[list[Any], Any]]] = field(default_factory=dict)

    def call(self, name: str, args: list[Any], sort: Any) -> Any:
        """The output of one call, as an unknown shared by calls with literally the same arguments."""
        calls = self._calls.setdefault(name, {})
        key = tuple(a.get_id() for a in args)
        if key not in calls:
            calls[key] = args, z3.Const(f"{name}!{len(calls)}", sort)
        return calls[key][1]

    def outputs(self) -> list[Any]:
        return [out for calls in self._calls.values() for _, out in calls.values()]

    def facts(self) -> list[Bool]:
        """Equal inputs give equal outputs."""
        out: list[Bool] = []
        for name, calls in self._calls.items():
            made = list(calls.values())
            if len(made) > MAX_PAIRED:
                args, first = made[0]
                f = z3.Function(name, *(a.sort() for a in args), first.sort())
                out += [result == f(*inputs) for inputs, result in made]
                continue
            for (xs, x), (ys, y) in combinations(made, 2):
                out.append(implies(all_(eq(a, b) for a, b in zip(xs, ys, strict=True)), eq(x, y)))
        return out


__all__ = ["BlackBoxes", "NotConcrete"]
