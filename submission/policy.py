"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small", # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 10,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 20,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Exponential backoff with full jitter, capped at 0.4s so a retry does not
    blow the 800 ms TTFT SLO on its own. When `retry_after_s` is present (429),
    honour it up to a 0.45s cap (with tiny jitter) as a TTFT vs success tradeoff.
    """
    if retry_after_s is not None and retry_after_s > 0:
        return min(0.45, float(retry_after_s)) + rng.uniform(0.0, 0.05)
    base = 0.05
    cap = 0.40
    upper = min(cap, base * (2 ** max(0, attempt - 1)))
    return rng.uniform(0.0, upper)


def is_retryable(status: int) -> bool:
    """Retry transient server/rate-limit errors; never retry 400/401/403/404."""
    return status in (429, 500, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Three-state circuit breaker (closed -> open -> half-open -> closed).

    Opens after `failure_threshold` consecutive failures; stays open for `reset_s`
    seconds, then lets a single probe through in half-open state.
    """

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_in_flight = True
                    return True
                return False
            # half-open: allow only one probe at a time
            if not self.probe_in_flight:
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.failures = 0
                self.state = "closed"
                self.probe_in_flight = False
                return
            if self.state == "half-open":
                self.state = "open"
                self.opened_at = now()
                self.probe_in_flight = False
            else:
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self.state = "open"
                    self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Thread-safe per-tenant token bucket rate limiter."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.last_ts = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(0.0, t - self.last_ts)
            self.tokens = min(self.burst, self.tokens + elapsed * self.rate_per_s)
            self.last_ts = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Fail fast with 503 when concurrency or recent tail latency threatens SLO."""
    max_inf = int(CONFIG["max_inflight"])
    if inflight >= max_inf:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 650.0 and inflight >= max(4, max_inf // 2):
        return True
    return False


def now() -> float:
    return time.monotonic()
