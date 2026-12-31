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

Lists are read page by page until the last, so a large condominium or a lot with
many charges is never cut short without saying so.

Both clients block; the connector runs them in a thread. ``fetch`` lets tests
answer from fixtures. Every client shares one ``SourceGate`` per service.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date, datetime
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError

from pydantic import BaseModel, ConfigDict

from titlemcp_us_ny_tax.bbl import Bbl, Borough, borough_from_name
from titlemcp_us_ny_tax.gate import SourceBusy, SourceGate, SourcePaused, retry_after_seconds

USER_AGENT = "titlemcp-us-ny-tax (+https://github.com/titlemcp/titlemcp)"
GEOSEARCH_URL = "https://geosearch.planninglabs.nyc/v2/search"
OPEN_DATA_URL = "https://data.cityofnewyork.us/resource"
CHARGES_DATASET = "scjx-j6np"
PLUTO_DATASET = "64uk-42ks"
CONDO_UNITS_DATASET = "eguu-7ie3"
CHARGES_DATASET_URL = f"https://data.cityofnewyork.us/d/{CHARGES_DATASET}"
#: How long the snapshot's extract date is trusted before it is read again.
EXTRACT_DATE_SECONDS = 3600
#: Rows asked for at a time, and the most pages read before giving up.
PAGE_ROWS = 5000
MAX_PAGES = 10

_OPEN_DATA_GATE = SourceGate(concurrency=4, cooldown_seconds=60.0)
_GEOSEARCH_GATE = SourceGate(concurrency=4, cooldown_seconds=60.0)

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


def _ask(gate: SourceGate, fetch: Fetch, url: str, service: str) -> Any:
    try:
        with gate.turn():
            try:
                payload = fetch(url)
            except HTTPError as exc:
                retry_after = retry_after_seconds(exc.headers)
                if exc.code in (401, 403, 429) or retry_after is not None:
                    gate.pause(max(retry_after or 0.0, gate.cooldown_seconds))
                else:
                    gate.failed()
                raise OpenDataError(f"{service} answered HTTP {exc.code}.") from exc
            except (OSError, HTTPException, ValueError) as exc:
                gate.failed()
                raise OpenDataError(f"{service} could not be read: {type(exc).__name__}") from exc
            gate.succeeded()
            return payload
    except (SourcePaused, SourceBusy) as exc:
        raise OpenDataError(f"{service} wasn't asked. {exc}") from exc


class GeoSearchClient:
    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        fetch: Fetch | None = None,
        gate: SourceGate | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._gate = gate or (SourceGate() if fetch else _GEOSEARCH_GATE)
        self._fetch = fetch or (lambda url: _get_json(url, self.timeout_seconds))

    def search(self, text: str, *, size: int = 10) -> list[GeoCandidate]:
        url = f"{GEOSEARCH_URL}?{urllib.parse.urlencode({'text': text, 'size': size})}"
        payload = _ask(self._gate, self._fetch, url, "GeoSearch")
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
        gate: SourceGate | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._gate = gate or (SourceGate() if fetch else _OPEN_DATA_GATE)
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
        rows = self._all_rows(
            CHARGES_DATASET,
            {"$where": f"parid='{bbl.id}' AND extractdt='{extract.isoformat()}T00:00:00.000'"},
        )
        if any(str(row.get("parid")) != bbl.id for row in rows):
            raise OpenDataError("NYC Open Data answered with another lot's charges.")
        return rows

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
        return self._all_rows(
            CONDO_UNITS_DATASET,
            {
                "$select": "condo_base_boro,condo_number,unit_bbl,unit_block,unit_lot,"
                "unit_designation,effective_tax_year",
                "$where": (
                    f"condo_base_boro='{int(borough)}' AND condo_number='{int(condo_number)}'"
                ),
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
        """The newest fiscal year NYC Finance has billed the lot property tax for.

        ``prioryear`` is the year a charge is for. ``taxyear`` is the year of the
        bill it was on, which is the current one for old unpaid tax too."""
        rows = self._rows(
            CHARGES_DATASET,
            {"$select": "max(prioryear) AS tax_year", "$where": f"parid='{bbl.id}' AND code='CHG'"},
        )
        value = str((rows[0] if rows else {}).get("tax_year") or "").strip()
        return int(value) if value.isdigit() else None

    def _rows(self, dataset: str, params: dict[str, str]) -> list[dict[str, Any]]:
        url = f"{OPEN_DATA_URL}/{dataset}.json?{urllib.parse.urlencode(params)}"
        payload = _ask(self._gate, self._fetch, url, "NYC Open Data")
        if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
            raise OpenDataError("NYC Open Data answered without a list of rows.")
        return payload

    def _all_rows(self, dataset: str, params: dict[str, str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for page in range(MAX_PAGES):
            found = self._rows(
                dataset,
                {
                    **params,
                    "$order": ":id",
                    "$limit": str(PAGE_ROWS),
                    "$offset": str(page * PAGE_ROWS),
                },
            )
            rows.extend(found)
            if len(found) < PAGE_ROWS:
                return rows
        raise OpenDataError("NYC Open Data has more rows than can be read; none were used.")


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).date()
    except ValueError:
        return None
