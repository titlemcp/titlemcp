"""Limits, paging, alerts and counts, with nothing about a property leaving in them."""

from __future__ import annotations

import json
import threading
import unittest
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from urllib.error import HTTPError

from nyc_fakes import FakeGeoSearch, FakeOpenData, FakePortal, feature, pluto_rows
from test_connector import (
    BROOKLYN,
    CHARGES,
    MANHATTAN,
    QUEENS,
    account,
    connector,
    read,
)
from titlemcp_us_ny_tax import connector as connector_module
from titlemcp_us_ny_tax.alerts import RULES
from titlemcp_us_ny_tax.bbl import Borough, parse_bbl
from titlemcp_us_ny_tax.clients import PAGE_ROWS, OpenDataClient, OpenDataError
from titlemcp_us_ny_tax.connector import SOURCE_ID, shared_portal
from titlemcp_us_ny_tax.gate import SourceBusy, SourceGate, SourcePaused, retry_after_seconds
from titlemcp_us_ny_tax.portal import (
    PortalBlocked,
    PortalDiscrepancy,
    PortalError,
    PortalMismatch,
    PortalPaused,
    PortalThrottled,
    PortalUnreadable,
)

from title_mcp.observability import AlertSeverity, SourceMonitor
from title_mcp.settings import TitleMCPSettings
from title_mcp.sources import SourceResultStatus


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Outbox:
    def __init__(self, *, fail: bool = False) -> None:
        self.alerts, self.fail, self.tries = [], fail, 0

    def send(self, alerts) -> None:
        self.tries += 1
        if self.fail:
            raise OSError("webhook down")
        self.alerts.extend(alerts)

    @property
    def codes(self) -> list[str]:
        return [alert.code for alert in self.alerts]


def monitored(*, fail: bool = False) -> tuple[SourceMonitor, _Outbox, _Clock]:
    outbox, clock = _Outbox(fail=fail), _Clock()
    monitor = SourceMonitor(
        environment="test", notifiers=[outbox], clock=clock, sleep=clock.sleep, background=False
    )
    return monitor, outbox, clock


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()

    def gate(self, **options) -> SourceGate:
        return SourceGate(clock=self.clock, sleep=self.clock.sleep, **options)

    def test_it_opens_after_failures_in_a_row_then_allows_a_trial(self) -> None:
        gate = self.gate(failure_threshold=2, cooldown_seconds=300)
        gate.failed()
        gate.succeeded()
        gate.failed()
        self.assertEqual(gate.state, "closed")
        gate.failed()
        with self.assertRaises(SourcePaused), gate.turn():
            pass
        self.clock.now += 300
        self.assertEqual(gate.state, "half_open")
        gate.failed()
        self.assertEqual(gate.state, "open")
        self.clock.now += 300
        gate.succeeded()
        self.assertEqual(gate.state, "closed")

    def test_a_late_success_does_not_end_a_pause(self) -> None:
        gate = self.gate()
        gate.pause(100)
        gate.succeeded()
        self.assertEqual(gate.state, "open")

    def test_only_so_many_run_at_once(self) -> None:
        gate = SourceGate(concurrency=1, wait_seconds=0.01)
        inside, leave = threading.Event(), threading.Event()

        def hold() -> None:
            with gate.turn():
                inside.set()
                leave.wait(5)

        thread = threading.Thread(target=hold)
        thread.start()
        inside.wait(5)
        with self.assertRaises(SourceBusy), gate.turn():
            pass
        leave.set()
        thread.join(5)
        with gate.turn():
            pass

    def test_retry_after_is_read_as_seconds_or_a_date(self) -> None:
        soon = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
        self.assertEqual(retry_after_seconds({"Retry-After": "30"}), 30)
        self.assertAlmostEqual(retry_after_seconds({"Retry-After": soon}), 120, delta=5)
        for value in ({}, {"Retry-After": "later"}, None):
            self.assertIsNone(retry_after_seconds(value))

    def test_connectors_share_one_portal_client(self) -> None:
        kept, connector_module._shared_portal = connector_module._shared_portal, None
        try:
            settings = TitleMCPSettings(_env_file=None)
            self.assertIs(shared_portal(settings), shared_portal(settings))
        finally:
            connector_module._shared_portal = kept


