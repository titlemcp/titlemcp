"""Watching the sources connectors read: counts, alerts and recoveries.

A connector reports what happened by a stable code; this module decides who hears
of it. Every alert is logged. When ``TITLE_MCP_ALERT_WEBHOOK_URL`` is set it is
also posted there, as ``{"text": ...}``, which Slack and compatible chat
webhooks take. Another service needs only a ``Notifier``.

- A critical alert is sent at once, then at most once per repeat period.
- Warnings are gathered and sent together, once per digest period.
- When a failing source works again, a recovery is sent if the failure was.

An alert says nothing about a property. Its wording comes from the connector's
own ``AlertRule``; the only free part, ``detail``, takes an HTTP status or an
exception's name and drops anything else. Nothing here raises into a lookup, and
sending happens on a background thread, so a slow webhook delays no one.

Counts are kept in memory, per server process, and start over with it.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import urllib.request
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, Field

from title_mcp.observability.tracing import current_trace_id
from title_mcp.settings import TitleMCPSettings, get_settings, secret_value

LOGGER = logging.getLogger("title_mcp.sources.monitor")
_SAFE_DETAIL = re.compile(r"HTTP \d{3}|[A-Z][A-Za-z]{0,40}(?:Error|Exception|Timeout)")
_SEND_ATTEMPTS = 3


class AlertSeverity(StrEnum):
    CRITICAL = "critical"
    WARNING = "warning"


class AlertState(StrEnum):
    FIRING = "firing"
    RECOVERED = "recovered"


class AlertRule(BaseModel, frozen=True):
    """One kind of problem, in wording that holds for every property."""

    code: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    severity: AlertSeverity
    reason: str
    action: str


class SourceAlert(BaseModel):
    environment: str
    severity: AlertSeverity
    state: AlertState = AlertState.FIRING
    connector: str
    source: str
    code: str
    timestamp: datetime
    correlation_id: str | None = None
    reason: str
    detail: str | None = None
    fallback: str
    action: str
    occurrences: int = 1

    def text(self) -> str:
        label = "RECOVERED" if self.state is AlertState.RECOVERED else self.severity.upper()
        detail = f" ({self.detail})" if self.detail else ""
        return (
            f"[{label}] {self.environment} | {self.connector} | {self.source} | {self.code}\n"
            f"{self.reason}{detail}\n"
            f"Fallback: {self.fallback}\n"
            f"Do: {self.action}\n"
            f"Seen {self.occurrences} time(s), last at {self.timestamp.isoformat()}, "
            f"correlation {self.correlation_id or 'none'}"
        )


class Notifier(Protocol):
    def send(self, alerts: Sequence[SourceAlert]) -> None:
        """Deliver the alerts, or raise."""


class WebhookNotifier:
    """Posts alerts as one ``{"text": ...}`` message."""

    def __init__(self, url: str, *, timeout_seconds: float = 5.0, opener: Any = None) -> None:
        self._url = url
        self._timeout = timeout_seconds
        self._open = opener or urllib.request.urlopen

    def send(self, alerts: Sequence[SourceAlert]) -> None:
        body = json.dumps({"text": "\n\n".join(alert.text() for alert in alerts)}).encode()
        request = urllib.request.Request(
            self._url, data=body, headers={"Content-Type": "application/json"}
        )
        with self._open(request, timeout=self._timeout) as response:
            response.read()


class _Firing:
    """One problem: its latest alert, what built up unsent, and when it was last sent."""

    def __init__(self, now: float) -> None:
        self.alert: SourceAlert | None = None
        self.pending = 0
        self.pending_since = now
        self.sent_at: float | None = None
        #: Whether people were told, and not yet told it is over.
        self.announced = False


class SourceMonitor:
    def __init__(
        self,
        *,
        environment: str,
        notifiers: Iterable[Notifier] = (),
        repeat_seconds: float = 3600.0,
        digest_seconds: float = 900.0,
        unsure_rate: float = 0.5,
        unsure_window: int = 50,
        unsure_minimum: int = 20,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        background: bool = True,
    ) -> None:
        self.environment = environment
        self._notifiers = list(notifiers)
        self._repeat = repeat_seconds
        self._digest = digest_seconds
        self._unsure_rate = unsure_rate
        self._unsure_window = unsure_window
        self._unsure_minimum = unsure_minimum
        self._clock = clock
        self._sleep = sleep
        self._background = background
        self._lock = threading.Lock()
        self._firing: dict[tuple[str, str, str], _Firing] = {}
        self._counts: dict[str, Counter[str]] = {}
        self._rates: dict[str, dict[str, tuple[str, str]]] = {}
        self._states: dict[str, dict[str, str]] = {}
        self._latency: dict[str, dict[str, deque[float]]] = {}
        self._recent: dict[str, deque[bool]] = {}
        self._outbox: queue.Queue[list[SourceAlert]] = queue.Queue(maxsize=100)
        self._worker: threading.Thread | None = None

    # --- what connectors report ---------------------------------------------------

    def alert(
        self,
        rule: AlertRule,
        *,
        connector: str,
        source: str,
        fallback: str,
        detail: str | None = None,
    ) -> None:
        """Report a problem. Logged each time; sent as its severity says."""
        try:
            alert = SourceAlert(
                environment=self.environment,
                severity=rule.severity,
                connector=connector,
                source=source,
                code=rule.code,
                timestamp=datetime.now(UTC),
                correlation_id=current_trace_id(),
                reason=rule.reason,
                detail=detail if detail and _SAFE_DETAIL.fullmatch(detail) else None,
                fallback=fallback,
                action=rule.action,
            )
            _log(alert)
            with self._lock:
                self._count(connector, f"alert.{rule.code}")
                now = self._clock()
                key = (connector, source, rule.code)
                firing = self._firing.setdefault(key, _Firing(now))
                if firing.pending == 0:
                    firing.pending_since = now
                firing.pending += 1
                firing.alert = alert
                due = self._take_due(now, only=key)
            self._enqueue(due)
        except Exception as exc:
            _not_reported(exc)

    def recovered(self, *, connector: str, source: str, codes: Iterable[str]) -> None:
        """The source works again: end these alerts, and say so if they were sent."""
        try:
            ended: list[SourceAlert] = []
            with self._lock:
                for code in codes:
                    firing = self._firing.get((connector, source, code))
                    if firing is None or firing.alert is None:
                        continue
                    alert = firing.alert.model_copy(
                        update={
                            "state": AlertState.RECOVERED,
                            "timestamp": datetime.now(UTC),
                            "correlation_id": current_trace_id(),
                            "reason": "The source is answering normally again. It had reported: "
                            + firing.alert.reason,
                            "detail": None,
                            "fallback": "No longer needed.",
                            "action": "None, unless it keeps coming back.",
                            "occurrences": max(firing.pending, 1),
                        }
                    )
                    _log(alert)
                    if firing.announced:
                        ended.append(alert)
                    # When it was last sent is kept, so a source that comes and goes
                    # is still reported at most once per repeat period.
                    firing.alert, firing.pending, firing.announced = None, 0, False
            if ended:
                self._enqueue(ended)
        except Exception as exc:
            _not_reported(exc)

    def define_rates(self, connector: str, rates: Mapping[str, tuple[str, str]]) -> None:
        """Name the connector's rates, each as the count it is of and the count it is out of.

        ``lookup`` keeps the count ``lookups``; every other count is the connector's own."""
        with self._lock:
            self._rates[connector] = dict(rates)

    def count(self, connector: str, name: str, amount: int = 1) -> None:
        with self._lock:
            self._count(connector, name, amount)

    def state(self, connector: str, name: str, value: str) -> None:
        with self._lock:
            self._states.setdefault(connector, {})[name] = value

    def latency(self, connector: str, source: str, seconds: float) -> None:
        with self._lock:
            self._latency.setdefault(connector, {}).setdefault(source, deque(maxlen=200)).append(
                seconds
            )

    def lookup(self, connector: str, *, unsure: bool) -> bool | None:
        """Count a finished lookup; whether too many recent ones were unsure.

        None until there are enough lookups to say."""
        with self._lock:
            self._count(connector, "lookups")
            recent = self._recent.setdefault(connector, deque(maxlen=self._unsure_window))
            recent.append(unsure)
            if len(recent) < self._unsure_minimum:
                return None
            return sum(recent) / len(recent) >= self._unsure_rate

    # --- what is read back -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Each connector's counts, rates, latencies, states and firing alerts."""
        with self._lock:
            return {
                connector: {
                    "counts": dict(sorted(counts.items())),
                    "rates": {
                        name: round(counts[part] / counts[whole], 4) if counts[whole] else None
                        for name, (part, whole) in self._rates.get(connector, {}).items()
                    },
                    "latency_seconds": {
                        source: _latency(list(samples))
                        for source, samples in self._latency.get(connector, {}).items()
                    },
                    "states": dict(self._states.get(connector, {})),
                    "open_alerts": sorted(
                        code
                        for (name, _, code), firing in self._firing.items()
                        if name == connector and firing.alert is not None
                    ),
                }
                for connector, counts in self._counts.items()
            }

    # --- sending -----------------------------------------------------------------

    def flush(self) -> None:
        """Queue every alert now due, and send what is queued, on this thread."""
        with self._lock:
            due = self._take_due(self._clock())
        self._enqueue(due, start=False)
        while True:
            try:
                self._send(self._outbox.get_nowait())
            except queue.Empty:
                return

    def _take_due(
        self, now: float, *, only: tuple[str, str, str] | None = None
    ) -> list[SourceAlert]:
        due = []
        for key, firing in self._firing.items():
            if firing.alert is None or not firing.pending or (only and key != only):
                continue
            repeat = firing.sent_at is None or now - firing.sent_at >= self._repeat
            waited = (
                firing.alert.severity is AlertSeverity.CRITICAL
                or now - firing.pending_since >= self._digest
            )
            if repeat and waited:
                due.append(firing.alert.model_copy(update={"occurrences": firing.pending}))
                firing.pending = 0
                firing.sent_at = now
                firing.announced = True
        return due

    def _enqueue(self, alerts: list[SourceAlert], *, start: bool = True) -> None:
        if not self._notifiers:
            return
        if alerts:
            try:
                self._outbox.put_nowait(alerts)
            except queue.Full:
                LOGGER.error("source alerts not sent: too many are waiting")
        if start and self._background:
            self._start_worker()

    def _start_worker(self) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="source-alerts", daemon=True)
                self._worker.start()

    def _run(self) -> None:
        while True:
            try:
                self._send(self._outbox.get(timeout=min(self._digest, 30.0)))
            except queue.Empty:
                pass
            try:
                self.flush()
            except Exception as exc:
                _not_reported(exc)

    def _send(self, alerts: list[SourceAlert]) -> None:
        for notifier in self._notifiers:
            for attempt in range(1, _SEND_ATTEMPTS + 1):
                try:
                    notifier.send(alerts)
                    break
                except Exception as exc:
                    # Only the error's type: its message can carry the webhook's address.
                    LOGGER.warning(
                        "source alert not sent, attempt %d of %d: %s",
                        attempt,
                        _SEND_ATTEMPTS,
                        type(exc).__name__,
                    )
                    if attempt < _SEND_ATTEMPTS:
                        self._sleep(2.0**attempt)

    def _count(self, connector: str, name: str, amount: int = 1) -> None:
        self._counts.setdefault(connector, Counter())[name] += amount


