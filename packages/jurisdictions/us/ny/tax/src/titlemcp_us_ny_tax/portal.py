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
the client agrees once per session. The disclaimer says the data may not be up
to date and is for information only. ``TITLE_MCP_NYC_DOF_PORTAL_ENABLED=false``
stops every request to the portal.

The client sends only the borough, block and lot. It identifies itself as
TitleMCP, reads one lot at a time with a pause between requests, waits as long as
a Retry-After says, and stops at the first challenge, refusal or block rather
than working around it. CityPay, the payment site, is never contacted.

A page is only believed when it can be checked: the lot in its header, the
column names, each row's arithmetic and the page's own totals. Anything else
raises, so a changed page is never read as nothing owed.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field

from titlemcp_us_ny_tax.bbl import Bbl, borough_from_name
from titlemcp_us_ny_tax.gate import SourceBusy, SourceGate, SourcePaused, retry_after_seconds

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
_TABLE_OPEN = r"<table[^>]*\bid=[\"']{}[\"'][^>]*>"
_AMOUNT = re.compile(
    r"(?P<open>\()?(?P<minus>-)?\$?(?P<amount>(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?)(?(open)\))"
)
#: The amount columns, and the charge line's field for each.
_BALANCE_AMOUNTS = {
    "Charge Amt.": "charge",
    "Discount": "discount",
    "Interest": "interest",
    "Other/Fees": "fees",
    "Total": "total",
}
_SUMMARY_COLUMNS = ("Year", *_BALANCE_AMOUNTS)
_BALANCE_COLUMNS = (
    "Year",
    "Period",
    "Charge Type",
    "Account ID",
    "Due Date",
    *_BALANCE_AMOUNTS,
)
_PAYMENT_COLUMNS = ("Payment Credited Date", "Payment Activity Date", "Payment #", "Amount")
_PAYMENT_DETAIL_COLUMNS = (
    *_PAYMENT_COLUMNS[:3],
    "Charge Type",
    "Payment Type",
    "Account ID",
    "Year",
    "Period",
    "Amount",
)
#: How many recent readings are kept to answer a repeated lookup.
_KEPT_READINGS = 256


