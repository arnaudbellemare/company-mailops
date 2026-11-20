import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

from .database import StateStore
from .drafts import DraftGenerator, template_for
from .models import Classification, EmailAddress, EmailMessage, RequestType, Topic
from .privacy import redact
from .reply_state import decide_reply_state
from .tasks import due_date
from .retrieval import HybridCorrespondenceRetriever, OllamaEmbeddingClient


PLAYBOOKS: List[Dict[str, Any]] = [
    {"id": "maintenance-intake", "name": "Maintenance request received", "request_type": "contractor", "required_facts": ["unit", "location", "photos", "urgency", "access"], "next_action": "Verify responsibility and collect missing scope before dispatch.", "template_id": "maintenance", "sla_hours": 8, "escalation": "Escalate immediately for safety, active water, loss of access, or common-element risk."},
    {"id": "contractor-scheduling", "name": "Contractor scheduling", "request_type": "contractor", "required_facts": ["scope", "price", "start date", "duration", "access", "warranty"], "next_action": "Obtain a complete written schedule and assign coordination ownership.", "template_id": "maintenance", "sla_hours": 8, "escalation": "Board approval is required for non-budgeted work or changed scope."},
    {"id": "access-coordination", "name": "Access coordination", "request_type": "tenant", "required_facts": ["unit", "resident", "access type", "approved date", "handoff method"], "next_action": "Verify authorization and coordinate the approved access method.", "template_id": "tenant-onboarding", "sla_hours": 8, "escalation": "Never disclose reusable codes or grant unverified access."},
    {"id": "invoice-overdue", "name": "Unpaid or overdue invoice", "request_type": "payment", "required_facts": ["invoice number", "customer", "amount", "due date", "ledger state"], "next_action": "Reconcile the ledger and prepare a factual payment follow-up.", "template_id": "payment-review", "sla_hours": 4, "escalation": "Escalate mismatched customer, amount, refund, dispute, or chargeback."},
    {"id": "payment-confirmed", "name": "Payment received", "request_type": "payment", "required_facts": ["invoice number", "customer", "amount", "trusted confirmation"], "next_action": "Reconcile payment and complete the verified fulfillment step.", "template_id": "payment-review", "sla_hours": 4, "escalation": "Do not mark paid without trusted payment evidence."},
    {"id": "coowner-documents", "name": "Co-owner document request", "request_type": "legal", "required_facts": ["unit", "requester authority", "documents", "period", "purpose"], "next_action": "Verify authority, privacy scope, fee, and document versions.", "template_id": "legal-review", "sla_hours": 4, "escalation": "Escalate legal conclusions, privacy ambiguity, or unavailable records."},
    {"id": "complaint-acknowledgement", "name": "Complaint acknowledgement", "request_type": "general", "required_facts": ["issue", "location", "dates", "people involved", "requested remedy"], "next_action": "Acknowledge neutrally, preserve evidence, and assign investigation ownership.", "template_id": "clarification", "sla_hours": 8, "escalation": "Escalate safety, harassment, legal threats, media, or regulator involvement."},
    {"id": "insurance-incident", "name": "Insurance incident", "request_type": "legal", "required_facts": ["incident date", "location", "damage", "photos", "policy or claim", "mitigation"], "next_action": "Preserve evidence, mitigate damage, and verify reporting responsibility.", "template_id": "legal-review", "sla_hours": 1, "escalation": "Escalate active damage, injury, liability admission, or coverage interpretation."},
    {"id": "board-approval", "name": "Board approval required", "request_type": "board", "required_facts": ["scope", "price", "budget status", "options", "recommendation", "deadline"], "next_action": "Prepare options and obtain documented board direction before authorization.", "template_id": "clarification", "sla_hours": 8, "escalation": "Never authorize non-budgeted work without the required approval."},
    {"id": "missing-banking", "name": "Missing banking information", "request_type": "payment", "required_facts": ["transaction reference", "affected account", "error", "secure correction path"], "next_action": "Verify configuration through a secure channel without reproducing banking details.", "template_id": "payment-review", "sla_hours": 4, "escalation": "Escalate suspected fraud or any request to transmit credentials by email."},
    {"id": "tenant-lifecycle", "name": "Tenant onboarding or departure", "request_type": "tenant", "required_facts": ["unit", "resident", "effective date", "lease", "insurance", "signed rules", "access changes"], "next_action": "Collect required records and coordinate approved system/access changes.", "template_id": "tenant-onboarding", "sla_hours": 8, "escalation": "Escalate missing owner authorization, disputed occupancy, or legal ambiguity."},
]

