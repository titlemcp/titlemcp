"""NYC Finance's Property Tax Public Access portal (a836-pts-access.nyc.gov/care).

The portal is Tyler's iasWorld public access. For one lot it shows:

- **Account Balance**: each charge still open, as of the day shown: tax and the
  other agencies' charges billed with it, each with its due date, the charge,
  any early-payment discount, interest and other fees, and the total. A lot with
  nothing open says it is "paid in full as of" that day.
- **Payment History**: each payment, the day it was made and the due date it was
  credited to, and, in a second table, what each one paid.

The search page says how current the data is ("Data Current as of ...").

A first visit is sent to a disclaimer that has to be agreed to before searching;
the client agrees once per session. Using the portal this way needs the City's
permission, so the connector only builds this client when
``TITLE_MCP_NYC_DOF_PORTAL_ENABLED`` is set.

The client sends only the borough, block and lot. It identifies itself as
TitleMCP, keeps to one request at a time with a pause between requests, and
stops at the first sign of a challenge or block rather than working around it.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field

from titlemcp_us_ny_tax.bbl import Bbl, borough_from_name

BASE_URL = "https://a836-pts-access.nyc.gov/care/"
HOME_URL = f"{BASE_URL}forms/htmlframe.aspx?mode=content/home.htm"
SEARCH_URL = f"{BASE_URL}search/commonsearch.aspx?mode=persprop"
BALANCE_URL = (
    BASE_URL + "datalets/datalet_input.aspx?mode=account_balance&sIndex={s}&idx={i}&LMparent=20"
)
PAYMENTS_URL = BASE_URL + "datalets/datalet.aspx?mode=pa_pymts_hist&sIndex={s}&idx={i}&LMparent=20"
USER_AGENT = "Mozilla/5.0 (compatible; TitleMCP/0.1; +https://github.com/titlemcp/titlemcp)"

_NOT_FOUND = re.compile(r"Your search did not find any records", re.I)
_BLOCKED = re.compile(
    r"g-recaptcha|h-captcha|cf-turnstile|_Incapsula_Resource|Access Denied|Request Rejected"
    r"|unusual traffic",
    re.I,
)
_LONG_DATE = r"([A-Z][a-z]+\s+\d{1,2},\s*\d{4})"


class PortalError(RuntimeError):
    """The portal didn't give a page that can be read for this lot."""


class PortalBlocked(PortalError):
    """The portal answered with a challenge, a block or a refusal. Not retried."""


class PortalMismatch(PortalError):
    """The page the portal showed is for a different lot than the one asked for."""


class PortalChargeLine(BaseModel):
    """One open charge on the Account Balance page."""

    model_config = ConfigDict(str_strip_whitespace=True)

    tax_year: int | None = None
    period: str | None = None
    charge_type: str
    account_id: str | None = None
    due_on: date | None = None
    charge: Decimal = Decimal(0)
    #: Shown by the portal as a negative amount.
    discount: Decimal = Decimal(0)
    interest: Decimal = Decimal(0)
    fees: Decimal = Decimal(0)
    total: Decimal = Decimal(0)

    @property
    def is_tax(self) -> bool:
        return self.charge_type.upper() == "TAX"


