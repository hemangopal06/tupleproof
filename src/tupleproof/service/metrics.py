"""Numbers worth alerting on, in Prometheus format at ``/metrics``."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

CHECKS = Counter("tupleproof_checks_total", "Finished checks by outcome", ["outcome"])
CHECK_SECONDS = Histogram(
    "tupleproof_check_seconds",
    "Time from claiming a check to its result",
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60),
)
WORKERS_KILLED = Counter("tupleproof_workers_killed_total", "Workers stopped for overrunning time or memory")
QUEUED = Gauge("tupleproof_queued_checks", "Checks waiting for a worker")
REQUESTS = Counter("tupleproof_http_requests_total", "HTTP requests", ["method", "route", "status"])
