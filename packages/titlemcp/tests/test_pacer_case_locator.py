from __future__ import annotations

import json
import logging
import unittest
import unittest.mock
from typing import Any
from urllib.error import HTTPError, URLError

from starlette.testclient import TestClient

from title_mcp.domain.models import Jurisdiction
from title_mcp.mcp.server import create_mcp_server
from title_mcp.platform import TitleMCPPlatform
from title_mcp.settings import TitleMCPSettings
from title_mcp.sources import SourceKind, SourceQuery, SourceResultStatus
from title_mcp.sources.pacer import (
    PacerBankruptcySourceConnector,
    PacerCaseLocatorSourceConnector,
    PacerCaseSearchQuery,
    PacerClient,
    PacerClientError,
    PacerCredentials,
    PacerEnvironment,
    PacerPartySearchQuery,
    build_case_search_criteria,
    build_party_search_criteria,
    cost_from_receipt,
    credentials_from_headers,
    totp,
)
from title_mcp.sources.pacer.totp import decode_base32_secret
from title_mcp.state import InMemoryWorkflowRepository

# Everything below is invented. The tax identifiers use area numbers the Social
# Security Administration never issues, and the case numbers a year far in the future.
USERNAME = "example-user"
PASSWORD = "not-a-real-password"
TOKEN = "fake-session-token-" + "t" * 40
RENEWED_TOKEN = "fake-renewed-token-" + "r" * 40
OTP = "135790"
# The RFC 6238 test key, "12345678901234567890", in base32.
TOTP_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
TAX_ID = "900-00-4321"
CLIENT_CODE = "MATTER-7"
SECRETS = (PASSWORD, TOKEN, RENEWED_TOKEN, OTP, TOTP_SECRET, "900004321", TAX_ID)

LOGIN_OK = {"loginResult": "0", "nextGenCSO": TOKEN, "errorDescription": ""}
LOGIN_REFUSED = {
    "loginResult": "13",
    "nextGenCSO": "",
    "errorDescription": "Invalid username, password, or one-time passcode.",
}
CLIENT_CODE_NOTE = (
    "A required Client Code was not entered. You may continue to log in and perform "
    "other activities (e.g., e-file, request filing privileges), but you will not have "
    "PACER search privileges."
)


def party_page(*, last: bool = True, number: int = 0, receipt: bool = True) -> dict[str, Any]:
    page: dict[str, Any] = {
        "pageInfo": {
            "number": number,
            "size": 54,
            "totalPages": 1 if last else 4,
            "totalElements": 1 if last else 200,
            "numberOfElements": 1,
            "first": number == 0,
            "last": last,
        },
        "content": [
            {
                "courtId": "ohsb",
                "caseId": 4242,
                "lastName": "Sampleton",
                "firstName": "Avery",
                "partyType": "pty",
                "partyRole": "db",
                "jurisdictionType": "Bankruptcy",
                "ssn": "900004321",
                "courtCase": {
                    "courtId": "ohsb",
                    "caseId": 4242,
                    "caseType": "bk",
                    "caseTitle": "Avery Sampleton",
                    "dateFiled": "2099-01-05",
                    "bankruptcyChapter": "7",
                    "jurisdictionType": "Bankruptcy",
                    "caseLink": "https://ecf.example.invalid/cgi-bin/iqquerymenu.pl?4242",
                    "caseNumberFull": "1:2099bk00042",
                    "ssn4": "4321",
                },
                "caseNumberFull": "1:2099bk00042",
            }
        ],
    }
    if receipt:
        page["receipt"] = {
            "transactionDate": "2099-01-06T10:00:00.000-0600",
            "billablePages": 1,
            "loginId": USERNAME,
            "clientCode": "",
            "search": "All Courts; Name Sampleton; SSN 900004321; Page: 1",
            "description": "All Court Types Party Search",
            "csoId": 1,
            "reportId": "00000000-0000-0000-0000-000000000000",
            "searchFee": ".10",
        }
    return page


def case_page() -> dict[str, Any]:
    return {
        "receipt": {"billablePages": 1, "searchFee": ".10", "loginId": USERNAME},
        "pageInfo": {"number": 0, "totalPages": 1, "totalElements": 1, "last": True},
        "content": [
            {
                "courtId": "ohsd",
                "caseId": 77,
                "caseType": "cv",
                "caseTitle": "Sampleton v. Example Holdings LLC",
                "dateFiled": "2099-02-01",
                "effectiveDateClosed": "2099-03-01",
                "natureOfSuit": "190",
                "jurisdictionType": "Civil",
                "caseNumberFull": "2:2099cv00077",
            }
        ],
    }


