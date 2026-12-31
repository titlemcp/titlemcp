from __future__ import annotations

from title_mcp.adapters.base import JurisdictionScope
from title_mcp.capabilities import CapabilityManifest, CapabilityType
from title_mcp.domain.models import WorkflowKind
from titlemcp_us_ny_tax.bbl import BOROUGH_COUNTIES


def capability_manifest() -> CapabilityManifest:
    return CapabilityManifest(
        capability_id="us-ny-tax",
        name="New York City Property Tax",
        version="0.1.0",
        package_name="titlemcp-us-ny-tax",
        capability_types=[
            CapabilityType.WORKFLOW_ADAPTER,
            CapabilityType.GOVERNMENT_SOURCE,
        ],
        jurisdiction_scopes=[
            JurisdictionScope(country="US", state="NY", county=county)
            for county in BOROUGH_COUNTIES.values()
        ],
        workflow_kinds=[WorkflowKind.TAX_CERTIFICATE],
        entry_points={
            "title_mcp.adapters": "titlemcp_us_ny_tax.adapters:NewYorkCityTaxCertificateAdapter",
            "title_mcp.sources": "titlemcp_us_ny_tax.connector:NewYorkCityTaxConnector",
            "title_mcp.toolsets": "titlemcp_us_ny_tax.toolsets:NewYorkCityTaxToolset",
        },
        review_required=True,
        metadata={
            "sources": ["us-ny-nyc-dof-tax"],
            "open_data": ["scjx-j6np", "64uk-42ks", "eguu-7ie3"],
            "portal": "on unless TITLE_MCP_NYC_DOF_PORTAL_ENABLED is false",
        },
    )