SQUADS: List[Dict[str, Any]] = [
    {"id": "finance", "name": "Finance", "description": "Invoices, payments, arrears and reconciliation", "color": "#a56a11", "review_required": True},
    {"id": "maintenance", "name": "Maintenance", "description": "Repairs, contractors, access to works and safety", "color": "#2e7158", "review_required": True},
    {"id": "leasing", "name": "Leasing", "description": "Tenants, occupancy, access and move coordination", "color": "#1167c5", "review_required": True},
    {"id": "board-legal", "name": "Board / Legal", "description": "Board approvals, insurance, legal and governance", "color": "#a23b37", "review_required": True},
    {"id": "operations", "name": "Operations", "description": "General correspondence, reports and coordination", "color": "#65716d", "review_required": False},
]


@dataclass
class AutonomyDecision:
    level: str
    allowed: List[str]
    requires_review: List[str]
    reason: str


@dataclass
class ReplyRecommendation:
    message_id: str
    case_key: str
    playbook_id: str
    proposed_reply: str
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    missing_facts: List[str] = field(default_factory=list)
    approval_reasons: List[str] = field(default_factory=list)
    confidence: float = 0.0
    autonomy: Optional[AutonomyDecision] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def relationship_type(classification: Classification, text: str) -> str:
    value = text.lower()
    if classification.request_type == RequestType.TENANT:
        return "tenant_or_coowner"
    if classification.request_type == RequestType.CONTRACTOR:
        return "contractor"
    if classification.request_type == RequestType.BOARD:
        return "board"
    if classification.request_type == RequestType.LEGAL:
        return "professional"
    if classification.request_type == RequestType.PAYMENT:
        return "supplier_or_customer"
    if re.search(r"insurance|assurance|courtier|broker|notaire|notary", value):
        return "professional"
    return "unknown"


def normalize_subject(subject: str) -> str:
    return re.sub(r"^(?:(?:re|fw|fwd)\s*:\s*)+", "", subject or "", flags=re.I).strip()


