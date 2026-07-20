from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from .database import StateStore, now_iso
from .privacy import redact


@dataclass
class EvidenceItem:
    provider: str
    source_type: str
    source_id: str
    title: str
    excerpt: str
    occurred_at: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class EvidenceBundle:
    query_id: str
    company_id: str
    case_key: str
    query: str
    items: List[EvidenceItem]
    warnings: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_id": self.query_id, "company_id": self.company_id,
            "case_key": self.case_key, "query": self.query,
            "items": [item.__dict__ for item in self.items], "warnings": self.warnings,
        }


class LociClient:
    """Minimal loopback client. Loci is optional and never receives cross-company queries."""

    def __init__(self, endpoint: str, token: str, timeout: float = 8.0) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.timeout = timeout
        if not self.endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Loci endpoint must be loopback")

    def ask(self, question: str) -> Dict[str, Any]:
        request = urllib.request.Request(
            self.endpoint + "/ask",
            data=json.dumps({"question": question}).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("Loci query failed: {}".format(exc)) from exc
        if not payload.get("ok") or not isinstance(payload.get("answer"), str):
            raise RuntimeError("Loci returned an invalid answer")
        return payload


class CompanyEvidenceService:
    """Build a small, auditable evidence bundle from company-local state and optional Loci."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id

    def _settings(self) -> Dict[str, Any]:
        rows = self.state.rows("SELECT settings_json FROM companies WHERE company_id=?", (self.company_id,))
        if not rows:
            raise ValueError("Unknown company: {}".format(self.company_id))
        try:
            return json.loads(rows[0]["settings_json"] or "{}")
        except json.JSONDecodeError:
            return {}

    def configure_loci(
        self, enabled: bool, scope: str, endpoint: str = "http://127.0.0.1:17641",
        token_env: str = "LOCI_API_TOKEN",
    ) -> Dict[str, Any]:
        if enabled and not scope.strip():
            raise ValueError("A company-specific Loci scope is required")
        if not endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Loci endpoint must be loopback")
        settings = self._settings()
        before = dict(settings)
        settings.update({
            "loci_enabled": bool(enabled), "loci_scope": scope.strip(),
            "loci_endpoint": endpoint.rstrip("/"), "loci_token_env": token_env.strip() or "LOCI_API_TOKEN",
        })
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE companies SET settings_json=?,updated_at=? WHERE company_id=?",
                (json.dumps(settings, sort_keys=True), now_iso(), self.company_id),
            )
        self.state.record_audit(
            "evidence.loci.configure", "company", self.company_id, before, settings,
            actor="operator", company_id=self.company_id,
        )
        return settings

    def _local_items(self, query: str, case_key: str, limit: int) -> List[EvidenceItem]:
        terms = [term.lower() for term in query.split() if len(term) >= 3][:6]
        clauses: List[str] = []
        parameters: List[Any] = []
        if case_key:
            clauses.append("m.task_key=?")
            parameters.append(case_key)
        if terms:
            term_clauses = []
            for term in terms:
                term_clauses.append("(LOWER(m.subject) LIKE ? OR LOWER(m.body_preview) LIKE ? OR LOWER(m.sender) LIKE ?)")
                parameters.extend(["%{}%".format(term)] * 3)
            clauses.append("(" + " OR ".join(term_clauses) + ")")
        where = " AND ".join(clauses) if clauses else "1=1"
        parameters.append(max(1, min(limit, 20)))
        rows = self.state.rows(
            """SELECT m.id,m.subject,m.body_preview,m.sender,m.received_at,m.source_folder,
            m.topic,m.task_key FROM messages m WHERE {} ORDER BY
            CASE WHEN m.source_folder='sentitems' THEN 0 ELSE 1 END,m.received_at DESC LIMIT ?""".format(where),
            parameters,
        )
        items = [EvidenceItem(
            provider="mailops", source_type="outlook_message", source_id=row["id"],
            title=redact(row["subject"]), excerpt=redact(row["body_preview"][:800]),
            occurred_at=row["received_at"], metadata={
                "sender": row["sender"], "direction": "outbound" if row["source_folder"] == "sentitems" else "inbound",
                "topic": row["topic"], "case_key": row["task_key"],
            },
        ) for row in rows]
        if case_key:
            for row in self.state.rows(
                "SELECT case_key,title,status,answered_summary,waiting_for,resolution_evidence,updated_at FROM cases WHERE case_key=?",
                (case_key,),
            ):
                items.insert(0, EvidenceItem(
                    provider="mailops", source_type="case", source_id=row["case_key"], title=row["title"],
                    excerpt=redact("Status: {}. Answered: {}. Waiting for: {}. Resolution: {}".format(
                        row["status"], row["answered_summary"], row["waiting_for"], row["resolution_evidence"]
                    )), occurred_at=row["updated_at"],
                ))
        return items[:limit]

    def retrieve(self, query: str, case_key: str = "", limit: int = 8, include_loci: bool = True) -> EvidenceBundle:
        clean_query = redact(query.strip())
        if not clean_query:
            raise ValueError("Evidence query cannot be empty")
        query_id = "evidence-{}".format(uuid.uuid4().hex)
        items = self._local_items(clean_query, case_key, max(1, min(limit, 20)))
        warnings: List[str] = []
        settings = self._settings()
        if include_loci and settings.get("loci_enabled") is True:
            scope = str(settings.get("loci_scope") or "").strip()
            endpoint = str(settings.get("loci_endpoint") or "http://127.0.0.1:17641")
            token_env = str(settings.get("loci_token_env") or "LOCI_API_TOKEN")
            token = os.environ.get(token_env, "")
            if not scope:
                warnings.append("Loci is enabled but no company-specific scope is configured; query skipped.")
            elif not token:
                warnings.append("Loci token is unavailable; local MailOps evidence was used.")
            else:
                prompt = (
                    "Company scope: {}. Answer only from references belonging to that scope. "
                    "If evidence is absent or belongs to another company, say unknown. "
                    "Question: {}"
                ).format(scope, clean_query)
                try:
                    answer = LociClient(endpoint, token).ask(prompt)["answer"]
                    digest = hashlib.sha256(answer.encode("utf-8")).hexdigest()
                    items.append(EvidenceItem(
                        provider="loci", source_type="vault_answer", source_id=digest,
                        title="Loci company-memory answer", excerpt=redact(answer[:2000]),
                        metadata={"scope": scope, "answer_hash": digest},
                    ))
                    warnings.append("Loci /ask does not expose source-level citations; verify material facts against linked records.")
                except RuntimeError as exc:
                    warnings.append(str(exc))
        payload = [item.__dict__ for item in items]
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO evidence_queries(
                query_id,company_id,case_key,query_text,provider,evidence_json,warnings_json,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    query_id, self.company_id, case_key, clean_query,
                    "mailops+loci" if any(item.provider == "loci" for item in items) else "mailops",
                    json.dumps(payload, sort_keys=True, default=str), json.dumps(warnings), now_iso(),
                ),
            )
        self.state.record_audit("evidence.retrieve", "evidence_query", query_id, {}, {
            "company_id": self.company_id, "case_key": case_key, "items": len(items),
            "providers": sorted({item.provider for item in items}), "warnings": warnings,
        }, actor="company-memory", company_id=self.company_id)
        return EvidenceBundle(query_id, self.company_id, case_key, clean_query, items, warnings)
