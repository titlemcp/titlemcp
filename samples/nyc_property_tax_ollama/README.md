# New York City Property Tax Ollama Sample

This sample starts the local TitleMCP server and asks Ollama what a New York
City property owes in property taxes and other charges. It exposes only
`nyc_property_tax_search` to the model. The prompt names an address, not the
tool; the sample logs whether Ollama chooses it.

By default the sample prints the MCP tool result and stops. Pass
`--summarize-with-ollama` to send the result back to Ollama for a final summary.

## Prerequisites

- Python 3.12 or newer
- Ollama running locally
- A tool-calling Ollama model, such as `qwen3`

Install the core package and the New York City tax package from the repo root:

```bash
python -m pip install -e packages/titlemcp
python -m pip install -e packages/jurisdictions/us/ny/tax
```

No credentials are needed. The address is found with NYC Planning's GeoSearch
and the charges are read from NYC Open Data. Those are a quarterly snapshot, so
the answer is dated and a zero is never read as paid. NYC Finance's portal,
which shows today's balances, interest and payments, is read only when
`TITLE_MCP_NYC_DOF_PORTAL_ENABLED=true`; leave it off until your use of the
portal is authorized. See [CONFIGURATION.md](../../docs/CONFIGURATION.md).

## Run

From the repo root:

```bash
python samples/nyc_property_tax_ollama/ollama_client.py --model qwen3
```

The default address is invented, so the tool comes back `no_results`, with an
address resolution of `not_found`. Pass a real address, with its borough and
any unit, to see an answer:

```bash
python samples/nyc_property_tax_ollama/ollama_client.py \
  --address "<house number and street>, Apt <unit>, <borough>, NY" \
  --summarize-with-ollama
```

The tool returns a `title_mcp.property_tax_status` record. It has:
- each tax year's installments, with interest, fees and discounts apart;
- other charges, such as business district and inspection charges;
- the amounts past due and coming due;
- payments, where the portal is read;
- `paid`, `due`, `past_due` or `unknown`;
- the date of the data, and notes for the reviewer.

An address that doesn't fit one lot exactly, a condominium without its unit and
a unit not in the city's records come back with no balance and the reason, in a
`title_mcp.nyc_parcel_resolution` record.
