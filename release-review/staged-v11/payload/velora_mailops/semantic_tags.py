"""Semantic tag assistance: embedding-kNN over rule-anchored labels.

43% of the mailbox lands on the ``fallback-review`` rule at 0.62 confidence and is
effectively untagged, while the sender-anchored rules (square/upperbee/connecteam/
social) label ~1,300 messages at 0.99 — and every message already has a local
embedding. This module votes a topic for weakly-classified messages using their
nearest confidently-classified neighbours, and treats attachment facts extracted by
the document lane (an invoice number or amount) as a finance signal.

Approval posture: the assist never rewrites a tag by itself and is never
scheduled. ``tagging-evaluate`` and ``tagging-review`` are read-only; the only
write path is ``tagging-apply``, which an operator invokes explicitly with
``--by`` and which audits every change with its neighbour evidence. It only
upgrades messages the rules sent to fallback; anchored rule verdicts are never
overridden, and an applied tag is retired automatically once the body changes or
a rule starts claiming the message (see ``StateStore._effective_topic``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import math

from .database import (
    ASSIST_OVERRIDABLE_RULE_IDS,
    SEMANTIC_ASSIST_RULE_ID,
    StateStore,
    now_iso,
)
from .retrieval import _cosine, _unpack_vector


def _sender_domain(sender: str) -> str:
    return sender.split("@", 1)[1].strip().lower() if "@" in sender else ""

try:  # pragma: no cover - mirrors retrieval.py's optional dependency
    import numpy as np
except Exception:  # pragma: no cover
    np = None


#: Rules whose verdicts are trustworthy enough to serve as kNN labels.
LABEL_MIN_CONFIDENCE = 0.9
#: The assist only speaks about messages the rules could not place. Shared with
#: the store so the write path and the survival rule cannot drift apart.
ASSIST_RULE_IDS = ASSIST_OVERRIDABLE_RULE_IDS
#: A suggestion requires this much weighted agreement among neighbours.
DEFAULT_VOTE_THRESHOLD = 0.7
DEFAULT_NEIGHBOURS = 12
#: Neighbours below this similarity carry no information about the topic.
MIN_SIMILARITY = 0.55
#: Without sender-domain or attachment corroboration, a suggestion must be this
#: semantically unambiguous before it is voiced at all.
STRICT_SIMILARITY = 0.72


@dataclass
class TagSuggestion:
    message_id: str
    current_topic: str
    suggested_topic: str
    vote_share: float
    top_similarity: float
    neighbours: List[Dict[str, Any]] = field(default_factory=list)
    signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "message_id": self.message_id,
            "current_topic": self.current_topic,
            "suggested_topic": self.suggested_topic,
            "vote_share": round(self.vote_share, 4),
            "top_similarity": round(self.top_similarity, 4),
            "neighbours": self.neighbours,
            "signals": self.signals,
        }


class SemanticTagAssist:
    """kNN topic voting over the tenant's own embedded, rule-anchored mail."""

    def __init__(
        self,
        state: StateStore,
        model: str,
        neighbours: int = DEFAULT_NEIGHBOURS,
        vote_threshold: float = DEFAULT_VOTE_THRESHOLD,
    ) -> None:
        self.state = state
        self.model = model
        self.neighbours = neighbours
        self.vote_threshold = vote_threshold
        self._pool: Optional[List[Dict[str, Any]]] = None
        self._matrix = None
        self._norms = None
        self._topic_counts: Dict[str, int] = {}
        self._topic_domains: Dict[str, set] = {}
        self._dimensions = 0
        self._skipped_dimensions = 0

    # -- label pool -------------------------------------------------------

    def _load_pool(self) -> List[Dict[str, Any]]:
        if self._pool is not None:
            return self._pool
        rows = self.state.rows(
            """SELECT e.message_id, e.vector_blob, e.dimensions,
                      m.topic, m.confidence, m.rule_id, m.conversation_id, m.subject, m.sender
               FROM message_embeddings e
               JOIN messages m ON m.id = e.message_id
               WHERE e.model=? AND m.confidence >= ? AND m.rule_id != ''
                 AND m.source_folder NOT IN ('sentitems','sent items','sent')""",
            (self.model, LABEL_MIN_CONFIDENCE),
        )
        candidates = [dict(row) for row in rows if row["rule_id"] not in ASSIST_RULE_IDS]
        # One model tag can span two vector widths: re-pulling an Ollama model
        # only re-embeds messages whose *content* changed, so rows embedded by the
        # previous revision keep their old width. Mixing them crashes np.vstack
        # outright, and silently truncates the dot product in the pure-Python
        # lane. Keep the width the bulk of the corpus agrees on and drop the rest,
        # exactly as the retriever does.
        widths: Dict[int, int] = {}
        for row in candidates:
            widths[int(row["dimensions"])] = widths.get(int(row["dimensions"]), 0) + 1
        self._dimensions = max(widths.items(), key=lambda item: item[1])[0] if widths else 0
        pool = [row for row in candidates if int(row["dimensions"]) == self._dimensions]
        self._skipped_dimensions = len(candidates) - len(pool)
        self._pool = pool
        # Reports alone is ~62% of the anchors; unweighted votes drag every
        # ambiguous human conversation toward the biggest machine-mail cluster.
        counts: Dict[str, int] = {}
        domains: Dict[str, set] = {}
        for row in pool:
            counts[row["topic"]] = counts.get(row["topic"], 0) + 1
            domain = _sender_domain(str(row.get("sender") or ""))
            if domain:
                domains.setdefault(row["topic"], set()).add(domain)
        self._topic_counts = counts
        self._topic_domains = domains
        if np is not None and pool:
            # A handful of stored vectors carry NaN/inf components (interrupted
            # indexing runs); left in place they poison every dot product.
            self._matrix = np.nan_to_num(
                np.vstack([
                    np.frombuffer(row["vector_blob"], dtype="<f4", count=row["dimensions"])
                    for row in pool
                ]).astype(np.float64),
                nan=0.0, posinf=0.0, neginf=0.0,
            )
            self._norms = np.linalg.norm(self._matrix, axis=1)
        return pool

    # -- scoring ----------------------------------------------------------

    def _similarities(self, vector: Sequence[float]) -> List[Tuple[int, float]]:
        pool = self._load_pool()
        if not pool or len(vector) != self._dimensions:
            # A query embedded at a different width than the pool carries no
            # comparable geometry; abstaining beats a truncated cosine.
            return []
        if np is not None and self._matrix is not None:
            query = np.nan_to_num(
                np.asarray(vector, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0,
            )
            denominator = self._norms * max(float(np.linalg.norm(query)), 1e-12)
            # numpy's vectorized matmul raises the FPU divide/overflow flags from
            # its padding lanes even when both operands are finite — verified on
            # this corpus, where the results still agree with einsum and a pure
            # Python dot to 1e-16. Suppressing the spurious warning is not the
            # same as trusting the output, so scores are still sanitised: a
            # genuinely non-finite score becomes -1.0 and sorts below
            # MIN_SIMILARITY rather than poisoning argsort's ordering.
            with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
                scores = (self._matrix @ query) / np.maximum(denominator, 1e-12)
            scores = np.nan_to_num(scores, nan=-1.0, posinf=1.0, neginf=-1.0)
            order = np.argsort(scores)[::-1]
            return [(int(i), float(scores[i])) for i in order]
        unpacked = [
            _unpack_vector(row["vector_blob"], row["dimensions"]) for row in pool
        ]
        scores = [(_cosine(vector, candidate)) for candidate in unpacked]
        return sorted(enumerate(scores), key=lambda item: item[1], reverse=True)

    def suggest(
        self,
        message_id: str,
        exclude_conversation: str = "",
        attachment_topics: Sequence[str] = (),
    ) -> Optional[TagSuggestion]:
        target = self.state.rows(
            """SELECT e.vector_blob, e.dimensions, m.topic, m.rule_id, m.conversation_id, m.sender
               FROM message_embeddings e JOIN messages m ON m.id=e.message_id
               WHERE e.model=? AND e.message_id=?""",
            (self.model, message_id),
        )
        if not target:
            return None
        row = target[0]
        vector = _unpack_vector(row["vector_blob"], row["dimensions"])
        conversation = exclude_conversation or str(row["conversation_id"] or "")
        return self._vote(
            message_id, str(row["topic"] or ""), vector, conversation, attachment_topics,
            sender=str(row["sender"] or ""),
        )

    def _vote(
        self,
        message_id: str,
        current_topic: str,
        vector: Sequence[float],
        exclude_conversation: str,
        attachment_topics: Sequence[str],
        sender: str = "",
    ) -> Optional[TagSuggestion]:
        pool = self._load_pool()
        tallies: Dict[str, float] = {}
        neighbours: List[Dict[str, Any]] = []
        top_similarity = 0.0
        taken = 0
        for index, similarity in self._similarities(vector):
            if taken >= self.neighbours:
                break
            candidate = pool[index]
            if candidate["message_id"] == message_id:
                continue
            # Same-thread neighbours are near-duplicates of the message being
            # judged, not independent evidence; scoring them inflates every vote.
            if exclude_conversation and candidate["conversation_id"] == exclude_conversation:
                continue
            if similarity < MIN_SIMILARITY:
                break
            taken += 1
            top_similarity = max(top_similarity, similarity)
            # Inverse-frequency weighting keeps the dominant cluster from winning
            # by volume alone.
            prevalence = math.sqrt(self._topic_counts.get(candidate["topic"], 1))
            weight = similarity * float(candidate["confidence"]) / prevalence
            tallies[candidate["topic"]] = tallies.get(candidate["topic"], 0.0) + weight
            if len(neighbours) < 5:
                neighbours.append({
                    "message_id": candidate["message_id"],
                    "topic": candidate["topic"],
                    "rule_id": candidate["rule_id"],
                    "similarity": round(similarity, 4),
                })
        signals = []
        # Attachment facts are a strong finance signal the body text may lack:
        # a terse "voir ci-joint" with an invoice PDF is an invoice email.
        for topic in attachment_topics:
            tallies[topic] = tallies.get(topic, 0.0) + 1.0
            signals.append("attachment_fact:{}".format(topic))
        if not tallies:
            return None
        total = sum(tallies.values())
        winner, weight = max(tallies.items(), key=lambda item: item[1])
        share = weight / total if total else 0.0
        if share < self.vote_threshold or winner == current_topic:
            return None
        # Corroboration: the anchor pool has no human-conversation topics, so a
        # human thread can only be pulled toward a machine-mail cluster. Accept a
        # suggestion when the sender's domain is already part of the winning
        # topic's cluster, or the semantic match is unambiguous.
        domain = _sender_domain(sender)
        corroborated = bool(domain) and domain in self._topic_domains.get(winner, set())
        if corroborated:
            signals = list(signals) + ["sender_domain_in_topic:{}".format(domain)]
        elif "attachment_fact:{}".format(winner) in signals:
            pass  # a fact extracted from the attachment is corroboration enough
        elif top_similarity < STRICT_SIMILARITY:
            return None
        return TagSuggestion(
            message_id, current_topic, winner, share, top_similarity,
            neighbours, signals,
        )


def attachment_topic_signals(state: StateStore, company_id: str, message_id: str) -> List[str]:
    """Topics implied by reviewed-or-proposed facts on the message's attachments.

    Superseded extractions are excluded: a re-extraction retires the previous
    revision, and its facts must stop voting with it. ``due_date`` is deliberately
    not an invoice signal on its own — insurance certificates, permits, and
    contracts all carry one — so it only corroborates an invoice number or amount.
    """
    rows = state.rows(
        """SELECT f.field_key FROM document_facts f
           JOIN document_extractions x ON x.extraction_id=f.extraction_id
           JOIN outlook_attachments a
             ON a.company_id=x.company_id AND a.document_id=x.document_id
           WHERE a.company_id=? AND a.message_id=? AND f.review_status IN ('proposed','approved')
             AND x.status <> 'superseded'""",
        (company_id, message_id),
    )
    keys = {str(row["field_key"]) for row in rows}
    if keys & {"invoice_number", "amount"}:
        return ["Invoices"]
    return []


def review_fallback(
    state: StateStore, company_id: str, model: str, limit: int = 200,
    neighbours: int = DEFAULT_NEIGHBOURS, vote_threshold: float = DEFAULT_VOTE_THRESHOLD,
) -> Dict[str, Any]:
    """Shadow report: suggestions for the newest fallback-classified messages.

    Read-only. This is what the operator reviews before enabling anything.
    """
    assist = SemanticTagAssist(state, model, neighbours, vote_threshold)
    placeholders = ",".join("?" for _ in ASSIST_RULE_IDS)
    rows = state.rows(
        """SELECT id, subject, topic, conversation_id FROM messages
           WHERE rule_id IN ({}) AND source_folder NOT IN ('sentitems','sent items','sent')
           ORDER BY received_at DESC LIMIT ?""".format(placeholders),
        (*ASSIST_RULE_IDS, limit),
    )
    suggestions = []
    unchanged = 0
    for row in rows:
        signals = attachment_topic_signals(state, company_id, row["id"])
        suggestion = assist.suggest(row["id"], str(row["conversation_id"] or ""), signals)
        if suggestion is None:
            unchanged += 1
            continue
        payload = suggestion.to_dict()
        payload["subject"] = str(row["subject"] or "")[:120]
        suggestions.append(payload)
    by_topic: Dict[str, int] = {}
    for item in suggestions:
        by_topic[item["suggested_topic"]] = by_topic.get(item["suggested_topic"], 0) + 1
    return {
        "reviewed": len(rows),
        "suggestions": suggestions,
        "suggested_count": len(suggestions),
        "unchanged": unchanged,
        "by_suggested_topic": by_topic,
        "mode": "shadow",
        "generated_at": now_iso(),
    }


def apply_suggestions(
    state: StateStore, company_id: str, model: str, actor: str, limit: int = 200,
    neighbours: int = DEFAULT_NEIGHBOURS, vote_threshold: float = DEFAULT_VOTE_THRESHOLD,
) -> Dict[str, Any]:
    """Retag fallback messages whose suggestion clears the vote threshold.

    Explicitly operator-invoked, never scheduled. Each change is audited with the
    neighbour evidence, and only fallback verdicts are ever touched — an anchored
    rule's topic is never overridden.
    """
    report = review_fallback(state, company_id, model, limit, neighbours, vote_threshold)
    applied = []
    timestamp = now_iso()
    for item in report["suggestions"]:
        message_id = item["message_id"]
        with state.connect(immediate=True) as connection:
            row = connection.execute(
                "SELECT topic, rule_id, conversation_id, body_hash FROM messages WHERE id=?",
                (message_id,),
            ).fetchone()
            if not row or row["rule_id"] not in ASSIST_RULE_IDS:
                continue
            # Re-read rather than trusting the suggestion: the message may have
            # been re-classified between the review and the apply, and the audit
            # must name the topic actually replaced.
            previous_topic = str(row["topic"] or "")
            connection.execute(
                "UPDATE messages SET topic=?, rule_id=? WHERE id=?",
                (item["suggested_topic"], SEMANTIC_ASSIST_RULE_ID, message_id),
            )
            # Recorded in the same transaction as the retag: re-classification
            # runs on every sync and would otherwise restore the fallback verdict
            # within the quarter hour, leaving the case below retagged and the
            # message not.
            connection.execute(
                """INSERT INTO message_topic_overrides(
                   message_id,topic,rule_id,body_hash,vote_share,evidence_json,applied_by,applied_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(message_id) DO UPDATE SET
                   topic=excluded.topic,rule_id=excluded.rule_id,body_hash=excluded.body_hash,
                   vote_share=excluded.vote_share,evidence_json=excluded.evidence_json,
                   applied_by=excluded.applied_by,applied_at=excluded.applied_at""",
                (
                    message_id, item["suggested_topic"], SEMANTIC_ASSIST_RULE_ID,
                    str(row["body_hash"] or ""), float(item["vote_share"]),
                    json.dumps(
                        {"neighbours": item["neighbours"], "signals": item["signals"]},
                        sort_keys=True,
                    ),
                    actor, timestamp,
                ),
            )
            connection.execute(
                """UPDATE cases SET topic=?, updated_at=? WHERE conversation_id=?
                   AND topic=?""",
                (
                    item["suggested_topic"], timestamp,
                    str(row["conversation_id"] or ""), previous_topic,
                ),
            )
        state.record_audit(
            "tagging.semantic.apply", "message", message_id,
            {"topic": previous_topic},
            {
                "topic": item["suggested_topic"], "vote_share": item["vote_share"],
                "neighbours": item["neighbours"], "signals": item["signals"],
            },
            actor=actor, company_id=company_id,
        )
        applied.append({
            "message_id": message_id, "from": previous_topic,
            "to": item["suggested_topic"], "vote_share": item["vote_share"],
        })
    return {
        "reviewed": report["reviewed"],
        "applied": applied,
        "applied_count": len(applied),
        "skipped": report["reviewed"] - len(applied),
        "generated_at": now_iso(),
    }


def evaluate_holdout(
    state: StateStore, model: str, limit: int = 500,
    neighbours: int = DEFAULT_NEIGHBOURS, vote_threshold: float = DEFAULT_VOTE_THRESHOLD,
) -> Dict[str, Any]:
    """Mask anchored labels one at a time and test whether kNN recovers them.

    This is the go/no-go number: if the assist cannot recover labels we already
    trust, it has no business suggesting tags for the fallback mass.
    """
    assist = SemanticTagAssist(state, model, neighbours, vote_threshold)
    pool = assist._load_pool()
    per_topic: Dict[str, Dict[str, int]] = {}
    correct = wrong = abstained = 0
    confusion: Dict[str, Dict[str, int]] = {}
    for row in pool[:limit]:
        vector = _unpack_vector(row["vector_blob"], row["dimensions"])
        # sender deliberately withheld: the row's own domain is in the pool, so
        # domain corroboration would trivially self-confirm and inflate the score.
        suggestion = assist._vote(
            row["message_id"], "", vector, str(row["conversation_id"] or ""), (), sender="",
        )
        truth = str(row["topic"])
        bucket = per_topic.setdefault(truth, {"correct": 0, "wrong": 0, "abstained": 0})
        if suggestion is None:
            abstained += 1
            bucket["abstained"] += 1
            continue
        if suggestion.suggested_topic == truth:
            correct += 1
            bucket["correct"] += 1
        else:
            wrong += 1
            bucket["wrong"] += 1
            confusion.setdefault(truth, {})
            confusion[truth][suggestion.suggested_topic] = (
                confusion[truth].get(suggestion.suggested_topic, 0) + 1
            )
    decided = correct + wrong
    return {
        "model": model,
        "pool_size": len(pool),
        "evaluated": min(limit, len(pool)),
        "decided": decided,
        "precision_when_deciding": round(correct / decided, 4) if decided else None,
        "coverage": round(decided / max(1, min(limit, len(pool))), 4),
        "abstained": abstained,
        "per_topic": per_topic,
        "confusion": confusion,
        "generated_at": now_iso(),
    }
