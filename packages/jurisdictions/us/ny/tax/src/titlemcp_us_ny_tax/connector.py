"""Property tax for New York City's five boroughs, from NYC Finance.

Two sources, used together:

- **The Property Tax Public Access portal**: today's open charges with interest,
  and the payment history. The source for what is owed now.
- **NYC Open Data**, the Property Charges Balance snapshot: free to use, no key,
  refreshed quarterly. It adds what was billed and collected, is compared with
  the portal, and stands in when the portal can't be read.

``TITLE_MCP_NYC_DOF_PORTAL_ENABLED=false`` stops every request to the portal.

A lot the order gives is used first, once the resolver has checked it is current
and, with an address, that the address agrees; GeoSearch finds the lot only
when the order gives none or its lot isn't current.

An answer from the snapshot alone is ``partial``, says it isn't live and carries
the snapshot's date. A lot showing nothing owed there is ``unknown``, never
``paid``: a bill issued since wouldn't be in it.

Every connector in the server shares one portal client, so the portal is asked
for one lot at a time however many there are. Alerts and counts are in
``reporting``.

Nothing about the property is logged: log lines carry the source, which sources
answered and the outcome, never the address or the lot.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from title_mcp.adapters.base import JurisdictionScope
from title_mcp.domain.models import Jurisdiction
from title_mcp.domain.tax import PropertyTaxQuery, TaxParcel
from title_mcp.observability import SourceMonitor, get_source_monitor, trace_span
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
from titlemcp_us_ny_tax.gate import SourceGate
from titlemcp_us_ny_tax.mapping import LIVE, SNAPSHOT, tax_parcel
from titlemcp_us_ny_tax.portal import (
    HOME_URL,
    PortalAccount,
    PortalBlocked,
    PortalClient,
    PortalError,
)
from titlemcp_us_ny_tax.reporting import LookupReporter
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

_shared_portal: PortalClient | None = None
_shared_portal_lock = threading.Lock()


@dataclass
class _Sources:
    """What each source gave for one lot, and why when one gave nothing."""

    snapshot_rows: list[dict[str, Any]] | None = None
    snapshot_date: date | None = None
    portal: PortalAccount | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        answered = {
            "open_data": self.snapshot_rows is not None,
            "portal": self.portal is not None,
        }
        return [name for name, used in answered.items() if used]


def shared_portal(settings: TitleMCPSettings) -> PortalClient:
    """The server's one portal client, made from the settings the first caller has."""
    global _shared_portal
    with _shared_portal_lock:
        if _shared_portal is None:
            _shared_portal = PortalClient(
                timeout_seconds=settings.nyc_dof_portal_timeout_seconds,
                block_seconds=settings.nyc_dof_portal_block_cooldown_seconds,
                reuse_seconds=settings.nyc_dof_portal_reuse_seconds,
                gate=SourceGate(
                    min_interval_seconds=settings.nyc_dof_portal_min_interval_seconds,
                    failure_threshold=settings.nyc_dof_portal_failure_threshold,
                    cooldown_seconds=settings.nyc_dof_portal_cooldown_seconds,
                ),
            )
        return _shared_portal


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
            "portal_switch": "TITLE_MCP_NYC_DOF_PORTAL_ENABLED",
        },
    )

    def __init__(
        self,
        *,
        settings: TitleMCPSettings | None = None,
        open_data: OpenDataClient | None = None,
        geosearch: GeoSearchClient | None = None,
        portal: PortalClient | None = None,
        monitor: SourceMonitor | None = None,
        today: Any = None,
    ) -> None:
        self._settings = settings or get_settings()
        timeout = self._settings.nyc_open_data_timeout_seconds
        self._open_data = open_data or OpenDataClient(timeout_seconds=timeout)
        self._geosearch = geosearch or GeoSearchClient(timeout_seconds=timeout)
        self._portal = portal
        self._report = LookupReporter(
            monitor or get_source_monitor(self._settings),
            self.source_id,
            snapshot_stale_days=self._settings.nyc_snapshot_stale_days,
        )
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

        async def look_up() -> SourceResult:
            resolution = await asyncio.to_thread(
                self._resolver().resolve_lot, bbl, address=address, unit=unit
            )
            return await self._read_resolution(jurisdiction, resolution)

        return await self._monitored(look_up())

    async def find_tax_status_by_address(
        self,
        jurisdiction: Jurisdiction,
        *,
        address: str,
        unit: str | None = None,
    ) -> SourceResult:
        borough = nyc_borough(jurisdiction)

        async def look_up() -> SourceResult:
            resolution = await asyncio.to_thread(
                self._resolver().resolve, address, borough=borough, unit=unit
            )
            return await self._read_resolution(jurisdiction, resolution)

        return await self._monitored(look_up())

    async def _monitored(self, look_up: Awaitable[SourceResult]) -> SourceResult:
        """Run a lookup under a correlation ID, count it, and never let it raise."""
        with trace_span("nyc_tax_lookup", source_id=self.source_id) as correlation_id:
            try:
                result = await look_up
            except Exception as exc:
                self._report.stopped(exc)
                result = SourceResult(
                    source_id=self.source_id,
                    status=SourceResultStatus.FAILED,
                    warnings=["The lookup stopped on an unexpected error. Nothing was read."],
                )
            result.metadata["correlation_id"] = correlation_id
            result.metadata.setdefault("freshness", _freshness())
            self._report.finished(result, live_enabled=self.portal_enabled)
            return result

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
            self._report.lot_not_resolved(resolution.outcome)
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
        result = await self._read(
            jurisdiction.model_copy(update={"county": lot.borough.county}), lot, resolution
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
        self, jurisdiction: Jurisdiction, bbl: Bbl, resolution: ParcelResolution
    ) -> SourceResult:
        """Read the lot from both sources, and answer with what they gave."""
        sources = await self._read_sources(bbl)
        if not sources.names:
            _log("unavailable", sources=[])
            self._report.no_source_answered()
            return SourceResult(
                source_id=self.source_id,
                status=SourceResultStatus.FAILED,
                warnings=sources.warnings or ["No NYC Finance source answered."],
                requires_human_review=True,
            )
        if sources.portal is not None and not sources.portal.found:
            _log("parcel_not_found", sources=sources.names)
            result = self._result(jurisdiction, bbl, None, sources)
        else:
            result = self._answer(jurisdiction, bbl, resolution, sources)
            _log("read", sources=sources.names, status=result.records[0].get("status"))
        result.warnings.extend(sources.warnings)
        result.metadata["freshness"] = _freshness(
            sources.portal, sources.snapshot_date, self._today()
        )
        return result

    async def _read_sources(self, bbl: Bbl) -> _Sources:
        sources = _Sources()
        await self._read_snapshot(bbl, sources)
        await self._read_portal(bbl, sources)
        if sources.portal is not None and not sources.portal.found and sources.snapshot_rows:
            sources.warnings.append(
                "NYC Finance's portal has no record of this lot, but the open data snapshot "
                "bills it. The snapshot is shown; check the lot with NYC Finance."
            )
            self._report.lot_only_in_snapshot()
            sources.portal = None
        return sources

    async def _read_snapshot(self, bbl: Bbl, sources: _Sources) -> None:
        try:
            sources.snapshot_date = await asyncio.to_thread(self._open_data.latest_extract)
            if sources.snapshot_date is None:
                self._report.snapshot_undated()
                sources.warnings.append(
                    "NYC Open Data didn't say which snapshot is the newest, so none was read."
                )
                return
            sources.snapshot_rows = await asyncio.to_thread(
                self._open_data.charges, bbl, sources.snapshot_date
            )
        except OpenDataError as exc:
            self._report.snapshot_failed()
            sources.warnings.append(
                f"NYC Open Data's Property Charges Balance couldn't be read: {exc}"
            )
            return
        self._report.snapshot_read()

    async def _read_portal(self, bbl: Bbl, sources: _Sources) -> None:
        if not self.portal_enabled:
            self._report.live_switched_off()
            return
        client = self._portal or shared_portal(self._settings)
        self._report.live_started()
        try:
            account = await asyncio.to_thread(client.account, bbl)
        except PortalError as exc:
            self._report.live_failed(exc, client, has_snapshot=sources.snapshot_rows is not None)
            sources.warnings.append(
                f"NYC Finance's portal refused the lookup and wasn't retried: {exc}"
                if isinstance(exc, PortalBlocked)
                else f"NYC Finance's portal couldn't be read: {exc}"
            )
            return
        self._report.live_read(account, client)
        sources.portal = account

    def _answer(
        self,
        jurisdiction: Jurisdiction,
        bbl: Bbl,
        resolution: ParcelResolution,
        sources: _Sources,
    ) -> SourceResult:
        """The lot's status from the sources that answered, partial unless it is complete."""
        reading = tax_parcel(
            bbl,
            snapshot_rows=sources.snapshot_rows,
            snapshot_date=sources.snapshot_date,
            portal=sources.portal,
            notes=self._notes(resolution),
        )
        self._report.answered(
            reading.issues,
            portal=sources.portal,
            snapshot_date=sources.snapshot_date,
            today=self._today(),
        )
        parcel = _with_resolution(reading.parcel, resolution)
        result = self._result(jurisdiction, bbl, parcel, sources)
        # Only a live reading with nothing missing or unexplained is complete.
        live = sources.portal is not None and sources.portal.payments_read
        if not live or reading.issues or sources.warnings:
            result.status = SourceResultStatus.PARTIAL
        return result

    def _notes(self, resolution: ParcelResolution) -> list[str]:
        notes = list(resolution.notes)
        if not self.portal_enabled:
            notes.append(
                "Live lookups are switched off for this server, so today's balances, interest "
                "and payments aren't read."
            )
        return notes

    def _result(
        self,
        jurisdiction: Jurisdiction,
        bbl: Bbl,
        parcel: TaxParcel | None,
        sources: _Sources,
    ) -> SourceResult:
        live = sources.portal is not None
        return tax_source_result(
            descriptor=self.descriptor,
            jurisdiction=jurisdiction,
            query=PropertyTaxQuery(parcel_id=bbl.id),
            parcel=parcel,
            refreshed="live portal" if live else "quarterly",
            source_url=HOME_URL if live else CHARGES_DATASET_URL,
            today=self._today(),
        )


def _with_resolution(parcel: TaxParcel, resolution: ParcelResolution) -> TaxParcel:
    """The parcel with how its lot was found; a building's bill never confirms a unit's."""
    building_level = resolution.outcome is ResolutionOutcome.BUILDING_LEVEL
    raw = {**parcel.raw, "address_resolution": resolution.model_dump(mode="json")}
    if building_level:
        raw["building_level"] = True
    return parcel.model_copy(
        update={
            "raw": raw,
            "confirms_nothing_owed": parcel.confirms_nothing_owed and not building_level,
        }
    )


def _freshness(
    portal: PortalAccount | None = None,
    snapshot_date: date | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Where the balances came from and how old each source is."""
    basis = LIVE if portal is not None else SNAPSHOT if snapshot_date else None
    current = portal.data_current_as_of if portal else None
    return {
        "balance_basis": basis,
        "live_read_at": portal.read_at.isoformat() if portal and portal.read_at else None,
        "live_data_current_as_of": current.isoformat() if current else None,
        "snapshot_date": snapshot_date.isoformat() if snapshot_date else None,
        "snapshot_age_days": (today - snapshot_date).days if today and snapshot_date else None,
    }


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
