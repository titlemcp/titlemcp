"""What this connector alerts on, in wording that names no property."""

from __future__ import annotations

from title_mcp.observability import AlertRule, AlertSeverity

_CRITICAL = {
    "wrong_lot_returned": (
        "The portal showed a different lot than the one asked for. The page was not used.",
        "Look the lot up on the portal by hand. If it repeats, set "
        "TITLE_MCP_NYC_DOF_PORTAL_ENABLED=false and check the search request.",
    ),
    "totals_do_not_reconcile": (
        "Amounts on a portal page don't add up to the page's own totals. They were not used.",
        "Compare the page with parse_balance and parse_payments; a column may have changed.",
    ),
    "possible_false_paid": (
        "The portal says an account is paid in full, but the snapshot had open charges that no "
        "payment accounts for. The balance was returned as unknown.",
        "Find the lookup by its correlation ID and confirm the account with NYC Finance.",
    ),
    "unexpected_page": (
        "A portal page isn't laid out as expected, so its amounts were not used.",
        "Open the portal and compare the page with the fixtures; the parser may need updating.",
    ),
    "portal_blocked": (
        "The portal answered with a CAPTCHA, a refusal or a block page. Requests have stopped.",
        "Don't work around it. Check the portal by hand and contact NYC Finance if it lasts.",
    ),
    "portal_rate_limited": (
        "The portal keeps answering that there are too many requests. Requests have stopped.",
        "Raise TITLE_MCP_NYC_DOF_PORTAL_MIN_INTERVAL_SECONDS and check for a bulk job.",
    ),
    "circuit_open": (
        "The circuit breaker opened: live lookups have stopped after a refusal or repeated "
        "failures.",
        "Check that the portal is up. Lookups try it again by themselves after the pause.",
    ),
    "no_source_answered": (
        "Neither the portal nor the snapshot answered, so a lookup failed.",
        "Check outbound network access, then the portal and NYC Open Data.",
    ),
    "lookup_error": (
        "A lookup stopped on an unexpected error.",
        "Find the lookup by its correlation ID and reproduce it.",
    ),
}
_WARNING = {
    "portal_unavailable": (
        "The portal didn't answer a lookup.",
        "None if it is rare. Repeated failures open the circuit breaker.",
    ),
    "portal_throttled": (
        "The portal said there were too many requests. Requests wait as long as it asked.",
        "Check for a bulk job if it repeats.",
    ),
    "portal_busy": (
        "Too many lookups were waiting for the portal.",
        "Check for a bulk job; lookups go to the portal one at a time.",
    ),
    "payments_unavailable": (
        "The payment history couldn't be read. The verified balance was still returned.",
        "Open a payment history on the portal and compare it with the fixtures.",
    ),
    "snapshot_fallback": (
        "The quarterly snapshot was used in place of the live portal.",
        "See the portal alert with the same correlation ID.",
    ),
    "open_data_unavailable": (
        "NYC Open Data couldn't be read, so live balances weren't compared with the snapshot.",
        "Check data.cityofnewyork.us if it lasts.",
    ),
    "unmatched_charges": (
        "The snapshot and the portal disagree on a charge, so no total was returned.",
        "Find the lookup by its correlation ID and confirm the charge with NYC Finance.",
    ),
    "malformed_values": (
        "A charge has a missing or unreadable amount, date or year. It was left unknown.",
        "Check the dataset's columns if it repeats.",
    ),
    "snapshot_does_not_add_up": (
        "A snapshot balance differs from what was billed less what was collected.",
        "Confirm the charge with NYC Finance.",
    ),
    "missing_source_date": (
        "A source didn't say how current its data is.",
        "Check the date on the portal's search page and the dataset's extract date.",
    ),
    "stale_data": (
        "A source's data is older than expected.",
        "Check whether NYC Finance has published newer data.",
    ),
    "ambiguous_property": (
        "A lookup couldn't settle on one lot, so nothing was read.",
        "None if it is rare. Many can mean GeoSearch or a City dataset has changed.",
    ),
    "unsure_rate_high": (
        "More lookups than expected were partial or unknown.",
        "Look at the other alerts and the source_monitoring counts on the runtime resource.",
    ),
}

RULES = {
    code: AlertRule(code=code, severity=severity, reason=reason, action=action)
    for severity, rules in (
        (AlertSeverity.CRITICAL, _CRITICAL),
        (AlertSeverity.WARNING, _WARNING),
    )
    for code, (reason, action) in rules.items()
}

#: Problems with the portal itself, over once it gives a page again. A problem with
#: one lot's page isn't here: another lot reading well doesn't end it.
PORTAL_CODES = (
    "portal_blocked",
    "portal_rate_limited",
    "portal_throttled",
    "portal_unavailable",
    "portal_busy",
    "circuit_open",
    "snapshot_fallback",
    "no_source_answered",
)
