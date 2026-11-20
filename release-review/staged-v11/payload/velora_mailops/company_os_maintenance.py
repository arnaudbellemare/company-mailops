"""Maintenance workflow boundary: Company OS owns work and approval state.

No local task store, approval decisions, provider mutations, or send callback.
Use with MailSyncService so a failed canonical write prevents checkpointing.
Bindings are supplied from approved building records, never inferred here.
"""

import hashlib
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote, urlencode

from .company_os_gateway import CompanyOsGatewayClient
from .engine import EngineOptions, MailOperationsEngine
from .models import EmailMessage


class CompanyOsMaintenance:
    def __init__(self, gateway: CompanyOsGatewayClient, company_id: str,
                 mailbox: str, connector_key: str):
        if not all(value.strip() for value in (company_id, mailbox, connector_key)):
            raise ValueError("Company, mailbox, and connected connector are required")
        uuid.UUID(company_id)
        self.gateway = gateway
        self.company_id = company_id
        self.mailbox = mailbox.strip().lower()
        self.connector_key = connector_key
        self.base = "/api/company/companies/" + quote(company_id, safe="")

    def case_ref(self, conversation_id: str) -> str:
        if not conversation_id.strip():
            raise ValueError("A stable conversation identity is required")
        identity = self.mailbox + "\0" + conversation_id
        return "maintenance:" + hashlib.sha256(identity.encode()).hexdigest()

    def case(self, ref: str) -> Optional[Dict[str, Any]]:
        after = ""
        seen = set()
        while True:
            query = {"kind": "case", "limit": "200", "include_deleted": "true"}
            if after:
                query["after_id"] = after
            page = self.gateway.request("GET", self.base + "/external-records?" + urlencode(query))
            for record in page["records"]:
                if record["source_system"] == "mailops" and record["external_ref"] == ref:
                    if record.get("deleted_at"):
                        raise ValueError("Tombstoned case requires operator review")
                    return record
            after = page.get("next_after_id")
            if not after:
                return None
            if after in seen:
                raise RuntimeError("External-record pagination did not advance")
            seen.add(after)

    def _publish(self, ref: str, payload: Dict[str, Any], current=None):
        if current and current["payload"] == payload:
            return current
        version = int(current["source_version"]) + 1 if current else 1
        receipt = self.gateway.request(
            "PUT", self.base + "/external-records/case/" + quote(ref, safe=""),
            {"source_system": "mailops", "source_version": version, "payload": payload},
        )
        return {"payload": payload, "source_version": version, "receipt": receipt}

    def intake(self, message: EmailMessage, binding: Dict[str, str]):
        required = ("company_id", "property_ref", "unit_ref", "evidence_ref", "owner")
        if any(not str(binding.get(key, "")).strip() for key in required):
            raise ValueError("Verified company/property/unit binding, evidence, and owner are required")
        if binding["company_id"] != self.company_id:
            raise ValueError("Building binding belongs to another company")
        ref = self.case_ref(message.conversation_id)
        current = self.case(ref)
        if current:
            for key in required:
                if current["payload"]["binding"][key] != binding[key]:
                    raise ValueError("Case binding changed; operator review is required")
            if (current["payload"]["status"] == "completed"
                    and message.stable_identity not in current["payload"]["source_messages"]):
                raise ValueError("New message on a completed case requires operator review")
        # The gateway deduplicates both message delivery and conversation tasks.
        incoming = self.gateway.request("POST", self.base + "/gateway/inbound", {
            "platform": "email", "externalWorkspaceId": self.mailbox,
            "externalThreadId": message.conversation_id,
            "externalMessageId": message.stable_identity,
            "senderRef": message.sender.address,
            "connectorKey": self.connector_key, "ownerPersona": binding["owner"],
            "text": "{}\nProperty: {}\nUnit: {}\nBinding evidence: {}\n{}".format(
                message.subject, binding["property_ref"], binding["unit_ref"],
                binding["evidence_ref"], message.body_preview),
        })
        payload = dict(current["payload"]) if current else {
            "title": message.subject, "status": "open", "owner": binding["owner"],
            "binding": dict(binding), "task_id": incoming["task_id"],
            "conversation_id": message.conversation_id, "source_messages": [],
            "next_action": "Review severity and prepare acknowledgement",
        }
        if payload["task_id"] != incoming["task_id"]:
            raise RuntimeError("Canonical conversation task identity changed")
        sources = list(payload["source_messages"])
        if message.stable_identity not in sources:
            sources.append(message.stable_identity)
        payload["source_messages"] = sources
        return self._publish(ref, payload, current)

    def propose_reply(self, ref: str, text: str, *, thread_id: str = ""):
        current = self.case(ref)
        if not current or not text.strip():
            raise ValueError("An existing case and nonempty reply are required")
        payload = current["payload"]
        if payload["status"] == "completed":
            raise ValueError("Completed case requires operator review before further replies")
        destination = thread_id or payload["conversation_id"]
        # Content and destination produce a stable retry identity. An edited
        # proposal gets a different key; Company OS independently binds grants.
        digest = hashlib.sha256((ref + "\0" + destination + "\0" + text).encode()).hexdigest()
        return self.gateway.queue_outbound(
            self.company_id, platform="email", external_workspace_id=self.mailbox,
            external_thread_id=destination, idempotency_key="maintenance:" + digest,
            task_id=payload["task_id"], text=text, connector_key=self.connector_key,
            artifact_refs=[payload["binding"]["evidence_ref"]],
        )

    def record_followup(self, ref: str, delivery_receipt: str, due_at: str):
        if not delivery_receipt.strip() or not due_at.strip():
            raise ValueError("Delivery evidence and follow-up deadline are required")
        deadline = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
        if deadline.tzinfo is None:
            raise ValueError("Follow-up deadline must include a timezone")
        current = self.case(ref)
        if not current or current["payload"]["status"] == "completed":
            raise ValueError("An open case is required")
        payload = dict(current["payload"])
        payload.update(status="waiting", due_at=due_at,
                       next_action="Follow up with contractor",
                       delivery_evidence_ref=delivery_receipt)
        return self._publish(ref, payload, current)

    def record_completion(self, ref: str, evidence_ref: str):
        if not evidence_ref.strip():
            raise ValueError("Completion evidence is required")
        current = self.case(ref)
        if not current:
            raise ValueError("An existing case is required")
        task = self.gateway.request("GET", self.base + "/tasks/" + quote(current["payload"]["task_id"], safe=""))
        # Task verification/closure stays behind Company OS's existing gates.
        # An external-record update must never bypass those gates.
        if task["state"] not in ("done", "closed"):
            raise ValueError("Canonical task must be verified and closed in Company OS first")
        payload = dict(current["payload"])
        payload.update(status="completed", completion_evidence_ref=evidence_ref,
                       next_action="", due_at=None)
        return self._publish(ref, payload, current)


