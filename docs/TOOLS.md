# Tool Reference

This page describes the MCP tools exposed by the current core server and the
first-party Franklin County package.

## Source Lookup Tools

### `hoa_contact_search`

Searches Google through SerpAPI for HOA contact information by association name
and optional state. The connector first looks for the likely official HOA
domain, then runs a second contact search restricted with `site:<domain>` when a
domain is found.

Input:

```json
{
  "hoa_name": "Example Woods HOA",
  "state": "Ohio"
}
```

Returns a canonical `title_mcp.hoa_contact_search` record with candidate HOA
contacts, websites, addresses, phone numbers, and email addresses when available
from the search result snippets or place panels. Raw candidate evidence is
preserved under each candidate and SerpAPI metadata is preserved under
`source_specific.serpapi`.

Configuration: `TITLE_MCP_SERPAPI_API_KEY`.

### `parcel_lookup`

Looks up parcel data by address.

Input:

```json
{
  "address": "100 Example Ave, Columbus, OH"
}
```

Returns a canonical `title_mcp.parcel_record`.

Useful fields:

- `identifiers.parcel_number`
- `site.address`
- `ownership.owners`
- `land_use.use_code`
- `valuation.total_value`
- `building.year_built`
- `geography.geometry`

Configuration: parcel provider credentials/proxy settings.

### `pacer_bankruptcy_search`

Searches PACER Case Locator bankruptcy party records for a person or business.

Person input:

```json
{
  "first_name": "John",
  "last_name": "Smith",
  "ssn4": "1234"
}
```

Business input:

```json
{
  "business_name": "Example Holdings LLC"
}
```

Returns `title_mcp.pacer_bankruptcy_search` records with redacted tax identifiers,
case rows, and a deterministic title-officer review flag.

Configuration:

- `TITLE_MCP_PACER_USERNAME`
- `TITLE_MCP_PACER_PASSWORD`
- `TITLE_MCP_PACER_CLIENT_CODE`
- `TITLE_MCP_PACER_QA_MODE`

Production PACER searches may be billable. Use QA credentials and
`TITLE_MCP_PACER_QA_MODE=true` for non-billable testing.

A caller can search under its own PACER account by sending `X-PACER-Username` and
`X-PACER-Password` (and `X-PACER-Client-Code`) with the request; see
[PACER](CONFIGURATION.md#pacer).

### `ofac_screen_parties`

Screens people and companies against OFAC's sanctions lists (the PATRIOT/OFAC
search a title file needs): the Specially Designated Nationals list and the
consolidated non-SDN lists, downloaded from Treasury's Sanctions List Service.

Input:

```json
{
  "parties": [
    {"name": "Jane Buyer", "party_type": "individual", "role": "buyer"},
    {"name": "Example Holdings LLC", "party_type": "entity", "role": "seller"}
  ],
  "changes_only": false
}
```

`party_type` is `individual`, `entity` or `unknown`; `date_of_birth` is optional and
is used to corroborate or discount a candidate (only its year is echoed back).

Returns a `title_mcp.ofac_screening` record: for each party an outcome
(`potential_match`, `likely_false_positive` or `no_match`) and its candidates, each
with the listed and matched names, the score and the reasons for it. Citations name
each list's publication date, entry count and file hash. Nothing is cleared
automatically: a potential match needs a person's review.

How matching keeps false alarms down without missing real matches:

- every listed name and alias is indexed by its words, their sounds-alike keys and
  character trigrams, with transliteration variants unified (MOHAMED and MUHAMMAD);
- words are aligned to words, tolerating reordering, initials, missing middle names
  and joined names;
- each word is weighted by how common it is in the United States (U.S. Census name
  frequencies), so "John Smith" partly matching a listed name stays quiet while a
  rare surname matching counts;
- an alias OFAC flags as weak cannot be a potential match by itself;
- a person never matches a vessel, aircraft or company, and generic company words
  ("Global", "Trading", "Holdings") weigh little; a company name made only of such
  words, or with one distinctive word that matches loosely, is not an alert;
