from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from pydantic import BaseModel

from title_mcp.sources.pacer.account import one_time_code
from title_mcp.sources.pacer.common import (
    BANKRUPTCY_SOURCE_ID,
    CASE_LOCATOR_SOURCE_ID,
    PacerClientError,
    PacerEnvironment,
    PacerHttpError,
)
from title_mcp.sources.pacer.queries import (
    PacerBankruptcySearchQuery,
    PacerCaseSearchQuery,
    PacerPartySearchQuery,
    _validate_party_search_criteria,
    build_bankruptcy_party_search_criteria,
    build_case_search_criteria,
    build_party_search_criteria,
    redacted_criteria,
    redacted_query,
)
from title_mcp.sources.pacer.records import (
    PacerBankruptcySearchRecord,
    PacerCaseSearchRecord,
    PacerPageInfo,
    PacerPartySearchRecord,
    PacerSearchCost,
    bankruptcy_search_summary,
    case_record,
    case_record_from_party,
    cost_from_receipt,
    page_info,
    party_record,
    without_tax_ids,
)

LOGGER = logging.getLogger(__name__)

#: ``loginResult`` values the Authentication API guide gives a meaning to.
LOGIN_ACCEPTED = "0"
LOGIN_INVALID_CREDENTIALS = "13"

_HTTP_PROBLEMS = {
    400: "PACER could not read the request (HTTP 400).",
    401: (
        "PACER did not accept the session (HTTP 401). The sign-in may have expired, or "
        "the account may have no search privileges."
    ),
    403: "PACER refused the request (HTTP 403). The account may not be allowed to search.",
    406: "PACER refused the search criteria as invalid (HTTP 406).",
    429: "PACER is limiting requests from this account (HTTP 429). Try again later.",
}


class PacerLoginOutcome(BaseModel):
    """What the courts answered to one sign-in. The token itself stays on the client."""

    accepted: bool
    login_result: str | None = None
    #: The courts' ``errorDescription``, in full.
    message: str | None = None
    #: Set when the sign-in was accepted but the courts said searches will not work.
    warning: str | None = None
    one_time_code_sent: bool = False


class _PacerClientProtocol(Protocol):
    def bankruptcy_search(self, query: PacerBankruptcySearchQuery) -> PacerBankruptcySearchRecord:
        """Run a PACER bankruptcy party search."""


