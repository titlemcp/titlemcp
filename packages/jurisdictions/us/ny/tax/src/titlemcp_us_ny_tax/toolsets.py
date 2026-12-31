from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from title_mcp.domain.models import Jurisdiction
from title_mcp.domain.tax import PropertyTaxQuery
from title_mcp.platform import TitleMCPPlatform
from title_mcp.sources import SourceResult, SourceResultStatus
from titlemcp_us_ny_tax.bbl import borough_from_name, parse_order_lot
from titlemcp_us_ny_tax.connector import SOURCE_ID, NewYorkCityTaxConnector

TOOL_NAME = "nyc_property_tax_search"
TOOL_TITLE = "NYC Property Tax Search"


class NewYorkCityTaxToolset:
    """Registers ``nyc_property_tax_search``: NYC property tax from an address or a BBL."""

    toolset_id = "us-ny-tax"

    def register(self, mcp: MCPServer, platform: TitleMCPPlatform) -> None:
        async def nyc_property_tax_search(
            address: str | None = None,
            borough: str | None = None,
            unit: str | None = None,
            bbl: str | None = None,
            block: str | None = None,
            lot: str | None = None,
            requested_by: str = "mcp",
        ) -> dict[str, Any]:
            """
            Read a New York City property's tax from NYC Finance, by its lot or street address.

            When the order has the tax lot, give it: the borough with the block
            and lot as the order writes them (a lot followed by its former lots,
            such as "12 (FKA Old Lots 7, 8)", is fine), or the BBL. Give the
            order's address and unit as well. The lot is used once it is checked
            to be current and to agree with the address; the address is only
            searched when the order has no lot, or its lot has been retired.
            With no lot, give the address as written on the order (a parcel
            label, a second "a/k/a" address and the city and ZIP are fine), the
            borough when the address doesn't say it, and the unit for a
            condominium. Returns a title_mcp.property_tax_status
            record under records[0]: each fiscal year's installments with due
            dates, interest, fees and discounts, the other agencies' charges
            billed with the tax, payments, total_balance, past_due_balance and
            upcoming_balance, and source.data_as_of. Its status is paid, due,
            past_due, unknown or parcel_not_found; nothing owed is only "paid"
            when NYC Finance's portal says so. A status of partial means the
            answer is incomplete: read the warnings. metadata.freshness says
            whether the balances are live (live_portal) or from an older
            quarterly_snapshot, and each source's date; never call snapshot
            balances current. An empty total_balance means the total isn't
            known, not that nothing is owed. When the address doesn't name one
            lot, records[0] is instead a title_mcp.nyc_parcel_resolution record
            saying why (ambiguous, not_found, needs_unit, unit_not_found,
            lot_not_current) and listing any candidate lots; no other property
            is used in its place. metadata.lot_source says whether the lot read
            was the order's or the address's.
            Water and sewer are not included.
            """
            await platform.initialize()
            connector = platform.sources.get(SOURCE_ID)
            if not isinstance(connector, NewYorkCityTaxConnector):
                connector = NewYorkCityTaxConnector()
            named = borough_from_name(borough) if borough else None
            if borough and named is None:
                return _needs(f"{borough!r} isn't one of New York City's five boroughs.")
            jurisdiction = Jurisdiction(
                state="NY", county=named.county if named else "New York City"
            )
            block, lot = (block or "").strip(), (lot or "").strip()
            if block or lot:
                lot_number = parse_order_lot(lot)
                if not block.isdigit() or lot_number is None:
                    return _needs(
                        "Give the block and one lot as numbers. A lot followed by the lots it "
                        "was made from, such as 12 (FKA Old Lots 7, 8), is read; two lots, or a "
                        "lot it is now known as, are not: look each lot up on its own."
                    )
                if named is None:
                    return _needs("Give the borough with the block and lot.")
                if bbl:
                    return _needs("Give the BBL, or the borough, block and lot, not both.")
                bbl = f"{int(named)}{int(block):05d}{lot_number:04d}"
            if bbl:
                result = await connector.find_tax_status(
                    jurisdiction,
                    PropertyTaxQuery(parcel_id=bbl),
                    address=address or None,
                    unit=unit,
                )
                return result.model_dump(mode="json")
            if not address:
                return _needs("Give the property's street address or its BBL.")
            result = await connector.find_tax_status_by_address(
                jurisdiction, address=address, unit=unit
            )
            return result.model_dump(mode="json")

        mcp.tool(
            name=TOOL_NAME,
            title=TOOL_TITLE,
            annotations=ToolAnnotations(
                title=TOOL_TITLE,
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=True,
            ),
        )(nyc_property_tax_search)


def _needs(message: str) -> dict[str, Any]:
    return SourceResult(
        source_id=SOURCE_ID,
        status=SourceResultStatus.REQUIRES_CONFIGURATION,
        warnings=[message],
    ).model_dump(mode="json")
