"""One lot's charges, from the open data snapshot and the portal, as a ``TaxParcel``.

The snapshot has every charge for the current periods, paid or not, with what
was billed and collected, but only as of its quarterly date. The portal has the
open charges today, with interest, and the payments. The portal is
the source for what is owed today; the snapshot adds what was billed and
collected, and stands in, named as such, when the portal can't be read.

- A charge in both takes what is open, its interest and its fees from the portal.
- A charge the snapshot had open that the portal doesn't list isn't assumed paid.
  It is settled only when the portal says the account is paid in full, or its
  payment history has payments that cover the charge. Otherwise it may have been
  paid, cancelled, adjusted or recorded differently, so its balance is unknown,
  and so is the lot's total.
- A charge only the portal lists is kept as the portal shows it.

Charges are matched by what identifies them: the due date with the account
number, or for tax the fiscal year and period. Charges with no account number are
matched by due date, year, period and the amount open before interest, and only
when both sides have as many of them. A charge with no due date is never matched
or added to another. The snapshot has the sales tax on an agency's charge as a row
of its own (SAT), with the charge's project number; the portal shows it in the
charge's Other/Fees. It is put with its charge.

Property tax lines become each fiscal year's installments; the other agencies'
charges billed with the tax become other charges, each with its due date.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from title_mcp.domain.tax import TaxCharge, TaxInstallment, TaxParcel, TaxPayment, TaxYear
from titlemcp_us_ny_tax.bbl import Bbl
from titlemcp_us_ny_tax.portal import (
    PortalAccount,
    PortalBalancePage,
    PortalChargeLine,
    PortalPayment,
)

COLLECTOR = "New York City Department of Finance"
WATER_NOTE = (
    "Water and sewer charges are billed by the Department of Environmental Protection and "
    "are not included. Order a DEP title read for them."
)


LIVE = "live_portal"
SNAPSHOT = "quarterly_snapshot"
#: Paying early earns a discount of well under this, so a payment can be this much
#: less than the charge and still cover it.
_EARLY_PAYMENT_DISCOUNT = Decimal("0.01")


class Issue(StrEnum):
    """Why a reading isn't complete. The connector turns each into its alert."""

    UNMATCHED_CHARGES = "unmatched_charges"
    POSSIBLE_FALSE_PAID = "possible_false_paid"
    MALFORMED_VALUES = "malformed_values"
    SNAPSHOT_DOES_NOT_ADD_UP = "snapshot_does_not_add_up"
    MISSING_SOURCE_DATE = "missing_source_date"


@dataclass
class Reading:
    parcel: TaxParcel
    issues: list[Issue] = field(default_factory=list)


class _Line(BaseModel):
    is_tax: bool
    account: str | None = None
    label: str
    tax_year: int | None = None
    period: str | None = None
    due_on: date | None = None
    billed: Decimal | None = None
    paid: Decimal | None = None
    interest: Decimal | None = None
    fees: Decimal | None = None
    discount: Decimal | None = None
    balance: Decimal | None = None
    balance_source: str
    #: The snapshot's number for an agency's charge, which its sales tax shares.
    project: str | None = None
    is_sales_tax: bool = False
    #: What is open before interest and fees.
    principal: Decimal | None = None

    @property
    def key(self) -> tuple[Any, ...] | None:
        """What identifies the charge in both sources, or None when nothing does."""
        if self.due_on is None:
            return None
        if self.is_tax:
            if self.tax_year is None or self.period is None:
                return None
            return ("TAX", self.due_on, self.tax_year, self.period)
        return ("CHARGE", self.due_on, self.account) if self.account else None


@dataclass
class _Merged:
    lines: list[_Line]
    settled: int = 0
    unresolved: int = 0
    portal_only: int = 0