_shared: SourceMonitor | None = None
_shared_lock = threading.Lock()


def get_source_monitor(settings: TitleMCPSettings | None = None) -> SourceMonitor:
    """The server's one monitor, made from the settings the first caller has."""
    global _shared
    with _shared_lock:
        if _shared is None:
            settings = settings or get_settings()
            url = secret_value(settings.alert_webhook_url)
            if url and not url.startswith(("https://", "http://")):
                LOGGER.error("TITLE_MCP_ALERT_WEBHOOK_URL isn't a web address; alerts are logged")
                url = None
            _shared = SourceMonitor(
                environment=settings.environment,
                notifiers=[WebhookNotifier(url)] if url else [],
                repeat_seconds=settings.alert_repeat_minutes * 60,
                digest_seconds=settings.alert_digest_minutes * 60,
                unsure_rate=settings.alert_unsure_rate,
                unsure_window=settings.alert_unsure_window,
                unsure_minimum=min(settings.alert_unsure_minimum, settings.alert_unsure_window),
            )
        return _shared


def _log(alert: SourceAlert) -> None:
    # The fields are in the message too: plain-text logs drop the extras.
    level = (
        logging.INFO
        if alert.state is AlertState.RECOVERED
        else logging.ERROR
        if alert.severity is AlertSeverity.CRITICAL
        else logging.WARNING
    )
    LOGGER.log(
        level,
        "source alert %s severity=%s code=%s connector=%s source=%r environment=%s correlation=%s",
        alert.state,
        alert.severity,
        alert.code,
        alert.connector,
        alert.source,
        alert.environment,
        alert.correlation_id,
        extra={"source_alert": alert.model_dump(mode="json")},
    )


def _not_reported(exc: Exception) -> None:
    LOGGER.error("source alert could not be handled: %s", type(exc).__name__)


def _latency(samples: list[float]) -> dict[str, float | int]:
    ordered = sorted(samples)
    return {
        "samples": len(ordered),
        "p50": round(ordered[(len(ordered) - 1) // 2], 3),
        "p95": round(ordered[int((len(ordered) - 1) * 0.95)], 3),
        "max": round(ordered[-1], 3),
    }
