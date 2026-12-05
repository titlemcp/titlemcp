# PACER Case Locator Ollama Sample

This sample starts the local TitleMCP server, asks Ollama a natural question about
federal court records, and exposes one PACER tool to the model. The prompt does not
name the tool; the sample logs whether Ollama chooses it.

| Scenario | Tool it should trigger |
| --- | --- |
| `login-check` | `pacer_login_check` |
| `party` | `pacer_party_search` |
| `case` | `pacer_case_search` |

The default behavior prints the MCP tool result and stops. Pass
`--summarize-with-ollama` to send the result back to Ollama for a final summary.

## Prerequisites

- Python 3.12 or newer
- Ollama running locally
- A tool-calling Ollama model, such as `qwen3`
- A PACER account; a QA account is the one to test with

Install the project dependencies from the repo root:

```bash
python -m pip install -e packages/titlemcp
```

Configure credentials in `.env` or the process environment:

```env
TITLE_MCP_PACER_USERNAME=
TITLE_MCP_PACER_PASSWORD=
TITLE_MCP_PACER_CLIENT_CODE=
TITLE_MCP_PACER_TOTP_SECRET=
TITLE_MCP_PACER_QA_MODE=true
```

Use a QA account and `TITLE_MCP_PACER_QA_MODE=true`: QA searches are not billed.
Every search in production is billed to the account, one page at a time. The sign-in
check runs no search. See [PACER](../../docs/PACER.md).

## Run

From the repo root:

```bash
python samples/pacer_case_locator_ollama/ollama_client.py --model qwen3
```

Check that the account can sign in, without searching:

```bash
python samples/pacer_case_locator_ollama/ollama_client.py --scenario login-check
```

Search for a party in one court type:

```bash
python samples/pacer_case_locator_ollama/ollama_client.py \
  --scenario party \
  --first-name John \
  --last-name Smith \
  --court-type civil
```

Look up a case by number:

```bash
python samples/pacer_case_locator_ollama/ollama_client.py \
  --scenario case \
  --case-number 24-12345
```

If PACER credentials are not configured, the sample should still prove the tool was
triggered, then return `requires_configuration` from the MCP tool.
