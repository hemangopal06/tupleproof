"""What SQL from a stranger may contain.

Queries and the CHECK constraints of a schema both reach real databases, so both pass through here.
The schema's names do too. They go into statements the package writes itself, and a quotation mark in a
column name could end the name and let the rest of it run as SQL.
"""

from __future__ import annotations

from sqlglot import exp

from .errors import InvalidInput

MAX_NODES = 5_000
MAX_NAME = 63  # PostgreSQL cuts off anything longer, and two names could then become one

ALLOWED_FUNCTIONS = frozenset(
    """
    Abs AddMonths And AnyValue ArgMax ArgMin ArrayAgg ApproxDistinct Avg Booland Boolnot Boolor
    Case Cast Cbrt Ceil Coalesce Collate Concat ConcatWs Contains Corr Count CountIf CovarPop CovarSamp
    CumeDist CurrentDate CurrentDatetime CurrentTimestamp Date DateAdd DateDiff DateFromParts
    DateStrToDate DateSub DateTrunc Datetime DatetimeAdd DatetimeDiff DatetimeSub DatetimeTrunc
    Day DayOfMonth DayOfWeek DayOfWeekIso
    DayOfYear Dayname DecodeCase DenseRank EndsWith EqualNull Exists Exp Extract FindInSet First FirstValue
    Floor Greatest GroupConcat Grouping Hour If Initcap Lag Last LastDay LastValue Lead Least Left
    Length Ln Localtimestamp Log LogicalAnd LogicalOr Lower MD5 MakeInterval Max Median Min Minute Mode Month
    Monthname NthValue Ntile Nullif Nvl2 Or Pad PercentRank PercentileCont PercentileDisc Pow Quantile
    Quarter Rank RegexpExtract RegexpILike RegexpLike RegexpReplace RegexpSubstr Repeat Replace Reverse Right
    Round RowNumber SafeDivide Second
    Sign Split SplitPart Sqrt StartsWith Stddev StddevPop StddevSamp StrPosition StrToDate
    StrToTime Substring SubstringIndex Sum Time TimeStrToDate TimeStrToTime TimeToStr Timestamp
    TimestampAdd TimestampDiff TimestampSub TimestampTrunc ToChar ToDays Translate Trim Trunc TryCast
    TsOrDsAdd TsOrDsDiff TsOrDsToDate TsOrDsToDateStr TsOrDsToDatetime TsOrDsToTime
    TsOrDsToTimestamp Unicode Upper Variance VariancePop Week WeekOfYear Xor Year Convert Mod
    """.split()
)
_ALLOWED_NAMES = frozenset({"truncate", "isnull", "mod", "bool_and", "bool_or", "every", "char_length"})

_FORBIDDEN = (
    exp.DML,
    exp.DDL,
    exp.Command,
    exp.Into,
    exp.Pragma,
    exp.Set,
    exp.Attach,
    exp.Detach,
    exp.Copy,
    exp.Placeholder,
    exp.Parameter,
    exp.SessionParameter,
)


def plain_name(name: str) -> str:
    """The name of a table or column, in lower case. Refused if it holds more than a name should."""
    if not name or len(name) > MAX_NAME or not name.isprintable() or any(c in name for c in "\"`\\'[];"):
        shown = name[:40].encode("unicode_escape").decode()
        raise InvalidInput(f"This name cannot be used: {shown}. Leave out quotation marks, brackets, backslashes, ';'.")
    return name.lower()


def refuse_unsafe(tree: exp.Expression, where: str) -> None:
    """Raise unless every part of the tree is known to do no more than read and compute."""
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN):
            raise InvalidInput(f"{where} must only read data; {node.key.upper()} is not allowed.")
        if isinstance(node, exp.Select) and node.args.get("locks"):
            raise InvalidInput(f"{where} must not take locks (FOR UPDATE).")
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise InvalidInput(f"{where} may only read tables from the schema, not {node.sql()}.")
        if isinstance(node, exp.Star) and _used_as_value(node.parent):
            raise InvalidInput(f"{where} uses * where a single value is needed.")
        if isinstance(node, exp.AnonymousAggFunc):
            raise InvalidInput(f"{where} uses an unknown function: {node.name}.")
        if isinstance(node, exp.Anonymous):
            if node.name.lower() not in _ALLOWED_NAMES:
                raise InvalidInput(f"{where} uses a function that is not allowed: {node.name}.")
        elif isinstance(node, exp.Func) and type(node).__name__ not in ALLOWED_FUNCTIONS:
            raise InvalidInput(f"{where} uses a function that is not allowed: {node.sql_name()}.")


def _used_as_value(parent: exp.Expression | None) -> bool:
    """``COUNT(*)``, ``t.*`` and ``SELECT *`` are fine. ``* = 3`` is not."""
    return isinstance(parent, (exp.Condition, exp.Where)) and not isinstance(parent, (exp.Func, exp.Column))
