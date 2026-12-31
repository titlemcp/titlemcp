"""From an order's lot or address to the one tax lot to read, or a plain reason why not.

A lot the order already gives (its borough, block and lot) is used first, once
checked; GeoSearch is the fallback. Checked means:

- **Current.** The lot is in PLUTO, is a condominium unit's own lot, or NYC
  Finance has billed it for the snapshot's fiscal year. A lot that is none of
  these has usually been merged or split away, and a retired lot can show
  nothing owed, so it is never read. With an address, the address's lot is used
  instead and the answer says so; without one, the answer is ``lot_not_current``.
- **The property's.** With an address, PLUTO's address for the lot is compared
  first, which costs no extra lookup. Only when that differs (PLUTO keeps one
  address per lot) or the lot has none (a condominium unit) is GeoSearch asked.
  An address GeoSearch puts on another lot is a conflict: both lots are listed
  and neither is read.

For an address alone, the rules, from testing real orders:

- A lot is taken only when GeoSearch has the exact house number on the same
  street in the same borough. GeoSearch answers every address with its nearest
  guess at the same confidence, so a nearby building is never accepted.
- An address that names several lots (two addresses, or a range of house
  numbers over two lots) is ambiguous: each lot is listed and none is chosen.
- A condominium is billed unit by unit. Its building's billing lot (75xx)
  carries only the building's charges, so an address there needs the unit, and
  the unit is matched to its own lot in NYC Finance's condominium unit table.
  A unit that isn't there is reported, not replaced by the building.
- A cooperative is billed as one building. Its lot is returned, marked as the
  building's bill, not the apartment's.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from titlemcp_us_ny_tax.address import (
    AddressParts,
    StreetAddress,
    normalize_unit,
    same_house_number,
    same_street,
    split_address,
)
from titlemcp_us_ny_tax.bbl import Bbl, Borough, parse_bbl
from titlemcp_us_ny_tax.clients import GeoSearchClient, OpenDataClient, OpenDataError

#: PLUTO building classes of cooperative apartment buildings.
COOPERATIVE_CLASSES = ("C6", "C8", "D0", "D4")


class ResolutionOutcome(StrEnum):
    #: One lot: the property's own.
    RESOLVED = "resolved"
    #: One lot, billed for the whole building (a cooperative), not for the unit.
    BUILDING_LEVEL = "building_level"
    #: More than one lot fits; none is chosen.
    AMBIGUOUS = "ambiguous"
    #: No lot at exactly the address given.
    NOT_FOUND = "not_found"
    #: A condominium building: the unit is needed to find the unit's lot.
    NEEDS_UNIT = "needs_unit"
    #: A condominium, but the unit isn't in NYC Finance's unit table.
    UNIT_NOT_FOUND = "unit_not_found"
    #: The address couldn't be read as a street address.
    UNREADABLE = "unreadable"
    #: GeoSearch or NYC Open Data didn't answer.
    UNAVAILABLE = "unavailable"
    #: The lot given is no longer a current tax lot, and no address gave one.
    LOT_NOT_CURRENT = "lot_not_current"


class LotSource(StrEnum):
    #: The lot the order gave, checked.
    ORDER = "order"
    #: The lot GeoSearch found at the address.
    ADDRESS = "address"


class LotCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    bbl: str
    house_number: str | None = None
    street: str | None = None
    borough: str | None = None
    unit: str | None = None
    #: Where the candidate came from: the order or the address.
    source: LotSource | None = None


class ParcelResolution(BaseModel):
    """How an address was matched to a tax lot."""

    model_config = ConfigDict(str_strip_whitespace=True)

    schema_name: str = "title_mcp.nyc_parcel_resolution"
    schema_version: str = "1.0"
    record_type: str = "nyc_parcel_resolution"
    outcome: ResolutionOutcome
    #: The lot to read: the unit's own lot for a condominium.
    bbl: str | None = None
    borough: str | None = None
    #: A condominium's billing lot, which carries the building's charges.
    condo_billing_bbl: str | None = None
    unit: str | None = None
    #: Where the lot read came from.
    lot_source: LotSource | None = None
    #: The lot the order gave, when it gave one, whether or not it was used.
    given_bbl: str | None = None
    #: The lots that fit, when more than one does or when the unit is needed.
    candidates: list[LotCandidate] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def lot(self) -> Bbl | None:
        return parse_bbl(self.bbl) if self.bbl else None


class AddressResolver:
    def __init__(
        self,
        *,
        geosearch: GeoSearchClient,
        open_data: OpenDataClient,
        today: Any = date.today,
    ) -> None:
        self._geosearch = geosearch
        self._open_data = open_data
        self._today = today

    def resolve_lot(
        self,
        lot: Bbl,
        *,
        address: str | None = None,
        unit: str | None = None,
    ) -> ParcelResolution:
        """The order's lot, checked; the address's lot when the order's isn't current."""
        given = {"given_bbl": lot.id}
        try:
            kind, row = self._current(lot)
        except OpenDataError:
            return ParcelResolution(
                outcome=ResolutionOutcome.UNAVAILABLE,
                borough=lot.borough.label,
                unit=unit,
                notes=["NYC Open Data didn't answer, so the lot given couldn't be checked."],
                **given,
            )
        if kind is None:
            retired = (
                f"The lot given, {lot.display}, isn't a current tax lot: it isn't in PLUTO or "
                "the condominium unit table, and NYC Finance hasn't billed it for the current "
                "fiscal year. Lots merged or split away look like this, and their records can "
                "show nothing owed, so it isn't read."
            )
            if not address:
                return ParcelResolution(
                    outcome=ResolutionOutcome.LOT_NOT_CURRENT,
                    borough=lot.borough.label,
                    unit=unit,
                    notes=[retired + " Give the address to find the current lot."],
                    **given,
                )
            found = self.resolve(address, borough=lot.borough, unit=unit)
            used = (
                f" The address was matched instead, to {parse_bbl(found.bbl).display}; check "
                "it is the same property."
                if found.bbl and parse_bbl(found.bbl)
                else ""
            )
            return found.model_copy(
                update={"given_bbl": lot.id, "notes": [retired + used] + found.notes}
            )

        notes: list[str] = []
        if kind == "billed":
            notes.append(
                "The lot isn't in PLUTO yet, but NYC Finance bills it for the current fiscal "
                "year, so it is current."
            )
        if address:
            try:
                conflict = self._conflict(lot, kind, row, address, unit, notes)
            except OpenDataError:
                conflict = None
                notes.append(
                    "GeoSearch didn't answer, so the address wasn't compared with the lot given."
                )
            if conflict is not None:
                return conflict.model_copy(update=given)
        if kind == "unit":
            resolution = ParcelResolution(
                outcome=ResolutionOutcome.RESOLVED,
                bbl=lot.id,
                borough=lot.borough.label,
                unit=unit or (row or {}).get("unit_designation"),
                notes=notes + ["The lot is a condominium unit's own lot."],
            )
        elif lot.is_condo_billing_lot and not unit and not address:
            resolution = ParcelResolution(
                outcome=ResolutionOutcome.BUILDING_LEVEL,
                bbl=lot.id,
                borough=lot.borough.label,
                condo_billing_bbl=lot.id,
                notes=notes
                + [
                    "This is a condominium's billing lot. Its charges are the building's, not "
                    "any unit's; each unit is taxed on its own lot."
                ],
            )
        else:
            try:
                resolution = self._lot_kind(lot, unit, notes, row=row)
            except OpenDataError:
                return ParcelResolution(
                    outcome=ResolutionOutcome.UNAVAILABLE,
                    borough=lot.borough.label,
                    unit=unit,
                    notes=notes + ["NYC Open Data didn't answer, so the unit couldn't be matched."],
                    **given,
                )
        return resolution.model_copy(update={"lot_source": LotSource.ORDER, **given})

    def _current(self, lot: Bbl) -> tuple[str | None, dict[str, Any] | None]:
        """Whether the lot is a current tax lot, and the row that shows it."""
        row = self._open_data.tax_lot(lot)
        if row:
            return "pluto", row
        unit_row = self._open_data.condo_unit(lot)
        if unit_row:
            return "unit", unit_row
        billed = self._open_data.latest_tax_year(lot)
        extract = self._open_data.latest_extract() or self._today()
        if billed is not None and billed >= _fiscal_year(extract):
            return "billed", None
        return None, None

    def _conflict(
        self,
        lot: Bbl,
        kind: str,
        row: dict[str, Any] | None,
        address: str,
        unit: str | None,
        notes: list[str],
    ) -> ParcelResolution | None:
        """None when the address agrees with the lot, or can't be checked; else the conflict."""
        parts = split_address(address, borough=lot.borough, unit=unit)
        if not parts.addresses:
            notes.append("The address couldn't be read, so it wasn't compared with the lot.")
            return None
        if kind == "pluto" and _same_address(parts, str((row or {}).get("address") or "")):
            notes.append("The address matches PLUTO's address for the lot.")
            return None
        lots = self._exact_lots(parts)
        if not lots:
            notes.append(
                "GeoSearch has no lot at exactly the address, so the lot given wasn't checked "
                "against it."
            )
            return None
        if lot.id in lots or (kind == "unit" and self._same_condominium(row, lots)):
            notes.append("GeoSearch puts the address on the lot given.")
            return None
        return ParcelResolution(
            outcome=ResolutionOutcome.AMBIGUOUS,
            borough=lot.borough.label,
            unit=parts.unit,
            candidates=[
                LotCandidate(bbl=lot.id, borough=lot.borough.label, source=LotSource.ORDER),
                *(c.model_copy(update={"source": LotSource.ADDRESS}) for c in lots.values()),
            ],
            notes=parts.notes
            + [
                f"The lot given, {lot.display}, isn't the lot GeoSearch finds at the address. "
                "Neither is read; check which is the property."
            ],
        )

    def _same_condominium(
        self, unit_row: dict[str, Any] | None, lots: dict[str, LotCandidate]
    ) -> bool:
        """Whether the address is the building the unit lot belongs to."""
        wanted = str((unit_row or {}).get("condo_number") or "").strip()
        for key in lots:
            billing = parse_bbl(key)
            if billing is None or not billing.is_condo_billing_lot or not wanted:
                continue
            number = str((self._open_data.tax_lot(billing) or {}).get("condono") or "").strip()
            if number.isdigit() and wanted.isdigit() and int(number) == int(wanted):
                return True
        return False

    def resolve(
        self, address: str, *, borough: Borough | None = None, unit: str | None = None
    ) -> ParcelResolution:
        resolution = self._resolve(address, borough=borough, unit=unit)
        return resolution.model_copy(
            update={"lot_source": LotSource.ADDRESS if resolution.bbl else None}
        )

    def _resolve(
        self, address: str, *, borough: Borough | None = None, unit: str | None = None
    ) -> ParcelResolution:
        parts = split_address(address, borough=borough, unit=unit)
        if not parts.addresses:
            return ParcelResolution(
                outcome=ResolutionOutcome.UNREADABLE,
                unit=parts.unit,
                notes=parts.notes + ["No house number and street could be read from the address."],
            )
        try:
            lots = self._exact_lots(parts)
        except OpenDataError:
            return ParcelResolution(
                outcome=ResolutionOutcome.UNAVAILABLE,
                unit=parts.unit,
                notes=parts.notes + ["NYC GeoSearch didn't answer; the address wasn't matched."],
            )
        notes = list(parts.notes)
        if not lots:
            notes.append(
                "No tax lot has exactly this house number on this street"
                + (f" in {parts.borough.label}" if parts.borough else "")
                + ". The nearest address isn't used in its place."
            )
            return ParcelResolution(
                outcome=ResolutionOutcome.NOT_FOUND, unit=parts.unit, notes=notes
            )
        if len(lots) > 1:
            notes.append(
                f"The address fits {len(lots)} tax lots. Look up the right one by its BBL."
            )
            return ParcelResolution(
                outcome=ResolutionOutcome.AMBIGUOUS,
                unit=parts.unit,
                candidates=list(lots.values()),
                notes=notes,
            )
        [(lot_id, candidate)] = lots.items()
        lot = parse_bbl(lot_id)
        if lot is None:
            return ParcelResolution(
                outcome=ResolutionOutcome.NOT_FOUND,
                unit=parts.unit,
                notes=notes + ["GeoSearch's lot number for the address couldn't be read."],
            )
        try:
            return self._lot_kind(lot, parts.unit, notes)
        except OpenDataError:
            return ParcelResolution(
                outcome=ResolutionOutcome.UNAVAILABLE,
                bbl=None,
                borough=lot.borough.label,
                condo_billing_bbl=lot.id if lot.is_condo_billing_lot else None,
                unit=parts.unit,
                notes=notes
                + [
                    "NYC Open Data didn't answer, so the unit's lot or the building's kind "
                    "couldn't be checked."
                ],
            )

    def _exact_lots(self, parts: AddressParts) -> dict[str, LotCandidate]:
        lots: dict[str, LotCandidate] = {}
        for address in parts.addresses:
            for number in address.house_numbers:
                for candidate in self._geosearch.search(_query(address, number)):
                    if not candidate.bbl or not same_house_number(number, candidate.house_number):
                        continue
                    if not same_street(address.street, candidate.street or ""):
                        continue
                    if parts.borough is not None and candidate.borough is not parts.borough:
                        continue
                    lots.setdefault(
                        candidate.bbl,
                        LotCandidate(
                            bbl=candidate.bbl,
                            house_number=candidate.house_number,
                            street=candidate.street,
                            borough=candidate.borough.label if candidate.borough else None,
                        ),
                    )
                if lots and number == address.house_numbers[0]:
                    # The number as written matched; the range's ends aren't needed.
                    break
        return lots

    def _lot_kind(
        self,
        lot: Bbl,
        unit: str | None,
        notes: list[str],
        *,
        row: dict[str, Any] | None = None,
    ) -> ParcelResolution:
        if lot.is_condo_billing_lot:
            return self._condo_unit(lot, unit, notes, row=row)
        if unit:
            row = row or self._open_data.tax_lot(lot) or {}
            building_class = str(row.get("bldgclass") or "").upper()
            if building_class.startswith(COOPERATIVE_CLASSES):
                return ParcelResolution(
                    outcome=ResolutionOutcome.BUILDING_LEVEL,
                    bbl=lot.id,
                    borough=lot.borough.label,
                    unit=unit,
                    notes=notes
                    + [
                        f"The building is a cooperative (class {building_class}). NYC Finance "
                        "bills it as one lot, so this is the building's tax, not the unit's."
                    ],
                )
            notes.append("The lot isn't a condominium, so the unit doesn't change which lot it is.")
        return ParcelResolution(
            outcome=ResolutionOutcome.RESOLVED,
            bbl=lot.id,
            borough=lot.borough.label,
            unit=unit,
            notes=notes,
        )

    def _condo_unit(
        self,
        billing: Bbl,
        unit: str | None,
        notes: list[str],
        *,
        row: dict[str, Any] | None = None,
    ) -> ParcelResolution:
        notes = notes + [
            "The address is a condominium's billing lot, which carries the building's charges. "
            "Each unit is taxed on its own lot."
        ]
        common = {
            "borough": billing.borough.label,
            "condo_billing_bbl": billing.id,
            "unit": unit,
        }
        if not unit:
            return ParcelResolution(
                outcome=ResolutionOutcome.NEEDS_UNIT,
                notes=notes + ["Give the unit to find the unit's own lot."],
                **common,
            )
        row = row or self._open_data.tax_lot(billing) or {}
        condo_number = str(row.get("condono") or "").strip()
        units = self._open_data.condo_units(billing.borough, condo_number) if condo_number else []
        wanted = normalize_unit(unit)
        exact = [u for u in units if normalize_unit(u.get("unit_designation")) == wanted]
        if not exact and wanted:
            exact = [
                u
                for u in units
                if (normalize_unit(u.get("unit_designation")) or "").lstrip("0")
                == wanted.lstrip("0")
            ]
        lots = {str(u.get("unit_bbl") or "").split(".")[0]: u for u in exact}
        lots = {key: value for key, value in lots.items() if parse_bbl(key)}
        if len(lots) == 1:
            [(unit_lot, row)] = lots.items()
            return ParcelResolution(
                outcome=ResolutionOutcome.RESOLVED,
                bbl=unit_lot,
                notes=notes + ["The unit was matched to its own lot in NYC Finance's unit table."],
                **common,
            )
        if len(lots) > 1:
            return ParcelResolution(
                outcome=ResolutionOutcome.AMBIGUOUS,
                candidates=[LotCandidate(bbl=key, unit=unit) for key in lots],
                notes=notes + ["More than one unit lot has that designation."],
                **common,
            )
        return ParcelResolution(
            outcome=ResolutionOutcome.UNIT_NOT_FOUND,
            notes=notes
            + [
                "The unit isn't in NYC Finance's condominium unit table"
                + ("" if units else ", which has no units for this building")
                + ". The building's charges aren't used in its place."
            ],
            **common,
        )


def _fiscal_year(day: date) -> int:
    """NYC's fiscal year, which runs July 1 to June 30 and is named for the year it ends."""
    return day.year + 1 if day.month >= 7 else day.year


def _same_address(parts: AddressParts, pluto_address: str) -> bool:
    number, _, street = pluto_address.strip().partition(" ")
    if not number or not street:
        return False
    return any(
        same_house_number(house, number) and same_street(address.street, street)
        for address in parts.addresses
        for house in address.house_numbers
    )


def _query(address: StreetAddress, number: str) -> str:
    place = address.borough.label if address.borough else "New York City"
    return f"{number} {address.street}, {place}"
