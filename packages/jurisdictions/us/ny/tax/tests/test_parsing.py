from __future__ import annotations

import unittest

from titlemcp_us_ny_tax.address import (
    house_number_candidates,
    normalize_unit,
    same_house_number,
    same_street,
    split_address,
    street_key,
)
from titlemcp_us_ny_tax.bbl import Borough, borough_from_name, parse_bbl, parse_order_lot


class BblTests(unittest.TestCase):
    def test_the_usual_written_forms_are_read(self) -> None:
        for written in (
            "1008350041",
            "1-00835-0041",
            "1/835/41",
            "1 835 41",
            "Manhattan block 835 lot 41",
            "MN 835/41",
            "Block 835, Lot 41, New York County",
            "BBL 1-835-41",
        ):
            with self.subTest(written=written):
                bbl = parse_bbl(written)
                self.assertIsNotNone(bbl)
                assert bbl is not None
                self.assertEqual(bbl.id, "1008350041")

    def test_what_cant_be_read_for_certain_is_refused(self) -> None:
        for written in (
            "",
            "835 41",  # no borough
            "6-00835-0041",  # no sixth borough
            "Brooklyn 1-835-41",  # the borough disagrees with the digit
            "100835004",  # nine digits
            "Manhattan block 835",  # no lot
            "350 5th Avenue",  # an address, not a BBL
        ):
            with self.subTest(written=written):
                self.assertIsNone(parse_bbl(written))

    def test_a_condominium_billing_lot_is_recognized(self) -> None:
        self.assertTrue(parse_bbl("1-99995-7501").is_condo_billing_lot)
        self.assertFalse(parse_bbl("1-99995-1001").is_condo_billing_lot)

    def test_boroughs_are_named_by_county_borough_or_code(self) -> None:
        self.assertIs(borough_from_name("Kings County"), Borough.BROOKLYN)
        self.assertIs(borough_from_name("kings"), Borough.BROOKLYN)
        self.assertIs(borough_from_name("Richmond"), Borough.STATEN_ISLAND)
        self.assertIs(borough_from_name("The Bronx"), Borough.BRONX)
        self.assertIs(borough_from_name("4"), Borough.QUEENS)
        self.assertIsNone(borough_from_name("Westchester"))


class AddressTests(unittest.TestCase):
    """The address shapes the 30-order feasibility sample turned up, with invented streets."""

    def test_a_plain_address_with_city_state_and_zip(self) -> None:
        parts = split_address("100 Sample Street, Brooklyn, NY 11201")

        [address] = parts.addresses
        self.assertEqual((address.house_number, address.street), ("100", "SAMPLE STREET"))
        self.assertIs(parts.borough, Borough.BROOKLYN)
        self.assertEqual(address.house_numbers, ["100"])

    def test_a_parcel_label_is_set_aside(self) -> None:
        parts = split_address("PARCEL I: 2100 Example Avenue")

        [address] = parts.addresses
        self.assertEqual((address.house_number, address.street), ("2100", "EXAMPLE AVENUE"))
        self.assertTrue(any("label" in note for note in parts.notes))

    def test_an_also_known_as_address_is_looked_up_too(self) -> None:
        parts = split_address("PARCEL I: 12-14 2nd Place, a/k/a 16 2nd Place")

        self.assertEqual([a.house_number for a in parts.addresses], ["12-14", "16"])
        self.assertEqual(parts.addresses[0].house_numbers, ["12-14", "12", "14"])

    def test_a_house_number_range_is_tried_whole_then_at_each_end(self) -> None:
        self.assertEqual(
            house_number_candidates("1001-1005", Borough.BRONX), ["1001-1005", "1001", "1005"]
        )
        self.assertEqual(house_number_candidates("101-103", None), ["101-103", "101", "103"])

    def test_a_queens_hyphenated_house_number_is_one_number(self) -> None:
        parts = split_address("123-45 Placeholder Road, Queens, NY 11375")

        [address] = parts.addresses
        self.assertIs(parts.borough, Borough.QUEENS)
        self.assertEqual(address.house_numbers, ["123-45"])

    def test_the_unit_is_read_apart_from_the_street(self) -> None:
        for written, unit in (
            ("400 Fiction Plaza Apt 1A", "1A"),
            ("400 Fiction Plaza, Apt. 1-A", "1A"),
            ("400 Fiction Plaza #1A", "1A"),
            ("400 Fiction Plaza Unit 1A, New York, NY 10001", "1A"),
            ("400 Fiction Plaza PH A", "PHA"),
        ):
            with self.subTest(written=written):
                parts = split_address(written)
                self.assertEqual(parts.unit, unit)
                self.assertEqual(parts.addresses[0].street, "FICTION PLAZA")

    def test_a_unit_given_apart_wins_and_is_normalized(self) -> None:
        parts = split_address("400 Fiction Plaza Apt 2B", unit="Apt. 1-a")

        self.assertEqual(parts.unit, "1A")
        self.assertEqual(normalize_unit("#ph-a"), "PHA")

    def test_text_without_a_house_number_reads_as_no_address(self) -> None:
        self.assertEqual(split_address("Fiction Plaza").addresses, [])
        self.assertEqual(split_address("").addresses, [])


class StreetTests(unittest.TestCase):
    def test_abbreviations_ordinals_and_suffixes_compare_equal(self) -> None:
        self.assertEqual(street_key("5th Ave"), street_key("5 AVENUE"))
        self.assertEqual(street_key("Fifth Avenue"), street_key("5 AVENUE"))
        self.assertEqual(street_key("W 23rd St"), street_key("WEST 23 STREET"))
        self.assertEqual(street_key("St Marks Pl"), ("SAINT", "MARKS", "PLACE"))
        self.assertTrue(same_street("Exampleway", "EXAMPLEWAY"))
        self.assertTrue(same_street("Sample", "SAMPLE STREET"))

    def test_a_different_street_is_not_the_same(self) -> None:
        self.assertFalse(same_street("5 Avenue", "5 STREET"))
        self.assertFalse(same_street("East 10 Street", "WEST 10 STREET"))
        self.assertFalse(same_street("Sample Street", "SAMPLE AVENUE"))

    def test_house_numbers_compare_as_written(self) -> None:
        self.assertTrue(same_house_number("123-45", "123-45"))
        self.assertTrue(same_house_number("350", "350"))
        self.assertFalse(same_house_number("350", "350A"))
        self.assertFalse(same_house_number("350", None))


class OrderLotTextTests(unittest.TestCase):
    def test_the_current_lot_is_read_past_its_former_lots(self) -> None:
        # The forms a title agency's orders use, numbers changed.
        for text in (
            "12",
            "Lot 12",
            "12 (FKA Old Lots 7, 8, 9, 10, 11)",
            "12 (FKA p/o Old Lot 7)",
            "12 (FKA p/o Lot 7, Lot 8, Lot 9, p/o Lot 10)",
            "12 (f/k/a lot 7)",
            "12 (formerly part of lot 7)",
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_order_lot(text), 12)

    def test_anything_that_could_be_read_two_ways_is_refused(self) -> None:
        for text in (
            "",
            None,
            "12 & 13",
            "12, 13",
            "12-13",
            "12 (now known as lot 7)",
            "12 (n/k/a lot 7)",
            "12 (a/k/a lot 7)",
            "p/o 12",
            "12345",
            "0",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_order_lot(text))


if __name__ == "__main__":
    unittest.main()
