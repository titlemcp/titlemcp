"""Address to lot, with the cases the 30-order feasibility sample turned up.

Every street, house number and lot here is invented, except the public example
of 350 Fifth Avenue, whose GeoSearch answer is kept as returned.
"""

from __future__ import annotations

import unittest
from datetime import date

from nyc_fakes import FakeGeoSearch, FakeOpenData, feature, fixture, pluto_rows
from titlemcp_us_ny_tax.bbl import Borough, parse_bbl
from titlemcp_us_ny_tax.resolver import AddressResolver, LotSource, ResolutionOutcome

TODAY = date(2026, 12, 30)


def resolver(
    answers=None, *, geo_fail=False, open_data=None
) -> tuple[AddressResolver, FakeGeoSearch]:
    geo = FakeGeoSearch(answers, fail=geo_fail)
    data = open_data or FakeOpenData(
        pluto=pluto_rows(), units=fixture("open_data/condo_units.json")
    )
    return AddressResolver(geosearch=geo.client(), open_data=data.client()), geo


class ExactMatchTests(unittest.TestCase):
    def test_the_lot_at_exactly_the_address_is_taken(self) -> None:
        r, _ = resolver(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )

        resolution = r.resolve("100 Sample St, Brooklyn, NY 11201")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "3999910012")
        self.assertEqual(resolution.borough, "Brooklyn")

    def test_the_nearest_other_house_number_is_never_taken(self) -> None:
        # GeoSearch's fallback: the next building, at the same confidence.
        r, _ = resolver(
            {"102 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Brooklyn", "3999910012")]}
        )

        resolution = r.resolve("102 Sample Street", borough=Borough.BROOKLYN)

        self.assertIs(resolution.outcome, ResolutionOutcome.NOT_FOUND)
        self.assertIsNone(resolution.bbl)
        self.assertTrue(any("nearest" in note for note in resolution.notes))

    def test_the_same_number_on_another_street_is_never_taken(self) -> None:
        r, _ = resolver(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE AVENUE", "Brooklyn", "3999910099")]}
        )

        self.assertIs(r.resolve("100 Sample Street, Brooklyn").outcome, ResolutionOutcome.NOT_FOUND)

    def test_another_borough_is_never_taken(self) -> None:
        r, _ = resolver(
            {"100 SAMPLE STREET": [feature("100", "SAMPLE STREET", "Queens", "4999910012")]}
        )

        self.assertIs(r.resolve("100 Sample Street, Brooklyn").outcome, ResolutionOutcome.NOT_FOUND)

    def test_the_public_example_needs_its_borough(self) -> None:
        # GeoSearch's real answer for "350 5th Avenue": one lot in Manhattan, one in Brooklyn.
        esb = fixture("geosearch/esb.json")["features"]
        r, _ = resolver({"350 5 AVENUE": esb})

        without = r.resolve("350 5 Avenue")
        manhattan = r.resolve("350 5 Avenue", borough=Borough.MANHATTAN)

        self.assertIs(without.outcome, ResolutionOutcome.AMBIGUOUS)
        self.assertEqual({c.bbl for c in without.candidates}, {"1008350041", "3009810111"})
        self.assertIs(manhattan.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(manhattan.bbl, "1008350041")


class OrderTextTests(unittest.TestCase):
    """The five study addresses first matched to another house number, now read right."""

    def test_a_parcel_label_is_read_past(self) -> None:
        r, geo = resolver(
            {"2100 EXAMPLE AVENUE": [feature("2100", "EXAMPLE AVENUE", "Bronx", "2999920034")]}
        )

        resolution = r.resolve("PARCEL I: 2100 Example Avenue", borough=Borough.BRONX)

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(geo.queries, ["2100 EXAMPLE AVENUE, Bronx"])

    def test_a_range_on_one_lot_resolves_through_its_ends(self) -> None:
        r, _ = resolver(
            {
                "1001 EXAMPLE AVENUE": [feature("1001", "EXAMPLE AVENUE", "Bronx", "2999920034")],
                "1005 EXAMPLE AVENUE": [feature("1005", "EXAMPLE AVENUE", "Bronx", "2999920034")],
            }
        )

        resolution = r.resolve("1001-1005 Example Ave", borough=Borough.BRONX)

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "2999920034")

    def test_a_range_over_two_lots_is_ambiguous(self) -> None:
        r, _ = resolver(
            {
                "1001 EXAMPLE AVENUE": [feature("1001", "EXAMPLE AVENUE", "Bronx", "2999920034")],
                "1005 EXAMPLE AVENUE": [feature("1005", "EXAMPLE AVENUE", "Bronx", "2999920035")],
            }
        )

        resolution = r.resolve("1001-1005 Example Ave", borough=Borough.BRONX)

        self.assertIs(resolution.outcome, ResolutionOutcome.AMBIGUOUS)
        self.assertIsNone(resolution.bbl)
        self.assertEqual(len(resolution.candidates), 2)

    def test_an_also_known_as_address_on_the_same_lot_resolves(self) -> None:
        r, _ = resolver(
            {
                "12-14 2 PLACE": [feature("12-14", "2 PLACE", "Brooklyn", "3999910012")],
                "16 2 PLACE": [feature("16", "2 PLACE", "Brooklyn", "3999910012")],
            }
        )

        resolution = r.resolve(
            "PARCEL I: 12-14 2nd Place, a/k/a 16 2nd Place", borough=Borough.BROOKLYN
        )

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)

    def test_a_queens_house_number_is_matched_whole(self) -> None:
        r, geo = resolver(
            {
                "123-45 PLACEHOLDER ROAD": [
                    feature("123-45", "PLACEHOLDER ROAD", "Queens", "4999930056")
                ]
            }
        )

        resolution = r.resolve("123-45 Placeholder Rd, Queens, NY 11375")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(geo.queries, ["123-45 PLACEHOLDER RD, Queens"])

    def test_text_that_isnt_an_address_is_unreadable(self) -> None:
        r, geo = resolver()

        self.assertIs(
            r.resolve("Vacant land on Fiction Plaza").outcome, ResolutionOutcome.UNREADABLE
        )
        self.assertEqual(geo.queries, [])


