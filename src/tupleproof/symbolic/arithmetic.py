"""Arithmetic that stays inside what an SMT solver decides quickly.

Adding, comparing and scaling by constants is linear, and solvers are complete for it. Multiplying
two unknowns is not: Z3 may never answer. Three tricks keep real queries on the easy side:

1. A factor that can only be a few constants (``CASE WHEN ... THEN 1 ELSE 0 END``) is split into
   cases, each of them linear.
2. A count over ``n`` possible rows is between 0 and ``n``, so ``AVG`` becomes ``n`` divisions by
   constants instead of one division by an unknown.
3. Anything left is replaced by a black box ``times(a, b)``. If the queries match for *every*
   function in that place, they match for real multiplication, so proofs stay valid. If they do
   not, the solver is told what multiplication means and asked again. ``ROUND`` gets the same
   treatment: two averages that are equal round to equal numbers, whatever rounding is.
"""

from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING, Any

import z3

from .logic import Num, and_, eq, implies, is_const, is_real, ite, le, lift, lt, neg, or_, scale

if TYPE_CHECKING:
    from .interpreter import Interpreter

_MAX_SPLIT = 12


def _leaves(x: Num, budget: int = _MAX_SPLIT) -> int:
    """How many constants an if-then-else tree can evaluate to, or 0 if any leaf is unknown."""
    if is_const(x) or z3.is_rational_value(x) or z3.is_int_value(x):
        return 1
    if budget <= 0 or not z3.is_app_of(x, z3.Z3_OP_ITE):
        return 0
    a = _leaves(x.arg(1), budget - 1)
    b = _leaves(x.arg(2), budget - a) if a else 0
    return a + b if a and b and a + b <= budget else 0


def _const(x: Num) -> int | Fraction | None:
    if is_const(x):
        return x
    if z3.is_int_value(x):
        return x.as_long()
    if z3.is_rational_value(x):
        return Fraction(x.numerator_as_long(), x.denominator_as_long())
    return None


def _split(x: Num, body: Callable[[int | Fraction], Num]) -> Num:
    """Rewrite ``body(x)`` as a choice between ``body(constant)`` terms."""
    c = _const(x)
    if c is not None:
        return body(c)
    return ite(x.arg(0), _split(x.arg(1), body), _split(x.arg(2), body))


def _limit(interp: Interpreter, x: Num) -> int | None:
    """The largest value of a count, looking through a conversion to decimal."""
    if is_const(x):
        return None
    if z3.is_app_of(x, z3.Z3_OP_TO_REAL):
        x = x.arg(0)
    return interp.small.get(x.get_id())


def _by_count(x: Num, limit: int, body: Callable[[int], Num], zero: Num) -> Num:
    out = body(limit)
    for k in range(limit - 1, 0, -1):
        out = ite(eq(x, k), body(k), out)
    return ite(eq(x, 0), zero, out)


def _scaled(x: Num, zero: Num, k: Any) -> Num:
    return scale(x, k) if k != 0 else zero


def times(interp: Interpreter, a: Num, b: Num) -> Num:
    for x, y in ((a, b), (b, a)):
        c = _const(x)
        if c is not None:
            if c == 0:
                return Fraction(0) if is_real(a) or is_real(b) else 0
            return scale(y, c)
    for x, y in ((a, b), (b, a)):
        if _leaves(x):
            return _split(x, partial(_scaled, y, _zero(a, b)))
        limit = _limit(interp, x)
        if limit is not None and limit <= _MAX_SPLIT:
            return _by_count(x, limit, partial(_scaled, y, _zero(a, b)), _zero(a, b))
    real = is_real(a) or is_real(b)
    x, y = lift(a, real), lift(b, real)
    if x.get_id() > y.get_id():
        x, y = y, x
    out = interp.box("times_real" if real else "times_int", [x, y], z3.RealSort() if real else z3.IntSort())
    interp.nonlinear.append(("times", x, y, out))
    interp.facts += [
        implies(or_(eq(x, 0), eq(y, 0)), eq(out, 0)),
        implies(eq(x, 1), eq(out, y)),
        implies(eq(y, 1), eq(out, x)),
    ]
    return out


def _zero(a: Num, b: Num) -> Num:
    return Fraction(0) if is_real(a) or is_real(b) else 0


def over(interp: Interpreter, a: Num, b: Num) -> Num:
    """Exact division. The caller deals with a zero divisor; here it yields an arbitrary value."""
    c = _const(b)
    if c is not None:
        return Fraction(0) if c == 0 else scale(a, Fraction(1) / Fraction(c))
    if _leaves(b):
        return _split(b, lambda k: Fraction(0) if k == 0 else scale(a, Fraction(1) / Fraction(k)))
    limit = _limit(interp, b)
    if limit is not None and limit <= 2 * _MAX_SPLIT:
        average = _by_count(b, limit, lambda k: scale(a, Fraction(1, k)), Fraction(0))
        interp.note_average(average)
        return average
    x, y = lift(a, True), lift(b, True)
    out = interp.box("over", [x, y], z3.RealSort())
    interp.nonlinear.append(("over", x, y, out))
    interp.facts += [implies(eq(x, 0), eq(out, 0)), implies(eq(y, 1), eq(out, x))]
    return out