class CanonicalMaintenanceEngine:
    """MailSyncService-compatible composition of shadow analysis and ingestion.

The resolver returns approved bindings for maintenance messages and None for
out-of-scope messages. Missing/ambiguous bindings must raise for operator review.
Cursor persistence remains owned by MailSyncService's processing checkpoint.
"""

    def __init__(self, engine: MailOperationsEngine, workflow: CompanyOsMaintenance,
                 resolve_binding: Callable[[EmailMessage], Optional[Dict[str, str]]]):
        if engine.company_id != workflow.company_id:
            raise ValueError("Engine and canonical workflow company must agree")
        self.engine = engine
        self.outlook = engine.outlook
        self.workflow = workflow
        self.resolve_binding = resolve_binding

    def run(self, messages=None, options=None):
        options = options or EngineOptions()
        if options.create_tasks or options.create_drafts or options.apply_categories:
            raise ValueError("Canonical maintenance uses shadow analysis; local/provider writes are disabled")
        selected = list(messages or [])
        # Resolve everything before task ingestion; reject ambiguous unit data.
        bindings = [(message, self.resolve_binding(message)) for message in selected if not message.is_outbound]
        results = self.engine.run(messages=selected, options=options)
        for message, binding in bindings:
            if binding is not None:
                self.workflow.intake(message, binding)
        return results