class UnitTests(unittest.TestCase):
    CONDO = {"400 FICTION PLAZA": [feature("400", "FICTION PLAZA", "Manhattan", "1999957501")]}

    def test_a_condominium_unit_is_matched_to_its_own_lot(self) -> None:
        r, _ = resolver(self.CONDO)

        resolution = r.resolve("400 Fiction Plaza, Apt 1-A, New York, NY 10001")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "1999951001")
        self.assertEqual(resolution.condo_billing_bbl, "1999957501")
        self.assertEqual(resolution.unit, "1A")

    def test_a_penthouse_designation_matches_however_written(self) -> None:
        r, _ = resolver(self.CONDO)

        self.assertEqual(
            r.resolve("400 Fiction Plaza PH A", borough=Borough.MANHATTAN).bbl, "1999951003"
        )

    def test_a_condominium_without_a_unit_needs_one(self) -> None:
        r, _ = resolver(self.CONDO)

        resolution = r.resolve("400 Fiction Plaza", borough=Borough.MANHATTAN)

        self.assertIs(resolution.outcome, ResolutionOutcome.NEEDS_UNIT)
        self.assertIsNone(resolution.bbl)
        self.assertEqual(resolution.condo_billing_bbl, "1999957501")

    def test_a_unit_not_in_the_table_is_not_replaced_by_the_building(self) -> None:
        r, _ = resolver(self.CONDO)

        resolution = r.resolve("400 Fiction Plaza Apt 9Z", borough=Borough.MANHATTAN)

        self.assertIs(resolution.outcome, ResolutionOutcome.UNIT_NOT_FOUND)
        self.assertIsNone(resolution.bbl)
        self.assertTrue(any("building's charges aren't used" in note for note in resolution.notes))

    def test_a_cooperative_is_the_buildings_bill(self) -> None:
        r, _ = resolver(
            {
                "500 INVENTED BOULEVARD": [
                    feature("500", "INVENTED BOULEVARD", "Bronx", "2999960001")
                ]
            }
        )

        resolution = r.resolve("500 Invented Blvd Apt 4C", borough=Borough.BRONX)

        self.assertIs(resolution.outcome, ResolutionOutcome.BUILDING_LEVEL)
        self.assertEqual(resolution.bbl, "2999960001")
        self.assertTrue(any("cooperative" in note for note in resolution.notes))

    def test_a_unit_in_a_building_that_isnt_a_condominium_keeps_the_lot(self) -> None:
        r, _ = resolver(
            {"600 NOTREAL STREET": [feature("600", "NOTREAL STREET", "Brooklyn", "3999970001")]}
        )

        resolution = r.resolve("600 Notreal St #2", borough=Borough.BROOKLYN)

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "3999970001")