class BusinessMemory:
    def __init__(
        self, state: StateStore, seed_playbooks: bool = True,
        company_id: str = "gestion-velora",
    ) -> None:
        self.state = state
        self.company_id = company_id
        for squad in SQUADS:
            self.state.seed_squad(squad)
        if seed_playbooks:
            for playbook in PLAYBOOKS:
                self.state.seed_playbook(playbook)

    def _case_key(self, message: EmailMessage, classification: Classification) -> str:
        existing = self.state.case_for_conversation(message.conversation_id)
        if existing:
            return str(existing["case_key"])
        if classification.task_key:
            return classification.task_key
        if message.conversation_id:
            return "outlook-conversation:{}".format(message.conversation_id)
        identity = "{}|{}".format(message.sender.address, normalize_subject(message.subject).lower())
        return "correspondence:{}".format(hashlib.sha256(identity.encode()).hexdigest()[:20])

    def ingest(self, message: EmailMessage, classification: Classification) -> str:
        direction = "outbound" if message.is_outbound else "inbound"
        participants: Iterable[EmailAddress] = message.recipients if message.is_outbound else [message.sender]
        for participant in participants:
            if not participant.address or participant.address == "info@gestionvelora.com":
                continue
            self.state.upsert_relationship(
                participant.address,
                participant.name,
                relationship_type(classification, message.searchable_text),
                classification.language.value,
                direction,
                message.id,
            )

        unit = classification.extracted.get("unit", "")
        if unit:
            self.state.upsert_entity("unit:{}".format(unit), "unit", "Unit {}".format(unit), message.id)
        text = message.searchable_text
        if "enticy" in text or "1160 mackay" in text or "1160 rue mackay" in text:
            self.state.upsert_entity("building:enticy", "building", "SDC Enticy — 1160 rue Mackay", message.id)
        project_match = re.search(r"(?:project|projet|travaux)\s+([a-z0-9][a-z0-9 -]{3,50})", text, re.I)
        if project_match:
            project = project_match.group(1).strip(" .,-")
            key = "project:{}".format(hashlib.sha256(project.lower().encode()).hexdigest()[:16])
            self.state.upsert_entity(key, "project", project.title(), message.id)

        case_key = self._case_key(message, classification)
        participant = next((x.address for x in participants if x.address != "info@gestionvelora.com"), "")
        existing = self.state.case_for_conversation(message.conversation_id)
        if not existing:
            rows = self.state.rows("SELECT * FROM cases WHERE case_key=?", (case_key,))
            existing = rows[0] if rows else None
        deadline = due_date(message, classification).isoformat() if classification.actionable else None
        reply = decide_reply_state(
            message,
            classification,
            previous=existing,
            participant=participant,
            reply_due_at=deadline or "",
        )
        self.state.upsert_case(
            case_key, message.conversation_id, normalize_subject(message.subject), classification.topic.value,
            classification.request_type.value, reply.legacy_status, deadline, message.id, classification.confidence,
            direction, participant, occurred_at=message.received_at.isoformat(),
            reply_state=reply.state.value,
            reply_state_reason=reply.reason,
            response_expected=reply.response_expected,
            expected_response=reply.expected_response,
            reply_due_at=reply.reply_due_at,
            follow_up_at=reply.follow_up_at,
        )
        routing = {
            RequestType.PAYMENT: ("finance", "Invoice or payment workflow"),
            RequestType.CONTRACTOR: ("maintenance", "Contractor or maintenance workflow"),
            RequestType.SAFETY: ("maintenance", "Safety review and maintenance escalation"),
            RequestType.TENANT: ("leasing", "Tenant, occupancy or access workflow"),
            RequestType.BOARD: ("board-legal", "Board approval or governance workflow"),
            RequestType.LEGAL: ("board-legal", "Legal or insurance workflow"),
        }
        squad_id, routing_reason = routing.get(
            classification.request_type, ("operations", "General operations workflow")
        )
        if classification.topic == Topic.CONTRACTORS:
            squad_id, routing_reason = "maintenance", "Contractor or maintenance classification"
        elif classification.topic == Topic.TENANTS:
            squad_id, routing_reason = "leasing", "Tenant or leasing classification"
        elif classification.topic in (Topic.FINANCE, Topic.INVOICES):
            squad_id, routing_reason = "finance", "Finance or invoice classification"
        self.state.recommend_case_assignment(
            case_key, "Arnaud Bellemare", squad_id, classification.confidence, routing_reason,
        )
        self.state.record_case_activity(
            case_key,
            "email.sent" if message.is_outbound else "email.received",
            "Sent reply" if message.is_outbound else "Email received",
            normalize_subject(message.subject),
            "Arnaud Bellemare" if message.is_outbound else (message.sender.name or message.sender.address),
            "outlook_message", message.id, occurred_at=message.received_at.isoformat(),
            metadata={"direction": direction, "topic": classification.topic.value},
        )
        self.state.record_case_activity(
            case_key, "workflow.reply_state", "Reply responsibility updated",
            "{} · {}".format(reply.state.value, reply.reason),
            "MailOps", "reply_state", message.id, occurred_at=message.received_at.isoformat(),
            metadata={
                "reply_state": reply.state.value,
                "response_expected": reply.response_expected,
                "waiting_for": reply.waiting_for,
                "follow_up_at": reply.follow_up_at,
            },
        )
        self.state.record_case_activity(
            case_key, "automation.classified", "MailOps classified message",
            "{} · {} · {:.0f}% confidence".format(
                classification.topic.value, classification.rule_id, classification.confidence * 100
            ),
            "MailOps", "classification", message.id, occurred_at=message.received_at.isoformat(),
            metadata={"rule_id": classification.rule_id, "topic": classification.topic.value},
        )
        return case_key

    def select_playbook(self, classification: Classification, message: EmailMessage) -> Dict[str, Any]:
        text = message.searchable_text
        candidates = [x for x in PLAYBOOKS if x["request_type"] == classification.request_type.value]
        if classification.request_type == RequestType.PAYMENT:
            if re.search(r"(?<![a-zA-Z])(?<!un)paid\b|(?<![a-zA-Zé])(?<!im)payé|payment received|paiement reçu", text, re.I):
                return next(x for x in PLAYBOOKS if x["id"] == "payment-confirmed")
            if re.search(r"bank|banque|deposit|dépôt|depot", text, re.I):
                return next(x for x in PLAYBOOKS if x["id"] == "missing-banking")
            return next(x for x in PLAYBOOKS if x["id"] == "invoice-overdue")
        if classification.request_type == RequestType.TENANT and re.search(r"fob|intercom|access|accès|acces|garage", text, re.I):
            return next(x for x in PLAYBOOKS if x["id"] == "access-coordination")
        if classification.request_type == RequestType.LEGAL and re.search(r"insurance|assurance|claim|sinistre", text, re.I):
            return next(x for x in PLAYBOOKS if x["id"] == "insurance-incident")
        if candidates:
            return candidates[0]
        return next(x for x in PLAYBOOKS if x["id"] == "complaint-acknowledgement")

    def autonomy(self, confidence: float, approved_playbook: bool) -> AutonomyDecision:
        if confidence < 0.70:
            return AutonomyDecision("low", [], ["classification", "task", "draft"], "Low-confidence cases require manual triage.")
        if confidence < 0.90:
            return AutonomyDecision("medium", ["suggest_category", "suggest_task", "suggest_draft"], ["all_writes"], "Suggestions are allowed; writes require approval.")
        if not approved_playbook:
            return AutonomyDecision("high", ["categorize", "create_task", "prepare_recommendation"], ["draft_write", "send"], "High confidence, but the playbook is not operator-approved.")
        return AutonomyDecision("very_high", ["categorize", "create_task", "prepare_draft"], ["send", "commitment"], "Approved playbook; complete workflow may be prepared for review.")

    def recommend(self, message: EmailMessage, classification: Classification) -> ReplyRecommendation:
        case_key = self._case_key(message, classification)
        playbook = self.select_playbook(classification, message)
        stored = self.state.rows("SELECT approved FROM playbooks WHERE playbook_id=?", (playbook["id"],))
        approved = bool(stored and stored[0]["approved"])
        draft = DraftGenerator().propose(message, classification)
        settings_rows = self.state.rows(
            "SELECT settings_json FROM companies WHERE company_id=?", (self.company_id,)
        )
        settings = json.loads(settings_rows[0]["settings_json"] or "{}") if settings_rows else {}
        retrieval = None
        evidence = []
        if settings.get("retrieval_hybrid_enabled") is True:
            embedding_client = None
            if settings.get("retrieval_semantic_enabled") is True:
                embedding_client = OllamaEmbeddingClient(
                    model=str(settings.get("retrieval_embedding_model") or "qwen3-embedding:0.6b"),
                    endpoint=str(settings.get("retrieval_embedding_endpoint") or "http://127.0.0.1:11434"),
                    timeout=2.0,
                )
            retrieval = HybridCorrespondenceRetriever(
                self.state, company_id=self.company_id, embedding_client=embedding_client,
            ).retrieve(
                "{}\n{}".format(normalize_subject(message.subject), message.body_preview[:1200]),
                message_id=message.id, case_key=case_key, lane_limit=3, candidate_limit=30,
            )
            for lane, items in retrieval.lanes.items():
                for item in items:
                    evidence.append({
                        "source_id": item.source_id, "source_type": item.source_type,
                        "lane": lane, "title": item.title, "citation": item.citation,
                        "occurred_at": item.occurred_at, "evidence_scope": item.evidence_scope,
                        "can_support_business_facts": item.can_support_business_facts,
                        "warnings": item.warnings, "score": item.score,
                    })
        else:
            precedents = self.state.search_correspondence(
                query=normalize_subject(message.subject), sender=message.sender.address,
                exclude_message_id=message.id, limit=3,
            )
            if len(precedents) < 3:
                extra = self.state.search_correspondence(
                    query=normalize_subject(message.subject), topic=classification.topic.value,
                    exclude_message_id=message.id, limit=3,
                )
                seen = {item["id"] for item in precedents}
                precedents.extend(item for item in extra if item["id"] not in seen)
                precedents = precedents[:3]
            evidence = [{
                "source_id": item["id"], "source_type": "outlook_message",
                "lane": "previous_replies", "title": item["subject"],
                "citation": "mailops://message/{}".format(item["id"]),
                "occurred_at": item["received_at"], "evidence_scope": "style_precedent",
                "can_support_business_facts": False,
                "warnings": ["Style precedent only; do not use it as proof of a business fact."],
            } for item in precedents]
        text = message.searchable_text
        missing = []
        for fact in playbook["required_facts"]:
            simple = fact.lower().replace(" date", "")
            # Match on a word boundary: an unbounded substring test reports "unit" as
            # present because the body says "community", silently concluding a required
            # fact is known and dropping it from the approval reasons.
            present = bool(re.search(r"\b{}\b".format(re.escape(simple)), text))
            if not present and not (
                fact == "unit" and classification.extracted.get("unit")
            ):
                missing.append(fact)
        approval_reasons = []
        if re.search(r"\$|price|prix|fee|frais|refund|remboursement", text, re.I):
            approval_reasons.append("Price, fee, payment, or refund commitment detected.")
        if re.search(r"authorize|autoriser|approve|approuver|legal|liability|responsabilit", text, re.I):
            approval_reasons.append("Authorization, legal, or responsibility decision detected.")
        if re.search(r"\b(?:20\d{2}-\d{2}-\d{2}|tomorrow|demain|monday|lundi)\b", text, re.I):
            approval_reasons.append("Date or schedule commitment detected.")
        if missing:
            approval_reasons.append("Required facts are missing: {}.".format(", ".join(missing)))
        recommendation = ReplyRecommendation(
            message_id=message.id, case_key=case_key, playbook_id=playbook["id"],
            proposed_reply=draft.body, evidence=evidence, missing_facts=missing,
            approval_reasons=approval_reasons, confidence=classification.confidence,
            autonomy=self.autonomy(classification.confidence, approved),
        )
        self.state.record_recommendation(
            message.id, case_key, playbook["id"], draft.body, evidence, missing,
            approval_reasons, classification.confidence,
        )
        self.state.record_case_activity(
            case_key, "automation.recommended", "Reply playbook selected",
            "{} · {} evidence item(s) · {} missing fact(s)".format(
                playbook["name"], len(evidence), len(missing)
            ),
            "MailOps", "recommendation", message.id,
            metadata={
                "playbook_id": playbook["id"], "approval_reasons": approval_reasons,
                "retrieval_query_id": retrieval.query_id if retrieval else "",
                "retrieval_lanes": (
                    {key: len(value) for key, value in retrieval.lanes.items()}
                    if retrieval else {"previous_replies": len(evidence)}
                ),
                "retrieval_mode": "hybrid" if retrieval else "production-baseline",
            },
        )
        return recommendation

    def style_profile(self) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT language,body_preview FROM messages
            WHERE source_folder='sentitems' AND body_preview!='' ORDER BY received_at DESC LIMIT 2000"""
        )
        bodies = [str(row["body_preview"]) for row in rows]
        language_counts: Dict[str, int] = {}
        for row in rows:
            language_counts[row["language"]] = language_counts.get(row["language"], 0) + 1
        greetings = {phrase: sum(body.lower().startswith(phrase.lower()) for body in bodies) for phrase in ("Bonjour", "Hi", "Hello")}
        closings = {phrase: sum(phrase.lower() in body.lower()[-120:] for body in bodies) for phrase in ("Merci", "Thanks", "Thank you")}
        return {
            "sample_size": len(rows),
            "languages": language_counts,
            "average_preview_characters": round(sum(len(body) for body in bodies) / max(1, len(bodies))),
            "greetings": greetings,
            "closings": closings,
            "model_boundary": "Style only; prices, dates, access codes, banking facts, and legal conclusions are excluded.",
        }

    def learning_report(self) -> Dict[str, Any]:
        feedback = self.state.rows(
            """SELECT feedback_type,COUNT(*) AS examples,SUM(approved) AS approvals
            FROM feedback GROUP BY feedback_type ORDER BY examples DESC"""
        )
        repeated = self.state.rows(
            """SELECT feedback_type,corrected_json,COUNT(*) AS examples
            FROM feedback WHERE approved=1 GROUP BY feedback_type,corrected_json
            HAVING COUNT(*)>=3 ORDER BY examples DESC"""
        )
        return {"feedback": feedback, "rule_or_template_candidates": repeated, "style": self.style_profile()}