class PortalError(RuntimeError):
    """The portal didn't give a page that can be read for this lot."""

    code = "portal_unavailable"

    def __init__(
        self, message: str, *, detail: str | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        #: An HTTP status or an exception's name; never anything about the lot.
        self.detail = detail
        self.retry_after = retry_after


class PortalPaused(PortalError):
    """Requests to the portal are stopped for now, so none was sent."""

    code = "portal_paused"


class PortalBusy(PortalError):
    """Too many lookups were waiting for the portal, so none was sent."""

    code = "portal_busy"


class PortalBlocked(PortalError):
    """The portal answered with a challenge, a block or a refusal. Not retried."""

    code = "portal_blocked"


class PortalThrottled(PortalBlocked):
    """The portal said there were too many requests (HTTP 429)."""

    code = "portal_throttled"


class PortalMismatch(PortalError):
    """The page the portal showed is for a different lot than the one asked for."""

    code = "wrong_lot_returned"


class PortalUnreadable(PortalError):
    """The page isn't laid out as expected, or a value on it can't be read."""

    code = "unexpected_page"


class PortalDiscrepancy(PortalUnreadable):
    """The page's amounts don't add up to its own totals."""

    code = "totals_do_not_reconcile"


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
    #: Positive for a payment, negative for a reversal; the portal shows the opposite.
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
    #: Why the Payment History page wasn't read: a PortalError's code and detail.
    payments_error: str | None = None
    payments_error_detail: str | None = None
    #: When the portal was asked, and how long it took to answer.
    read_at: datetime | None = None
    read_seconds: float | None = None


class PortalClient:
    """Reads one lot at a time from the portal. Blocking; the connector runs it in a thread."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        min_interval_seconds: float = 1.0,
        block_seconds: float = 3600.0,
        reuse_seconds: float = 0.0,
        gate: SourceGate | None = None,
        opener: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        # The portal keeps the search in the session, so lookups go one at a time.
        self.gate = gate or SourceGate(
            min_interval_seconds=min_interval_seconds, clock=clock, sleep=sleep
        )
        self._block_seconds = block_seconds
        self._reuse_seconds = reuse_seconds
        self._opener = opener or build_opener(HTTPCookieProcessor())
        self._clock = clock
        self._recent: OrderedDict[str, tuple[float, PortalAccount]] = OrderedDict()
        #: HTTP 429 answers since the portal last gave a page.
        self.throttles = 0

    def account(self, bbl: Bbl) -> PortalAccount:
        """The lot's open charges and payments, or a ``PortalError`` saying why not.

        A reading less than ``reuse_seconds`` old is given again without asking."""
        try:
            with self.gate.turn():
                recent = self._reusable(bbl)
                if recent is not None:
                    return recent
                started = self._clock()
                try:
                    account = self._read(bbl)
                except PortalError as exc:
                    self._stop_or_count(exc)
                    raise
                account.read_seconds = self._clock() - started
                account.read_at = datetime.now(UTC)
                self.gate.succeeded()
                if self.gate.state == "closed":
                    self.throttles = 0
                self._remember(bbl, account)
                return account
        except SourcePaused as exc:
            raise PortalPaused(str(exc)) from exc
        except SourceBusy as exc:
            raise PortalBusy(str(exc)) from exc

    def _stop_or_count(self, exc: PortalError) -> None:
        if isinstance(exc, PortalThrottled):
            self.throttles += 1
            self.gate.pause(max(exc.retry_after or 0.0, self.gate.cooldown_seconds))
        elif isinstance(exc, PortalBlocked):
            self.gate.pause(max(exc.retry_after or 0.0, self._block_seconds))
        elif exc.retry_after is not None:
            self.gate.pause(exc.retry_after)
        else:
            self.gate.failed()

    def _reusable(self, bbl: Bbl) -> PortalAccount | None:
        kept = self._recent.get(bbl.id)
        if kept is None or self._clock() - kept[0] >= self._reuse_seconds:
            return None
        return kept[1].model_copy(deep=True)

    def _remember(self, bbl: Bbl, account: PortalAccount) -> None:
        if not self._reuse_seconds or account.payments_error:
            return
        self._recent[bbl.id] = (self._clock(), account.model_copy(deep=True))
        self._recent.move_to_end(bbl.id)
        while len(self._recent) > _KEPT_READINGS:
            self._recent.popitem(last=False)

    def _read(self, bbl: Bbl) -> PortalAccount:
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
                raise PortalUnreadable("The portal listed several records for the lot.")
            raise PortalUnreadable("The portal's search answered with a page it doesn't recognize.")
        balance_html, _ = self._request(BALANCE_URL.format(s=index[0], i=index[1]), referer=url)
        _check_lot(balance_html, bbl)
        balance = parse_balance(balance_html)
        if not balance.shows_account:
            raise PortalUnreadable(
                "The portal's balance page lists no charges and doesn't say it is paid in full."
            )
        account = PortalAccount(found=True, data_current_as_of=data_current, balance=balance)
        # The balance has been checked by now, so a problem here doesn't lose it.
        try:
            payments_html, _ = self._request(
                PAYMENTS_URL.format(s=index[0], i=index[1]), referer=url
            )
            _check_lot(payments_html, bbl)
            account.payments, account.payments_read = parse_payments(payments_html)
            if not account.payments_read:
                raise PortalUnreadable("The portal's payment page isn't one it recognizes.")
        except PortalError as exc:
            account.payments_error, account.payments_error_detail = exc.code, exc.detail
            if isinstance(exc, PortalBlocked) or exc.retry_after is not None:
                self._stop_or_count(exc)
        return account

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
        self.gate.pace()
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
            detail, retry_after = f"HTTP {exc.code}", retry_after_seconds(exc.headers)
            if exc.code == 429:
                raise PortalThrottled(
                    "The portal said there were too many requests (HTTP 429).",
                    detail=detail,
                    retry_after=retry_after,
                ) from exc
            if exc.code in (401, 403):
                raise PortalBlocked(
                    f"The portal refused the request (HTTP {exc.code}).",
                    detail=detail,
                    retry_after=retry_after,
                ) from exc
            raise PortalError(
                f"The portal answered HTTP {exc.code}.", detail=detail, retry_after=retry_after
            ) from exc
        except (OSError, HTTPException) as exc:
            raise PortalError(
                f"The portal could not be reached: {type(exc).__name__}.",
                detail=type(exc).__name__,
            ) from exc
        finally:
            self.gate.requested()
        if _BLOCKED.search(body):
            raise PortalBlocked("The portal answered with a challenge or block page.")
        return body, final_url


def _check_lot(html: str, bbl: Bbl) -> None:
    borough_name, block, lot = page_lot(html)
    borough = borough_from_name(borough_name)
    if block is None or lot is None or borough is None:
        raise PortalUnreadable("The portal's page doesn't say which lot it shows.")
    if (borough, block, lot) != (bbl.borough, bbl.block, bbl.lot):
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


def page_lot(html: str) -> tuple[str | None, int | None, int | None]:
    """The borough, block and lot in a datalet page's header."""
    text = _text(html)
    borough = re.search(r"Borough:\s*([A-Z][A-Z ]*?[A-Z])(?=\s+(?:Block|Tax|Bill|$)|\s*$)", text)
    block_lot = re.search(r"Block:\s*(\d+)\s+Lot:\s*(\d+)", text)
    return (
        borough.group(1) if borough else None,
        int(block_lot.group(1)) if block_lot else None,
        int(block_lot.group(2)) if block_lot else None,
    )


def parse_balance(html: str) -> PortalBalancePage:
    """The Account Balance page, checked against its own totals.

    Raises ``PortalUnreadable`` when the page isn't laid out as expected and
    ``PortalDiscrepancy`` when its amounts don't add up."""
    borough, block, lot = page_lot(html)
    as_of = re.search(r'id="dtInput"[^>]*\bvalue="(\d{4}-\d{2}-\d{2})', html) or re.search(
        r'\bvalue="(\d{4}-\d{2}-\d{2})"[^>]*\bid="dtInput"', html
    )
    paid = re.search(r"This account is paid in full as of\s*" + _LONG_DATE, _text(html), re.I)
    paid_on = _long_date(paid.group(1)) if paid else None
    lines = _balance_lines(html)
    if paid_on and lines:
        raise PortalDiscrepancy("The portal says paid in full and also lists open charges.")
    notes = [" ".join(row) for row in table_rows(html, "Notes") if any(row)]
    return PortalBalancePage(
        borough_name=borough,
        block=block,
        lot=lot,
        balance_as_of=_iso_date(as_of.group(1)) if as_of else None,
        lines=lines,
        paid_in_full_as_of=paid_on,
        notes=[note for note in (" ".join(n.split()) for n in notes) if note],
    )


def _balance_lines(html: str) -> list[PortalChargeLine]:
    rows = _checked_rows(html, "Account Balance Details", _BALANCE_COLUMNS)
    summary = _checked_rows(html, "Account Balance Summary", _SUMMARY_COLUMNS)
    if rows is None and summary is None:
        return []
    if rows is None or summary is None:
        raise PortalUnreadable("The portal's balance page is missing one of its tables.")
    *charges, stated = rows or [{}]
    if stated.get("Year") != "Total:":
        raise PortalUnreadable("The portal's balance table has no total.")
    lines = [_charge_line(cells) for cells in charges]
    for column, field in _BALANCE_AMOUNTS.items():
        if sum((getattr(line, field) for line in lines), Decimal(0)) != _money(stated[column]):
            raise PortalDiscrepancy("The portal's charges don't add up to its total.")
    if not summary or summary[-1]["Year"] != "Total:":
        raise PortalUnreadable("The portal's balance summary has no total.")
    if _money(summary[-1]["Total"]) != _money(stated["Total"]):
        raise PortalDiscrepancy("The portal's balance tables have different totals.")
    return lines


def _charge_line(cells: dict[str, str]) -> PortalChargeLine:
    if not cells["Charge Type"]:
        raise PortalUnreadable("The portal lists a charge without saying what it is.")
    line = PortalChargeLine(
        tax_year=_year(cells["Year"]),
        period=cells["Period"] or None,
        charge_type=cells["Charge Type"],
        account_id=cells["Account ID"] or None,
        due_on=_short_date(cells["Due Date"]),
        charge=_money(cells["Charge Amt."]),
        # Blank here can only mean none: the row has to add up without it.
        discount=_money(cells["Discount"] or "0"),
        interest=_money(cells["Interest"] or "0"),
        fees=_money(cells["Other/Fees"] or "0"),
        total=_money(cells["Total"]),
    )
    if line.charge + line.discount + line.interest + line.fees != line.total:
        raise PortalDiscrepancy("One of the portal's charges doesn't add up to its total.")
    return line


def parse_payments(html: str) -> tuple[list[PortalPayment], bool]:
    """Each payment, newest first, and whether the page is one that lists payments.

    The details table says what each payment paid, so it is preferred; the
    summary table, one row per payment, is read when it is the only one. Raises
    as ``parse_balance`` does when a table can't be read or doesn't add up.
    """
    rows = _checked_rows(html, "Payment Details", _PAYMENT_DETAIL_COLUMNS)
    if rows is None:
        rows = _checked_rows(html, "Payments", _PAYMENT_COLUMNS)
    if rows is None:
        return [], "-- No Data --" in _text(html)
    payments: list[PortalPayment] = []
    running = {"Total:": Decimal(0), "year": Decimal(0)}
    for cells in rows:
        amount = _money(cells["Amount"])
        if "Total:" in cells.values():
            stated, running["Total:"] = running["Total:"], Decimal(0)
        elif re.fullmatch(r"\d{4} Total:", cells["Payment #"]):
            stated, running["year"] = running["year"], Decimal(0)
        else:
            running = {name: total + amount for name, total in running.items()}
            payments.append(
                PortalPayment(
                    paid_on=_short_date(cells["Payment Activity Date"]),
                    credited_on=_short_date(cells["Payment Credited Date"]),
                    reference=cells["Payment #"] or None,
                    charge_type=cells.get("Charge Type") or None,
                    payment_type=cells.get("Payment Type") or None,
                    account_id=cells.get("Account ID") or None,
                    tax_year=_year(cells.get("Year")),
                    period=cells.get("Period") or None,
                    amount=-amount,
                )
            )
            continue
        if stated != amount:
            raise PortalDiscrepancy("The portal's payments don't add up to its total.")
    if running["Total:"] and running["year"]:
        raise PortalUnreadable("The portal's payment table has no total.")
    payments.sort(key=lambda p: (p.paid_on or date.min, p.credited_on or date.min), reverse=True)
    return payments, True


def _checked_rows(
    html: str, table_id: str, columns: tuple[str, ...]
) -> list[dict[str, str]] | None:
    """The table's rows by column name, None without the table; raises if it has changed."""
    opened = re.findall(_TABLE_OPEN.format(re.escape(table_id)), html, re.I)
    if not opened:
        return None
    rows = table_rows(html, table_id)
    if len(opened) > 1 or not rows or tuple(rows[0]) != columns:
        raise PortalUnreadable("One of the portal's tables isn't laid out as expected.")
    if any(len(row) != len(columns) for row in rows):
        raise PortalUnreadable("One of the portal's tables has an incomplete row.")
    return [dict(zip(columns, row, strict=True)) for row in rows[1:]]


def table_rows(html: str, table_id: str) -> list[list[str]]:
    """A datalet table's rows, by the table's id, as text cells."""
    match = re.search(
        _TABLE_OPEN.format(re.escape(table_id)) + r"(.*?)</table>",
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


def _money(value: str) -> Decimal:
    """An amount as the portal writes it. Blank or anything else raises; it is never zero."""
    match = _AMOUNT.fullmatch(value.strip())
    if not match:
        raise PortalUnreadable("The portal shows an amount that can't be read.")
    amount = Decimal(match["amount"].replace(",", ""))
    return -amount if match["minus"] or match["open"] else amount


def _year(value: str | None) -> int | None:
    if not value:
        return None
    if not re.fullmatch(r"(?:19|20|21)\d\d", value):
        raise PortalUnreadable("The portal shows a year that can't be read.")
    return int(value)


def _short_date(value: str) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError:
        raise PortalUnreadable("The portal shows a date that can't be read.") from None


def _iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _long_date(value: str) -> date | None:
    try:
        return datetime.strptime(" ".join(value.split()), "%B %d, %Y").date()
    except ValueError:
        return None
