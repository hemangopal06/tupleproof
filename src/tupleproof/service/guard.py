"""Who may call the API, and how often."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import Counter
from dataclasses import dataclass, field

from fastapi import HTTPException, Request

from .settings import Settings


@dataclass
class _Bucket:
    tokens: float
    at: float = field(default_factory=time.monotonic)


class RateLimit:
    """A token bucket per client, held in memory.

    Each API instance keeps its own count, so N instances allow up to N times the rate. That is
    enough to stop one client from hogging the queue, which is all it is for.
    """

    def __init__(self, per_minute: int, max_clients: int = 10_000) -> None:
        self.rate = per_minute / 60
        self.burst = float(max(per_minute // 3, 1))
        self.max_clients = max_clients
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def take(self, client: str) -> float:
        """Spend one token. Returns 0 when allowed, else the seconds to wait."""
        with self._lock:
            t = time.monotonic()
            if len(self._buckets) >= self.max_clients:
                self._buckets = {k: b for k, b in self._buckets.items() if t - b.at < 60}
            b = self._buckets.setdefault(client, _Bucket(self.burst, t))
            b.tokens = min(self.burst, b.tokens + (t - b.at) * self.rate)
            b.at = t
            if b.tokens >= 1:
                b.tokens -= 1
                return 0.0
            return (1 - b.tokens) / self.rate


class Streams:
    """How many event streams each caller has open. A stream costs little, but not nothing."""

    def __init__(self, per_client: int) -> None:
        self.per_client = per_client
        self._open: Counter[str] = Counter()

    def enter(self, client: str) -> bool:
        if self._open[client] >= self.per_client:
            return False
        self._open[client] += 1
        return True

    def leave(self, client: str) -> None:
        self._open[client] -= 1
        if self._open[client] <= 0:
            del self._open[client]


def client_of(request: Request, settings: Settings) -> str:
    """A stable, non-reversible name for the caller: their key if keys are on, else their address."""
    if settings.key_hashes:
        return f"key:{_presented_hash(request, settings)[:16]}"
    address = request.client.host if request.client else "unknown"
    if settings.client_ip_header:
        # In a list, the last entry is the one the nearest proxy added. Callers can forge the others.
        address = request.headers.get(settings.client_ip_header, "").split(",")[-1].strip() or address
    return "ip:" + hashlib.sha256(address.encode()).hexdigest()[:16]


def _presented_hash(request: Request, settings: Settings) -> str:
    key = request.headers.get("x-api-key", "")
    if not key:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        key = token if scheme.lower() == "bearer" else ""
    digest = hashlib.sha256(key.encode()).hexdigest()
    if not any(hmac.compare_digest(digest, h) for h in settings.key_hashes):
        raise HTTPException(401, "A valid API key is required in the X-API-Key header.")
    return digest
