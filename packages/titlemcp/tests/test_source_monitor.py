from __future__ import annotations

import io
import json
import threading
import unittest

from pydantic import SecretStr

from title_mcp.observability import AlertRule, AlertSeverity, SourceMonitor, source_monitor
from title_mcp.observability.source_monitor import WebhookNotifier, get_source_monitor
from title_mcp.settings import TitleMCPSettings

DOWN = AlertRule(code="down", severity=AlertSeverity.CRITICAL, reason="It is down.", action="Look.")
SLOW = AlertRule(code="slow", severity=AlertSeverity.WARNING, reason="It is slow.", action="Wait.")
WHERE = {"connector": "sample", "source": "Sample source"}


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class _Outbox:
    def __init__(self, fail_times: int = 0) -> None:
        self.messages, self.fail_times = [], fail_times
        self.sent = threading.Event()

    def send(self, alerts) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise OSError("https://hooks.example/secret-path")
        self.messages.append(list(alerts))
        self.sent.set()


class SourceMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock, self.outbox = _Clock(), _Outbox()
        self.monitor = self.make(self.outbox)

    def make(self, outbox, **options) -> SourceMonitor:
        return SourceMonitor(
            environment="staging",
            notifiers=[outbox],
            clock=self.clock,
            sleep=lambda seconds: None,
            background=False,
            **options,
        )

    def alert(self, rule=DOWN, **changes) -> None:
        self.monitor.alert(rule, **{**WHERE, "fallback": "Snapshot used.", **changes})

    def codes(self) -> list[list[tuple[str, str, int]]]:
        self.monitor.flush()
        return [[(a.code, a.state, a.occurrences) for a in m] for m in self.outbox.messages]

    def test_a_critical_alert_is_sent_once_then_repeated_hourly_with_a_count(self) -> None:
        for _ in range(5):
            self.alert()
        self.assertEqual(self.codes(), [[("down", "firing", 1)]])
        self.clock.now = 3600
        self.assertEqual(self.codes()[1:], [[("down", "firing", 4)]])

    def test_warnings_are_gathered_into_one_message(self) -> None:
        self.alert(SLOW)
        self.alert(SLOW)
        self.alert(SLOW.model_copy(update={"code": "slower"}))
        self.assertEqual(self.codes(), [])
        self.clock.now = 900
        self.assertEqual(self.codes(), [[("slow", "firing", 2), ("slower", "firing", 1)]])

    def test_recovery_is_only_sent_for_what_was_sent(self) -> None:
        self.alert()
        self.alert(SLOW)
        self.monitor.recovered(**WHERE, codes=["down", "slow"])
        self.monitor.recovered(**WHERE, codes=["down", "slow"])

        self.assertEqual(self.codes()[1:], [[("down", "recovered", 1)]])
        self.assertEqual(self.monitor.snapshot()["sample"]["open_alerts"], [])

    def test_a_source_that_comes_and_goes_is_not_repeated(self) -> None:
        for _ in range(10):
            self.alert()
            self.monitor.recovered(**WHERE, codes=["down"])
        self.assertEqual(len(self.codes()), 2)

    def test_an_alert_has_what_is_needed_to_act_on_it(self) -> None:
        self.alert(detail="HTTP 403")
        self.monitor.flush()
        text = self.outbox.messages[0][0].text()
        for part in ("CRITICAL", "staging", "sample", "Sample source", "down", "HTTP 403"):
            self.assertIn(part, text)
        for part in ("Snapshot used.", "Look.", "correlation"):
            self.assertIn(part, text)

    def test_a_detail_that_could_identify_something_is_dropped(self) -> None:
        for detail in ("1008350041", "350 5th Ave", "HTTP 403 for lot 41", "<td>5</td>", "$5.00"):
            self.alert(SLOW, detail=detail)
            self.assertIsNone(self.monitor._firing[(*WHERE.values(), "slow")].alert.detail)

    def test_failed_sending_is_retried_and_never_raises_or_logs_the_address(self) -> None:
        self.outbox = _Outbox(fail_times=1)
        self.monitor = self.make(self.outbox)
        self.alert()
        with self.assertLogs("title_mcp.sources.monitor", level="WARNING") as logs:
            self.monitor.flush()
        self.assertEqual(len(self.outbox.messages), 1)
        self.assertNotIn("secret-path", " ".join(logs.output))

        self.monitor = self.make(_Outbox(fail_times=99))
        self.alert()
        with self.assertLogs("title_mcp.sources.monitor", level="WARNING"):
            self.monitor.flush()

    def test_sending_happens_on_another_thread(self) -> None:
        monitor = SourceMonitor(environment="test", notifiers=[self.outbox])
        monitor.alert(DOWN, **WHERE, fallback="None.")
        self.assertTrue(self.outbox.sent.wait(5))

    def test_the_share_of_unsure_lookups_is_judged_over_a_window(self) -> None:
        monitor = self.make(self.outbox, unsure_rate=0.5, unsure_window=4, unsure_minimum=4)
        answers = [monitor.lookup("sample", unsure=u) for u in (True, True, True, False)]
        self.assertEqual(answers, [None, None, None, True])
        self.assertTrue(monitor.lookup("sample", unsure=False))
        self.assertFalse(monitor.lookup("sample", unsure=False))

    def test_counts_and_latency_are_reported(self) -> None:
        self.monitor.lookup("sample", unsure=False)
        for seconds in (1.0, 2.0, 3.0):
            self.monitor.latency("sample", "Sample source", seconds)
        found = self.monitor.snapshot()["sample"]
        self.assertEqual(found["counts"], {"lookups": 1})
        self.assertEqual(found["rates"], {})
        self.assertEqual(found["latency_seconds"]["Sample source"]["p50"], 2.0)

    def test_each_connector_defines_its_own_rates(self) -> None:
        self.monitor.define_rates("sample", {"cached": ("hits", "reads"), "late": ("late", "due")})
        self.monitor.define_rates("other", {"empty": ("empty", "lookups")})
        self.monitor.count("sample", "reads", 4)
        self.monitor.count("sample", "hits", 3)
        self.monitor.lookup("other", unsure=False)

        found = self.monitor.snapshot()
        # Nothing was due, so how much was late isn't known; it isn't zero.
        self.assertEqual(found["sample"]["rates"], {"cached": 0.75, "late": None})
        self.assertEqual(found["other"]["rates"], {"empty": 0.0})