def tax_parcel(
    bbl: Bbl,
    *,
    snapshot_rows: list[dict[str, Any]] | None,
    snapshot_date: date | None,
    portal: PortalAccount | None,
    notes: list[str] | None = None,
) -> Reading:
    """The lot's charges, payments and data date, read from whichever sources answered."""
    notes = list(notes or [])
    issues: list[Issue] = []
    snapshot, malformed, uneven = _snapshot_lines(snapshot_rows or [])
    page = portal.balance if portal and portal.found else None
    payments = portal.payments if portal and page is not None else []
    raw: dict[str, Any] = {
        "bbl": bbl.id,
        "sources": [
            name
            for name, used in (
                ("open_data_snapshot", snapshot_rows is not None),
                ("portal", page is not None),
            )
            if used
        ],
        "balance_basis": LIVE if page is not None else SNAPSHOT,
        "open_data_extract": _iso(snapshot_date),
    }
    if malformed:
        issues.append(Issue.MALFORMED_VALUES)
        notes.append(
            f"{malformed} charge(s) in the open data snapshot have an amount or date that is "
            "missing or can't be read. They are left unknown, not counted as zero."
        )

    if portal is not None and page is not None:
        merged = _merge(snapshot, page, portal, snapshot_date)
        lines = merged.lines
        data_as_of = portal.data_current_as_of or page.balance_as_of
        # Open charges speak for themselves; only this statement makes nothing owed "paid".
        confirms = page.paid_in_full_as_of is not None
        compared = snapshot_rows is not None
        raw.update(
            {
                "portal_balance_as_of": _iso(page.balance_as_of or page.paid_in_full_as_of),
                "portal_data_current_as_of": _iso(portal.data_current_as_of),
                "portal_read_at": portal.read_at.isoformat() if portal.read_at else None,
                # The portal's own total, checked against its lines. It stands even when
                # total_balance is left empty for a charge that couldn't be matched.
                "portal_stated_total": str(
                    sum((line.total for line in page.lines), Decimal("0.00"))
                )
                if page.shows_account
                else None,
                "settled_since_snapshot": merged.settled if compared else None,
                "unresolved_charges": merged.unresolved if compared else None,
                "portal_only_charges": merged.portal_only if compared else None,
                "payments_read": portal.payments_read,
            }
        )
        notes.append(
            "Balances are from NYC Finance's Property Tax Public Access portal as of "
            f"{raw['portal_balance_as_of'] or 'the day read'}; payments made that day aren't shown."
        )
        if page.paid_in_full_as_of:
            notes.append(
                f"The portal says the account is paid in full as of "
                f"{page.paid_in_full_as_of.isoformat()}."
            )
        elif not page.lines:
            notes.append(
                "The portal showed no open charges but didn't say the account is paid in full, "
                "so nothing owed isn't read as paid."
            )
        if any((line.interest or 0) > 0 for line in lines):
            notes.append(
                "Interest is shown to the portal's date and grows daily on late charges. Get the "
                "payoff to the closing date from NYC Finance."
            )
        if merged.settled:
            notes.append(
                f"{merged.settled} charge(s) open in the open data snapshot have been settled "
                "since, by the portal's payments or its paid in full statement."
            )
        if merged.unresolved:
            issues.append(Issue.UNMATCHED_CHARGES)
            if page.paid_in_full_as_of:
                issues.append(Issue.POSSIBLE_FALSE_PAID)
            notes.append(
                f"{merged.unresolved} charge(s) open in the open data snapshot aren't on the "
                "portal, and no payment there accounts for them. They may have been cancelled, "
                "adjusted or recorded differently, so they aren't read as paid. Confirm them "
                "with NYC Finance."
            )
        if compared and merged.portal_only:
            notes.append(
                f"{merged.portal_only} charge(s) on the portal aren't in the snapshot. They may "
                "have been billed since."
            )
        if not portal.payments_read:
            notes.append(
                "The portal's Payment History couldn't be read, so payments aren't listed. The "
                "balances aren't affected."
            )
    else:
        lines = snapshot
        data_as_of = snapshot_date
        confirms = False
        if snapshot_rows is not None:
            notes.append(
                "These are not live balances. They are from NYC Finance's Property Charges "
                "Balance open data, a quarterly snapshot "
                f"dated {_iso(snapshot_date) or 'an unknown day'}. Payments made and bills issued "
                "since then aren't shown, so nothing owed isn't read as paid. Confirm with NYC "
                "Finance before closing."
            )
            if not snapshot:
                notes.append("The snapshot has no charges for this lot.")
        if uneven:
            issues.append(Issue.SNAPSHOT_DOES_NOT_ADD_UP)
            notes.append(
                f"{uneven} charge(s) in the snapshot have a balance that differs from what was "
                "billed less what was collected. Confirm them with NYC Finance."
            )
    if data_as_of is None:
        issues.append(Issue.MISSING_SOURCE_DATE)
    notes.append(WATER_NOTE)

    return Reading(
        parcel=TaxParcel(
            parcel_id=bbl.id,
            property_address=None,
            collector=COLLECTOR,
            years=_years(line for line in lines if line.is_tax and _fiscal_year(line) is not None),
            other_charges=[
                TaxCharge(
                    label=line.label,
                    due_on=line.due_on,
                    billed=line.billed,
                    paid=line.paid,
                    interest=line.interest,
                    fees=line.fees,
                    balance=line.balance,
                    balance_source=line.balance_source,
                )
                for line in sorted(
                    (line for line in lines if not line.is_tax or _fiscal_year(line) is None),
                    key=lambda line: (line.due_on or date.min, line.label),
                    reverse=True,
                )
            ],
            payments=[
                TaxPayment(
                    paid_on=payment.paid_on,
                    credited_on=payment.credited_on,
                    amount=payment.amount,
                    applies_to=_charge_label(payment.charge_type, payment.account_id),
                    tax_year=payment.tax_year,
                    period=payment.period,
                    reference=payment.reference,
                )
                for payment in payments
            ],
            data_as_of=data_as_of,
            confirms_nothing_owed=confirms,
            notes=notes,
            raw=raw,
        ),
        issues=issues,
    )


