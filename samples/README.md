# TitleMCP Samples

This folder contains runnable examples for using TitleMCP from a local checkout.

## Franklin County Auditor with Ollama

See [franklin_county_ollama](franklin_county_ollama/) for a sample that starts an
MCP server exposing `franklin_county_auditor_search`, connects to it from an
Ollama client, and logs the model/tool exchange.

## Montgomery County Auditor with Ollama

See [montgomery_auditor_ollama](montgomery_auditor_ollama/) for a sample that
starts an MCP server exposing `montgomery_county_auditor_search`, connects to it
from an Ollama client, and logs the model/tool exchange. Montgomery runs the same
iasWorld platform as Franklin (a config entry in `titlemcp-us-oh-auditor`).
## Lucas County Auditor with Ollama

See [lucas_auditor_ollama](lucas_auditor_ollama/) for a sample that starts an MCP
server exposing `lucas_county_auditor_search` (Lucas County's AREIS / iasWorld
auditor site), connects to it from an Ollama client, and logs the model/tool
exchange.

## Lake County Auditor with Ollama

See [lake_auditor_ollama](lake_auditor_ollama/) for a sample that starts an MCP
server exposing `lake_county_auditor_search` (Lake County's unified iasWorld
`realprop` search), connects to it from an Ollama client, and logs the model/tool
exchange.

## Butler County Auditor with Ollama

See [butler_auditor_ollama](butler_auditor_ollama/) for a sample that starts an
MCP server exposing `butler_county_auditor_search` (the same shared iasWorld
platform as Franklin, with alphanumeric parcels), connects to it from an Ollama
client, and logs the model/tool exchange.

## HOA Contact Search with Ollama

See [hoa_serpapi_ollama](hoa_serpapi_ollama/) for a sample that asks Ollama a
natural HOA contact lookup question and verifies it triggers
`hoa_contact_search`.

## OFAC Sanctions Screening with Ollama

See [ofac_ollama](ofac_ollama/) for a sample that asks Ollama to run the sanctions
check on a closing file's parties and verifies it triggers `ofac_screen_parties`.

## Mortgage Release Search with Ollama

See [mortgage_release_ollama](mortgage_release_ollama/) for a sample that asks
Ollama whether a paid-off mortgage was released and verifies it triggers
`mortgage_release_search`.

## Release Tracking Status with Ollama

See [release_tracking_ollama](release_tracking_ollama/) for a sample that asks
Ollama whether a lender is late recording a paid-off mortgage's release and
verifies it triggers `release_tracking_status`.

## Property Tax Status Search with Ollama

See [property_tax_ollama](property_tax_ollama/) for a sample that asks Ollama
whether a parcel's property taxes are paid and verifies it triggers
`property_tax_status_search`.

## New York City Property Tax with Ollama

See [nyc_property_tax_ollama](nyc_property_tax_ollama/) for a sample that asks
Ollama what's owed on a New York City property's taxes by its address and
verifies it triggers `nyc_property_tax_search`.

## Municipal Lien Directory with Ollama

See [municipal_lien_directory_ollama](municipal_lien_directory_ollama/) for a
sample that asks Ollama how to order a city's municipal lien search and verifies
it triggers `municipal_lien_directory`.

## PACER Bankruptcy Search with Ollama

See [pacer_ollama](pacer_ollama/) for a sample that asks Ollama a natural
bankruptcy search question and verifies it triggers `pacer_bankruptcy_search`.

## PACER Case Locator with Ollama

See [pacer_case_locator_ollama](pacer_case_locator_ollama/) for a sample that asks
Ollama about a party or a case in the federal courts, or whether the court records
account can sign in, and verifies it triggers `pacer_party_search`,
`pacer_case_search` or `pacer_login_check`.
