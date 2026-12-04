"""The U.S. Courts' PACER Authentication API and PACER Case Locator (PCL) API.

``account`` reads the account a call runs under, ``client`` talks to the two APIs,
``queries`` turns what a caller asks into a request body, ``records`` shapes what
comes back, and ``source`` holds the connectors the tools call.
"""

from __future__ import annotations

from title_mcp.sources.pacer.account import (
    PACER_CLIENT_CODE_HEADER,
    PACER_FILER_HEADER,
    PACER_OTP_HEADER,
    PACER_PASSWORD_HEADER,
    PACER_TOTP_SECRET_HEADER,
    PACER_USERNAME_HEADER,
    PacerCredentials,
    credentials_from_headers,
)
from title_mcp.sources.pacer.client import PacerClient, PacerLoginOutcome
from title_mcp.sources.pacer.common import (
    MAX_PAGES,
    PAGE_FEE_CENTS,
    PAGE_SIZE,
    PacerClientError,
    PacerEnvironment,
    PacerHttpError,
    PacerNotSentError,
)
from title_mcp.sources.pacer.queries import (
    PacerBankruptcySearchQuery,
    PacerCaseSearchQuery,
    PacerCourtType,
    PacerPartySearchQuery,
    build_bankruptcy_party_search_criteria,
    build_case_search_criteria,
    build_party_search_criteria,
    clean_business_name,
    clean_last_name_for_pacer,
    is_valid_ssn_deep,
    normalize_ssn,
    redacted_criteria,
    redacted_query,
)
from title_mcp.sources.pacer.records import (
    PacerBankruptcyCaseRecord,
    PacerBankruptcySearchRecord,
    PacerBankruptcySearchSummary,
    PacerCaseRecord,
    PacerCaseSearchRecord,
    PacerPartyRecord,
    PacerPartySearchRecord,
    PacerSearchCost,
    bankruptcy_search_summary,
    cost_from_receipt,
)
from title_mcp.sources.pacer.source import (
    PacerBankruptcySourceConnector,
    PacerCaseLocatorSourceConnector,
    PacerLoginCheck,
    PacerLoginCheckStatus,
    PacerSearchResult,
)
from title_mcp.sources.pacer.totp import totp

__all__ = [
    "MAX_PAGES",
    "PACER_CLIENT_CODE_HEADER",
    "PACER_FILER_HEADER",
    "PACER_OTP_HEADER",
    "PACER_PASSWORD_HEADER",
    "PACER_TOTP_SECRET_HEADER",
    "PACER_USERNAME_HEADER",
    "PAGE_FEE_CENTS",
    "PAGE_SIZE",
    "PacerBankruptcyCaseRecord",
    "PacerBankruptcySearchQuery",
    "PacerBankruptcySearchRecord",
    "PacerBankruptcySearchSummary",
    "PacerBankruptcySourceConnector",
    "PacerCaseLocatorSourceConnector",
    "PacerCaseRecord",
    "PacerCaseSearchQuery",
    "PacerCaseSearchRecord",
    "PacerClient",
    "PacerClientError",
    "PacerCourtType",
    "PacerCredentials",
    "PacerEnvironment",
    "PacerHttpError",
    "PacerLoginCheck",
    "PacerLoginCheckStatus",
    "PacerLoginOutcome",
    "PacerNotSentError",
    "PacerPartyRecord",
    "PacerPartySearchQuery",
    "PacerPartySearchRecord",
    "PacerSearchCost",
    "PacerSearchResult",
    "bankruptcy_search_summary",
    "build_bankruptcy_party_search_criteria",
    "build_case_search_criteria",
    "build_party_search_criteria",
    "clean_business_name",
    "clean_last_name_for_pacer",
    "cost_from_receipt",
    "credentials_from_headers",
    "is_valid_ssn_deep",
    "normalize_ssn",
    "redacted_criteria",
    "redacted_query",
    "totp",
]
