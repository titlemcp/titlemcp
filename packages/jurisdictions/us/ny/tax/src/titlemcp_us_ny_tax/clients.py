"""The City's open services: NYC GeoSearch and NYC Open Data.

GeoSearch (NYC Planning Labs) turns an address into candidate places, each with
the tax lot's BBL from the City's Property Address Directory. It needs no key.
Its "confidence" is the same for every answer, so a candidate is only taken when
its house number, street and borough are the ones asked for.

NYC Open Data (Socrata) publishes NYC Finance's datasets used here:

- Property Charges Balance (``scjx-j6np``): a quarterly snapshot of every lot's
  charges: each period's liability, collections, interest, discount and balance.
- Primary Land Use Tax Lot Output, PLUTO (``64uk-42ks``): a lot's building class
  and, for a condominium, its condominium number.
- Digital Tax Map: Condominium Units (``eguu-7ie3``): each condominium unit's
  own tax lot and its unit designation.

Both clients block; the connector runs them in a thread. ``fetch`` lets tests
answer from fixtures.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from titlemcp_us_ny_tax.bbl import Bbl, Borough, borough_from_name

USER_AGENT = "titlemcp-us-ny-tax (+https://github.com/titlemcp/titlemcp)"
GEOSEARCH_URL = "https://geosearch.planninglabs.nyc/v2/search"
OPEN_DATA_URL = "https://data.cityofnewyork.us/resource"
CHARGES_DATASET = "scjx-j6np"
PLUTO_DATASET = "64uk-42ks"
CONDO_UNITS_DATASET = "eguu-7ie3"
CHARGES_DATASET_URL = f"https://data.cityofnewyork.us/d/{CHARGES_DATASET}"
#: How long the snapshot's extract date is trusted before it is read again.
EXTRACT_DATE_SECONDS = 3600

Fetch = Callable[[str], Any]


class OpenDataError(RuntimeError):
    """A City service answered with an error or something unreadable."""


class GeoCandidate(BaseModel):
    """One place GeoSearch offers for an address."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    house_number: str | None = None
    street: str | None = None
    borough: Borough | None = None
    bbl: str | None = None
    label: str | None = None


def _get_json(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class GeoSearchClient:
    def __init__(self, *, timeout_seconds: float = 30.0, fetch: Fetch | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self._fetch = fetch or (lambda url: _get_json(url, self.timeout_seconds))

    def search(self, text: str, *, size: int = 10) -> list[GeoCandidate]:
        url = f"{GEOSEARCH_URL}?{urllib.parse.urlencode({'text': text, 'size': size})}"
        try:
            payload = self._fetch(url)
        except (OSError, ValueError) as exc:
            raise OpenDataError(f"GeoSearch could not be read: {type(exc).__name__}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
            raise OpenDataError("GeoSearch answered without a list of places.")
        candidates = []
        for feature in payload["features"]:
            properties = (feature or {}).get("properties") or {}
            pad = (properties.get("addendum") or {}).get("pad") or {}
            candidates.append(
                GeoCandidate(
                    house_number=properties.get("housenumber"),
                    street=properties.get("street"),
                    borough=borough_from_name(properties.get("borough")),
                    bbl=str(pad.get("bbl") or "") or None,
                    label=properties.get("label"),
                )
            )
        return candidates


class OpenDataClient:
    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        fetch: Fetch | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._fetch = fetch or (lambda url: _get_json(url, self.timeout_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._extract: date | None = None
        self._extract_read_at = float("-inf")

    def latest_extract(self) -> date | None:
        """The date of the newest Property Charges Balance snapshot."""
        with self._lock:
            if self._clock() - self._extract_read_at < EXTRACT_DATE_SECONDS and self._extract:
                return self._extract
            rows = self._rows(CHARGES_DATASET, {"$select": "max(extractdt) AS extract"})
            value = (rows[0] if rows else {}).get("extract")
            self._extract = _date(value)
            self._extract_read_at = self._clock()
            return self._extract

    def charges(self, bbl: Bbl, extract: date) -> list[dict[str, Any]]:
        """Every charge line the snapshot of that date has for the lot."""
        return self._rows(
            CHARGES_DATASET,
            {
                "$where": f"parid='{bbl.id}' AND extractdt='{extract.isoformat()}T00:00:00.000'",
                "$order": "due_date DESC",
                "$limit": "5000",
            },
        )

    def tax_lot(self, bbl: Bbl) -> dict[str, Any] | None:
        """The lot's PLUTO row: building class, residential units and condominium number."""
        rows = self._rows(
            PLUTO_DATASET,
            {
                "$select": "bbl,bldgclass,condono,unitsres,address",
                "$where": f"bbl='{bbl.id}'",
                "$limit": "1",
            },
        )
        return rows[0] if rows else None

    def condo_units(self, borough: Borough, condo_number: str) -> list[dict[str, Any]]:
        """Every unit lot of one condominium."""
        if not condo_number.isdigit():
            return []
        return self._rows(
            CONDO_UNITS_DATASET,
            {
                "$select": "condo_base_boro,condo_number,unit_bbl,unit_block,unit_lot,"
                "unit_designation,effective_tax_year",
                "$where": (
                    f"condo_base_boro='{int(borough)}' AND condo_number='{int(condo_number)}'"
                ),
                "$limit": "5000",
            },
        )

    def condo_unit(self, bbl: Bbl) -> dict[str, Any] | None:
        """The unit table's row for a condominium unit's own lot, if it is one."""
        rows = self._rows(
            CONDO_UNITS_DATASET,
            {
                "$select": "condo_base_boro,condo_number,unit_bbl,unit_designation",
                "$where": f"unit_bbl='{bbl.id}'",
                "$limit": "1",
            },
        )
        return rows[0] if rows else None

    def latest_tax_year(self, bbl: Bbl) -> int | None:
        """The newest fiscal year NYC Finance has billed the lot property tax for."""
        rows = self._rows(
            CHARGES_DATASET,
            {"$select": "max(taxyear) AS tax_year", "$where": f"parid='{bbl.id}' AND code='CHG'"},
        )
        value = str((rows[0] if rows else {}).get("tax_year") or "").strip()
        return int(value) if value.isdigit() else None

    def _rows(self, dataset: str, params: dict[str, str]) -> list[dict[str, Any]]:
        url = f"{OPEN_DATA_URL}/{dataset}.json?{urllib.parse.urlencode(params)}"
        try:
            payload = self._fetch(url)
        except (OSError, ValueError) as exc:
            raise OpenDataError(f"NYC Open Data could not be read: {type(exc).__name__}") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise OpenDataError(f"NYC Open Data answered with an error: {payload.get('message')}")
        if not isinstance(payload, list):
            raise OpenDataError("NYC Open Data answered without a list of rows.")
        return payload


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).date()
    except ValueError:
        return None