def _snapshot_lines(rows: list[dict[str, Any]]) -> tuple[list[_Line], int, int]:
    """The charges, how many have a value that can't be read, and how many don't add up."""
    lines: list[_Line] = []
    malformed = uneven = 0
    for row in rows:
        code = str(row.get("code") or "").upper()
        cycle = str(row.get("cycle") or "")
        account = _account(row.get("account_id"))
        is_tax = code == "CHG"
        period = cycle[:-1] if cycle[:-1].isdigit() else (cycle or None)
        # The year the charge is for; taxyear is the year of the bill it was last on.
        tax_year = _year(row.get("prioryear")) or _year(row.get("taxyear"))
        billed, paid, interest, discount, balance = (
            _money(row.get(name))
            for name in ("sum_liab", "sum_coll", "sum_int", "sum_dsc", "sum_bal")
        )
        due_on = _date(row.get("due_date"))
        if (
            billed is None
            or paid is None
            or balance is None
            or due_on is None
            or (is_tax and tax_year is None)
        ):
            malformed += 1
        elif billed - paid + (interest or 0) - (discount or 0) != balance:
            uneven += 1
        lines.append(
            _Line(
                is_tax=is_tax,
                account=None if is_tax else account,
                label=_tax_label(period)
                if is_tax
                else _snapshot_charge_label(code, row.get("accode"), account),
                tax_year=tax_year,
                period=period,
                due_on=due_on,
                billed=billed,
                paid=paid,
                interest=interest,
                discount=discount,
                balance=balance,
                balance_source=SNAPSHOT,
                project=str(row.get("projno") or "").strip() or None,
                is_sales_tax=code == "SAT",
                principal=None if balance is None else balance - (interest or 0),
            )
        )
    return _combine(_with_sales_tax(lines)), malformed, uneven


def _with_sales_tax(lines: list[_Line]) -> list[_Line]:
    """Each sales tax row put with the one charge it is on; on its own without one."""

    def key(line: _Line) -> tuple[Any, ...]:
        return (line.project, line.due_on, line.tax_year, line.period)

    charges: dict[tuple[Any, ...], list[int]] = {}
    for index, line in enumerate(lines):
        if not line.is_tax and not line.is_sales_tax and None not in key(line):
            charges.setdefault(key(line), []).append(index)
    joined = list(lines)
    apart: list[_Line] = []
    for line in lines:
        if not line.is_sales_tax:
            continue
        places = charges.get(key(line), [])
        if len(places) == 1:
            charge = joined[places[0]]
            joined[places[0]] = _add(charge, line).model_copy(
                update={
                    "fees": line.balance
                    if charge.fees is None
                    else _plus(charge.fees, line.balance),
                    "principal": charge.principal,
                }
            )
        else:
            apart.append(line)
    return [line for line in joined if not line.is_sales_tax] + apart


def _merge(
    snapshot: list[_Line],
    page: PortalBalancePage,
    portal: PortalAccount,
    snapshot_date: date | None,
) -> _Merged:
    live_lines = _combine([_portal_line(line) for line in page.lines])
    pairs = _pairs(snapshot, live_lines)
    merged = _Merged(lines=[])
    missing = [line for index, line in enumerate(snapshot) if index not in pairs]
    for index, line in enumerate(snapshot):
        if index in pairs:
            merged.lines.append(
                _with_live(line, live_lines[pairs[index]], portal.payments, snapshot_date)
            )
        elif line.balance == 0:
            merged.lines.append(line)  # Settled by the snapshot's date, and still not open.
        elif _settled(line, page, portal, snapshot_date) or _paid_exactly(
            line, missing, snapshot, portal, snapshot_date
        ):
            merged.settled += 1
            merged.lines.append(
                line.model_copy(
                    update={
                        "balance": Decimal("0.00"),
                        "paid": None,
                        "interest": None,
                        "balance_source": LIVE,
                    }
                )
            )
        else:
            merged.unresolved += 1
            merged.lines.append(
                line.model_copy(update={"balance": None, "paid": None, "interest": None})
            )
    matched = set(pairs.values())
    for index, live in enumerate(live_lines):
        if index not in matched:
            merged.portal_only += 1
            # The portal shows what is still open, not what was first billed.
            merged.lines.append(live.model_copy(update={"billed": None}))
    return merged