def definitions(nonlinear: list[tuple[str, Any, Any, Any]]) -> list[Any]:
    """What ``times`` and ``over`` really mean, added only when the black box was not enough."""
    out = []
    for op, x, y, result in nonlinear:
        if op == "times":
            out.append(result == x * y)
        elif op == "over":
            out.append(z3.Implies(y != 0, result * y == x))
        elif op in ("round", "round_even"):
            out.append(result == _round_exactly(x, y, op == "round_even"))
        elif op == "div_int":
            r = x - result * y
            out.append(z3.Implies(y > 0, z3.And(r > -y, r < y, z3.Implies(x >= 0, r >= 0), z3.Implies(x <= 0, r <= 0))))
            out.append(z3.Implies(y < 0, z3.And(r > y, r < -y, z3.Implies(x >= 0, r >= 0), z3.Implies(x <= 0, r <= 0))))
    return out


def scaled(a: Num, k: Fraction) -> Num:
    """A whole number times a constant fraction, as a decimal."""
    return Fraction(a) * k if is_const(a) else scale(lift(a, True), k)


def floor_div(a: Num, c: int) -> Num:
    """Floor division by a positive constant, which is what Z3's integer division means."""
    return a // c if is_const(a) else a / c


def int_div(interp: Interpreter, a: Num, b: Num) -> Num:
    """Integer division that discards the remainder (rounds toward zero)."""
    c = _const(b)
    if c is not None:
        if c == 0:
            return 0
        m = abs(int(c))
        quotient = ite(le(0, a), floor_div(a, m), neg(floor_div(neg(a), m)))
        return quotient if c > 0 else neg(quotient)
    if _leaves(b):
        return _split(b, lambda k: int_div(interp, a, int(k)))
    limit = _limit(interp, b)
    if limit is not None and limit <= _MAX_SPLIT:
        return _by_count(b, limit, lambda k: int_div(interp, a, k), 0)
    x, y = lift(a), lift(b)
    out = interp.box("div_int", [x, y], z3.IntSort())
    interp.nonlinear.append(("div_int", x, y, out))
    interp.facts += [implies(eq(x, 0), eq(out, 0)), implies(eq(y, 1), eq(out, x))]
    return out


def floor(x: Num) -> Num:
    """The largest whole number not above ``x``, as an integer term."""
    if is_const(x):
        return Fraction(x).__floor__()
    return z3.ToInt(x) if is_real(x) else x


def round_to(interp: Interpreter, x: Num, digits: int, to_even: bool = False) -> Num:
    """Keep ``digits`` places after the decimal point. A half goes away from zero, or to the even neighbour."""
    p = Fraction(10) ** digits
    if is_const(x):
        scaled = Fraction(x) * p
        if to_even:
            return Fraction(round(scaled)) / p
        whole = (abs(scaled) + Fraction(1, 2)).__floor__()
        return Fraction(whole if scaled >= 0 else -whole) / p
    x = lift(x, True)
    if digits >= 0:
        if _is_whole(x):
            return x
        # ROUND(CASE ... THEN pay * 0.8 ELSE pay END) leaves whole pay alone. An average is a choice
        # between divisors, but there every branch stands for the same number, so it is kept in one piece.
        if z3.is_app_of(x, z3.Z3_OP_ITE) and not interp.is_average(x) and _has_whole_leaf(x):
            return ite(
                x.arg(0), round_to(interp, x.arg(1), digits, to_even), round_to(interp, x.arg(2), digits, to_even)
            )
    name = "round_even" if to_even else "round"
    out = interp.box(f"{name}{digits}", [x], z3.RealSort())
    interp.nonlinear.append((name, x, digits, out))
    half = lift(1 / (2 * p), True)
    interp.facts += [le(x - half, out), le(out, x + half)]
    return out


def _is_whole(x: Num) -> bool:
    c = _const(x)
    return bool(z3.is_app_of(x, z3.Z3_OP_TO_REAL)) if c is None else Fraction(c).denominator == 1


def _has_whole_leaf(x: Num, budget: int = _MAX_SPLIT) -> bool:
    if budget <= 0 or not z3.is_app_of(x, z3.Z3_OP_ITE):
        return budget > 0 and _is_whole(x)
    return _has_whole_leaf(x.arg(1), budget - 1) or _has_whole_leaf(x.arg(2), budget - 1)


def _round_exactly(x: Any, digits: int, to_even: bool) -> Any:
    p, half = Fraction(10) ** digits, Fraction(1, 2)
    scaled = scale(x, p)
    if to_even:
        raised = scaled + lift(half, True)
        whole = z3.ToInt(raised)
        odd_tie = z3.And(z3.IsInt(raised), whole % 2 == 1)
        return scale(z3.ToReal(z3.If(odd_tie, whole - 1, whole)), 1 / p)
    up = z3.ToReal(z3.ToInt(scaled + lift(half, True)))
    down = -z3.ToReal(z3.ToInt(-scaled + lift(half, True)))
    return scale(ite(le(Fraction(0), scaled), up, down), 1 / p)


def negative(x: Num) -> Any:
    return lt(x, 0)


__all__ = ["and_", "definitions", "floor", "floor_div", "int_div", "over", "round_to", "scaled", "times"]
