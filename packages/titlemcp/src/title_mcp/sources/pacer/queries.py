"""What a caller may ask the PACER Case Locator, and the request body each becomes.

Every check here runs before anything is sent. PACER bills a search by the page it
returns, so a search that would be refused, or that names nobody and nothing, is
stopped with a plain message instead of being paid for.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from title_mcp.sources.pacer.common import MAX_PAGES, PacerClientError


class PacerCourtType(StrEnum):
    """The court types the Case Locator searches. ``ALL`` sends no jurisdiction type."""

    ALL = "all"
    BANKRUPTCY = "bankruptcy"
    CIVIL = "civil"
    CRIMINAL = "criminal"
    APPELLATE = "appellate"
    MULTIDISTRICT = "multidistrict"


# PCL API guide, section 10: the jurisdictionType codes.
_JURISDICTION_CODES = {
    PacerCourtType.BANKRUPTCY: "bk",
    PacerCourtType.CIVIL: "cv",
    PacerCourtType.CRIMINAL: "cr",
    PacerCourtType.APPELLATE: "ap",
    PacerCourtType.MULTIDISTRICT: "mdl",
}

_COURT_ID = re.compile(r"[A-Za-z0-9]{1,6}")
_CASE_TYPE = re.compile(r"[A-Za-z0-9.]{1,6}")
_NATURE_OF_SUIT = re.compile(r"\d{3,4}")
_CHAPTER = re.compile(r"\d{1,3}")
_CASE_NUMBER = re.compile(r"(?=.*\d)[A-Za-z0-9: -]{4,30}")
_ROLE = re.compile(r"[A-Za-z0-9.:-]{1,10}")


def _as_list(value: Any) -> Any:
    """A list of trimmed strings from one value or several; anything else is left to fail."""

    if value is None:
        return []
    if isinstance(value, str | int):
        return [str(value).strip()] if str(value).strip() else []
    if isinstance(value, list | tuple):
        return [str(item).strip() for item in value if str(item).strip()]
    return value


class PacerBankruptcySearchQuery(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    ssn: str | None = None
    ssn4: str | None = None
    last_name: str | None = None
    first_name: str | None = None
    middle_name: str | None = None
    tax_id_type: str | None = None
    business_name: str | None = None
    court_id: str | None = None
    case_number: str | None = None
    case_year_from: int | None = None
    case_year_to: int | None = None
    exact_name_match: bool = False

    @field_validator("tax_id_type")
    @classmethod
    def normalize_tax_id_type(cls, value: str | None) -> str | None:
        return value.upper() if value else None


class _CaseFilters(BaseModel):
    """The case criteria a party search and a case search share (guide, section 10.a)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    court_type: PacerCourtType = PacerCourtType.ALL
    court_ids: list[str] = Field(default_factory=list)
    case_number: str | None = None
    case_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    case_types: list[str] = Field(default_factory=list)
    date_filed_from: date | None = None
    date_filed_to: date | None = None
    date_closed_from: date | None = None
    date_closed_to: date | None = None
    date_dismissed_from: date | None = None
    date_dismissed_to: date | None = None
    date_discharged_from: date | None = None
    date_discharged_to: date | None = None
    chapters: list[str] = Field(default_factory=list)
    nature_of_suit: list[str] = Field(default_factory=list)
    page: int = Field(default=1, ge=1, le=MAX_PAGES)

    @field_validator("court_ids", "case_types", "chapters", "nature_of_suit", mode="before")
    @classmethod
    def one_or_many(cls, value: Any) -> Any:
        return _as_list(value)


class PacerPartySearchQuery(_CaseFilters):
    """A search of the parties to federal cases (guide, section 10.b)."""

    last_name: str | None = Field(default=None, max_length=200)
    first_name: str | None = Field(default=None, max_length=40)
    middle_name: str | None = Field(default=None, max_length=40)
    generation: str | None = Field(default=None, max_length=5)
    business_name: str | None = Field(default=None, max_length=200)
    exact_name_match: bool = False
    ssn: str | None = None
    ssn4: str | None = None
    party_type: str | None = Field(default=None, max_length=10)
    roles: list[str] = Field(default_factory=list)
    case_year_from: int | None = Field(default=None, ge=1900, le=2100)
    case_year_to: int | None = Field(default=None, ge=1900, le=2100)

    @field_validator("roles", mode="before")
    @classmethod
    def one_or_many_roles(cls, value: Any) -> Any:
        return _as_list(value)


