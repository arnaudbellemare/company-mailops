import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .beads import TaskStore
from .database import StateStore
from .drafts import DraftGenerator
from .documents import AttachmentSyncService
from .folders import FolderPlanner
from .invoices import InvoiceReconciler
from .intelligence import BusinessMemory
from .models import (
    DraftProposal,
    EmailMessage,
    InvoiceState,
    MutationProposal,
    WorkflowState,
    merge_categories,
)
from .outlook import OutlookClient
from .rules import RuleEngine
from .tasks import build_task_candidate


@dataclass
class EngineOptions:
    apply_categories: bool = False
    create_tasks: bool = False
    create_drafts: bool = False
    propose_folders: bool = True


@dataclass
class ProcessResult:
    message_id: str
    topic: str
    workflow: List[str]
    rule_id: str
    task_id: str = ""
    draft_id: str = ""
    invoice_state: str = "none"
    proposals: List[MutationProposal] = field(default_factory=list)


class MailOperationsEngine:
    def __init__(
        self,
        outlook: OutlookClient,
        tasks: TaskStore,
        state: StateStore,
        rules: RuleEngine,
        drafts: Optional[DraftGenerator] = None,
        company_id: str = "gestion-velora",
    ) -> None:
        self.outlook = outlook
        self.tasks = tasks
        self.state = state
        self.rules = rules
        self.company_id = company_id
        self.drafts = drafts or DraftGenerator()
        self.invoices = InvoiceReconciler(state)
        self.folders = FolderPlanner(state)
        self.memory = BusinessMemory(state, company_id=company_id)
        self.last_attachment_sync: Dict[str, object] = {"messages": 0, "attachments": 0, "failures": 0}

    def process_message(self, message: EmailMessage, options: EngineOptions = None) -> ProcessResult:
        options = options or EngineOptions()
        classification = self.rules.classify(message)
        if message.is_outbound:
            # Sent mail is retained as conversation/template context, never as a
            # new inbound task, draft, category write, or folder proposal.
            classification.actionable = False
            classification.workflow.clear()
            self.state.upsert_message(message, classification)
            self.memory.ingest(message, classification)
            return ProcessResult(
                message_id=message.id,
                topic=classification.topic.value,
                workflow=[],
                rule_id=classification.rule_id,
            )
        invoice_state = self.invoices.process(message, classification)
        if invoice_state in (InvoiceState.PAID, InvoiceState.UNPAID, InvoiceState.OVERDUE):
            classification.workflow.discard(WorkflowState.PAID)
            classification.workflow.discard(WorkflowState.UNPAID)
            classification.workflow.discard(WorkflowState.OVERDUE)
            classification.workflow.add({
                InvoiceState.PAID: WorkflowState.PAID,
                InvoiceState.UNPAID: WorkflowState.UNPAID,
                InvoiceState.OVERDUE: WorkflowState.OVERDUE,
            }[invoice_state])
        elif invoice_state == InvoiceState.NEEDS_REVIEW:
            classification.workflow.discard(WorkflowState.PAID)
            classification.workflow.discard(WorkflowState.UNPAID)
            classification.workflow.discard(WorkflowState.OVERDUE)
            classification.workflow.add(WorkflowState.NEEDS_REVIEW)
            classification.workflow.add(WorkflowState.ACTION_NEEDED)
        proposals: List[MutationProposal] = []

        task_id = ""
        if classification.actionable:
            candidate = build_task_candidate(message, classification)
            existing = self.state.task_link(candidate.dedupe_key)
            if options.create_tasks:
                if existing:
                    task_id = str(existing["bead_id"])
                else:
                    task_id = self.tasks.upsert(candidate)
                    self.state.upsert_task_link(candidate, task_id)
                classification.workflow.add(WorkflowState.TASK_CREATED)
            elif existing:
                task_id = str(existing["bead_id"])
            proposals.append(MutationProposal(
                action="task.upsert", message_id=message.id,
                before={"bead_id": existing["bead_id"] if existing else ""},
                after={"dedupe_key": candidate.dedupe_key, "due_at": candidate.due_at.isoformat()},
                reason="Actionable email request",
            ))

        draft_id = ""
        if classification.actionable:
            proposal = self.drafts.propose(message, classification)
            recommendation = self.memory.recommend(message, classification)
            proposals.append(MutationProposal(
                action="draft.create", message_id=message.id, before={},
                after={
                    "template_id": proposal.template_id,
                    "playbook_id": recommendation.playbook_id,
                    "reviewer_note": proposal.reviewer_note,
                    "evidence": recommendation.evidence,
                    "missing_facts": recommendation.missing_facts,
                    "approval_reasons": recommendation.approval_reasons,
                    "autonomy": asdict(recommendation.autonomy) if recommendation.autonomy else {},
                },
                reason="Context-aware draft proposed; review required",
            ))
            if options.create_drafts:
                draft_id = self.outlook.create_reply_draft(proposal)
                self.state.record_audit("outlook.draft.create", "message", message.id, {}, {"draft_id": draft_id, "template": proposal.template_id})
                classification.workflow.add(WorkflowState.DRAFT_READY)

        self.state.upsert_message(message, classification)
        case_key = self.memory.ingest(message, classification)
        if classification.request_type.value == "safety":
            with self.state.connect(immediate=True) as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO urgent_alerts(message_id,case_key,reason,created_at) VALUES(?,?,?,?)",
                    (message.id, case_key, "Safety-related message requires review", datetime.now(timezone.utc).isoformat()),
                )
        desired = merge_categories(message.categories, classification.desired_categories)
        proposals.insert(0, MutationProposal(
            action="categories.set",
            message_id=message.id,
            before={"categories": message.categories},
            after={"categories": desired},
            reason="{} ({:.0%})".format(classification.rule_id, classification.confidence),
        ))
        if options.apply_categories and desired != message.categories:
            self.outlook.set_categories(message.id, desired)
            self.state.record_audit("outlook.categories.set", "message", message.id, {"categories": message.categories}, {"categories": desired})
        if options.apply_categories and invoice_state == InvoiceState.PAID and classification.task_key:
            for related in self.state.related_messages(classification.task_key):
                if related["id"] == message.id:
                    continue
                previous_categories = json.loads(related["categories_json"])
                paid_categories = merge_categories(previous_categories, [classification.topic.value, WorkflowState.PAID.value])
                self.outlook.set_categories(related["id"], paid_categories)
                self.state.record_audit(
                    "outlook.invoice_categories.reconcile", "message", related["id"],
                    {"categories": previous_categories}, {"categories": paid_categories, "invoice_key": classification.task_key},
                )

        if options.propose_folders:
            for destination in self.folders.propose(message, classification):
                proposals.append(MutationProposal(
                    action="folder.move", message_id=message.id, before={"folder": "Inbox"},
                    after={"folder": destination}, reason="Shadow-mode folder proposal",
                ))

        return ProcessResult(
            message_id=message.id,
            topic=classification.topic.value,
            workflow=sorted(x.value for x in classification.workflow),
            rule_id=classification.rule_id,
            task_id=task_id,
            draft_id=draft_id,
            invoice_state=invoice_state.value,
            proposals=proposals,
        )

    def run(
        self, limit: int = 100, options: EngineOptions = None,
        messages: Optional[List[EmailMessage]] = None,
    ) -> List[ProcessResult]:
        """Process an explicit batch or perform the legacy bounded listing.

        Incremental providers hand the engine an already-fetched delta page.
        Keeping that boundary explicit prevents the engine from issuing a
        second broad mailbox read and lets the sync service checkpoint only
        after the page has been processed successfully.
        """
        selected = list(messages) if messages is not None else self.outlook.list_messages(limit)
        selected = sorted(selected, key=lambda message: message.received_at)
        results = [self.process_message(message, options) for message in selected]
        self.last_attachment_sync = AttachmentSyncService(self.state, self.outlook).sync_messages(selected)
        return results

    def synchronize_sent_reply(self, message: EmailMessage, bead_id: str = "") -> List[str]:
        categories = [x for x in message.categories if x not in (
            WorkflowState.ACTION_NEEDED.value,
            WorkflowState.DRAFT_READY.value,
            WorkflowState.DONE.value,
        )]
        categories.append(WorkflowState.WAITING.value)
        categories = list(dict.fromkeys(categories))
        self.outlook.set_categories(message.id, categories)
        if bead_id:
            self.tasks.update_status(bead_id, "in_progress", "Approved reply sent; waiting on external response")
            self.state.update_task_status(bead_id, "waiting")
        self.state.record_audit("workflow.reply_sent", "message", message.id, {"categories": message.categories}, {"categories": categories, "bead_id": bead_id})
        return categories

    def synchronize_resolution(self, message: EmailMessage, bead_id: str, evidence: str) -> List[str]:
        if not evidence.strip():
            raise ValueError("Resolution evidence is required")
        categories = [x for x in message.categories if x not in (
            WorkflowState.ACTION_NEEDED.value,
            WorkflowState.WAITING.value,
            WorkflowState.DRAFT_READY.value,
            WorkflowState.NEEDS_REVIEW.value,
        )]
        categories.append(WorkflowState.DONE.value)
        categories = list(dict.fromkeys(categories))
        self.outlook.set_categories(message.id, categories)
        self.tasks.update_status(bead_id, "closed", evidence)
        self.state.update_task_status(bead_id, "closed")
        self.state.record_audit(
            "workflow.resolved", "message", message.id,
            {"categories": message.categories},
            {"categories": categories, "bead_id": bead_id, "evidence": evidence},
        )
        return categories

    def due_followups(self, now: datetime = None) -> List[Dict[str, str]]:
        now = now or datetime.now(timezone.utc)
        return self.state.claim_due_followups(now, cooldown_hours=24)


