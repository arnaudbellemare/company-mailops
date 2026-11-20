import argparse
import getpass
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

from .beads import BeadsTaskStore, MemoryTaskStore
from .autopilots import AutopilotService
from .agents import AgentSupervisor
from .database import StateStore
from .drafts import TemplateLearning
from .dashboard import ExecutiveDashboard, QualityMeasurement
from .engine import EngineOptions, MailOperationsEngine, RuleProvisioner
from .intelligence import BusinessMemory
from .outlook import FixtureOutlookClient, GraphOutlookClient
from .mail_sync import MailSyncService
from .company_os_gateway import CompanyOsGatewayClient
from .company_os_maintenance import CanonicalMaintenanceEngine, CompanyOsMaintenance
from .rules import RuleEngine
from .summaries import SummaryService
from .kanban import KanbanService
from .memory import CompanyEvidenceService
from .playbooks import PlaybookSupervisor
from .voice import VoiceCommanderBridge
from .crm import CRMConnector, ClientJourneyService
from .speech import LocalSpeechOutput
from .autoresearch import BASELINE, Candidate, evaluate_dataset, freeze_dataset, run_catalog
from .obligations import KINDS as OBLIGATION_KINDS, STATUSES as OBLIGATION_STATUSES, ObligationsLedger, format_brief_text
from .verification import CATEGORIES as VERIFICATION_CATEGORIES, VerificationPackService, previous_period
from .funding import CATEGORIES as FUNDING_CATEGORIES, JURISDICTIONS as FUNDING_JURISDICTIONS, REVIEW_STATUSES as FUNDING_REVIEW_STATUSES, FundingRadar, format_answer_text
from .retrieval import (
    DEFAULT_EMBEDDING_MODEL,
    EmbeddingIndexer,
    HybridCorrespondenceRetriever,
    OllamaEmbeddingClient,
    evaluate_retrieval_labels,
    export_human_review_queue,
)


def load_jsonl(path: str) -> List[Dict[str, Any]]:
    values = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                values.append(json.loads(line))
    return values