def order_resolver(answers=None, *, geo_fail=False, history=None, charges=None):
    geo = FakeGeoSearch(answers, fail=geo_fail)
    data = FakeOpenData(
        pluto=pluto_rows(),
        units=fixture("open_data/condo_units.json"),
        charges=charges or {},
        history=history or {},
    )
    return (
        AddressResolver(geosearch=geo.client(), open_data=data.client(), today=lambda: TODAY),
        geo,
    )


def bills(lot: str, *tax_years: int) -> list[dict[str, str]]:
    return [{"parid": lot, "code": "CHG", "taxyear": str(year)} for year in tax_years]


class OrderLotTests(unittest.TestCase):
    """The lot an order gives is used first, once checked; GeoSearch is the fallback.

    The cases are the ones a title agency's orders showed: block and lot filled
    and right (28 of 30), a lot since retired (1), and no lot at all (1).
    """

    RENTAL = parse_bbl("3999970001")

    def test_a_current_lot_at_plutos_address_needs_no_geosearch(self) -> None:
        r, geo = order_resolver()

        resolution = r.resolve_lot(self.RENTAL, address="600 Notreal St, Brooklyn, NY 11201")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "3999970001")
        self.assertIs(resolution.lot_source, LotSource.ORDER)
        self.assertEqual(resolution.given_bbl, "3999970001")
        self.assertEqual(geo.queries, [])

    def test_a_lot_without_an_address_is_used_once_current(self) -> None:
        r, geo = order_resolver()

        resolution = r.resolve_lot(self.RENTAL)

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(geo.queries, [])

    def test_another_address_of_the_lot_is_confirmed_by_geosearch(self) -> None:
        # PLUTO keeps one address a lot; a corner building has others.
        r, geo = order_resolver(
            {"2 OTHERSIDE AVENUE": [feature("2", "OTHERSIDE AVENUE", "Brooklyn", "3999970001")]}
        )

        resolution = r.resolve_lot(self.RENTAL, address="2 Otherside Ave")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertIs(resolution.lot_source, LotSource.ORDER)
        self.assertEqual(len(geo.queries), 1)

    def test_an_address_on_another_lot_is_a_conflict_and_neither_is_read(self) -> None:
        r, _ = order_resolver(
            {"700 ELSEWHERE STREET": [feature("700", "ELSEWHERE STREET", "Brooklyn", "3999980002")]}
        )

        resolution = r.resolve_lot(self.RENTAL, address="700 Elsewhere Street")

        self.assertIs(resolution.outcome, ResolutionOutcome.AMBIGUOUS)
        self.assertIsNone(resolution.bbl)
        self.assertEqual(
            [(c.bbl, c.source) for c in resolution.candidates],
            [("3999970001", LotSource.ORDER), ("3999980002", LotSource.ADDRESS)],
        )

    def test_a_retired_lot_is_replaced_by_the_addresss_lot_and_says_so(self) -> None:
        # Billed through fiscal 2026, gone from PLUTO: merged into the lot beside it.
        retired = parse_bbl("3999970002")
        r, _ = order_resolver(
            {"600 NOTREAL STREET": [feature("600", "NOTREAL STREET", "Brooklyn", "3999970001")]},
            history={"3999970002": bills("3999970002", 2025, 2026)},
        )

        resolution = r.resolve_lot(retired, address="600 Notreal Street")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "3999970001")
        self.assertIs(resolution.lot_source, LotSource.ADDRESS)
        self.assertEqual(resolution.given_bbl, "3999970002")
        self.assertIn("isn't a current tax lot", resolution.notes[0])
        self.assertIn("same property", resolution.notes[0])

    def test_a_retired_lot_without_an_address_is_not_read(self) -> None:
        retired = parse_bbl("3999970002")
        r, _ = order_resolver(history={"3999970002": bills("3999970002", 2026)})

        resolution = r.resolve_lot(retired)

        self.assertIs(resolution.outcome, ResolutionOutcome.LOT_NOT_CURRENT)
        self.assertIsNone(resolution.bbl)

    def test_a_new_lot_billed_this_year_is_current_before_pluto_has_it(self) -> None:
        new = parse_bbl("3999970003")
        r, _ = order_resolver(history={"3999970003": bills("3999970003", 2027)})

        resolution = r.resolve_lot(new)

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertTrue(any("isn't in PLUTO yet" in note for note in resolution.notes))

    def test_a_unit_lot_is_confirmed_by_its_buildings_address(self) -> None:
        r, _ = order_resolver(UnitTests.CONDO)

        resolution = r.resolve_lot(parse_bbl("1999951001"), address="400 Fiction Plaza, Apt 1A")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "1999951001")
        self.assertIs(resolution.lot_source, LotSource.ORDER)

    def test_a_billing_lot_with_the_unit_reads_the_units_lot(self) -> None:
        r, geo = order_resolver()

        resolution = r.resolve_lot(
            parse_bbl("1999957501"), address="400 Fiction Plaza", unit="PH A"
        )

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertEqual(resolution.bbl, "1999951003")
        self.assertEqual(resolution.condo_billing_bbl, "1999957501")
        self.assertEqual(geo.queries, [])

    def test_a_billing_lot_on_an_order_without_the_unit_needs_it(self) -> None:
        r, _ = order_resolver()

        resolution = r.resolve_lot(parse_bbl("1999957501"), address="400 Fiction Plaza")

        self.assertIs(resolution.outcome, ResolutionOutcome.NEEDS_UNIT)
        self.assertIsNone(resolution.bbl)

    def test_geosearch_down_leaves_a_current_lot_in_use_and_says_so(self) -> None:
        r, _ = order_resolver(geo_fail=True)

        resolution = r.resolve_lot(self.RENTAL, address="2 Otherside Ave")

        self.assertIs(resolution.outcome, ResolutionOutcome.RESOLVED)
        self.assertTrue(any("wasn't compared" in note for note in resolution.notes))

    def test_without_a_snapshot_date_the_fiscal_year_is_todays(self) -> None:
        geo = FakeGeoSearch()
        data = FakeOpenData(extract=None, history={"3999970002": bills("3999970002", 2026)})
        r = AddressResolver(geosearch=geo.client(), open_data=data.client(), today=lambda: TODAY)

        # December 2026 is in fiscal 2027, so a lot last billed for 2026 is retired.
        self.assertIs(
            r.resolve_lot(parse_bbl("3999970002")).outcome, ResolutionOutcome.LOT_NOT_CURRENT
        )

    def test_open_data_down_checks_nothing(self) -> None:
        geo = FakeGeoSearch()
        r = AddressResolver(geosearch=geo.client(), open_data=FakeOpenData(fail=True).client())

        resolution = r.resolve_lot(self.RENTAL, address="600 Notreal Street")

        self.assertIs(resolution.outcome, ResolutionOutcome.UNAVAILABLE)
        self.assertIsNone(resolution.bbl)


class UnavailableTests(unittest.TestCase):
    def test_geosearch_down_is_unavailable_not_not_found(self) -> None:
        r, _ = resolver(geo_fail=True)

        self.assertIs(r.resolve("100 Sample St, Brooklyn").outcome, ResolutionOutcome.UNAVAILABLE)

    def test_open_data_down_leaves_a_condominium_unresolved(self) -> None:
        r, _ = resolver(UnitTests.CONDO, open_data=FakeOpenData(fail=True))

        resolution = r.resolve("400 Fiction Plaza Apt 1A", borough=Borough.MANHATTAN)

        self.assertIs(resolution.outcome, ResolutionOutcome.UNAVAILABLE)
        self.assertIsNone(resolution.bbl)


if __name__ == "__main__":
    unittest.main()
