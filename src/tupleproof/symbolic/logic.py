"""Boolean and arithmetic building blocks over Z3, with constant folding.

Everything in the symbolic interpreter is either a plain Python constant (``True``, ``3``,
``Fraction(1, 2)``) or a Z3 expression. Folding constants here, before Z3 sees them, matters more
than any solver setting: most rows of a join are ruled out by constants, and a formula that is
never built costs nothing to solve.
"""

from __future__ import annotations

from collections.abc import Iterable
from fractions import Fraction
from typing import Any

import z3
from z3 import z3core

Bool = Any  # bool | z3.BoolRef
Num = Any  # int | Fraction | z3.ArithRef
Term = Any  # Bool | Num

_CTX = z3.main_ctx()
_REF = _CTX.ref()


def is_const(x: Term) -> bool:
    """True for a plain Python value, False for a Z3 expression."""
    return isinstance(x, (bool, int, Fraction))


def _array(args: list[Any]) -> Any:
    out = (z3.Ast * len(args))()
    for i, a in enumerate(args):
        out[i] = a.as_ast()
    return out


# The wrappers below call the Z3 C API directly. z3py's operators re-inspect and coerce every
# argument, which dominated encoding time in profiles; here the sorts are already known.


def and_(*xs: Bool) -> Bool:
    return all_(xs)


def or_(*xs: Bool) -> Bool:
    return any_(xs)


def all_(xs: Iterable[Bool]) -> Bool:
    parts: dict[int, Any] = {}
    for x in xs:
        if x is True:
            continue
        if x is False:
            return False
        parts[x.get_id()] = x
    if not parts:
        return True
    args = list(parts.values())
    if len(args) == 1:
        return args[0]
    return z3.BoolRef(z3core.Z3_mk_and(_REF, len(args), _array(args)), _CTX)


def any_(xs: Iterable[Bool]) -> Bool:
    parts: dict[int, Any] = {}
    for x in xs:
        if x is False:
            continue
        if x is True:
            return True
        parts[x.get_id()] = x
    if not parts:
        return False
    args = list(parts.values())
    if len(args) == 1:
        return args[0]
    return z3.BoolRef(z3core.Z3_mk_or(_REF, len(args), _array(args)), _CTX)


def not_(x: Bool) -> Bool:
    if x is True:
        return False
    if x is False:
        return True
    if z3.is_not(x):
        return x.arg(0)
    return z3.BoolRef(z3core.Z3_mk_not(_REF, x.as_ast()), _CTX)


def implies(a: Bool, b: Bool) -> Bool:
    return or_(not_(a), b)


def iff(a: Bool, b: Bool) -> Bool:
    if is_const(a):
        return b if a else not_(b)
    if is_const(b):
        return a if b else not_(a)
    if a.eq(b):
        return True
    return z3.BoolRef(z3core.Z3_mk_eq(_REF, a.as_ast(), b.as_ast()), _CTX)


def lift(x: Term, real: bool = False) -> Any:
    """Turn a Python constant into a Z3 numeral of the wanted sort."""
    if not is_const(x):
        return z3.ToReal(x) if real and z3.is_int(x) else x
    if isinstance(x, bool):
        return z3.BoolVal(x)
    if real:
        f = Fraction(x)
        return z3.RealVal(f"{f.numerator}/{f.denominator}")
    return z3.IntVal(x)


def is_real(x: Term) -> bool:
    return isinstance(x, Fraction) or (not is_const(x) and z3.is_real(x))


def ite(c: Bool, a: Term, b: Term) -> Term:
    if c is True:
        return a
    if c is False:
        return b
    if is_const(a) and is_const(b) and a == b and isinstance(a, bool) == isinstance(b, bool):
        return a
    if isinstance(a, bool) or isinstance(b, bool) or (not is_const(a) and z3.is_bool(a)):
        return or_(and_(c, a), and_(not_(c), b))
    if not is_const(a) and not is_const(b) and a.eq(b):
        return a
    real = is_real(a) or is_real(b)
    x, y = lift(a, real), lift(b, real)
    return z3.ArithRef(z3core.Z3_mk_ite(_REF, c.as_ast(), x.as_ast(), y.as_ast()), _CTX)


def eq(a: Term, b: Term) -> Bool:
    if is_const(a) and is_const(b):
        return bool(a == b)
    if isinstance(a, bool) or isinstance(b, bool) or (not is_const(a) and z3.is_bool(a)):
        return iff(a, b)
    if not is_const(a) and not is_const(b) and a.eq(b):
        return True
    real = is_real(a) or is_real(b)
    x, y = lift(a, real), lift(b, real)
    return z3.BoolRef(z3core.Z3_mk_eq(_REF, x.as_ast(), y.as_ast()), _CTX)


def lt(a: Num, b: Num) -> Bool:
    if is_const(a) and is_const(b):
        return bool(a < b)
    if not is_const(a) and not is_const(b) and a.eq(b):
        return False
    real = is_real(a) or is_real(b)
    x, y = lift(a, real), lift(b, real)
    return z3.BoolRef(z3core.Z3_mk_lt(_REF, x.as_ast(), y.as_ast()), _CTX)


def le(a: Num, b: Num) -> Bool:
    if is_const(a) and is_const(b):
        return bool(a <= b)
    if not is_const(a) and not is_const(b) and a.eq(b):
        return True
    real = is_real(a) or is_real(b)
    x, y = lift(a, real), lift(b, real)
    return z3.BoolRef(z3core.Z3_mk_le(_REF, x.as_ast(), y.as_ast()), _CTX)


def total(xs: Iterable[Num]) -> Num:
    """Sum of many terms, with the constant part folded."""
    const: Any = 0
    parts: list[Any] = []
    real = False
    for x in xs:
        if is_const(x):
            const += x
        else:
            parts.append(x)
        real = real or is_real(x)
    if not parts:
        return const
    if const != 0 or isinstance(const, Fraction):
        real = real or isinstance(const, Fraction)
        if const != 0:
            parts.append(lift(const, real))
    args = [lift(p, real) for p in parts]
    if len(args) == 1:
        return args[0]
    return z3.ArithRef(z3core.Z3_mk_add(_REF, len(args), _array(args)), _CTX)


def neg(a: Num) -> Num:
    return -a


def scale(a: Num, k: int | Fraction) -> Num:
    """Multiply by a constant, which keeps the arithmetic linear."""
    if is_const(a):
        return a * k
    if k == 1:
        return a
    if isinstance(k, Fraction) and k.denominator == 1 and not is_real(a):
        k = int(k)
    real = is_real(a) or isinstance(k, Fraction)
    return lift(a, real) * lift(k, real)


def count(xs: Iterable[Bool]) -> Num:
    """How many of these conditions hold."""
    return total(ite(x, 1, 0) for x in xs)
