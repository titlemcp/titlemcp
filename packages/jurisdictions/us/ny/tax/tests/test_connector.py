"""The connector end to end, on fixtures: the feasibility study's cases as regression tests."""

from __future__ import annotations

import tomllib
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from nyc_fakes import (
    FakeGeoSearch,
    FakeOpenData,
    FakePortal,
    feature,
    fixture,
    pluto_rows,
)
from titlemcp_us_ny_tax.adapters import NewYorkCityTaxCertificateAdapter
from titlemcp_us_ny_tax.connector import NewYorkCityTaxConnector
from titlemcp_us_ny_tax.manifest import capability_manifest
from titlemcp_us_ny_tax.portal import (
    PortalAccount,
    PortalBlocked,
    PortalError,
    parse_balance,
    parse_payments,
)
from titlemcp_us_ny_tax.toolsets import TOOL_NAME, NewYorkCityTaxToolset

from title_mcp.domain.models import Jurisdiction, OrderRef, WorkflowKind, WorkflowRequest
from title_mcp.domain.tax import PropertyTaxQuery
from title_mcp.observability import SourceMonitor
from title_mcp.settings import TitleMCPSettings
from title_mcp.sources import PropertyTaxSource, SourceKind, SourceQuery, SourceResultStatus

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PORTAL = PACKAGE_ROOT / "tests" / "fixtures" / "portal"
TODAY = date(2026, 12, 30)
DATA_CURRENT = date(2026, 12, 29)

MANHATTAN = Jurisdiction(state="NY", county="New York County")
BRONX = Jurisdiction(state="NY", county="Bronx County")
BROOKLYN = Jurisdiction(state="NY", county="Kings County")
QUEENS = Jurisdiction(state="NY", county="Queens County")
STATEN_ISLAND = Jurisdiction(state="NY", county="Richmond County")

CHARGES = {
    "1008350041": fixture("open_data/esb_charges.json"),
    "3999910012": fixture("open_data/overdue_charges.json"),
    "2999920034": fixture("open_data/upcoming_charges.json"),
    "4999930056": fixture("open_data/paid_in_full_charges.json"),
}


def account(balance: str, payments: str | None = None) -> PortalAccount:
    pays, readable = parse_payments((PORTAL / payments).read_text()) if payments else ([], False)
    return PortalAccount(
        found=True,
        data_current_as_of=DATA_CURRENT,
        balance=parse_balance((PORTAL / balance).read_text()),
        payments=pays,
        payments_read=readable,
    )


def connector(
    *,
    portal: FakePortal | None = None,
    open_data: FakeOpenData | None = None,
    geo: FakeGeoSearch | None = None,
    enabled: bool = True,
    monitor: SourceMonitor | None = None,
) -> NewYorkCityTaxConnector:
    return NewYorkCityTaxConnector(
        settings=TitleMCPSettings(nyc_dof_portal_enabled=enabled),
        open_data=(
            open_data
            or FakeOpenData(
                charges=CHARGES, pluto=pluto_rows(), units=fixture("open_data/condo_units.json")
            )
        ).client(),
        geosearch=(geo or FakeGeoSearch()).client(),
        portal=portal,
        monitor=monitor or SourceMonitor(environment="test"),
        today=lambda: TODAY,
    )


async def read(c: NewYorkCityTaxConnector, jurisdiction: Jurisdiction, bbl: str):
    result = await c.find_tax_status(jurisdiction, PropertyTaxQuery(parcel_id=bbl))
    return result, (result.records[0] if result.records else None)


