from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple


STANDARD_ENTITIES = {
    "person", "organization", "lead", "deal", "pipeline", "stage", "product",
    "activity", "communication", "document", "project", "user", "webhook",
    "note",
}
STANDARD_ACTIONS = {
    "list", "search", "read", "create", "update", "delete", "archive",
    "link", "unlink", "convert", "advance", "log", "download", "upload",
}
RISK_LEVELS = {"read", "low", "medium", "high", "critical"}
AUTH_TYPES = {
    "none", "api_key", "bearer", "oauth2_client_credentials",
    "oauth2_authorization_code", "custom",
}
PAGINATION_STYLES = {"none", "offset", "page", "cursor", "link"}


def heuristic_tool_is_read_only(name: str) -> bool:
    tokens = re.split(r"[^a-z0-9]+", name.lower())
    read_verbs = {"get", "list", "search", "find", "read", "query", "lookup", "fetch", "describe"}
    write_verbs = {
        "create", "update", "delete", "remove", "send", "write", "set", "schedule", "book",
        "cancel", "log", "add", "purge", "archive", "merge", "deactivate", "revoke",
        "restore", "assign", "transfer", "import", "upload", "sync", "execute",
        # Money and commitment verbs. Omitting these let a name such as
        # "get_invoice_and_charge" read as read-only and skip approval entirely.
        "charge", "pay", "payment", "refund", "bill", "issue", "confirm", "quote",
        "promise", "commit", "sign", "approve", "reject", "convert", "close", "post",
        "submit", "apply", "process", "capture", "void", "credit", "debit", "move",
        "subscribe", "unsubscribe", "enable", "disable", "grant", "reset", "rotate",
    }
    if any(value in write_verbs for value in tokens):
        return False
    return any(value in read_verbs for value in tokens)


@dataclass(frozen=True)
class OperationCapability:
    entity: str
    action: str
    tool: str
    risk: str
    idempotent: bool
    approval_required: bool
    notes: str = ""

    @property
    def key(self) -> str:
        return "{}.{}".format(self.entity, self.action)

    @property
    def read_only(self) -> bool:
        return self.risk == "read"


