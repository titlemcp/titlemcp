# Samples

The `samples/` folder contains runnable examples that start a local MCP server,
ask Ollama a natural-language question, and log whether the model chooses the
expected tool.

Install the core package first:

```bash
.venv/bin/pip install -e packages/titlemcp
```

Make sure Ollama is running and a tool-capable model is available.

## Franklin County Auditor

Parcel search:

```bash
python samples/franklin_county_ollama/ollama_client.py \
  --scenario parcel \
  --parcel-id "010-000123-00"
```

Address search:

```bash
python samples/franklin_county_ollama/ollama_client.py \
  --scenario address \
  --address "100 Example Ave"
```

The prompt does not name `franklin_county_auditor_search`; the sample verifies
that the model chooses it. The tool returns
`title_mcp.property_assessment_record` and preserves the raw auditor payload
under `source_specific.iasworld_auditor`.

Install the shared iasWorld platform package and the Ohio auditor package in
editable mode so the standard server can load the `title_mcp.toolsets` entry
point:

```bash
.venv/bin/pip install -e packages/platforms/iasworld
.venv/bin/pip install -e packages/jurisdictions/us/oh/auditor
```

## Montgomery County Auditor

Parcel search (Montgomery parcels are alphanumeric):

```bash
python samples/montgomery_auditor_ollama/ollama_client.py \
  --scenario parcel \
  --parcel-id "A01 00000 0001"
```

Address search:

```bash
python samples/montgomery_auditor_ollama/ollama_client.py \
  --scenario address \
  --address "100 Example Ave"
```

The prompt does not name `montgomery_county_auditor_search`; the sample verifies
that the model chooses it. Montgomery runs the same Tyler iasWorld platform as
Franklin, so the tool returns `title_mcp.property_assessment_record` and preserves
the raw auditor payload under `source_specific.iasworld_auditor`. It uses the
shared iasWorld platform and Ohio auditor packages installed above.

## Lucas County Auditor

Parcel search:

```bash
python samples/lucas_auditor_ollama/ollama_client.py \
  --scenario parcel \
  --parcel-id "10-12345"
```

Address search:

```bash
python samples/lucas_auditor_ollama/ollama_client.py \
  --scenario address \
  --address "100 Example Ave"
```

The prompt does not name `lucas_county_auditor_search`; the sample verifies that
the model chooses it. Lucas County's auditor site is branded AREIS and runs the
Tyler iasWorld "Public Access" platform under a path-prefix base URL
(`.../lucascare/`). The tool returns `title_mcp.property_assessment_record` and
preserves the raw auditor payload under `source_specific.iasworld_auditor`. It
uses the same editable installs as the Franklin auditor sample above.

## Lake County Auditor

Parcel search:

```bash
python samples/lake_auditor_ollama/ollama_client.py \
  --scenario parcel \
  --parcel-id "00A0000000002"
```

Address search:

```bash
python samples/lake_auditor_ollama/ollama_client.py \
  --scenario address \
  --address "100 Example St"
```

The prompt does not name `lake_county_auditor_search`; the sample verifies that
the model chooses it. Lake County's auditor site identifies as iasWorld but
serves a single unified `realprop` search for parcel, owner, and address; a
`mode_map` routes every mode to that URL and `form_field_overrides` rename the two
POST fields it uses (`inpNumber` -> `inpNo`, `inpOwner` -> `inpOwner1`). The tool
returns `title_mcp.property_assessment_record` and preserves the raw auditor
payload under `source_specific.iasworld_auditor`. Lake's datalet detail is a third
layout, parsed by `detail_profile=LAKE`. It uses the same editable installs as the
Franklin auditor sample above.

## Butler County Auditor

Parcel search:

```bash
python samples/butler_auditor_ollama/ollama_client.py \
  --scenario parcel \
  --parcel-id "A0000001"
```

Address search:

```bash
python samples/butler_auditor_ollama/ollama_client.py \
  --scenario address \
  --address "100 Example Ave"
```

The prompt does not name `butler_county_auditor_search`; the sample verifies
that the model chooses it. Butler runs the same shared iasWorld platform as
Franklin, with a `PUBLIC_ACCESS_DETAILED` detail profile for its renamed datalet
tables, so the tool returns
`title_mcp.property_assessment_record` and preserves the raw auditor payload
under `source_specific.iasworld_auditor`. Its parcels are alphanumeric
(`A0000001`). It uses the same editable installs as the Franklin auditor sample
above.

## HOA Contact Search

Search by HOA name and state:

