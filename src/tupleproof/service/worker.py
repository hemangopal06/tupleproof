"""Pulls jobs from the store and runs them in killable processes."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from ..checker import Options
from ..engines import replayers
from ..errors import InvalidInput, TupleproofError
from ..isolate import GRACE_SECONDS, Task, WorkerPool
from .metrics import CHECK_SECONDS, CHECKS, WORKERS_KILLED
from .settings import Settings
from .store import Job, Store

log = logging.getLogger("tupleproof.worker")

_IDLE_SECONDS = 0.15
_PURGE_EVERY_SECONDS = 3600


class Runner:
    """A few threads, each driving one worker process."""

    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._pool: WorkerPool | None = None

    def start(self) -> None:
        n = self.settings.workers
        if n == 0:
            return
        self._pool = WorkerPool(n, self.settings.worker_memory_mb)
        for k in range(n):
            t = threading.Thread(target=self._loop, name=f"runner-{k}", daemon=True)
            t.start()
            self._threads.append(t)
        cleaner = threading.Thread(target=self._clean, name="cleaner", daemon=True)
        cleaner.start()
        self._threads.append(cleaner)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        if self._pool is not None:
            self._pool.close()

    @property
    def alive(self) -> bool:
        return all(t.is_alive() for t in self._threads)

    def wait(self) -> None:
        while not self._stop.is_set():
            time.sleep(0.5)

    def _loop(self) -> None:
        lease = self.settings.max_seconds + GRACE_SECONDS * 3
        while not self._stop.is_set():
            try:
                job = self.store.claim(lease)
            except Exception:
                log.exception("could not claim a job")
                self._stop.wait(1.0)
                continue
            if job is None:
                self._stop.wait(_IDLE_SECONDS)
                continue
            self._run(job)

    def _run(self, job: Job) -> None:
        assert self._pool is not None
        started = time.monotonic()
        killed = self._pool.killed
        last = 0.0

        def progress(event: dict[str, Any]) -> None:
            # A fast check emits many events. Writing each one would cost more than the check.
            nonlocal last
            if event["stage"] != "search" or time.monotonic() - last > 0.2:
                last = time.monotonic()
                self.store.note(job.id, event)

        try:
            report = self._pool.run(self.task(job.request), progress)
            self.store.finish(job.id, report.to_dict())
            outcome = report.verdict.value
        except InvalidInput as e:
            self.store.fail(job.id, str(e))
            outcome = "invalid"
        except TupleproofError:
            log.exception("check failed", extra={"check": job.id})
            self.store.fail(job.id, "The checker hit an internal error. It has been logged.")
            outcome = "error"
        except Exception:
            log.exception("could not record a result", extra={"check": job.id})
            return  # the lease expires and another worker tries again
        seconds = time.monotonic() - started
        CHECKS.labels(outcome).inc()
        CHECK_SECONDS.observe(seconds)
        if self._pool.killed > killed:
            WORKERS_KILLED.inc(self._pool.killed - killed)
        log.info("checked", extra={"check": job.id, "outcome": outcome, "seconds": round(seconds, 3)})

    def task(self, request: dict[str, Any]) -> Task:
        options = Options(
            max_rows=request["max_rows"], seconds=request["seconds"], replay_on=replayers(*self.settings.replay_urls)
        )
        return Task(request["schema"], request["a"], request["b"], request["dialect"], options)

    def _clean(self) -> None:
        while not self._stop.is_set():
            try:
                removed = self.store.purge(self.settings.keep_days)
                if removed:
                    log.info("purged old checks", extra={"removed": removed})
            except Exception:
                log.exception("could not purge old checks")
            self._stop.wait(_PURGE_EVERY_SECONDS)
