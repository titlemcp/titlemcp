"""Reading a property address the way title orders write it.

Orders carry more than a street address: a ``PARCEL I:`` label, a second
address the property is also known by, a range of house numbers for a building
on several, a unit, and the city, state and ZIP. This splits that into the
addresses to look up, each with the house numbers to try and the unit.

Queens writes a house number with a hyphen (``123-45 Main Street``); that is
one number, not a range. Elsewhere ``10-14 Main Street`` is a building spanning
10 to 14, tried as written and then at each end.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from titlemcp_us_ny_tax.bbl import Borough, borough_from_name

_LABEL = re.compile(r"^\s*(?:PARCEL|TRACT|PREMISES|PROPERTY)\s*(?:[A-Z0-9]{1,4})?\s*[:.\-]\s*")
_AKA = re.compile(r"\s*(?:\bA/K/A\b|\bAKA\b|\bALSO KNOWN AS\b|\bF/K/A\b|\bFKA\b|;|&)\s*")
_UNIT = re.compile(
    r"(?:,\s*|\s+)(?P<kind>APARTMENT|APT|UNIT|SUITE|STE|ROOM|RM|PENTHOUSE|PH|#)\.?\s*#?\s*"
    r"(?P<unit>[A-Z0-9][A-Z0-9\-]*)?\s*$"
)
_HOUSE = re.compile(r"^(?P<number>\d+[A-Z]?(?:\s*-\s*\d+[A-Z]?)?(?:\s+1/2)?)\s+(?P<street>.+)$")
_ZIP = re.compile(r"\b\d{5}(?:-\d{4})?\s*$")
_STATE = re.compile(r"(?:,\s*|\s+)(?:NY|NEW YORK)\s*$")

#: Suffix and direction words, written out, so "5th Ave" and "5 AVENUE" compare equal.
_WORDS = {
    "ST": "STREET",
    "STR": "STREET",
    "AVE": "AVENUE",
    "AV": "AVENUE",
    "AVENU": "AVENUE",
    "PL": "PLACE",
    "RD": "ROAD",
    "BLVD": "BOULEVARD",
    "PKWY": "PARKWAY",
    "PKY": "PARKWAY",
    "DR": "DRIVE",
    "LN": "LANE",
    "CT": "COURT",
    "TER": "TERRACE",
    "TERR": "TERRACE",
    "HWY": "HIGHWAY",
    "EXPY": "EXPRESSWAY",
    "SQ": "SQUARE",
    "TPKE": "TURNPIKE",
    "BCH": "BEACH",
    "CIR": "CIRCLE",
    "LP": "LOOP",
    "WAY": "WAY",
    "N": "NORTH",
    "S": "SOUTH",
    "E": "EAST",
    "W": "WEST",
    "FT": "FORT",
    "MT": "MOUNT",
}
_ORDINAL_WORDS = {
    "FIRST": "1",
    "SECOND": "2",
    "THIRD": "3",
    "FOURTH": "4",
    "FIFTH": "5",
    "SIXTH": "6",
    "SEVENTH": "7",
    "EIGHTH": "8",
    "NINTH": "9",
    "TENTH": "10",
    "ELEVENTH": "11",
    "TWELFTH": "12",
}
_SUFFIXES = {
    "STREET",
    "AVENUE",
    "PLACE",
    "ROAD",
    "BOULEVARD",
    "PARKWAY",
    "DRIVE",
    "LANE",
    "COURT",
    "TERRACE",
    "HIGHWAY",
    "EXPRESSWAY",
    "SQUARE",
    "TURNPIKE",
    "CIRCLE",
    "LOOP",
    "WAY",
}
_CITY_WORDS = {
    "NEW YORK",
    "MANHATTAN",
    "BROOKLYN",
    "BRONX",
    "THE BRONX",
    "QUEENS",
    "STATEN ISLAND",
    "NYC",
}


class StreetAddress(BaseModel):
    """One address to look up."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    house_number: str
    street: str
    #: The house numbers to try, in order: as written first.
    house_numbers: list[str] = Field(default_factory=list)
    unit: str | None = None
    borough: Borough | None = None

    @property
    def street_key(self) -> tuple[str, ...]:
        return street_key(self.street)


class AddressParts(BaseModel):
    """What an address reads as, and what was set aside to read it."""

    addresses: list[StreetAddress] = Field(default_factory=list)
    unit: str | None = None
    borough: Borough | None = None
    notes: list[str] = Field(default_factory=list)


def normalize_unit(unit: str | None) -> str | None:
    """Letters and digits only, so "Apt. 5-A", "#5A" and "5A" compare equal."""
    text = re.sub(r"[^A-Z0-9]", "", (unit or "").upper())
    text = re.sub(r"^(APARTMENT|APT|UNIT|SUITE|STE|ROOM|RM)", "", text)
    return text or None


