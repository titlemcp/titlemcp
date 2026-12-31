"""A parcel's property tax status: what was billed, what's paid, and what's still owed.

Collectors publish this in different shapes. DC publishes one row per parcel
with the current year's installments and a run of prior years. Hennepin keeps
running totals of tax billed and paid. Ohio's auditors list each year's net tax
and the amount paid. These models are the one shape every tax connector maps
into.

An answer here is a reading of the collector's record as of its date, not a
tax certificate. Every result is marked for human review.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from title_mcp.domain.models import Jurisdiction


class TaxStatus(StrEnum):
    #: Nothing is owed on any year or charge shown.
    PAID = "paid"
    #: Something is owed, and none of it is past its due date.
    DUE = "due"
    #: Something is owed after its due date, or on a year before the latest.
    PAST_DUE = "past_due"
    #: The collector has the parcel but shows no balances to judge by.
    UNKNOWN = "unknown"
    PARCEL_NOT_FOUND = "parcel_not_found"


class TaxInstallment(BaseModel):
    """One installment of a year's tax: a half, a quarter, or a due date."""

    model_config = ConfigDict(str_strip_whitespace=True)

    label: str | None = None
    due_on: date | None = None
    billed: Decimal | None = None
    paid: Decimal | None = None
    #: Interest charged on the installment, where the collector shows it apart.
    interest: Decimal | None = None
    #: Penalties and fees charged on the installment, where the collector shows them apart.
    fees: Decimal | None = None
    #: An early-payment discount taken off the installment.
    discount: Decimal | None = None
    balance: Decimal | None = None
    #: Which source the balance is from, where a connector reads more than one.
    balance_source: str | None = None


class TaxYear(BaseModel):
    """One tax year's bill, as the collector shows it."""

    model_config = ConfigDict(str_strip_whitespace=True)

    tax_year: int = Field(ge=1900, le=2200)
    billed: Decimal | None = None
    paid: Decimal | None = None
    #: Penalties, interest and fees, where the collector shows them apart.
    penalties: Decimal | None = None
    balance: Decimal | None = None
    installments: list[TaxInstallment] = Field(default_factory=list)
    #: The collector's own flags; None where it doesn't say.
    delinquent: bool | None = None
    tax_sale: bool | None = None
    notes: list[str] = Field(default_factory=list)


class TaxCharge(BaseModel):
    """A charge billed with the tax but apart from it, such as a special assessment."""

    model_config = ConfigDict(str_strip_whitespace=True)

    label: str
    due_on: date | None = None
    billed: Decimal | None = None
    paid: Decimal | None = None
    interest: Decimal | None = None
    fees: Decimal | None = None
    balance: Decimal | None = None
    #: Which source the balance is from, where a connector reads more than one.
    balance_source: str | None = None


class TaxPayment(BaseModel):
    """One payment the collector shows on the parcel's account."""

    model_config = ConfigDict(str_strip_whitespace=True)

    #: The day the payment was made.
    paid_on: date | None = None
    #: The day the collector credits it to, which can be a later due date.
    credited_on: date | None = None
    #: The amount paid, as a positive number; negative when a payment was reversed.
    amount: Decimal
    #: What it paid, in the collector's words, such as a tax or a charge's name.
    applies_to: str | None = None
    tax_year: int | None = Field(default=None, ge=1900, le=2200)
    period: str | None = None
    #: The collector's payment number.
    reference: str | None = None


class PropertyTaxQuery(BaseModel):
    """The parcel to read, by the collector's own parcel or account number."""

    model_config = ConfigDict(str_strip_whitespace=True)

    parcel_id: str = Field(min_length=1)


