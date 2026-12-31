"""Fakes for GeoSearch and NYC Open Data, answering from fixtures. No network."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from titlemcp_us_ny_tax.address import street_key
from titlemcp_us_ny_tax.clients import GeoSearchClient, OpenDataClient
from titlemcp_us_ny_tax.portal import PortalAccount, PortalClient, PortalError

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SNAPSHOT_DATE = date(2026, 11, 15)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def feature(house_number: str, street: str, borough: str, bbl: str) -> dict[str, Any]:
    """A GeoSearch feature, in the shape of fixtures/geosearch/esb.json."""
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-73.9, 40.7]},
        "properties": {
            "housenumber": house_number,
            "street": street,
            "borough": borough,
            "confidence": 0.8,
            "match_type": "fallback",
            "label": f"{house_number} {street}, {borough}, NY, USA",
            "addendum": {"pad": {"bbl": bbl}},
        },
    }


class FakeGeoSearch:
    """Answers a query by the house number and street it starts with."""

    def __init__(
        self, answers: dict[str, list[dict[str, Any]]] | None = None, *, fail: bool = False
    ):
        # Keyed the way GeoSearch reads an address: "5th Ave" and "5 AVENUE" are one street.
        self.answers = {_key(text): features for text, features in (answers or {}).items()}
        self.fail = fail
        self.queries: list[str] = []

    def __call__(self, url: str) -> dict[str, Any]:
        text = parse_qs(urlparse(url).query)["text"][0]
        self.queries.append(text)
        if self.fail:
            raise OSError("GeoSearch is down")
        return {"type": "FeatureCollection", "features": self.answers.get(_key(text), [])}

    def client(self) -> GeoSearchClient:
        return GeoSearchClient(fetch=self)


class FakeOpenData:
    """Answers Socrata queries from fixtures, by dataset and the lot asked for."""

    def __init__(
        self,
        *,
        charges: dict[str, list[dict[str, Any]]] | None = None,
        pluto: dict[str, dict[str, Any]] | None = None,
        units: list[dict[str, Any]] | None = None,
        extract: date | None = SNAPSHOT_DATE,
        history: dict[str, list[dict[str, Any]]] | None = None,
        fail: bool = False,
    ) -> None:
        self.charges = charges or {}
        # Bills from older snapshots, which only the tax-year question sees.
        self.history = history or {}
        self.pluto = pluto or {}
        self.units = units or []
        self.extract = extract
        self.fail = fail
        self.urls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.urls.append(url)
        if self.fail:
            raise OSError("Open data is down")
        params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        where = params.get("$where", "")
        if "scjx-j6np" in url:
            if "max(extractdt)" in params.get("$select", ""):
                value = f"{self.extract.isoformat()}T00:00:00.000" if self.extract else None
                return [{"extract": value}] if value else [{}]
            lot = where.split("parid='")[1].split("'")[0]
            if "max(prioryear)" in params.get("$select", ""):
                years = [
                    int(_charge_year(row))
                    for row in self.charges.get(lot, []) + self.history.get(lot, [])
                    if row.get("code") == "CHG" and _charge_year(row).isdigit()
                ]
                return [{"tax_year": str(max(years))}] if years else [{}]
            rows = [{"parid": lot, **row} for row in self.charges.get(lot, [])]
            return _page(rows, params)
        if "64uk-42ks" in url:
            lot = where.split("bbl='")[1].split("'")[0]
            return [self.pluto[lot]] if lot in self.pluto else []
        if "eguu-7ie3" in url and "unit_bbl='" in where:
            lot = where.split("unit_bbl='")[1].split("'")[0]
            return [u for u in self.units if u["unit_bbl"].split(".")[0] == lot][:1]
        if "eguu-7ie3" in url:
            number = where.split("condo_number='")[1].split("'")[0]
            return _page([u for u in self.units if u["condo_number"] == number], params)
        raise AssertionError(f"unexpected dataset in {url}")

    def client(self) -> OpenDataClient:
        return OpenDataClient(fetch=self)


def _charge_year(row: dict[str, Any]) -> str:
    return str(row.get("prioryear") or row.get("taxyear") or "")


def _page(rows: list[dict[str, Any]], params: dict[str, str]) -> list[dict[str, Any]]:
    """The rows Socrata would send: 1,000 unless asked for more, from the offset."""
    start = int(params.get("$offset", 0))
    return rows[start : start + int(params.get("$limit", 1000))]


class FakePortal(PortalClient):
    """Returns a prepared account, or raises, and counts lookups."""

    def __init__(self, account: PortalAccount | None = None, *, error: PortalError | None = None):
        super().__init__(opener=object())
        self._account = account
        self._error = error
        self.lookups = 0

    def account(self, bbl):  # type: ignore[override]
        self.lookups += 1
        if self._error:
            raise self._error
        assert self._account is not None
        return self._account


def pluto_rows() -> dict[str, dict[str, Any]]:
    rows = fixture("open_data/pluto.json")
    found = {row["bbl"].split(".")[0]: row for group in rows.values() for row in group}
    # The study's lot with only an agency charge: a vacant lot, current in PLUTO.
    found["5999940078"] = {"bbl": "5999940078.00000000", "bldgclass": "V0", "unitsres": "0"}
    return found


def _key(text: str) -> tuple[str, ...]:
    number, _, street = text.split(",")[0].strip().upper().partition(" ")
    return (number, *street_key(street))
