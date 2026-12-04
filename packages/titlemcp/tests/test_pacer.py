from __future__ import annotations

import json
import unittest
from typing import Any

from starlette.testclient import TestClient

from title_mcp.domain.models import Jurisdiction
from title_mcp.mcp.server import create_mcp_server
from title_mcp.platform import TitleMCPPlatform
from title_mcp.settings import TitleMCPSettings
from title_mcp.sources import SourceKind, SourceQuery, SourceResultStatus
from title_mcp.sources.pacer import (
    PacerBankruptcyCaseRecord,
    PacerBankruptcySearchQuery,
    PacerBankruptcySearchRecord,
    PacerBankruptcySearchSummary,
    PacerBankruptcySourceConnector,
    PacerClientError,
    PacerCredentials,
    build_bankruptcy_party_search_criteria,
    clean_business_name,
    clean_last_name_for_pacer,
    credentials_from_headers,
    is_valid_ssn_deep,
    redacted_criteria,
)
from title_mcp.state import InMemoryWorkflowRepository


class PacerTests(unittest.IsolatedAsyncioTestCase):
    def test_ssn_validation_uses_deeper_rules(self) -> None:
        self.assertTrue(is_valid_ssn_deep("111-22-3333"))
        self.assertFalse(is_valid_ssn_deep("000-22-3333"))
        self.assertFalse(is_valid_ssn_deep("666-22-3333"))
        self.assertFalse(is_valid_ssn_deep("912-22-3333"))
        self.assertFalse(is_valid_ssn_deep("123-45-6789"))

    def test_name_normalization_preserves_business_names(self) -> None:
        self.assertEqual(clean_last_name_for_pacer("Smith, John"), "Smith")
        self.assertEqual(clean_last_name_for_pacer("Smith-Jones"), "Smith-Jones")
        self.assertEqual(clean_business_name(" Example Holdings, LLC "), "Example Holdings, LLC")

    def test_person_criteria_redacts_ssn_for_return_payloads(self) -> None:
        criteria = build_bankruptcy_party_search_criteria(
            PacerBankruptcySearchQuery(
                last_name="Smith, John",
                first_name="John",
                ssn="111-22-3333",
                exact_name_match=True,
            )
        )

        self.assertEqual(criteria["lastName"], "Smith")
        self.assertEqual(criteria["firstName"], "John")
        self.assertEqual(criteria["ssn"], "111223333")
        self.assertEqual(criteria["exactNameMatch"], "true")
        self.assertEqual(redacted_criteria(criteria)["ssn"], "***-**-3333")

    def test_entity_criteria_uses_business_name_with_ein(self) -> None:
        criteria = build_bankruptcy_party_search_criteria(
            PacerBankruptcySearchQuery(
                tax_id_type="EIN",
                business_name="Example Holdings, LLC",
            )
        )

        self.assertEqual(criteria["lastName"], "Example Holdings, LLC")
        self.assertNotIn("ssn", criteria)

    def test_entity_criteria_infers_business_search_from_business_name(self) -> None:
        criteria = build_bankruptcy_party_search_criteria(
            PacerBankruptcySearchQuery(business_name="Example Holdings LLC")
        )

        self.assertEqual(criteria["lastName"], "Example Holdings LLC")
        self.assertNotIn("ssn", criteria)

    async def test_source_requires_configuration_without_credentials(self) -> None:
        connector = PacerBankruptcySourceConnector(
            settings=TitleMCPSettings(
                pacer_username=None,
                pacer_password=None,
                load_entry_point_adapters=False,
                load_entry_point_capabilities=False,
                load_entry_point_sources=False,
                load_entry_point_vendors=False,
                load_entry_point_toolsets=False,
            )
        )

        result = await connector.query(
            SourceQuery(
                jurisdiction=Jurisdiction(country="US"),
                kind=SourceKind.COURT,
                criteria={"last_name": "Smith"},
            )
        )

        self.assertEqual(result.status, SourceResultStatus.REQUIRES_CONFIGURATION)
        self.assertIn("TITLE_MCP_PACER_USERNAME", result.warnings[0])

    def test_a_request_names_its_own_account_in_headers(self) -> None:
        self.assertIsNone(credentials_from_headers(None))
        self.assertIsNone(credentials_from_headers({"Accept": "application/json"}))

        found = credentials_from_headers(
            {
                "X-PACER-Username": " example-user ",
                "x-pacer-password": "not-a-real-password",
                "X-Pacer-Client-Code": "FILE-1",
            }
        )

        assert found is not None
        self.assertEqual(found.username, "example-user")
        self.assertEqual(found.password, "not-a-real-password")
        self.assertEqual(found.client_code, "FILE-1")
        self.assertNotIn("not-a-real-password", repr(found))

    def test_half_an_account_is_refused_rather_than_billing_the_servers(self) -> None:
        with self.assertRaises(PacerClientError):
            credentials_from_headers({"X-PACER-Username": "example-user"})
        with self.assertRaises(PacerClientError):
            credentials_from_headers({"X-PACER-Password": "not-a-real-password"})

    async def test_a_callers_account_gets_its_own_session_and_is_signed_out(self) -> None:
        servers = _FakePacerClient()
        made: list[_FakePacerClient] = []

        def factory(credentials: PacerCredentials) -> _FakePacerClient:
            client = _FakePacerClient(account=credentials.username)
            made.append(client)
            return client

        connector = PacerBankruptcySourceConnector(client=servers, client_factory=factory)
        query = SourceQuery(
            jurisdiction=Jurisdiction(country="US"),
            kind=SourceKind.COURT,
            criteria={"last_name": "Smith", "ssn": "111-22-3333"},
        )

        result = await connector.query(
            query,
            credentials=PacerCredentials(username="example-user", password="not-a-real-password"),
        )

        self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
        self.assertEqual(result.metadata["pacer_account"], "caller")
        self.assertEqual([c.account for c in made], ["example-user"])
        self.assertEqual((made[0].searches, made[0].signed_out), (1, True))
        self.assertEqual((servers.searches, servers.signed_out), (0, False))
        self.assertNotIn("not-a-real-password", result.model_dump_json())

        # Without one, the server's account answers, and is left signed in.
        result = await connector.query(query)

        self.assertEqual(result.metadata["pacer_account"], "server")
        self.assertEqual((servers.searches, servers.signed_out), (1, False))
        self.assertEqual(len(made), 1)

    async def test_a_callers_session_is_signed_out_when_its_search_fails(self) -> None:
        made: list[_FakePacerClient] = []

        def factory(credentials: PacerCredentials) -> _FakePacerClient:
            client = _FakePacerClient(account=credentials.username, fails=True)
            made.append(client)
            return client

        connector = PacerBankruptcySourceConnector(
            client=_FakePacerClient(), client_factory=factory
        )

        result = await connector.query(
            SourceQuery(
                jurisdiction=Jurisdiction(country="US"),
                kind=SourceKind.COURT,
                criteria={"last_name": "Smith", "ssn": "111-22-3333"},
            ),
            credentials=PacerCredentials(username="example-user", password="not-a-real-password"),
        )

        self.assertEqual(result.status, SourceResultStatus.FAILED)
        self.assertEqual(result.metadata["pacer_account"], "caller")
        self.assertTrue(made[0].signed_out)

    def test_the_tool_searches_under_the_account_in_a_requests_headers(self) -> None:
        settings = TitleMCPSettings(
            environment="test",
            log_json=False,
            state_backend="memory",
            pacer_username=None,
            pacer_password=None,
            load_entry_point_adapters=False,
            load_entry_point_capabilities=False,
            load_entry_point_sources=False,
            load_entry_point_vendors=False,
            load_entry_point_plugins=False,
            load_entry_point_toolsets=False,
        )
        platform = TitleMCPPlatform(settings=settings, repository=InMemoryWorkflowRepository())
        accounts: list[tuple[str, str | None]] = []

        def factory(credentials: PacerCredentials) -> _FakePacerClient:
            accounts.append((credentials.username, credentials.client_code))
            return _FakePacerClient(account=credentials.username)

        platform.sources.register(
            PacerBankruptcySourceConnector(settings=settings, client_factory=factory)
        )
        app = create_mcp_server(settings, platform).streamable_http_app()
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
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
            call = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "pacer_bankruptcy_search",
                    "arguments": {"last_name": "Smith", "ssn": "111-22-3333"},
                },
            }

            own = client.post(
                "/mcp",
                json=call,
                headers={
                    **headers,
                    "X-PACER-Username": "example-user",
                    "X-PACER-Password": "not-a-real-password",
                    "X-PACER-Client-Code": "FILE-1",
                },
            )
            half = client.post(
                "/mcp",
                json={**call, "id": 3},
                headers={**headers, "X-PACER-Username": "example-user"},
            )
            none = client.post("/mcp", json={**call, "id": 4}, headers=headers)

        found = answer(own)
        self.assertEqual(found["status"], "succeeded")
        self.assertEqual(found["metadata"]["pacer_account"], "caller")
        self.assertEqual(accounts, [("example-user", "FILE-1")])
        self.assertNotIn("not-a-real-password", own.text)
        # Half an account is refused; none at all falls to the server's, which has none here.
        self.assertEqual(answer(half)["status"], "requires_configuration")
        self.assertIn("X-PACER-Password", answer(half)["warnings"][0])
        self.assertEqual(answer(none)["status"], "requires_configuration")
        self.assertIn("TITLE_MCP_PACER_USERNAME", answer(none)["warnings"][0])
        self.assertEqual(len(accounts), 1)

    async def test_source_returns_structured_bankruptcy_record(self) -> None:
        connector = PacerBankruptcySourceConnector(client=_FakePacerClient())

        result = await connector.query(
            SourceQuery(
                jurisdiction=Jurisdiction(country="US"),
                kind=SourceKind.COURT,
                criteria={"last_name": "Smith", "ssn": "111-22-3333"},
            )
        )

        self.assertEqual(result.status, SourceResultStatus.SUCCEEDED)
        self.assertEqual(result.records[0]["schema_name"], "title_mcp.pacer_bankruptcy_search")
        self.assertEqual(result.records[0]["query"]["ssn"], "***-**-3333")
        self.assertEqual(result.records[0]["cases"][0]["case_number"], "25-10001")
        self.assertTrue(result.records[0]["summary"]["title_officer_review_required"])
        self.assertTrue(result.metadata["title_officer_review_required"])


