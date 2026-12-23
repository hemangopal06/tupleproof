"""One bad check must not hurt the next one."""

from __future__ import annotations

import errno
import time

import duckdb
import pytest

from tupleproof import InvalidInput, Options, Verdict
from tupleproof.isolate import Task, WorkerPool, _out_of_memory

from .conftest import SHOP

SMALL = Task(
    SHOP, "SELECT id FROM orders", "SELECT id FROM orders WHERE id = id", options=Options(max_rows=2, seconds=10)
)


@pytest.fixture(scope="module")
def pool():  # type: ignore[no-untyped-def]
    with WorkerPool(1, start_method="spawn") as p:
        yield p


def test_answers_progress_and_errors_come_back(pool: WorkerPool) -> None:
    stages: list[str] = []
    assert pool.run(SMALL, lambda e: stages.append(e["stage"])).verdict is Verdict.PROVEN
    assert stages[0] == "parse" and stages[-1] == "done" and "prove" in stages
    with pytest.raises(InvalidInput, match="first query"):
        pool.run(Task(SHOP, "SELEC", "SELECT 1"))
    assert pool.killed == 0


def test_an_overrunning_check_is_killed_and_replaced(pool: WorkerPool) -> None:
    started, killed = time.monotonic(), pool.killed
    slow = Task(
        SHOP,
        "SELECT COUNT(*) FROM orders a, orders b, orders c",
        "SELECT COUNT(a.id) FROM orders a, orders b, orders c",
        options=Options(seconds=20),
    )
    report = pool.run(slow, grace=-19.95)  # so the deadline passes at once
    assert report.verdict is Verdict.UNKNOWN and "stopped" in report.summary
    assert time.monotonic() - started < 10 and pool.killed == killed + 1
    assert pool.run(SMALL).verdict is Verdict.PROVEN


@pytest.mark.parametrize(
    "e",
    [
        MemoryError(),
        OSError(errno.ENOMEM, "Cannot allocate memory", "sqlglot/generators"),
        SystemError("error return without exception set"),
        RuntimeError("can't start new thread"),
        ImportError("z3.so: failed to map segment from shared object"),
        duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_every_way_to_say_that_memory_ran_out(e: Exception) -> None:
    assert _out_of_memory(e) and not _out_of_memory(OSError(errno.ENOENT, "No such file or directory"))


@pytest.mark.parametrize("megabytes", [60, 100, 140, 180])
def test_running_out_of_memory_is_an_answer_not_a_crash(megabytes: int) -> None:
    """Whoever hits the limit first, be it Python, DuckDB or Z3, the caller gets a normal report."""
    with WorkerPool(1, memory_mb=megabytes, start_method="spawn") as small:
        columns = ", ".join(f"a{k}.amount" for k in range(6))
        tables = ", ".join(f"orders a{k}" for k in range(6))
        q = f"SELECT {columns} FROM {tables}"
        report = small.run(Task(SHOP, q, q + " WHERE a0.id > 0 OR a0.id <= 0", options=Options(seconds=4)))
        assert report.verdict in (Verdict.UNKNOWN, Verdict.TESTED, Verdict.PROVEN)
        assert small.run(SMALL).verdict in (Verdict.PROVEN, Verdict.TESTED, Verdict.UNKNOWN)