```bash
python samples/hoa_serpapi_ollama/ollama_client.py \
  --hoa-name "Tartan Fields Homeowners Association" \
  --state Ohio
```

If `TITLE_MCP_SERPAPI_API_KEY` is missing, the tool should still be triggered
and return `requires_configuration`.

The tool returns `title_mcp.hoa_contact_search` with contact candidates,
websites, addresses, phone numbers, and email addresses when available.

## PACER Bankruptcy Search

Business search:

```bash
python samples/pacer_ollama/ollama_client.py \
  --scenario business \
  --business-name "Example Holdings LLC"
```

Person search:

```bash
python samples/pacer_ollama/ollama_client.py \
  --scenario person \
  --first-name John \
  --last-name Smith
```

If credentials are missing, the tool should still be triggered and return
`requires_configuration`.

## PACER Case Locator

A party in one court type, a case by number, and a sign-in check that searches
nothing:

```bash
python samples/pacer_case_locator_ollama/ollama_client.py \
  --scenario party \
  --last-name Smith \
  --court-type civil

python samples/pacer_case_locator_ollama/ollama_client.py \
  --scenario case \
  --case-number 24-12345

python samples/pacer_case_locator_ollama/ollama_client.py --scenario login-check
```

Each should trigger its tool (`pacer_party_search`, `pacer_case_search`,
`pacer_login_check`) and, if credentials are missing, return
`requires_configuration`. Use a QA account: production searches are billed. See
[PACER](PACER.md).

## OFAC Sanctions Screening

```bash
python samples/ofac_ollama/ollama_client.py --model qwen3
python samples/ofac_ollama/ollama_client.py --seller "<a name copied from OFAC's SDN list>" --summarize-with-ollama
```

The first run downloads OFAC's lists (no credentials). The default parties are
invented and come back as `no_match`; pass a name copied from OFAC's published list
to see a `potential_match` with its reasons.

## Mortgage Release Search

```bash
python samples/mortgage_release_ollama/ollama_client.py --model qwen3
python samples/mortgage_release_ollama/ollama_client.py --county Stark --instrument "<the mortgage's instrument number>" --summarize-with-ollama
```

No credentials are needed. Without the Ohio recorder package installed, the tool
should still be triggered and return `requires_configuration`. The default
instrument number is invented and comes back `mortgage_not_found`.

## Release Tracking Status

```bash
python samples/release_tracking_ollama/ollama_client.py --model qwen3
python samples/release_tracking_ollama/ollama_client.py --county Stark --instrument "<the mortgage's instrument number>" --paid-off-on 2026-05-01 --summarize-with-ollama
```

No credentials are needed. Without the Ohio recorder package installed, the tool
should still be triggered and return `partial`, with Ohio's deadline and a record
whose status is `not_checked`. The default instrument number is invented and
comes back `needs_review`.

## Property Tax Status Search

```bash
python samples/property_tax_ollama/ollama_client.py --model qwen3
python samples/property_tax_ollama/ollama_client.py --parcel "<square and lot>" --summarize-with-ollama
```

No credentials are needed. Without a tax package for the county installed, the
tool should still be triggered and return `requires_configuration`. The default
parcel is invented and comes back `parcel_not_found`.

## New York City Property Tax

```bash
python samples/nyc_property_tax_ollama/ollama_client.py --model qwen3
python samples/nyc_property_tax_ollama/ollama_client.py --address "<house number and street>, <borough>, NY" --summarize-with-ollama
```

Needs `packages/jurisdictions/us/ny/tax` installed. No credentials are needed.
The default address is invented and comes back `no_results`, with an address
resolution of `not_found`. A real address is read from NYC Finance's portal. With
`TITLE_MCP_NYC_DOF_PORTAL_ENABLED=false`, the answer comes from the city's
quarterly open-data snapshot and a zero is reported as `unknown`.

## Municipal Lien Directory

```bash
python samples/municipal_lien_directory_ollama/ollama_client.py --model qwen3
python samples/municipal_lien_directory_ollama/ollama_client.py --county Pinellas --city Clearwater --summarize-with-ollama
```

No credentials are needed. Without the Florida directory package installed, the
tool should still be triggered and return `requires_configuration`.

## How To Read The Logs

Important log lines:

- `MCP tools discovered`: confirms the server exposed the expected tool.
- `Ollama requested tool`: confirms the model selected the tool.
- `Tool arguments`: shows what the model sent.
- `MCP result summary`: shows status, record count, warnings, and schema name.

The samples default to stopping after the MCP tool result. Pass
`--summarize-with-ollama` if you want the result sent back to the model for a
short narrative response.
