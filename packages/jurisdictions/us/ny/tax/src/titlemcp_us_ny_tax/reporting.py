"""What the connector tells the server's ``SourceMonitor``: its alerts, counts and rates.

The connector says what happened in a lookup; this decides which alerts that
raises or ends and which counts it adds to. Nothing here changes an answer.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from title_mcp.observability import SourceMonitor
from title_mcp.sources import SourceResult, SourceResultStatus
from titlemcp_us_ny_tax.alerts import PORTAL_CODES, RULES
from titlemcp_us_ny_tax.mapping import Issue
from titlemcp_us_ny_tax.portal import (
    PortalAccount,
    PortalBlocked,
    PortalClient,
    PortalDiscrepancy,
    PortalError,
    PortalPaused,
    PortalThrottled,
    PortalUnreadable,
)
from titlemcp_us_ny_tax.resolver import ResolutionOutcome

LOOKUP_SOURCE = "NYC tax lookup"
PORTAL_SOURCE = "NYC Finance property tax portal"
OPEN_DATA_SOURCE = "NYC Open Data property charges"
RESOLVER_SOURCE = "Property resolution"

#: Each rate, as the count it is of and the count it is out of.
RATES = {
    "live_success": ("live_success", "live_attempts"),
    "partial": ("partial", "lookups"),
    "unknown": ("unknown", "lookups"),
    "snapshot_fallback": ("snapshot_fallback", "lookups"),
}
#: Counts kept for problems on a portal page, by the error's code.
_PROBLEM_COUNTS = {
    PortalUnreadable.code: "parsing_failures",
    PortalDiscrepancy.code: "reconciliation_failures",
    PortalBlocked.code: PortalBlocked.code,
    PortalThrottled.code: PortalThrottled.code,
}
#: The portal says its data is a day or two old; past this it is reported as stale.
_PORTAL_STALE_DAYS = 10

_NO_FALLBACK = "None. Nothing uncertain was returned as paid or zero."
_SNAPSHOT_USED = "Quarterly snapshot used, marked as not live."
_BALANCE_KEPT = "The verified live balance was returned without payments."


class LookupReporter:
    def __init__(self, monitor: SourceMonitor, connector: str, *, snapshot_stale_days: int) -> None:
        self._monitor = monitor
        self._connector = connector
        self._snapshot_stale_days = snapshot_stale_days
        monitor.define_rates(connector, RATES)

    # --- the lookup as a whole ----------------------------------------------------

    def finished(self, result: SourceResult, *, live_enabled: bool) -> None:
        """Count the answer, and watch for too many that are partial or unknown."""
        record = result.records[0] if result.records else {}
        partial = result.status is SourceResultStatus.PARTIAL
        unknown = result.status is SourceResultStatus.FAILED or record.get("status") == "unknown"
        if partial:
            self._count("partial")
        if unknown:
            self._count("unknown")
        # With the portal switched off every answer is partial, by choice.
        high = self._monitor.lookup(self._connector, unsure=unknown or (partial and live_enabled))
        if high:
            self._alert("unsure_rate_high", LOOKUP_SOURCE)
        elif high is False:
            self._recovered(LOOKUP_SOURCE, ("unsure_rate_high",))

    def stopped(self, error: Exception) -> None:
        # Only the type: a message or traceback could hold the lot or an amount.
        self._alert("lookup_error", LOOKUP_SOURCE, detail=type(error).__name__)

    def lot_not_resolved(self, outcome: ResolutionOutcome) -> None:
        if outcome is ResolutionOutcome.UNAVAILABLE:
            self._alert("open_data_unavailable", OPEN_DATA_SOURCE)
        elif outcome is ResolutionOutcome.AMBIGUOUS:
            self._alert("ambiguous_property", RESOLVER_SOURCE)

    def no_source_answered(self) -> None:
        self._alert("no_source_answered", PORTAL_SOURCE)

    def answered(
        self,
        issues: Iterable[Issue],
        *,
        portal: PortalAccount | None,
        snapshot_date: date | None,
        today: date,
    ) -> None:
        """Report what was incomplete in the answer, and sources whose data is old."""
        for issue in issues:
            self._alert(issue.value, PORTAL_SOURCE if portal is not None else OPEN_DATA_SOURCE)
        if snapshot_date and (today - snapshot_date).days > self._snapshot_stale_days:
            self._alert("stale_data", OPEN_DATA_SOURCE)
        current = portal.data_current_as_of if portal else None
        if current and (today - current).days > _PORTAL_STALE_DAYS:
            self._alert("stale_data", PORTAL_SOURCE)

    # --- the snapshot ---------------------------------------------------------------

    def snapshot_read(self) -> None:
        self._recovered(OPEN_DATA_SOURCE, ("open_data_unavailable",))

    def snapshot_failed(self) -> None:
        self._alert("open_data_unavailable", OPEN_DATA_SOURCE)

    def snapshot_undated(self) -> None:
        self._alert("missing_source_date", OPEN_DATA_SOURCE)

    # --- the portal -----------------------------------------------------------------

    def live_switched_off(self) -> None:
        self._count("live_switched_off")

    def live_started(self) -> None:
        self._count("live_attempts")

    def live_failed(self, error: PortalError, client: PortalClient, *, has_snapshot: bool) -> None:
        fallback = _SNAPSHOT_USED if has_snapshot else "None available."
        self._portal_problem(error.code, error.detail, client, fallback)
        if has_snapshot:
            self._count("snapshot_fallback")
            self._alert("snapshot_fallback", PORTAL_SOURCE, fallback=fallback)
        self._circuit(client, fallback, stopped_now=not isinstance(error, PortalPaused))

    def live_read(self, account: PortalAccount, client: PortalClient) -> None:
        self._count("live_success")
        if account.read_seconds is not None:
            self._monitor.latency(self._connector, PORTAL_SOURCE, account.read_seconds)
        if account.payments_error is None or client.gate.state == "closed":
            self._recovered(PORTAL_SOURCE, PORTAL_CODES)
        if account.payments_read:
            self._recovered(PORTAL_SOURCE, ("payments_unavailable",))
        elif account.found:
            self._alert("payments_unavailable", PORTAL_SOURCE, fallback=_BALANCE_KEPT)
            if account.payments_error:
                self._portal_problem(
                    account.payments_error, account.payments_error_detail, client, _BALANCE_KEPT
                )
        self._circuit(client, _BALANCE_KEPT, stopped_now=account.payments_error is not None)

    def lot_only_in_snapshot(self) -> None:
        self._alert("unmatched_charges", PORTAL_SOURCE, fallback=_SNAPSHOT_USED)

    def _portal_problem(
        self, code: str, detail: str | None, client: PortalClient, fallback: str
    ) -> None:
        if code == PortalPaused.code:
            return  # Reported when requests stopped.
        if code in _PROBLEM_COUNTS:
            self._count(_PROBLEM_COUNTS[code])
        if code == PortalThrottled.code and client.throttles > 1:
            code = "portal_rate_limited"
        self._alert(code, PORTAL_SOURCE, detail=detail, fallback=fallback)

    def _circuit(self, client: PortalClient, fallback: str, *, stopped_now: bool) -> None:
        state = client.gate.state
        self._monitor.state(self._connector, "portal_circuit", state)
        if state == "open" and stopped_now:
            self._alert("circuit_open", PORTAL_SOURCE, fallback=fallback)

    # --- the monitor ------------------------------------------------------------------

    def _count(self, name: str) -> None:
        self._monitor.count(self._connector, name)

    def _alert(
        self, code: str, source: str, *, detail: str | None = None, fallback: str = _NO_FALLBACK
    ) -> None:
        self._monitor.alert(
            RULES[code],
            connector=self._connector,
            source=source,
            fallback=fallback,
            detail=detail,
        )

    def _recovered(self, source: str, codes: Iterable[str]) -> None:
        self._monitor.recovered(connector=self._connector, source=source, codes=codes)
