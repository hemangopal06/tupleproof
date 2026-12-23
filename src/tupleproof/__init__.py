"""Tupleproof: prove that two SQL queries return the same rows, or show a small table where they don't.

>>> from tupleproof import check
>>> report = check(
...     "CREATE TABLE t (id INT PRIMARY KEY, x INT)",
...     "SELECT COUNT(*) FROM t",
...     "SELECT COUNT(x) FROM t",
... )
>>> report.verdict.value
'different'
"""

from .checker import Options, check
from .errors import BudgetExceeded, EngineError, InvalidInput, TupleproofError, Unsupported
from .report import Report, Verdict
from .schema import Schema

__version__ = "0.1.0"
__all__ = [
    "BudgetExceeded",
    "EngineError",
    "InvalidInput",
    "Options",
    "Report",
    "Schema",
    "TupleproofError",
    "Unsupported",
    "Verdict",
    "check",
]