- typos are expected: a swap of two letters costs one edit, and a mistyped
  transliteration (MOAHMED) or legal form (LIMITDE) is still recognised;
- matching only part of a longer listed name needs an exact, rare word;
- a date of birth that agrees corroborates; one that differs discounts.

Every party also carries a `receipt`, for clears as much as for alerts: the words
it was searched as, spellings unified (MOHAMED->MUHAMMAD), the sound keys looked up,
how many listed names each index proposed, how many were compared out of the list's
total, the nearest listings that fell short of review with their scores and
reasons, and a one-paragraph summary naming the lists' publication dates. It is the
evidence that a "no match" was searched for properly.

Set `changes_only` to re-screen parties against only the entries added or changed
since the previous copy of the list: run it daily on open files.

### `ofac_list_status`

Which publication of each list screening uses: publish date, entry count, file
hash, when the copy was fetched, and how many entries changed since the previous
copy. `refresh=true` fetches the latest lists now.

Configuration: none required; see [Configuration](CONFIGURATION.md#ofac) for the
cache folder and refresh interval.

### `franklin_county_auditor_search`

Provided by the Ohio auditor jurisdiction package (`titlemcp-us-oh-auditor`),
built on the shared `titlemcp-platform-iasworld` scraper. Searches Franklin
County Auditor property records by parcel ID, owner, or address. Other Ohio
iasWorld counties expose the same tool as `<county>_auditor_search`.

Parcel input:

```json
{
  "mode": "parid",
  "parcel_id": "010-000123-00",
  "include_details": true
}
```

Returns canonical `title_mcp.property_assessment_record` records with the raw
auditor detail preserved under `source_specific.iasworld_auditor`.

### `mortgage_release_search`

Checks a county recorder's index for the release of one mortgage: the question
behind every payoff, which each state gives the lender a deadline to answer. A
deed of trust counts as the mortgage, and its release or reconveyance as the
release.

Input:

```json
{
  "state": "OH",
  "county": "Cuyahoga",
  "mortgage_instrument_number": "202001150101",
  "paid_off_on": "2026-05-01"
}
```

Give the mortgage's instrument number, or its book and page, as the commitment
lists it. Without either, give `borrower_names` and `paid_off_on`: of the
borrower's mortgages, the one paid off is the one open on the payoff date and
released since. `lender_names` helps choose between several. Where the county's
index doesn't link releases to their mortgages, a release whose text cites one of
the borrower's mortgages picks it out; failing that, releases naming the borrower
since the payoff, linked to nothing, come back as candidates.

Returns a `title_mcp.mortgage_release_search` record whose `status` is
`released`, `partially_released`, `candidates_only`, `not_released`,
`mortgage_not_found` or `released_before_payoff`. Given `paid_off_on`, only a release
recorded on or after it counts; if every release linked to the mortgage is older,
the status is `released_before_payoff`: an earlier loan's release, or a payoff
date that is wrong. Each release carries the basis for the match, strongest
first:

- `index_reference`: the county's index links the release to the mortgage;
- `text_reference`: the release's text cites the mortgage's number;
- `party_match`: only the same borrower and lender, reported as a candidate.

`mortgage_identified_by` says whether the mortgage was found by its number or
picked out from the borrower's mortgages, and `borrower_mortgages` lists the ones
considered. Every result is marked for review.

The tool routes by county to any installed recorder connector that can check
releases; with none for the county it returns `requires_configuration`. Ohio's
are in `titlemcp-us-oh-recorder`, and Texas, Colorado, Illinois, Pennsylvania and
South Carolina counties are in `titlemcp-us-<state>-recorder`.

### `release_tracking_status`

After a payoff, checks whether the mortgage's release is of record, and judges
it against the deadline the state's statute gives the lender. Call it again on
its `recheck_on` date until nothing is left to wait for.

Input:

```json
{
  "state": "OH",
  "county": "Stark",
  "mortgage_instrument_number": "202001150101",
  "paid_off_on": "2026-05-01"
}
```

The mortgage is identified as for `mortgage_release_search`. `paid_off_on`
starts the state's clock, and `as_of` (default today) is the day it is judged
on. In states whose clock starts only with the owner's written request, such as
Pennsylvania, Connecticut and Missouri, pass `release_requested_on` too.

Returns a `title_mcp.release_tracking_status` record. Its `status` is one of:
- `released`: a full release is of record, recorded by the deadline;
- `released_late`: recorded after it;
- `awaiting_release`: none of record, and the deadline hasn't passed;
- `overdue`: none of record, the deadline has passed, and the statute's duty is
  to record the release;
- `not_released`: none of record, and the index can't show whether the lender is
  late: no deadline is on file, the clock waits on a request not yet given, or
  the statute lets the lender deliver the release to the borrower instead of
  recording it;
- `needs_review`: the county's answer needs a person, such as only candidates;
- `not_checked`: no recorder connector covers the county.

The record carries the deadline with its statute citation and link, what starts
the clock, the remedy and any written demand it needs first, and any way for
someone other than the lender to clear the lien. It also has `release_due_on`,
`days_overdue`, `recheck_on` and `next_action`. The county index's own answer is
under `release_search`. Every result is marked for review: the payoff date given
stands in for whatever starts the statute's clock.

Without a recorder connector for the county, the result is `partial`: the
deadline alone, so the release can be checked by hand on time.

Deadlines are on file for 44 states and the District of Columbia, each read from
the statute's official text. Most states also let a title insurer or attorney
record a release affidavit when the lender doesn't, and the record names that
route with its citation. Not on file:
- California, Georgia, Tennessee and Mississippi, until their current text is
  read on an official site;
- Idaho, which says only "immediately" on demand;
- New Mexico, which sets no time limit.

### `property_tax_status_search`

Reads one parcel's current property tax status from the collector's own record:
what was billed, what's paid, and what's still owed, before a commitment or a
closing.

Input:

```json
{
  "state": "DC",
  "county": "District of Columbia",
  "parcel_id": "4559 0063"
}
```

Give the parcel or account number the way the county's collector writes it. The
state may be its code or its name, and the county may leave off "County".

Returns a `title_mcp.property_tax_status` record. Each tax year has billed,
paid, penalties and balance, and its installments with due dates where the
collector shows them. `status` is one of:
- `paid`: nothing owed on any year shown;
- `due`: owed, but none of it past due;
- `past_due`: owed after a due date, or on an earlier year;
- `unknown`: no balances shown;
- `parcel_not_found`.

`source.data_as_of` is the date of the collector's data, and an answer older
than a week says so. `total_balance` adds up what's owed. Every result is marked
for review: it's a reading of the collector's record, not a tax certificate.

The tool routes by county to any installed tax connector. With none for the
county, it returns `requires_configuration`. Connectors today:
- **District of Columbia** (`titlemcp-us-dc-tax`): the District's open data
  extract, refreshed every weekday. It has both halves with their statutory due
  dates, ten prior years, tax sale flags and special assessments.
- **Ohio's iasWorld auditor counties** (`titlemcp-us-oh-auditor`): Franklin,
  Montgomery, Clermont, Lucas, Lake and Butler. Each year's tax and payments come
  from the auditor's site, plus the half-by-half Tax Summary where the county's
  page has one.
- **Other iasWorld tax collectors**, read live from the county's site:
  - Fairfax County, VA (`titlemcp-us-va-tax`): the current year by half.
  - DuPage County, IL (`titlemcp-us-il-tax`): the bill and each payment, and
    any taxes sold at tax sale.
  - Bernalillo County, NM (`titlemcp-us-nm-tax`): each year's balance and the
    current halves.
  - Delaware County, PA (`titlemcp-us-pa-tax`): county tax only; school district
    and municipal taxes are billed locally.

  Their connectors register through `title_mcp.plugins`, so a server loads them
  only with `TITLE_MCP_LOAD_ENTRY_POINT_PLUGINS=true`, as for the Ohio counties.
- **Contra Costa County, California** (`titlemcp-us-ca-tax`): the
  Treasurer-Tax Collector's tax lookup. It has each installment of the current
  and prior years with the county's delinquency dates, plus supplemental and
  redemption bills.
- **Shelby County, Tennessee** (`titlemcp-us-tn-tax`): the Trustee's Tax Query.
  It has each year's county bill with interest and fees, and tax sale flags.
  City tax, such as Memphis's, isn't in it.

### `municipal_lien_directory`

Finds who to ask about a parcel's municipal liens, open permits and code cases,
before ordering a municipal lien search.

Input:

```json
{
  "state": "FL",
  "county": "Broward",
  "municipality": "Fort Lauderdale"
}
```

Give the county, and the city when the parcel is inside one. Leave the city out,
or pass `Unincorporated`, for a parcel in the county's unincorporated area.

Returns a `title_mcp.municipal_lien_directory` record with an entry for the city
and one for the county. Each entry has:
- `lien_letter`: who issues it, how to order it (`online_portal`,
  `records_portal`, `email`, `form_email`, `mail`, `fax`, `phone`, `in_person` or
  `none_found`), the request page or address, the vendor that takes the orders
  where there is one, the fee, turnaround, and what it covers and excludes;
- `permits` and `code_enforcement`: the public searches and their software;
- `utilities`: who provides water, sewer, solid waste and stormwater, and how a
  title agent asks for a balance;
- `special_assessments`: whether they are on the county tax bill or billed
  directly;
- `confidence` and `checked_on`, the day the government's pages were read.

A city missing from the directory is `partial`: the county's entry comes back,
with a note on what the directory covers. Every answer notes that the postal
city isn't always the municipality, and is marked for review.

The tool routes by state and county to any installed directory. With none, it
returns `requires_configuration`. Directories today:
- **Florida** (`titlemcp-us-fl-municipal`): the 67 counties and the 120 cities
  of 20,000 people or more. With it installed, `request_municipal_lien_search`
  plans a Florida search from the entry: the first step names who issues the
  lien letter, how to order it, the fee and the turnaround.

## Workflow Tools

These tools create durable workflow records. They do not complete vendor work or
make legal decisions by themselves.

- `start_title_workflow`
- `analyze_document`
- `request_public_records_search`
- `request_hoa_estoppel`
- `request_municipal_lien_search`
- `request_tax_certificate`
- `track_release`
- `parse_payoff_letter`
- `generate_checklist_packet`

Common workflow arguments:

- `file_number`
- `state`
- `county`
- `municipality`
- `property_line1`
- `property_city`
- `property_postal_code`
- `requested_by`

Workflow responses include IDs, status, review state, audit events, and task
metadata.

## Status And Discovery Tools

- `get_workflow_status`
- `list_workflows`
- `submit_human_review`
- `list_title_capabilities`
- `list_source_connectors`
- `list_vendor_connectors`

These tools are useful for clients that need to inspect available capabilities
or resume existing work.

## Inspector Resources

The server exposes read-only MCP resources for richer MCP Inspector debugging:

- `titlemcp://server/info`: server metadata, advertised capabilities, and counts.
- `titlemcp://server/runtime`: sanitized runtime configuration and integration status.
- `titlemcp://tools/catalog`: public tool catalog with schemas and annotations.
- `titlemcp://tools/{tool_name}`: detailed schema and annotations for one tool.
- `titlemcp://workflows/kinds`: workflow kinds accepted by workflow tools.

The HTTP server also exposes `GET /healthz` and `GET /readyz` for deployment
checks.

## Inspector Prompts

The server exposes prompt templates that can be tested in MCP Inspector:

- `title_workflow_intake`: prepare a structured title workflow request.
- `parcel_lookup_review`: review parcel lookup evidence for an address.
- `hoa_contact_review`: review HOA contact search evidence.
- `sample_parcel_lookup`: sample natural-language parcel lookup request.
- `sample_hoa_contact_search`: sample natural-language HOA contact request.
- `sample_bankruptcy_search`: sample natural-language bankruptcy search request.
- `sample_franklin_county_auditor_search`: sample Franklin County auditor request.

## Human Review Rule

TitleMCP tools default to `requires_human_review=true` when facts or workflows
can affect title, settlement, legal, underwriting, payoff, lien, tax, or
recording decisions.
