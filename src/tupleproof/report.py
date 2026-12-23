"""What a check found, as plain data that serialises to JSON.

The four verdicts are deliberately different claims:

* ``proven``: no database within the stated bound makes the queries differ. A proof, with a scope.
* ``different``: here is a database where they differ, and a real engine that agrees.
* ``tested``: many databases were tried and none made them differ. Evidence, not proof.
* ``unknown``: neither happened, and the reason is given.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Verdict(StrEnum):
    PROVEN = "proven"
    DIFFERENT = "different"
    TESTED = "tested"
    UNKNOWN = "unknown"


@dataclass
class TableData:
    name: str
    columns: list[str]
    types: list[str]
    #: Whether either query reads the column at all.
    used: list[bool]
    rows: list[list[Any]]


@dataclass
class ResultData:
    columns: list[str]
    rows: list[list[Any]]
    #: Rows that the other query does not return.
    unmatched: list[int]
    error: str | None = None


@dataclass
class Counterexample:
    tables: list[TableData]
    result_a: ResultData
    result_b: ResultData
    #: The engines that reproduced the difference.
    confirmed_on: list[str]
    #: "proof" when the solver built it, "search" when testing hit on it.
    found_by: str
    #: The rows match and only their order differs.
    order_only: bool = False
    #: Rows tie here and the rewrite does not say which to take. This is one answer it may give and
    #: the original never would; another run might agree by luck.
    on_tie: bool = False
    #: SQL that rebuilds the tables and runs both queries.
    script: str = ""
    #: Set when the queries were run with 2 in place of 100, say. The script has those queries too.
    note: str = ""


@dataclass
class Assumption:
    """A property of the data that would make the rewrite safe."""

    kind: str
    table: str
    columns: list[str]
    sentence: str
    #: DDL that enforces it, and a dbt test that checks it.
    ddl: str
    dbt: str
    #: A query that counts the rows breaking it.
    probe: str
    #: Filled in when a live database was given.
    violations: int | None = None
    rows_checked: int | None = None


@dataclass
class Fix:
    """A minimal set of assumptions under which the queries are proven to match."""

    assumptions: list[Assumption]
    bound: int


@dataclass
class Proof:
    #: Largest number of rows per table covered.
    bound: int
    #: The constraints in the schema that the proof needs. Without any one of them it fails.
    relied_on: list[str]
    #: What the proof does not cover, in plain words.
    scope: list[str]
    #: The bounds tried, in order, and the solver's time at each.
    bounds: list[int]
    seconds: list[float]
    #: Some databases make rows tie, and the proof shows that every answer the rewrite may then give
    #: is one the original may give too.
    ties_covered: bool = False
    #: Rows can tie and that could not be shown, so those databases are left out of the proof.
    ties_excluded: bool = False
    #: ``relied_on`` is exact. When false, time ran out and it lists every constraint the proof could use.
    relied_on_exact: bool = True


@dataclass
class Explanation:
    title: str
    detail: str
    #: Identifier of a well-known trap, when the difference matches one.
    trap: str | None = None


@dataclass
class Report:
    verdict: Verdict
    summary: str
    dialect: str
    proof: Proof | None = None
    counterexample: Counterexample | None = None
    explanation: Explanation | None = None
    fixes: list[Fix] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    #: Why there is no proof, when there is none.
    reason: str | None = None
    databases_tested: int = 0
    milliseconds: int = 0
    engine: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["verdict"] = self.verdict.value
        return d
