import difflib
import re
from typing import Dict, List

from .database import StateStore
from .models import Classification, DraftProposal, EmailMessage, Language, RequestType
from .privacy import contains_prohibited_template_fact, sensitive_fingerprint


TEMPLATES: Dict[str, Dict[Language, str]] = {
    "tenant-onboarding": {
        Language.FRENCH: "Bonjour {name},\n\nBien reçu. Afin de compléter l'ajout pour l'unité {unit}, il nous faut {missing}. Une fois les documents reçus, nous confirmerons l'activation des accès.\n\nMerci.",
        Language.ENGLISH: "Hi {name},\n\nWell received. To complete the setup for unit {unit}, we still need {missing}. Once received, we will confirm that access has been activated.\n\nThanks.",
    },
    "maintenance": {
        Language.FRENCH: "Bonjour {name},\n\nBien reçu. Nous allons vérifier la responsabilité et la prochaine intervention concernant {subject}. Pouvez-vous nous transmettre les renseignements ou photos manquants, s'il y a lieu?\n\nMerci.",
        Language.ENGLISH: "Hi {name},\n\nWell received. We will verify responsibility and the next intervention regarding {subject}. Please send any missing details or photos, if applicable.\n\nThanks.",
    },
    "payment-review": {
        Language.FRENCH: "Bonjour {name},\n\nBien reçu. Nous vérifions actuellement {subject}. Nous vous confirmerons la prochaine étape dès que les renseignements auront été validés.\n\nMerci.",
        Language.ENGLISH: "Hi {name},\n\nWell received. We are currently reviewing {subject}. We will confirm the next step once the information has been validated.\n\nThanks.",
    },
    "legal-review": {
        Language.FRENCH: "Bonjour {name},\n\nBien reçu. Nous vérifions les documents et l'autorisation applicables à {subject}. Nous vous confirmerons les éléments disponibles avant la transmission.\n\nMerci.",
        Language.ENGLISH: "Hi {name},\n\nWell received. We are verifying the documents and authorization applicable to {subject}. We will confirm what can be provided before transmission.\n\nThanks.",
    },
    "clarification": {
        Language.FRENCH: "Bonjour {name},\n\nAfin de traiter la demande correctement, pouvez-vous confirmer les renseignements manquants concernant {subject}?\n\nMerci.",
        Language.ENGLISH: "Hi {name},\n\nTo make sure we handle this correctly, could you confirm the missing information regarding {subject}?\n\nThanks.",
    },
}


def template_for(classification: Classification) -> str:
    if classification.request_type == RequestType.TENANT:
        return "tenant-onboarding"
    if classification.request_type in (RequestType.CONTRACTOR, RequestType.SAFETY):
        return "maintenance"
    if classification.request_type == RequestType.PAYMENT:
        return "payment-review"
    if classification.request_type == RequestType.LEGAL:
        return "legal-review"
    return "clarification"


class DraftGenerator:
    def propose(self, message: EmailMessage, classification: Classification) -> DraftProposal:
        template_id = template_for(classification)
        language = classification.language
        template = TEMPLATES[template_id][language]
        name_parts = (message.sender.name or "").split()
        name = name_parts[0] if name_parts else ""
        values = {
            "name": name,
            "unit": classification.extracted.get("unit") or "[unité/unit]",
            "missing": "[documents/renseignements manquants]",
            "subject": re.sub(r"^(re|fw|fwd)\s*:\s*", "", message.subject, flags=re.I).strip(),
        }
        body = template.format(**values)
        assumptions: List[str] = []
        if values["unit"].startswith("["):
            assumptions.append("Unit was not found in the message preview.")
        note = "Review required before sending. Source rule: {} ({:.0%} confidence).".format(
            classification.rule_id, classification.confidence
        )
        if assumptions:
            note += " Missing facts: " + " ".join(assumptions)
        return DraftProposal(
            message_id=message.id,
            template_id=template_id,
            language=language,
            body=body,
            reviewer_note=note,
            assumptions=assumptions,
        )


class TemplateLearning:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def record_edit(self, template_id: str, original: str, edited: str) -> None:
        diff = "\n".join(difflib.unified_diff(original.splitlines(), edited.splitlines(), lineterm=""))
        signature = sensitive_fingerprint(diff)
        summary = "Edited {} line(s)".format(sum(1 for line in diff.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))))
        prohibited = contains_prohibited_template_fact(edited)
        self.state.add_template_edit(template_id, signature, summary, prohibited)

    def recommendations(self) -> List[Dict[str, object]]:
        return self.state.template_recommendations(minimum=3)

