from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from title_mcp.adapters.base import JurisdictionScope
from title_mcp.domain.models import Jurisdiction
from title_mcp.settings import TitleMCPSettings, get_settings, secret_value
from title_mcp.sources.base import (
    SourceCitation,
    SourceConnector,
    SourceDescriptor,
    SourceKind,
    SourceQuery,
    SourceResult,
    SourceResultStatus,
)
from title_mcp.sources.pacer.account import PacerCredentials
from title_mcp.sources.pacer.client import (
    LOGIN_INVALID_CREDENTIALS,
    PacerClient,
    PacerLoginOutcome,
    _PacerClientProtocol,
)
from title_mcp.sources.pacer.common import (
    BANKRUPTCY_SOURCE_ID,
    CASE_LOCATOR_SOURCE_ID,
    PAGE_FEE_CENTS,
    PCL_GUIDE_URL,
    PacerClientError,
    PacerEnvironment,
    PacerNotSentError,
)
from title_mcp.sources.pacer.queries import (
    PacerBankruptcySearchQuery,
    PacerCaseSearchQuery,
    PacerPartySearchQuery,
    build_case_search_criteria,
    build_party_search_criteria,
    plain_validation_message,
)
from title_mcp.sources.pacer.records import PacerSearchCost

LOGGER = logging.getLogger(__name__)

_PACER_ENV_VARS = [
    "TITLE_MCP_PACER_USERNAME",
    "TITLE_MCP_PACER_PASSWORD",
    "TITLE_MCP_PACER_CLIENT_CODE",
    "TITLE_MCP_PACER_TOTP_SECRET",
    "TITLE_MCP_PACER_FILER",
    "TITLE_MCP_PACER_QA_MODE",
]
_NO_ACCOUNT = (
    "Set TITLE_MCP_PACER_USERNAME and TITLE_MCP_PACER_PASSWORD in .env before querying PACER."
)
#: A sign-in check answers quickly or not at all; it never waits out a long timeout.
LOGIN_CHECK_TIMEOUT_SECONDS = 15.0


class PacerSearchResult(SourceResult):
    """A PACER search answer: the usual source result, and what the page cost.

    ``cost``, ``page`` and ``more`` are absent when no search was sent.
    """

    cost: PacerSearchCost | None = None
    page: int | None = None
    more: bool | None = None


class PacerLoginCheckStatus(StrEnum):
    ACCEPTED = "accepted"
    REFUSED = "refused"
    REQUIRES_CONFIGURATION = "requires_configuration"
    FAILED = "failed"