class RuleProvisioner:
    def __init__(self, outlook: OutlookClient, rules: RuleEngine, state: StateStore) -> None:
        self.outlook = outlook
        self.rules = rules
        self.state = state

    def shadow_plan(self) -> List[Dict[str, object]]:
        plan: List[Dict[str, object]] = []
        for index, rule in enumerate(self.rules.rules):
            subject_contains = list(rule.get("subject_contains", []))
            if rule.get("subject_regex") and "actions required" in rule["subject_regex"]:
                subject_contains.append("actions required")
            categories = [rule["topic"]] + [
                value for value in rule.get("workflow", [])
                if value not in (WorkflowState.TASK_CREATED.value, WorkflowState.DRAFT_READY.value)
            ]
            plan.append({
                "displayName": "Velora - {}".format(rule["id"]),
                "sequence": index + 1,
                "isEnabled": False,
                "conditions": {
                    "senderContains": rule.get("from_contains", []),
                    "subjectContains": subject_contains,
                },
                "actions": {"assignCategories": list(dict.fromkeys(categories))},
            })
        return plan

    def shadow_report(self, messages: List[EmailMessage]) -> Dict[str, object]:
        report: Dict[str, Dict[str, object]] = {}
        for message in messages:
            classification = self.rules.classify(message)
            entry = report.setdefault(classification.rule_id, {"matches": 0, "samples": [], "categories": classification.desired_categories})
            entry["matches"] = int(entry["matches"]) + 1
            samples = entry["samples"]
            if isinstance(samples, list) and len(samples) < 3:
                samples.append({
                    "message_id": message.id,
                    "subject": message.subject,
                    "confidence": classification.confidence,
                    "actionable": classification.actionable,
                })
        return {"total_messages": len(messages), "by_rule": report}

    def apply(self, approved: bool = False) -> List[str]:
        if not approved:
            return []
        ids = []
        for definition in self.shadow_plan():
            rule_id = self.outlook.provision_rule(definition)
            ids.append(rule_id)
            self.state.record_audit("outlook.rule.create", "rule", rule_id, {}, definition)
        return ids