class TaxParcel(BaseModel):
    """What a tax connector read for one parcel, before it is judged."""

    model_config = ConfigDict(str_strip_whitespace=True)

    parcel_id: str
    taxpayer_name: str | None = None
    property_address: str | None = None
    collector: str | None = None
    #: Newest first.
    years: list[TaxYear] = Field(default_factory=list)
    other_charges: list[TaxCharge] = Field(default_factory=list)
    #: Newest first.
    payments: list[TaxPayment] = Field(default_factory=list)
    #: When the collector's data was extracted, where it says.
    data_as_of: date | None = None
    #: Whether balances of zero here mean nothing is owed. A snapshot that can
    #: miss bills issued after its date can't say so, and then nothing owed is
    #: reported as unknown rather than paid.
    confirms_nothing_owed: bool = True
    #: What the collector's record says that the amounts don't, such as a lien.
    notes: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class TaxSource(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    source_id: str
    source_name: str | None = None
    source_url: str | None = None
    retrieved_at: str | None = None
    data_as_of: date | None = None
    #: How often the collector refreshes what it publishes, in its own words.
    refreshed: str | None = None


class PropertyTaxStatusRecord(BaseModel):
    """One parcel's property tax status from the collector's record."""

    model_config = ConfigDict(str_strip_whitespace=True)

    schema_name: str = "title_mcp.property_tax_status"
    schema_version: str = "1.0"
    record_type: Literal["property_tax_status"] = "property_tax_status"
    source: TaxSource
    jurisdiction: Jurisdiction
    query: PropertyTaxQuery
    status: TaxStatus
    parcel_id: str | None = None
    taxpayer_name: str | None = None
    property_address: str | None = None
    collector: str | None = None
    years: list[TaxYear] = Field(default_factory=list)
    other_charges: list[TaxCharge] = Field(default_factory=list)
    payments: list[TaxPayment] = Field(default_factory=list)
    #: Everything still owed across the years and charges shown. None when it
    #: can't be told, as when any one balance is unknown; never reported as zero.
    total_balance: Decimal | None = None
    #: What is owed after its due date, and what is owed but not yet due, where
    #: every amount owed has a due date.
    past_due_balance: Decimal | None = None
    upcoming_balance: Decimal | None = None
    #: The day of the newest payment shown.
    last_payment_on: date | None = None
    notes: list[str] = Field(default_factory=list)
    requires_human_review: bool = True
    source_specific: dict[str, Any] = Field(default_factory=dict)


def unknown_balances(parcel: TaxParcel) -> int:
    """How many years and charges the collector shows without a balance."""
    return sum(year.balance is None for year in parcel.years) + sum(
        charge.balance is None for charge in parcel.other_charges
    )


def tax_status(parcel: TaxParcel, today: date) -> TaxStatus:
    """Paid, due or past due, judged only from the balances and dates shown.

    One unknown balance is enough to keep a parcel from being paid."""
    owed_years = [
        year
        for year in parcel.years
        if (year.balance or 0) > 0
        # An installment known to be owed counts even when the year's sum isn't known.
        or (year.balance is None and any((i.balance or 0) > 0 for i in year.installments))
    ]
    owed_charges = [charge for charge in parcel.other_charges if (charge.balance or 0) > 0]
    known = [year.balance for year in parcel.years if year.balance is not None] + [
        charge.balance for charge in parcel.other_charges if charge.balance is not None
    ]
    if not known and not owed_years:
        return TaxStatus.UNKNOWN
    if not owed_years and not owed_charges:
        if unknown_balances(parcel) or not parcel.confirms_nothing_owed:
            return TaxStatus.UNKNOWN
        return TaxStatus.PAID
    if any(charge.due_on is not None and charge.due_on < today for charge in owed_charges):
        return TaxStatus.PAST_DUE
    latest = max(year.tax_year for year in parcel.years) if parcel.years else None
    for year in owed_years:
        if latest is not None and year.tax_year < latest:
            return TaxStatus.PAST_DUE
        if year.delinquent or year.tax_sale:
            return TaxStatus.PAST_DUE
        if any(
            (installment.balance or 0) > 0
            and installment.due_on is not None
            and installment.due_on < today
            for installment in year.installments
        ):
            return TaxStatus.PAST_DUE
    return TaxStatus.DUE


def total_balance(parcel: TaxParcel) -> Decimal | None:
    """The sum of every balance, or None when it wouldn't be the whole amount owed.

    That is when a balance is unknown, and when credits on some lines cancel out
    what others owe, since a credit isn't known to apply to another charge."""
    if unknown_balances(parcel):
        return None
    balances = [year.balance for year in parcel.years if year.balance is not None] + [
        charge.balance for charge in parcel.other_charges if charge.balance is not None
    ]
    if not balances:
        return None
    total = sum(balances, Decimal(0))
    if total <= 0 and (
        not parcel.confirms_nothing_owed or any(balance > 0 for balance in balances)
    ):
        return None
    return total


def balances_by_due_date(parcel: TaxParcel, today: date) -> tuple[Decimal | None, Decimal | None]:
    """What is owed past its due date, and what is owed but not yet due.

    Both are None unless every amount owed has a due date and the two add up to
    the total: a year's balance with no installments can't be placed on either
    side, and neither can an unknown balance or a credit.
    """
    total = total_balance(parcel)
    if total is None:
        return None, None
    owed: list[tuple[date | None, Decimal]] = []
    for year in parcel.years:
        if (year.balance or 0) <= 0:
            continue
        dated = [i for i in year.installments if (i.balance or 0) > 0]
        if dated and sum((i.balance or Decimal(0)) for i in dated) == year.balance:
            owed.extend((i.due_on, i.balance or Decimal(0)) for i in dated)
        else:
            owed.append((None, year.balance or Decimal(0)))
    owed.extend(
        (charge.due_on, charge.balance or Decimal(0))
        for charge in parcel.other_charges
        if (charge.balance or 0) > 0
    )
    if not owed:
        return (total, total) if total == 0 else (None, None)
    if any(due_on is None for due_on, _ in owed):
        return None, None
    past_due = sum((amount for due_on, amount in owed if due_on and due_on < today), Decimal(0))
    upcoming = sum((amount for due_on, amount in owed if due_on and due_on >= today), Decimal(0))
    return (past_due, upcoming) if past_due + upcoming == total else (None, None)