class PacerLoginCheck(BaseModel):
    """Whether a PACER account can sign in, from one attempt and no search."""

    model_config = ConfigDict(str_strip_whitespace=True)

    schema_name: str = "title_mcp.pacer_login_check"
    schema_version: str = "1.0"
    record_type: str = "pacer_login_check"
    status: PacerLoginCheckStatus
    accepted: bool = False
    #: The courts' ``loginResult``: "0" accepted, "13" a wrong username, password or
    #: one-time passcode. ``None`` when no sign-in was sent or none was answered.
    login_result: str | None = None
    #: The courts' ``errorDescription`` in full, or why nothing was sent.
    message: str | None = None
    warning: str | None = None
    needs_one_time_code: bool = False
    environment: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class PacerBankruptcySourceConnector(SourceConnector):
    source_id = BANKRUPTCY_SOURCE_ID
    descriptor = SourceDescriptor(
        source_id=source_id,
        name="PACER Case Locator Bankruptcy Party Search",
        kind=SourceKind.COURT,
        jurisdiction_scope=JurisdictionScope(country="US"),
        priority=150,
        owner="Administrative Office of the U.S. Courts",
        base_url="https://pacer.uscourts.gov/",
        requires_auth=True,
        metadata={
            "api": "PACER Case Locator PCL API",
            "env_vars": list(_PACER_ENV_VARS),
            "official_docs": [PCL_GUIDE_URL],
        },
    )

    def __init__(
        self,
        *,
        settings: TitleMCPSettings | None = None,
        client: _PacerClientProtocol | None = None,
        client_factory: Callable[[PacerCredentials], Any] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client
        self._client_factory = client_factory

    def supports(self, jurisdiction: Jurisdiction, kind: SourceKind | None = None) -> bool:
        kind_matches = kind is None or kind == self.descriptor.kind
        return kind_matches and self.descriptor.jurisdiction_scope.matches(jurisdiction)

    async def query(
        self, query: SourceQuery, *, credentials: PacerCredentials | None = None
    ) -> PacerSearchResult:
        """Search PACER, under the caller's own account when ``credentials`` are given.

        A caller's account gets a session of its own for the one search, signed out
        when it ends; the server's account and its session are not touched.
        """

        own_session = credentials is not None
        client = (
            self._client_for(credentials)
            if credentials is not None
            else self._client or self._client_from_settings()
        )
        if client is None:
            return _requires_configuration(self.source_id)

        account = "caller" if own_session else "server"
        try:
            search_query = PacerBankruptcySearchQuery.model_validate(query.criteria)
            record = await asyncio.to_thread(
                client.bankruptcy_search,
                search_query,
            )
        except Exception as exc:
            return PacerSearchResult(
                source_id=self.source_id,
                status=SourceResultStatus.FAILED,
                warnings=[f"PACER bankruptcy search failed: {_plain_problem(exc)}"],
                metadata={"pacer_account": account},
            )
        finally:
            if own_session:
                await asyncio.to_thread(_sign_out, client)

        return PacerSearchResult(
            source_id=self.source_id,
            status=(
                SourceResultStatus.SUCCEEDED
                if record.result_count
                else SourceResultStatus.NO_RESULTS
            ),
            records=[record.model_dump(mode="json")],
            citations=[
                SourceCitation(
                    label="PACER Case Locator PCL API",
                    uri=PCL_GUIDE_URL,
                    retrieved_at=record.source.get("retrieved_at"),
                )
            ],
            warnings=[],
            requires_human_review=True,
            metadata={
                "canonical_schema": record.schema_name,
                "canonical_schema_version": record.schema_version,
                "result_count": record.result_count,
                "pacer_account": account,
                "title_officer_review_required": (record.summary.title_officer_review_required),
            },
            cost=record.cost,
            page=record.page if record.cost else None,
            more=record.more if record.cost else None,
        )

    def _client_for(self, credentials: PacerCredentials) -> Any:
        """A client signed in as the caller's account, for one search."""

        if self._client_factory is not None:
            return self._client_factory(credentials)
        return _client_for_account(credentials, self.settings)

    def _client_from_settings(self) -> PacerClient | None:
        account = _servers_account(self.settings)
        if account is None:
            return None
        self._client = _client_for_account(account, self.settings)
        return self._client


class PacerCaseLocatorSourceConnector(SourceConnector):
    """Party and case searches in every court type, and a sign-in check.

    Each call signs in once, fetches at most one page, and signs out, whichever
    account it runs under. No session or token outlives the call.
    """

    source_id = CASE_LOCATOR_SOURCE_ID
    descriptor = SourceDescriptor(
        source_id=source_id,
        name="PACER Case Locator",
        kind=SourceKind.COURT,
        jurisdiction_scope=JurisdictionScope(country="US"),
        priority=140,
        owner="Administrative Office of the U.S. Courts",
        base_url="https://pacer.uscourts.gov/",
        requires_auth=True,
        metadata={
            "api": "PACER Case Locator PCL API",
            "env_vars": list(_PACER_ENV_VARS),
            "official_docs": [
                PCL_GUIDE_URL,
                "https://pacer.uscourts.gov/help/pacer/pacer-authentication-api-user-guide",
            ],
        },
    )

    def __init__(
        self,
        *,
        settings: TitleMCPSettings | None = None,
        client_factory: Callable[[PacerCredentials], Any] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client_factory = client_factory

    @property
    def environment(self) -> PacerEnvironment:
        return PacerEnvironment.QA if self.settings.pacer_qa_mode else PacerEnvironment.PRODUCTION

    def supports(self, jurisdiction: Jurisdiction, kind: SourceKind | None = None) -> bool:
        kind_matches = kind is None or kind == self.descriptor.kind
        return kind_matches and self.descriptor.jurisdiction_scope.matches(jurisdiction)

    async def query(
        self, query: SourceQuery, *, credentials: PacerCredentials | None = None
    ) -> PacerSearchResult:
        """A party search, or a case search when the criteria say ``search: "case"``."""

        criteria = dict(query.criteria)
        max_fee_cents = criteria.pop("max_fee_cents", PAGE_FEE_CENTS)
        if criteria.pop("search", "party") == "case":
            return await self.case_search(
                criteria, credentials=credentials, max_fee_cents=max_fee_cents
            )
        return await self.party_search(
            criteria, credentials=credentials, max_fee_cents=max_fee_cents
        )

    async def party_search(
        self,
        criteria: dict[str, Any],
        *,
        credentials: PacerCredentials | None = None,
        max_fee_cents: int = PAGE_FEE_CENTS,
    ) -> PacerSearchResult:
        """One page of a party search. Returns ``title_mcp.pacer_party_search``."""

        return await self._search(
            "party",
            PacerPartySearchQuery,
            build_party_search_criteria,
            criteria,
            credentials,
            max_fee_cents,
        )

    async def case_search(
        self,
        criteria: dict[str, Any],
        *,
        credentials: PacerCredentials | None = None,
        max_fee_cents: int = PAGE_FEE_CENTS,
    ) -> PacerSearchResult:
        """One page of a case search. Returns ``title_mcp.pacer_case_search``."""

        return await self._search(
            "case",
            PacerCaseSearchQuery,
            build_case_search_criteria,
            criteria,
            credentials,
            max_fee_cents,
        )

    async def login_check(self, *, credentials: PacerCredentials | None = None) -> PacerLoginCheck:
        """Sign in once, sign out, and say what the courts answered. Searches nothing."""

        environment = self.environment.value
        account = credentials or _servers_account(self.settings)
        metadata = {
            "pacer_account": "caller" if credentials is not None else "server",
            "sign_in_attempts": 0,
            "searches_sent": 0,
        }
        if account is None:
            return PacerLoginCheck(
                status=PacerLoginCheckStatus.REQUIRES_CONFIGURATION,
                message=_NO_ACCOUNT,
                environment=environment,
                metadata=metadata,
            )

        client = self._new_client(
            account, timeout=min(self.settings.pacer_timeout_seconds, LOGIN_CHECK_TIMEOUT_SECONDS)
        )
        try:
            outcome = await asyncio.to_thread(client.sign_in)
        except Exception as exc:
            return PacerLoginCheck(
                status=PacerLoginCheckStatus.FAILED,
                message=_plain_problem(exc),
                environment=environment,
                # A malformed passcode or secret is caught before anything is sent.
                metadata={
                    **metadata,
                    "sign_in_attempts": 0 if isinstance(exc, PacerNotSentError) else 1,
                },
            )
        finally:
            await asyncio.to_thread(_sign_out, client)

        return _login_check(outcome, environment, {**metadata, "sign_in_attempts": 1})

    async def _search(
        self,
        kind: str,
        query_model: type[PacerPartySearchQuery] | type[PacerCaseSearchQuery],
        build_criteria: Callable[[Any], dict[str, Any]],
        criteria: dict[str, Any],
        credentials: PacerCredentials | None,
        max_fee_cents: int,
    ) -> PacerSearchResult:
        account = credentials or _servers_account(self.settings)
        if account is None:
            return _requires_configuration(self.source_id)
        metadata: dict[str, Any] = {
            "pacer_account": "caller" if credentials is not None else "server",
            "environment": self.environment.value,
            "request_sent": False,
        }

        # Everything that can be refused is refused here, before a sign-in or a search.
        try:
            search_query = query_model.model_validate(criteria)
            build_criteria(search_query)
            self._check_fee(max_fee_cents)
        except ValidationError as problem:
            return self._not_sent(plain_validation_message(problem), metadata)
        except PacerClientError as problem:
            return self._not_sent(str(problem), metadata)

        client = self._new_client(account, timeout=self.settings.pacer_timeout_seconds)
        metadata["request_sent"] = True
        try:
            search = client.party_search if kind == "party" else client.case_search
            record = await asyncio.to_thread(search, search_query)
        except Exception as exc:
            return PacerSearchResult(
                source_id=self.source_id,
                status=SourceResultStatus.FAILED,
                warnings=[f"PACER {kind} search failed: {_plain_problem(exc)}"],
                metadata=metadata,
            )
        finally:
            await asyncio.to_thread(_sign_out, client)

        return PacerSearchResult(
            source_id=self.source_id,
            status=(
                SourceResultStatus.SUCCEEDED
                if record.result_count
                else SourceResultStatus.NO_RESULTS
            ),
            records=[record.model_dump(mode="json")],
            citations=[
                SourceCitation(
                    label="PACER Case Locator PCL API",
                    uri=PCL_GUIDE_URL,
                    retrieved_at=record.source.get("retrieved_at"),
                )
            ],
            requires_human_review=True,
            metadata={
                **metadata,
                "canonical_schema": record.schema_name,
                "canonical_schema_version": record.schema_version,
                "result_count": record.result_count,
                "total_results": record.total_results,
            },
            cost=record.cost,
            page=record.page,
            more=record.more,
        )

    def _check_fee(self, max_fee_cents: Any) -> None:
        """Refuse a search whose one page would cost more than the caller allows."""

        if isinstance(max_fee_cents, bool) or not isinstance(max_fee_cents, int):
            raise PacerClientError("max_fee_cents is a whole number of cents.")
        if max_fee_cents < 0:
            raise PacerClientError("max_fee_cents cannot be negative.")
        if self.environment == PacerEnvironment.PRODUCTION and max_fee_cents < PAGE_FEE_CENTS:
            raise PacerClientError(
                f"One page of results costs {PAGE_FEE_CENTS} cents and max_fee_cents is "
                f"{max_fee_cents}, so the search was not sent."
            )

    def _not_sent(self, problem: str, metadata: dict[str, Any]) -> PacerSearchResult:
        return PacerSearchResult(
            source_id=self.source_id,
            status=SourceResultStatus.FAILED,
            warnings=[f"{problem} Nothing was sent to PACER and nothing was billed."],
            metadata=metadata,
        )

    def _new_client(self, account: PacerCredentials, *, timeout: float) -> Any:
        if self._client_factory is not None:
            return self._client_factory(account)
        return _client_for_account(account, self.settings, timeout=timeout)


def _servers_account(settings: TitleMCPSettings) -> PacerCredentials | None:
    """The server's own PACER account, or ``None`` when it has none configured."""

    password = secret_value(settings.pacer_password)
    if not settings.pacer_username or not password:
        return None
    return PacerCredentials(
        username=settings.pacer_username,
        password=password,
        client_code=settings.pacer_client_code,
        totp_secret=secret_value(settings.pacer_totp_secret),
        filer=settings.pacer_filer,
    )


def _client_for_account(
    account: PacerCredentials, settings: TitleMCPSettings, *, timeout: float | None = None
) -> PacerClient:
    return PacerClient(
        account.username,
        account.password,
        client_code=account.client_code,
        otp_code=account.otp_code,
        totp_secret=account.totp_secret,
        filer=account.filer,
        qa_mode=settings.pacer_qa_mode,
        timeout=settings.pacer_timeout_seconds if timeout is None else timeout,
    )


def _requires_configuration(source_id: str) -> PacerSearchResult:
    return PacerSearchResult(
        source_id=source_id,
        status=SourceResultStatus.REQUIRES_CONFIGURATION,
        warnings=[_NO_ACCOUNT],
        metadata={
            "required_env_vars": [
                "TITLE_MCP_PACER_USERNAME",
                "TITLE_MCP_PACER_PASSWORD",
            ]
        },
    )


def _login_check(
    outcome: PacerLoginOutcome, environment: str, metadata: dict[str, Any]
) -> PacerLoginCheck:
    warning = None
    needs_code = False
    if outcome.accepted and outcome.warning:
        said = outcome.warning.lower()
        if "client code" in said:
            warning = (
                "Signed in, but searches will not work: this account needs a client "
                "code. Send it in X-PACER-Client-Code."
            )
        elif "search privileges" in said:
            warning = "Signed in, but this account has no search privileges; searches will fail."
        else:
            warning = "Signed in, but the courts attached a note that may affect searches."
    elif not outcome.accepted and outcome.login_result == LOGIN_INVALID_CREDENTIALS:
        needs_code = not outcome.one_time_code_sent
        warning = (
            "The courts do not say which was wrong: the username, the password or the "
            "one-time passcode. "
            + (
                "No passcode was sent, so an account that uses multi-factor "
                "authentication would be refused this way. "
                if needs_code
                else ""
            )
            + "Correct it before trying again: repeated failures can lock an account."
        )
    return PacerLoginCheck(
        status=(
            PacerLoginCheckStatus.ACCEPTED if outcome.accepted else PacerLoginCheckStatus.REFUSED
        ),
        accepted=outcome.accepted,
        login_result=outcome.login_result,
        message=outcome.message,
        warning=warning,
        needs_one_time_code=needs_code,
        environment=environment,
        metadata=metadata,
    )


def _plain_problem(problem: Exception) -> str:
    """A failure in words safe to return: PACER's own, or else only the kind of error."""

    if isinstance(problem, PacerClientError):
        return str(problem)
    if isinstance(problem, ValidationError):
        return plain_validation_message(problem)
    return f"unexpected {type(problem).__name__}."


def _sign_out(client: Any) -> None:
    """End a PACER session. A failure to sign out does not fail the call."""

    try:
        client.logout()
    except Exception:
        LOGGER.warning("Could not sign out of a PACER session.")