class PagingTests(unittest.TestCase):
    LOT = parse_bbl("3999910012")

    def test_every_page_is_read(self) -> None:
        units = [
            {"condo_number": "9", "unit_bbl": str(n), "unit_designation": str(n)}
            for n in range(PAGE_ROWS + 3)
        ]
        client = FakeOpenData(units=units).client()

        self.assertEqual(len(client.condo_units(Borough.BROOKLYN, "9")), PAGE_ROWS + 3)

    def test_too_many_rows_or_a_failed_page_is_an_error_not_a_short_list(self) -> None:
        full = [{"parid": self.LOT.id}] * PAGE_ROWS

        def second_page_fails(url: str):
            if "offset=0" in url:
                return full
            raise OSError("down")

        for fetch in (lambda url: full, second_page_fails):
            with self.assertRaises(OpenDataError):
                OpenDataClient(fetch=fetch).charges(self.LOT, date(2026, 11, 15))

    def test_another_lots_rows_are_refused(self) -> None:
        client = OpenDataClient(fetch=lambda url: [{"parid": "3999910013"}])
        with self.assertRaises(OpenDataError):
            client.charges(self.LOT, date(2026, 11, 15))

    def test_open_data_waits_when_asked_to(self) -> None:
        calls = []

        def busy(url: str):
            calls.append(url)
            raise HTTPError(url, 429, "busy", {"Retry-After": "60"}, None)

        client = OpenDataClient(fetch=busy)
        for _ in range(2):
            with self.assertRaises(OpenDataError):
                client.latest_extract()
        self.assertEqual(len(calls), 1)


