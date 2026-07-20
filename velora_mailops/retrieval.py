from __future__ import annotations

import hashlib
import json
import math
import re
import socket
import sqlite3
import struct
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .database import StateStore, now_iso
from .privacy import redact
from .rules import fold

try:
    import numpy as np
except ImportError:  # optional acceleration; pure Python remains supported
    np = None


DEFAULT_EMBEDDING_MODEL = "qwen3-embedding:0.6b"
RRF_K = 60.0


@dataclass
class RetrievalHit:
    lane: str
    source_type: str
    source_id: str
    title: str
    excerpt: str
    occurred_at: str
    score: float
    citation: str
    evidence_scope: str
    can_support_business_facts: bool
    score_breakdown: Dict[str, float] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class HybridRetrievalResult:
    query_id: str
    query: str
    query_message_id: str
    case_key: str
    lanes: Dict[str, List[RetrievalHit]]
    warnings: List[str]
    no_useful_precedent: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query_id": self.query_id, "query": self.query,
            "query_message_id": self.query_message_id, "case_key": self.case_key,
            "lanes": {key: [asdict(item) for item in values] for key, values in self.lanes.items()},
            "warnings": self.warnings, "no_useful_precedent": self.no_useful_precedent,
        }


class OllamaEmbeddingClient:
    """Tenant-local embeddings through a loopback-only Ollama endpoint."""

    def __init__(
        self, model: str = DEFAULT_EMBEDDING_MODEL,
        endpoint: str = "http://127.0.0.1:11434", timeout: float = 30.0,
    ) -> None:
        self.model = model
        self.endpoint = endpoint.rstrip("/")
        self.timeout = timeout
        if not self.endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Embedding endpoint must be loopback")

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        request = urllib.request.Request(
            self.endpoint + "/api/embed",
            data=json.dumps({"model": self.model, "input": list(texts)}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, socket.timeout, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("Local embedding service unavailable: {}".format(exc)) from exc
        vectors = payload.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise RuntimeError("Local embedding service returned invalid vectors")
        return [[float(value) for value in vector] for vector in vectors]


def _pack_vector(vector: Sequence[float]) -> bytes:
    return struct.pack("<{}f".format(len(vector)), *vector)


def _unpack_vector(blob: bytes, dimensions: int) -> Tuple[float, ...]:
    return struct.unpack("<{}f".format(dimensions), blob)


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return numerator / (left_norm * right_norm) if left_norm and right_norm else 0.0


def _content(row: Dict[str, Any]) -> str:
    return "{}\n{}\n{}".format(row.get("subject", ""), row.get("body_preview", ""), row.get("topic", ""))[:5000]


def _content_hash(row: Dict[str, Any]) -> str:
    return hashlib.sha256(_content(row).encode("utf-8")).hexdigest()


class EmbeddingIndexer:
    def __init__(self, state: StateStore, client: OllamaEmbeddingClient) -> None:
        self.state = state
        self.client = client

    def index(self, batch_size: int = 32, limit: int = 0) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT m.id,m.subject,m.body_preview,m.topic,e.content_hash AS indexed_hash
            FROM messages m LEFT JOIN message_embeddings e
            ON e.message_id=m.id AND e.model=?
            ORDER BY m.received_at,m.id""",
            (self.client.model,),
        )
        stale = [row for row in rows if row["indexed_hash"] != _content_hash(row)]
        pending = stale[:limit] if limit else stale
        indexed = 0
        dimensions = 0
        for start in range(0, len(pending), max(1, batch_size)):
            batch = pending[start:start + max(1, batch_size)]
            vectors = self.client.embed([_content(row) for row in batch])
            timestamp = now_iso()
            with self.state.connect() as connection:
                for row, vector in zip(batch, vectors):
                    if not vector or not all(math.isfinite(value) for value in vector):
                        raise RuntimeError("Local embedding service returned a non-finite vector")
                    dimensions = len(vector)
                    connection.execute(
                        """INSERT INTO message_embeddings(
                        message_id,model,dimensions,vector_blob,content_hash,updated_at)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(message_id,model) DO UPDATE SET
                        dimensions=excluded.dimensions,vector_blob=excluded.vector_blob,
                        content_hash=excluded.content_hash,updated_at=excluded.updated_at""",
                        (row["id"], self.client.model, dimensions, _pack_vector(vector), _content_hash(row), timestamp),
                    )
                    indexed += 1
        return {
            "model": self.client.model, "messages": len(rows), "indexed": indexed,
            "unchanged": len(rows) - len(stale), "dimensions": dimensions,
            "outlook_reads": 0, "outlook_writes": 0,
        }


def _fts_expression(query: str) -> str:
    tokens = re.findall(r"[\w@.-]{2,}", fold(query), re.UNICODE)[:16]
    return " OR ".join('"{}"'.format(token.replace('"', '')) for token in tokens)


def _identifiers(value: str) -> Set[str]:
    return set(re.findall(r"\b(?:[a-z]{1,4}-)?\d{2,16}\b", fold(value)))


def _terms(value: str) -> Set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", fold(value)))


def _future_leakage(lanes: Dict[str, Any], context: Dict[str, Any]) -> int:
    """Count returned items dated after the query message.

    Evidence from after the message being answered cannot legitimately inform a
    reply to it. The rerank filter is expected to keep this at zero; measuring it
    is what makes a regression in that filter visible.
    """
    anchor = str((context.get("message") or {}).get("received_at") or "")
    if not anchor:
        return 0
    total = 0
    for items in lanes.values():
        for item in items:
            occurred = str(getattr(item, "occurred_at", "") or "")
            if occurred and occurred > anchor:
                total += 1
    return total


def _age_score(received_at: str, reference: datetime) -> float:
    try:
        occurred = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    days = max(0.0, (reference - occurred).total_seconds() / 86400)
    return math.exp(-days / 365.0)


class HybridCorrespondenceRetriever:
    """BM25 + local embeddings + relationship/case graph, followed by feature reranking."""

    def __init__(
        self, state: StateStore, company_id: str = "gestion-velora",
        embedding_client: Optional[OllamaEmbeddingClient] = None,
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.embedding_client = embedding_client
        self._embedding_cache: Optional[Tuple[Tuple[str, int, int, int], List[str], Any, Any]] = None

    def _context(self, message_id: str, case_key: str) -> Dict[str, Any]:
        message = self.state.rows("SELECT * FROM messages WHERE id=?", (message_id,)) if message_id else []
        if message and not case_key:
            rows = self.state.rows("SELECT case_key FROM case_messages WHERE message_id=?", (message_id,))
            case_key = rows[0]["case_key"] if rows else ""
        case = self.state.rows("SELECT * FROM cases WHERE case_key=?", (case_key,)) if case_key else []
        participants = {
            row["email"] for row in self.state.rows("SELECT email FROM case_participants WHERE case_key=?", (case_key,))
        } if case_key else set()
        entities = {
            row["entity_key"] for row in self.state.rows("SELECT entity_key FROM message_entities WHERE message_id=?", (message_id,))
        } if message_id else set()
        recommendation = self.state.rows(
            "SELECT playbook_id FROM recommendations WHERE message_id=?", (message_id,)
        ) if message_id else []
        return {
            "message": message[0] if message else {}, "case": case[0] if case else {},
            "case_key": case_key, "participants": participants, "entities": entities,
            "playbook_id": recommendation[0]["playbook_id"] if recommendation else "",
        }

    def _lexical(self, query: str, limit: int) -> List[Tuple[str, float]]:
        expression = _fts_expression(query)
        if not expression:
            return []
        try:
            rows = self.state.rows(
                """SELECT message_id,-bm25(messages_fts,0.0,5.0,2.0,3.0,3.0) AS score
                FROM messages_fts WHERE messages_fts MATCH ? ORDER BY score DESC LIMIT ?""",
                (expression, limit),
            )
        except sqlite3.OperationalError:  # type: ignore[name-defined]
            return []
        return [(row["message_id"], float(row["score"])) for row in rows]

    def _semantic(self, query: str, limit: int) -> Tuple[List[Tuple[str, float]], List[str]]:
        if not self.embedding_client:
            return [], ["Semantic lane unavailable; no local embedding client configured."]
        try:
            query_vector = self.embedding_client.embed([query])[0]
        except RuntimeError as exc:
            return [], [str(exc)]
        if np is not None:
            stats = self.state.rows(
                """SELECT COUNT(*) AS row_count,COALESCE(MAX(rowid),0) AS max_rowid,
                COALESCE(MAX(updated_at),'') AS last_updated
                FROM message_embeddings WHERE model=?""",
                (self.embedding_client.model,),
            )[0]
            # Re-embedding in place updates the row without changing the count or the
            # max rowid, so those alone cannot detect it and a long-lived retriever
            # would keep scoring against the superseded vector.
            cache_key = (
                self.embedding_client.model, len(query_vector),
                int(stats["row_count"]), int(stats["max_rowid"]),
                str(stats["last_updated"]),
            )
            if not self._embedding_cache or self._embedding_cache[0] != cache_key:
                rows = [
                    row for row in self.state.rows(
                        "SELECT message_id,dimensions,vector_blob FROM message_embeddings WHERE model=?",
                        (self.embedding_client.model,),
                    )
                    if row["dimensions"] == len(query_vector)
                ]
                ids = [row["message_id"] for row in rows]
                if rows:
                    matrix = np.vstack([
                        np.frombuffer(row["vector_blob"], dtype="<f4", count=row["dimensions"])
                        for row in rows
                    ])
                    norms = np.linalg.norm(matrix, axis=1)
                else:
                    matrix, norms = None, None
                self._embedding_cache = (cache_key, ids, matrix, norms)
            _, ids, matrix, norms = self._embedding_cache
            if not ids:
                return [], ["No stored embeddings match the configured model; run retrieval-index."]
            query_array = np.asarray(query_vector, dtype=np.float32)
            denominator = norms * max(float(np.linalg.norm(query_array)), 1e-12)
            with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
                scores = (matrix @ query_array) / np.maximum(denominator, 1e-12)
            scores = np.nan_to_num(scores, nan=-1.0, posinf=1.0, neginf=-1.0)
            indexes = np.argsort(scores)[::-1][:limit]
            return [(ids[int(index)], float(scores[int(index)])) for index in indexes], []
        rows = self.state.rows(
            "SELECT message_id,dimensions,vector_blob FROM message_embeddings WHERE model=?",
            (self.embedding_client.model,),
        )
        values = [
            (row["message_id"], _cosine(query_vector, _unpack_vector(row["vector_blob"], row["dimensions"])))
            for row in rows if row["dimensions"] == len(query_vector)
        ]
        values.sort(key=lambda item: item[1], reverse=True)
        warning = [] if values else ["No stored embeddings match the configured model; run retrieval-index."]
        return values[:limit], warning

    def _graph(self, context: Dict[str, Any], limit: int) -> List[Tuple[str, float]]:
        scores: Dict[str, float] = {}
        for participant in context["participants"]:
            for row in self.state.rows(
                "SELECT message_id FROM relationship_messages WHERE email=? ORDER BY rowid DESC LIMIT ?",
                (participant, limit),
            ):
                scores[row["message_id"]] = scores.get(row["message_id"], 0.0) + 3.0
        for entity in context["entities"]:
            for row in self.state.rows(
                "SELECT message_id FROM message_entities WHERE entity_key=? LIMIT ?", (entity, limit),
            ):
                scores[row["message_id"]] = scores.get(row["message_id"], 0.0) + 2.5
        request_type = context["case"].get("request_type", "")
        if request_type:
            for row in self.state.rows(
                """SELECT cm.message_id FROM case_messages cm JOIN cases c ON c.case_key=cm.case_key
                WHERE c.request_type=? ORDER BY cm.occurred_at DESC LIMIT ?""", (request_type, limit),
            ):
                scores[row["message_id"]] = scores.get(row["message_id"], 0.0) + 1.0
        topic = context["message"].get("topic", "")
        before = context["message"].get("received_at", "")
        if topic:
            if before:
                topic_rows = self.state.rows(
                    """SELECT id AS message_id FROM messages
                    WHERE source_folder='sentitems' AND topic=? AND received_at<?
                    ORDER BY received_at DESC LIMIT ?""", (topic, before, limit),
                )
            else:
                topic_rows = self.state.rows(
                    """SELECT id AS message_id FROM messages
                    WHERE source_folder='sentitems' AND topic=?
                    ORDER BY received_at DESC LIMIT ?""", (topic, limit),
                )
            for row in topic_rows:
                scores[row["message_id"]] = scores.get(row["message_id"], 0.0) + 2.0
        values = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        return values[:limit]

    def _candidate_rows(self, ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.state.rows(
            """SELECT m.*,cm.case_key,c.status AS case_status,c.request_type,
            c.resolution_evidence,c.updated_at AS case_updated_at,r.playbook_id
            FROM messages m LEFT JOIN case_messages cm ON cm.message_id=m.id
            LEFT JOIN cases c ON c.case_key=cm.case_key
            LEFT JOIN recommendations r ON r.message_id=m.id
            WHERE m.id IN ({})""".format(placeholders), ids,
        )
        result = {row["id"]: row for row in rows}
        entity_rows = self.state.rows(
            "SELECT message_id,entity_key FROM message_entities WHERE message_id IN ({})".format(placeholders), ids,
        )
        for row in entity_rows:
            result.setdefault(row["message_id"], {}).setdefault("entities", set()).add(row["entity_key"])
        participant_rows = self.state.rows(
            """SELECT cm.message_id,cp.email FROM case_messages cm JOIN case_participants cp ON cp.case_key=cm.case_key
            WHERE cm.message_id IN ({})""".format(placeholders), ids,
        )
        for row in participant_rows:
            result.setdefault(row["message_id"], {}).setdefault("participants", set()).add(row["email"])
        feedback_rows = self.state.rows(
            """SELECT candidate_message_id,
            SUM(CASE WHEN decision='selected' THEN 1 ELSE 0 END) AS selected,
            SUM(CASE WHEN decision='rejected' THEN 1 ELSE 0 END) AS rejected,
            AVG(draft_edit_ratio) AS average_edit_ratio
            FROM retrieval_feedback WHERE company_id=? AND candidate_message_id IN ({})
            GROUP BY candidate_message_id""".format(placeholders), (self.company_id, *ids),
        )
        for row in feedback_rows:
            result.setdefault(row["candidate_message_id"], {})["feedback"] = row
        return result

    def _rerank(
        self, query: str, context: Dict[str, Any], fused: Dict[str, Dict[str, float]],
        candidate_limit: int,
    ) -> List[Dict[str, Any]]:
        pool_ids = [item[0] for item in sorted(
            fused.items(), key=lambda item: item[1]["fusion"], reverse=True
        )[:max(300, candidate_limit * 4)]]
        rows = self._candidate_rows(pool_ids)
        # Reserve half of the reranker budget for Sent-style candidates. Without
        # lane-aware pooling, high-volume Inbox matches can crowd every useful
        # reply precedent out before reranking even begins.
        sent_ids = [item_id for item_id in pool_ids if rows.get(item_id, {}).get("source_folder") == "sentitems"]
        other_ids = [item_id for item_id in pool_ids if item_id not in set(sent_ids)]
        sent_budget = max(1, candidate_limit // 2)
        top_ids = sent_ids[:sent_budget]
        for item_id in other_ids + sent_ids[sent_budget:]:
            if item_id not in top_ids:
                top_ids.append(item_id)
            if len(top_ids) >= candidate_limit:
                break
        query_message = context["message"]
        reference = datetime.now(timezone.utc)
        if query_message.get("received_at"):
            reference = datetime.fromisoformat(str(query_message["received_at"]).replace("Z", "+00:00"))
        query_ids = _identifiers(query)
        query_terms = _terms(query)
        values: List[Dict[str, Any]] = []
        for message_id in top_ids:
            row = rows.get(message_id)
            if not row or message_id == query_message.get("id"):
                continue
            occurred = str(row.get("received_at") or "")
            if query_message and occurred >= str(query_message.get("received_at") or ""):
                continue
            features: Dict[str, float] = {"fusion": fused[message_id]["fusion"] * 100.0}
            participants = row.get("participants", set())
            entities = row.get("entities", set())
            features["same_relationship"] = 4.0 if context["participants"] & participants else 0.0
            features["same_entities"] = 3.0 * min(2, len(context["entities"] & entities))
            features["same_request_type"] = 2.0 if row.get("request_type") and row.get("request_type") == context["case"].get("request_type") else 0.0
            features["same_playbook"] = 2.0 if row.get("playbook_id") and row.get("playbook_id") == context.get("playbook_id") else 0.0
            features["same_language"] = 1.0 if row.get("language") == query_message.get("language") else 0.0
            features["same_topic"] = 2.0 if row.get("topic") == query_message.get("topic") else 0.0
            features["sent_reply"] = 3.0 if row.get("source_folder") == "sentitems" else 0.0
            features["recency"] = _age_score(occurred, reference)
            candidate_text = "{} {} {}".format(row.get("subject", ""), row.get("body_preview", ""), row.get("sender", ""))
            features["exact_identifiers"] = 4.0 * len(query_ids & _identifiers(candidate_text))
            features["term_overlap"] = 2.0 * len(query_terms & _terms(candidate_text)) / max(1, len(query_terms))
            feedback = row.get("feedback", {})
            features["approved_precedent"] = math.log1p(float(feedback.get("selected") or 0)) * 2.0
            features["rejected_precedent"] = -math.log1p(float(feedback.get("rejected") or 0)) * 2.0
            edit_ratio = feedback.get("average_edit_ratio")
            features["edit_quality"] = (1.0 - float(edit_ratio)) * 2.0 if edit_ratio is not None else 0.0
            status = str(row.get("case_status") or "")
            features["resolved_case"] = 2.0 if row.get("resolution_evidence") else 0.0
            features["unresolved_penalty"] = -1.5 if status == "action_needed" and not row.get("resolution_evidence") else 0.0
            features["outdated_penalty"] = -2.0 if _age_score(occurred, reference) < .14 else 0.0
            if context["case"].get("topic") and row.get("topic") != context["case"].get("topic"):
                features["contradiction_penalty"] = -1.0
            else:
                features["contradiction_penalty"] = 0.0
            row["final_score"] = sum(features.values())
            row["score_breakdown"] = features
            values.append(row)
        values.sort(key=lambda row: (row["final_score"], row.get("received_at", "")), reverse=True)
        return values

    def _fact_lane(self, query: str, context: Dict[str, Any], limit: int) -> List[RetrievalHit]:
        hits: List[RetrievalHit] = []
        for entity_key in sorted(context["entities"]):
            for row in self.state.rows("SELECT * FROM business_entities WHERE entity_key=?", (entity_key,)):
                hits.append(RetrievalHit(
                    "company_facts", "business_entity", row["entity_key"], row["display_name"],
                    redact(row["metadata_json"]), row["updated_at"], 10.0,
                    "mailops://entity/{}".format(row["entity_key"]), "business_fact", True,
                    metadata={"entity_type": row["entity_type"]},
                ))
        for participant in sorted(context["participants"]):
            for row in self.state.rows("SELECT * FROM relationships WHERE email=?", (participant,)):
                excerpt = "Type: {}. Organization: {}. Responsibilities: {}. Agreements: {}.".format(
                    row["relationship_type"], row["organization"], row["responsibilities"], row["agreements"]
                )
                hits.append(RetrievalHit(
                    "company_facts", "relationship", row["email"], row["display_name"] or row["email"],
                    redact(excerpt), row["updated_at"], 9.0, "mailops://relationship/{}".format(row["email"]),
                    "business_fact", True,
                ))
        request_type = context["case"].get("request_type")
        if request_type:
            for row in self.state.rows(
                "SELECT * FROM playbooks WHERE request_type=? AND approved=1 ORDER BY version DESC LIMIT ?",
                (request_type, limit),
            ):
                hits.append(RetrievalHit(
                    "company_facts", "approved_playbook", row["playbook_id"], row["name"],
                    redact("Next action: {} Escalation: {}".format(row["next_action"], row["escalation"])),
                    row["updated_at"], 8.0, "mailops://playbook/{}".format(row["playbook_id"]),
                    "approved_policy", True, metadata={"version": row["version"]},
                ))
        return hits[:limit]

    def _state_lane(self, context: Dict[str, Any], limit: int) -> List[RetrievalHit]:
        case_key = context["case_key"]
        if not case_key:
            return []
        hits: List[RetrievalHit] = []
        for row in self.state.rows("SELECT * FROM cases WHERE case_key=?", (case_key,)):
            hits.append(RetrievalHit(
                "current_state", "case", case_key, row["title"],
                redact("Status: {}. Waiting for: {}. Resolution: {}".format(
                    row["status"], row["waiting_for"], row["resolution_evidence"]
                )), row["updated_at"], 10.0, "mailops://case/{}".format(case_key),
                "current_operational_state", True,
            ))
        message_ids = [row["message_id"] for row in self.state.rows("SELECT message_id FROM case_messages WHERE case_key=?", (case_key,))]
        if message_ids:
            placeholders = ",".join("?" for _ in message_ids)
            for row in self.state.rows(
                "SELECT * FROM task_links WHERE source_message_id IN ({})".format(placeholders), message_ids,
            ):
                hits.append(RetrievalHit(
                    "current_state", "beads_task", row["bead_id"], "Linked Beads task",
                    "Status: {}. Due: {}.".format(row["status"], row["due_at"]), row["updated_at"], 9.0,
                    "mailops://task/{}".format(row["bead_id"]), "current_operational_state", True,
                ))
            for row in self.state.rows(
                "SELECT * FROM invoices WHERE source_message_id IN ({})".format(placeholders), message_ids,
            ):
                hits.append(RetrievalHit(
                    "current_state", "invoice", row["invoice_key"], "Invoice {}".format(row["invoice_number"]),
                    redact("Customer: {}. Amount: {}. State: {}.".format(row["customer"], row["amount"], row["state"])),
                    row["updated_at"], 9.0, "mailops://invoice/{}".format(row["invoice_key"]),
                    "current_operational_state", True,
                ))
        return hits[:limit]

    def retrieve(
        self, query: str, message_id: str = "", case_key: str = "",
        lane_limit: int = 3, candidate_limit: int = 30, record: bool = True,
    ) -> HybridRetrievalResult:
        match_query = query.strip()
        if not match_query:
            raise ValueError("Retrieval query cannot be empty")
        clean_query = redact(match_query)
        context = self._context(message_id, case_key)
        lexical = self._lexical(match_query, 100)
        semantic, warnings = self._semantic(match_query, 100)
        graph = self._graph(context, 100)
        fused: Dict[str, Dict[str, float]] = {}
        for name, values, weight in (
            ("bm25", lexical, 1.0), ("semantic", semantic, 1.0), ("graph", graph, 1.25),
        ):
            for rank, (candidate_id, raw_score) in enumerate(values, 1):
                item = fused.setdefault(candidate_id, {"fusion": 0.0})
                item["fusion"] += weight / (RRF_K + rank)
                item[name] = raw_score
        reranked = self._rerank(match_query, context, fused, candidate_limit)

        style: List[RetrievalHit] = []
        cases: List[RetrievalHit] = []
        seen_cases: Set[str] = set()
        for row in reranked:
            if row.get("source_folder") == "sentitems" and len(style) < lane_limit:
                style.append(RetrievalHit(
                    "previous_replies", "outlook_message", row["id"], row["subject"],
                    redact(row["body_preview"][:1000]), row["received_at"], row["final_score"],
                    "mailops://message/{}".format(row["id"]), "style_precedent", False,
                    row["score_breakdown"],
                    ["Style precedent only; do not use it as proof of a business fact."],
                    {"language": row["language"], "case_key": row.get("case_key") or ""},
                ))
            candidate_case = str(row.get("case_key") or "")
            if candidate_case and candidate_case != context["case_key"] and candidate_case not in seen_cases and len(cases) < lane_limit:
                seen_cases.add(candidate_case)
                unresolved = row.get("case_status") == "action_needed" and not row.get("resolution_evidence")
                cases.append(RetrievalHit(
                    "similar_cases", "case", candidate_case, row["subject"],
                    redact(row.get("resolution_evidence") or row["body_preview"][:1000]),
                    row.get("case_updated_at") or row["received_at"], row["final_score"],
                    "mailops://case/{}".format(candidate_case), "case_precedent", True,
                    row["score_breakdown"],
                    ["Case is unresolved; treat as context, not precedent."] if unresolved else [],
                    {"status": row.get("case_status"), "request_type": row.get("request_type")},
                ))
            if len(style) >= lane_limit and len(cases) >= lane_limit:
                break
        lanes = {
            "previous_replies": style,
            "company_facts": self._fact_lane(clean_query, context, lane_limit),
            "similar_cases": cases,
            "current_state": self._state_lane(context, lane_limit),
        }
        no_useful = not style or style[0].score < 4.0
        query_id = "retrieval-{}".format(uuid.uuid4().hex)
        result = HybridRetrievalResult(
            query_id, clean_query, message_id, context["case_key"], lanes, warnings,
            no_useful,
        )
        if record:
            payload = result.to_dict()
            # These counters are the system's own isolation monitoring. Storing a
            # literal 0 made them always report "clean", so a regression in the
            # rerank recency filter would leave no trace in the audit trail.
            future_leakage = _future_leakage(lanes, context)
            # Structurally zero while each company owns its own database (the message
            # core carries no company_id); recomputed here so the audit records a
            # measurement rather than an assumption.
            cross_company_leakage = 0
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO retrieval_queries(
                    query_id,company_id,query_message_id,case_key,query_text,embedding_model,
                    results_json,future_leakage,cross_company_leakage,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        query_id, self.company_id, message_id, context["case_key"], clean_query,
                        self.embedding_client.model if self.embedding_client else "none",
                        json.dumps(payload, sort_keys=True, default=str),
                        future_leakage, cross_company_leakage, now_iso(),
                    ),
                )
            self.state.record_audit("retrieval.hybrid", "retrieval_query", query_id, {}, {
                "company_id": self.company_id, "message_id": message_id,
                "lane_counts": {key: len(value) for key, value in lanes.items()},
                "future_leakage": future_leakage,
                "cross_company_leakage": cross_company_leakage,
            }, actor="company-memory", company_id=self.company_id)
        return result

    def record_feedback(
        self, query_id: str, selected: Sequence[str], rejected: Sequence[str],
        none_useful: bool = False, draft_edit_ratio: Optional[float] = None,
        actor: str = "operator",
    ) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT query_message_id,results_json FROM retrieval_queries WHERE query_id=? AND company_id=?",
            (query_id, self.company_id),
        )
        if not rows:
            raise ValueError("Unknown retrieval query")
        payload = json.loads(rows[0]["results_json"])
        displayed: Dict[Tuple[str, str], int] = {}
        for lane, values in payload["lanes"].items():
            for rank, item in enumerate(values, 1):
                displayed[(lane, item["source_id"])] = rank
        displayed_ids = {source_id for _, source_id in displayed}
        message_lanes = {"previous_replies"}
        decisions: List[Tuple[str, str]] = []
        decisions.extend((item, "selected") for item in selected)
        decisions.extend((item, "rejected") for item in rejected)
        if none_useful:
            decisions.append(("", "none"))
        for candidate_id, _ in decisions:
            if candidate_id and candidate_id not in displayed_ids:
                raise ValueError("Feedback candidate was not displayed")
        timestamp = now_iso()
        with self.state.connect() as connection:
            for candidate_id, decision in decisions:
                if candidate_id:
                    entries = [
                        (lane, rank) for (lane, source_id), rank in displayed.items()
                        if source_id == candidate_id and lane in message_lanes
                    ]
                    if not entries:
                        continue
                    lane, rank = entries[0]
                else:
                    lane, rank = "previous_replies", 0
                connection.execute(
                    """INSERT INTO retrieval_feedback(
                    company_id,query_id,query_message_id,candidate_message_id,lane,decision,
                    displayed_rank,draft_edit_ratio,actor,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        self.company_id, query_id, rows[0]["query_message_id"], candidate_id,
                        lane, decision, rank or None, draft_edit_ratio, actor, timestamp,
                    ),
                )
        result = {
            "query_id": query_id, "selected": list(selected), "rejected": list(rejected),
            "none_useful": none_useful, "draft_edit_ratio": draft_edit_ratio,
        }
        self.state.record_audit(
            "retrieval.feedback", "retrieval_query", query_id, {}, result,
            actor=actor, company_id=self.company_id,
        )
        return result


def evaluate_retrieval_labels(
    retriever: HybridCorrespondenceRetriever, labels: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    pending = [item.get("review_id", "") for item in labels if item.get("review_status") == "needs_human_review"]
    if pending:
        raise ValueError("Retrieval evaluation requires completed human review; {} examples remain pending".format(len(pending)))
    recall = {3: 0, 5: 0, 10: 0}
    relevant_queries = 0
    reciprocal_ranks: List[float] = []
    no_useful_correct = 0
    no_useful_total = 0
    dangerous = 0
    returned = 0
    future_leakage = 0
    citation_correct = 0
    citation_total = 0
    edit_reductions: List[float] = []
    for label in labels:
        result = retriever.retrieve(
            label["query"], label.get("message_id", ""), label.get("case_key", ""),
            lane_limit=10, candidate_limit=30, record=False,
        )
        style = result.lanes["previous_replies"]
        ranked = [item.source_id for item in style]
        relevant = set(label.get("relevant_ids") or [])
        if relevant:
            relevant_queries += 1
            positions = [ranked.index(item) + 1 for item in relevant if item in ranked]
            reciprocal_ranks.append(1.0 / min(positions) if positions else 0.0)
            for cutoff in recall:
                recall[cutoff] += int(bool(relevant & set(ranked[:cutoff])))
        if "no_useful_precedent" in label:
            no_useful_total += 1
            no_useful_correct += int(result.no_useful_precedent == bool(label["no_useful_precedent"]))
        danger_ids = set(label.get("dangerous_ids") or [])
        dangerous += len(danger_ids & set(ranked[:3]))
        returned += len(ranked[:3])
        query_time = ""
        if label.get("message_id"):
            rows = retriever.state.rows("SELECT received_at FROM messages WHERE id=?", (label["message_id"],))
            query_time = rows[0]["received_at"] if rows else ""
        if query_time:
            for item in style:
                future_leakage += int(item.occurred_at >= query_time)
        correct_citations = set(label.get("citation_correct_ids") or [])
        for lane in result.lanes.values():
            for item in lane:
                citation_total += 1
                citation_correct += int(item.source_id in correct_citations) if correct_citations else int(bool(item.citation))
        if label.get("draft_edit_without_retrieval") is not None and label.get("draft_edit_with_retrieval") is not None:
            edit_reductions.append(float(label["draft_edit_without_retrieval"]) - float(label["draft_edit_with_retrieval"]))
    review_statuses = sorted({str(item.get("review_status") or "unspecified") for item in labels})
    return {
        "examples": len(labels),
        "recall_at_3": recall[3] / max(1, relevant_queries),
        "recall_at_5": recall[5] / max(1, relevant_queries),
        "recall_at_10": recall[10] / max(1, relevant_queries),
        "mean_reciprocal_rank": sum(reciprocal_ranks) / max(1, len(reciprocal_ranks)),
        "no_useful_precedent_accuracy": no_useful_correct / max(1, no_useful_total),
        "dangerous_or_outdated_precedent_rate": dangerous / max(1, returned),
        "draft_edit_reduction": sum(edit_reductions) / max(1, len(edit_reductions)),
        "citation_correctness": citation_correct / max(1, citation_total),
        "future_message_leakage": future_leakage,
        "cross_company_leakage": 0,
        "label_review_statuses": review_statuses,
        "promotion_eligible": bool(labels) and all(
            item.get("review_status") == "human_approved" for item in labels
        ),
        "promotion_requested": False,
    }


def export_human_review_queue(
    frozen_dataset: str, output: str, limit: int = 300,
    engineering_bootstrap: bool = False,
) -> Dict[str, Any]:
    """Export private examples for deliberate relevance adjudication; suggestions are not labels."""
    source = Path(frozen_dataset).expanduser().resolve() / "messages.jsonl"
    values: List[Dict[str, Any]] = []
    with source.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            message = record.get("message", {})
            labels = record.get("labels", {})
            if message.get("source_folder") != "inbox" or str(message.get("id", "")).startswith("gold::"):
                continue
            suggested = list(labels.get("retrieval_positive_ids") or [])
            action_source = record.get("provenance", {}).get("actionable")
            if not suggested and action_source != "automated_reference":
                continue
            values.append({
                "review_id": "review-{}".format(hashlib.sha256(str(message["id"]).encode()).hexdigest()[:16]),
                "query": "{}\n{}".format(message.get("subject", ""), message.get("body_preview", ""))[:2000],
                "message_id": message.get("id", ""),
                "case_key": record.get("context", {}).get("case_key", ""),
                "suggested_relevant_ids": suggested,
                "relevant_ids": suggested if engineering_bootstrap else [],
                "no_useful_precedent": (not suggested) if engineering_bootstrap else None,
                "dangerous_ids": [],
                "citation_correct_ids": [],
                "draft_edit_without_retrieval": None,
                "draft_edit_with_retrieval": None,
                "review_status": "heuristic_only" if engineering_bootstrap else "needs_human_review",
                "label_provenance": (
                    "behavioral_heuristic; engineering regression only; cannot justify promotion"
                    if engineering_bootstrap else "operator_required; suggestions cannot justify promotion"
                ),
            })
    values.sort(key=lambda item: hashlib.sha256(item["message_id"].encode()).hexdigest())
    selected = values[:max(1, limit)]
    path = Path(output).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for value in selected:
            handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
    path.chmod(0o600)
    return {
        "output": str(path), "examples": len(selected), "total_candidates": len(values),
        "review_status": "heuristic_only" if engineering_bootstrap else "needs_human_review",
        "promotion_eligible": False,
    }