def _pairs(snapshot: list[_Line], live: list[_Line]) -> dict[int, int]:
    """Each snapshot charge that is on the portal, by place, and where."""
    live_keys = {line.key: index for index, line in enumerate(live) if line.key}
    pairs = {
        index: live_keys[line.key]
        for index, line in enumerate(snapshot)
        if line.key and line.key in live_keys
    }

    def loose(lines: list[_Line]) -> dict[tuple[Any, ...], list[int]]:
        found: dict[tuple[Any, ...], list[int]] = {}
        for index, line in enumerate(lines):
            key = (line.due_on, line.tax_year, line.period, line.principal)
            if not line.is_tax and line.account is None and None not in key and line.balance:
                found.setdefault(key, []).append(index)
        return found

    live_loose = loose(live)
    for key, places in loose(snapshot).items():
        # Alike in everything, so which is which makes no difference; how many does.
        if len(places) == len(live_loose.get(key, [])):
            pairs.update(zip(places, live_loose[key], strict=True))
    return pairs


def _with_live(
    line: _Line, live: _Line, payments: list[PortalPayment], snapshot_date: date | None
) -> _Line:
    """The charge with today's amounts, and what was billed and paid where that is known."""
    billed, paid = line.billed, line.paid
    if line.principal != live.principal:
        # It changed since the snapshot: by payments that explain it, or by an adjustment.
        since = _paid_since(line, payments, snapshot_date)
        explained = _less(_owed(line), _owed(live)) == since
        if explained and since > 0 and paid is not None:
            paid += since
        else:
            billed = paid = None
    return live.model_copy(update={"billed": billed, "paid": paid})


def _owed(line: _Line) -> Decimal | None:
    return None if line.principal is None else line.principal + (line.fees or 0)