class WebhookTests(unittest.TestCase):
    def test_it_posts_one_text_message(self) -> None:
        sent = []

        def opener(request, timeout):
            sent.append((request.full_url, json.loads(request.data)))
            return io.BytesIO(b"ok")

        monitor = SourceMonitor(
            environment="test",
            notifiers=[WebhookNotifier("https://hooks.example/x", opener=opener)],
            background=False,
        )
        monitor.alert(DOWN, **WHERE, fallback="None.")
        monitor.flush()

        [(url, body)] = sent
        self.assertEqual((url, list(body)), ("https://hooks.example/x", ["text"]))

    def test_the_servers_monitor_is_shared_and_a_bad_address_is_ignored(self) -> None:
        kept, source_monitor._shared = source_monitor._shared, None
        try:
            settings = TitleMCPSettings(_env_file=None, alert_webhook_url=SecretStr("file:///x"))
            with self.assertLogs("title_mcp.sources.monitor", level="ERROR") as logs:
                monitor = get_source_monitor(settings)
            self.assertIs(get_source_monitor(settings), monitor)
            self.assertEqual(monitor._notifiers, [])
            self.assertNotIn("file:///x", " ".join(logs.output))
        finally:
            source_monitor._shared = kept


if __name__ == "__main__":
    unittest.main()
