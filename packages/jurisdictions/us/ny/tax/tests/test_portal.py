from __future__ import annotations

import io
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs

from titlemcp_us_ny_tax.bbl import parse_bbl
from titlemcp_us_ny_tax.portal import (
    BALANCE_URL,
    PAYMENTS_URL,
    SEARCH_URL,
    USER_AGENT,
    PortalBlocked,
    PortalClient,
    PortalError,
    PortalMismatch,
    form_fields,
    parse_balance,
    parse_data_current,
    parse_payments,
    session_index,
    table_rows,
)

PORTAL = Path(__file__).resolve().parent / "fixtures" / "portal"


def page(name: str) -> str:
    return (PORTAL / name).read_text()


def table_total(name: str) -> Decimal:
    [total] = [
        row for row in table_rows(page(name), "Account Balance Details") if row[0] == "Total:"
    ]
    return Decimal(total[-1].replace(",", ""))


class BalancePageTests(unittest.TestCase):
    def test_the_public_example_matches_what_the_portal_showed(self) -> None:
        # Manhattan block 835 lot 41, read by hand on the portal on December 30, 2026.
        balance = parse_balance(page("esb_balance.html"))

        self.assertEqual((balance.borough_name, balance.block, balance.lot), ("MANHATTAN", 835, 41))
        self.assertEqual(balance.balance_as_of, date(2026, 12, 30))
        self.assertEqual(sum(line.total for line in balance.lines), Decimal("27293330.76"))
        [tax] = [line for line in balance.lines if line.is_tax]
        self.assertEqual((tax.due_on, tax.charge), (date(2027, 1, 1), Decimal("26762973.68")))
        self.assertEqual(
            sorted(
                (line.charge_type, line.account_id, line.total)
                for line in balance.lines
                if not line.is_tax
            ),
            [
                ("BID", "39003", Decimal("526734.12")),
                ("FIRE", "48552", Decimal("315.00")),
                ("FIRE", "49008", Decimal("315.00")),
                ("FIRE", "50041", Decimal("2902.96")),
                ("SIGN", "41013", Decimal("45.00")),
                ("SIGN", "41014", Decimal("45.00")),
            ],
        )
        self.assertIn("Payments made today are not reflected in the balances above.", balance.notes)
        self.assertIsNone(balance.paid_in_full_as_of)

    def test_each_line_adds_up_to_the_pages_own_total(self) -> None:
        for name in (
            "esb_balance.html",
            "balance_overdue.html",
            "balance_upcoming_discount.html",
            "balance_charge_only.html",
            "balance_condo_billing_lot.html",
            "balance_condo_unit.html",
        ):
            with self.subTest(name=name):
                balance = parse_balance(page(name))
                self.assertEqual(sum(line.total for line in balance.lines), table_total(name))
                for line in balance.lines:
                    self.assertEqual(
                        line.charge + line.discount + line.interest + line.fees, line.total
                    )

    def test_interest_fees_and_discounts_are_kept_apart(self) -> None:
        overdue = parse_balance(page("balance_overdue.html"))
        self.assertGreater(sum(line.interest for line in overdue.lines), 0)
        self.assertGreater(sum(line.fees for line in overdue.lines), 0)
        upcoming = parse_balance(page("balance_upcoming_discount.html"))
        self.assertLess(sum(line.discount for line in upcoming.lines), 0)

    def test_paid_in_full_is_read_with_its_date(self) -> None:
        balance = parse_balance(page("balance_paid_in_full.html"))

        self.assertEqual(balance.lines, [])
        self.assertEqual(balance.paid_in_full_as_of, date(2026, 12, 30))
        self.assertTrue(balance.shows_account)

    def test_a_page_with_no_lines_and_no_paid_in_full_shows_no_account(self) -> None:
        balance = parse_balance(page("payhist_none.html"))

        self.assertFalse(balance.shows_account)

    def test_the_search_page_says_how_current_the_data_is(self) -> None:
        self.assertEqual(parse_data_current(page("search_not_found.html")), date(2026, 12, 29))