def street_key(street: str) -> tuple[str, ...]:
    """A street's words, with suffixes and directions written out and ordinals as digits."""
    words = re.sub(r"[^A-Z0-9 ]", " ", street.upper()).split()
    out: list[str] = []
    for index, word in enumerate(words):
        if index == 0 and word == "ST" and len(words) > 1:
            out.append("SAINT")
            continue
        word = re.sub(r"^(\d+)(ST|ND|RD|TH)$", r"\1", word)
        word = _ORDINAL_WORDS.get(word, word)
        out.append(_WORDS.get(word, word))
    return tuple(out)


def same_street(asked: str, found: str) -> bool:
    """Whether two street names are the same street, allowing a missing suffix word."""
    a, b = street_key(asked), street_key(found)
    if a == b:
        return True
    if a and b and a[-1] in _SUFFIXES and a[:-1] == b:
        return True
    return bool(a and b and b[-1] in _SUFFIXES and b[:-1] == a)


def same_house_number(asked: str, found: str | None) -> bool:
    return _compact(asked) == _compact(found or "")


def split_address(
    text: str, *, borough: Borough | None = None, unit: str | None = None
) -> AddressParts:
    """The addresses an order's property line names, each ready to look up."""
    raw = " ".join((text or "").upper().replace("\u2013", "-").split())
    parts = AddressParts(borough=borough, unit=normalize_unit(unit))
    while (label := _LABEL.match(raw)) is not None:
        raw = raw[label.end() :]
        parts.notes.append("A parcel label before the address was set aside.")
    pieces = [piece for piece in _AKA.split(raw) if piece.strip()]
    expanded: list[str] = []
    for piece in pieces:
        # A comma followed by another house number starts another address.
        expanded.extend(p for p in re.split(r",\s*(?=\d)", piece) if p.strip())
    if len(expanded) > 1:
        parts.notes.append(f"The property line names {len(expanded)} addresses; each is looked up.")
    for piece in expanded:
        address, piece_unit, piece_borough = _one_address(piece)
        if piece_unit and not parts.unit:
            parts.unit = piece_unit
        if piece_borough and parts.borough is None:
            parts.borough = piece_borough
        if address is not None:
            parts.addresses.append(address)
    resolved = parts.borough
    parts.addresses = [
        address.model_copy(
            update={
                "unit": parts.unit,
                "borough": resolved,
                "house_numbers": house_number_candidates(address.house_number, resolved),
            }
        )
        for address in parts.addresses
    ]
    return parts


def house_number_candidates(number: str, borough: Borough | None) -> list[str]:
    """The house numbers to try for one written number, as written first."""
    compact = _compact(number)
    candidates = [compact]
    match = re.fullmatch(r"(\d+)([A-Z]?)-(\d+)([A-Z]?)", compact)
    if match and borough is not Borough.QUEENS:
        low, high = match.group(1) + match.group(2), match.group(3) + match.group(4)
        if int(match.group(3)) > int(match.group(1)):
            candidates.extend([low, high])
    return list(dict.fromkeys(candidates))


def _one_address(piece: str) -> tuple[StreetAddress | None, str | None, Borough | None]:
    text = piece.strip(" ,.")
    text = _ZIP.sub("", text).strip(" ,")
    text = _STATE.sub("", text).strip(" ,")
    borough: Borough | None = None
    segments = [segment.strip() for segment in text.split(",") if segment.strip()]
    kept: list[str] = []
    unit: str | None = None
    for segment in segments:
        if segment in _CITY_WORDS or borough_from_name(segment):
            borough = borough or borough_from_name(segment)
            continue
        unit_only = _UNIT.fullmatch(" " + segment)
        if unit_only and kept:
            unit = _unit_text(unit_only)
            continue
        kept.append(segment)
    text = " ".join(kept)
    unit_match = _UNIT.search(text)
    if unit_match and unit_match.start() > 0:
        unit = unit or _unit_text(unit_match)
        text = text[: unit_match.start()].strip(" ,")
    house = _HOUSE.match(text)
    if house is None:
        return None, unit, borough
    street = house.group("street").strip(" ,.")
    if not re.search(r"[A-Z]", street):
        return None, unit, borough
    return (
        StreetAddress(house_number=_compact(house.group("number")), street=street),
        unit,
        borough,
    )


def _unit_text(match: re.Match[str]) -> str | None:
    kind, unit = match.group("kind"), match.group("unit")
    if kind in ("PH", "PENTHOUSE"):
        return normalize_unit(f"PH{unit or ''}")
    return normalize_unit(unit)


def _compact(number: str) -> str:
    return re.sub(r"\s+", "", number.upper()).replace("1/2", " 1/2").strip()
