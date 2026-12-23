"""A symbolic interpreter for SQL.

Ordinary databases run a query on rows with known values. This package runs a query on rows whose
values are *unknowns*, and gets back a formula describing the answer for every database of that
size at once. Comparing two such formulas with an SMT solver compares the two queries on all of
those databases without listing any of them.
"""

from . import aggregates, scalar  # noqa: F401  (importing them registers what each expression means)
