from __future__ import annotations

from typing import Any, Dict, List

from .crm_capabilities import CRMCapabilityManifest
from .crm_mcp import CRMIntegrationRegistry, MCPStdioClient


class CRMAdapterSDK:
    """Capability-aware facade over registered MCP CRM providers."""

    def __init__(self, registry: CRMIntegrationRegistry) -> None:
        self.registry = registry

    def manifest(self, integration_id: str, require_enabled: bool = True) -> CRMCapabilityManifest:
        integration = self.registry.get(integration_id, require_enabled=require_enabled)
        return CRMCapabilityManifest(integration.get("capabilities") or {})

    def plan_operation(self, integration_id: str, entity: str, action: str) -> Dict[str, Any]:
        result = self.manifest(integration_id).plan_operation(entity, action)
        result["integration_id"] = integration_id
        return result

    def plan_tool(self, integration_id: str, tool_name: str) -> Dict[str, Any]:
        result = self.manifest(integration_id).tool_policy(tool_name)
        result["integration_id"] = integration_id
        return result

    def describe(
        self, integration_id: str, live: bool = False, timeout: float = 20.0,
    ) -> Dict[str, Any]:
        integration = self.registry.get(integration_id, require_enabled=live)
        tools: List[Dict[str, Any]] = []
        if live:
            with MCPStdioClient(integration, timeout) as client:
                tools = client.tools()
        report = CRMCapabilityManifest(integration.get("capabilities") or {}).report(
            tools if live else None
        )
        return {
            "integration_id": integration_id,
            "display_name": integration.get("display_name") or integration_id,
            "enabled": bool(integration.get("enabled")),
            "live_discovery": live,
            "capabilities": report,
        }
