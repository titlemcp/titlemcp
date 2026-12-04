# PACER

TitleMCP reads federal court records through two APIs of the U.S. Courts: the
PACER Authentication API, which signs an account in and out, and the PACER Case
Locator (PCL) API, the nationwide index of federal cases and their parties. This
page follows their user guides:

- [PACER Authentication API User Guide](https://pacer.uscourts.gov/help/pacer/pacer-authentication-api-user-guide)
- [PACER Case Locator (PCL) API User Guide](https://pacer.uscourts.gov/help/pacer/pacer-case-locator-pcl-api-user-guide)

## Tools

| Tool | What it does | Billed |
| --- | --- | --- |
| [`pacer_login_check`](TOOLS.md#pacer_login_check) | Signs an account in and out again, and says what the courts answered. Runs no search. | No |
| [`pacer_party_search`](TOOLS.md#pacer_party_search) | One page of the parties to federal cases, in any court type. | One page |
| [`pacer_case_search`](TOOLS.md#pacer_case_search) | One page of federal cases, by number, title or id. | One page |
| [`pacer_bankruptcy_search`](TOOLS.md#pacer_bankruptcy_search) | One page of bankruptcy parties, with a title-officer review flag. | One page |

All four only read. Every answer names the environment it ran in, and
`metadata.pacer_account` says whose account was used: `caller` or `server`.

## What is billed

The guides say this about charges:

- "All searches in the Production environment are billable." (PCL guide, section 2)
- Of `/cases/find` and `/parties/find`: "Pages are billed as they are retrieved."
  (PCL guide, section 9.a) A page holds up to 54 results.
- Of the QA environment: "searches are not billable." (PCL guide, section 2)

Neither guide lists a charge for signing in or signing out, so `pacer_login_check`,
which does only that, is not a billable search.

The guides do not state the price of a page. Their example receipts show a
`searchFee` of `.10` for one billable page, and the courts' PACER Pricing page is
the authority on fees and on any limit to them. Nothing in the guides exempts a
search that matches nothing, so treat every production search as billed, including
one with no results.

TitleMCP is built so that a call has one known cost:

- **One call, one page.** A search tool fetches the page asked for and never
  another. `page` counts from 1, and `more` says whether a further page exists.
  Fetching it is a new call, and a new charge.
- **A fee limit.** `max_fee_cents` (10 by default, the cost of one page) is checked
  before anything is sent. A call that would cost more is refused, unsent.
- **Nothing vague is sent.** A party search needs a name; a case search needs a case
  number, title or id. Criteria the courts would reject, such as a nature of suit on
  a criminal search, are refused here first. A refusal says nothing was sent and
  nothing was billed, and carries `metadata.request_sent: false`.
- **A cost on every answer.** Each search answer has a `cost` block:

  ```json
  {
    "billable_pages": 1,
    "fee_cents": 10,
    "environment": "production",
    "billed": true,
    "estimated": false
  }
  ```

  `billable_pages` and `fee_cents` come from the receipt PACER returns with the page.
  When a response has no readable receipt, the cost is one page at ten cents and
  `estimated` is `true`. `billed` is `false` in QA. The receipt itself is not
  returned: it repeats the account's login id and the search criteria.

A search that fails after it was sent (a timeout, for instance) answers `failed`
with `metadata.request_sent: true` and no `cost`. Whether the courts billed it is
for the account's PACER statement to say.

## Whose account

A call runs under the server's own account, from its settings, unless the request
carries the caller's:

| Header | |
| --- | --- |
| `X-PACER-Username` | The account's username. |
| `X-PACER-Password` | Its password. |
| `X-PACER-Client-Code` | Its client code, if it uses one. Sent at sign-in and with each search, where it tags the charge. |
| `X-PACER-OTP` | A current one-time passcode, for an account enrolled in multi-factor authentication. |
| `X-PACER-TOTP-Secret` | That account's base32 secret key, instead of a passcode. The current passcode is computed from it for the one sign-in. |
| `X-PACER-Filer` | `1` for a filer account, `0` for one that is not. See [Filer accounts](#filer-accounts). |

The call is then run, and billed, under that account. It is used for that one call
and is never kept, logged or returned. A request with only one of the username and
password is refused, not run under the server's account, and so is one that sends a
passcode, a secret or the filer flag with no account. The headers are read only over
an HTTP transport, so serve it over TLS. With these headers a server needs no PACER
account of its own.

The server's own account is configured with:

```env
TITLE_MCP_PACER_USERNAME=
TITLE_MCP_PACER_PASSWORD=
TITLE_MCP_PACER_CLIENT_CODE=
TITLE_MCP_PACER_TOTP_SECRET=
TITLE_MCP_PACER_FILER=
TITLE_MCP_PACER_QA_MODE=false
TITLE_MCP_PACER_TIMEOUT_SECONDS=30
```

There is no setting for a one-time passcode: one is good for seconds. An account
with multi-factor authentication gives the server its secret key instead.

### One-time passcodes

The Authentication API takes a passcode as `otpCode`, "required if the account is
enrolled in multifactor authentication". The guide notes that it can be generated
from the account's secret key, and TitleMCP does that with the standard time-based
algorithm (RFC 6238: SHA-1, 30 seconds, six digits). Send either the passcode or the
secret, not both; when both arrive the passcode is used. A passcode or secret that
is malformed is refused before anything is sent.

### Filer accounts

The guide requires a filer's sign-in to carry the redaction flag, which states that
the filer complies with the courts' redaction rules. TitleMCP sends the flag unless
the account is declared not to be a filer, with `X-PACER-Filer: 0` or
`TITLE_MCP_PACER_FILER=false`.

## Signing in

`pacer_login_check` answers:

```json
{
  "schema_name": "title_mcp.pacer_login_check",
  "schema_version": "1.0",
  "record_type": "pacer_login_check",
  "status": "accepted",
  "accepted": true,
  "login_result": "0",
  "message": null,
  "warning": null,
  "needs_one_time_code": false,
  "environment": "production",
  "metadata": {"pacer_account": "caller", "sign_in_attempts": 1, "searches_sent": 0}
}
```

- `status` is `accepted`, `refused`, `failed` (the courts did not answer, or a
  passcode was malformed) or `requires_configuration` (no account to try).
- `login_result` is the courts' code. `0` is accepted. `13` is "Invalid username,
  password, or one-time passcode."
- `message` is the courts' own description, in full.
- `warning` is set when the sign-in was accepted but searches will not work. The
  guide: "A successful login does not guarantee court search privileges." The usual
  causes are a required client code that was not sent and an account without search
  privileges.
- `needs_one_time_code` is `true` when the sign-in was refused with code 13 and no
  passcode was sent. Code 13 does not say which of the three was wrong, so this is a
  possibility, not a finding.

**One attempt.** A sign-in is tried once per call and a refused one is never
retried, in this tool or in the search tools. Repeated failures can lock an
account, and the guides do not say after how many. Correct what was wrong before
calling again. The check waits at most 15 seconds for an answer.

## Sessions

Each call to `pacer_login_check`, `pacer_party_search` or `pacer_case_search` signs
in once, does its one thing, and signs out, whether it succeeds or fails. No token
is kept between calls or shared between callers, and none is logged or returned.
`pacer_bankruptcy_search` does the same for a caller's account; for the server's
own account it keeps its session between searches and, if the courts answer that
the session has expired (HTTP 401), signs in once more and retries once. An
account that uses a one-time passcode is never signed in a second time in a call.

HTTP 401, 403, 406, 429 and 5xx answers and timeouts come back as a `failed` result
with a plain message.

## The QA environment

`TITLE_MCP_PACER_QA_MODE=true` is the one switch. It moves every request, sign-in
and search alike, to the courts' QA hosts (`qa-login.uscourts.gov` and
`qa-pcl.uscourts.gov`), where searches run on test data and are not billed.

QA needs its own account. The guide: "This account is separate from any other PACER
accounts and can only be used in the QA environment." Register for one at
<https://qa-pacer.uscourts.gov>. QA holds "a subset of test PCL data", and its
courts and regions differ from production's.

## Redaction

- A tax identifier in a query is echoed back masked: an SSN, EIN or TIN as
  `***-**-1234`, a last-four as `****`.
- Any `ssn` or `ssn4` field in what PACER returns is removed.
- PACER's receipt is reduced to the `cost` block.
- Passwords, passcodes, secrets and session tokens appear in no answer, error or
  log line.

## Not yet covered

- **Batch searches** (PCL guide, section 9.b): `/cases/download` and
  `/parties/download` to start a job, `/cases/download/status/{reportId}` and
  `/parties/download/status/{reportId}` for its status, `/cases/reports` and
  `/parties/reports` to list jobs, `/cases/download/{reportId}` and
  `/parties/download/{reportId}` to retrieve results, and `DELETE` on
  `/cases/reports/{reportId}` and `/parties/reports/{reportId}`. A batch is billed
  when its results are retrieved, "for the total number of pages in the search
  results", up to 2,000 pages, and it needs a job to be started, watched, collected
  and deleted. That lifecycle, and a cost that is not known when the job starts, do
  not fit a single read-only call.
- **Sorting** (section 11). Results come in the courts' default order.
- **A party filter on a case search.** The guide shows it in examples only;
  `pacer_party_search` searches by party.
- **Lesser-used criteria**: `caseOffice`, the bare `caseNumber` and `caseYear` of a
  case search (a full case number carries them), and the caller-supplied `reportId`.
- **Court records themselves.** The Case Locator is an index. Dockets and documents
  are held by each court and are not read here.