def money(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


class PublicExampleTests(unittest.IsolatedAsyncioTestCase):
    """Manhattan block 835 lot 41, as read on the portal on December 30, 2026."""

    async def test_the_balance_matches_the_portal_to_the_cent(self) -> None:
        result, record = await read(
            connector(portal=FakePortal(account("esb_balance.html", "esb_payhist.html"))),
            MANHATTAN,
            "1-00835-0041",
        )

        self.assertIs(result.status, SourceResultStatus.SUCCEEDED)
        self.assertEqual(record["schema_name"], "title_mcp.property_tax_status")
        self.assertEqual(record["parcel_id"], "1008350041")
        self.assertEqual(record["status"], "due")
        self.assertEqual(money(record["total_balance"]), Decimal("27293330.76"))
        self.assertEqual(money(record["upcoming_balance"]), Decimal("27293330.76"))
        self.assertEqual(money(record["past_due_balance"]), Decimal("0"))
        self.assertTrue(record["requires_human_review"])

    async def test_tax_and_the_other_charges_are_apart(self) -> None:
        _, record = await read(
            connector(portal=FakePortal(account("esb_balance.html", "esb_payhist.html"))),
            MANHATTAN,
            "1008350041",
        )

        year = record["years"][0]
        self.assertEqual(year["tax_year"], 2027)
        january = next(i for i in year["installments"] if i["due_on"] == "2027-01-01")
        self.assertEqual(money(january["balance"]), Decimal("26762973.68"))
        self.assertEqual(money(january["billed"]), Decimal("26762973.68"))
        open_charges = {
            c["label"]: money(c["balance"]) for c in record["other_charges"] if money(c["balance"])
        }
        self.assertEqual(
            open_charges,
            {
                "BID, account 39003": Decimal("526734.12"),
                "FIRE, account 48552": Decimal("315.00"),
                "FIRE, account 49008": Decimal("315.00"),
                "FIRE, account 50041": Decimal("2902.96"),
                "SIGN, account 41013": Decimal("45.00"),
                "SIGN, account 41014": Decimal("45.00"),
            },
        )

    async def test_payments_and_dates_are_given(self) -> None:
        _, record = await read(
            connector(portal=FakePortal(account("esb_balance.html", "esb_payhist.html"))),
            MANHATTAN,
            "1008350041",
        )

        self.assertEqual(len(record["payments"]), 24)
        self.assertEqual(record["last_payment_on"], "2026-06-29")
        self.assertEqual(record["source"]["data_as_of"], "2026-12-29")
        self.assertEqual(record["source"]["refreshed"], "live portal")
        self.assertEqual(record["source_specific"]["sources"], ["open_data_snapshot", "portal"])
        self.assertEqual(record["source_specific"]["open_data_extract"], "2026-11-15")
        self.assertTrue(any("Water and sewer" in note for note in record["notes"]))


class FeasibilityCaseTests(unittest.IsolatedAsyncioTestCase):
    """Anonymized lots from the study: invented identifiers, rescaled amounts."""

    async def test_overdue_tax_and_charges_with_interest_and_fees(self) -> None:
        result, record = await read(
            connector(portal=FakePortal(account("balance_overdue.html", "payhist_none.html"))),
            BROOKLYN,
            "3999910012",
        )

        # One snapshot charge isn't on the portal and no payment covers it.
        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(record["status"], "past_due")
        self.assertIsNone(record["total_balance"])
        self.assertIsNone(record["past_due_balance"])
        self.assertEqual(record["source_specific"]["portal_stated_total"], "899348.07")
        [missing] = [c for c in record["other_charges"] if c["balance"] is None]
        self.assertIn("account 90999", missing["label"])
        self.assertIsNone(missing["paid"])
        interest = sum(
            money(i["interest"]) or 0 for y in record["years"] for i in y["installments"]
        ) + sum(money(c["interest"]) or 0 for c in record["other_charges"])
        fees = sum(money(i["fees"]) or 0 for y in record["years"] for i in y["installments"]) + sum(
            money(c["fees"]) or 0 for c in record["other_charges"]
        )
        self.assertEqual(interest, Decimal("320759.14"))
        self.assertEqual(fees, Decimal("25434.47"))
        self.assertEqual(record["payments"], [])
        self.assertEqual(record["source_specific"]["unresolved_charges"], 1)
        self.assertEqual(record["source_specific"]["settled_since_snapshot"], 0)
        self.assertGreaterEqual(record["source_specific"]["portal_only_charges"], 1)
        self.assertTrue(any("payoff to the closing date" in note for note in record["notes"]))

    async def test_upcoming_quarters_with_an_early_payment_discount(self) -> None:
        _, record = await read(
            connector(
                portal=FakePortal(
                    account("balance_upcoming_discount.html", "payhist_quarterly.html")
                )
            ),
            BRONX,
            "2999920034",
        )

        self.assertEqual(record["status"], "due")
        self.assertEqual(money(record["total_balance"]), Decimal("1337.27"))
        self.assertEqual(money(record["past_due_balance"]), Decimal("0"))
        installments = record["years"][0]["installments"]
        paid_period = next(i for i in installments if i["due_on"] == "2026-10-01")
        self.assertEqual(money(paid_period["balance"]), Decimal("0.00"))
        discounts = [money(i["discount"]) for i in installments if money(i["discount"])]
        self.assertEqual(sum(discounts), Decimal("2.27"))
        self.assertEqual(record["last_payment_on"], "2026-10-08")

    async def test_paid_in_full_is_paid_and_owes_zero(self) -> None:
        _, record = await read(
            connector(
                portal=FakePortal(account("balance_paid_in_full.html", "payhist_semiannual.html"))
            ),
            QUEENS,
            "4999930056",
        )

        self.assertEqual(record["status"], "paid")
        self.assertEqual(money(record["total_balance"]), Decimal("0"))
        self.assertEqual(money(record["past_due_balance"]), Decimal("0"))
        self.assertEqual(money(record["upcoming_balance"]), Decimal("0"))
        # The snapshot still had the January half open; it was paid in November.
        self.assertEqual(record["source_specific"]["settled_since_snapshot"], 1)
        self.assertEqual(record["last_payment_on"], "2026-11-17")
        newest = record["payments"][0]
        self.assertEqual((newest["paid_on"], newest["credited_on"]), ("2026-11-17", "2027-01-01"))

    async def test_an_agency_charge_alone_past_due(self) -> None:
        _, record = await read(
            connector(portal=FakePortal(account("balance_charge_only.html", "payhist_none.html"))),
            STATEN_ISLAND,
            "5999940078",
        )

        self.assertEqual(record["status"], "past_due")
        self.assertEqual(money(record["total_balance"]), Decimal("12688.32"))
        [charge] = record["other_charges"]
        self.assertTrue(charge["label"].startswith("SWALK"))
        self.assertGreater(money(charge["interest"]), 0)
        self.assertEqual(record["years"], [])

    async def test_a_condominium_unit_by_its_own_lot(self) -> None:
        _, record = await read(
            connector(portal=FakePortal(account("balance_condo_unit.html", "payhist_none.html"))),
            MANHATTAN,
            "1999951001",
        )

        self.assertEqual(record["status"], "due")
        self.assertEqual(money(record["total_balance"]), Decimal("5006.19"))
        self.assertNotIn("building_level", record["source_specific"])

    async def test_a_condominium_billing_lot_is_marked_as_the_buildings(self) -> None:
        _, record = await read(
            connector(
                portal=FakePortal(account("balance_condo_billing_lot.html", "payhist_none.html"))
            ),
            MANHATTAN,
            "1999957501",
        )

        self.assertTrue(record["source_specific"]["building_level"])
        self.assertTrue(any("billing lot" in note for note in record["notes"]))


class NeverZeroWhenUnsureTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_snapshot_alone_never_reads_as_paid(self) -> None:
        settled = [dict(row, sum_bal="0.00") for row in CHARGES["4999930056"]]
        portal = FakePortal(error=PortalError("should not be called"))
        c = connector(
            portal=portal, enabled=False, open_data=FakeOpenData(charges={"4999930056": settled})
        )

        result, record = await read(c, QUEENS, "4999930056")

        self.assertEqual(portal.lookups, 0)
        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["total_balance"])
        self.assertIsNone(record["past_due_balance"])
        self.assertEqual(record["source"]["data_as_of"], "2026-11-15")
        self.assertEqual(record["source"]["refreshed"], "quarterly")
        self.assertTrue(any("quarterly snapshot" in note for note in record["notes"]))
        self.assertTrue(any("switched off" in note for note in record["notes"]))

    async def test_the_snapshot_alone_still_shows_what_it_had_owed(self) -> None:
        _, record = await read(connector(enabled=False), QUEENS, "4999930056")

        self.assertEqual(record["status"], "due")
        self.assertEqual(money(record["total_balance"]), Decimal("2814.50"))

    async def test_a_portal_page_with_no_charges_and_no_paid_in_full_is_unknown(self) -> None:
        empty = PortalAccount(
            found=True,
            data_current_as_of=DATA_CURRENT,
            balance=parse_balance((PORTAL / "payhist_none.html").read_text()),
        )
        settled = [dict(row, sum_bal="0.00") for row in CHARGES["4999930056"]]

        _, record = await read(
            connector(
                portal=FakePortal(empty), open_data=FakeOpenData(charges={"4999930056": settled})
            ),
            QUEENS,
            "4999930056",
        )

        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["total_balance"])

    async def test_a_buildings_bill_never_reads_as_paid(self) -> None:
        paid = account("balance_paid_in_full.html")
        paid.balance.block, paid.balance.lot, paid.balance.borough_name = 99995, 7501, "MANHATTAN"

        _, record = await read(connector(portal=FakePortal(paid)), MANHATTAN, "1999957501")

        self.assertEqual(record["status"], "unknown")
        self.assertIsNone(record["total_balance"])


class FailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_lot_the_portal_does_not_have_is_not_found(self) -> None:
        result, record = await read(
            connector(
                portal=FakePortal(PortalAccount(found=False, data_current_as_of=DATA_CURRENT))
            ),
            STATEN_ISLAND,
            "5999940078",
        )

        self.assertIs(result.status, SourceResultStatus.NO_RESULTS)
        self.assertEqual(record["status"], "parcel_not_found")

    async def test_a_lot_only_the_snapshot_has_is_not_called_not_found(self) -> None:
        result, record = await read(
            connector(portal=FakePortal(PortalAccount(found=False))), BROOKLYN, "3999910012"
        )

        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertEqual(record["source_specific"]["balance_basis"], "quarterly_snapshot")
        self.assertTrue(any("no record of this lot" in w for w in result.warnings))

    async def test_a_lot_no_city_record_has_is_not_read(self) -> None:
        portal = FakePortal(account("balance_paid_in_full.html"))

        result, record = await read(connector(portal=portal), BROOKLYN, "3999990001")

        self.assertIs(result.status, SourceResultStatus.NO_RESULTS)
        self.assertEqual(portal.lookups, 0)
        self.assertEqual(record["outcome"], "lot_not_current")
        self.assertEqual(record["given_bbl"], "3999990001")

    async def test_a_blocked_portal_falls_back_to_the_snapshot_and_says_so(self) -> None:
        result, record = await read(
            connector(portal=FakePortal(error=PortalBlocked("challenge"))), QUEENS, "4999930056"
        )

        self.assertIs(result.status, SourceResultStatus.PARTIAL)
        self.assertTrue(any("refused" in warning for warning in result.warnings))
        self.assertEqual(record["source"]["refreshed"], "quarterly")
        self.assertNotEqual(record["status"], "paid")

    async def test_no_source_answering_is_failed(self) -> None:
        portal = FakePortal(error=PortalError("down"))
        result, record = await read(
            connector(portal=portal, open_data=FakeOpenData(fail=True)), QUEENS, "4999930056"
        )

        self.assertIs(result.status, SourceResultStatus.FAILED)
        self.assertEqual(record["outcome"], "unavailable")
        self.assertEqual(portal.lookups, 0)

    async def test_a_parcel_that_isnt_a_bbl_needs_configuration(self) -> None:
        result, _ = await read(connector(), MANHATTAN, "350 5th Avenue")

        self.assertIs(result.status, SourceResultStatus.REQUIRES_CONFIGURATION)

    async def test_a_bbl_in_another_borough_than_the_county_is_refused(self) -> None:
        result, _ = await read(connector(), BROOKLYN, "1-00835-0041")

        self.assertIs(result.status, SourceResultStatus.REQUIRES_CONFIGURATION)
        self.assertIn("Manhattan", result.warnings[0])


