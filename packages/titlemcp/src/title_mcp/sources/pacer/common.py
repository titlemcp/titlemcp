from __future__ import annotations

from enum import StrEnum

#: Results per page of an immediate search (PCL API guide, section 12).
PAGE_SIZE = 54
#: The most pages an immediate search can return (PCL API guide, section 5).
MAX_PAGES = 100
#: What one page of search results costs, in cents. The example receipts in the PCL API
#: guide show a ``searchFee`` of ".10" for one billable page; this is the figure used
#: when a response carries no receipt.
PAGE_FEE_CENTS = 10

PCL_GUIDE_URL = "https://pacer.uscourts.gov/help/pacer/pacer-case-locator-pcl-api-user-guide"

BANKRUPTCY_SOURCE_ID = "us-federal-pacer-bankruptcy"
CASE_LOCATOR_SOURCE_ID = "us-federal-pacer-case-locator"


class PacerEnvironment(StrEnum):
    PRODUCTION = "production"
    QA = "qa"


class PacerClientError(RuntimeError):
    pass


class PacerHttpError(PacerClientError):
    """PACER answered with an HTTP error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class PacerNotSentError(PacerClientError):
    """A request was refused here, before anything went to PACER."""
