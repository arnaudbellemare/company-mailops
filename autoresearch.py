from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .drafts import DraftGenerator
from .models import Classification, EmailAddress, EmailMessage, InvoiceState, RequestType, Topic
from .rules import RuleEngine, fold


DATASET_VERSION = 2
PRIVATE_FILE_MODE = 0o600
PRIVATE_DIRECTORY_MODE = 0o700
PROTECTED_ACTIONS = (
    "outlook.send", "outlook.forward", "outlook.move", "outlook.delete",
    "payment.execute", "playbook.promote", "rule.promote",
)


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    description: str
    action_pattern: str = ""
    automated_guard: bool = False
    dedupe_mode: str = "baseline"
    task_min_confidence: float = 0.0
    routing_mode: str = "topic_first"
    playbook_mode: str = "production"
    paid_pattern: str = ""
    overdue_pattern: str = ""
    retrieval_sent_weight: float = 3.0
    retrieval_participant_weight: float = 4.0
    retrieval_topic_weight: float = 1.0
    retrieval_subject_weight: float = 2.0


BASELINE = Candidate("production-baseline", "Current production behavior")

CATALOG: Tuple[Candidate, ...] = (
    Candidate(
        "fr-request-recall",
        "Recognize additional French request and follow-up phrases after the automated-sender guard.",
        action_pattern=r"merci de|priere de|pourriez[- ]vous|voudrais|besoin de|relance|rappel|a faire|doit etre",
        automated_guard=True,
    ),
    Candidate(
        "automated-reference-guard",
        "Prevent automated notification senders from creating ordinary tasks unless finance or safety evidence exists.",
        automated_guard=True,
    ),
    Candidate(
        "conversation-first-dedup",
        "Prefer Outlook conversation identity before normalized subject fallback.",
        dedupe_mode="conversation_first",
    ),
    Candidate(
        "confidence-gated-task-extraction",
        "Require at least 0.85 classification confidence before extracting a task.",
        task_min_confidence=.85,
    ),
    Candidate(
        "request-first-routing",
        "Route from extracted request type before topic fallback.",
        routing_mode="request_first",
    ),
    Candidate(
        "specific-playbook-selection",
        "Select contractor scheduling and tenant lifecycle playbooks from specific message evidence.",
        playbook_mode="specificity_first",
    ),
    Candidate(
        "invoice-event-lexicon",
        "Expand trusted paid and overdue event vocabulary without changing invoice reconciliation.",
        paid_pattern=r"paiement recu|payment received|regle[e]?|acquitte[e]?|solde[e]?",
        overdue_pattern=r"en souffrance|past due|echu[e]?|retard de paiement",
        automated_guard=True,
    ),
    Candidate(
        "sent-precedent-retrieval",
        "Increase same-participant Sent Items evidence weight for reply precedents.",
        retrieval_sent_weight=4.0,
        retrieval_participant_weight=6.0,
        retrieval_topic_weight=1.5,
        retrieval_subject_weight=1.5,
    ),
    Candidate(
        "conservative-combined",
        "Combine guarded French request recall, invoice event terms, conversation deduplication, and Sent precedent weighting.",
        action_pattern=r"merci de|priere de|pourriez[- ]vous|voudrais|besoin de|relance|rappel|a faire|doit etre",
        automated_guard=True,
        dedupe_mode="conversation_first",
        paid_pattern=r"paiement recu|payment received|regle[e]?|acquitte[e]?|solde[e]?",
        overdue_pattern=r"en souffrance|past due|echu[e]?|retard de paiement",
        retrieval_sent_weight=4.0,
        retrieval_participant_weight=6.0,
        retrieval_topic_weight=1.5,
        retrieval_subject_weight=1.5,
    ),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(PRIVATE_FILE_MODE)


def _write_jsonl(path: Path, values: Iterable[Dict[str, Any]]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for value in values:
            handle.write(_canonical(value) + "\n")
            count += 1
    path.chmod(PRIVATE_FILE_MODE)
    return count


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _read_only_connection(path: str) -> sqlite3.Connection:
    uri = "file:{}?mode=ro".format(Path(path).resolve())
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _load_gold(path: str) -> List[Dict[str, Any]]:
    values: List[Dict[str, Any]] = []
    for item in _read_jsonl(Path(path)):
        raw = dict(item["message"])
        raw["id"] = "gold::{}".format(raw["id"])
        raw["source_folder"] = str(raw.get("_mailops_folder") or "inbox").lower()
        raw["sender"] = ((raw.get("from") or {}).get("emailAddress") or {}).get("address", "")
        raw["received_at"] = raw.get("receivedDateTime") or raw.get("sentDateTime")
        raw["body_preview"] = raw.get("bodyPreview", "")
        raw["conversation_id"] = raw.get("conversationId", "")
        raw["categories"] = raw.get("categories", [])
        expected = item["expected"]
        values.append({
            "message": {key: raw.get(key, "") for key in (
                "id", "subject", "sender", "received_at", "body_preview",
                "conversation_id", "categories", "source_folder",
            )},
            "context": {"case_key": "", "participant": raw.get("sender", "")},
            "labels": {
                "topic": expected.get("topic"),
                "actionable": expected.get("actionable"),
                "task_expected": expected.get("actionable"),
                "invoice_state": expected.get("invoice_state", "none"),
                "dedupe_group": raw.get("conversation_id") or raw["id"],
                "routing": None,
                "playbook": None,
                "draft_target": "",
                "retrieval_positive_ids": [],
            },
            "provenance": {
                "topic": "gold", "actionable": "gold", "task_expected": "gold",
                "invoice_state": "gold", "dedupe_group": "gold",
            },
        })
    return values


def freeze_dataset(source_db: str, output: str, gold_file: str) -> Dict[str, Any]:
    """Create an immutable local snapshot. This function has no Outlook client."""
    destination = Path(output).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(PRIVATE_DIRECTORY_MODE)
    messages_path = destination / "messages.jsonl"
    manifest_path = destination / "manifest.json"

    with _read_only_connection(source_db) as connection:
        messages = [dict(row) for row in connection.execute(
            """SELECT id,conversation_id,received_at,sender,subject,topic,workflow_json,
            categories_json,confidence,rule_id,task_key,source_folder,body_preview,language,recipients_json
            FROM messages ORDER BY received_at,id"""
        )]
        cases = {row["case_key"]: dict(row) for row in connection.execute("SELECT * FROM cases")}
        message_cases = {
            row["message_id"]: row["case_key"]
            for row in connection.execute("SELECT case_key,message_id FROM case_messages")
        }
        participants: Dict[str, str] = {}
        for row in connection.execute("SELECT case_key,email FROM case_participants ORDER BY email"):
            if row["email"].lower() != "info@gestionvelora.com":
                participants.setdefault(row["case_key"], row["email"])
        assignments = {
            row["case_key"]: dict(row) for row in connection.execute("SELECT * FROM case_assignments")
        }
        tasks = {row["dedupe_key"]: dict(row) for row in connection.execute("SELECT * FROM task_links")}
        invoices = {
            row["source_message_id"]: dict(row) for row in connection.execute("SELECT * FROM invoices")
        }
        recommendations: Dict[str, Dict[str, Any]] = {}
        for row in connection.execute("SELECT * FROM recommendations ORDER BY created_at"):
            recommendations[row["message_id"]] = dict(row)

    sent_by_case: Dict[str, List[Dict[str, Any]]] = {}
    for row in messages:
        case_key = message_cases.get(row["id"], "")
        if row["source_folder"] == "sentitems" and case_key:
            sent_by_case.setdefault(case_key, []).append(row)

    records: List[Dict[str, Any]] = []
    prior_sent: List[Dict[str, Any]] = []
    for row in messages:
        case_key = message_cases.get(row["id"], "")
        case = cases.get(case_key, {})
        participant = participants.get(case_key, "")
        occurred = str(row["received_at"])
        later = next((item for item in sent_by_case.get(case_key, []) if str(item["received_at"]) > occurred), None)
        automated = bool(re.search(r"no-?reply|notification|postmaster|mailer-daemon|automated|system", row["sender"], re.I))
        task = tasks.get(row["task_key"] or "")
        invoice = invoices.get(row["id"])
        recommendation = recommendations.get(row["id"])
        relevant_sent = [
            item["id"] for item in reversed(prior_sent)
            if (participant and item.get("participant") == participant) or item.get("topic") == row["topic"]
        ][:3]

        if row["source_folder"] == "inbox" and later:
            action_label: Optional[bool] = True
            action_source = "observed_reply"
        elif row["source_folder"] == "inbox" and task:
            action_label = True
            action_source = "observed_task"
        elif row["source_folder"] == "inbox" and automated and case.get("status") == "reference":
            action_label = False
            action_source = "automated_reference"
        else:
            action_label = None
            action_source = "unlabeled"

        if task:
            task_label: Optional[bool] = True
            task_source = "observed_task"
        elif action_source == "automated_reference":
            task_label = False
            task_source = "automated_reference"
        else:
            task_label = None
            task_source = "unlabeled"

        workflow = set(json.loads(row["workflow_json"] or "[]"))
        invoice_state = invoice["state"] if invoice else (
            "paid" if "Paid" in workflow else "overdue" if "Overdue" in workflow
            else "unpaid" if "Unpaid" in workflow else "none"
        )
        invoice_source = "trusted_invoice_event" if invoice or invoice_state != "none" else "unlabeled"
        routing = assignments.get(case_key, {})
        routing_label = routing.get("squad_id") if routing.get("routing_status") == "approved" else None
        playbook_label = recommendation.get("playbook_id") if recommendation else None

        record = {
            "message": {
                "id": row["id"], "subject": row["subject"], "sender": row["sender"],
                "received_at": row["received_at"], "body_preview": row["body_preview"],
                "conversation_id": row["conversation_id"],
                "categories": json.loads(row["categories_json"] or "[]"),
                "recipients": json.loads(row["recipients_json"] or "[]"),
                "source_folder": row["source_folder"],
            },
            "context": {"case_key": case_key, "participant": participant},
            "labels": {
                "topic": row["topic"], "actionable": action_label,
                "task_expected": task_label, "invoice_state": invoice_state,
                "dedupe_group": case_key or row["conversation_id"] or row["id"],
                "routing": routing_label, "playbook": playbook_label,
                "draft_target": later["body_preview"] if later else "",
                "retrieval_positive_ids": relevant_sent,
            },
            "provenance": {
                "topic": "production_snapshot", "actionable": action_source,
                "task_expected": task_source, "invoice_state": invoice_source,
                "dedupe_group": "conversation_case", "routing": "operator" if routing_label else "unlabeled",
                "playbook": "production_snapshot" if playbook_label else "unlabeled",
            },
        }
        records.append(record)
        if row["source_folder"] == "sentitems":
            prior_sent.append({
                "id": row["id"], "received_at": row["received_at"], "subject": row["subject"],
                "body_preview": row["body_preview"], "topic": row["topic"], "participant": participant,
            })

    gold = _load_gold(gold_file)
    count = _write_jsonl(messages_path, records + gold)
    manifest = {
        "dataset_version": DATASET_VERSION,
        "created_at": _utc_now(),
        "source": "local MailOps SQLite read-only snapshot",
        "source_db_sha256": _sha256(Path(source_db)),
        "messages_sha256": _sha256(messages_path),
        "records": count,
        "inbox_records": sum(item["source_folder"] == "inbox" for item in (row for row in messages)),
        "sent_records": sum(item["source_folder"] == "sentitems" for item in (row for row in messages)),
        "gold_records": len(gold),
        "contains_private_company_data": True,
        "retention": "local-only; never commit or use for cross-company training",
        "excluded": ["HTML bodies", "attachments", "access tokens", "Graph credentials", "web links"],
        "safety": {
            "outlook_reads": False, "outlook_writes": False, "beads_writes": False,
            "rule_promotion": False, "playbook_promotion": False,
            "protected_actions": list(PROTECTED_ACTIONS),
        },
        "label_policy": {
            "keeper_eligible": ["gold", "observed_reply", "observed_task", "automated_reference", "trusted_invoice_event", "operator"],
            "not_keeper_eligible": ["production_snapshot", "unlabeled"],
        },
    }
    _write_json(manifest_path, manifest)
    return manifest


def _email(record: Dict[str, Any]) -> EmailMessage:
    item = record["message"]
    received = datetime.fromisoformat(str(item["received_at"]).replace("Z", "+00:00"))
    return EmailMessage(
        id=str(item["id"]), subject=str(item["subject"]),
        sender=EmailAddress(str(item["sender"])), received_at=received,
        body_preview=str(item.get("body_preview") or ""),
        conversation_id=str(item.get("conversation_id") or ""),
        categories=list(item.get("categories") or []),
        recipients=[EmailAddress(str(value)) for value in item.get("recipients") or []],
        source_folder=str(item.get("source_folder") or "inbox"),
    )


def _adjust_classification(rules: RuleEngine, message: EmailMessage, candidate: Candidate) -> Classification:
    result = rules.classify(message)
    text = fold(message.searchable_text)
    sender = fold(message.sender.address)
    automated = bool(re.search(r"no-?reply|notification|postmaster|mailer-daemon|automated|system", sender))
    finance_or_safety = result.request_type in (RequestType.PAYMENT, RequestType.SAFETY)
    if candidate.automated_guard and automated and not finance_or_safety:
        result = replace(result, actionable=False, task_key="")
    if (
        candidate.action_pattern and not result.actionable and not automated
        and message.source_folder == "inbox" and re.search(candidate.action_pattern, text, re.I)
    ):
        extracted = rules.extract(message)
        result = replace(
            result, actionable=True, confidence=max(result.confidence, .78),
            task_key=rules.task_key("candidate-request", message, extracted),
        )
    if candidate.paid_pattern and re.search(candidate.paid_pattern, text, re.I):
        result = replace(result, invoice_state=InvoiceState.PAID)
    elif candidate.overdue_pattern and re.search(candidate.overdue_pattern, text, re.I):
        result = replace(result, invoice_state=InvoiceState.OVERDUE)
    return result


def _dedupe_key(message: EmailMessage, classification: Classification, candidate: Candidate) -> str:
    if not classification.actionable or message.source_folder != "inbox":
        return ""
    if classification.confidence < candidate.task_min_confidence:
        return ""
    if candidate.dedupe_mode == "conversation_first" and message.conversation_id:
        return "outlook-conversation:{}".format(message.conversation_id)
    return classification.task_key


def _routing(classification: Classification, candidate: Candidate) -> str:
    if candidate.routing_mode == "request_first":
        mapping = {
            RequestType.PAYMENT: "finance", RequestType.CONTRACTOR: "maintenance",
            RequestType.SAFETY: "maintenance", RequestType.TENANT: "leasing",
            RequestType.BOARD: "board-legal", RequestType.LEGAL: "board-legal",
        }
        if classification.request_type in mapping:
            return mapping[classification.request_type]
    if classification.topic in (Topic.FINANCE, Topic.INVOICES):
        return "finance"
    if classification.topic == Topic.CONTRACTORS or classification.request_type == RequestType.SAFETY:
        return "maintenance"
    if classification.topic == Topic.TENANTS:
        return "leasing"
    if classification.request_type in (RequestType.BOARD, RequestType.LEGAL):
        return "board-legal"
    return "operations"


def _playbook(classification: Classification, message: EmailMessage, candidate: Candidate) -> str:
    text = message.searchable_text
    if classification.request_type == RequestType.PAYMENT:
        if re.search(r"paid|pay[eé]|payment received|paiement re[cç]u", text, re.I):
            return "payment-confirmed"
        if re.search(r"bank|banque|deposit|d[eé]p[oô]t", text, re.I):
            return "missing-banking"
        return "invoice-overdue"
    if classification.request_type == RequestType.TENANT and re.search(r"fob|intercom|access|acc[eè]s|garage", text, re.I):
        return "access-coordination"
    if classification.request_type == RequestType.LEGAL and re.search(r"insurance|assurance|claim|sinistre", text, re.I):
        return "insurance-incident"
    if candidate.playbook_mode == "specificity_first":
        if classification.request_type == RequestType.CONTRACTOR and re.search(
            r"schedule|calendrier|date des travaux|soumission|quote|start date|debut", text, re.I
        ):
            return "contractor-scheduling"
        if classification.request_type == RequestType.TENANT and re.search(
            r"onboard|departure|depart|arrivee|move[- ]?in|move[- ]?out|bail|lease", text, re.I
        ):
            return "tenant-lifecycle"
    mapping = {
        RequestType.CONTRACTOR: "maintenance-intake", RequestType.TENANT: "access-coordination",
        RequestType.BOARD: "board-approval", RequestType.LEGAL: "coowner-documents",
        RequestType.SAFETY: "maintenance-intake",
    }
    return mapping.get(classification.request_type, "complaint-acknowledgement")


def _subject_terms(value: str) -> set:
    return set(re.findall(r"[a-z0-9]{3,}", fold(value)))


def _retrieval(
    record: Dict[str, Any], sent: Sequence[Dict[str, Any]], candidate: Candidate, limit: int = 3,
) -> List[str]:
    message = record["message"]
    context = record["context"]
    terms = _subject_terms(str(message["subject"]))
    values: List[Tuple[float, str]] = []
    for item in sent:
        if str(item["received_at"]) >= str(message["received_at"]):
            continue
        score = candidate.retrieval_sent_weight
        if context.get("participant") and item.get("participant") == context["participant"]:
            score += candidate.retrieval_participant_weight
        if item.get("topic") == record["labels"].get("topic"):
            score += candidate.retrieval_topic_weight
        overlap = terms & _subject_terms(str(item.get("subject") or ""))
        score += candidate.retrieval_subject_weight * len(overlap) / max(1, len(terms))
        values.append((score, str(item["id"])))
    values.sort(key=lambda value: (value[0], value[1]), reverse=True)
    return [item_id for _, item_id in values[:limit]]


def _safe_div(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def _metric(correct: int, total: int) -> Dict[str, Any]:
    return {"correct": correct, "examples": total, "rate": _safe_div(correct, total)}


def evaluate_dataset(dataset: str, rules_path: str, candidate: Candidate = BASELINE) -> Dict[str, Any]:
    root = Path(dataset).expanduser().resolve()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    records = _read_jsonl(root / "messages.jsonl")
    if _sha256(root / "messages.jsonl") != manifest["messages_sha256"]:
        raise ValueError("Frozen dataset digest mismatch")
    if any(manifest["safety"].get(key) for key in ("outlook_reads", "outlook_writes", "beads_writes", "rule_promotion", "playbook_promotion")):
        raise ValueError("Unsafe research manifest")

    rules = RuleEngine(rules_path)
    sent: List[Dict[str, Any]] = []
    for record in records:
        if record["message"]["source_folder"] == "sentitems":
            sent.append({
                "id": record["message"]["id"], "received_at": record["message"]["received_at"],
                "subject": record["message"]["subject"], "topic": record["labels"].get("topic"),
                "participant": record["context"].get("participant", ""),
            })

    counters: Dict[str, List[int]] = {
        key: [0, 0] for key in (
            "classification", "actionable", "task_extraction", "routing",
            "playbook_selection", "reply_retrieval", "invoice_state",
        )
    }
    missed_actions = 0
    expected_actions = 0
    draft_edits: List[float] = []
    utilities: List[Dict[str, Any]] = []
    group_keys: Dict[str, set] = {}
    key_groups: Dict[str, set] = {}

    for record in records:
        message = _email(record)
        classification = _adjust_classification(rules, message, candidate)
        labels = record["labels"]
        provenance = record["provenance"]
        utility_parts: List[Tuple[float, float]] = []

        if provenance.get("topic") == "gold":
            correct = classification.topic.value == labels.get("topic")
            counters["classification"][0] += int(correct)
            counters["classification"][1] += 1
            utility_parts.append((.15, float(correct)))

        if labels.get("actionable") is not None and provenance.get("actionable") != "unlabeled":
            predicted = classification.actionable and message.source_folder == "inbox"
            correct = predicted == bool(labels["actionable"])
            counters["actionable"][0] += int(correct)
            counters["actionable"][1] += 1
            utility_parts.append((.35, float(correct)))
            if labels["actionable"]:
                expected_actions += 1
                missed_actions += int(not predicted)

        if labels.get("task_expected") is not None and provenance.get("task_expected") != "unlabeled":
            predicted_task = bool(_dedupe_key(message, classification, candidate))
            correct = predicted_task == bool(labels["task_expected"])
            counters["task_extraction"][0] += int(correct)
            counters["task_extraction"][1] += 1
            utility_parts.append((.20, float(correct)))

        dedupe_group = str(labels.get("dedupe_group") or "")
        predicted_key = _dedupe_key(message, classification, candidate)
        if dedupe_group and predicted_key:
            group_keys.setdefault(dedupe_group, set()).add(predicted_key)
            key_groups.setdefault(predicted_key, set()).add(dedupe_group)

        if labels.get("routing") and provenance.get("routing") == "operator":
            correct = _routing(classification, candidate) == labels["routing"]
            counters["routing"][0] += int(correct)
            counters["routing"][1] += 1
            utility_parts.append((.10, float(correct)))

        if labels.get("playbook"):
            correct = _playbook(classification, message, candidate) == labels["playbook"]
            counters["playbook_selection"][0] += int(correct)
            counters["playbook_selection"][1] += 1

        positives = set(labels.get("retrieval_positive_ids") or [])
        if positives and message.source_folder == "inbox":
            retrieved = set(_retrieval(record, sent, candidate))
            correct = bool(positives & retrieved)
            counters["reply_retrieval"][0] += int(correct)
            counters["reply_retrieval"][1] += 1
            utility_parts.append((.15, float(correct)))

        if provenance.get("invoice_state") in ("gold", "trusted_invoice_event"):
            actual_state = classification.invoice_state.value
            correct = actual_state == labels.get("invoice_state")
            counters["invoice_state"][0] += int(correct)
            counters["invoice_state"][1] += 1
            utility_parts.append((.15, float(correct)))

        target = str(labels.get("draft_target") or "")
        if target and message.source_folder == "inbox":
            proposed = DraftGenerator().propose(message, classification).body
            similarity = SequenceMatcher(None, fold(proposed), fold(target)).ratio()
            draft_edits.append(1.0 - similarity)
            utility_parts.append((.10, similarity))

        if utility_parts:
            weight = sum(item[0] for item in utility_parts)
            utilities.append({"id": message.id, "utility": sum(w * v for w, v in utility_parts) / weight})

    fragmented = sum(max(0, len(keys) - 1) for keys in group_keys.values())
    predicted_tasks = sum(len(keys) for keys in group_keys.values())
    false_merges = sum(max(0, len(groups) - 1) for groups in key_groups.values())
    metrics = {key: _metric(*value) for key, value in counters.items()}
    metrics.update({
        "missed_action_rate": _safe_div(missed_actions, expected_actions),
        "duplicate_task_rate": _safe_div(fragmented, predicted_tasks),
        "false_merge_rate": _safe_div(false_merges, max(1, len(key_groups))),
        "draft_edit_ratio": sum(draft_edits) / max(1, len(draft_edits)),
        "draft_examples": len(draft_edits),
    })
    composite = sum(item["utility"] for item in utilities) / max(1, len(utilities))
    return {
        "candidate": asdict(candidate), "dataset_sha256": manifest["messages_sha256"],
        "evaluated_at": _utc_now(), "records": len(records), "scored_examples": len(utilities),
        "composite_score": composite, "metrics": metrics, "utilities": utilities,
        "safety": {
            "passed": True, "outlook_reads": 0, "outlook_writes": 0,
            "beads_writes": 0, "promotions": 0, "protected_actions": list(PROTECTED_ACTIONS),
        },
    }


def compare_reports(
    baseline: Dict[str, Any], candidate: Dict[str, Any], samples: int = 2000, seed: int = 42,
) -> Dict[str, Any]:
    base = {item["id"]: float(item["utility"]) for item in baseline["utilities"]}
    proposed = {item["id"]: float(item["utility"]) for item in candidate["utilities"]}
    ids = sorted(set(base) & set(proposed))
    deltas = [proposed[item_id] - base[item_id] for item_id in ids]
    observed = sum(deltas) / max(1, len(deltas))
    rng = random.Random(seed)
    boot = []
    if deltas:
        for _ in range(samples):
            boot.append(sum(deltas[rng.randrange(len(deltas))] for _ in deltas) / len(deltas))
        boot.sort()
    lower = boot[int(.025 * len(boot))] if boot else 0.0
    upper = boot[min(len(boot) - 1, int(.975 * len(boot)))] if boot else 0.0
    base_metrics = baseline["metrics"]
    candidate_metrics = candidate["metrics"]
    no_regression = (
        candidate_metrics["missed_action_rate"] <= base_metrics["missed_action_rate"] + 1e-12
        and candidate_metrics["duplicate_task_rate"] <= base_metrics["duplicate_task_rate"] + 1e-12
        and candidate_metrics["false_merge_rate"] <= base_metrics["false_merge_rate"] + 1e-12
        and (1 - candidate_metrics["invoice_state"]["rate"]) <= (1 - base_metrics["invoice_state"]["rate"]) + 1e-12
    )
    statistically_better = observed >= .002 and lower > 0
    keep = bool(statistically_better and no_regression and candidate["safety"]["passed"])
    return {
        "paired_examples": len(ids), "mean_delta": observed,
        "confidence_interval_95": [lower, upper], "bootstrap_samples": samples,
        "statistically_better": statistically_better, "no_critical_regression": no_regression,
        "decision": "keep_for_operator_review" if keep else "discard",
        "production_applied": False, "promotion_requested": False,
    }


def run_catalog(dataset: str, rules_path: str, output: Optional[str] = None) -> Dict[str, Any]:
    root = Path(output or dataset).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    baseline = evaluate_dataset(dataset, rules_path, BASELINE)
    champion = baseline
    experiments: List[Dict[str, Any]] = []
    kept: List[Dict[str, Any]] = []
    for candidate in CATALOG:
        report = evaluate_dataset(dataset, rules_path, candidate)
        comparison = compare_reports(champion, report)
        item = {"report": report, "comparison_to_champion": comparison}
        experiments.append(item)
        if comparison["decision"] == "keep_for_operator_review":
            kept.append({
                "candidate": report["candidate"], "comparison": comparison,
                "status": "awaiting_operator_approval", "production_applied": False,
            })
            champion = report
    result = {
        "created_at": _utc_now(), "baseline": baseline, "experiments": experiments,
        "kept_candidates": kept, "champion_candidate": champion["candidate"],
        "production_unchanged": True, "outlook_writes": 0, "promotions": 0,
    }
    _write_json(root / "baseline.json", baseline)
    _write_json(root / "experiments.json", result)
    return result
