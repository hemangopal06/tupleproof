"""Running checks in separate processes that can be stopped.

A solver can take unbounded time or memory on a small input, and a thread cannot be killed. So
every check runs in a worker process with a memory ceiling. One that overruns is killed and
replaced, and the caller gets a normal answer that says so. The service carries on.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing as mp
import queue
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from multiprocessing.connection import Connection
from typing import Any

from .checker import Options, check
from .errors import BudgetExceeded, EngineError, InvalidInput, TupleproofError
from .parse import parse_query
from .report import Report, Verdict
from .schema import Schema

try:
    import resource
except ImportError:  # Windows, which has no such limit. A check is still stopped there when its time is up.
    resource = None  # type: ignore[assignment]

#: Extra time a check gets to notice its own deadline before it is killed.
GRACE_SECONDS = 5.0
#: A new process loads DuckDB and Z3 first. That takes a second or two, and longer on a cold disk.
START_SECONDS = 60.0
_NO_MEMORY = "the check needed more memory than it is allowed."
#: Python, DuckDB, Z3 and the system each say it in their own way, and any of them may hit the limit first.
_SAID_OF_MEMORY = (
    "out of memory",
    "bad_alloc",
    "cannot allocate memory",
    "failed to map segment",
    "can't start new thread",
    "without exception set",  # C code that got no memory and did not tell Python
    "without setting an exception",
)

_ERRORS: dict[str, type[TupleproofError]] = {
    "InvalidInput": InvalidInput,
    "EngineError": EngineError,
    "BudgetExceeded": BudgetExceeded,
}


@dataclass(frozen=True)
class Task:
    schema: Schema | str
    a: str
    b: str
    dialect: str = "postgres"
    options: Options = field(default_factory=Options)
    #: Only find out whether the schema and the queries can be read.
    only_parse: bool = False


def _serve(pipe: Connection, memory_mb: int) -> None:
    """The worker's whole life: receive a task, run it, send the answer, repeat."""
    logging.getLogger("sqlglot").setLevel(logging.ERROR)  # its warnings would be lines of their own in the log
    if memory_mb and resource is not None:
        # The data segment, not the address space: DuckDB reserves over a gigabyte of addresses that
        # it never touches, so a limit on those would say nothing about memory in use.
        limit = memory_mb * 1024 * 1024
        with contextlib.suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
    pipe.send(("ready",))
    while True:
        try:
            task: Task | None = pipe.recv()
        except (EOFError, KeyboardInterrupt):
            return
        if task is None:
            return
        try:
            if task.only_parse:
                _parse(task)
                pipe.send(("done", None))
                continue
            report = check(
                task.schema,
                task.a,
                task.b,
                task.dialect,
                task.options,
                lambda event: pipe.send(("progress", event)),
            )
            pipe.send(("done", report))
        except TupleproofError as e:
            pipe.send(("error", type(e).__name__, str(e)))
        except Exception as e:  # a bug in the checker must not kill the worker
            if _out_of_memory(e):
                pipe.send(("no memory",))
                return  # what is left of this process is not worth trusting
            pipe.send(("error", "Internal", f"{type(e).__name__}: {e}"))


def _parse(task: Task) -> None:
    schema = Schema.from_ddl(task.schema, task.dialect) if isinstance(task.schema, str) else task.schema
    parse_query(task.a, schema, task.dialect, "first query")
    parse_query(task.b, schema, task.dialect, "second query")


def _out_of_memory(e: Exception) -> bool:
    return isinstance(e, MemoryError) or any(said in str(e).lower() for said in _SAID_OF_MEMORY)


class _Worker:
    def __init__(self, ctx: Any, memory_mb: int) -> None:
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=_serve, args=(child, memory_mb), daemon=True)
        self.process.start()
        child.close()
        self._ready = False

    def wait_until_ready(self) -> None:
        """So that starting up does not come out of the first check's time."""
        if not self._ready:
            if not self.pipe.poll(START_SECONDS):
                raise InternalError("A worker process did not start.")
            self.pipe.recv()
            self._ready = True

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.pipe.close()
        if self.process.is_alive():
            self.process.kill()
        self.process.join(timeout=2)


class InternalError(TupleproofError):
    """The checker itself failed. The message is for logs, not for users."""


class WorkerPool:
    """A fixed number of warm workers. ``run`` may be called from many threads."""

    def __init__(self, size: int = 2, memory_mb: int = 1024, start_method: str = "spawn") -> None:
        self._ctx = mp.get_context(start_method)
        self._memory = memory_mb
        self._idle: queue.Queue[_Worker] = queue.Queue()
        self.size = size
        self.killed = 0
        self._closed = False
        for _ in range(size):
            self._idle.put(_Worker(self._ctx, memory_mb))

    def validate(self, task: Task, seconds: float = 4.0) -> None:
        """Raise InvalidInput if the task cannot be read. Parsing is quick, but not for every text."""
        task = replace(task, only_parse=True, options=replace(task.options, seconds=seconds))
        if self.run(task, grace=0) is not None:  # a report means that the worker had to be stopped
            raise InvalidInput("This takes too long to read. Leave out the tables that the queries do not use.")

    def run(
        self, task: Task, progress: Callable[[dict[str, Any]], None] | None = None, grace: float = GRACE_SECONDS
    ) -> Report:
        worker = self._idle.get()
        healthy = False
        try:
            worker.wait_until_ready()
            deadline = time.monotonic() + task.options.seconds + grace
            worker.pipe.send(task)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not worker.pipe.poll(left):
                    return _gave_up(task, "the check overran its time budget and was stopped.")
                message = worker.pipe.recv()
                if message[0] == "progress":
                    if progress is not None:
                        progress(message[1])
                    continue
                if message[0] == "no memory":
                    return _gave_up(task, _NO_MEMORY)
                healthy = True
                if message[0] == "done":
                    return message[1]
                _, kind, text = message
                raise _ERRORS.get(kind, InternalError)(text)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            return _gave_up(task, "the process running the check died, most likely for lack of memory.")
        finally:
            if not healthy:
                self.killed += 1
                worker.stop()
                worker = _Worker(self._ctx, self._memory) if not self._closed else worker
            self._idle.put(worker)

    def close(self) -> None:
        self._closed = True
        for _ in range(self.size):
            try:
                self._idle.get(timeout=GRACE_SECONDS).stop()
            except queue.Empty:
                return

    def __enter__(self) -> WorkerPool:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _gave_up(task: Task, reason: str) -> Report:
    return Report(Verdict.UNKNOWN, f"No answer: {reason}", task.dialect, reason=reason)