class PaymentPageTests(unittest.TestCase):
    def test_payments_are_read_newest_first_from_the_details_table(self) -> None:
        payments, readable = parse_payments(page("payhist_semiannual.html"))

        self.assertTrue(readable)
        self.assertEqual(len(payments), 14)
        newest = payments[0]
        # Paid in November, credited to the January due date.
        self.assertEqual(
            (newest.paid_on, newest.credited_on), (date(2026, 11, 17), date(2027, 1, 1))
        )
        self.assertEqual(newest.charge_type, "TAX")
        self.assertTrue(all(payment.amount > 0 for payment in payments))
        self.assertEqual(
            [p.paid_on for p in payments], sorted((p.paid_on for p in payments), reverse=True)
        )

    def test_the_public_example_lists_its_payments(self) -> None:
        payments, readable = parse_payments(page("esb_payhist.html"))

        self.assertTrue(readable)
        self.assertEqual(len(payments), 24)
        self.assertEqual(payments[0].paid_on, date(2026, 6, 29))

    def test_no_data_is_a_readable_page_with_no_payments(self) -> None:
        self.assertEqual(parse_payments(page("payhist_none.html")), ([], True))

    def test_an_unrecognized_page_is_not_read_as_no_payments(self) -> None:
        self.assertEqual(parse_payments("<html><body>Maintenance</body></html>"), ([], False))


class _Response(io.BytesIO):
    def __init__(self, body: str, url: str) -> None:
        super().__init__(body.encode())
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()


class _Opener:
    """Plays the portal: disclaimer, search form, a result, and the two datalets."""

    DISCLAIMER = "https://a836-pts-access.nyc.gov/care/Search/Disclaimer.aspx?FromUrl=x"
    DATALET = "https://a836-pts-access.nyc.gov/care/Datalets/Datalet.aspx?sIndex=0&idx=1"

    def __init__(
        self,
        *,
        result: str = "esb_datalet.html",
        balance: str = "esb_balance.html",
        payments: str = "esb_payhist.html",
        refuse: int | None = None,
    ) -> None:
        self.requests: list[tuple[str, dict[str, list[str]] | None, dict[str, str]]] = []
        self.agreed = False
        self.result, self.balance, self.payments, self.refuse = result, balance, payments, refuse

    def open(self, request, timeout=None):
        url = request.full_url
        data = parse_qs(request.data.decode(), keep_blank_values=True) if request.data else None
        self.requests.append((url, data, dict(request.header_items())))
        if self.refuse:
            raise HTTPError(url, self.refuse, "refused", {}, None)
        if url.startswith(self.DISCLAIMER):
            self.agreed = data is not None and "btAgree" in data
            return _Response("<form><input name='x' value='1'></form>", SEARCH_URL)
        if url == SEARCH_URL:
            if not self.agreed:
                return _Response(
                    "<form><input name='btAgree' type='submit'></form>", self.DISCLAIMER
                )
            if data is None:
                return _Response(page("search_not_found.html"), SEARCH_URL)
            if self.result == "search_not_found.html":
                return _Response(page(self.result), SEARCH_URL)
            return _Response(page(self.result), self.DATALET)
        if url == BALANCE_URL.format(s="0", i="1"):
            return _Response(page(self.balance), url)
        if url == PAYMENTS_URL.format(s="0", i="1"):
            return _Response(page(self.payments), url)
        raise AssertionError(f"unexpected request to {url}")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


ESB = parse_bbl("1-835-41")


