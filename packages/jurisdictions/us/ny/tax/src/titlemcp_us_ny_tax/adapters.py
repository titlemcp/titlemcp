from __future__ import annotations

from title_mcp.adapters.base import AdapterPlan, JurisdictionScope
from title_mcp.domain.models import RiskLevel, WorkflowAction, WorkflowKind, WorkflowRequest
from titlemcp_us_ny_tax.connector import nyc_borough


class NewYorkCityTaxCertificateAdapter:
    """Plans confirming a New York City lot's property tax before closing."""

    adapter_id = "us-ny-nyc-tax-certificate"
    priority = 210
    workflow_kinds = frozenset({WorkflowKind.TAX_CERTIFICATE})
    scope = JurisdictionScope(country="US", state="NY")

    def supports(self, jurisdiction) -> bool:
        return nyc_borough(jurisdiction) is not None

    async def plan(self, request: WorkflowRequest) -> AdapterPlan:
        return AdapterPlan(
            adapter_id=self.adapter_id,
            jurisdiction=request.jurisdiction,
            kind=request.kind,
            required_review=True,
            risk_level=RiskLevel.MEDIUM,
            steps=[
                WorkflowAction(
                    label="Find the tax lot",
                    description=(
                        "Run nyc_property_tax_search with the address, and the unit for a "
                        "condominium. It takes a lot only at the exact address, matches a "
                        "condominium unit to its own lot, and says so when the address fits "
                        "several lots or none."
                    ),
                    metadata={"tool": "nyc_property_tax_search", "source_kind": "tax_authority"},
                ),
                WorkflowAction(
                    label="Read the lot's charges",
                    description=(
                        "Each installment's tax, discount, interest and fees, the other "
                        "agencies' charges billed with it, what is past due and what is "
                        "upcoming, and the payments."
                    ),
                ),
                WorkflowAction(
                    label="Get the payoff and the water and sewer charges",
                    description=(
                        "Interest grows daily on late charges: get the payoff to the closing "
                        "date from NYC Finance. Water and sewer come from a DEP title read."
                    ),
                ),
                WorkflowAction(
                    label="Review taxes, charges and liens",
                    description=(
                        "A reviewer confirms the taxes, charges and any tax lien sale against "
                        "the commitment."
                    ),
                ),
            ],
            routing_hints={"country": "US", "state": "NY", "source": "tax_authority"},
        )