class PacerCaseSearchQuery(_CaseFilters):
    """A search of federal cases (guide, section 10.a)."""

    case_title: str | None = Field(default=None, max_length=254)
    jpml_number: int | None = Field(default=None, ge=1, le=999_999)


def build_bankruptcy_party_search_criteria(
    query: PacerBankruptcySearchQuery,
) -> dict[str, Any]:
    tax_id_type = (query.tax_id_type or "").upper()
    criteria: dict[str, Any] = {
        "jurisdictionType": "Bankruptcy",
        "exactNameMatch": "true" if query.exact_name_match else "false",
    }
    if query.court_id:
        criteria["courtId"] = query.court_id
    if query.case_number:
        criteria["caseNumberFull"] = query.case_number
    if query.case_year_from is not None:
        criteria["caseYearFrom"] = str(query.case_year_from)
    if query.case_year_to is not None:
        criteria["caseYearTo"] = str(query.case_year_to)

    has_person_identifiers = any(
        [
            query.last_name,
            query.first_name,
            query.middle_name,
            query.ssn,
            query.ssn4,
        ]
    )
    is_entity_search = tax_id_type == "EIN" or (
        bool(query.business_name) and not has_person_identifiers
    )

    if is_entity_search:
        business_name = clean_business_name(query.business_name or "")
        if not business_name:
            raise PacerClientError("Business name is required for PACER entity searches.")
        criteria["lastName"] = business_name[:69]
        return criteria

    last_name = clean_last_name_for_pacer(query.last_name or "")
    if not last_name:
        raise PacerClientError("Last name is required for PACER person searches.")
    criteria["lastName"] = last_name
    if query.first_name:
        criteria["firstName"] = query.first_name[:32]
    if query.middle_name:
        criteria["middleName"] = query.middle_name[:32]

    ssn = normalize_ssn(query.ssn or "")
    if ssn:
        if not is_valid_ssn_deep(ssn):
            raise PacerClientError("Invalid SSN based on SSA validation rules.")
        criteria["ssn"] = ssn
    ssn4 = normalize_ssn(query.ssn4 or "")
    if ssn4:
        if not re.fullmatch(r"\d{4}", ssn4):
            raise PacerClientError("SSN4 must be exactly four digits.")
        criteria["ssn4"] = ssn4
    return criteria


def build_party_search_criteria(query: PacerPartySearchQuery) -> dict[str, Any]:
    """The ``/parties/find`` request body for a party search in any court type.

    Party fields sit at the top level and the case filters in a nested ``courtCase``,
    as the guide's section 10.b lays them out.
    """

    if query.last_name and query.business_name:
        raise PacerClientError(
            "Send last_name for a person or business_name for an organisation, not both."
        )
    name = query.last_name or query.business_name
    if not name:
        raise PacerClientError(
            "A party search needs a last name or a business name. PACER bills each page "
            "of results, so a search that names nobody is not sent."
        )
    if query.business_name and (query.first_name or query.middle_name or query.generation):
        raise PacerClientError("First name, middle name and generation go with last_name.")

    criteria: dict[str, Any] = {"lastName": name}
    if query.first_name:
        criteria["firstName"] = query.first_name
    if query.middle_name:
        criteria["middleName"] = query.middle_name
    if query.generation:
        criteria["generation"] = query.generation
    if query.exact_name_match:
        criteria["exactNameMatch"] = True

    # Guide, section 10.b: an SSN, EIN or TIN matches bankruptcy debtors only, and needs
    # a name with it. The one field carries all three, so SSA's issuing rules do not apply.
    tax_id = normalize_ssn(query.ssn or "")
    last_four = normalize_ssn(query.ssn4 or "")
    if (query.ssn or query.ssn4) and query.court_type not in (
        PacerCourtType.ALL,
        PacerCourtType.BANKRUPTCY,
    ):
        raise PacerClientError(
            "PACER matches an SSN, EIN or TIN against bankruptcy debtors only; leave it "
            f"out of a {query.court_type.value} search."
        )
    if query.ssn:
        if not re.fullmatch(r"\d{9}", tax_id):
            raise PacerClientError("An SSN, EIN or TIN is nine digits, with or without dashes.")
        criteria["ssn"] = tax_id
    if query.ssn4:
        if not re.fullmatch(r"\d{4}", last_four):
            raise PacerClientError("SSN4 must be exactly four digits.")
        criteria["ssn4"] = last_four

    if query.party_type:
        criteria["partyType"] = query.party_type
    if query.roles:
        if query.court_type == PacerCourtType.APPELLATE:
            # Guide, section 10.b: the index holds no party roles for appellate cases,
            # so a search with a role returns none of them.
            raise PacerClientError(
                "PACER holds no party roles for appellate cases; a search with a role "
                "would return none. Leave roles out of an appellate search."
            )
        _each(query.roles, _ROLE, "A party role is a court's short code, such as db or dft.")
        criteria["role"] = list(query.roles)

    _years(query.case_year_from, query.case_year_to)
    if query.case_year_from is not None:
        criteria["caseYearFrom"] = query.case_year_from
    if query.case_year_to is not None:
        criteria["caseYearTo"] = query.case_year_to

    jurisdiction = _JURISDICTION_CODES.get(query.court_type)
    if jurisdiction:
        criteria["jurisdictionType"] = jurisdiction
    if query.court_ids:
        criteria["courtId"] = _court_ids(query.court_ids)
    if query.case_number:
        criteria["caseNumberFull"] = _case_number(query.case_number)
    if query.case_id is not None:
        criteria["caseId"] = query.case_id

    court_case = _case_filter_criteria(query)
    if court_case:
        criteria["courtCase"] = court_case
    return criteria


