"""One lot's charges, from the open data snapshot and the portal, as a ``TaxParcel``.

The snapshot has every charge for the current periods, paid or not, with what
was billed and collected, but only as of its quarterly date. The portal has the
open charges today, with interest, and the payments. Read together:

- a charge in both takes its billed amount from the snapshot and what is open,
  its interest and fees from the portal;
- a charge the snapshot had open that the portal no longer lists was paid since
  the snapshot, so it is open no longer;
- a charge only the portal lists was billed since the snapshot.

Property tax lines become each fiscal year's installments; the other agencies'
charges billed with the tax become other charges, each with its due date.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

from title_mcp.domain.tax import TaxCharge, TaxInstallment, TaxParcel, TaxPayment, TaxYear
from titlemcp_us_ny_tax.bbl import Bbl
from titlemcp_us_ny_tax.portal import PortalAccount, PortalChargeLine

COLLECTOR = "New York City Department of Finance"
WATER_NOTE = (
    "Water and sewer charges are billed by the Department of Environmental Protection and "
    "are not included. Order a DEP title read for them."
)


class _Line(BaseModel):
    key: tuple[str, ...]
    is_tax: bool
    #: Whether the charge has an account number to match it by.
    has_account: bool = True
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


def tax_parcel(
    bbl: Bbl,
    *,
    snapshot_rows: list[dict[str, Any]] | None,
    snapshot_date: date | None,
    portal: PortalAccount | None,
    notes: list[str] | None = None,
) -> TaxParcel:
    """The lot's charges, payments and data date, read from whichever sources answered."""
    notes = list(notes or [])
    snapshot = _snapshot_lines(snapshot_rows or [])
    page = portal.balance if portal and portal.found else None
    sources: list[str] = []
    if snapshot_rows is not None:
        sources.append("open_data_snapshot")
    if page is not None:
        sources.append("portal")
    raw: dict[str, Any] = {
        "bbl": bbl.id,
        "sources": sources,
        "open_data_extract": snapshot_date.isoformat() if snapshot_date else None,
    }

    if page is not None:
        lines, paid_since, new_since = _merge(snapshot, page.lines)
        data_as_of = (portal.data_current_as_of if portal else None) or page.balance_as_of
        confirms = page.shows_account
        raw.update(
            {
                "portal_balance_as_of": _iso(page.balance_as_of),
                "portal_data_current_as_of": _iso(portal.data_current_as_of if portal else None),
                "paid_since_snapshot": paid_since,
                "billed_since_snapshot": new_since,
            }
        )
        notes.append(
            "Balances are from NYC Finance's Property Tax Public Access portal as of "
            f"{_iso(page.balance_as_of) or 'the day read'}; payments made that day aren't shown."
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
        if paid_since:
            notes.append(
                f"{paid_since} charge(s) open in the open data snapshot have been paid since."
            )
        if new_since:
            notes.append(f"{new_since} charge(s) on the portal were billed after the snapshot.")
        if portal and not portal.payments_read:
            notes.append("The portal's Payment History couldn't be read; payments aren't listed.")
    else:
        lines = snapshot
        data_as_of = snapshot_date
        confirms = False
        if snapshot_rows is not None:
            notes.append(
                "From NYC Finance's Property Charges Balance open data, a quarterly snapshot "
                f"dated {_iso(snapshot_date) or 'an unknown day'}. Payments made and bills issued "
                "since then aren't shown, so nothing owed isn't read as paid. Confirm with NYC "
                "Finance before closing."
            )
            if not snapshot:
                notes.append("The snapshot has no charges for this lot.")
    notes.append(WATER_NOTE)

    payments = [
        TaxPayment(
            paid_on=payment.paid_on,
            credited_on=payment.credited_on,
            amount=payment.amount,
            applies_to=_payment_label(payment.charge_type, payment.account_id),
            tax_year=payment.tax_year,
            period=payment.period,
            reference=payment.reference,
        )
        for payment in (portal.payments if portal and portal.found else [])
    ]
    return TaxParcel(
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
            )
            for line in sorted(
                (line for line in lines if not line.is_tax or _fiscal_year(line) is None),
                key=lambda line: (line.due_on or date.min, line.label),
                reverse=True,
            )
        ],
        payments=payments,
        data_as_of=data_as_of,
        confirms_nothing_owed=confirms,
        notes=notes,
        raw=raw,
    )


def _snapshot_lines(rows: list[dict[str, Any]]) -> list[_Line]:
    merged: OrderedDict[tuple[str, ...], _Line] = OrderedDict()
    for row in rows:
        code = str(row.get("code") or "").upper()
        due_on = _date(row.get("due_date"))
        cycle = str(row.get("cycle") or "")
        period = cycle[:-1] if cycle[:-1].isdigit() else (cycle or None)
        is_tax = code == "CHG"
        account = _account(row.get("account_id"))
        if is_tax:
            key: tuple[str, ...] = ("TAX", _iso(due_on) or "")
            label = f"Period {period}" if period else "Property tax"
        else:
            key = ("CHARGE", account or f"{code}:{row.get('projno') or ''}", _iso(due_on) or "")
            label = _snapshot_charge_label(code, row.get("accode"), account)
        line = _Line(
            key=key,
            is_tax=is_tax,
            has_account=is_tax or account is not None,
            label=label,
            tax_year=_int(row.get("taxyear")),
            period=period,
            due_on=due_on,
            billed=_money(row.get("sum_liab")),
            paid=_money(row.get("sum_coll")),
            interest=_money(row.get("sum_int")),
            discount=_money(row.get("sum_dsc")),
            balance=_money(row.get("sum_bal")),
        )
        if key in merged:
            merged[key] = _add(merged[key], line)
        else:
            merged[key] = line
    return list(merged.values())


