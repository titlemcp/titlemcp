"""Property tax for New York City's five boroughs, from NYC Finance.

Two sources, used together:

- **NYC Open Data**, the Property Charges Balance snapshot: free to use, no key,
  refreshed quarterly. Always read.
- **The Property Tax Public Access portal**: today's open charges with interest,
  and the payment history. Read only when ``TITLE_MCP_NYC_DOF_PORTAL_ENABLED``
  is set, which it isn't by default: using the portal this way needs the City's
  permission.

A lot the order gives is used first, once the resolver has checked it is current
and, with an address, that the address agrees; GeoSearch finds the lot only
when the order gives none or its lot isn't current.

With the portal off, answers come from the snapshot alone. They carry its date,
and a lot showing nothing owed is ``unknown``, never ``paid``: a bill issued
since the snapshot wouldn't be in it.

Nothing about the property is logged: log lines carry the source, which sources
answered and the outcome, never the address or the lot.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

from title_mcp.adapters.base import JurisdictionScope
from title_mcp.domain.models import Jurisdiction
from title_mcp.domain.tax import PropertyTaxQuery
from title_mcp.settings import TitleMCPSettings, get_settings
from title_mcp.sources import (
    SourceDescriptor,
    SourceKind,
    SourceQuery,
    SourceResult,
    SourceResultStatus,
    tax_source_result,
)
from titlemcp_us_ny_tax.bbl import BOROUGH_COUNTIES, Bbl, Borough, borough_from_name, parse_bbl
from titlemcp_us_ny_tax.clients import (
    CHARGES_DATASET_URL,
    GeoSearchClient,
    OpenDataClient,
    OpenDataError,
)
from titlemcp_us_ny_tax.mapping import tax_parcel
from titlemcp_us_ny_tax.portal import (
    HOME_URL,
    PortalAccount,
    PortalBlocked,
    PortalClient,
    PortalError,
)
from titlemcp_us_ny_tax.resolver import (
    AddressResolver,
    LotSource,
    ParcelResolution,
    ResolutionOutcome,
)

LOGGER = logging.getLogger("titlemcp_us_ny_tax")
SOURCE_ID = "us-ny-nyc-dof-tax"
#: Outcomes whose lot is read. A building-level lot is read and marked as such.
_READ_OUTCOMES = (ResolutionOutcome.RESOLVED, ResolutionOutcome.BUILDING_LEVEL)


def nyc_borough(jurisdiction: Jurisdiction) -> Borough | None:
    """The borough a New York jurisdiction names, by county or borough name."""
    if (jurisdiction.state or "").upper() != "NY":
        return None
    county = (jurisdiction.county or "").strip()
    borough = borough_from_name(county)
    if borough is None and county.upper().endswith(" COUNTY"):
        borough = borough_from_name(county[: -len(" COUNTY")])
    return borough


class NewYorkCityTaxConnector:
    """Reads a New York City tax lot's property tax from NYC Finance."""

    source_id = SOURCE_ID
    descriptor = SourceDescriptor(
        source_id=SOURCE_ID,
        name="New York City Department of Finance, property charges",
        kind=SourceKind.TAX_AUTHORITY,
        jurisdiction_scope=JurisdictionScope(country="US", state="NY"),
        priority=230,
        owner="New York City Department of Finance",
        base_url=CHARGES_DATASET_URL,
        requires_auth=False,
        metadata={
            "counties": sorted(BOROUGH_COUNTIES.values()),
            "open_data": CHARGES_DATASET_URL,
            "portal": HOME_URL,
            "portal_needs": "TITLE_MCP_NYC_DOF_PORTAL_ENABLED and the City's permission",
        },
    )

    def __init__(
        self,
        *,
        settings: TitleMCPSettings | None = None,
        open_data: OpenDataClient | None = None,
        geosearch: GeoSearchClient | None = None,
        portal: PortalClient | None = None,
        today: Any = None,
    ) -> None:
        self._settings = settings or get_settings()
        timeout = self._settings.nyc_open_data_timeout_seconds
        self._open_data = open_data or OpenDataClient(timeout_seconds=timeout)
        self._geosearch = geosearch or GeoSearchClient(timeout_seconds=timeout)
        self._portal = portal
        self._today = today or date.today

    @property
    def portal_enabled(self) -> bool:
        return bool(self._settings.nyc_dof_portal_enabled)

    def supports(self, jurisdiction: Jurisdiction, kind: object | None = None) -> bool:
        kind_matches = kind is None or kind == self.descriptor.kind
        return kind_matches and nyc_borough(jurisdiction) is not None

    async def query(self, query: SourceQuery) -> SourceResult:
        criteria = query.criteria or {}
        address = str(criteria.get("address") or "").strip()
        parcel_id = str(criteria.get("parcel_id") or criteria.get("bbl") or "").strip()
        unit = criteria.get("unit")
        if address and not parcel_id:
            return await self.find_tax_status_by_address(
                query.jurisdiction, address=address, unit=unit
            )
        if not parcel_id:
            return _needs("A BBL (parcel_id) or an address is required.")
        return await self.find_tax_status(
            query.jurisdiction,
            PropertyTaxQuery(parcel_id=parcel_id),
            address=address or None,
            unit=unit,
        )

    async def find_tax_status(
        self,
        jurisdiction: Jurisdiction,
        query: PropertyTaxQuery,
        *,
        address: str | None = None,
        unit: str | None = None,
    ) -> SourceResult:
        """Read a lot given by its BBL, such as the order's, once it is checked.

        With the order's address, the address is compared with the lot, and is used
        to find the current lot when the one given has been retired."""
        bbl = parse_bbl(query.parcel_id)
        if bbl is None:
            return _needs(
                "The parcel isn't a BBL NYC Finance can read. Give the borough, block and lot, "
                "such as 1-00835-0041 or Manhattan block 835 lot 41, or search by address."
            )
        borough = nyc_borough(jurisdiction)
        if borough is not None and borough is not bbl.borough:
            return _needs(
                f"The BBL is in {bbl.borough.label}, but the county asked about is "
                f"{borough.county}. Check the borough."
            )
        resolution = await asyncio.to_thread(
            self._resolver().resolve_lot, bbl, address=address, unit=unit
        )
        return await self._read_resolution(jurisdiction, resolution)

    async def find_tax_status_by_address(
        self,
        jurisdiction: Jurisdiction,
        *,
        address: str,
        unit: str | None = None,
    ) -> SourceResult:
        borough = nyc_borough(jurisdiction)
        resolution = await asyncio.to_thread(
            self._resolver().resolve, address, borough=borough, unit=unit
        )
        return await self._read_resolution(jurisdiction, resolution)

    def _resolver(self) -> AddressResolver:
        return AddressResolver(
            geosearch=self._geosearch, open_data=self._open_data, today=self._today
        )

    async def _read_resolution(
        self, jurisdiction: Jurisdiction, resolution: ParcelResolution
    ) -> SourceResult:
        lot = resolution.lot
        if resolution.outcome not in _READ_OUTCOMES or lot is None:
            _log("lot_not_resolved", outcome=resolution.outcome.value)
            return SourceResult(
                source_id=self.source_id,
                status=(
                    SourceResultStatus.FAILED
                    if resolution.outcome is ResolutionOutcome.UNAVAILABLE
                    else SourceResultStatus.NO_RESULTS
                ),
                records=[resolution.model_dump(mode="json")],
                warnings=list(resolution.notes),
                requires_human_review=True,
                metadata=_resolution_metadata(resolution),
            )
        notes = list(resolution.notes)
        result = await self._read(
            jurisdiction.model_copy(update={"county": lot.borough.county}),
            PropertyTaxQuery(parcel_id=lot.id),
            lot,
            notes,
            building_level=resolution.outcome is ResolutionOutcome.BUILDING_LEVEL,
            resolution=resolution,
        )
        result.metadata.update(_resolution_metadata(resolution))
        if resolution.given_bbl and resolution.given_bbl != lot.id:
            given = parse_bbl(resolution.given_bbl)
            if resolution.lot_source is LotSource.ADDRESS and given is not None:
                result.warnings.insert(
                    0,
                    f"The lot given, {given.display}, isn't current; {lot.display}, found at "
                    "the address, was read instead. Check it is the same property.",
                )
        return result

    async def _read(
        self,
        jurisdiction: Jurisdiction,
        query: PropertyTaxQuery,
        bbl: Bbl,
        notes: list[str],
        *,
        building_level: bool,
        resolution: ParcelResolution | None = None,
    ) -> SourceResult:
        warnings: list[str] = []
        snapshot_rows: list[dict[str, Any]] | None = None
        snapshot_date: date | None = None
        try:
            snapshot_date = await asyncio.to_thread(self._open_data.latest_extract)
            if snapshot_date is not None:
                snapshot_rows = await asyncio.to_thread(self._open_data.charges, bbl, snapshot_date)
        except OpenDataError as exc:
            warnings.append(f"NYC Open Data's Property Charges Balance couldn't be read: {exc}")
            snapshot_rows = None

        portal: PortalAccount | None = None
        if self.portal_enabled:
            try:
                portal = await asyncio.to_thread(self._portal_client().account, bbl)
            except PortalBlocked as exc:
                warnings.append(
                    f"NYC Finance's portal refused the lookup and wasn't retried: {exc}"
                )
            except PortalError as exc:
                warnings.append(f"NYC Finance's portal couldn't be read: {exc}")
        else:
            notes.append(
                "NYC Finance's portal isn't enabled for this server, so today's balances, "
                "interest and payments aren't read."
            )

        sources = [
            name
            for name, used in (
                ("open_data", snapshot_rows is not None),
                ("portal", portal is not None),
            )
            if used
        ]
        if snapshot_rows is None and portal is None:
            _log("unavailable", sources=sources)
            return SourceResult(
                source_id=self.source_id,
                status=SourceResultStatus.FAILED,
                warnings=warnings or ["No NYC Finance source answered."],
                requires_human_review=True,
            )
        if portal is not None and not portal.found:
            _log("parcel_not_found", sources=sources)
            result = tax_source_result(
                descriptor=self.descriptor,
                jurisdiction=jurisdiction,
                query=query,
                parcel=None,
                source_url=HOME_URL,
                today=self._today(),
            )
            result.warnings.extend(warnings)
            return result

        parcel = tax_parcel(
            bbl,
            snapshot_rows=snapshot_rows,
            snapshot_date=snapshot_date,
            portal=portal,
            notes=notes,
        )
        if building_level:
            parcel = parcel.model_copy(
                update={
                    "confirms_nothing_owed": False,
                    "raw": {**parcel.raw, "building_level": True},
                }
            )
        if resolution is not None:
            parcel = parcel.model_copy(
                update={
                    "raw": {**parcel.raw, "address_resolution": resolution.model_dump(mode="json")}
                }
            )
        result = tax_source_result(
            descriptor=self.descriptor,
            jurisdiction=jurisdiction,
            query=query,
            parcel=parcel,
            refreshed="live portal" if portal is not None else "quarterly",
            source_url=HOME_URL if portal is not None else CHARGES_DATASET_URL,
            today=self._today(),
        )
        if warnings:
            result.warnings.extend(warnings)
            if result.status is SourceResultStatus.SUCCEEDED:
                result.status = SourceResultStatus.PARTIAL
        _log(
            "read",
            sources=sources,
            status=(result.records[0].get("status") if result.records else None),
        )
        return result

    def _portal_client(self) -> PortalClient:
        if self._portal is None:
            self._portal = PortalClient(
                timeout_seconds=self._settings.nyc_dof_portal_timeout_seconds,
                min_interval_seconds=self._settings.nyc_dof_portal_min_interval_seconds,
            )
        return self._portal


def _resolution_metadata(resolution: ParcelResolution) -> dict[str, Any]:
    return {
        "address_resolution": resolution.outcome.value,
        "lot_source": resolution.lot_source.value if resolution.lot_source else None,
    }


def _needs(message: str) -> SourceResult:
    return SourceResult(
        source_id=SOURCE_ID,
        status=SourceResultStatus.REQUIRES_CONFIGURATION,
        warnings=[message],
    )


def _log(event: str, **fields: Any) -> None:
    # Only the event and what answered: never the address, unit or lot.
    LOGGER.info("nyc tax lookup %s", event, extra={"source_id": SOURCE_ID, **fields})