class PortalClientTests(unittest.TestCase):
    def client(self, opener: _Opener, clock: _Clock | None = None) -> PortalClient:
        clock = clock or _Clock()
        return PortalClient(opener=opener, clock=clock, sleep=clock.sleep, min_interval_seconds=1.0)

    def test_a_lot_is_read_after_agreeing_to_the_disclaimer_once(self) -> None:
        opener = _Opener()

        account = self.client(opener).account(ESB)

        self.assertTrue(account.found)
        self.assertEqual(account.data_current_as_of, date(2026, 12, 29))
        self.assertEqual(sum(line.total for line in account.balance.lines), Decimal("27293330.76"))
        self.assertEqual(len(account.payments), 24)
        self.assertTrue(account.payments_read)
        agreements = [r for r in opener.requests if r[1] and "btAgree" in r[1]]
        self.assertEqual(len(agreements), 1)

    def test_only_the_borough_block_and_lot_are_searched_for(self) -> None:
        opener = _Opener()

        self.client(opener).account(ESB)

        [search] = [r for r in opener.requests if r[0] == SEARCH_URL and r[1] and "inpTag" in r[1]]
        sent = search[1]
        self.assertEqual(
            (sent["inpParid"], sent["inpTag"], sent["inpStat"]), (["1"], ["835"], ["41"])
        )
        self.assertEqual(sent["hdAction"], ["Search"])
        for _, _, headers in opener.requests:
            self.assertEqual(headers["User-agent"], USER_AGENT)

    def test_requests_are_spaced_apart(self) -> None:
        clock = _Clock()

        self.client(_Opener(), clock).account(ESB)

        self.assertTrue(clock.slept)
        self.assertTrue(all(0 < seconds <= 1.0 for seconds in clock.slept))

    def test_a_lot_the_portal_does_not_have_is_not_found(self) -> None:
        account = self.client(_Opener(result="search_not_found.html")).account(ESB)

        self.assertFalse(account.found)
        self.assertEqual(account.data_current_as_of, date(2026, 12, 29))

    def test_a_page_for_another_lot_is_refused(self) -> None:
        with self.assertRaises(PortalMismatch):
            self.client(_Opener(balance="balance_overdue.html")).account(ESB)

    def test_a_refusal_is_a_block_and_is_not_retried(self) -> None:
        opener = _Opener(refuse=403)

        with self.assertRaises(PortalBlocked):
            self.client(opener).account(ESB)
        self.assertEqual(len(opener.requests), 1)

    def test_a_challenge_page_is_a_block(self) -> None:
        opener = _Opener()
        challenge = "<html><div class='g-recaptcha'></div></html>"
        original = opener.open

        def open_with_challenge(request, timeout=None):
            if request.full_url == SEARCH_URL and request.data and b"inpTag" in request.data:
                return _Response(challenge, SEARCH_URL)
            return original(request, timeout)

        opener.open = open_with_challenge
        with self.assertRaises(PortalBlocked):
            self.client(opener).account(ESB)

    def test_an_unrecognized_search_answer_is_an_error(self) -> None:
        opener = _Opener()
        original = opener.open

        def open_with_listing(request, timeout=None):
            if request.full_url == SEARCH_URL and request.data and b"inpTag" in request.data:
                return _Response("<tr class='SearchResults'><td>x</td></tr>", SEARCH_URL)
            return original(request, timeout)

        opener.open = open_with_listing
        with self.assertRaises(PortalError):
            self.client(opener).account(ESB)


class HelperTests(unittest.TestCase):
    def test_the_session_index_is_read_from_the_url_or_the_form(self) -> None:
        self.assertEqual(session_index("", _Opener.DATALET), ("0", "1"))
        self.assertEqual(session_index(page("esb_datalet.html"), SEARCH_URL), ("0", "1"))
        self.assertIsNone(session_index("<html></html>", SEARCH_URL))

    def test_form_fields_skip_buttons(self) -> None:
        fields = form_fields(
            "<input name='a' value='1'><input type='submit' name='go' value='Go'>"
            "<select name='s'><option value='1'>1</option>"
            "<option value='2' selected>2</option></select>"
        )
        self.assertEqual(fields, {"a": "1", "s": "2"})


if __name__ == "__main__":
    unittest.main()