def build_case_search_criteria(query: PacerCaseSearchQuery) -> dict[str, Any]:
    """The ``/cases/find`` request body (guide, section 10.a)."""

    if not (
        query.case_number or query.case_title or query.case_id is not None or query.jpml_number
    ):
        raise PacerClientError(
            "A case search needs a case number, a case title or a case id. PACER bills "
            "each page of results, so a search that names no case is not sent."
        )
    criteria: dict[str, Any] = {}
    jurisdiction = _JURISDICTION_CODES.get(query.court_type)
    if jurisdiction:
        criteria["jurisdictionType"] = jurisdiction
    if query.case_id is not None:
        criteria["caseId"] = query.case_id
    if query.case_number:
        criteria["caseNumberFull"] = _case_number(query.case_number)
    if query.case_title:
        # Guide, section 10.a: matching is "starts with", and the value must begin
        # with a letter or a digit.
        if not query.case_title[0].isalnum():
            raise PacerClientError("A case title must begin with a letter or a digit.")
        criteria["caseTitle"] = query.case_title
    if query.court_ids:
        criteria["courtId"] = _court_ids(query.court_ids)
    criteria.update(_case_filter_criteria(query))
    if query.jpml_number is not None:
        if query.court_type != PacerCourtType.MULTIDISTRICT:
            raise PacerClientError("jpml_number goes with court_type multidistrict.")
        criteria["jpmlNumber"] = query.jpml_number
    return criteria


def _case_filter_criteria(query: _CaseFilters) -> dict[str, Any]:
    """Case types, date ranges, chapters and natures of suit, each checked first."""

    criteria: dict[str, Any] = {}
    if query.case_types:
        _each(query.case_types, _CASE_TYPE, "A case type is a short code, such as bk or cv.")
        criteria["caseType"] = list(query.case_types)
    for label, start, end, field in (
        ("date_filed", query.date_filed_from, query.date_filed_to, "dateFiled"),
        ("date_closed", query.date_closed_from, query.date_closed_to, "effectiveDateClosed"),
        ("date_dismissed", query.date_dismissed_from, query.date_dismissed_to, "dateDismissed"),
        (
            "date_discharged",
            query.date_discharged_from,
            query.date_discharged_to,
            "dateDischarged",
        ),
    ):
        if start and end and start > end:
            raise PacerClientError(f"{label}_from is after {label}_to.")
        if start:
            criteria[f"{field}From"] = start.isoformat()
        if end:
            criteria[f"{field}To"] = end.isoformat()

    bankruptcy_only = (
        query.chapters
        or query.date_dismissed_from
        or query.date_dismissed_to
        or query.date_discharged_from
        or query.date_discharged_to
    )
    if bankruptcy_only and query.court_type != PacerCourtType.BANKRUPTCY:
        raise PacerClientError(
            "Chapters and the dismissed and discharged dates apply to bankruptcy cases "
            "only; send them with court_type bankruptcy."
        )
    if query.chapters:
        _each(query.chapters, _CHAPTER, "A bankruptcy chapter is a number, such as 7 or 13.")
        criteria["federalBankruptcyChapter"] = list(query.chapters)
    if query.nature_of_suit:
        if query.court_type not in (PacerCourtType.CIVIL, PacerCourtType.APPELLATE):
            raise PacerClientError(
                "Nature of suit applies to civil and appellate cases only; send it with "
                "court_type civil or appellate."
            )
        _each(query.nature_of_suit, _NATURE_OF_SUIT, "A nature of suit is three or four digits.")
        criteria["natureOfSuit"] = list(query.nature_of_suit)
    return criteria


