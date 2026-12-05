from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from title_mcp.sources.pacer.common import PAGE_FEE_CENTS, PacerEnvironment


class PacerSearchCost(BaseModel):
    """What one page of a search cost.

    Read from the receipt PACER returns with the page. When a response carries no
    receipt it is one page at the per-page fee, and ``estimated`` says so. ``billed``
    is false in the QA environment, whose searches are not billable.
    """

    billable_pages: int
    fee_cents: int
    environment: str
    billed: bool
    estimated: bool = False


class PacerPageInfo(BaseModel):
    """Where a page of results sits in its search (guide, section 13: PAGE INFO)."""

    page: int
    more: bool
    total_pages: int | None = None
    total_results: int | None = None


class PacerBankruptcyCaseRecord(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    party_name: str
    first_name: str | None = None
    middle_name: str | None = None
    last_name: str | None = None
    business_name: str | None = None
    court_id: str | None = None
    case_number: str | None = None
    case_title: str | None = None
    case_id: str | None = None
    date_filed: str | None = None
    date_terminated: str | None = None
    bankruptcy_chapter: str | None = None
    disposition_method: str | None = None
    is_open: bool
    raw: dict[str, Any] = Field(default_factory=dict)


class PacerBankruptcySearchSummary(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title_officer_review_required: bool
    text: str


class PacerBankruptcySearchRecord(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    schema_name: str = "title_mcp.pacer_bankruptcy_search"
    schema_version: str = "1.0"
    record_type: str = "pacer_bankruptcy_search"
    source: dict[str, Any]
    query: dict[str, Any]
    search_criteria: dict[str, Any]
    result_count: int
    cases: list[PacerBankruptcyCaseRecord] = Field(default_factory=list)
    summary: PacerBankruptcySearchSummary
    duration_seconds: float
    page: int = 1
    more: bool = False
    cost: PacerSearchCost | None = None
    source_specific: dict[str, Any] = Field(default_factory=dict)


class PacerCaseRecord(BaseModel):
    """One case, as the Case Locator returns it (guide, section 13.a)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    court_id: str | None = None
    case_id: str | None = None
    case_number: str | None = None
    case_title: str | None = None
    case_type: str | None = None
    jurisdiction_type: str | None = None
    date_filed: str | None = None
    date_closed: str | None = None
    date_terminated: str | None = None
    date_reopened: str | None = None
    date_dismissed: str | None = None
    date_discharged: str | None = None
    bankruptcy_chapter: str | None = None
    disposition_method: str | None = None
    nature_of_suit: str | None = None
    case_link: str | None = None
    is_open: bool
    raw: dict[str, Any] = Field(default_factory=dict)


class PacerPartyRecord(PacerCaseRecord):
    """One party to a case (guide, section 13.b)."""

    party_name: str
    first_name: str | None = None
    middle_name: str | None = None
    last_name: str | None = None
    generation: str | None = None
    party_type: str | None = None
    party_role: str | None = None


class _PacerSearchRecord(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    schema_version: str = "1.0"
    source: dict[str, Any]
    query: dict[str, Any]
    search_criteria: dict[str, Any]
    result_count: int
    total_results: int | None = None
    total_pages: int | None = None
    page: int = 1
    more: bool = False
    cost: PacerSearchCost
    duration_seconds: float
    source_specific: dict[str, Any] = Field(default_factory=dict)


class PacerPartySearchRecord(_PacerSearchRecord):
    schema_name: str = "title_mcp.pacer_party_search"
    record_type: str = "pacer_party_search"
    parties: list[PacerPartyRecord] = Field(default_factory=list)


class PacerCaseSearchRecord(_PacerSearchRecord):
    schema_name: str = "title_mcp.pacer_case_search"
    record_type: str = "pacer_case_search"
    cases: list[PacerCaseRecord] = Field(default_factory=list)


def cost_from_receipt(receipt: Any, environment: PacerEnvironment) -> PacerSearchCost:
    """The cost of one page, from its receipt (guide, section 13: RECEIPT).

    ``billablePages`` and ``searchFee`` are used when both are present and readable;
    otherwise the page is counted as one at the per-page fee and marked estimated.
    """

    billed = environment == PacerEnvironment.PRODUCTION
    pages = fee_cents = None
    if isinstance(receipt, dict):
        pages = _whole_number(receipt.get("billablePages"))
        fee_cents = _cents(receipt.get("searchFee"))
    estimated = pages is None or fee_cents is None
    if pages is None:
        pages = 1
    if fee_cents is None:
        fee_cents = pages * PAGE_FEE_CENTS
    return PacerSearchCost(
        billable_pages=pages,
        fee_cents=fee_cents,
        environment=environment.value,
        billed=billed,
        estimated=estimated,
    )


def page_info(raw: Any, requested_page: int) -> PacerPageInfo:
    """The 1-based page and whether another follows, from PACER's zero-based page info."""

    info = raw if isinstance(raw, dict) else {}
    number = _whole_number(info.get("number"))
    total_pages = _whole_number(info.get("totalPages"))
    page = number + 1 if number is not None else requested_page
    if isinstance(info.get("last"), bool):
        more = not info["last"]
    elif total_pages is not None:
        more = page < total_pages
    else:
        more = False
    return PacerPageInfo(
        page=page,
        more=more,
        total_pages=total_pages,
        total_results=_whole_number(info.get("totalElements")),
    )


def without_tax_ids(value: Any) -> Any:
    """A copy of a PACER payload with any SSN or last-four field removed, at any depth."""

    if isinstance(value, dict):
        return {
            key: without_tax_ids(item)
            for key, item in value.items()
            if str(key).lower() not in {"ssn", "ssn4"}
        }
    if isinstance(value, list):
        return [without_tax_ids(item) for item in value]
    return value


def case_record_from_party(party: dict[str, Any]) -> PacerBankruptcyCaseRecord:
    court_case = party.get("courtCase") or {}
    party_name = _party_name(party)
    date_terminated = _string(court_case.get("dateTermed") or party.get("dateTermed"))
    raw = dict(party)
    raw.pop("ssn", None)
    raw.pop("ssn4", None)
    return PacerBankruptcyCaseRecord(
        party_name=party_name,
        first_name=_string(party.get("firstName")),
        middle_name=_string(party.get("middleName")),
        last_name=_string(party.get("lastName")),
        business_name=_string(party.get("businessName")),
        court_id=_string(court_case.get("courtId") or party.get("courtId")),
        case_number=_string(court_case.get("caseNumberFull") or party.get("caseNumberFull")),
        case_title=_string(court_case.get("caseTitle") or party.get("caseTitle")),
        case_id=_string(court_case.get("caseId") or party.get("caseId")),
        date_filed=_string(court_case.get("dateFiled") or party.get("dateFiled")),
        date_terminated=date_terminated,
        bankruptcy_chapter=_string(
            court_case.get("bankruptcyChapter") or party.get("bankruptcyChapter")
        ),
        disposition_method=_string(
            court_case.get("dispositionMethod")
            or party.get("dispositionMethod")
            or party.get("disposition")
        ),
        is_open=not bool(date_terminated),
        raw=raw,
    )


def case_record(case: dict[str, Any]) -> PacerCaseRecord:
    return PacerCaseRecord(**_case_fields(case, {}), raw=case)


def party_record(party: dict[str, Any]) -> PacerPartyRecord:
    court_case = party.get("courtCase")
    return PacerPartyRecord(
        **_case_fields(court_case if isinstance(court_case, dict) else {}, party),
        party_name=_party_name(party),
        first_name=_string(party.get("firstName")),
        middle_name=_string(party.get("middleName")),
        last_name=_string(party.get("lastName")),
        generation=_string(party.get("generation")),
        party_type=_string(party.get("partyType")),
        party_role=_string(party.get("partyRole")),
        raw=party,
    )


def _case_fields(case: dict[str, Any], party: dict[str, Any]) -> dict[str, Any]:
    """The case fields of a result, read from the case and then from the party row.

    A case is open when it has neither a termination date nor an effective closing date.
    """

    def first(*names: str) -> str | None:
        for name in names:
            found = _string(case.get(name)) or _string(party.get(name))
            if found:
                return found
        return None

    date_closed = first("effectiveDateClosed")
    date_terminated = first("dateTermed")
    return {
        "court_id": first("courtId"),
        "case_id": first("caseId"),
        "case_number": first("caseNumberFull"),
        "case_title": first("caseTitle"),
        "case_type": first("caseType"),
        "jurisdiction_type": first("jurisdictionType"),
        "date_filed": first("dateFiled"),
        "date_closed": date_closed,
        "date_terminated": date_terminated,
        "date_reopened": first("dateReopened"),
        "date_dismissed": first("dateDismissed"),
        "date_discharged": first("dateDischarged"),
        "bankruptcy_chapter": first("bankruptcyChapter"),
        "disposition_method": first("dispositionMethod", "disposition"),
        "nature_of_suit": first("natureOfSuit"),
        "case_link": first("caseLink"),
        "is_open": not (date_closed or date_terminated),
    }


def case_summary_line(case: PacerBankruptcyCaseRecord) -> str:
    year = (case.date_filed or "")[:4]
    parts = [case.party_name]
    if case.bankruptcy_chapter:
        parts.append(f"Ch.{case.bankruptcy_chapter}")
    if case.disposition_method:
        parts.append(case.disposition_method)
    if year:
        parts.append(year)
    if case.court_id:
        parts.append(case.court_id.upper())
    if case.case_number:
        parts.append(case.case_number)
    return " - ".join(parts)


def bankruptcy_search_summary(
    cases: list[PacerBankruptcyCaseRecord],
) -> PacerBankruptcySearchSummary:
    if not cases:
        return PacerBankruptcySearchSummary(
            title_officer_review_required=False,
            text=(
                "TITLE OFFICER REVIEW IS NOT REQUIRED\n\nNo bankruptcy cases found for this search."
            ),
        )

    review_required = any(case.is_open for case in cases)
    review_line = (
        "TITLE OFFICER REVIEW IS REQUIRED"
        if review_required
        else "TITLE OFFICER REVIEW IS NOT REQUIRED"
    )
    detail_lines = [case_summary_line(case) for case in cases]
    return PacerBankruptcySearchSummary(
        title_officer_review_required=review_required,
        text=f"{review_line}\n\n" + "\n".join(detail_lines),
    )


def _party_name(party: dict[str, Any]) -> str:
    name = " ".join(
        part
        for part in [
            _string(party.get("firstName")),
            _string(party.get("middleName")),
            _string(party.get("lastName")),
        ]
        if part
    )
    return name or _string(party.get("businessName")) or "Unknown party"


def _string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _whole_number(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(str(value).strip())
    except ValueError:
        return None
    return number if number >= 0 else None


def _cents(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return int((amount * 100).to_integral_value())