class AddressTests(unittest.IsolatedAsyncioTestCase):
    CONDO = {"400 FICTION PLAZA": [feature("400", "FICTION PLAZA", "Manhattan", "1999957501")]}

    async def test_a_condominium_unit_is_read_from_its_own_lot(self) -> None:
        portal = FakePortal(account("balance_condo_unit.html", "payhist_none.html"))
        c = connector(portal=portal, geo=FakeGeoSearch(self.CONDO))

        result = await c.find_tax_status_by_address(
            Jurisdiction(state="NY", county="New York City"), address="400 Fiction Plaza, Apt 1A"
        )

        record = result.records[0]
        self.assertEqual(record["parcel_id"], "1999951001")
        self.assertEqual(record["jurisdiction"]["county"], "New York County")
        resolution = record["source_specific"]["address_resolution"]
        self.assertEqual(resolution["outcome"], "resolved")
        self.assertEqual(resolution["condo_billing_bbl"], "1999957501")
        self.assertEqual(result.metadata["address_resolution"], "resolved")

    async def test_a_condominium_without_a_unit_reads_nothing(self) -> None:
        portal = FakePortal(account("balance_condo_billing_lot.html"))
        c = connector(portal=portal, geo=FakeGeoSearch(self.CONDO))

        result = await c.find_tax_status_by_address(MANHATTAN, address="400 Fiction Plaza")

        self.assertIs(result.status, SourceResultStatus.NO_RESULTS)
        self.assertEqual(portal.lookups, 0)
        record = result.records[0]
        self.assertEqual(record["schema_name"], "title_mcp.nyc_parcel_resolution")
        self.assertEqual(record["outcome"], "needs_unit")

    async def test_an_address_that_fits_no_lot_exactly_reads_nothing(self) -> None:
        geo = FakeGeoSearch(
            {"102 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        portal = FakePortal(account("balance_overdue.html"))

        result = await connector(portal=portal, geo=geo).find_tax_status_by_address(
            BROOKLYN, address="102 Sample Street"
        )

        self.assertIs(result.status, SourceResultStatus.NO_RESULTS)
        self.assertEqual(result.records[0]["outcome"], "not_found")
        self.assertEqual(portal.lookups, 0)

    async def test_geosearch_down_is_failed(self) -> None:
        result = await connector(geo=FakeGeoSearch(fail=True)).find_tax_status_by_address(
            BROOKLYN, address="100 Sample Street"
        )

        self.assertIs(result.status, SourceResultStatus.FAILED)

    async def test_a_source_query_takes_an_address(self) -> None:
        geo = FakeGeoSearch(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")), geo=geo
        )

        result = await c.query(
            SourceQuery(
                jurisdiction=BROOKLYN,
                kind=SourceKind.TAX_AUTHORITY,
                criteria={"address": "100 Sample St"},
            )
        )

        self.assertEqual(result.records[0]["parcel_id"], "3999910012")

    async def test_nothing_about_the_property_is_logged(self) -> None:
        geo = FakeGeoSearch(self.CONDO)
        c = connector(
            portal=FakePortal(account("balance_condo_unit.html", "payhist_none.html")), geo=geo
        )

        with self.assertLogs("titlemcp_us_ny_tax", level="DEBUG") as logs:
            await c.find_tax_status_by_address(MANHATTAN, address="400 Fiction Plaza, Apt 1A")
            await c.find_tax_status_by_address(MANHATTAN, address="400 Fiction Plaza")

        logged = " ".join(
            f"{record.getMessage()} {vars(record)}" for record in logs.records
        ).upper()
        for secret in ("FICTION", "400 ", "1999951001", "1999957501", "99995", "1A"):
            self.assertNotIn(secret, logged)


class OrderLotTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_orders_lot_is_read_and_checked_against_the_address(self) -> None:
        # The lot has no PLUTO address here, so GeoSearch is asked; it finds no lot at the
        # address, which leaves the order's current lot in use.
        geo = FakeGeoSearch()
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")), geo=geo
        )

        result = await c.find_tax_status(
            BROOKLYN, PropertyTaxQuery(parcel_id="3999910012"), address="100 Sample St"
        )

        self.assertEqual(result.records[0]["parcel_id"], "3999910012")
        self.assertEqual(result.metadata["lot_source"], "order")
        self.assertEqual(geo.queries, ["100 SAMPLE ST, Brooklyn"])

    async def test_a_retired_lot_is_replaced_only_with_a_warning(self) -> None:
        geo = FakeGeoSearch(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        data = FakeOpenData(
            charges=CHARGES,
            pluto=pluto_rows(),
            history={"3999910013": [{"code": "CHG", "taxyear": "2026"}]},
        )
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")),
            geo=geo,
            open_data=data,
        )

        result = await c.find_tax_status(
            BROOKLYN, PropertyTaxQuery(parcel_id="3999910013"), address="100 Sample Street"
        )

        record = result.records[0]
        self.assertEqual(record["parcel_id"], "3999910012")
        self.assertEqual(result.metadata["lot_source"], "address")
        self.assertIn("block 99991 lot 13, isn't current", result.warnings[0])
        resolution = record["source_specific"]["address_resolution"]
        self.assertEqual(resolution["given_bbl"], "3999910013")

    async def test_a_conflicting_address_reads_nothing(self) -> None:
        geo = FakeGeoSearch(
            {"700 ELSEWHERE STREET": [feature("700", "ELSEWHERE STREET", "Brooklyn", "3999910012")]}
        )
        portal = FakePortal(account("balance_paid_in_full.html"))

        result = await connector(portal=portal, geo=geo).find_tax_status(
            BROOKLYN, PropertyTaxQuery(parcel_id="3999970001"), address="700 Elsewhere St"
        )

        self.assertIs(result.status, SourceResultStatus.NO_RESULTS)
        self.assertEqual(result.records[0]["outcome"], "ambiguous")
        self.assertEqual(portal.lookups, 0)


class RoutingAndContractTests(unittest.IsolatedAsyncioTestCase):
    def test_the_five_boroughs_are_covered_however_named(self) -> None:
        c = connector()
        self.assertIsInstance(c, PropertyTaxSource)
        for county in (
            "New York County",
            "New York",
            "Manhattan",
            "Kings",
            "Kings County",
            "Brooklyn",
            "Queens",
            "Bronx County",
            "Richmond County",
            "Staten Island",
        ):
            with self.subTest(county=county):
                self.assertTrue(
                    c.supports(Jurisdiction(state="NY", county=county), SourceKind.TAX_AUTHORITY)
                )
        self.assertFalse(c.supports(Jurisdiction(state="NY", county="Westchester County")))
        self.assertFalse(c.supports(Jurisdiction(state="NJ", county="Kings County")))
        self.assertFalse(c.supports(BROOKLYN, SourceKind.COUNTY_RECORDER))

    def test_the_portal_is_on_unless_switched_off(self) -> None:
        self.assertTrue(TitleMCPSettings(_env_file=None).nyc_dof_portal_enabled)
        with patch.dict("os.environ", {"TITLE_MCP_NYC_DOF_PORTAL_ENABLED": "false"}):
            self.assertFalse(TitleMCPSettings(_env_file=None).nyc_dof_portal_enabled)
        self.assertFalse(connector(enabled=False).portal_enabled)

    def test_manifest_matches_package_readiness_file(self) -> None:
        manifest = capability_manifest()
        with (PACKAGE_ROOT / "titlemcp-capability.toml").open("rb") as readiness_file:
            readiness = tomllib.load(readiness_file)

        self.assertEqual(manifest.capability_id, readiness["capability"]["capability_id"])
        self.assertEqual(manifest.package_name, readiness["capability"]["package_name"])
        self.assertEqual(manifest.version, readiness["capability"]["version"])
        self.assertIn(WorkflowKind.TAX_CERTIFICATE, manifest.workflow_kinds)
        self.assertTrue(readiness["workflows"]["tax_certificate"]["human_review_required"])
        self.assertFalse(readiness["release"]["publish"])

    async def test_the_plan_finds_the_lot_then_reads_it_then_gets_the_payoff(self) -> None:
        adapter = NewYorkCityTaxCertificateAdapter()
        self.assertTrue(adapter.supports(BROOKLYN))
        self.assertFalse(adapter.supports(Jurisdiction(state="NY", county="Nassau County")))

        plan = await adapter.plan(
            WorkflowRequest(
                kind=WorkflowKind.TAX_CERTIFICATE,
                order=OrderRef(file_number="SAMPLE-1"),
                jurisdiction=BROOKLYN,
            )
        )

        self.assertTrue(plan.required_review)
        self.assertEqual(plan.steps[0].metadata["tool"], "nyc_property_tax_search")


class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, *, name, title, annotations):
        def register(function):
            self.tools[name] = (function, annotations)
            return function

        return register