class CRMCapabilityManifest:
    """Validated provider-neutral contract for one CRM adapter."""

    def __init__(self, value: Optional[Mapping[str, Any]] = None) -> None:
        self.value = dict(value or {})
        self.schema_version = int(self.value.get("schema_version", 1))
        self.provider = str(self.value.get("provider") or "generic-mcp")
        self.authentication = dict(self.value.get("authentication") or {"type": "custom"})
        self.resources = dict(self.value.get("resources") or {})
        self.pagination = dict(self.value.get("pagination") or {"style": "none"})
        self.deltas = dict(self.value.get("deltas") or {"supported": False})
        self.webhooks = dict(self.value.get("webhooks") or {"supported": False})
        self.limits = dict(self.value.get("limits") or {})
        self.unsupported_operations = sorted(set(self.value.get("unsupported_operations") or []))
        self._operations: Dict[Tuple[str, str], OperationCapability] = {}
        self._tool_policies: Dict[str, OperationCapability] = {}
        self.validate()

    def validate(self) -> None:
        if self.schema_version != 1:
            raise ValueError("Unsupported CRM capability schema version")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", self.provider):
            raise ValueError("Invalid CRM capability provider")
        auth_type = str(self.authentication.get("type") or "")
        if auth_type not in AUTH_TYPES:
            raise ValueError("Unsupported CRM authentication type")
        secret_names = self.authentication.get("secret_names", [])
        if not isinstance(secret_names, list) or not all(
            re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(value)) for value in secret_names
        ):
            raise ValueError("CRM authentication secret_names must be uppercase identifiers")
        style = str(self.pagination.get("style") or "none")
        if style not in PAGINATION_STYLES:
            raise ValueError("Unsupported CRM pagination style")
        for section_name, section in (("deltas", self.deltas), ("webhooks", self.webhooks)):
            if not isinstance(section.get("supported", False), bool):
                raise ValueError("CRM {} supported flag must be boolean".format(section_name))
        for name, limit in self.limits.items():
            if not isinstance(limit, int) or limit < 0:
                raise ValueError("CRM limit {} must be a non-negative integer".format(name))
        if not isinstance(self.resources, dict):
            raise ValueError("CRM capabilities resources must be an object")
        for entity, definition in self.resources.items():
            if entity not in STANDARD_ENTITIES:
                raise ValueError("Unsupported CRM resource: {}".format(entity))
            if not isinstance(definition, dict):
                raise ValueError("CRM resource definitions must be objects")
            field_mappings = definition.get("field_mappings", {})
            if not isinstance(field_mappings, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in field_mappings.items()
            ):
                raise ValueError("CRM field mappings must map strings to strings")
            operations = definition.get("operations", {})
            if not isinstance(operations, dict):
                raise ValueError("CRM resource operations must be an object")
            for action, raw in operations.items():
                if action not in STANDARD_ACTIONS:
                    raise ValueError("Unsupported CRM operation: {}.{}".format(entity, action))
                if not isinstance(raw, dict):
                    raise ValueError("CRM operation definitions must be objects")
                tool = str(raw.get("tool") or "")
                risk = str(raw.get("risk") or "")
                if not tool:
                    raise ValueError("CRM operation tool is required")
                if risk not in RISK_LEVELS:
                    raise ValueError("Unsupported CRM operation risk")
                capability = OperationCapability(
                    entity=entity,
                    action=action,
                    tool=tool,
                    risk=risk,
                    idempotent=bool(raw.get("idempotent", risk == "read")),
                    approval_required=bool(raw.get("approval_required", risk != "read")),
                    notes=str(raw.get("notes") or ""),
                )
                if risk != "read" and not capability.approval_required:
                    raise ValueError("CRM write operations must require approval")
                if tool in self._tool_policies:
                    raise ValueError("CRM tool may map to only one canonical operation")
                self._operations[(entity, action)] = capability
                self._tool_policies[tool] = capability
        for operation in self.unsupported_operations:
            parts = operation.split(".", 1)
            if len(parts) != 2 or parts[0] not in STANDARD_ENTITIES or parts[1] not in STANDARD_ACTIONS:
                raise ValueError("Invalid unsupported CRM operation")
            if tuple(parts) in self._operations:
                raise ValueError("CRM operation cannot be supported and unsupported")

    def operation(self, entity: str, action: str) -> Optional[OperationCapability]:
        return self._operations.get((entity, action))

    def plan_operation(self, entity: str, action: str) -> Dict[str, Any]:
        key = "{}.{}".format(entity, action)
        operation = self.operation(entity, action)
        if operation:
            return {
                "supported": True, "operation": key, "tool": operation.tool,
                "risk": operation.risk, "read_only": operation.read_only,
                "approval_required": operation.approval_required,
                "idempotent": operation.idempotent, "notes": operation.notes,
            }
        reason = "explicitly_unsupported" if key in self.unsupported_operations else "not_declared"
        return {
            "supported": False, "operation": key, "tool": "", "risk": "high",
            "read_only": False, "approval_required": True, "idempotent": False,
            "reason": reason,
        }

    def tool_policy(self, tool_name: str) -> Dict[str, Any]:
        operation = self._tool_policies.get(tool_name)
        if operation:
            result = self.plan_operation(operation.entity, operation.action)
            result["declared"] = True
            return result
        # Once an adapter declares a capability contract, every server tool not
        # present in that contract is unknown and therefore a protected write.
        # Legacy integrations with no contract retain conservative name-based
        # read compatibility until they are upgraded.
        read_only = heuristic_tool_is_read_only(tool_name) if not self._operations else False
        return {
            "supported": True,
            "declared": False,
            "operation": "custom.{}".format(tool_name),
            "tool": tool_name,
            "risk": "read" if read_only else "high",
            "read_only": read_only,
            "approval_required": not read_only,
            "idempotent": read_only,
            "reason": "undeclared_tool_defaults_to_{}".format("read" if read_only else "protected_write"),
        }

    def report(self, server_tools: Optional[Iterable[Mapping[str, Any]]] = None) -> Dict[str, Any]:
        live_discovery = server_tools is not None
        live_names = {
            str(value.get("name") or "") for value in (server_tools or ()) if value.get("name")
        }
        operations = []
        for operation in sorted(self._operations.values(), key=lambda value: value.key):
            value = self.plan_operation(operation.entity, operation.action)
            value["available"] = operation.tool in live_names if live_discovery else None
            operations.append(value)
        declared_names = set(self._tool_policies)
        unknown = [self.tool_policy(name) for name in sorted(live_names - declared_names)]
        return {
            "schema_version": self.schema_version,
            "provider": self.provider,
            "authentication": self.authentication,
            "resources": sorted(self.resources),
            "operations": operations,
            "pagination": self.pagination,
            "deltas": self.deltas,
            "webhooks": self.webhooks,
            "limits": self.limits,
            "unsupported_operations": self.unsupported_operations,
            "missing_declared_tools": sorted(declared_names - live_names) if live_discovery else [],
            "undeclared_server_tools": unknown,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provider": self.provider,
            "authentication": self.authentication,
            "resources": self.resources,
            "pagination": self.pagination,
            "deltas": self.deltas,
            "webhooks": self.webhooks,
            "limits": self.limits,
            "unsupported_operations": self.unsupported_operations,
        }
