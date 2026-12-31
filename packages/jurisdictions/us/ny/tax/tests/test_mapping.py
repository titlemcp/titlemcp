"""How the portal and the snapshot are read together. Every amount here is invented."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from typing import Any

from titlemcp_us_ny_tax.bbl import parse_bbl
from titlemcp_us_ny_tax.mapping import Issue, tax_parcel
from titlemcp_us_ny_tax.portal import (
    PortalAccount,
    PortalBalancePage,
    PortalChargeLine,
    PortalPayment,
)

from title_mcp.domain.tax import TaxStatus, balances_by_due_date, tax_status, total_balance

LOT = parse_bbl("3999910012")
SNAPSHOT_DAY = date(2026, 11, 15)
TODAY = date(2026, 12, 30)
JANUARY = date(2027, 1, 1)
JULY = date(2026, 7, 1)


def row(code: str = "CHG", due: str | None = "2027-01-01", **changes: Any) -> dict[str, Any]:
    values = {
        "code": code,
        "due_date": f"{due}T00:00:00.000" if due else None,
        "taxyear": "2027",
        "prioryear": "2027",
        "cycle": "3Q",
        "sum_liab": "100.00",
        "sum_coll": "0.00",
        "sum_int": "0.00",
        "sum_dsc": "0.00",
        "sum_bal": "100.00",
    }
    return {**values, **changes}


def line(kind: str = "TAX", due: date | None = JANUARY, amount: str = "100.00", **changes: Any):
    values: dict[str, Any] = {
        "charge_type": kind,
        "due_on": due,
        "tax_year": 2027,
        "period": "3",
        "charge": Decimal(amount),
        "total": Decimal(amount),
    }
    return PortalChargeLine(**{**values, **changes})


def payment(amount: str, paid_on: date = date(2026, 12, 1), **changes: Any) -> PortalPayment:
    values = {"charge_type": "TAX", "tax_year": 2027, "period": "3"}
    return PortalPayment(amount=Decimal(amount), paid_on=paid_on, **{**values, **changes})


def read(rows, lines=(), *, paid_in_full=False, payments=(), payments_read=True, portal=True):
    page = PortalBalancePage(
        balance_as_of=TODAY,
        lines=list(lines),
        paid_in_full_as_of=TODAY if paid_in_full else None,
    )
    account = PortalAccount(
        found=True,
        data_current_as_of=date(2026, 12, 29),
        balance=page,
        payments=list(payments),
        payments_read=payments_read,
    )
    return tax_parcel(
        LOT,
        snapshot_rows=rows,
        snapshot_date=SNAPSHOT_DAY if rows is not None else None,
        portal=account if portal else None,
    )


def balances(reading) -> list[Decimal | None]:
    parcel = reading.parcel
    return [i.balance for y in parcel.years for i in y.installments] + [
        c.balance for c in parcel.other_charges
    ]


class MissingFromThePortalTests(unittest.TestCase):
    def test_a_missing_charge_is_unknown_not_paid(self) -> None:
        reading = read([row(), row(due="2026-07-01", cycle="1Q")], [line()])

        self.assertCountEqual(balances(reading), [Decimal("100.00"), None])
        self.assertIn(Issue.UNMATCHED_CHARGES, reading.issues)
        self.assertIsNone(total_balance(reading.parcel))
        self.assertEqual(balances_by_due_date(reading.parcel, TODAY), (None, None))
        self.assertIs(tax_status(reading.parcel, TODAY), TaxStatus.DUE)
        # What the portal itself says is owed is still given.
        self.assertEqual(reading.parcel.raw["portal_stated_total"], "100.00")
        self.assertEqual(reading.parcel.raw["unresolved_charges"], 1)

    def test_a_cancelled_agency_charge_is_unknown(self) -> None:
        reading = read([row(), row("SAC", account_id="000077")], [line()])

        [charge] = reading.parcel.other_charges
        self.assertIsNone(charge.balance)
        self.assertIsNone(charge.paid)

    def test_payments_that_cover_the_charge_settle_it(self) -> None:
        rows = [row(), row(due="2026-07-01", cycle="1Q")]
        for amount in ("100.00", "99.50"):  # The second took the early-payment discount.
            with self.subTest(amount=amount):
                reading = read(rows, [line()], payments=[payment(amount, period="1")])
                self.assertEqual(reading.issues, [])
                self.assertEqual(total_balance(reading.parcel), Decimal("100.00"))
                self.assertEqual(reading.parcel.raw["settled_since_snapshot"], 1)

    def test_a_payment_of_something_else_or_too_little_does_not(self) -> None:
        rows = [row(), row(due="2026-07-01", cycle="1Q")]
        for other in (
            payment("100.00", period="2"),
            payment("100.00", period="1", tax_year=2026),
            payment("100.00", period="1", charge_type="FIRE", account_id="77"),
            payment("40.00", period="1"),
            payment("100.00", period="1", charge_type=None),
        ):
            with self.subTest(payment=other):
                self.assertIn(None, balances(read(rows, [line()], payments=[other])))

    def test_a_charge_without_an_account_is_settled_by_the_one_payment_of_it(self) -> None:
        charge = row("SAC", projno="1", sum_liab="30.00", sum_bal="30.00")
        exact = payment("30.00", charge_type="RS", account_id="55")
        settled = read([row(), charge], [line()], payments=[exact])
        self.assertEqual(settled.issues, [])
        self.assertEqual(total_balance(settled.parcel), Decimal("100.00"))

        other = row("SAC", projno="2", sum_liab="30.00", sum_bal="30.00")
        for rows, payments in (
            ([row(), charge, other], [exact]),  # Which of the two was paid?
            ([row(), charge], [exact, exact]),
            ([row(), charge], [payment("29.99", charge_type="RS")]),
            ([row(), charge], [payment("30.00", charge_type="RS", period="4")]),
            ([row(), charge], [payment("30.00", date(2025, 12, 1), charge_type="RS")]),
            ([row(), charge], [payment("30.00")]),
        ):
            with self.subTest(payments=payments, rows=len(rows)):
                self.assertIsNone(total_balance(read(rows, [line()], payments=payments).parcel))

    def test_a_reversed_payment_does_not_settle_a_charge(self) -> None:
        reading = read(
            [row(), row(due="2026-07-01", cycle="1Q")],
            [line()],
            payments=[payment("100.00", period="1"), payment("-100.00", period="1")],
        )

        self.assertIn(None, balances(reading))

    def test_a_charge_settled_by_the_snapshots_date_stays_settled(self) -> None:
        reading = read(
            [row(), row(due="2026-07-01", cycle="1Q", sum_coll="100.00", sum_bal="0.00")], [line()]
        )

        self.assertEqual(reading.issues, [])
        self.assertEqual(total_balance(reading.parcel), Decimal("100.00"))


class PaidInFullTests(unittest.TestCase):
    def test_paid_in_full_with_a_payment_that_agrees_is_paid(self) -> None:
        reading = read([row()], paid_in_full=True, payments=[payment("100.00")])

        self.assertIs(tax_status(reading.parcel, TODAY), TaxStatus.PAID)
        self.assertEqual(total_balance(reading.parcel), 0)

    def test_paid_in_full_that_the_payments_do_not_show_is_unknown(self) -> None:
        reading = read([row()], paid_in_full=True)

        self.assertIs(tax_status(reading.parcel, TODAY), TaxStatus.UNKNOWN)
        self.assertIsNone(total_balance(reading.parcel))
        self.assertIn(Issue.POSSIBLE_FALSE_PAID, reading.issues)

    def test_paid_in_full_stands_when_payments_could_not_be_read(self) -> None:
        reading = read([row()], paid_in_full=True, payments_read=False)

        self.assertIs(tax_status(reading.parcel, TODAY), TaxStatus.PAID)

    def test_credits_that_cancel_what_is_owed_are_not_paid(self) -> None:
        reading = read(None, [line(), line(period="4", amount="-100.00")])

        self.assertIsNot(tax_status(reading.parcel, TODAY), TaxStatus.PAID)
        self.assertIsNone(total_balance(reading.parcel))


class MatchingTests(unittest.TestCase):
    def test_charges_sharing_a_due_date_are_not_paired_by_it_alone(self) -> None:
        reading = read([row("SAC", projno="1")], [line("INSP", amount="55.00")])

        self.assertCountEqual(balances(reading), [None, Decimal("55.00")])
        self.assertIsNone(total_balance(reading.parcel))

    def test_a_charge_without_an_account_pairs_when_everything_agrees(self) -> None:
        reading = read([row("SAC", projno="1")], [line("INSP")])

        self.assertEqual(balances(reading), [Decimal("100.00")])
        self.assertEqual(reading.issues, [])

    def test_charges_alike_are_matched_only_when_there_are_as_many(self) -> None:
        rows = [row("SAC", projno="1"), row("SAC", projno="2")]

        both = read(rows, [line("INSP"), line("HPD")])
        self.assertEqual(both.issues, [])
        self.assertEqual(total_balance(both.parcel), Decimal("200.00"))
        one = read(rows, [line("INSP")])
        self.assertEqual(one.parcel.raw["unresolved_charges"], 2)
        self.assertIsNone(total_balance(one.parcel))

    def test_sales_tax_is_put_with_the_charge_it_is_on(self) -> None:
        # The snapshot has it as its own row; the portal, in the charge's Other/Fees.
        rows = [
            row("SAC", projno="1", sum_int="7.00", sum_bal="107.00"),
            row("SAT", projno="1", sum_liab="8.88", sum_bal="8.88"),
        ]
        live = line("INSP", interest=Decimal("9.00"), fees=Decimal("8.88"), total=Decimal("117.88"))

        reading = read(rows, [live])
        [charge] = reading.parcel.other_charges
        self.assertEqual(reading.issues, [])
        self.assertEqual((charge.balance, charge.fees), (Decimal("117.88"), Decimal("8.88")))
        self.assertEqual((charge.billed, charge.paid), (Decimal("108.88"), Decimal("0.00")))

        [alone] = read(rows, portal=False).parcel.other_charges
        self.assertEqual((alone.balance, alone.fees), (Decimal("115.88"), Decimal("8.88")))

    def test_sales_tax_without_its_charge_stays_on_its_own(self) -> None:
        reading = read([row("SAT", projno="1", sum_bal="8.88")], [line()])

        self.assertCountEqual(balances(reading), [None, Decimal("100.00")])

    def test_charges_with_no_due_date_are_never_joined(self) -> None:
        reading = read([row(due=None), row(due=None, sum_bal="30.00")], [line(due=None)])

        installments = reading.parcel.years[0].installments
        self.assertEqual(len(installments), 3)
        self.assertIsNone(total_balance(reading.parcel))

    def test_tax_of_two_years_on_one_due_date_stays_apart(self) -> None:
        reading = read(
            [row(), row(prioryear="2025", sum_bal="40.00", sum_liab="40.00")],
            [line(), line(tax_year=2025, amount="40.00")],
        )

        self.assertEqual([y.tax_year for y in reading.parcel.years], [2027, 2025])
        self.assertEqual(total_balance(reading.parcel), Decimal("140.00"))

    def test_the_charges_own_year_is_used_not_its_bills(self) -> None:
        reading = read([row(taxyear="2027", prioryear="2019", due="2018-07-01")], portal=False)

        self.assertEqual(reading.parcel.years[0].tax_year, 2019)

    def test_paid_is_only_given_when_it_is_known(self) -> None:
        for payments, paid in (
            ([], None),  # Billed less open isn't proof of a payment.
            ([payment("40.00")], Decimal("40.00")),
        ):
            with self.subTest(paid=paid):
                reading = read([row()], [line(amount="60.00")], payments=payments)
                [installment] = reading.parcel.years[0].installments
                self.assertEqual(installment.paid, paid)
                self.assertEqual(installment.balance, Decimal("60.00"))

    def test_without_a_snapshot_nothing_is_said_to_be_new(self) -> None:
        reading = read(None, [line()])

        self.assertIsNone(reading.parcel.raw["portal_only_charges"])
        self.assertIsNone(reading.parcel.raw["unresolved_charges"])
        self.assertFalse(any("billed since" in note for note in reading.parcel.notes))
        self.assertEqual(total_balance(reading.parcel), Decimal("100.00"))


class SnapshotValueTests(unittest.TestCase):
    def test_a_value_that_cannot_be_read_is_unknown_never_zero(self) -> None:
        for value in (None, "", "n/a", "NaN", "Infinity"):
            with self.subTest(value=value):
                reading = read([row(), row(cycle="4Q", sum_bal=value)], portal=False)
                self.assertIn(None, balances(reading))
                self.assertIn(Issue.MALFORMED_VALUES, reading.issues)
                self.assertIsNone(total_balance(reading.parcel))

    def test_a_real_zero_is_kept_apart_from_a_missing_value(self) -> None:
        reading = read([row(sum_coll="100.00", sum_bal="0.00")], portal=False)

        self.assertEqual(balances(reading), [Decimal("0.00")])
        self.assertEqual(reading.issues, [])
        self.assertIs(tax_status(reading.parcel, TODAY), TaxStatus.UNKNOWN)

    def test_a_row_that_does_not_add_up_is_reported(self) -> None:
        reading = read([row(sum_bal="70.00")], portal=False)

        self.assertEqual(reading.issues, [Issue.SNAPSHOT_DOES_NOT_ADD_UP])

    def test_each_balance_says_which_source_it_is_from(self) -> None:
        live = read([row()], [line()]).parcel
        old = read([row()], portal=False).parcel

        self.assertEqual(live.years[0].installments[0].balance_source, "live_portal")
        self.assertEqual(live.raw["balance_basis"], "live_portal")
        self.assertEqual(old.years[0].installments[0].balance_source, "quarterly_snapshot")
        self.assertEqual(old.raw["balance_basis"], "quarterly_snapshot")
        self.assertTrue(any("not live balances" in note for note in old.notes))


if __name__ == "__main__":
    unittest.main()