class _Response:
    def __init__(self, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        self._body = json.dumps(body).encode()
        self.headers = headers or {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class FakeTransport:
    """Stands in for the HTTP opener. Nothing in this file reaches a network."""

    def __init__(
        self,
        *,
        login: Any = None,
        searches: list[Any] | None = None,
        logout: Any = None,
    ) -> None:
        self.login = [login if login is not None else LOGIN_OK]
        self.searches = list(searches or [])
        self.logout = logout if logout is not None else {"loginResult": "0"}
        self.calls: list[dict[str, Any]] = []

    def open(self, request: Any, timeout: float | None = None) -> _Response:
        url = request.full_url
        self.calls.append(
            {
                "url": url,
                "body": json.loads(request.data.decode()),
                "headers": {key.lower(): value for key, value in request.header_items()},
                "timeout": timeout,
            }
        )
        if url.endswith("/services/cso-auth"):
            answer = self.login[0] if len(self.login) == 1 else self.login.pop(0)
        elif url.endswith("/services/cso-logout"):
            answer = self.logout
        else:
            answer = self.searches.pop(0)
        if isinstance(answer, int):
            raise HTTPError(url, answer, "refused", None, None)  # type: ignore[arg-type]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, tuple):
            return _Response(*answer)
        return _Response(answer)

    def to(self, ending: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if ending in call["url"]]

    @property
    def sign_ins(self) -> list[dict[str, Any]]:
        return self.to("/services/cso-auth")

    @property
    def sign_outs(self) -> list[dict[str, Any]]:
        return self.to("/services/cso-logout")

    @property
    def search_calls(self) -> list[dict[str, Any]]:
        return self.to("/pcl-public-api/")


def settings(**overrides: Any) -> TitleMCPSettings:
    values: dict[str, Any] = {
        "environment": "test",
        "log_json": False,
        "state_backend": "memory",
        "pacer_username": None,
        "pacer_password": None,
        "pacer_client_code": None,
        "pacer_totp_secret": None,
        "pacer_filer": None,
        "pacer_qa_mode": False,
        "load_entry_point_adapters": False,
        "load_entry_point_capabilities": False,
        "load_entry_point_sources": False,
        "load_entry_point_vendors": False,
        "load_entry_point_plugins": False,
        "load_entry_point_toolsets": False,
    }
    values.update(overrides)
    return TitleMCPSettings(**values)


def caller(**extra: Any) -> PacerCredentials:
    return PacerCredentials(username=USERNAME, password=PASSWORD, **extra)


class _Transported(unittest.IsolatedAsyncioTestCase):
    """A test case whose PACER clients all talk to one fake transport."""

    def use(self, transport: FakeTransport) -> FakeTransport:
        patcher = unittest.mock.patch(
            "title_mcp.sources.pacer.client.build_opener", return_value=transport
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return transport

    def assertNoSecret(self, text: str) -> None:
        for secret in SECRETS:
            self.assertNotIn(secret, text)


class TotpTests(unittest.TestCase):
    def test_matches_the_rfc_6238_sha1_vectors(self) -> None:
        vectors = {
            59: "94287082",
            1111111109: "07081804",
            1111111111: "14050471",
            1234567890: "89005924",
            2000000000: "69279037",
            20000000000: "65353130",
        }
        for moment, expected in vectors.items():
            self.assertEqual(totp(TOTP_SECRET, at=moment, digits=8), expected)
            # Six digits are the low six of the same number.
            self.assertEqual(totp(TOTP_SECRET, at=moment), expected[2:])

    def test_reads_a_secret_as_an_authenticator_shows_it(self) -> None:
        spaced = "gezd gnbv gy3t qojq gezd gnbv gy3t qojq"
        self.assertEqual(decode_base32_secret(spaced), b"12345678901234567890")
        self.assertEqual(totp(spaced, at=59), "287082")

    def test_a_bad_secret_is_refused_without_repeating_it(self) -> None:
        for bad in ("", "not base32 !!", "1890"):
            with self.assertRaises(ValueError) as raised:
                totp(bad, at=59)
            if bad:
                self.assertNotIn(bad, str(raised.exception))


class AccountHeaderTests(unittest.TestCase):
    def test_a_request_can_carry_a_passcode_a_secret_and_the_filer_flag(self) -> None:
        found = credentials_from_headers(
            {
                "X-PACER-Username": USERNAME,
                "X-PACER-Password": PASSWORD,
                "X-PACER-OTP": OTP,
                "X-PACER-TOTP-Secret": TOTP_SECRET,
                "X-PACER-Filer": "1",
            }
        )

        assert found is not None
        self.assertEqual((found.otp_code, found.totp_secret, found.filer), (OTP, TOTP_SECRET, True))
        for secret in (PASSWORD, OTP, TOTP_SECRET):
            self.assertNotIn(secret, repr(found))

        plain = credentials_from_headers({"X-PACER-Username": USERNAME, "X-PACER-Password": "p"})
        assert plain is not None
        self.assertEqual((plain.otp_code, plain.totp_secret, plain.filer), (None, None, None))
        not_filer = credentials_from_headers(
            {"X-PACER-Username": USERNAME, "X-PACER-Password": "p", "X-PACER-Filer": "0"}
        )
        assert not_filer is not None
        self.assertIs(not_filer.filer, False)

    def test_a_passcode_without_an_account_is_refused(self) -> None:
        # Applying it to the server's account would sign that account in wrongly.
        for header in ("X-PACER-OTP", "X-PACER-TOTP-Secret", "X-PACER-Filer"):
            with self.assertRaises(PacerClientError) as raised:
                credentials_from_headers({header: "1"})
            self.assertIn("X-PACER-Username", str(raised.exception))

    def test_an_unreadable_filer_flag_is_refused(self) -> None:
        with self.assertRaises(PacerClientError):
            credentials_from_headers(
                {"X-PACER-Username": USERNAME, "X-PACER-Password": "p", "X-PACER-Filer": "maybe"}
            )


class LoginCheckTests(_Transported):
    async def test_signs_in_once_signs_out_and_searches_nothing(self) -> None:
        transport = self.use(FakeTransport())
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        answer = await connector.login_check(credentials=caller(client_code=CLIENT_CODE))

        self.assertEqual(answer.schema_name, "title_mcp.pacer_login_check")
        self.assertEqual(answer.record_type, "pacer_login_check")
        self.assertEqual(answer.status, "accepted")
        self.assertTrue(answer.accepted)
        self.assertEqual(answer.login_result, "0")
        self.assertIsNone(answer.message)
        self.assertIsNone(answer.warning)
        self.assertFalse(answer.needs_one_time_code)
        self.assertEqual(answer.environment, "production")
        self.assertEqual(answer.metadata["pacer_account"], "caller")
        self.assertEqual(answer.metadata["sign_in_attempts"], 1)
        self.assertEqual(
            [call["url"] for call in transport.calls],
            [
                "https://pacer.login.uscourts.gov/services/cso-auth",
                "https://pacer.login.uscourts.gov/services/cso-logout",
            ],
        )
        self.assertEqual(transport.search_calls, [])
        sent = transport.sign_ins[0]["body"]
        self.assertEqual(
            (sent["loginId"], sent["password"], sent["clientCode"]),
            (USERNAME, PASSWORD, CLIENT_CODE),
        )
        self.assertNotIn("otpCode", sent)
        self.assertEqual(transport.sign_outs[0]["body"], {"nextGenCSO": TOKEN})
        self.assertLessEqual(transport.sign_ins[0]["timeout"], 15)
        self.assertNoSecret(answer.model_dump_json())

    async def test_a_refused_sign_in_is_reported_and_never_tried_again(self) -> None:
        transport = self.use(FakeTransport(login=LOGIN_REFUSED))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        answer = await connector.login_check(credentials=caller())

        self.assertEqual(answer.status, "refused")
        self.assertFalse(answer.accepted)
        self.assertEqual(answer.login_result, "13")
        self.assertEqual(answer.message, LOGIN_REFUSED["errorDescription"])
        # Code 13 does not say which was wrong; a missing passcode is one possibility.
        self.assertTrue(answer.needs_one_time_code)
        self.assertIn("lock", answer.warning or "")
        self.assertEqual(len(transport.sign_ins), 1)
        self.assertEqual(transport.sign_outs, [])
        self.assertEqual(transport.search_calls, [])

    async def test_a_refusal_with_a_passcode_sent_does_not_ask_for_one(self) -> None:
        transport = self.use(FakeTransport(login=LOGIN_REFUSED))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        answer = await connector.login_check(credentials=caller(otp_code=OTP))

        self.assertFalse(answer.accepted)
        self.assertFalse(answer.needs_one_time_code)
        self.assertEqual(len(transport.sign_ins), 1)
        self.assertNoSecret(answer.model_dump_json())

    async def test_an_accepted_sign_in_can_still_warn_that_searches_will_fail(self) -> None:
        transport = self.use(
            FakeTransport(login={**LOGIN_OK, "errorDescription": CLIENT_CODE_NOTE})
        )
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        answer = await connector.login_check(credentials=caller())

        self.assertTrue(answer.accepted)
        self.assertEqual(answer.message, CLIENT_CODE_NOTE)
        self.assertIn("client code", answer.warning or "")
        self.assertEqual(len(transport.sign_outs), 1)

        self.use(
            FakeTransport(
                login={
                    **LOGIN_OK,
                    "errorDescription": "Your account has been disabled. You will not "
                    "have PACER search privileges.",
                }
            )
        )
        answer = await connector.login_check(credentials=caller())
        self.assertTrue(answer.accepted)
        self.assertIn("no search privileges", answer.warning or "")

    async def test_a_passcode_is_sent_as_given_or_computed_from_the_secret(self) -> None:
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        transport = self.use(FakeTransport())
        await connector.login_check(credentials=caller(otp_code=OTP))
        self.assertEqual(transport.sign_ins[0]["body"]["otpCode"], OTP)

        transport = self.use(FakeTransport())
        with unittest.mock.patch("title_mcp.sources.pacer.totp.time.time", return_value=1111111109):
            answer = await connector.login_check(credentials=caller(totp_secret=TOTP_SECRET))
        self.assertEqual(transport.sign_ins[0]["body"]["otpCode"], "081804")
        self.assertNotIn(TOTP_SECRET, json.dumps(transport.sign_ins[0]["body"]))
        self.assertNoSecret(answer.model_dump_json())

    async def test_a_malformed_secret_or_passcode_sends_nothing(self) -> None:
        transport = self.use(FakeTransport())
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        for account in (caller(totp_secret="not base32 !!"), caller(otp_code="12 34")):
            answer = await connector.login_check(credentials=account)
            self.assertEqual(answer.status, "failed")
            self.assertEqual(answer.metadata["sign_in_attempts"], 0)
            self.assertNotIn("not base32", answer.message or "")
            self.assertNotIn("12 34", answer.message or "")
        self.assertEqual(transport.calls, [])

    async def test_the_redaction_flag_follows_the_filer_setting(self) -> None:
        connector = PacerCaseLocatorSourceConnector(settings=settings())
        sent = {}
        for filer in (True, False, None):
            transport = self.use(FakeTransport())
            await connector.login_check(credentials=caller(filer=filer))
            sent[filer] = transport.sign_ins[0]["body"].get("redactFlag")

        self.assertEqual(sent, {True: "1", False: None, None: "1"})

    async def test_the_servers_account_is_used_when_the_request_names_none(self) -> None:
        transport = self.use(FakeTransport())
        configured = settings(
            pacer_username="server-user",
            pacer_password="server-not-a-real-password",
            pacer_client_code="SERVER-1",
            pacer_totp_secret=TOTP_SECRET,
            pacer_filer=False,
        )
        with unittest.mock.patch("title_mcp.sources.pacer.totp.time.time", return_value=59):
            answer = await PacerCaseLocatorSourceConnector(settings=configured).login_check()

        sent = transport.sign_ins[0]["body"]
        self.assertEqual(answer.metadata["pacer_account"], "server")
        self.assertEqual(sent["loginId"], "server-user")
        self.assertEqual(sent["clientCode"], "SERVER-1")
        self.assertEqual(sent["otpCode"], "287082")
        self.assertNotIn("redactFlag", sent)
        self.assertNotIn("server-not-a-real-password", answer.model_dump_json())

    async def test_no_account_anywhere_requires_configuration(self) -> None:
        transport = self.use(FakeTransport())

        answer = await PacerCaseLocatorSourceConnector(settings=settings()).login_check()

        self.assertEqual(answer.status, "requires_configuration")
        self.assertFalse(answer.accepted)
        self.assertIn("TITLE_MCP_PACER_USERNAME", answer.message or "")
        self.assertEqual(transport.calls, [])

    async def test_a_sign_in_that_does_not_answer_fails_plainly_after_one_attempt(self) -> None:
        for failure in (TimeoutError(), URLError(TimeoutError()), 503):
            transport = self.use(FakeTransport(login=failure))
            connector = PacerCaseLocatorSourceConnector(settings=settings())

            answer = await connector.login_check(credentials=caller())

            self.assertEqual(answer.status, "failed")
            self.assertFalse(answer.accepted)
            self.assertEqual(len(transport.sign_ins), 1)
            self.assertNoSecret(answer.model_dump_json())
        self.assertIn("HTTP 503", answer.message or "")

    async def test_the_qa_switch_moves_the_sign_in_to_the_qa_host(self) -> None:
        transport = self.use(FakeTransport())
        connector = PacerCaseLocatorSourceConnector(settings=settings(pacer_qa_mode=True))

        answer = await connector.login_check(credentials=caller())

        self.assertEqual(answer.environment, "qa")
        self.assertEqual(
            [call["url"] for call in transport.calls],
            [
                "https://qa-login.uscourts.gov/services/cso-auth",
                "https://qa-login.uscourts.gov/services/cso-logout",
            ],
        )


class CriteriaTests(unittest.TestCase):
    def test_each_court_type_maps_to_its_jurisdiction_code(self) -> None:
        codes = {
            "bankruptcy": "bk",
            "civil": "cv",
            "criminal": "cr",
            "appellate": "ap",
            "multidistrict": "mdl",
        }
        for court_type, code in codes.items():
            party = build_party_search_criteria(
                PacerPartySearchQuery(last_name="Sampleton", court_type=court_type)
            )
            case = build_case_search_criteria(
                PacerCaseSearchQuery(case_number="99-00042", court_type=court_type)
            )
            self.assertEqual(party["jurisdictionType"], code)
            self.assertEqual(case["jurisdictionType"], code)

        everywhere = build_party_search_criteria(PacerPartySearchQuery(last_name="Sampleton"))
        self.assertEqual(everywhere, {"lastName": "Sampleton"})

    def test_a_bankruptcy_party_search_maps_every_field(self) -> None:
        criteria = build_party_search_criteria(
            PacerPartySearchQuery(
                court_type="bankruptcy",
                last_name=" Sampleton ",
                first_name="Avery",
                middle_name="Q",
                generation="III",
                exact_name_match=True,
                ssn=TAX_ID,
                ssn4="4321",
                party_type="pty",
                roles=["db"],
                court_ids=["ohsb", "oh"],
                case_number="1:99-bk-00042",
                case_id=4242,
                case_year_from=2098,
                case_year_to=2099,
                date_filed_from="2099-01-01",
                date_filed_to="2099-12-31",
                date_closed_from="2099-02-01",
                date_dismissed_to="2099-03-01",
                date_discharged_from="2099-04-01",
                chapters=["7", 13],
                case_types=["bk"],
            )
        )

        self.assertEqual(
            criteria,
            {
                "lastName": "Sampleton",
                "firstName": "Avery",
                "middleName": "Q",
                "generation": "III",
                "exactNameMatch": True,
                "ssn": "900004321",
                "ssn4": "4321",
                "partyType": "pty",
                "role": ["db"],
                "caseYearFrom": 2098,
                "caseYearTo": 2099,
                "jurisdictionType": "bk",
                "courtId": ["ohsb", "oh"],
                "caseNumberFull": "1:99-bk-00042",
                "caseId": 4242,
                "courtCase": {
                    "caseType": ["bk"],
                    "dateFiledFrom": "2099-01-01",
                    "dateFiledTo": "2099-12-31",
                    "effectiveDateClosedFrom": "2099-02-01",
                    "dateDismissedTo": "2099-03-01",
                    "dateDischargedFrom": "2099-04-01",
                    "federalBankruptcyChapter": ["7", "13"],
                },
            },
        )

    def test_civil_and_appellate_searches_take_a_nature_of_suit(self) -> None:
        for court_type in ("civil", "appellate"):
            criteria = build_party_search_criteria(
                PacerPartySearchQuery(
                    business_name="Example Holdings LLC",
                    court_type=court_type,
                    nature_of_suit=["190", "3424"],
                )
            )
            self.assertEqual(criteria["lastName"], "Example Holdings LLC")
            self.assertEqual(criteria["courtCase"], {"natureOfSuit": ["190", "3424"]})

        criminal = build_party_search_criteria(
            PacerPartySearchQuery(last_name="Sampleton", court_type="criminal", roles="dft")
        )
        self.assertEqual(criminal["role"], ["dft"])

    def test_a_case_search_maps_every_field(self) -> None:
        criteria = build_case_search_criteria(
            PacerCaseSearchQuery(
                court_type="civil",
                case_number="2:99-cv-00077",
                case_title="Sampleton v.",
                case_id=77,
                court_ids="ohsd",
                case_types=["cv"],
                date_filed_from="2099-01-01",
                date_closed_to="2099-12-31",
                nature_of_suit=["190"],
            )
        )

        self.assertEqual(
            criteria,
            {
                "jurisdictionType": "cv",
                "caseId": 77,
                "caseNumberFull": "2:99-cv-00077",
                "caseTitle": "Sampleton v.",
                "courtId": ["ohsd"],
                "caseType": ["cv"],
                "dateFiledFrom": "2099-01-01",
                "effectiveDateClosedTo": "2099-12-31",
                "natureOfSuit": ["190"],
            },
        )
        panel = build_case_search_criteria(
            PacerCaseSearchQuery(court_type="multidistrict", jpml_number=9999)
        )
        self.assertEqual(panel, {"jurisdictionType": "mdl", "jpmlNumber": 9999})

    def test_searches_the_courts_would_refuse_or_that_name_nothing_are_refused(self) -> None:
        party = {
            "names nobody": {"court_type": "bankruptcy", "date_filed_from": "2099-01-01"},
            "not both": {"last_name": "Sampleton", "business_name": "Example Holdings LLC"},
            "go with last_name": {"business_name": "Example Holdings LLC", "first_name": "A"},
            "bankruptcy debtors only": {
                "last_name": "Sampleton",
                "court_type": "civil",
                "ssn": TAX_ID,
            },
            "nine digits": {"last_name": "Sampleton", "ssn": "900-00"},
            "four digits": {"last_name": "Sampleton", "ssn4": "43"},
            "no party roles": {"last_name": "Sampleton", "court_type": "appellate", "roles": "x"},
            "bankruptcy cases only": {"last_name": "Sampleton", "chapters": ["7"]},
            "civil and appellate": {
                "last_name": "Sampleton",
                "court_type": "criminal",
                "nature_of_suit": ["190"],
            },
            "three or four digits": {
                "last_name": "Sampleton",
                "court_type": "civil",
                "nature_of_suit": ["19"],
            },
            "court id": {"last_name": "Sampleton", "court_ids": ["not a court"]},
            "case number": {"last_name": "Sampleton", "case_number": "none"},
            "date_filed_from is after": {
                "last_name": "Sampleton",
                "date_filed_from": "2099-02-01",
                "date_filed_to": "2099-01-01",
            },
            "case_year_from is after": {
                "last_name": "Sampleton",
                "case_year_from": 2099,
                "case_year_to": 2098,
            },
        }
        for expected, fields in party.items():
            with self.assertRaises(PacerClientError, msg=expected) as raised:
                build_party_search_criteria(PacerPartySearchQuery(**fields))
            self.assertIn(expected, str(raised.exception))
            self.assertNotIn("900", str(raised.exception))

        case = {
            "names no case": {"court_type": "civil", "date_filed_from": "2099-01-01"},
            "begin with a letter": {"case_title": "*ampleton"},
            "multidistrict": {"case_number": "99-00042", "jpml_number": 12},
            "bankruptcy cases only": {
                "case_number": "99-00042",
                "date_discharged_to": "2099-01-01",
            },
        }
        for expected, fields in case.items():
            with self.assertRaises(PacerClientError, msg=expected) as raised:
                build_case_search_criteria(PacerCaseSearchQuery(**fields))
            self.assertIn(expected, str(raised.exception))


class CostTests(unittest.TestCase):
    def test_a_receipt_gives_the_pages_and_the_fee(self) -> None:
        cost = cost_from_receipt(
            {"billablePages": 1, "searchFee": ".10"}, PacerEnvironment.PRODUCTION
        )

        self.assertEqual(
            cost.model_dump(),
            {
                "billable_pages": 1,
                "fee_cents": 10,
                "environment": "production",
                "billed": True,
                "estimated": False,
            },
        )
        three = cost_from_receipt(
            {"billablePages": "3", "searchFee": 0.3}, PacerEnvironment.PRODUCTION
        )
        self.assertEqual((three.billable_pages, three.fee_cents, three.estimated), (3, 30, False))

    def test_without_a_readable_receipt_the_cost_is_estimated(self) -> None:
        for receipt in (None, {}, {"billablePages": "one", "searchFee": "free"}, "receipt"):
            cost = cost_from_receipt(receipt, PacerEnvironment.PRODUCTION)
            self.assertEqual((cost.billable_pages, cost.fee_cents), (1, 10))
            self.assertTrue(cost.estimated)
            self.assertTrue(cost.billed)

        pages_only = cost_from_receipt({"billablePages": 2}, PacerEnvironment.PRODUCTION)
        self.assertEqual((pages_only.billable_pages, pages_only.fee_cents), (2, 20))
        self.assertTrue(pages_only.estimated)

    def test_qa_searches_are_not_billed(self) -> None:
        cost = cost_from_receipt({"billablePages": 1, "searchFee": ".10"}, PacerEnvironment.QA)

        self.assertFalse(cost.billed)
        self.assertEqual(cost.environment, "qa")


class SearchTests(_Transported):
    async def test_a_party_search_returns_one_redacted_page_and_its_cost(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search(
            {"last_name": "Sampleton", "first_name": "Avery", "ssn": TAX_ID, "ssn4": "4321"},
            credentials=caller(client_code=CLIENT_CODE),
        )

        self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
        self.assertTrue(result.requires_human_review)
        self.assertEqual(result.metadata["pacer_account"], "caller")
        self.assertEqual(result.metadata["environment"], "production")
        self.assertEqual((result.page, result.more), (1, False))
        assert result.cost is not None
        self.assertEqual(
            result.cost.model_dump(),
            {
                "billable_pages": 1,
                "fee_cents": 10,
                "environment": "production",
                "billed": True,
                "estimated": False,
            },
        )
        record = result.records[0]
        self.assertEqual(record["schema_name"], "title_mcp.pacer_party_search")
        self.assertEqual(record["record_type"], "pacer_party_search")
        self.assertEqual(record["source"]["environment"], "production")
        self.assertEqual(record["query"]["ssn"], "***-**-4321")
        self.assertEqual(record["query"]["ssn4"], "****")
        self.assertEqual(record["search_criteria"]["ssn"], "***-**-4321")
        self.assertEqual(record["search_criteria"]["ssn4"], "****")
        party = record["parties"][0]
        self.assertEqual(party["party_name"], "Avery Sampleton")
        self.assertEqual(party["party_role"], "db")
        self.assertEqual(party["court_id"], "ohsb")
        self.assertEqual(party["case_number"], "1:2099bk00042")
        self.assertEqual(party["bankruptcy_chapter"], "7")
        self.assertTrue(party["is_open"])
        self.assertNotIn("ssn", party["raw"])
        self.assertNotIn("ssn4", party["raw"]["courtCase"])
        self.assertTrue(record["source_specific"]["pacer"]["receipt_removed"])

        # One sign-in, one page, one sign-out, in that order.
        self.assertEqual(
            [call["url"] for call in transport.calls],
            [
                "https://pacer.login.uscourts.gov/services/cso-auth",
                "https://pcl.uscourts.gov/pcl-public-api/rest/parties/find?page=0",
                "https://pacer.login.uscourts.gov/services/cso-logout",
            ],
        )
        search = transport.search_calls[0]
        self.assertEqual(search["headers"]["x-next-gen-cso"], TOKEN)
        self.assertEqual(search["headers"]["x-client-code"], CLIENT_CODE)
        self.assertEqual(search["body"]["ssn"], "900004321")
        # Neither the account, the session, the tax id nor the receipt comes back.
        answer = result.model_dump_json()
        self.assertNoSecret(answer)
        self.assertNotIn(USERNAME, answer)
        self.assertNotIn("transactionDate", answer)

    async def test_a_page_is_asked_for_by_number_and_no_further_page_is_fetched(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page(last=False, number=2)]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search(
            {"last_name": "Sampleton", "page": 3}, credentials=caller()
        )

        self.assertEqual((result.page, result.more), (3, True))
        self.assertEqual(result.records[0]["total_pages"], 4)
        self.assertEqual(result.records[0]["total_results"], 200)
        self.assertEqual(len(transport.search_calls), 1)
        self.assertTrue(transport.search_calls[0]["url"].endswith("/parties/find?page=2"))

    async def test_a_case_search_returns_cases(self) -> None:
        transport = self.use(FakeTransport(searches=[case_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.case_search(
            {"case_number": "2:99-cv-00077", "court_type": "civil"}, credentials=caller()
        )

        self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
        record = result.records[0]
        self.assertEqual(record["schema_name"], "title_mcp.pacer_case_search")
        self.assertEqual(record["record_type"], "pacer_case_search")
        case = record["cases"][0]
        self.assertEqual(case["case_title"], "Sampleton v. Example Holdings LLC")
        self.assertEqual(case["date_closed"], "2099-03-01")
        self.assertEqual(case["nature_of_suit"], "190")
        self.assertFalse(case["is_open"])
        self.assertEqual(
            transport.search_calls[0]["url"],
            "https://pcl.uscourts.gov/pcl-public-api/rest/cases/find?page=0",
        )
        self.assertEqual(
            transport.search_calls[0]["body"],
            {"jurisdictionType": "cv", "caseNumberFull": "2:99-cv-00077"},
        )
        self.assertNotIn("x-client-code", transport.search_calls[0]["headers"])
        self.assertEqual(len(transport.sign_outs), 1)

    async def test_a_search_with_no_matches_still_reports_its_cost(self) -> None:
        empty = {
            "receipt": {"billablePages": 1, "searchFee": ".10"},
            "pageInfo": {"number": 0, "totalPages": 0, "totalElements": 0, "last": True},
            "content": [],
        }
        self.use(FakeTransport(searches=[empty]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())

        self.assertEqual(result.status, SourceResultStatus.NO_RESULTS)
        assert result.cost is not None
        self.assertEqual((result.cost.fee_cents, result.cost.billed), (10, True))
        self.assertFalse(result.more)

    async def test_without_a_receipt_the_cost_is_estimated(self) -> None:
        self.use(FakeTransport(searches=[party_page(receipt=False)]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())

        assert result.cost is not None
        self.assertEqual((result.cost.billable_pages, result.cost.fee_cents), (1, 10))
        self.assertTrue(result.cost.estimated)
        self.assertFalse(result.records[0]["source_specific"]["pacer"]["receipt_removed"])

    async def test_a_refused_query_sends_nothing_at_all(self) -> None:
        transport = self.use(FakeTransport())
        connector = PacerCaseLocatorSourceConnector(settings=settings())
        refused = [
            await connector.party_search({"court_type": "civil"}, credentials=caller()),
            await connector.party_search(
                {"last_name": "Sampleton", "court_type": "civil", "ssn": TAX_ID},
                credentials=caller(),
            ),
            await connector.party_search(
                {"last_name": "Sampleton", "court_type": "martial"}, credentials=caller()
            ),
            await connector.party_search(
                {"last_name": "Sampleton", "ssn": TAX_ID, "page": 0}, credentials=caller()
            ),
            await connector.party_search(
                {"last_name": "Sampleton", "date_filed_from": TAX_ID}, credentials=caller()
            ),
            await connector.case_search({"court_ids": ["ohsd"]}, credentials=caller()),
        ]

        for result in refused:
            self.assertEqual(result.status, SourceResultStatus.FAILED)
            self.assertIn("Nothing was sent to PACER", result.warnings[0])
            self.assertFalse(result.metadata["request_sent"])
            self.assertIsNone(result.cost)
            # A refusal names the field, never the value that was sent in it.
            self.assertNoSecret(result.model_dump_json())
        self.assertIn("court_type", refused[2].warnings[0])
        self.assertIn("page", refused[3].warnings[0])
        self.assertEqual(transport.calls, [])

    async def test_a_search_over_the_callers_fee_limit_is_not_sent(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page(), party_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        for limit in (0, 9, -1, "10"):
            result = await connector.party_search(
                {"last_name": "Sampleton"}, credentials=caller(), max_fee_cents=limit
            )
            self.assertEqual(result.status, SourceResultStatus.FAILED)
            self.assertIn("max_fee_cents", result.warnings[0])
            self.assertIn("nothing was billed", result.warnings[0])
        self.assertEqual(transport.calls, [])

        allowed = await connector.party_search(
            {"last_name": "Sampleton"}, credentials=caller(), max_fee_cents=10
        )
        self.assertEqual(allowed.status, SourceResultStatus.SUCCEEDED)

        # QA searches are not billed, so no limit stops one.
        free = await PacerCaseLocatorSourceConnector(
            settings=settings(pacer_qa_mode=True)
        ).party_search({"last_name": "Sampleton"}, credentials=caller(), max_fee_cents=0)
        self.assertEqual(free.status, SourceResultStatus.SUCCEEDED)
        assert free.cost is not None
        self.assertFalse(free.cost.billed)

    async def test_the_qa_switch_moves_every_request_to_the_qa_hosts(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page(), case_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings(pacer_qa_mode=True))

        party = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())
        case = await connector.case_search({"case_number": "99-00077"}, credentials=caller())

        for result in (party, case):
            assert result.cost is not None
            self.assertEqual(result.cost.environment, "qa")
            self.assertFalse(result.cost.billed)
            self.assertEqual(result.metadata["environment"], "qa")
            self.assertEqual(result.records[0]["source"]["environment"], "qa")
        hosts = {call["url"].split("/")[2] for call in transport.calls}
        self.assertEqual(hosts, {"qa-login.uscourts.gov", "qa-pcl.uscourts.gov"})

    async def test_a_refused_sign_in_fails_the_search_after_one_attempt(self) -> None:
        transport = self.use(FakeTransport(login=LOGIN_REFUSED, searches=[party_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())

        self.assertEqual(result.status, SourceResultStatus.FAILED)
        self.assertIn(LOGIN_REFUSED["errorDescription"], result.warnings[0])
        self.assertEqual(len(transport.sign_ins), 1)
        self.assertEqual(transport.search_calls, [])

    async def test_an_account_the_courts_say_cannot_search_is_not_searched_with(self) -> None:
        transport = self.use(
            FakeTransport(
                login={**LOGIN_OK, "errorDescription": CLIENT_CODE_NOTE}, searches=[party_page()]
            )
        )
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())

        self.assertEqual(result.status, SourceResultStatus.FAILED)
        self.assertIn("Client Code", result.warnings[0])
        self.assertEqual(transport.search_calls, [])
        # The session the sign-in opened is still closed.
        self.assertEqual(len(transport.sign_outs), 1)

    async def test_http_errors_and_timeouts_become_plain_failures_and_sign_out(self) -> None:
        expected = {
            401: "HTTP 401",
            403: "HTTP 403",
            406: "HTTP 406",
            429: "HTTP 429",
            500: "HTTP 500",
            503: "HTTP 503",
        }
        failures: list[tuple[Any, str]] = list(expected.items())
        failures += [
            (TimeoutError(), "did not answer within"),
            (URLError(TimeoutError()), "did not answer within"),
            (URLError("unreachable"), "unreachable"),
            (ConnectionResetError(), "connection error"),
            (({"content": "not rows"}, {}), ""),
        ]
        for failure, words in failures:
            transport = self.use(FakeTransport(searches=[failure]))
            connector = PacerCaseLocatorSourceConnector(settings=settings())

            result = await connector.party_search(
                {"last_name": "Sampleton", "ssn": TAX_ID}, credentials=caller(otp_code=OTP)
            )

            if words:
                self.assertEqual(result.status, SourceResultStatus.FAILED, msg=words)
                self.assertIn(words, result.warnings[0])
                self.assertTrue(result.metadata["request_sent"])
            # A fresh session is never signed in a second time, and is always closed.
            self.assertEqual(len(transport.sign_ins), 1)
            self.assertEqual(len(transport.search_calls), 1)
            self.assertEqual(len(transport.sign_outs), 1)
            self.assertNoSecret(result.model_dump_json())

    async def test_a_failed_sign_out_does_not_fail_the_search(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page()], logout=500))
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        result = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())

        self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
        self.assertEqual(len(transport.sign_outs), 1)

    async def test_each_call_gets_its_own_session_whichever_account_it_uses(self) -> None:
        transport = self.use(FakeTransport(searches=[party_page(), party_page(), case_page()]))
        configured = settings(
            pacer_username="server-user", pacer_password="server-not-a-real-password"
        )
        connector = PacerCaseLocatorSourceConnector(settings=configured)

        first = await connector.party_search({"last_name": "Sampleton"})
        second = await connector.party_search({"last_name": "Sampleton"}, credentials=caller())
        third = await connector.case_search({"case_number": "99-00077"})

        self.assertEqual(
            [result.metadata["pacer_account"] for result in (first, second, third)],
            ["server", "caller", "server"],
        )
        self.assertEqual(
            [call["body"]["loginId"] for call in transport.sign_ins],
            ["server-user", USERNAME, "server-user"],
        )
        self.assertEqual(len(transport.sign_outs), 3)

    async def test_no_account_anywhere_requires_configuration(self) -> None:
        transport = self.use(FakeTransport())
        connector = PacerCaseLocatorSourceConnector(settings=settings())

        for result in (
            await connector.party_search({"last_name": "Sampleton"}),
            await connector.case_search({"case_number": "99-00077"}),
            await connector.query(
                SourceQuery(
                    jurisdiction=Jurisdiction(country="US"),
                    kind=SourceKind.COURT,
                    criteria={"search": "case", "case_number": "99-00077"},
                )
            ),
        ):
            self.assertEqual(result.status, SourceResultStatus.REQUIRES_CONFIGURATION)
            self.assertIn("TITLE_MCP_PACER_USERNAME", result.warnings[0])
        self.assertEqual(transport.calls, [])

    async def test_nothing_secret_reaches_a_log(self) -> None:
        self.use(FakeTransport(searches=[party_page(), 401, case_page()]))
        connector = PacerCaseLocatorSourceConnector(settings=settings())
        account = caller(client_code=CLIENT_CODE, otp_code=OTP, totp_secret=TOTP_SECRET)

        with self.assertLogs("title_mcp", level=logging.DEBUG) as logs:
            await connector.login_check(credentials=account)
            await connector.party_search(
                {"last_name": "Sampleton", "ssn": TAX_ID, "ssn4": "4321"}, credentials=account
            )
            await connector.party_search(
                {"last_name": "Sampleton", "ssn": TAX_ID}, credentials=account
            )
            await connector.case_search({"case_number": "99-00077"}, credentials=account)

        written = "\n".join(logs.output)
        self.assertIn("PACER", written)
        self.assertNoSecret(written)
        self.assertNotIn(USERNAME, written)
        self.assertNotIn("Sampleton", written)


class ClientSessionTests(_Transported):
    def client(self, transport: FakeTransport, **extra: Any) -> PacerClient:
        return PacerClient(USERNAME, PASSWORD, opener=transport, **extra)

    def test_a_kept_session_that_expired_is_signed_in_once_more_and_no_more(self) -> None:
        transport = FakeTransport(searches=[401, party_page()])
        client = self.client(transport)
        client.auth_token = "fake-expired-token"

        record = client.party_search(PacerPartySearchQuery(last_name="Sampleton"))

        self.assertEqual(record.result_count, 1)
        self.assertEqual(len(transport.sign_ins), 1)
        self.assertEqual(
            [call["headers"]["x-next-gen-cso"] for call in transport.search_calls],
            ["fake-expired-token", TOKEN],
        )

        transport = FakeTransport(searches=[401, 401, party_page()])
        client = self.client(transport)
        client.auth_token = "fake-expired-token"
        with self.assertRaises(PacerClientError) as raised:
            client.party_search(PacerPartySearchQuery(last_name="Sampleton"))
        self.assertIn("HTTP 401", str(raised.exception))
        self.assertEqual(len(transport.sign_ins), 1)
        self.assertEqual(len(transport.search_calls), 2)

    def test_an_account_with_a_passcode_is_never_signed_in_a_second_time(self) -> None:
        for extra in ({"otp_code": OTP}, {"totp_secret": TOTP_SECRET}):
            transport = FakeTransport(searches=[401, party_page()])
            client = self.client(transport, **extra)
            client.auth_token = "fake-expired-token"

            with self.assertRaises(PacerClientError):
                client.party_search(PacerPartySearchQuery(last_name="Sampleton"))

            self.assertEqual(transport.sign_ins, [])
            self.assertEqual(len(transport.search_calls), 1)

    def test_a_token_the_courts_reissue_replaces_the_old_one(self) -> None:
        transport = FakeTransport(
            searches=[(party_page(), {"X-NEXT-GEN-CSO": RENEWED_TOKEN}), party_page()]
        )
        client = self.client(transport)

        client.party_search(PacerPartySearchQuery(last_name="Sampleton"))
        client.logout()

        self.assertEqual(transport.sign_outs[0]["body"], {"nextGenCSO": RENEWED_TOKEN})
        self.assertIsNone(client.auth_token)

    def test_errors_carry_no_credential_token_or_cause(self) -> None:
        for failure in (401, 500, TimeoutError(), URLError("unreachable")):
            transport = FakeTransport(searches=[failure])
            client = self.client(transport, otp_code=OTP)

            with self.assertRaises(PacerClientError) as raised:
                client.party_search(PacerPartySearchQuery(last_name="Sampleton", ssn=TAX_ID))

            problem = raised.exception
            self.assertNoSecret(str(problem))
            self.assertNoSecret(repr(problem))
            self.assertIsNone(problem.__cause__)
            self.assertTrue(problem.__suppress_context__)

    async def test_the_bankruptcy_search_runs_on_the_same_client_and_reports_its_cost(
        self,
    ) -> None:
        transport = self.use(FakeTransport(searches=[party_page(), party_page()]))
        configured = settings(
            pacer_username="server-user", pacer_password="server-not-a-real-password"
        )
        connector = PacerBankruptcySourceConnector(settings=configured)
        query = SourceQuery(
            jurisdiction=Jurisdiction(country="US"),
            kind=SourceKind.COURT,
            criteria={"last_name": "Sampleton", "ssn4": "4321"},
        )

        with self.assertLogs("title_mcp", level=logging.DEBUG) as logs:
            own = await connector.query(query, credentials=caller())
            servers = await connector.query(query)

        # The search is logged without who or what was searched for.
        self.assertNotIn("Sampleton", "\n".join(logs.output))
        self.assertNoSecret("\n".join(logs.output))

        for result in (own, servers):
            self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
            record = result.records[0]
            self.assertEqual(record["schema_name"], "title_mcp.pacer_bankruptcy_search")
            self.assertEqual(record["cases"][0]["case_number"], "1:2099bk00042")
            self.assertEqual(record["query"]["ssn4"], "****")
            self.assertEqual(record["search_criteria"]["ssn4"], "****")
            self.assertTrue(record["summary"]["title_officer_review_required"])
            assert result.cost is not None
            self.assertEqual((result.cost.fee_cents, result.cost.billed), (10, True))
            self.assertEqual((result.page, result.more), (1, False))
            self.assertNoSecret(result.model_dump_json())
        self.assertEqual(
            transport.search_calls[0]["body"],
            {
                "jurisdictionType": "Bankruptcy",
                "exactNameMatch": "false",
                "lastName": "Sampleton",
                "ssn4": "4321",
            },
        )
        # The caller's session is closed; the server's own is kept, as before.
        self.assertEqual(
            [call["body"]["loginId"] for call in transport.sign_ins], [USERNAME, "server-user"]
        )
        self.assertEqual(len(transport.sign_outs), 1)


class ToolTests(_Transported):
    def test_the_tools_answer_over_http_under_the_account_in_the_headers(self) -> None:
        transport = self.use(
            FakeTransport(searches=[party_page(), case_page(), party_page(last=False, number=1)])
        )
        configured = settings()
        platform = TitleMCPPlatform(settings=configured, repository=InMemoryWorkflowRepository())
        app = create_mcp_server(configured, platform).streamable_http_app()
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        account = {
            "X-PACER-Username": USERNAME,
            "X-PACER-Password": PASSWORD,
            "X-PACER-Client-Code": CLIENT_CODE,
            "X-PACER-OTP": OTP,
            "X-PACER-Filer": "0",
        }

        def answer(response: Any) -> dict[str, Any]:
            text = response.text
            if response.headers.get("content-type", "").startswith("text/event-stream"):
                text = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")][
                    -1
                ]
            return json.loads(json.loads(text)["result"]["content"][0]["text"])

        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            opened = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            session = opened.headers.get("mcp-session-id")
            if session:
                headers["Mcp-Session-Id"] = session
            headers["MCP-Protocol-Version"] = "2025-06-18"
            client.post(
                "/mcp",
                headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

            def call(name: str, arguments: dict[str, Any], sent: dict[str, str]) -> Any:
                return client.post(
                    "/mcp",
                    headers={**headers, **sent},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )

            check = call("pacer_login_check", {}, account)
            party = call(
                "pacer_party_search",
                {"last_name": "Sampleton", "ssn": TAX_ID, "court_type": "bankruptcy"},
                account,
            )
            case = call("pacer_case_search", {"case_number": "2:99-cv-00077"}, account)
            more = call("pacer_party_search", {"last_name": "Sampleton", "page": 2}, account)
            capped = call(
                "pacer_party_search", {"last_name": "Sampleton", "max_fee_cents": 5}, account
            )
            unnamed = call("pacer_party_search", {"court_type": "civil"}, account)
            half = [
                call(name, arguments, {"X-PACER-Username": USERNAME})
                for name, arguments in (
                    ("pacer_login_check", {}),
                    ("pacer_party_search", {"last_name": "Sampleton"}),
                    ("pacer_case_search", {"case_number": "99-00077"}),
                )
            ]
            none = [
                call(name, arguments, {})
                for name, arguments in (
                    ("pacer_login_check", {}),
                    ("pacer_party_search", {"last_name": "Sampleton"}),
                    ("pacer_case_search", {"case_number": "99-00077"}),
                )
            ]

        found = answer(check)
        self.assertEqual(
            set(found),
            {
                "schema_name",
                "schema_version",
                "record_type",
                "status",
                "accepted",
                "login_result",
                "message",
                "warning",
                "needs_one_time_code",
                "environment",
                "metadata",
            },
        )
        self.assertTrue(found["accepted"])
        self.assertEqual(found["environment"], "production")
        self.assertEqual(found["metadata"]["pacer_account"], "caller")

        found = answer(party)
        self.assertEqual(found["status"], "succeeded")
        self.assertEqual(found["source_id"], "us-federal-pacer-case-locator")
        self.assertEqual(found["metadata"]["pacer_account"], "caller")
        self.assertEqual(
            found["cost"],
            {
                "billable_pages": 1,
                "fee_cents": 10,
                "environment": "production",
                "billed": True,
                "estimated": False,
            },
        )
        self.assertEqual((found["page"], found["more"]), (1, False))
        self.assertEqual(found["records"][0]["query"]["ssn"], "***-**-4321")

        found = answer(case)
        self.assertEqual(found["status"], "succeeded")
        self.assertEqual(found["records"][0]["cases"][0]["case_number"], "2:2099cv00077")
        self.assertEqual(found["cost"]["fee_cents"], 10)

        self.assertEqual((answer(more)["page"], answer(more)["more"]), (2, True))
        self.assertIn("max_fee_cents", answer(capped)["warnings"][0])
        self.assertIn("last name", answer(unnamed)["warnings"][0])

        for response in half:
            self.assertEqual(answer(response)["status"], "requires_configuration")
        self.assertIn("X-PACER-Password", answer(half[0])["message"])
        self.assertIn("X-PACER-Password", answer(half[1])["warnings"][0])
        for response in none:
            self.assertEqual(answer(response)["status"], "requires_configuration")

        # Every sign-in carried the caller's account, passcode and filer choice, and
        # every session that opened was closed. The refused calls sent nothing.
        self.assertEqual(len(transport.sign_ins), 4)
        for sign_in in transport.sign_ins:
            self.assertEqual(sign_in["body"]["loginId"], USERNAME)
            self.assertEqual(sign_in["body"]["otpCode"], OTP)
            self.assertNotIn("redactFlag", sign_in["body"])
        self.assertEqual(len(transport.search_calls), 3)
        self.assertEqual(len(transport.sign_outs), 4)
        for response in (check, party, case, more, capped, unnamed, *half, *none):
            self.assertNoSecret(response.text)

    def test_the_tools_are_listed_read_only_and_open_world(self) -> None:
        server = create_mcp_server(settings(mcp_transport="streamable-http"))

        with TestClient(server.streamable_http_app()) as client:
            catalog = client.get("/").json()

        tools = {tool["name"]: tool for tool in catalog["tools"]}
        for name in (
            "pacer_login_check",
            "pacer_party_search",
            "pacer_case_search",
            "pacer_bankruptcy_search",
        ):
            annotations = tools[name]["annotations"]
            self.assertTrue(annotations["readOnlyHint"], msg=name)
            self.assertTrue(annotations["openWorldHint"], msg=name)
            self.assertFalse(annotations["destructiveHint"], msg=name)
        parameters = {parameter["name"] for parameter in tools["pacer_party_search"]["parameters"]}
        self.assertLessEqual({"last_name", "court_type", "page", "max_fee_cents"}, parameters)
        self.assertNotIn("max_pages", parameters)
        # The existing tool keeps the arguments it had.
        self.assertEqual(
            {parameter["name"] for parameter in tools["pacer_bankruptcy_search"]["parameters"]},
            {
                "last_name",
                "ssn",
                "ssn4",
                "first_name",
                "middle_name",
                "tax_id_type",
                "business_name",
                "court_id",
                "case_number",
                "case_year_from",
                "case_year_to",
                "exact_name_match",
                "requested_by",
            },
        )


if __name__ == "__main__":
    unittest.main()