class PortalPayment(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    paid_on: date | None = None
    credited_on: date | None = None
    reference: str | None = None
    charge_type: str | None = None
    payment_type: str | None = None
    account_id: str | None = None
    tax_year: int | None = None
    period: str | None = None
    #: As a positive number; the portal shows payments as negatives.
    amount: Decimal


class PortalBalancePage(BaseModel):
    borough_name: str | None = None
    block: int | None = None
    lot: int | None = None
    balance_as_of: date | None = None
    lines: list[PortalChargeLine] = Field(default_factory=list)
    paid_in_full_as_of: date | None = None
    notes: list[str] = Field(default_factory=list)

    @property
    def shows_account(self) -> bool:
        """Whether the page shows open charges, or says plainly that there are none."""
        return bool(self.lines) or self.paid_in_full_as_of is not None


class PortalAccount(BaseModel):
    """What the portal shows for one lot."""

    found: bool
    data_current_as_of: date | None = None
    balance: PortalBalancePage | None = None
    payments: list[PortalPayment] = Field(default_factory=list)
    #: Whether the Payment History page was read; its absence isn't "no payments".
    payments_read: bool = False


class PortalClient:
    """Reads one lot at a time from the portal. Blocking; the connector runs it in a thread."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        min_interval_seconds: float = 1.0,
        opener: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.min_interval_seconds = min_interval_seconds
        self._opener = opener or build_opener(HTTPCookieProcessor())
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_request = float("-inf")

    def account(self, bbl: Bbl) -> PortalAccount:
        # The portal keeps the search in the session, so lookups go one at a time.
        with self._lock:
            form_html, _ = self._request(SEARCH_URL)
            data_current = parse_data_current(form_html)
            fields = form_fields(form_html)
            fields.update(
                {
                    "inpParid": str(int(bbl.borough)),
                    "inpTag": str(bbl.block),
                    "inpStat": str(bbl.lot),
                    "inpVind": "",
                    "hdAction": "Search",
                    "PageNum": "1",
                }
            )
            html, url = self._request(SEARCH_URL, data=fields, referer=SEARCH_URL)
            data_current = data_current or parse_data_current(html)
            if _NOT_FOUND.search(html):
                return PortalAccount(found=False, data_current_as_of=data_current)
            index = session_index(html, url)
            if index is None:
                if re.search(r"SearchResults", html):
                    raise PortalError("The portal listed several records for the lot.")
                raise PortalError("The portal's search answered with a page it doesn't recognize.")
            balance_html, _ = self._request(BALANCE_URL.format(s=index[0], i=index[1]), referer=url)
            balance = parse_balance(balance_html)
            _check_lot(balance, bbl)
            payments_html, _ = self._request(
                PAYMENTS_URL.format(s=index[0], i=index[1]), referer=url
            )
            payments_header = parse_balance(payments_html)
            _check_lot(payments_header, bbl)
            payments, payments_read = parse_payments(payments_html)
            return PortalAccount(
                found=True,
                data_current_as_of=data_current,
                balance=balance,
                payments=payments,
                payments_read=payments_read,
            )

    def _request(
        self, url: str, *, data: dict[str, str] | None = None, referer: str | None = None
    ) -> tuple[str, str]:
        body, final_url = self._open(url, data=data, referer=referer)
        if "disclaimer.aspx" in final_url.lower() and "disclaimer.aspx" not in url.lower():
            agree = {**form_fields(body), "btAgree": ""}
            self._open(final_url, data=agree, referer=final_url)
            body, final_url = self._open(url, data=data, referer=referer)
            if "disclaimer.aspx" in final_url.lower():
                raise PortalError("The portal kept showing its disclaimer.")
        return body, final_url

    def _open(
        self, url: str, *, data: dict[str, str] | None = None, referer: str | None = None
    ) -> tuple[str, str]:
        wait = self.min_interval_seconds - (self._clock() - self._last_request)
        if wait > 0:
            self._sleep(wait)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        encoded = None
        if data is not None:
            encoded = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if referer:
            headers["Referer"] = referer
        try:
            with self._opener.open(
                Request(url, data=encoded, headers=headers), timeout=self.timeout_seconds
            ) as response:
                body = response.read().decode("utf-8", errors="replace")
                final_url = response.geturl()
        except HTTPError as exc:
            if exc.code in (401, 403, 429):
                raise PortalBlocked(f"The portal refused the request (HTTP {exc.code}).") from exc
            raise PortalError(f"The portal answered HTTP {exc.code}.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise PortalError(f"The portal could not be reached: {type(exc).__name__}.") from exc
        finally:
            self._last_request = self._clock()
        if _BLOCKED.search(body):
            raise PortalBlocked("The portal answered with a challenge or block page.")
        return body, final_url


def _check_lot(page: PortalBalancePage, bbl: Bbl) -> None:
    borough = borough_from_name(page.borough_name)
    if page.block is None or page.lot is None or borough is None:
        raise PortalMismatch("The portal's page doesn't say which lot it shows.")
    if (borough, page.block, page.lot) != (bbl.borough, bbl.block, bbl.lot):
        raise PortalMismatch("The portal showed a different lot than the one asked for.")


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, str] = {}
        self._select: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        name = attributes.get("name")
        if tag == "input" and name:
            if attributes.get("type", "text").lower() in ("submit", "button", "image", "reset"):
                return
            if attributes.get("type", "").lower() in ("checkbox", "radio") and (
                "checked" not in attributes
            ):
                return
            self.fields[name] = attributes.get("value", "")
        elif tag == "select" and name:
            self._select = name
            self.fields.setdefault(name, "")
        elif tag == "option" and self._select and "selected" in attributes:
            self.fields[self._select] = attributes.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = None


def form_fields(html: str) -> dict[str, str]:
    """The page's form fields with their current values."""
    parser = _FormParser()
    parser.feed(html)
    return parser.fields


def session_index(html: str, url: str) -> tuple[str, str] | None:
    """The record's place in the session's search, which the datalet pages need."""
    for text in (url, html):
        match = re.search(r"Datalet\.aspx\?sIndex=(\d+)&(?:amp;)?idx=(\d+)", text, re.I)
        if match:
            return match.group(1), match.group(2)
    return None


def parse_data_current(html: str) -> date | None:
    match = re.search(r"Data Current as of\s*" + _LONG_DATE, _text(html))
    return _long_date(match.group(1)) if match else None


def parse_balance(html: str) -> PortalBalancePage:
    """The Account Balance page (or any datalet page's header)."""
    text = _text(html)
    borough = re.search(r"Borough:\s*([A-Z][A-Z ]*?[A-Z])(?=\s+(?:Block|Tax|Bill|$)|\s*$)", text)
    block_lot = re.search(r"Block:\s*(\d+)\s+Lot:\s*(\d+)", text)
    as_of = re.search(r'id="dtInput"[^>]*\bvalue="(\d{4}-\d{2}-\d{2})', html) or re.search(
        r'\bvalue="(\d{4}-\d{2}-\d{2})"[^>]*\bid="dtInput"', html
    )
    paid = re.search(r"paid in full as of\s*" + _LONG_DATE, text, re.I)
    lines: list[PortalChargeLine] = []
    rows = table_rows(html, "Account Balance Details")
    if rows:
        header = rows[0]
        for row in rows[1:]:
            cells = dict(zip(header, row, strict=False))
            if not row or row[0].lower().startswith("total"):
                continue
            charge_type = cells.get("Charge Type") or ""
            if not charge_type:
                continue
            lines.append(
                PortalChargeLine(
                    tax_year=_int(cells.get("Year")),
                    period=cells.get("Period") or None,
                    charge_type=charge_type,
                    account_id=cells.get("Account ID") or None,
                    due_on=_short_date(cells.get("Due Date")),
                    charge=_money(cells.get("Charge Amt.")),
                    discount=_money(cells.get("Discount")),
                    interest=_money(cells.get("Interest")),
                    fees=_money(cells.get("Other/Fees")),
                    total=_money(cells.get("Total")),
                )
            )
    notes = [" ".join(row) for row in table_rows(html, "Notes") if any(row)]
    return PortalBalancePage(
        borough_name=borough.group(1) if borough else None,
        block=int(block_lot.group(1)) if block_lot else None,
        lot=int(block_lot.group(2)) if block_lot else None,
        balance_as_of=date.fromisoformat(as_of.group(1)) if as_of else None,
        lines=lines,
        paid_in_full_as_of=_long_date(paid.group(1)) if paid else None,
        notes=[note for note in (" ".join(n.split()) for n in notes) if note],
    )


def parse_payments(html: str) -> tuple[list[PortalPayment], bool]:
    """Each payment, newest first, and whether the page could be read as a payments page.

    The details table says what each payment paid, so it is preferred; the
    summary table, one row per payment, is read when it is the only one.
    """
    detail = table_rows(html, "Payment Details")
    summary = table_rows(html, "Payments")
    payments: list[PortalPayment] = []
    rows, header = (detail, detail[0]) if detail else (summary, summary[0] if summary else [])
    for row in rows[1:]:
        cells = dict(zip(header, row, strict=False))
        credited = _short_date(cells.get("Payment Credited Date"))
        paid_on = _short_date(cells.get("Payment Activity Date"))
        if credited is None and paid_on is None:
            continue
        payments.append(
            PortalPayment(
                paid_on=paid_on,
                credited_on=credited,
                reference=cells.get("Payment #") or None,
                charge_type=cells.get("Charge Type") or None,
                payment_type=cells.get("Payment Type") or None,
                account_id=cells.get("Account ID") or None,
                tax_year=_int(cells.get("Year")),
                period=cells.get("Period") or None,
                amount=abs(_money(cells.get("Amount"))),
            )
        )
    payments.sort(key=lambda p: (p.paid_on or date.min, p.credited_on or date.min), reverse=True)
    readable = bool(rows) or "-- No Data --" in _text(html)
    return payments, readable


def table_rows(html: str, table_id: str) -> list[list[str]]:
    """A datalet table's rows, by the table's id, as text cells."""
    match = re.search(
        r"<table[^>]*\bid=[\"']" + re.escape(table_id) + r"[\"'][^>]*>(.*?)</table>",
        html,
        re.S | re.I,
    )
    if not match:
        return []
    rows = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", match.group(1), flags=re.S | re.I):
        cells = [_cell(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S | re.I)]
        if any(cells):
            rows.append(cells)
    return rows


def _cell(html: str) -> str:
    html = re.sub(r"<style.*?</style>", "", html, flags=re.S | re.I)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _text(html: str) -> str:
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _money(value: str | None) -> Decimal:
    text = (value or "").replace(",", "").replace("$", "").strip()
    negative = text.startswith("(") and text.endswith(")")
    try:
        amount = Decimal(text.strip("()") or "0")
    except InvalidOperation:
        return Decimal(0)
    return -amount if negative else amount


def _int(value: str | None) -> int | None:
    text = (value or "").strip()
    return int(text) if text.isdigit() else None


def _short_date(value: str | None) -> date | None:
    try:
        return datetime.strptime((value or "").strip(), "%m/%d/%Y").date()
    except ValueError:
        return None


def _long_date(value: str) -> date | None:
    try:
        return datetime.strptime(" ".join(value.split()), "%B %d, %Y").date()
    except ValueError:
        return None
