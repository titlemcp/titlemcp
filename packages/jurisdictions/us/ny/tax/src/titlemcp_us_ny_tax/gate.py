"""Keeps requests to a City service few, spaced and stopped when it asks or fails.

One gate stands in front of one service for the whole server process, however
many connectors there are:

- at most ``concurrency`` lookups at once; others wait their turn, up to a limit;
- a pause between requests;
- a circuit breaker: after several failures in a row, or a refusal, nothing is
  sent until the pause is over. The next lookup is then a trial: if it fails,
  requests stop again.

Each server process has its own gate, so running several multiplies the rate.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

#: The longest a Retry-After is followed; past it the next trial finds out.
MAX_RETRY_AFTER_SECONDS = 86400.0


class SourcePaused(RuntimeError):
    """Requests to the service are stopped for now. None was sent."""


class SourceBusy(RuntimeError):
    """Too many lookups were already waiting. None was sent."""


class SourceGate:
    def __init__(
        self,
        *,
        concurrency: int = 1,
        min_interval_seconds: float = 0.0,
        failure_threshold: int = 5,
        cooldown_seconds: float = 300.0,
        wait_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._interval = min_interval_seconds
        self._threshold = failure_threshold
        self._wait = wait_seconds
        self._clock = clock
        self._sleep = sleep
        self._slots = threading.BoundedSemaphore(concurrency)
        self._lock = threading.Lock()
        self._last_request = float("-inf")
        self._failures = 0
        self._open_until: float | None = None

    @property
    def state(self) -> str:
        """closed (working), open (stopped) or half_open (the next lookup is a trial)."""
        with self._lock:
            if self._open_until is None:
                return "closed"
            return "open" if self._clock() < self._open_until else "half_open"

    @contextmanager
    def turn(self) -> Iterator[None]:
        """Hold one of the places for a lookup, or raise without waiting too long."""
        self._refuse_when_open()
        if not self._slots.acquire(timeout=self._wait):
            raise SourceBusy("Too many lookups are waiting.")
        try:
            self._refuse_when_open()
            yield
        finally:
            self._slots.release()

    def pace(self) -> None:
        """Wait until the pause since the last request is over."""
        with self._lock:
            wait = self._interval - (self._clock() - self._last_request)
        if wait > 0:
            self._sleep(wait)

    def requested(self) -> None:
        with self._lock:
            self._last_request = self._clock()

    def succeeded(self) -> None:
        with self._lock:
            if self._open_until is not None and self._clock() < self._open_until:
                return  # Another lookup was refused meanwhile; that pause stands.
            self._failures = 0
            self._open_until = None

    def failed(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self._threshold:
                self._stop(self.cooldown_seconds)

    def pause(self, seconds: float) -> None:
        """Stop at once, as when the service refuses or says when to come back."""
        with self._lock:
            self._failures = max(self._failures, self._threshold)
            self._stop(seconds)

    def _stop(self, seconds: float) -> None:
        self._open_until = max(self._open_until or float("-inf"), self._clock() + seconds)

    def _refuse_when_open(self) -> None:
        if self.state == "open":
            raise SourcePaused("Requests are stopped for now after failures or a refusal.")


def retry_after_seconds(headers: Any) -> float | None:
    """A Retry-After header's wait, given in seconds or as a date."""
    value = str((headers.get("Retry-After") if headers else None) or "").strip()
    if not value:
        return None
    if value.isdigit():
        seconds = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)