def _merge(
    snapshot: list[_Line], open_lines: list[PortalChargeLine]
) -> tuple[list[_Line], int, int]:
    by_key = {line.key: line for line in snapshot}
    portal_by_key: OrderedDict[tuple[str, ...], _Line] = OrderedDict()
    for open_line in open_lines:
        line = _portal_line(open_line)
        if line.key in portal_by_key:
            portal_by_key[line.key] = _add(portal_by_key[line.key], line)
        else:
            portal_by_key[line.key] = line
    _pair_charges_without_accounts(snapshot, portal_by_key)
    out: list[_Line] = []
    paid_since = 0
    for line in snapshot:
        live = portal_by_key.get(line.key)
        if live is None:
            if (line.balance or 0) > 0:
                paid_since += 1
                out.append(
                    line.model_copy(
                        update={"balance": Decimal("0.00"), "paid": None, "interest": None}
                    )
                )
            else:
                out.append(line)
            continue
        remaining_charge = (live.billed or Decimal(0)) if live.billed is not None else None
        paid = (
            line.billed - remaining_charge
            if line.billed is not None
            and remaining_charge is not None
            and line.billed >= remaining_charge
            else None
        )
        out.append(
            line.model_copy(
                update={
                    "label": live.label,
                    "balance": live.balance,
                    "interest": live.interest,
                    "fees": live.fees,
                    "discount": live.discount,
                    "paid": paid,
                }
            )
        )
    new_since = 0
    for key, live in portal_by_key.items():
        if key not in by_key:
            new_since += 1
            out.append(live.model_copy(update={"billed": None, "paid": None}))
    return out, paid_since, new_since


def _pair_charges_without_accounts(
    snapshot: list[_Line], portal_by_key: OrderedDict[tuple[str, ...], _Line]
) -> None:
    """Match charges that have no account number by due date, when that is unambiguous.

    Some agency charges have no account number on either side, so their keys
    can't agree. One such charge per due date on each side is the same charge;
    with more than one, none is paired, and each side's is kept apart.
    """
    snapshot_keys = {line.key for line in snapshot}
    loose_snapshot: dict[str, list[_Line]] = {}
    for line in snapshot:
        if not line.has_account and line.key not in portal_by_key:
            loose_snapshot.setdefault(line.key[-1], []).append(line)
    loose_portal: dict[str, list[tuple[str, ...]]] = {}
    for key, line in portal_by_key.items():
        if not line.has_account and key not in snapshot_keys:
            loose_portal.setdefault(key[-1], []).append(key)
    for due, lines in loose_snapshot.items():
        keys = loose_portal.get(due, [])
        if len(lines) == 1 and len(keys) == 1:
            portal_by_key[lines[0].key] = portal_by_key.pop(keys[0])


def _portal_line(line: PortalChargeLine) -> _Line:
    due = _iso(line.due_on) or ""
    if line.is_tax:
        key: tuple[str, ...] = ("TAX", due)
        label = f"Period {line.period}" if line.period else "Property tax"
    else:
        account = _account(line.account_id)
        key = ("CHARGE", account or f"{line.charge_type}:", due)
        label = _payment_label(line.charge_type, account) or line.charge_type
    return _Line(
        key=key,
        is_tax=line.is_tax,
        has_account=line.is_tax or _account(line.account_id) is not None,
        label=label,
        tax_year=line.tax_year,
        period=line.period,
        due_on=line.due_on,
        # The charge still open; replaced with the snapshot's billed amount when it has one.
        billed=line.charge,
        interest=line.interest,
        fees=line.fees,
        discount=abs(line.discount),
        balance=line.total,
    )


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
                    (line.interest or Decimal(0)) + (line.fees or Decimal(0)) for line in year_lines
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


def _add(a: _Line, b: _Line) -> _Line:
    def plus(x: Decimal | None, y: Decimal | None) -> Decimal | None:
        return None if x is None and y is None else (x or Decimal(0)) + (y or Decimal(0))

    return a.model_copy(
        update={
            field: plus(getattr(a, field), getattr(b, field))
            for field in ("billed", "paid", "interest", "fees", "discount", "balance")
        }
    )


def _snapshot_charge_label(code: str, accode: Any, account: str | None) -> str:
    parts = [f"Charge {code}"]
    if accode:
        parts.append(f"agency code {accode}")
    if account:
        parts.append(f"account {account}")
    return ", ".join(parts)


def _payment_label(charge_type: str | None, account: str | None) -> str | None:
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
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _int(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() else None


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).date()
    except ValueError:
        return None


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None