class PacerClient:
    def __init__(
        self,
        username: str,
        password: str,
        *,
        client_code: str | None = None,
        otp_code: str | None = None,
        totp_secret: str | None = None,
        filer: bool | None = None,
        qa_mode: bool = False,
        timeout: float = 30.0,
        opener: Any | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.client_code = client_code
        self._otp_code = otp_code
        self._totp_secret = totp_secret
        # A filer account must send the redaction flag (Authentication API guide,
        # "Authentication Service"). It is sent unless the account is declared not to
        # be a filer.
        self.filer = True if filer is None else filer
        self.environment = PacerEnvironment.QA if qa_mode else PacerEnvironment.PRODUCTION
        self.base_url = (
            "https://qa-login.uscourts.gov" if qa_mode else "https://pacer.login.uscourts.gov"
        )
        self.pcl_base_url = (
            "https://qa-pcl.uscourts.gov/pcl-public-api/rest"
            if qa_mode
            else "https://pcl.uscourts.gov/pcl-public-api/rest"
        )
        self.timeout = timeout
        self.auth_token: str | None = None
        self._opener = opener or build_opener(HTTPCookieProcessor())

    def sign_in(self) -> PacerLoginOutcome:
        """Make one sign-in attempt and say what the courts answered.

        A refused sign-in is an answer, not an error, and is never tried again here:
        repeated failures can lock an account. Only a transport failure raises.
        """

        code = one_time_code(self._otp_code, self._totp_secret)
        LOGGER.info("Logging in to PACER Case Locator (%s).", self.environment.value)
        payload = {
            "loginId": self.username,
            "password": self.password,
            "clientCode": self.client_code or "",
        }
        if code:
            payload["otpCode"] = code
        if self.filer:
            payload["redactFlag"] = "1"
        data = self._post_json(f"{self.base_url}/services/cso-auth", payload)
        result = data.get("loginResult")
        result = str(result) if result is not None else None
        token = data.get("nextGenCSO")
        message = str(data.get("errorDescription") or "").strip() or None
        accepted = result == LOGIN_ACCEPTED and bool(token)
        if accepted:
            self.auth_token = str(token)
            LOGGER.info("PACER login succeeded.")
        else:
            LOGGER.info("PACER login was refused (result %s).", result)
        return PacerLoginOutcome(
            accepted=accepted,
            login_result=result,
            message=message,
            # Authentication API guide: "A successful login does not guarantee court
            # search privileges." The description says what is missing.
            warning=message if accepted else None,
            one_time_code_sent=bool(code),
        )

    def login(self) -> str:
        outcome = self.sign_in()
        if outcome.accepted and self.auth_token:
            if outcome.warning and "search privileges" in outcome.warning.lower():
                # Signed in, but the courts say this session cannot search.
                raise PacerClientError(outcome.warning)
            return self.auth_token
        raise PacerClientError(outcome.message or "PACER login failed.")

    def logout(self) -> None:
        if not self.auth_token:
            return
        LOGGER.info("Logging out of PACER Case Locator.")
        token = self.auth_token
        self.auth_token = None
        self._post_json(f"{self.base_url}/services/cso-logout", {"nextGenCSO": token})

    def bankruptcy_search(self, query: PacerBankruptcySearchQuery) -> PacerBankruptcySearchRecord:
        start = time.time()
        query = PacerBankruptcySearchQuery.model_validate(query)
        criteria = build_bankruptcy_party_search_criteria(query)
        LOGGER.info(
            "Running PACER bankruptcy search with criteria: %s",
            redacted_criteria(criteria),
        )
        _validate_party_search_criteria(criteria)
        content, pages, cost, had_receipt, raw_page = self._find("parties", criteria, page=1)
        cases = [case_record_from_party(party) for party in content]
        summary = bankruptcy_search_summary(cases)
        LOGGER.info("PACER bankruptcy search returned %s case record(s).", len(cases))
        return PacerBankruptcySearchRecord(
            source=self._source(BANKRUPTCY_SOURCE_ID, "PACER Case Locator Bankruptcy Party Search"),
            query=redacted_query(query),
            search_criteria=redacted_criteria(criteria),
            result_count=len(cases),
            cases=cases,
            summary=summary,
            duration_seconds=round(time.time() - start, 3),
            page=pages.page,
            more=pages.more,
            cost=cost,
            source_specific={
                "pacer": {
                    "content": content,
                    "page": raw_page,
                    "receipt_removed": had_receipt,
                }
            },
        )

    def party_search(self, query: PacerPartySearchQuery) -> PacerPartySearchRecord:
        """One page of a party search, in any court type."""

        start = time.time()
        query = PacerPartySearchQuery.model_validate(query)
        criteria = build_party_search_criteria(query)
        content, pages, cost, had_receipt, raw_page = self._find(
            "parties", criteria, page=query.page
        )
        return PacerPartySearchRecord(
            source=self._source(CASE_LOCATOR_SOURCE_ID, "PACER Case Locator Party Search"),
            query=redacted_query(query),
            search_criteria=redacted_criteria(criteria),
            result_count=len(content),
            total_results=pages.total_results,
            total_pages=pages.total_pages,
            page=pages.page,
            more=pages.more,
            cost=cost,
            parties=[party_record(party) for party in content],
            duration_seconds=round(time.time() - start, 3),
            source_specific={"pacer": {"page_info": raw_page, "receipt_removed": had_receipt}},
        )

    def case_search(self, query: PacerCaseSearchQuery) -> PacerCaseSearchRecord:
        """One page of a case search."""

        start = time.time()
        query = PacerCaseSearchQuery.model_validate(query)
        criteria = build_case_search_criteria(query)
        content, pages, cost, had_receipt, raw_page = self._find("cases", criteria, page=query.page)
        return PacerCaseSearchRecord(
            source=self._source(CASE_LOCATOR_SOURCE_ID, "PACER Case Locator Case Search"),
            query=redacted_query(query),
            search_criteria=redacted_criteria(criteria),
            result_count=len(content),
            total_results=pages.total_results,
            total_pages=pages.total_pages,
            page=pages.page,
            more=pages.more,
            cost=cost,
            cases=[case_record(case) for case in content],
            duration_seconds=round(time.time() - start, 3),
            source_specific={"pacer": {"page_info": raw_page, "receipt_removed": had_receipt}},
        )

    def advanced_party_search(self, criteria: dict[str, Any]) -> dict[str, Any]:
        if not self.auth_token:
            raise PacerClientError("PACER authentication token is not available.")
        _validate_party_search_criteria(criteria)
        LOGGER.info("Calling PACER party search endpoint.")
        return self._search_request("parties", criteria, page=1)

    def _find(
        self, kind: str, criteria: dict[str, Any], *, page: int
    ) -> tuple[list[dict[str, Any]], PacerPageInfo, PacerSearchCost, bool, Any]:
        """Fetch one page of ``/cases/find`` or ``/parties/find``, and only that page.

        Returns the rows with any tax identifier removed, where the page sits in the
        search, what it cost, whether a receipt came with it, and PACER's page info. The
        receipt itself is dropped: it repeats the account's login id and the criteria.
        """

        signed_in_here = not self.auth_token
        if signed_in_here:
            self.login()
        try:
            result = self._search_request(kind, criteria, page=page)
        except PacerHttpError as problem:
            # An expired token is the one 401 a fresh sign-in cures (PCL API guide,
            # section 6), and only a session kept from an earlier search can be
            # expired. An account with a one-time passcode is never signed in twice:
            # a passcode replayed inside its window is a failed attempt.
            reusable = not (self._otp_code or self._totp_secret)
            if problem.status != 401 or signed_in_here or not reusable:
                raise
            LOGGER.info("PACER session was not accepted; signing in once more.")
            self.auth_token = None
            self.login()
            result = self._search_request(kind, criteria, page=page)

        rows = [row for row in result.get("content") or [] if isinstance(row, dict)]
        raw_page = result.get("pageInfo", result.get("page"))
        return (
            without_tax_ids(rows),
            page_info(raw_page, page),
            cost_from_receipt(result.get("receipt"), self.environment),
            "receipt" in result,
            raw_page,
        )

    def _search_request(self, kind: str, criteria: dict[str, Any], *, page: int) -> dict[str, Any]:
        if not self.auth_token:
            raise PacerClientError("PACER authentication token is not available.")
        headers = {"X-NEXT-GEN-CSO": self.auth_token}
        if self.client_code:
            # PCL API guide, section 8: tags the billing transaction to a client.
            headers["X-CLIENT-CODE"] = self.client_code
        LOGGER.info("Calling PACER %s search endpoint, page %s.", kind, page)
        # The API counts pages from zero (PCL API guide, section 12).
        return self._post_json(
            f"{self.pcl_base_url}/{kind}/find?page={page - 1}",
            criteria,
            headers=headers,
            update_token=True,
        )

    def _source(self, source_id: str, name: str) -> dict[str, Any]:
        return {
            "source_id": source_id,
            "source_name": name,
            "environment": self.environment.value,
            "pcl_base_url": self.pcl_base_url,
            "retrieved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        update_token: bool = False,
    ) -> dict[str, Any]:
        request_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **(headers or {}),
        }
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=request_headers,
            method="POST",
        )
        # Errors are re-raised without their cause: the original carries the request,
        # and with it the password or the token.
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                if update_token:
                    next_token = response.headers.get("X-NEXT-GEN-CSO")
                    if next_token:
                        self.auth_token = next_token
                body = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            raise PacerHttpError(exc.code, _http_problem(exc.code)) from None
        except TimeoutError:
            raise PacerClientError(_timeout_problem(self.timeout)) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise PacerClientError(_timeout_problem(self.timeout)) from None
            raise PacerClientError(f"PACER request failed: {exc.reason}") from None
        except OSError as exc:
            raise PacerClientError(
                f"PACER request failed: connection error ({type(exc).__name__})."
            ) from None

        try:
            parsed = json.loads(body or "{}")
        except json.JSONDecodeError:
            raise PacerClientError("PACER returned a non-JSON response.") from None
        if not isinstance(parsed, dict):
            raise PacerClientError("PACER returned an unexpected response shape.")
        return parsed


def _http_problem(status: int) -> str:
    if status in _HTTP_PROBLEMS:
        return _HTTP_PROBLEMS[status]
    if status >= 500:
        return f"PACER is having trouble answering (HTTP {status}). Try again later."
    return f"PACER request failed with HTTP {status}."


def _timeout_problem(timeout: float) -> str:
    return f"PACER did not answer within {timeout:g} seconds."
