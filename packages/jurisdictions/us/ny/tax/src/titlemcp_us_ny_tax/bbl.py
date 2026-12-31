"""New York City's parcel number: borough, block and lot (BBL).

NYC Finance bills each tax lot by its BBL: a one-digit borough, a block of up to
five digits and a lot of up to four, written ten digits long (``1008350041``).
People write it many ways, so the parser takes the usual forms and refuses what
it can't read rather than guessing.
"""

from __future__ import annotations

import re
from enum import IntEnum

from pydantic import BaseModel, ConfigDict, Field


class Borough(IntEnum):
    MANHATTAN = 1
    BRONX = 2
    BROOKLYN = 3
    QUEENS = 4
    STATEN_ISLAND = 5

    @property
    def label(self) -> str:
        return BOROUGH_LABELS[self]

    @property
    def county(self) -> str:
        return BOROUGH_COUNTIES[self]


BOROUGH_LABELS = {
    Borough.MANHATTAN: "Manhattan",
    Borough.BRONX: "Bronx",
    Borough.BROOKLYN: "Brooklyn",
    Borough.QUEENS: "Queens",
    Borough.STATEN_ISLAND: "Staten Island",
}
#: Each borough is a county of New York State, under another name for three of them.
BOROUGH_COUNTIES = {
    Borough.MANHATTAN: "New York County",
    Borough.BRONX: "Bronx County",
    Borough.BROOKLYN: "Kings County",
    Borough.QUEENS: "Queens County",
    Borough.STATEN_ISLAND: "Richmond County",
}
_ALIASES = {
    Borough.MANHATTAN: ("MANHATTAN", "NEW YORK COUNTY", "NEW YORK", "MN"),
    Borough.BRONX: ("THE BRONX", "BRONX COUNTY", "BRONX", "BX"),
    Borough.BROOKLYN: ("BROOKLYN", "KINGS COUNTY", "KINGS", "BK"),
    Borough.QUEENS: ("QUEENS COUNTY", "QUEENS", "QN"),
    Borough.STATEN_ISLAND: ("STATEN ISLAND", "RICHMOND COUNTY", "RICHMOND", "SI"),
}
#: Longest first, so "NEW YORK COUNTY" wins over "NEW YORK".
_ALIAS_ORDER = sorted(
    ((alias, borough) for borough, aliases in _ALIASES.items() for alias in aliases),
    key=lambda pair: -len(pair[0]),
)
#: Lots NYC Finance uses to bill a condominium's common charges to the building.
CONDO_BILLING_LOTS = range(7501, 7600)


def borough_from_name(name: str | None) -> Borough | None:
    """The borough a name, county name, code or digit stands for."""
    text = " ".join((name or "").upper().replace(".", " ").split())
    if not text:
        return None
    if text.isdigit() and len(text) == 1 and 1 <= int(text) <= 5:
        return Borough(int(text))
    for suffix in (" BOROUGH",):
        text = text.removesuffix(suffix)
    for alias, borough in _ALIAS_ORDER:
        if text == alias:
            return borough
    return None


class Bbl(BaseModel):
    """One NYC tax lot."""

    model_config = ConfigDict(frozen=True)

    borough: Borough
    block: int = Field(ge=1, le=99999)
    lot: int = Field(ge=1, le=9999)

    @property
    def id(self) -> str:
        """The ten-digit form NYC Finance's data uses."""
        return f"{int(self.borough)}{self.block:05d}{self.lot:04d}"

    @property
    def display(self) -> str:
        return f"{self.borough.label} block {self.block} lot {self.lot}"

    @property
    def is_condo_billing_lot(self) -> bool:
        """A condominium's billing lot, which carries the building's charges, not a unit's."""
        return self.lot in CONDO_BILLING_LOTS

    def __str__(self) -> str:
        return self.id


def parse_bbl(text: str | None) -> Bbl | None:
    """Read a BBL written the usual ways, or None when it can't be read for certain.

    Accepted: ``1008350041``, ``1-00835-0041``, ``1/835/41``, ``1 835 41``,
    ``Manhattan block 835 lot 41`` and ``MN 835/41``. A borough named in words
    and also as a leading digit must agree.
    """
    raw = " ".join((text or "").upper().split())
    if not raw:
        return None
    borough: Borough | None = None
    rest = f" {raw} "
    for alias, candidate in _ALIAS_ORDER:
        pattern = rf"(?<![A-Z]){re.escape(alias)}(?![A-Z])"
        if re.search(pattern, rest):
            borough = candidate
            rest = re.sub(pattern, " ", rest, count=1)
            break
    rest = re.sub(r"\b(BBL|BOROUGH|BORO|BLOCK|BLK|LOT|NO|NUMBER)\b\.?:?", " ", rest)
    if re.search(r"[A-Z]", rest):
        return None
    groups = re.findall(r"\d+", rest)
    try:
        if len(groups) == 1 and len(groups[0]) == 10 and borough is None:
            digits = groups[0]
            return Bbl(borough=Borough(int(digits[0])), block=int(digits[1:6]), lot=int(digits[6:]))
        if len(groups) == 3 and len(groups[0]) == 1:
            code = Borough(int(groups[0]))
            if borough is not None and borough != code:
                return None
            return Bbl(borough=code, block=int(groups[1]), lot=int(groups[2]))
        if len(groups) == 2 and borough is not None:
            return Bbl(borough=borough, block=int(groups[0]), lot=int(groups[1]))
    except ValueError:
        return None
    return None


#: What may follow a lot number in an order's lot field: a note of the lots it was.
_FORMER_LOTS = re.compile(
    r"^\(?\s*(?:F/?K/?A|FORMERLY(?:\s+KNOWN\s+AS)?|P/O|PART\s+OF)\b[^()]*\)?$",
    re.IGNORECASE,
)
_ORDER_LOT = re.compile(r"^\s*(?:LOT\s*)?(\d{1,4})\s*(.*?)\s*$", re.IGNORECASE)


def parse_order_lot(text: str | int | None) -> int | None:
    """The current lot number in an order's lot field, or None when it isn't plain.

    Title files write the current lot first and the lots it was made from after it,
    such as ``12 (FKA Old Lots 7, 8)``. Only that shape is read: a second lot
    (``12 & 13``), a lot it is now known as, or anything else that could be read
    two ways gives None, so the caller asks rather than picks.
    """
    if isinstance(text, int):
        return text if 1 <= text <= 9999 else None
    match = _ORDER_LOT.match(str(text or ""))
    if not match:
        return None
    number, rest = int(match.group(1)), match.group(2)
    if not 1 <= number <= 9999:
        return None
    if rest and not _FORMER_LOTS.match(rest):
        return None
    return number