class AlertTests(unittest.IsolatedAsyncioTestCase):
    async def failing(self, error: PortalError, **portal_state):
        monitor, outbox, clock = monitored()
        portal = FakePortal(error=error)
        for name, value in portal_state.items():
            setattr(portal, name, value)
        result, record = await read(connector(portal=portal, monitor=monitor), QUEENS, "4999930056")
        monitor.flush()
        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(record["source_specific"]["balance_basis"], "quarterly_snapshot")
        return monitor, outbox, clock

    async def test_critical_portal_problems_are_sent_at_once(self) -> None:
        for error, code in (
            (PortalMismatch("x"), "wrong_lot_returned"),
            (PortalDiscrepancy("x"), "totals_do_not_reconcile"),
            (PortalUnreadable("x"), "unexpected_page"),
            (PortalBlocked("x", detail="HTTP 403"), "portal_blocked"),
        ):
            with self.subTest(code=code):
                _, outbox, _ = await self.failing(error)
                self.assertEqual(outbox.codes, [code])
                self.assertIs(outbox.alerts[0].severity, AlertSeverity.CRITICAL)
                self.assertIn("snapshot", outbox.alerts[0].fallback)

    async def test_a_single_429_waits_and_a_repeated_one_is_critical(self) -> None:
        _, once, _ = await self.failing(PortalThrottled("x"), throttles=1)
        _, again, _ = await self.failing(PortalThrottled("x"), throttles=2)

        self.assertEqual(once.codes, [])
        self.assertEqual(again.codes, ["portal_rate_limited"])

    async def test_warnings_go_out_together_later(self) -> None:
        monitor, outbox, clock = await self.failing(PortalError("x", detail="URLError"))
        self.assertEqual(outbox.codes, [])
        clock.now += 901
        monitor.flush()
        self.assertCountEqual(outbox.codes, ["portal_unavailable", "snapshot_fallback"])

    async def test_the_breaker_opening_is_critical_and_a_pause_is_not_sent_again(self) -> None:
        monitor, outbox, _ = monitored()
        portal = FakePortal(error=PortalError("down"))
        portal.gate.pause(1000)
        c = connector(portal=portal, monitor=monitor)
        await read(c, QUEENS, "4999930056")
        portal._error = PortalPaused("stopped")
        await read(c, QUEENS, "4999930056")
        monitor.flush()

        self.assertEqual(outbox.codes, ["circuit_open"])
        self.assertEqual(monitor.snapshot()[SOURCE_ID]["states"], {"portal_circuit": "open"})

    async def test_recovery_is_sent_once_the_portal_answers(self) -> None:
        monitor, outbox, _ = monitored()
        portal = FakePortal(error=PortalBlocked("challenge"))
        c = connector(portal=portal, monitor=monitor)
        await read(c, QUEENS, "4999930056")
        portal._error = None
        portal._account = account("balance_paid_in_full.html", "payhist_semiannual.html")
        await read(c, QUEENS, "4999930056")
        await read(c, QUEENS, "4999930056")
        monitor.flush()

        self.assertEqual(
            [(a.code, a.state) for a in outbox.alerts],
            [("portal_blocked", "firing"), ("portal_blocked", "recovered")],
        )

    async def test_a_possible_false_paid_is_critical_and_returned_as_unknown(self) -> None:
        monitor, outbox, _ = monitored()
        c = connector(
            portal=FakePortal(account("balance_paid_in_full.html", "payhist_none.html")),
            monitor=monitor,
        )

        result, record = await read(c, QUEENS, "4999930056")
        monitor.flush()

        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["total_balance"])
        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(outbox.codes, ["possible_false_paid"])

    async def test_a_payments_failure_keeps_the_balance_and_is_partial(self) -> None:
        monitor, outbox, _ = monitored()
        reading = account("esb_balance.html")
        reading.payments_error = "wrong_lot_returned"

        result, record = await read(
            connector(portal=FakePortal(reading), monitor=monitor), MANHATTAN, "1008350041"
        )
        monitor.flush()

        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(record["source_specific"]["portal_stated_total"], "27293330.76")
        self.assertEqual(float(record["total_balance"]), 27293330.76)
        self.assertEqual(record["payments"], [])
        self.assertEqual(outbox.codes, ["wrong_lot_returned"])
        self.assertIn("payments_unavailable", monitor.snapshot()[SOURCE_ID]["open_alerts"])

    async def test_a_lookup_works_when_alerts_cannot_be_sent(self) -> None:
        monitor, outbox, _ = monitored(fail=True)
        with self.assertLogs("title_mcp.sources.monitor", level="WARNING"):
            result, _ = await read(
                connector(portal=FakePortal(error=PortalBlocked("x")), monitor=monitor),
                QUEENS,
                "4999930056",
            )
            monitor.flush()

        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(outbox.tries, 3)

    async def test_an_unexpected_error_is_a_failed_result_without_its_message(self) -> None:
        monitor, outbox, _ = monitored()
        portal = FakePortal()
        portal.account = lambda bbl: {}["lot 3999910012"]
        with self.assertLogs(level="INFO") as logs:
            result, _ = await read(
                connector(portal=portal, monitor=monitor), BROOKLYN, "3999910012"
            )
        monitor.flush()

        self.assertIs(result.status, SourceResultStatus.FAILED)
        self.assertEqual((outbox.codes, outbox.alerts[0].detail), (["lookup_error"], "KeyError"))
        self.assertNotIn("3999910012", " ".join(str(vars(r)) for r in logs.records))

    async def test_nothing_about_the_property_is_in_an_alert_a_log_or_a_count(self) -> None:
        monitor, outbox, clock = monitored()
        geo = FakeGeoSearch(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        with self.assertLogs(level="DEBUG") as logs:
            for portal in (
                FakePortal(account("balance_overdue.html", "payhist_none.html")),
                FakePortal(error=PortalMismatch("lot 3999910012", detail="lot 3999910012")),
            ):
                await connector(portal=portal, geo=geo, monitor=monitor).find_tax_status_by_address(
                    BROOKLYN, address="100 Sample Street"
                )
        clock.now += 5000
        monitor.flush()

        self.assertTrue(outbox.alerts)
        said = " ".join(alert.text() + alert.model_dump_json() for alert in outbox.alerts)
        said += " ".join(f"{r.getMessage()} {vars(r)}" for r in logs.records)
        said += json.dumps(monitor.snapshot())
        for private in ("SAMPLE", "3999910012", "99991", "899,348", "899348", "90999", "<td"):
            self.assertNotIn(private, said.upper().replace("<TD", "<td"))

    async def test_an_alert_carries_the_lookups_correlation_id(self) -> None:
        monitor, outbox, _ = monitored()
        result, _ = await read(
            connector(portal=FakePortal(error=PortalBlocked("x")), monitor=monitor),
            QUEENS,
            "4999930056",
        )
        monitor.flush()

        self.assertTrue(result.metadata["correlation_id"])
        self.assertEqual(outbox.alerts[0].correlation_id, result.metadata["correlation_id"])

    async def test_each_answer_says_how_fresh_it_is(self) -> None:
        live, _ = await read(
            connector(portal=FakePortal(account("esb_balance.html", "esb_payhist.html"))),
            MANHATTAN,
            "1008350041",
        )
        off, _ = await read(connector(enabled=False), QUEENS, "4999930056")
        nothing, _ = await read(connector(), BROOKLYN, "3999990001")

        self.assertEqual(live.metadata["freshness"]["balance_basis"], "live_portal")
        self.assertEqual(live.metadata["freshness"]["live_data_current_as_of"], "2026-12-29")
        self.assertEqual(off.metadata["freshness"]["balance_basis"], "quarterly_snapshot")
        self.assertEqual(off.metadata["freshness"]["snapshot_age_days"], 45)
        self.assertIsNone(nothing.metadata["freshness"]["balance_basis"])

    async def test_an_old_snapshot_and_a_missing_date_are_reported(self) -> None:
        for extract, code in ((date(2026, 1, 15), "stale_data"), (None, "missing_source_date")):
            monitor, _, _ = monitored()
            data = FakeOpenData(charges=CHARGES, pluto=pluto_rows(), extract=extract)
            result, _ = await read(
                connector(
                    portal=FakePortal(account("balance_charge_only.html", "payhist_none.html")),
                    open_data=data,
                    monitor=monitor,
                ),
                QUEENS,
                "4999930056",
            )
            with self.subTest(code=code):
                self.assertIn(code, monitor.snapshot()[SOURCE_ID]["open_alerts"])
        self.assertIs(result.status, SourceResultStatus.PARTIAL)

    async def test_lookups_are_counted(self) -> None:
        monitor, _, _ = monitored()
        good = FakePortal(account("esb_balance.html", "esb_payhist.html"))
        await read(connector(portal=good, monitor=monitor), MANHATTAN, "1008350041")
        await read(
            connector(portal=FakePortal(error=PortalDiscrepancy("x")), monitor=monitor),
            QUEENS,
            "4999930056",
        )

        counted = monitor.snapshot()[SOURCE_ID]
        self.assertEqual(counted["counts"]["lookups"], 2)
        self.assertEqual(counted["counts"]["reconciliation_failures"], 1)
        self.assertEqual(
            counted["rates"],
            {"live_success": 0.5, "partial": 0.5, "unknown": 0.0, "snapshot_fallback": 0.5},
        )

    async def test_a_block_on_the_payments_page_is_counted_and_opens_the_breaker(self) -> None:
        monitor, outbox, _ = monitored()
        reading = account("esb_balance.html")
        reading.payments_error, reading.payments_error_detail = "portal_blocked", "HTTP 403"
        portal = FakePortal(reading)
        portal.gate.pause(1000)

        await read(connector(portal=portal, monitor=monitor), MANHATTAN, "1008350041")
        monitor.flush()

        self.assertEqual(outbox.codes, ["portal_blocked", "circuit_open"])
        self.assertTrue(all("live balance was returned" in a.fallback for a in outbox.alerts))
        self.assertEqual(monitor.snapshot()[SOURCE_ID]["counts"]["portal_blocked"], 1)

    async def test_many_unsure_lookups_are_a_warning_unless_live_is_switched_off(self) -> None:
        for enabled in (True, False):
            monitor, _, _ = monitored()
            c = connector(
                portal=FakePortal(error=PortalPaused("x")), enabled=enabled, monitor=monitor
            )
            for _ in range(20):
                await read(c, QUEENS, "4999930056")
            found = "unsure_rate_high" in monitor.snapshot()[SOURCE_ID]["open_alerts"]
            self.assertIs(found, enabled)

    def test_every_rule_is_complete(self) -> None:
        for code, rule in RULES.items():
            self.assertEqual(rule.code, code)
            self.assertTrue(rule.reason and rule.action)


if __name__ == "__main__":
    unittest.main()