def message_values(fixtures: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [item.get("message", item) for item in fixtures]


def result_dict(value: Any) -> Dict[str, Any]:
    result = asdict(value)
    result["proposals"] = [asdict(item) for item in value.proposals]
    return result


def result_summary(values: List[Any]) -> Dict[str, Any]:
    topics = Counter(value.topic for value in values)
    workflows = Counter(item for value in values for item in value.workflow)
    actions = Counter(item.action for value in values for item in value.proposals)
    return {
        "processed": len(values),
        "topics": dict(sorted(topics.items())),
        "workflows": dict(sorted(workflows.items())),
        "proposed_actions": dict(sorted(actions.items())),
    }


def make_engine(args: argparse.Namespace, fixture: bool = False) -> MailOperationsEngine:
    state = StateStore(args.db)
    rules = RuleEngine(args.rules)
    if fixture:
        fixtures = load_jsonl(args.file)
        outlook = FixtureOutlookClient(message_values(fixtures))
        tasks = MemoryTaskStore() if not getattr(args, "beads", False) else BeadsTaskStore(args.workspace, args.beads_parent)
    else:
        outlook = GraphOutlookClient(
            mailbox=args.mailbox,
            include_body=not getattr(args, "preview_only", False),
            folders=getattr(args, "folders", ("inbox",)),
        )
        tasks = BeadsTaskStore(args.workspace, args.beads_parent)
    return MailOperationsEngine(
        outlook, tasks, state, rules, company_id=getattr(args, "company", "gestion-velora"),
    )


def command_fixture_run(args: argparse.Namespace) -> int:
    engine = make_engine(args, fixture=True)
    results = engine.run(
        limit=args.limit,
        options=EngineOptions(
            apply_categories=args.apply_categories,
            create_tasks=args.create_tasks,
            create_drafts=args.create_drafts,
        ),
    )
    print(json.dumps([result_dict(item) for item in results], indent=2, default=str))
    return 0


def command_evaluate(args: argparse.Namespace) -> int:
    fixtures = load_jsonl(args.file)
    engine = make_engine(args, fixture=True)
    expected = {item["message"]["id"]: item["expected"] for item in fixtures}
    failures = []
    results = engine.run(limit=len(fixtures), options=EngineOptions())
    for result in results:
        target = expected[result.message_id]
        actual = {
            "topic": result.topic,
            "actionable": "Action Needed" in result.workflow,
            "invoice_state": result.invoice_state,
            "rule_id": result.rule_id,
        }
        for key, wanted in target.items():
            if actual.get(key) != wanted:
                failures.append({"id": result.message_id, "field": key, "expected": wanted, "actual": actual.get(key)})
    score = 1.0 - (len(failures) / max(1, sum(len(x["expected"]) for x in fixtures)))
    report = {"examples": len(fixtures), "score": score, "failures": failures}
    print(json.dumps(report, indent=2))
    return 0 if not failures else 1


def command_graph_sync(args: argparse.Namespace) -> int:
    engine = make_engine(args, fixture=False)
    results = engine.run(
        limit=args.limit,
        options=EngineOptions(
            apply_categories=args.apply_categories,
            create_tasks=args.create_tasks,
            create_drafts=args.create_drafts,
        ),
    )
    if args.summary_only:
        output = result_summary(results)
        output["attachment_sync"] = engine.last_attachment_sync
    else:
        output = [result_dict(item) for item in results]
    print(json.dumps(output, indent=2, default=str))
    return 0


def canonical_maintenance(args):
    config = json.loads(Path(args.maintenance_bindings).read_text(encoding="utf-8"))
    if config["company_id"] != args.company:
        raise ValueError("Maintenance configuration company differs from authenticated target")
    if config["mailbox"].strip().lower() != args.mailbox.strip().lower():
        raise ValueError("Maintenance configuration mailbox differs from sync mailbox")
    token = os.environ.get("COMPANY_OS_MAILOPS_TOKEN", "")
    if not token:
        raise ValueError("COMPANY_OS_MAILOPS_TOKEN is required for canonical maintenance")
    workflow = CompanyOsMaintenance(
        CompanyOsGatewayClient(args.company_os_api, token), args.company,
        args.mailbox, config["connector_key"],
    )
    return workflow, config["conversations"]


def command_maintenance_case(args):
    workflow, _ = canonical_maintenance(args)
    if args.action == "reply":
        text = Path(args.text_file).read_text(encoding="utf-8")
        result = workflow.propose_reply(args.case_ref, text, thread_id=args.thread_id)
    elif args.action == "followup":
        result = workflow.record_followup(args.case_ref, args.evidence_ref, args.due_at)
    else:
        result = workflow.record_completion(args.case_ref, args.evidence_ref)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


def command_mail_sync(args: argparse.Namespace) -> int:
    """Consume provider deltas and update Company OS without a second listing."""
    engine = make_engine(args, fixture=False)
    sync_engine = engine
    if getattr(args, "maintenance_bindings", ""):
        if args.create_tasks:
            raise ValueError("Canonical maintenance cannot also create legacy Beads tasks")
        workflow, conversations = canonical_maintenance(args)

        def resolve_binding(message):
            binding = conversations.get(message.conversation_id)
            if binding is not None:
                return binding
            classification = engine.rules.classify(message)
            if classification.actionable and classification.topic.value == "Contractors / Maintenance":
                raise ValueError("Maintenance conversation needs an approved property/unit binding")
            return None

        sync_engine = CanonicalMaintenanceEngine(engine, workflow, resolve_binding)
    service = MailSyncService(
        engine.state, sync_engine, args.company, "outlook", args.mailbox,
    )
    result = service.sync(
        folders=args.folders,
        limit=args.limit,
        full=args.full,
        max_pages=args.max_pages,
        options=EngineOptions(create_tasks=args.create_tasks),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    if getattr(args, "maintenance_bindings", "") and result["status"] != "succeeded":
        return 1
    return 0 if result["status"] != "failed" else 1


def command_mail_sync_status(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    # Status is local-only; constructing no provider client keeps this command
    # useful when OAuth is unavailable or the mailbox is offline.
    status = MailSyncService(state, None, args.company, "unknown", "").status(limit=args.limit)
    print(json.dumps(status, indent=2, ensure_ascii=False, default=str))
    return 0


def command_summary(args: argparse.Namespace, weekly: bool = False) -> int:
    state = StateStore(args.db)
    service = SummaryService(state)
    print(service.weekly() if weekly else service.daily())
    if not weekly:
        print("\n" + ExecutiveDashboard(state, args.company).markdown())
    return 0


def command_shadow_rules(args: argparse.Namespace) -> int:
    fixtures = load_jsonl(args.file)
    outlook = FixtureOutlookClient(message_values(fixtures))
    state = StateStore(args.db)
    provisioner = RuleProvisioner(outlook, RuleEngine(args.rules), state)
    messages = outlook.list_messages(limit=len(fixtures))
    output = {"provisioning_plan": provisioner.shadow_plan(), "match_report": provisioner.shadow_report(messages)}
    print(json.dumps(output, indent=2))
    return 0


def command_template_edit(args: argparse.Namespace) -> int:
    learning = TemplateLearning(StateStore(args.db))
    learning.record_edit(args.template, Path(args.original).read_text(), Path(args.edited).read_text())
    print(json.dumps({"recorded": True, "recommendations": learning.recommendations()}, indent=2))
    return 0


def command_template_recommend(args: argparse.Namespace) -> int:
    print(json.dumps(TemplateLearning(StateStore(args.db)).recommendations(), indent=2))
    return 0


def command_followups(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    from datetime import datetime, timezone
    items = state.claim_due_followups(datetime.now(timezone.utc), cooldown_hours=args.cooldown_hours)
    print(json.dumps(items, indent=2))
    return 0


def command_folder_proposals(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    print(json.dumps(state.rows("SELECT * FROM folder_proposals ORDER BY created_at"), indent=2))
    return 0


def command_audit(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    print(json.dumps(state.rows("SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (args.limit,)), indent=2))
    return 0


def command_shadow_review(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.days)).isoformat()
    totals = state.rows(
        """SELECT rule_id,topic,COUNT(*) AS messages,
        ROUND(AVG(confidence),3) AS average_confidence,
        SUM(CASE WHEN confidence<0.75 THEN 1 ELSE 0 END) AS needs_review
        FROM messages WHERE last_seen_at>=? AND source_folder='inbox'
        GROUP BY rule_id,topic ORDER BY needs_review DESC,messages DESC""",
        (cutoff,),
    )
    samples = state.rows(
        """SELECT id,subject,sender,rule_id,topic,confidence,last_seen_at
        FROM messages WHERE last_seen_at>=? AND source_folder='inbox' AND confidence<0.75
        ORDER BY confidence,last_seen_at DESC LIMIT ?""",
        (cutoff, args.limit),
    )
    print(json.dumps({"days": args.days, "by_rule": totals, "review_samples": samples}, indent=2))
    return 0


def command_relationships(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    print(json.dumps(state.rows(
        "SELECT * FROM relationships ORDER BY last_seen_at DESC LIMIT ?", (args.limit,)
    ), indent=2))
    return 0


def command_relationship_update(args: argparse.Namespace) -> int:
    changes = {
        "relationship_type": args.type,
        "preferred_language": args.language,
        "communication_notes": args.communication_notes,
        "responsibilities": args.responsibilities,
        "agreements": args.agreements,
        "special_conditions": args.special_conditions,
    }
    StateStore(args.db).update_relationship(args.email, changes)
    print(json.dumps({"updated": args.email, "changes": {k: v for k, v in changes.items() if v is not None}}, indent=2))
    return 0


def command_cases(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    if args.reply_state:
        rows = state.rows(
            "SELECT * FROM cases WHERE reply_state=? ORDER BY updated_at DESC LIMIT ?",
            (args.reply_state, args.limit),
        )
    elif args.status:
        rows = state.rows("SELECT * FROM cases WHERE status=? ORDER BY updated_at DESC LIMIT ?", (args.status, args.limit))
    else:
        rows = state.rows("SELECT * FROM cases ORDER BY updated_at DESC LIMIT ?", (args.limit,))
    print(json.dumps(rows, indent=2))
    return 0


def command_memory_search(args: argparse.Namespace) -> int:
    rows = StateStore(args.db).search_correspondence(
        query=args.query, sender=args.sender, topic=args.topic, limit=args.limit
    )
    print(json.dumps(rows, indent=2))
    return 0


def parse_json_object(value: str) -> Dict[str, Any]:
    parsed = json.loads(value or "{}")
    if not isinstance(parsed, dict):
        raise ValueError("Expected a JSON object")
    return parsed


def command_feedback_record(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    message = state.rows("SELECT task_key,conversation_id FROM messages WHERE id=?", (args.message_id,))
    if not message:
        raise ValueError("Unknown message: {}".format(args.message_id))
    case = state.case_for_conversation(message[0]["conversation_id"])
    case_key = str(case["case_key"]) if case else str(message[0]["task_key"])
    feedback_id = state.record_feedback(
        args.message_id, case_key, args.type, parse_json_object(args.proposed),
        parse_json_object(args.corrected), args.approved, args.notes,
    )
    print(json.dumps({"feedback_id": feedback_id, "case_key": case_key, "approved": args.approved}, indent=2))
    return 0


def command_playbooks(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    BusinessMemory(state, company_id=args.company)
    print(json.dumps(state.rows("SELECT * FROM playbooks ORDER BY name"), indent=2))
    return 0


def command_playbook_approve(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    BusinessMemory(state, company_id=args.company)
    state.approve_playbook(args.id, approved=not args.revoke)
    print(json.dumps({"playbook_id": args.id, "approved": not args.revoke}, indent=2))
    return 0


def command_dashboard(args: argparse.Namespace) -> int:
    dashboard = ExecutiveDashboard(StateStore(args.db), args.company)
    print(json.dumps(dashboard.data(), indent=2) if args.json else dashboard.markdown())
    return 0


def command_learning_report(args: argparse.Namespace) -> int:
    print(json.dumps(
        BusinessMemory(
            StateStore(args.db), seed_playbooks=False, company_id=args.company,
        ).learning_report(),
        indent=2,
    ))
    return 0


def command_quality_report(args: argparse.Namespace) -> int:
    print(QualityMeasurement(StateStore(args.db)).json())
    return 0


def command_autopilots_run(args: argparse.Namespace) -> int:
    result = AutopilotService(StateStore(args.db), args.company).run(force=args.force)
    print(json.dumps(result, indent=2))
    return 0 if all(item["status"] == "ok" for item in result["checks"]) else 1


def command_autopilots_list(args: argparse.Namespace) -> int:
    service = AutopilotService(StateStore(args.db), args.company)
    print(json.dumps(service.definitions(), indent=2))
    return 0


def command_autopilot_alerts(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    where = "WHERE status=?" if args.status else ""
    params = (args.status,) if args.status else ()
    print(json.dumps(state.rows(
        "SELECT * FROM autopilot_alerts {} ORDER BY created_at DESC".format(where), params
    ), indent=2))
    return 0


def command_agents_status(args: argparse.Namespace) -> int:
    print(json.dumps(AgentSupervisor(StateStore(args.db), args.company).overview(), indent=2))
    return 0


def command_approval_request(args: argparse.Namespace) -> int:
    supervisor = AgentSupervisor(StateStore(args.db), args.company)
    approval_id = supervisor.request_approval(
        args.role, args.action, json.loads(args.arguments), json.loads(args.evidence),
        args.reason, risk_level=args.risk,
    )
    print(json.dumps({"approval_id": approval_id, "status": "pending"}, indent=2))
    return 0


class ApprovalDecisionRefused(Exception):
    pass


def interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "uid:{}".format(os.getuid())


def command_approval_decide(args: argparse.Namespace) -> int:
    # The only route that records an approval decision. A person at a terminal reads
    # the stored request and retypes its id, so a non-interactive caller such as an
    # agent's shell or MCP tool cannot approve its own proposal. This proves someone
    # is present at a terminal; it does not authenticate who they are, so the OS
    # account is recorded beside the free-text --by name.
    if not interactive_terminal():
        raise ApprovalDecisionRefused(
            "approval-decide must be run by a person at an interactive terminal "
            "(stdin and stdout must both be a TTY); nothing was decided"
        )
    state = StateStore(args.db)
    supervisor = AgentSupervisor(state, args.company)
    rows = state.rows(
        "SELECT * FROM approval_requests WHERE company_id=? AND approval_id=?", (args.company, args.id),
    )
    if not rows:
        raise ValueError("Unknown approval request")
    request = rows[0]
    exact = json.loads(args.arguments)
    verb = "approve" if args.approve else "reject"
    print(json.dumps({
        "approval_id": request["approval_id"], "action": request["action"],
        "requested_by_role": request["role_id"], "risk_level": request["risk_level"],
        "status": request["status"], "reason": request["reason"], "expires_at": request.get("expires_at"),
        "arguments": exact,
    }, indent=2))
    try:
        typed = input("Type the approval id to {} this exact request: ".format(verb))
    except EOFError:
        typed = ""
    if typed.strip() != request["approval_id"]:
        raise ApprovalDecisionRefused("Approval id not confirmed; nothing was decided")
    decision = supervisor.decide(
        args.id, args.approve, args.by, exact,
        audit_context={"channel": "cli-interactive", "decided_by": args.by, "os_user": os_user()},
    )
    print(json.dumps({
        "approval_id": decision.approval_id, "status": decision.status,
        "action": decision.action, "arguments": decision.arguments,
    }, indent=2))
    return 0


def kanban_service(args: argparse.Namespace) -> KanbanService:
    return KanbanService(args.db, args.workspace, args.company)


def command_board_json(args: argparse.Namespace) -> int:
    board = kanban_service(args).board()
    if args.summary:
        board = {
            "company": board["agent_supervision"]["company"]["display_name"],
            "generated_at": board["generated_at"], "counts": board["counts"],
            "docket": board["docket"], "open_alerts": board["open_alerts"],
            "cards": len(board["cards"]),
        }
    print(json.dumps(board, indent=2))
    return 0


def command_task_move(args: argparse.Namespace) -> int:
    print(json.dumps(kanban_service(args).move(args.id, args.column), indent=2))
    return 0


def command_task_update(args: argparse.Namespace) -> int:
    print(json.dumps(kanban_service(args).update(args.id, json.loads(args.changes)), indent=2))
    return 0


def command_case_assign(args: argparse.Namespace) -> int:
    changes = {
        "owner": args.owner, "squad_id": args.squad,
        "watchers": args.watcher, "approved": args.approved,
    }
    print(json.dumps(kanban_service(args).assign(args.id, changes), indent=2))
    return 0


def command_alert_status(args: argparse.Namespace) -> int:
    print(json.dumps(kanban_service(args).alert_status(args.id, args.status), indent=2))
    return 0


def command_evidence_bundle(args: argparse.Namespace) -> int:
    bundle = CompanyEvidenceService(StateStore(args.db), args.company).retrieve(
        args.query, case_key=args.case, limit=args.limit, include_loci=not args.no_loci,
    )
    print(json.dumps(bundle.to_dict(), indent=2))
    return 0


def command_supervision_report(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    payload = AgentSupervisor(state, args.company).overview()
    payload["playbook_supervision"] = PlaybookSupervisor(state, args.company).report()
    print(json.dumps(payload, indent=2))
    return 0


def command_agent_playbooks(args: argparse.Namespace) -> int:
    print(json.dumps(PlaybookSupervisor(StateStore(args.db), args.company).report(), indent=2))
    return 0


def command_playbook_evaluate(args: argparse.Namespace) -> int:
    examples = load_jsonl(args.file)
    result = PlaybookSupervisor(StateStore(args.db), args.company).evaluate(args.id, examples, args.dataset)
    print(json.dumps(result, indent=2))
    return 0


def command_playbook_promotion_request(args: argparse.Namespace) -> int:
    promotion_id = PlaybookSupervisor(StateStore(args.db), args.company).request_promotion(
        args.id, args.evaluation, args.to,
    )
    print(json.dumps({"promotion_id": promotion_id, "status": "pending"}, indent=2))
    return 0


def command_playbook_promotion_decide(args: argparse.Namespace) -> int:
    result = PlaybookSupervisor(StateStore(args.db), args.company).decide_promotion(
        args.id, args.approve, args.by,
    )
    print(json.dumps(result, indent=2))
    return 0


def command_voice_propose(args: argparse.Namespace) -> int:
    bridge = VoiceCommanderBridge(StateStore(args.db), args.company, args.endpoint)
    proposal = bridge.build(args.intent, args.text, json.loads(args.arguments))
    if args.import_proposal:
        result = bridge.import_proposal(proposal)
    else:
        result = {
            "preview_only": True, "proposal": proposal.__dict__,
            "note": "Use --import-proposal to create a Voice Commander review card; this never approves or executes it.",
        }
    print(json.dumps(result, indent=2))
    return 0


def client_journey_service(args: argparse.Namespace) -> ClientJourneyService:
    return ClientJourneyService(
        StateStore(args.db), BeadsTaskStore(args.workspace, args.beads_parent), args.company,
    )


def command_crm_integration_list(args: argparse.Namespace) -> int:
    values = CRMConnector(StateStore(args.db), args.company, args.manifest).list_integrations()
    print(json.dumps({"integrations": values}, indent=2))
    return 0


def command_crm_tools(args: argparse.Namespace) -> int:
    connector = CRMConnector(StateStore(args.db), args.company, args.manifest)
    print(json.dumps({"integration_id": args.integration, "tools": connector.tools(args.integration, args.timeout)}, indent=2))
    return 0


def command_crm_call(args: argparse.Namespace) -> int:
    arguments = json.loads(sys.stdin.read() or "{}") if args.arguments_stdin else json.loads(args.arguments)
    if not isinstance(arguments, dict):
        raise ValueError("CRM tool arguments must be a JSON object")
    result = CRMConnector(StateStore(args.db), args.company, args.manifest).call(
        args.integration, args.tool, arguments, args.approval_id, args.timeout,
    )
    print(json.dumps(result.__dict__, indent=2))
    return 0


def command_crm_reconcile(args: argparse.Namespace) -> int:
    if args.applied == args.not_applied:
        raise SystemExit("Pass exactly one of --applied or --not-applied")
    result = CRMConnector(StateStore(args.db), args.company, args.manifest).reconcile(
        args.approval_id, args.applied, args.by, args.note,
    )
    print(json.dumps(result, indent=2))
    return 0


def command_client_start(args: argparse.Namespace) -> int:
    result = client_journey_service(args).start(
        args.integration, args.client_ref, args.name, args.pipeline, args.owner, args.case,
    )
    print(json.dumps(result, indent=2))
    return 0


def command_client_list(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).list(args.status, args.limit), indent=2))
    return 0


def command_client_show(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).detail(args.journey), indent=2))
    return 0


def command_client_advance(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).advance(args.journey, args.stage, args.note, args.force), indent=2))
    return 0


def command_client_followup(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).schedule_followup(
        args.journey, args.type, args.title, args.due, args.notes, create_task=not args.no_task,
    ), indent=2))
    return 0


def command_client_followup_complete(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).complete_followup(args.id, args.outcome), indent=2))
    return 0


def command_client_followups_due(args: argparse.Namespace) -> int:
    print(json.dumps(client_journey_service(args).claim_due(cooldown_hours=args.cooldown_hours), indent=2))
    return 0


def command_client_brief(args: argparse.Namespace) -> int:
    state = StateStore(args.db)
    result = ClientJourneyService(
        state, BeadsTaskStore(args.workspace, args.beads_parent), args.company,
    ).brief(args.journey, args.language)
    if args.speak:
        result["speech"] = LocalSpeechOutput(state, args.company).speak(result["spoken_text"], args.voice)
    print(json.dumps(result, indent=2))
    return 0


def command_loci_configure(args: argparse.Namespace) -> int:
    settings = CompanyEvidenceService(StateStore(args.db), args.company).configure_loci(
        not args.disable, args.scope, args.endpoint, args.token_env,
    )
    print(json.dumps(settings, indent=2))
    return 0


def command_agent_budget_set(args: argparse.Namespace) -> int:
    result = AgentSupervisor(StateStore(args.db), args.company).set_budget(
        args.role, args.max_runs, args.max_external_calls, args.max_cost_cents, args.by,
    )
    print(json.dumps({"role_id": args.role, "period": "daily", **result}, indent=2))
    return 0


def command_routine_set(args: argparse.Namespace) -> int:
    result = AgentSupervisor(StateStore(args.db), args.company).update_routine(
        args.id, args.role, args.cadence, not args.disable, args.by,
    )
    print(json.dumps({"routine_id": args.id, **result}, indent=2))
    return 0


def command_research_freeze(args: argparse.Namespace) -> int:
    print(json.dumps(freeze_dataset(args.db, args.output, args.gold_file), indent=2))
    return 0


def command_research_baseline(args: argparse.Namespace) -> int:
    report = evaluate_dataset(args.dataset, args.rules, BASELINE)
    print(json.dumps({key: value for key, value in report.items() if key != "utilities"}, indent=2))
    return 0


def command_research_run(args: argparse.Namespace) -> int:
    result = run_catalog(args.dataset, args.rules, args.output)
    summary = {
        "baseline_score": result["baseline"]["composite_score"],
        "experiments": [
            {
                "candidate": item["report"]["candidate"]["candidate_id"],
                "score": item["report"]["composite_score"],
                **item["comparison_to_champion"],
            }
            for item in result["experiments"]
        ],
        "kept_candidates": result["kept_candidates"],
        "production_unchanged": result["production_unchanged"],
        "outlook_writes": result["outlook_writes"],
        "promotions": result["promotions"],
    }
    print(json.dumps(summary, indent=2))
    return 0


def command_retrieval_configure(args: argparse.Namespace) -> int:
    if not args.endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise ValueError("Embedding endpoint must be loopback")
    state = StateStore(args.db)
    rows = state.rows("SELECT settings_json FROM companies WHERE company_id=?", (args.company,))
    if not rows:
        raise ValueError("Unknown company")
    settings = json.loads(rows[0]["settings_json"] or "{}")
    before = dict(settings)
    settings.update({
        "retrieval_semantic_enabled": not args.disable,
        "retrieval_hybrid_enabled": bool(args.enable_production),
        "retrieval_hybrid_shadow": not bool(args.enable_production),
        "retrieval_embedding_model": args.model,
        "retrieval_embedding_endpoint": args.endpoint.rstrip("/"),
        "retrieval_reranker": "feature-v1",
        "retrieval_candidate_limit": 30,
        "retrieval_lane_limit": 3,
    })
    with state.connect() as connection:
        connection.execute(
            "UPDATE companies SET settings_json=?,updated_at=? WHERE company_id=?",
            (json.dumps(settings, sort_keys=True), datetime.now(timezone.utc).isoformat(), args.company),
        )
    state.record_audit(
        "retrieval.configure", "company", args.company, before, settings,
        actor=args.by, company_id=args.company,
    )
    print(json.dumps(settings, indent=2))
    return 0


def command_document_ocr_configure(args: argparse.Namespace) -> int:
    if not args.endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise ValueError("Document OCR endpoint must be loopback")
    state = StateStore(args.db)
    rows = state.rows("SELECT settings_json FROM companies WHERE company_id=?", (args.company,))
    if not rows:
        raise ValueError("Unknown company")
    settings = json.loads(rows[0]["settings_json"] or "{}")
    before = dict(settings)
    settings.update({
        "document_ocr_model": "" if args.disable else args.model,
        "document_ocr_endpoint": args.endpoint.rstrip("/"),
    })
    with state.connect() as connection:
        connection.execute(
            "UPDATE companies SET settings_json=?,updated_at=? WHERE company_id=?",
            (json.dumps(settings, sort_keys=True), datetime.now(timezone.utc).isoformat(), args.company),
        )
    state.record_audit(
        "document.ocr.configure", "company", args.company, before, settings,
        actor=args.by, company_id=args.company,
    )
    print(json.dumps(settings, indent=2))
    return 0


def command_tagging_evaluate(args: argparse.Namespace) -> int:
    from .semantic_tags import evaluate_holdout
    report = evaluate_holdout(
        StateStore(args.db), args.model, limit=args.limit,
        neighbours=args.neighbours, vote_threshold=args.threshold,
    )
    print(json.dumps(report, indent=2))
    return 0


def command_tagging_review(args: argparse.Namespace) -> int:
    from .semantic_tags import review_fallback
    report = review_fallback(
        StateStore(args.db), args.company, args.model, limit=args.limit,
        neighbours=args.neighbours, vote_threshold=args.threshold,
    )
    if args.summary_only:
        report["suggestions"] = report["suggestions"][:10]
    print(json.dumps(report, indent=2))
    return 0


def command_tagging_apply(args: argparse.Namespace) -> int:
    from .semantic_tags import apply_suggestions
    report = apply_suggestions(
        StateStore(args.db), args.company, args.model, actor=args.by, limit=args.limit,
        neighbours=args.neighbours, vote_threshold=args.threshold,
    )
    print(json.dumps(report, indent=2))
    return 0


def command_sales_pipeline_seed(args: argparse.Namespace) -> int:
    from .realestate import seed_pipeline
    print(json.dumps(seed_pipeline(StateStore(args.db), args.company, args.by), indent=2))
    return 0


def command_sales_clients_sync(args: argparse.Namespace) -> int:
    from .realestate import sync_clients
    resolver = None
    if args.resolve_names:
        client = GraphOutlookClient(mailbox=args.mailbox)
        resolver = lambda message_id: client.get_message_sender(message_id).name
    report = sync_clients(
        StateStore(args.db), args.company, args.mailbox, args.by,
        limit=args.limit, apply=args.apply, require_reply=not args.no_require_reply,
        name_resolver=resolver,
    )
    print(json.dumps(report, indent=2))
    return 0


def command_sales_followups(args: argparse.Namespace) -> int:
    from .realestate import deal_health
    rows = deal_health(StateStore(args.db), args.company)
    if args.rotting_only:
        rows = [row for row in rows if row["state"] != "on_track"]
    print(json.dumps({
        "deals": rows,
        "counts": {
            state: sum(1 for row in rows if row["state"] == state)
            for state in ("on_track", "stale", "overdue", "rotting")
        },
    }, indent=2))
    return 0


def command_sales_visit_schedule(args: argparse.Namespace) -> int:
    from .realestate import schedule_visit
    print(json.dumps(schedule_visit(
        StateStore(args.db), args.company, args.deal, args.starts_at, args.by,
        address=args.address, listing_ref=args.listing,
    ), indent=2))
    return 0


def command_sales_visit_outcome(args: argparse.Namespace) -> int:
    from .realestate import record_visit_outcome
    print(json.dumps(record_visit_outcome(
        StateStore(args.db), args.company, args.visit, args.outcome, args.by,
        notes=args.notes, availability_text=args.availability,
    ), indent=2))
    return 0


def command_sales_inquiries(args: argparse.Namespace) -> int:
    from .realestate import list_inquiries
    print(json.dumps(list_inquiries(
        StateStore(args.db), args.company, args.mailbox, limit=args.limit,
    ), indent=2))
    return 0


def command_sales_documents_sync(args: argparse.Namespace) -> int:
    from .realestate import sync_client_documents
    print(json.dumps(sync_client_documents(
        StateStore(args.db), args.company, args.by, apply=args.apply, limit=args.limit,
    ), indent=2))
    return 0


def command_sales_client_file(args: argparse.Namespace) -> int:
    from .realestate import client_file
    print(json.dumps(client_file(StateStore(args.db), args.company, args.client), indent=2))
    return 0


def command_sales_next_action(args: argparse.Namespace) -> int:
    from .realestate import set_next_action
    print(json.dumps(set_next_action(
        StateStore(args.db), args.company, args.deal, args.action, args.due, args.by,
    ), indent=2))
    return 0


def command_retrieval_index(args: argparse.Namespace) -> int:
    client = OllamaEmbeddingClient(args.model, args.endpoint, timeout=args.timeout)
    result = EmbeddingIndexer(StateStore(args.db), client).index(args.batch_size, args.limit)
    print(json.dumps(result, indent=2))
    return 0


def command_retrieval_search(args: argparse.Namespace) -> int:
    client = None if args.no_semantic else OllamaEmbeddingClient(args.model, args.endpoint, timeout=args.timeout)
    result = HybridCorrespondenceRetriever(
        StateStore(args.db), args.company, client
    ).retrieve(args.query, args.message_id, args.case, args.lane_limit, 30)
    print(json.dumps(result.to_dict(), indent=2, default=str))
    return 0


def command_retrieval_feedback(args: argparse.Namespace) -> int:
    result = HybridCorrespondenceRetriever(StateStore(args.db), args.company).record_feedback(
        args.query_id, args.selected, args.rejected, args.none_useful,
        args.draft_edit_ratio, args.by,
    )
    print(json.dumps(result, indent=2))
    return 0


def command_retrieval_evaluate(args: argparse.Namespace) -> int:
    labels = load_jsonl(args.file)
    client = None if args.no_semantic else OllamaEmbeddingClient(args.model, args.endpoint, timeout=args.timeout)
    result = evaluate_retrieval_labels(
        HybridCorrespondenceRetriever(StateStore(args.db), args.company, client), labels,
    )
    if args.output:
        output = Path(args.output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        output.chmod(0o600)
    print(json.dumps(result, indent=2))
    return 0


def command_retrieval_review_export(args: argparse.Namespace) -> int:
    print(json.dumps(export_human_review_queue(
        args.dataset, args.output, args.limit, args.engineering_bootstrap
    ), indent=2))
    return 0


def funding_radar(args: argparse.Namespace) -> FundingRadar:
    return FundingRadar(StateStore(args.db), args.company, timeout=float(getattr(args, "timeout", 45.0) or 45.0))


def command_funding_sources(args: argparse.Namespace) -> int:
    radar = funding_radar(args)
    if args.enable or args.disable:
        for source_id in args.enable:
            radar.set_source_enabled(source_id, True, args.by or "operator")
        for source_id in args.disable:
            radar.set_source_enabled(source_id, False, args.by or "operator")
    rows = radar.sources()
    if args.format == "text":
        for row in rows:
            print("{:<36} {:<9} {:<14} {:<10} {:<8} {} {}".format(
                row["source_id"], row["jurisdiction"], row["kind"], row["category"],
                "on" if row["enabled"] else "off", (row.get("last_status") or "never"), (row.get("last_fetched_at") or "")[:16],
            ))
        return 0
    print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    return 0


def command_funding_scan(args: argparse.Namespace) -> int:
    result = funding_radar(args).scan(args.source or None)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0 if not result["errors"] or result["new_opportunities"] or any(item["status"] == "ok" for item in result["sources"]) else 1


def command_funding_ask(args: argparse.Namespace) -> int:
    answer = funding_radar(args).ask(
        question=args.question, category=args.category, jurisdiction=args.jurisdiction, limit=args.limit,
        min_score=args.min_score, include_reviewed=args.include_reviewed,
    )
    if args.format == "text":
        print(format_answer_text(answer))
    else:
        print(json.dumps(answer, indent=2, ensure_ascii=False, default=str))
    return 0


def command_funding_review(args: argparse.Namespace) -> int:
    print(json.dumps(funding_radar(args).review(args.id, args.status, args.note, args.by), indent=2, ensure_ascii=False, default=str))
    return 0


def command_funding_profile(args: argparse.Namespace) -> int:
    radar = funding_radar(args)
    if args.set_file or args.set:
        changes: Dict[str, Any] = {}
        if args.set_file:
            changes.update(json.loads(Path(args.set_file).read_text(encoding="utf-8")))
        for item in args.set:
            key, _, value = item.partition("=")
            if not key or not _:
                raise ValueError("--set expects key=value")
            try:
                changes[key.strip()] = json.loads(value)
            except json.JSONDecodeError:
                changes[key.strip()] = value
        profile = radar.update_profile(changes, args.by or "")
    else:
        profile = radar.profile()
    print(json.dumps(profile, indent=2, ensure_ascii=False))
    gaps = radar.profile_gaps(profile)
    if gaps:
        print("profile gaps: {}".format(", ".join(gaps)), file=sys.stderr)
    return 0


def ledger(args: argparse.Namespace) -> ObligationsLedger:
    return ObligationsLedger(StateStore(args.db), args.company)


def _kv_changes(pairs: List[str]) -> Dict[str, Any]:
    changes: Dict[str, Any] = {}
    for item in pairs:
        key, sep, value = item.partition("=")
        if not key or not sep:
            raise ValueError("--set expects key=value")
        try:
            changes[key.strip()] = json.loads(value)
        except json.JSONDecodeError:
            changes[key.strip()] = value
    return changes


def command_obligations_list(args: argparse.Namespace) -> int:
    rows = ledger(args).list(status=args.status, kind=args.kind, property_key=args.property, include_closed=args.all, limit=args.limit)
    if args.format == "text":
        from .obligations import assess
        now = datetime.now(timezone.utc)
        for row in rows:
            level, reason = assess(row, now)
            print("{:<20} {:<10} {:<11} {:<10} {:<60} {} {}".format(
                row["obligation_id"], row["kind"], row["status"], (row["due_at"] or "")[:10], row["title"][:60],
                "{:,.2f}".format(row["amount"]) if row.get("amount") else "", reason,
            ))
        return 0
    print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    return 0


def command_obligations_add(args: argparse.Namespace) -> int:
    fields: Dict[str, Any] = {
        "title": args.title, "kind": args.kind, "due_at": args.due, "counterparty": args.counterparty, "amount": args.amount,
        "owner": args.owner, "property_key": args.property, "consequence": args.consequence, "notes": args.notes,
        "waiting_on": args.waiting_on, "promised_at": args.promised, "external_ref": args.ref,
    }
    if args.status:
        fields["status"] = args.status
    if args.evidence:
        fields["evidence"] = args.evidence
    if args.recurrence:
        fields["recurrence"] = json.loads(args.recurrence)
    if args.case:
        fields["source_type"], fields["source_id"] = "case", args.case
    fields = {key: value for key, value in fields.items() if value not in (None, "")}
    print(json.dumps(ledger(args).add(fields, args.by), indent=2, ensure_ascii=False, default=str))
    return 0


def command_obligations_update(args: argparse.Namespace) -> int:
    changes = _kv_changes(args.set)
    if args.status:
        changes["status"] = args.status
    if args.evidence:
        changes["evidence"] = args.evidence
    if args.note:
        changes["notes"] = args.note
    print(json.dumps(ledger(args).update(args.id, changes, args.by), indent=2, ensure_ascii=False, default=str))
    return 0


def command_obligations_import(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
    items = payload["obligations"] if isinstance(payload, dict) and "obligations" in payload else payload
    result = ledger(args).import_items(items, args.by)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if not result["errors"] else 1


def command_obligations_sync(args: argparse.Namespace) -> int:
    print(json.dumps(ledger(args).sync(), indent=2, ensure_ascii=False))
    return 0


def command_obligations_brief(args: argparse.Namespace) -> int:
    brief = ledger(args).brief(soon_days=args.soon_days, watch_days=args.watch_days)
    if args.format == "text":
        print(format_brief_text(brief))
    else:
        print(json.dumps(brief, indent=2, ensure_ascii=False, default=str))
    return 0


def verification(args: argparse.Namespace) -> VerificationPackService:
    return VerificationPackService(StateStore(args.db), args.company)


def command_verification_inputs_import(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
    items = payload.get("verification_inputs", payload) if isinstance(payload, dict) else payload
    result = verification(args).import_inputs(items, args.by)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if not result["errors"] else 1


def command_verification_preview(args: argparse.Namespace) -> int:
    period = previous_period() if args.period == "previous" else args.period
    print(json.dumps(verification(args).monthly(period, args.property), indent=2, ensure_ascii=False, default=str))
    return 0


def command_verification_pack(args: argparse.Namespace) -> int:
    period = previous_period() if args.period == "previous" else args.period
    result = verification(args).generate_monthly(period, args.property, args.output_root, args.by)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def command_verification_aga(args: argparse.Namespace) -> int:
    result = verification(args).generate_annual(args.year, args.property, args.output_root, args.by)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Gestion Velora approval-first mail operations")
    result.add_argument("--db", default="var/mailops.db")
    result.add_argument("--rules", default="config/inbox-rules.json")
    result.add_argument("--company", default="gestion-velora")
    sub = result.add_subparsers(dest="command", required=True)

    fixture = sub.add_parser("fixture-run", help="Run the pipeline against JSONL fixtures")
    fixture.add_argument("--file", default="tests/fixtures/historical_messages.jsonl")
    fixture.add_argument("--limit", type=int, default=100)
    fixture.add_argument("--apply-categories", action="store_true")
    fixture.add_argument("--create-tasks", action="store_true")
    fixture.add_argument("--create-drafts", action="store_true")
    fixture.add_argument("--beads", action="store_true")
    fixture.add_argument("--workspace", default=".")
    fixture.add_argument("--beads-parent", default="")
    fixture.set_defaults(func=command_fixture_run)

    evaluate = sub.add_parser("evaluate", help="Evaluate deterministic behavior on redacted historical fixtures")
    evaluate.add_argument("--file", default="tests/fixtures/historical_messages.jsonl")
    evaluate.add_argument("--workspace", default=".")
    evaluate.add_argument("--beads-parent", default="")
    evaluate.set_defaults(func=command_evaluate)

    live = sub.add_parser("graph-sync", help="Read Outlook through Microsoft Graph; writes require explicit flags")
    live.add_argument("--mailbox", default="me")
    live.add_argument("--workspace", default=".")
    live.add_argument("--beads-parent", default="gvmail-p0x")
    live.add_argument("--limit", type=int, default=100)
    live.add_argument(
        "--folders", nargs="+", default=["inbox", "sentitems"],
        help="Graph mail folders to collect; limit applies separately to each folder",
    )
    live.add_argument("--apply-categories", action="store_true")
    live.add_argument("--create-tasks", action="store_true")
    live.add_argument("--create-drafts", action="store_true")
    live.add_argument("--summary-only", action="store_true", help="Print aggregate counts instead of per-message proposals")
    live.add_argument("--preview-only", action="store_true", help="Omit full HTML bodies for memory-efficient historical backfill")
    live.set_defaults(func=command_graph_sync)

    mail_sync = sub.add_parser(
        "mail-sync",
        help="Consume Outlook delta pages into Company OS; no mailbox mutation is performed",
    )
    mail_sync.add_argument("--mailbox", default="me")
    mail_sync.add_argument("--maintenance-bindings", default="", help="Approved conversation bindings; use Company OS tasks and cases")
    mail_sync.add_argument("--company-os-api", default="http://127.0.0.1:3847")
    mail_sync.add_argument("--workspace", default=".")
    mail_sync.add_argument("--beads-parent", default="gvmail-p0x")
    mail_sync.add_argument("--limit", type=int, default=100, help="Provider page size")
    mail_sync.add_argument(
        "--max-pages", type=int, default=100,
        help="Maximum delta pages to drain in one run",
    )
    mail_sync.add_argument(
        "--folders", nargs="+", default=["inbox", "sentitems"],
        help="Graph mail folders to synchronize",
    )
    mail_sync.add_argument(
        "--full", action="store_true",
        help="Discard only the local cursor and bootstrap a new provider delta; retain local evidence",
    )
    mail_sync.add_argument(
        "--create-tasks", action="store_true",
        help="Create or update linked Beads tasks for actionable cases",
    )
    mail_sync.add_argument(
        "--preview-only", action="store_true",
        help="Omit full message bodies while building the local evidence index",
    )
    mail_sync.set_defaults(func=command_mail_sync)

    maintenance = sub.add_parser("maintenance-case", help="Propose replies or record evidence through Company OS")
    maintenance.add_argument("--maintenance-bindings", required=True)
    maintenance.add_argument("--company-os-api", default="http://127.0.0.1:3847")
    maintenance.add_argument("--mailbox", required=True)
    maintenance.add_argument("--case-ref", required=True)
    maintenance.add_argument("--action", required=True, choices=["reply", "followup", "completion"])
    maintenance.add_argument("--text-file", default="")
    maintenance.add_argument("--thread-id", default="")
    maintenance.add_argument("--evidence-ref", default="")
    maintenance.add_argument("--due-at", default="")
    maintenance.set_defaults(func=command_maintenance_case)

    mail_sync_status = sub.add_parser(
        "mail-sync-status", help="Show local mail cursors and recent sync runs without contacting the provider",
    )
    mail_sync_status.add_argument("--limit", type=int, default=20)
    mail_sync_status.set_defaults(func=command_mail_sync_status)

    daily = sub.add_parser("daily-summary")
    daily.set_defaults(func=lambda args: command_summary(args, weekly=False))
    weekly = sub.add_parser("weekly-summary")
    weekly.set_defaults(func=lambda args: command_summary(args, weekly=True))

    shadow = sub.add_parser("shadow-rules")
    shadow.add_argument("--file", default="tests/fixtures/historical_messages.jsonl")
    shadow.set_defaults(func=command_shadow_rules)

    edit = sub.add_parser("template-edit")
    edit.add_argument("--template", required=True)
    edit.add_argument("--original", required=True)
    edit.add_argument("--edited", required=True)
    edit.set_defaults(func=command_template_edit)
    recommend = sub.add_parser("template-recommendations")
    recommend.set_defaults(func=command_template_recommend)
    followups = sub.add_parser("followups")
    followups.add_argument("--cooldown-hours", type=int, default=24)
    followups.set_defaults(func=command_followups)
    folders = sub.add_parser("folder-proposals")
    folders.set_defaults(func=command_folder_proposals)
    audit = sub.add_parser("audit")
    audit.add_argument("--limit", type=int, default=100)
    audit.set_defaults(func=command_audit)
    review = sub.add_parser("shadow-review", help="Summarize recent shadow classifications and low-confidence samples")
    review.add_argument("--days", type=int, default=7)
    review.add_argument("--limit", type=int, default=50)
    review.set_defaults(func=command_shadow_review)

    relationships = sub.add_parser("relationships", help="List learned business relationships")
    relationships.add_argument("--limit", type=int, default=100)
    relationships.set_defaults(func=command_relationships)
    relationship_update = sub.add_parser("relationship-update", help="Add operator-approved relationship context")
    relationship_update.add_argument("--email", required=True)
    relationship_update.add_argument("--type")
    relationship_update.add_argument("--language", choices=["fr", "en"])
    relationship_update.add_argument("--communication-notes")
    relationship_update.add_argument("--responsibilities")
    relationship_update.add_argument("--agreements")
    relationship_update.add_argument("--special-conditions")
    relationship_update.set_defaults(func=command_relationship_update)
    cases = sub.add_parser("cases", help="List conversation-level operational cases")
    cases.add_argument("--status", choices=["action_needed", "waiting", "reference", "done"])
    cases.add_argument(
        "--reply-state",
        choices=["needs_reply", "internal_action", "waiting_external", "no_reply_needed", "resolved", "needs_review"],
        help="Filter by operational reply responsibility; independent from read/unread",
    )
    cases.add_argument("--limit", type=int, default=100)
    cases.set_defaults(func=command_cases)
    memory = sub.add_parser("memory-search", help="Search redacted Inbox and Sent correspondence context")
    memory.add_argument("--query", default="")
    memory.add_argument("--sender", default="")
    memory.add_argument("--topic", default="")
    memory.add_argument("--limit", type=int, default=10)
    memory.set_defaults(func=command_memory_search)
    feedback = sub.add_parser("feedback-record", help="Record an approval or deliberate operator correction")
    feedback.add_argument("--message-id", required=True)
    feedback.add_argument("--type", required=True, choices=["category", "task", "draft", "context", "approval", "missed_action"])
    feedback.add_argument("--proposed", default="{}", help="JSON object")
    feedback.add_argument("--corrected", default="{}", help="JSON object")
    feedback.add_argument("--approved", action="store_true")
    feedback.add_argument("--notes", default="")
    feedback.set_defaults(func=command_feedback_record)
    playbooks = sub.add_parser("playbooks", help="List reusable response playbooks and approval state")
    playbooks.set_defaults(func=command_playbooks)
    approve = sub.add_parser("playbook-approve", help="Approve or revoke a playbook for higher autonomy")
    approve.add_argument("--id", required=True)
    approve.add_argument("--revoke", action="store_true")
    approve.set_defaults(func=command_playbook_approve)
    dashboard = sub.add_parser("executive-dashboard", help="Show the concise business-owner inbox view")
    dashboard.add_argument("--json", action="store_true")
    dashboard.set_defaults(func=command_dashboard)
    learning = sub.add_parser("learning-report", help="Show feedback patterns and communication style profile")
    learning.set_defaults(func=command_learning_report)
    quality = sub.add_parser("quality-report", help="Show measurable automation quality indicators")
    quality.set_defaults(func=command_quality_report)
    autopilots_run = sub.add_parser("autopilots-run", help="Run deterministic review-only operational checks")
    autopilots_run.add_argument("--force", action="store_true")
    autopilots_run.set_defaults(func=command_autopilots_run)
    autopilots_list = sub.add_parser("autopilots-list", help="List autopilot schedules and status")
    autopilots_list.set_defaults(func=command_autopilots_list)
    autopilot_alerts = sub.add_parser("autopilot-alerts", help="List reviewable autopilot alerts")
    autopilot_alerts.add_argument("--status", choices=["open", "resolved", "dismissed"])
    autopilot_alerts.set_defaults(func=command_autopilot_alerts)
    agents_status = sub.add_parser("agents-status", help="Show company agents, routines, budgets, and pending approvals")
    agents_status.set_defaults(func=command_agents_status)
    approval_request = sub.add_parser("approval-request", help="Create a revision-bound protected action proposal")
    approval_request.add_argument("--role", required=True)
    approval_request.add_argument("--action", required=True)
    approval_request.add_argument("--arguments", required=True, help="Exact JSON action arguments")
    approval_request.add_argument("--evidence", default="[]", help="JSON evidence list")
    approval_request.add_argument("--reason", required=True)
    approval_request.add_argument("--risk", choices=["low", "medium", "high", "critical"], default="high")
    approval_request.set_defaults(func=command_approval_request)
    approval_decide = sub.add_parser(
        "approval-decide",
        help="Approve or reject unchanged exact action arguments (a person at an interactive terminal only)",
    )
    approval_decide.add_argument("--id", required=True)
    approval_decide.add_argument("--arguments", required=True, help="Exact JSON arguments from the proposal")
    approval_decide.add_argument("--by", required=True)
    approval_decide.add_argument("--approve", action="store_true")
    approval_decide.set_defaults(func=command_approval_decide)
    board_json = sub.add_parser("board-json", help="Read the shared MailOps and Beads case board")
    board_json.add_argument("--workspace", default=".")
    board_json.add_argument("--summary", action="store_true")
    board_json.set_defaults(func=command_board_json)
    task_move = sub.add_parser("task-move", help="Move a Beads email task and synchronize case board state")
    task_move.add_argument("--workspace", default=".")
    task_move.add_argument("--id", required=True)
    task_move.add_argument("--column", required=True, choices=["triage", "today", "in_progress", "waiting", "done"])
    task_move.set_defaults(func=command_task_move)
    task_update = sub.add_parser("task-update", help="Update supported Beads fields from exact JSON")
    task_update.add_argument("--workspace", default=".")
    task_update.add_argument("--id", required=True)
    task_update.add_argument("--changes", required=True, help="JSON with title, priority, due_at, or assignee")
    task_update.set_defaults(func=command_task_update)
    case_assign = sub.add_parser("case-assign", help="Recommend or approve a case owner, squad, and watchers")
    case_assign.add_argument("--workspace", default=".")
    case_assign.add_argument("--id", required=True, help="Primary or related Beads task ID")
    case_assign.add_argument("--owner", required=True)
    case_assign.add_argument("--squad", required=True)
    case_assign.add_argument("--watcher", action="append", default=[])
    case_assign.add_argument("--approved", action="store_true")
    case_assign.set_defaults(func=command_case_assign)
    alert_status = sub.add_parser("alert-status", help="Resolve, dismiss, or reopen an agent routine alert")
    alert_status.add_argument("--workspace", default=".")
    alert_status.add_argument("--id", required=True, type=int)
    alert_status.add_argument("--status", required=True, choices=["open", "resolved", "dismissed"])
    alert_status.set_defaults(func=command_alert_status)
    evidence = sub.add_parser("evidence-bundle", help="Build a bounded evidence bundle from MailOps and optional company-scoped Loci")
    evidence.add_argument("--query", required=True)
    evidence.add_argument("--case", default="")
    evidence.add_argument("--limit", type=int, default=8)
    evidence.add_argument("--no-loci", action="store_true")
    evidence.set_defaults(func=command_evidence_bundle)
    supervision = sub.add_parser("supervision-report", help="Show hidden agent responsibilities, routines, budgets, approvals, performance, playbooks, and audit")
    supervision.set_defaults(func=command_supervision_report)
    agent_playbooks = sub.add_parser("agent-playbooks", help="List reusable agent playbooks and their evaluation/promotion state")
    agent_playbooks.set_defaults(func=command_agent_playbooks)
    playbook_evaluate = sub.add_parser("playbook-evaluate", help="Evaluate a playbook against a JSONL correction dataset")
    playbook_evaluate.add_argument("--id", required=True)
    playbook_evaluate.add_argument("--file", required=True)
    playbook_evaluate.add_argument("--dataset", default="operator-corrections")
    playbook_evaluate.set_defaults(func=command_playbook_evaluate)
    promotion_request = sub.add_parser("playbook-promotion-request", help="Request reviewed autonomy promotion after a passing evaluation")
    promotion_request.add_argument("--id", required=True)
    promotion_request.add_argument("--evaluation", required=True)
    promotion_request.add_argument("--to", required=True, choices=["suggest", "task_auto", "draft_auto"])
    promotion_request.set_defaults(func=command_playbook_promotion_request)
    promotion_decide = sub.add_parser("playbook-promotion-decide", help="Approve or reject a playbook promotion")
    promotion_decide.add_argument("--id", required=True)
    promotion_decide.add_argument("--by", required=True)
    promotion_decide.add_argument("--approve", action="store_true")
    promotion_decide.set_defaults(func=command_playbook_promotion_decide)
    voice = sub.add_parser("voice-propose", help="Preview or import a Voice Commander review card for a MailOps intent")
    voice.add_argument("--intent", required=True, choices=[
        "review_today", "assign_case", "snooze_case", "prepare_reply", "resolve_alert",
        "review_clients", "advance_client", "record_visit", "speak_client_brief",
        "schedule_callback", "schedule_appointment", "send_reply",
    ])
    voice.add_argument("--text", required=True)
    voice.add_argument("--arguments", default="{}", help="Exact JSON arguments")
    voice.add_argument("--endpoint", default="http://127.0.0.1:4873")
    voice.add_argument("--import-proposal", action="store_true")
    voice.set_defaults(func=command_voice_propose)
    crm_list = sub.add_parser("crm-integration-list", help="List explicitly configured CRM MCP integrations")
    crm_list.add_argument("--manifest", default="config/crm-integrations.json")
    crm_list.set_defaults(func=command_crm_integration_list)
    crm_tools = sub.add_parser("crm-tools", help="List tools exposed by one configured CRM MCP")
    crm_tools.add_argument("--manifest", default="config/crm-integrations.json")
    crm_tools.add_argument("--integration", required=True)
    crm_tools.add_argument("--timeout", type=float, default=20.0)
    crm_tools.set_defaults(func=command_crm_tools)
    crm_call = sub.add_parser("crm-call", help="Call a CRM MCP tool; non-read tools require exact approved arguments")
    crm_call.add_argument("--manifest", default="config/crm-integrations.json")
    crm_call.add_argument("--integration", required=True)
    crm_call.add_argument("--tool", required=True)
    crm_call.add_argument("--arguments", default="{}")
    crm_call.add_argument("--arguments-stdin", action="store_true")
    crm_call.add_argument("--approval-id", default="")
    crm_call.add_argument("--timeout", type=float, default=20.0)
    crm_call.set_defaults(func=command_crm_call)
    crm_reconcile = sub.add_parser(
        "crm-reconcile",
        help="Record what the CRM shows for an approved write whose outcome was unknown; never re-runs it",
    )
    crm_reconcile.add_argument("--manifest", default="config/crm-integrations.json")
    crm_reconcile.add_argument("--approval-id", required=True)
    crm_reconcile.add_argument("--applied", action="store_true", help="The write is present in the CRM")
    crm_reconcile.add_argument("--not-applied", action="store_true", help="The write is absent from the CRM")
    crm_reconcile.add_argument("--by", required=True)
    crm_reconcile.add_argument("--note", required=True, help="What was checked in the CRM")
    crm_reconcile.set_defaults(func=command_crm_reconcile)

    def add_client_workspace(command: argparse.ArgumentParser) -> None:
        command.add_argument("--workspace", default=".")
        command.add_argument("--beads-parent", default="")

    client_start = sub.add_parser("client-start", help="Start or retrieve one CRM client journey")
    add_client_workspace(client_start)
    client_start.add_argument("--integration", required=True)
    client_start.add_argument("--client-ref", required=True)
    client_start.add_argument("--name", required=True)
    client_start.add_argument("--pipeline", choices=["sales", "service"], default="sales")
    client_start.add_argument("--owner", default="")
    client_start.add_argument("--case", default="")
    client_start.set_defaults(func=command_client_start)
    client_list = sub.add_parser("client-list", help="List CRM client journeys with next follow-up state")
    add_client_workspace(client_list)
    client_list.add_argument("--status", choices=["active", "done"], default="")
    client_list.add_argument("--limit", type=int, default=100)
    client_list.set_defaults(func=command_client_list)
    client_show = sub.add_parser("client-show", help="Show a CRM client journey timeline and Beads follow-ups")
    add_client_workspace(client_show)
    client_show.add_argument("--journey", required=True)
    client_show.set_defaults(func=command_client_show)
    client_advance = sub.add_parser("client-advance", help="Advance a CRM client journey one reviewed stage")
    add_client_workspace(client_advance)
    client_advance.add_argument("--journey", required=True)
    client_advance.add_argument("--stage", required=True)
    client_advance.add_argument("--note", required=True)
    client_advance.add_argument("--force", action="store_true")
    client_advance.set_defaults(func=command_client_advance)
    client_followup = sub.add_parser("client-followup", help="Create a callback, appointment, visit, or other Beads follow-up")
    add_client_workspace(client_followup)
    client_followup.add_argument("--journey", required=True)
    client_followup.add_argument("--type", required=True, choices=["call", "appointment", "visit", "email", "document", "task"])
    client_followup.add_argument("--title", required=True)
    client_followup.add_argument("--due", required=True, help="ISO-8601 date and time with timezone")
    client_followup.add_argument("--notes", default="")
    client_followup.add_argument("--no-task", action="store_true", help="Store the follow-up without creating a Beads task")
    client_followup.set_defaults(func=command_client_followup)
    client_complete = sub.add_parser("client-followup-complete", help="Close a client follow-up with outcome evidence")
    add_client_workspace(client_complete)
    client_complete.add_argument("--id", required=True)
    client_complete.add_argument("--outcome", required=True)
    client_complete.set_defaults(func=command_client_followup_complete)
    client_due = sub.add_parser("client-followups-due", help="Claim due CRM client follow-ups with reminder cooldown")
    add_client_workspace(client_due)
    client_due.add_argument("--cooldown-hours", type=int, default=24)
    client_due.set_defaults(func=command_client_followups_due)
    client_brief = sub.add_parser("client-brief", help="Prepare a concise client-stage brief with optional local TTS")
    add_client_workspace(client_brief)
    client_brief.add_argument("--journey", required=True)
    client_brief.add_argument("--language", choices=["fr", "en"], default="fr")
    client_brief.add_argument("--speak", action="store_true")
    client_brief.add_argument("--voice", default="")
    client_brief.set_defaults(func=command_client_brief)
    loci_config = sub.add_parser("loci-configure", help="Configure an optional company-scoped loopback Loci evidence source")
    loci_config.add_argument("--scope", default="")
    loci_config.add_argument("--endpoint", default="http://127.0.0.1:17641")
    loci_config.add_argument("--token-env", default="LOCI_API_TOKEN", help="Environment variable name; never the secret value")
    loci_config.add_argument("--disable", action="store_true")
    loci_config.set_defaults(func=command_loci_configure)
    budget_set = sub.add_parser("agent-budget-set", help="Set audited daily limits for an agent role")
    budget_set.add_argument("--role", required=True)
    budget_set.add_argument("--max-runs", type=int, required=True)
    budget_set.add_argument("--max-external-calls", type=int, required=True)
    budget_set.add_argument("--max-cost-cents", type=int, required=True)
    budget_set.add_argument("--by", required=True)
    budget_set.set_defaults(func=command_agent_budget_set)
    routine_set = sub.add_parser("routine-set", help="Auditably assign, schedule, enable, or disable a MailOps routine")
    routine_set.add_argument("--id", required=True)
    routine_set.add_argument("--role", required=True)
    routine_set.add_argument("--cadence", required=True, choices=["hourly", "daily", "weekly"])
    routine_set.add_argument("--disable", action="store_true")
    routine_set.add_argument("--by", required=True)
    routine_set.set_defaults(func=command_routine_set)
    research_freeze = sub.add_parser("research-freeze", help="Freeze a private read-only Inbox and Sent evaluation snapshot")
    research_freeze.add_argument("--output", required=True)
    research_freeze.add_argument("--gold-file", default="tests/fixtures/historical_messages.jsonl")
    research_freeze.set_defaults(func=command_research_freeze)
    research_baseline = sub.add_parser("research-baseline", help="Evaluate current MailOps behavior on a frozen snapshot")
    research_baseline.add_argument("--dataset", required=True)
    research_baseline.set_defaults(func=command_research_baseline)
    research_run = sub.add_parser("research-run", help="Run the read-only candidate catalog and keep only significant improvements")
    research_run.add_argument("--dataset", required=True)
    research_run.add_argument("--output", default="")
    research_run.set_defaults(func=command_research_run)
    retrieval_config = sub.add_parser("retrieval-configure", help="Configure tenant-local hybrid retrieval and its loopback embedding model")
    retrieval_config.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    retrieval_config.add_argument("--endpoint", default="http://127.0.0.1:11434")
    retrieval_config.add_argument("--disable", action="store_true")
    retrieval_config.add_argument("--enable-production", action="store_true", help="Use hybrid evidence in draft recommendations; omit to keep shadow-only")
    retrieval_config.add_argument("--by", required=True)
    retrieval_config.set_defaults(func=command_retrieval_configure)
    ocr_config = sub.add_parser("document-ocr-configure", help="Configure the optional tenant-local vision-OCR second lane (uncitable facts; loopback Ollama only)")
    ocr_config.add_argument("--model", required=True, help="Ollama model tag, e.g. frob/unlimited-ocr:q8_0; ignored with --disable")
    ocr_config.add_argument("--endpoint", default="http://127.0.0.1:11434")
    ocr_config.add_argument("--disable", action="store_true")
    ocr_config.add_argument("--by", required=True)
    ocr_config.set_defaults(func=command_document_ocr_configure)
    tagging_eval = sub.add_parser("tagging-evaluate", help="Holdout evaluation: can embedding-kNN recover the rule-anchored topics?")
    tagging_review = sub.add_parser("tagging-review", help="Shadow report: semantic tag suggestions for fallback-classified mail (read-only)")
    tagging_apply = sub.add_parser("tagging-apply", help="Retag fallback messages whose suggestion clears the vote threshold; audited per message")
    for item in (tagging_eval, tagging_review, tagging_apply):
        item.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
        item.add_argument("--limit", type=int, default=200)
        item.add_argument("--neighbours", type=int, default=12)
        item.add_argument("--threshold", type=float, default=0.7)
    tagging_eval.set_defaults(func=command_tagging_evaluate)
    tagging_review.add_argument("--summary-only", action="store_true")
    tagging_review.set_defaults(func=command_tagging_review)
    tagging_apply.add_argument("--by", required=True)
    tagging_apply.set_defaults(func=command_tagging_apply)
    pipeline_seed = sub.add_parser("sales-pipeline-seed", help="Create the real-estate deal pipeline and its stages (idempotent)")
    pipeline_seed.add_argument("--by", required=True)
    pipeline_seed.set_defaults(func=command_sales_pipeline_seed)
    clients_sync = sub.add_parser("sales-clients-sync", help="Resolve inbound senders to client records; dry-run unless --apply")
    clients_sync.add_argument("--mailbox", default="info@gestionvelora.com")
    clients_sync.add_argument("--limit", type=int, default=500)
    clients_sync.add_argument("--apply", action="store_true", help="Write the client records; omit to preview")
    clients_sync.add_argument("--no-require-reply", action="store_true", help="Accept senders never replied to (much noisier)")
    clients_sync.add_argument("--resolve-names", action="store_true", help="Fetch missing display names from Graph, one lookup per new client")
    clients_sync.add_argument("--by", required=True)
    clients_sync.set_defaults(func=command_sales_clients_sync)
    followups = sub.add_parser("sales-followups", help="Every open deal with its next action and whether it is rotting")
    followups.add_argument("--rotting-only", action="store_true")
    followups.set_defaults(func=command_sales_followups)
    visit_schedule = sub.add_parser("sales-visit-schedule", help="Book a showing; the visit becomes the deal's next action")
    visit_schedule.add_argument("--deal", required=True)
    visit_schedule.add_argument("--starts-at", required=True, help="ISO datetime")
    visit_schedule.add_argument("--address", default="")
    visit_schedule.add_argument("--listing", default="", help="Listing reference, e.g. a Centris number")
    visit_schedule.add_argument("--by", required=True)
    visit_schedule.set_defaults(func=command_sales_visit_schedule)
    visit_outcome = sub.add_parser("sales-visit-outcome", help="Close a visit (liked/disliked/reschedule/no_show); re-arms the follow-up")
    visit_outcome.add_argument("--visit", required=True)
    visit_outcome.add_argument("--outcome", required=True, choices=["liked", "disliked", "reschedule", "no_show"])
    visit_outcome.add_argument("--notes", default="")
    visit_outcome.add_argument("--availability", default="", help="Client's reply text; date/time candidates are extracted, never auto-booked")
    visit_outcome.add_argument("--by", required=True)
    visit_outcome.set_defaults(func=command_sales_visit_outcome)
    inquiries = sub.add_parser("sales-inquiries", help="Recent listing inquiries and visit requests, with client-resolution state (read-only)")
    inquiries.add_argument("--mailbox", default="info@gestionvelora.com")
    inquiries.add_argument("--limit", type=int, default=200)
    inquiries.set_defaults(func=command_sales_inquiries)
    documents_sync = sub.add_parser("sales-documents-sync", help="File email attachments onto the client who sent them; dry-run unless --apply")
    documents_sync.add_argument("--apply", action="store_true")
    documents_sync.add_argument("--limit", type=int, default=5000)
    documents_sync.add_argument("--by", required=True)
    documents_sync.set_defaults(func=command_sales_documents_sync)
    client_file_cmd = sub.add_parser("sales-client-file", help="Everything on one client: deals, documents, cases, visits (read-only)")
    client_file_cmd.add_argument("--client", required=True, help="Email address or person id")
    client_file_cmd.set_defaults(func=command_sales_client_file)
    next_action = sub.add_parser("sales-next-action", help="Schedule the one next action a deal carries")
    next_action.add_argument("--deal", required=True)
    next_action.add_argument("--action", required=True)
    next_action.add_argument("--due", default="")
    next_action.add_argument("--by", required=True)
    next_action.set_defaults(func=command_sales_next_action)
    retrieval_index = sub.add_parser("retrieval-index", help="Index private messages with tenant-local semantic embeddings")
    retrieval_index.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    retrieval_index.add_argument("--endpoint", default="http://127.0.0.1:11434")
    retrieval_index.add_argument("--batch-size", type=int, default=32)
    retrieval_index.add_argument("--limit", type=int, default=0)
    retrieval_index.add_argument("--timeout", type=float, default=60.0)
    retrieval_index.set_defaults(func=command_retrieval_index)
    retrieval_search = sub.add_parser("retrieval-search", help="Search separate style, fact, case, and current-state lanes")
    retrieval_search.add_argument("--query", required=True)
    retrieval_search.add_argument("--message-id", default="")
    retrieval_search.add_argument("--case", default="")
    retrieval_search.add_argument("--lane-limit", type=int, default=3)
    retrieval_search.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    retrieval_search.add_argument("--endpoint", default="http://127.0.0.1:11434")
    retrieval_search.add_argument("--timeout", type=float, default=5.0)
    retrieval_search.add_argument("--no-semantic", action="store_true")
    retrieval_search.set_defaults(func=command_retrieval_search)
    retrieval_feedback = sub.add_parser("retrieval-feedback", help="Record selected, rejected, none-useful, and draft-edit retrieval feedback")
    retrieval_feedback.add_argument("--query-id", required=True)
    retrieval_feedback.add_argument("--selected", action="append", default=[])
    retrieval_feedback.add_argument("--rejected", action="append", default=[])
    retrieval_feedback.add_argument("--none-useful", action="store_true")
    retrieval_feedback.add_argument("--draft-edit-ratio", type=float)
    retrieval_feedback.add_argument("--by", required=True)
    retrieval_feedback.set_defaults(func=command_retrieval_feedback)
    retrieval_evaluate = sub.add_parser("retrieval-evaluate", help="Evaluate Recall@K, MRR, abstention, danger, edits, citations, and leakage")
    retrieval_evaluate.add_argument("--file", required=True)
    retrieval_evaluate.add_argument("--model", default=DEFAULT_EMBEDDING_MODEL)
    retrieval_evaluate.add_argument("--endpoint", default="http://127.0.0.1:11434")
    retrieval_evaluate.add_argument("--timeout", type=float, default=5.0)
    retrieval_evaluate.add_argument("--no-semantic", action="store_true")
    retrieval_evaluate.add_argument("--output", default="")
    retrieval_evaluate.set_defaults(func=command_retrieval_evaluate)
    retrieval_review = sub.add_parser("retrieval-review-export", help="Export a private relevance queue that requires human adjudication")
    retrieval_review.add_argument("--dataset", required=True)
    retrieval_review.add_argument("--output", required=True)
    retrieval_review.add_argument("--limit", type=int, default=300)
    retrieval_review.add_argument("--engineering-bootstrap", action="store_true", help="Populate weak labels for non-promotable engineering regression only")
    retrieval_review.set_defaults(func=command_retrieval_review_export)
    funding_sources = sub.add_parser("funding-sources", help="List the public funding, tender, program, and event sources the radar scans, with freshness")
    funding_sources.add_argument("--format", choices=["json", "text"], default="json")
    funding_sources.add_argument("--enable", action="append", default=[], help="Source id to enable")
    funding_sources.add_argument("--disable", action="append", default=[], help="Source id to disable")
    funding_sources.add_argument("--by", default="")
    funding_sources.set_defaults(func=command_funding_sources)
    funding_scan = sub.add_parser("funding-scan", help="Read-only scan of Québec/Canada/Montréal public sources; stores scored opportunities (HTTP GET only)")
    funding_scan.add_argument("--source", action="append", default=[], help="Scan only this source id (repeatable)")
    funding_scan.add_argument("--timeout", type=float, default=45.0)
    funding_scan.set_defaults(func=command_funding_scan)
    funding_ask = sub.add_parser("funding-ask", help="Ask what funding, tenders, programs, or events the company can apply for right now")
    funding_ask.add_argument("--question", default="", help="Natural-language question; category words (subvention, appel d'offres, événement…) narrow the answer")
    funding_ask.add_argument("--category", choices=list(FUNDING_CATEGORIES), default="")
    funding_ask.add_argument("--jurisdiction", choices=list(FUNDING_JURISDICTIONS), default="")
    funding_ask.add_argument("--limit", type=int, default=25)
    funding_ask.add_argument("--min-score", type=float, default=0.0)
    funding_ask.add_argument("--include-reviewed", action="store_true", help="Also show dismissed and not-eligible items")
    funding_ask.add_argument("--format", choices=["json", "text"], default="text")
    funding_ask.set_defaults(func=command_funding_ask)
    funding_review = sub.add_parser("funding-review", help="Record the operator decision on one opportunity (audited; nothing is submitted)")
    funding_review.add_argument("--id", required=True)
    funding_review.add_argument("--status", required=True, choices=list(FUNDING_REVIEW_STATUSES))
    funding_review.add_argument("--note", default="")
    funding_review.add_argument("--by", required=True)
    funding_review.set_defaults(func=command_funding_review)
    funding_profile = sub.add_parser("funding-profile", help="Show or update the company funding profile used for matching")
    funding_profile.add_argument("--set-file", default="", help="JSON file whose keys are merged into the profile")
    funding_profile.add_argument("--set", action="append", default=[], help="key=value (JSON values accepted), repeatable")
    funding_profile.add_argument("--by", default="")
    funding_profile.set_defaults(func=command_funding_profile)
    ob_list = sub.add_parser("obligations-list", help="List ledger obligations (open by default) with their risk")
    ob_list.add_argument("--status", choices=list(OBLIGATION_STATUSES), default="")
    ob_list.add_argument("--kind", choices=list(OBLIGATION_KINDS), default="")
    ob_list.add_argument("--property", default="")
    ob_list.add_argument("--all", action="store_true", help="Include satisfied and cancelled")
    ob_list.add_argument("--limit", type=int, default=500)
    ob_list.add_argument("--format", choices=["json", "text"], default="text")
    ob_list.set_defaults(func=command_obligations_list)
    ob_add = sub.add_parser("obligations-add", help="Record one dated commitment in the ledger (audited)")
    ob_add.add_argument("--title", required=True)
    ob_add.add_argument("--kind", choices=list(OBLIGATION_KINDS), default="other")
    ob_add.add_argument("--due", default="", help="ISO date or datetime")
    ob_add.add_argument("--counterparty", default="")
    ob_add.add_argument("--amount", default="")
    ob_add.add_argument("--owner", default="")
    ob_add.add_argument("--property", default="", help="Building or syndicate key, e.g. 'SDC Enticy'")
    ob_add.add_argument("--consequence", default="")
    ob_add.add_argument("--notes", default="")
    ob_add.add_argument("--status", choices=list(OBLIGATION_STATUSES), default="")
    ob_add.add_argument("--waiting-on", default="")
    ob_add.add_argument("--promised", default="", help="Date the third party promised, for waiting obligations")
    ob_add.add_argument("--evidence", action="append", default=[], help="Evidence label or reference (repeatable)")
    ob_add.add_argument("--recurrence", default="", help='JSON such as {"months": 1, "until": "2027-07-31"}')
    ob_add.add_argument("--case", default="", help="MailOps case key this obligation comes from")
    ob_add.add_argument("--ref", default="", help="External reference for idempotent re-imports")
    ob_add.add_argument("--by", required=True)
    ob_add.set_defaults(func=command_obligations_add)
    ob_update = sub.add_parser("obligations-update", help="Change status, dates, owner, or attach evidence; closing needs evidence")
    ob_update.add_argument("--id", required=True)
    ob_update.add_argument("--status", choices=list(OBLIGATION_STATUSES), default="")
    ob_update.add_argument("--evidence", action="append", default=[])
    ob_update.add_argument("--note", default="")
    ob_update.add_argument("--set", action="append", default=[], help="key=value for due_at, promised_at, owner, waiting_on, amount, counterparty…")
    ob_update.add_argument("--by", required=True)
    ob_update.set_defaults(func=command_obligations_update)
    ob_import = sub.add_parser("obligations-import", help="Import obligations from a JSON file (idempotent by external_ref)")
    ob_import.add_argument("--file", required=True)
    ob_import.add_argument("--by", required=True)
    ob_import.set_defaults(func=command_obligations_import)
    ob_sync = sub.add_parser("obligations-sync", help="Derive obligations from invoice states and funding decisions; mark breaches")
    ob_sync.set_defaults(func=command_obligations_sync)
    ob_brief = sub.add_parser("obligations-brief", help="Daily at-risk brief: breached, due soon, waiting past promise, signals")
    ob_brief.add_argument("--soon-days", type=int, default=7)
    ob_brief.add_argument("--watch-days", type=int, default=30)
    ob_brief.add_argument("--format", choices=["json", "text"], default="text")
    ob_brief.set_defaults(func=command_obligations_brief)
    verification_import = sub.add_parser("verification-inputs-import", help="Import reviewed accounting controls for deposits, condo fees, UpperBee, insurance, maintenance, and budget")
    verification_import.add_argument("--file", required=True)
    verification_import.add_argument("--by", required=True)
    verification_import.set_defaults(func=command_verification_inputs_import)
    verification_preview = sub.add_parser("verification-preview", help="Preview a monthly verification pack without writing a PDF")
    verification_preview.add_argument("--period", default="previous", help="YYYY-MM or previous")
    verification_preview.add_argument("--property", required=True)
    verification_preview.set_defaults(func=command_verification_preview)
    verification_pack = sub.add_parser("verification-pack", help="Generate and receipt an evidence-linked monthly board PDF")
    verification_pack.add_argument("--period", default="previous", help="YYYY-MM or previous")
    verification_pack.add_argument("--property", required=True)
    verification_pack.add_argument("--output-root", default="var/verification-packs")
    verification_pack.add_argument("--by", required=True)
    verification_pack.set_defaults(func=command_verification_pack)
    verification_aga = sub.add_parser("verification-aga", help="Generate an AGA roll-up from twelve monthly pack receipts")
    verification_aga.add_argument("--year", type=int, required=True)
    verification_aga.add_argument("--property", required=True)
    verification_aga.add_argument("--output-root", default="var/verification-packs")
    verification_aga.add_argument("--by", required=True)
    verification_aga.set_defaults(func=command_verification_aga)
    return result


def main(argv: List[str] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