def _court_ids(values: list[str]) -> list[str]:
    _each(
        values,
        _COURT_ID,
        "A court id or region is up to six letters and digits, such as ohsb or oh.",
    )
    return list(values)


def _case_number(value: str) -> str:
    if not _CASE_NUMBER.fullmatch(value):
        raise PacerClientError(
            "A case number looks like 24-12345, 24-bk-12345 or 1:24-bk-12345 "
            "(office:year-type-number)."
        )
    return value


def _years(start: int | None, end: int | None) -> None:
    if start is not None and end is not None and start > end:
        raise PacerClientError("case_year_from is after case_year_to.")


def _each(values: list[str], pattern: re.Pattern[str], message: str) -> None:
    if any(not pattern.fullmatch(value) for value in values):
        raise PacerClientError(message)


def plain_validation_message(problem: ValidationError) -> str:
    """What was wrong with a query, by field, without repeating any value sent."""

    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'query'}: {error['msg']}"
        for error in problem.errors(include_input=False, include_url=False)
    )


def is_valid_ssn_deep(value: str) -> bool:
    digits = normalize_ssn(value)
    if not re.fullmatch(r"\d{9}", digits):
        return False
    area, group, serial = digits[:3], digits[3:5], digits[5:]
    if area == "000" or area == "666" or area.startswith("9"):
        return False
    if group == "00" or serial == "0000":
        return False
    return digits not in {"123456789", "219099999", "078051120"}


def normalize_ssn(value: str) -> str:
    return re.sub(r"[^\d]", "", value or "")


def clean_last_name_for_pacer(last_name: str) -> str:
    if not last_name:
        return ""
    value = last_name.strip()
    if "," in value:
        value = value.split(",", 1)[0].strip()
    if " - " in value:
        value = value.split(" - ", 1)[0].strip()
    return value[:69]


def clean_business_name(name: str) -> str:
    return name.strip()[:128] if name else ""


def redacted_query(query: BaseModel) -> dict[str, Any]:
    payload = query.model_dump(mode="json")
    if payload.get("ssn"):
        payload["ssn"] = _redacted_ssn(str(payload["ssn"]))
    if payload.get("ssn4"):
        payload["ssn4"] = "****"
    return payload


def redacted_criteria(criteria: dict[str, Any]) -> dict[str, Any]:
    payload = dict(criteria)
    if payload.get("ssn"):
        payload["ssn"] = _redacted_ssn(str(payload["ssn"]))
    if payload.get("ssn4"):
        payload["ssn4"] = "****"
    return payload


def _redacted_ssn(value: str) -> str:
    digits = normalize_ssn(value)
    return f"***-**-{digits[-4:]}" if len(digits) >= 4 else "***-**-****"


def _validate_party_search_criteria(criteria: dict[str, Any]) -> None:
    valid = {
        "reportId",
        "courtId",
        "caseId",
        "caseNumberFull",
        "lastName",
        "firstName",
        "middleName",
        "generation",
        "partyType",
        "partyRole",
        "role",
        "exactNameMatch",
        "caseYearFrom",
        "caseYearTo",
        "jurisdictionType",
        "ssn",
        "ssn4",
        "courtCase",
    }
    bad = set(criteria) - valid
    if bad:
        raise PacerClientError(f"Invalid PACER search keys: {', '.join(sorted(bad))}")