class _FakeSources:
    def __init__(self, connector) -> None:
        self._connector = connector

    def get(self, source_id):
        return self._connector


class _FakePlatform:
    def __init__(self, connector) -> None:
        self.sources = _FakeSources(connector)

    async def initialize(self) -> None:
        return None


class ToolsetTests(unittest.IsolatedAsyncioTestCase):
    def tool(self, c):
        mcp = _FakeMcp()
        NewYorkCityTaxToolset().register(mcp, _FakePlatform(c))
        function, annotations = mcp.tools[TOOL_NAME]
        self.assertTrue(annotations.read_only_hint)
        self.assertTrue(annotations.open_world_hint)
        return function

    async def test_the_tool_reads_by_address_with_the_borough(self) -> None:
        geo = FakeGeoSearch(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")), geo=geo
        )

        answer = await self.tool(c)(address="100 Sample St", borough="Brooklyn")

        self.assertEqual(answer["records"][0]["parcel_id"], "3999910012")
        self.assertEqual(geo.queries, ["100 SAMPLE ST, Brooklyn"])

    async def test_the_tool_reads_by_bbl(self) -> None:
        c = connector(portal=FakePortal(account("esb_balance.html", "esb_payhist.html")))

        answer = await self.tool(c)(bbl="Manhattan block 835 lot 41")

        self.assertEqual(answer["records"][0]["status"], "due")

    async def test_the_tool_takes_the_orders_block_and_lot(self) -> None:
        geo = FakeGeoSearch()
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")), geo=geo
        )

        answer = await self.tool(c)(
            borough="Kings", block="99991", lot="12", address="100 Sample St"
        )

        self.assertEqual(answer["records"][0]["parcel_id"], "3999910012")
        self.assertEqual(answer["metadata"]["lot_source"], "order")

    async def test_the_tool_falls_back_to_the_address_without_a_lot(self) -> None:
        geo = FakeGeoSearch(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )
        c = connector(
            portal=FakePortal(account("balance_overdue.html", "payhist_none.html")), geo=geo
        )

        answer = await self.tool(c)(borough="Brooklyn", block="", lot="", address="100 Sample St")

        self.assertEqual(answer["metadata"]["lot_source"], "address")

    async def test_the_tool_refuses_half_a_lot(self) -> None:
        function = self.tool(connector())

        for kwargs in (
            {"borough": "Kings", "block": "99991"},
            {"block": "99991", "lot": "12"},
            {"borough": "Kings", "block": "99991", "lot": "12", "bbl": "3999910012"},
        ):
            with self.subTest(**kwargs):
                self.assertEqual((await function(**kwargs))["status"], "requires_configuration")

    async def test_the_tool_needs_an_address_or_bbl_and_a_real_borough(self) -> None:
        function = self.tool(connector())

        self.assertEqual((await function())["status"], "requires_configuration")
        self.assertEqual(
            (await function(address="1 X St", borough="Hoboken"))["status"],
            "requires_configuration",
        )


if __name__ == "__main__":
    unittest.main()