class _FakePacerClient:
    def __init__(self, account: str = "server", fails: bool = False) -> None:
        self.account = account
        self.fails = fails
        self.searches = 0
        self.signed_out = False

    def logout(self) -> None:
        self.signed_out = True

    def bankruptcy_search(self, query: PacerBankruptcySearchQuery) -> PacerBankruptcySearchRecord:
        self.searches += 1
        if self.fails:
            raise RuntimeError("the search did not answer")
        return PacerBankruptcySearchRecord(
            source={
                "source_id": PacerBankruptcySourceConnector.source_id,
                "source_name": "PACER Case Locator Bankruptcy Party Search",
                "environment": "qa",
                "retrieved_at": "2026-05-14T18:00:00+00:00",
            },
            query={
                "last_name": query.last_name,
                "ssn": "***-**-3333",
            },
            search_criteria={"lastName": "Smith", "ssn": "***-**-3333"},
            result_count=1,
            cases=[
                PacerBankruptcyCaseRecord(
                    party_name="John Smith",
                    first_name="John",
                    last_name="Smith",
                    court_id="ohsb",
                    case_number="25-10001",
                    date_filed="2025-01-05",
                    bankruptcy_chapter="7",
                    disposition_method=None,
                    is_open=True,
                    raw={"firstName": "John", "lastName": "Smith"},
                )
            ],
            summary=PacerBankruptcySearchSummary(
                title_officer_review_required=True,
                text=(
                    "TITLE OFFICER REVIEW IS REQUIRED\n\nJohn Smith - Ch.7 - 2025 - OHSB - 25-10001"
                ),
            ),
            duration_seconds=0.01,
        )


if __name__ == "__main__":
    unittest.main()