def _less(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return None if a is None or b is None else a - b


def _settled(
    line: _Line, page: PortalBalancePage, portal: PortalAccount, snapshot_date: date | None
) -> bool:
    """Whether the portal shows that a charge it no longer lists was settled."""
    if line.balance is not None and line.balance > 0 and portal.payments_read:
        allowed = line.balance * _EARLY_PAYMENT_DISCOUNT
        if _paid_since(line, portal.payments, snapshot_date) >= line.balance - allowed:
            return True
        paid = sum((p.amount for p in portal.payments if _pays(p, line)), Decimal(0))
        if line.billed is not None and line.billed > 0 and paid >= line.billed - allowed:
            return True
        # Paid in full, by a history that doesn't show it: the two don't agree.
        return False
    return page.paid_in_full_as_of is not None


def _paid_exactly(
    line: _Line,
    missing: list[_Line],
    snapshot: list[_Line],
    portal: PortalAccount,
    day: date | None,
) -> bool:
    """Whether one payment since the snapshot can only be of this charge.

    For a charge with no account number: the one missing charge of its year, period
    and amount, and the one agency payment of exactly that."""

    def key(item: _Line) -> tuple[Any, ...]:
        return (item.tax_year, item.period, item.balance)

    if line.is_tax or line.account or None in key(line) or not portal.payments_read or not day:
        return False
    accounts = {item.account for item in snapshot if item.account}
    payments = [
        p
        for p in portal.payments
        if p.charge_type
        and p.charge_type.upper() != "TAX"
        and p.paid_on
        and p.paid_on >= day
        and (p.tax_year, p.period, p.amount) == key(line)
        and _account(p.account_id) not in accounts
    ]
    alike = [item for item in missing if not item.is_tax and key(item) == key(line)]
    return len(payments) == 1 and len(alike) == 1


def _paid_since(line: _Line, payments: list[PortalPayment], day: date | None) -> Decimal:
    return sum(
        (p.amount for p in payments if day and p.paid_on and p.paid_on >= day and _pays(p, line)),
        Decimal(0),
    )


def _pays(payment: PortalPayment, line: _Line) -> bool:
    if (payment.tax_year, payment.period) != (line.tax_year, line.period) or None in (
        payment.tax_year,
        payment.period,
    ):
        return False
    is_tax = (payment.charge_type or "").upper() == "TAX"
    if line.is_tax or is_tax:
        return line.is_tax and is_tax
    return line.account is not None and _account(payment.account_id) == line.account


def _portal_line(line: PortalChargeLine) -> _Line:
    account = None if line.is_tax else _account(line.account_id)
    return _Line(
        is_tax=line.is_tax,
        account=account,
        label=_tax_label(line.period)
        if line.is_tax
        else _charge_label(line.charge_type, account) or line.charge_type,
        tax_year=line.tax_year,
        period=line.period,
        due_on=line.due_on,
        billed=line.charge,
        interest=line.interest,
        fees=line.fees,
        discount=abs(line.discount),
        balance=line.total,
        balance_source=LIVE,
        principal=line.charge,
    )


def _combine(lines: list[_Line]) -> list[_Line]:
    """Rows of one charge added together; a charge nothing identifies stays on its own."""
    combined: list[_Line] = []
    places: dict[tuple[Any, ...], int] = {}
    for line in lines:
        if line.key is not None and line.key in places:
            place = places[line.key]
            combined[place] = _add(combined[place], line)
            continue
        if line.key is not None:
            places[line.key] = len(combined)
        combined.append(line)
    return combined


def _years(lines: Any) -> list[TaxYear]:
    by_year: dict[int, list[_Line]] = {}
    for line in lines:
        by_year.setdefault(_fiscal_year(line) or 0, []).append(line)
    years = []
    for tax_year, year_lines in sorted(by_year.items(), reverse=True):
        year_lines.sort(key=lambda line: line.due_on or date.min)
        years.append(
            TaxYear(
                tax_year=tax_year,
                billed=_sum(line.billed for line in year_lines),
                paid=_sum(line.paid for line in year_lines),
                penalties=_sum(
                    None
                    if line.balance is None
                    else (line.interest or Decimal(0)) + (line.fees or Decimal(0))
                    for line in year_lines
                ),
                balance=_sum(line.balance for line in year_lines),
                installments=[
                    TaxInstallment(
                        label=line.label,
                        due_on=line.due_on,
                        billed=line.billed,
                        paid=line.paid,
                        interest=line.interest,
                        fees=line.fees,
                        discount=line.discount,
                        balance=line.balance,
                        balance_source=line.balance_source,
                    )
                    for line in year_lines
                ],
                notes=["NYC's fiscal year runs July 1 to June 30; this is the year it ends."],
            )
        )
    return years


def _fiscal_year(line: _Line) -> int | None:
    """The fiscal year a line is billed in: as shown, or the one its due date falls in."""
    if line.tax_year is not None:
        return line.tax_year
    if line.due_on is not None:
        return line.due_on.year + (1 if line.due_on.month >= 7 else 0)
    return None


def _plus(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    return None if a is None or b is None else a + b


def _add(a: _Line, b: _Line) -> _Line:
    return a.model_copy(
        update={
            name: _plus(getattr(a, name), getattr(b, name))
            for name in (
                "billed",
                "paid",
                "interest",
                "fees",
                "discount",
                "balance",
                "principal",
            )
        }
    )


def _snapshot_charge_label(code: str, accode: Any, account: str | None) -> str:
    parts = [f"Charge {code}"]
    if accode:
        parts.append(f"agency code {accode}")
    if account:
        parts.append(f"account {account}")
    return ", ".join(parts)


def _tax_label(period: str | None) -> str:
    return f"Period {period}" if period else "Property tax"


def _charge_label(charge_type: str | None, account: str | None) -> str | None:
    if not charge_type:
        return None
    if charge_type.upper() == "TAX":
        return "Property tax"
    return f"{charge_type}, account {_account(account)}" if _account(account) else charge_type


def _account(value: Any) -> str | None:
    text = str(value or "").strip().lstrip("0")
    return text or None


def _sum(values: Any) -> Decimal | None:
    items = list(values)
    if not items or any(item is None for item in items):
        return None
    return sum(items, Decimal(0))


def _money(value: Any) -> Decimal | None:
    """The amount, or None when it is missing or isn't a finite number."""
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _year(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdecimal() and 1900 <= int(text) <= 2200 else None


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).date()
    except ValueError:
        return None


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None
