# titlemcp-us-ny-tax

New York City property tax for TitleMCP, from the City's Department of Finance
(NYC Finance). The connector (`us-ny-nyc-dof-tax`, kind `tax_authority`) covers
the five boroughs: New York (Manhattan), Bronx, Kings (Brooklyn), Queens and
Richmond (Staten Island) counties.

It answers two tools:

- `property_tax_status_search`, the core tool, with the lot's BBL as the parcel;
- `nyc_property_tax_search`, this package's tool, from the order's lot (borough,
  block and lot) or BBL, its street address, or both.

Both return a `title_mcp.property_tax_status` record. Water and sewer are billed
by the Department of Environmental Protection and are not included.

## Sources

| Source | What it gives | Needs |
| --- | --- | --- |
| [NYC GeoSearch](https://geosearch.planninglabs.nyc/) | An address's tax lot (BBL) | Nothing |
| NYC Open Data [Property Charges Balance](https://data.cityofnewyork.us/d/scjx-j6np) | Every charge for the current periods: billed, collected, interest, discount and balance, as of a quarterly snapshot | Nothing |
| NYC Open Data [PLUTO](https://data.cityofnewyork.us/d/64uk-42ks) and [Condominium Units](https://data.cityofnewyork.us/d/eguu-7ie3) | Whether a lot is a condominium or a cooperative, and each condominium unit's own lot | Nothing |
| [Property Tax Public Access portal](https://a836-pts-access.nyc.gov/care/) | Today's open charges with interest and fees, "paid in full" when nothing is open, and the payment history | `TITLE_MCP_NYC_DOF_PORTAL_ENABLED=true`, and the City's permission |

**The portal is off by default.** Reading it from a server needs NYC Finance's
permission, and the portal asks each session to agree to its disclaimer, which
the client does. Until the permission is confirmed, leave it off. With it off,
answers come from the quarterly snapshot alone and say so.

The portal client sends only the borough, block and lot. It names itself as
TitleMCP in its user agent, makes one request at a time with a pause between
them (`TITLE_MCP_NYC_DOF_PORTAL_MIN_INTERVAL_SECONDS`, one second by default), and
stops at the first challenge, block or refusal instead of working around it.

## The order's lot first

Title orders usually carry the tax lot. In a sample of 30 New York City orders
from one title agency's SoftPro, 29 had the block and lot and all 30 the county.
Sections, parcel and tax map fields were empty, and none held a 10-digit BBL.
So a lot the order gives is used first, and GeoSearch only when needed:

- **The lot text as written.** The tool takes the borough, `block` and `lot` as
  the order has them. A lot followed by the lots it was made from, such as
  `12 (FKA Old Lots 7, 8)`, reads as lot 12. Two lots, or a lot it is "now known
  as", are refused, so each lot is looked up on its own.
- **It must be current.** The lot must be in PLUTO, be a condominium unit's own
  lot, or have been billed for the snapshot's fiscal year. A retired lot (merged
  or split away) can show nothing owed, so it is never read. With the order's
  address, the address's lot is read instead, with a warning naming both lots
  (`lot_source: address`). Without an address the answer is `lot_not_current`.
  One of the 30 orders had such a lot; its bills had stopped the spring before.
- **It must agree with the address.** PLUTO's address for the lot is compared
  first, at no extra cost. GeoSearch is asked only when that differs, since
  PLUTO keeps one address a lot, or when the lot has no PLUTO address (a
  condominium unit). If GeoSearch puts the address on another lot, the answer
  is `ambiguous` with both lots, and neither is read.
- **Condominiums.** A unit's own lot is used as given. A billing lot with the
  unit is matched to the unit's lot; without the unit, it is `needs_unit`.

`metadata.lot_source` and the resolution record's `lot_source` and `given_bbl`
say which lot was read and where it came from. On the 30 orders, 28 read the
order's lot, 1 the address's lot in place of a retired one, and 1 (no lot on
the order) the address's. All 30 matched the lot checked by hand, and GeoSearch
was needed for 6.

## From an address to a lot

With no lot on the order, GeoSearch finds it. GeoSearch answers every address with its nearest guess, always at the same
confidence, so the connector takes a lot only when GeoSearch has **exactly** the
house number, the same street and the same borough:

- **Order text.** A `PARCEL I:` label, a second address after `a/k/a`, the
  city, state and ZIP, and a unit (`Apt 5A`, `#5A`, `Unit 5A`, `PH B`) are read
  apart from the street address.
- **House number ranges.** `10-14 Main Street` outside Queens is tried as written,
  then at 10 and at 14. In Queens `123-45 Main Street` is one house number.
- **Several lots.** When the address fits more than one lot, the answer is
  `ambiguous` with each lot listed; none is chosen. Look the right one up by BBL.
- **No exact match.** The answer is `not_found`. The nearby address GeoSearch
  offered is not used.
- **Condominiums.** A condominium's billing lot (lots 7501 to 7599) carries the
  building's charges, not a unit's. With the unit, the connector finds the
  unit's own lot in NYC Finance's condominium unit table. Without it the answer
  is `needs_unit`; a unit not in the table is `unit_not_found`. The building's
  charges are never returned as the unit's.
- **Cooperatives.** A co-op is billed as one building. Its lot is read and the
  answer says it is the building's bill (`building_level`).

When no lot is read, `records[0]` is a `title_mcp.nyc_parcel_resolution` record
with the outcome, the candidate lots and the reason.

## What the answer says

- **Installments.** Each fiscal year (July 1 to June 30, named for the year it
  ends) lists its installments with due dates, what was billed and paid, the
  early-payment discount, interest, fees and the balance.
- **Other charges.** The other agencies' charges billed with the tax (business
  improvement districts, fire and building inspections, HPD and others) are
  listed apart, each with its due date, interest and fees.
- **Past due and upcoming.** `past_due_balance` is what is owed after its due
  date; `upcoming_balance` is owed but not yet due.
- **Payments.** `payments` lists each payment, newest first, with the day it was
  made, the due date it was credited to and what it paid. `last_payment_on` is
  the newest.
- **Dates.** `source.data_as_of` is the portal's "Data Current as of" date, or
  the snapshot's date when the portal is off.

**Nothing owed is `paid` only when the portal says the account is paid in
full.** From the snapshot alone, from a portal page that lists no charges
without saying so, or for a building's bill, nothing owed is `unknown` and
`total_balance` is left empty rather than zero.

When the portal and the snapshot disagree, the portal wins:
- a charge the snapshot had open that the portal no longer lists was paid since;
- a charge only the portal lists was billed after the snapshot.

## Install

```bash
python -m pip install -e packages/titlemcp
python -m pip install -e packages/jurisdictions/us/ny/tax
```

## Tests

```bash
python -m unittest discover -s packages/jurisdictions/us/ny/tax/tests -v
```

The tests use fixtures and no network. The portal pages are rebuilt from real
pages read in a 30-lot feasibility study: the markup is the portal's, but every
address, borough, block, lot, account and payment number is invented, on blocks
that don't exist, and every amount is rescaled with the totals recomputed. The
Empire State Building's pages and open data rows are kept as read; they are a
public example.
