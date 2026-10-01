"""Company OS is the system of record for obligations, invoices, cases and deals.

MailOps keeps its SQLite file as a cache, but every create, update and delete of one of
those records must also reach Company OS. The network may be down, so the write-through
is a durable outbox, never a call on the user's code path:

* Migration 17 installs triggers that upsert one ``company_os_records`` row per
  ``(kind, external_ref)`` in the SAME transaction as the mutation. A rolled-back mutation
  leaves no outbox row and no code path (CRM sync, dashboard edit, MCP tool) can forget it.
* ``source_version`` is a per-record counter bumped by those triggers. It is never wall
  clock, so it is strictly increasing however many changes are coalesced.
* Coalescing is structural: an undelivered change just bumps the version of the one pending
  row, and :func:`drain_company_os_outbox` always builds the payload from the latest local
  row, so only the newest state is sent.
* Draining is separate (``company-os-sync`` and the periodic sync job). When Company OS is
  not configured or not reachable the queue simply keeps growing and drains later.

Contract (Company OS side)::

    PUT {COMPANY_OS_URL}/api/company/companies/{COMPANY_OS_COMPANY_ID}/external-records/{kind}/{external_ref}
    x-hsm-principal-token / x-hsm-principal-company-id
    {"source_system":"mailops","source_version":<int>,"payload":{...},"deleted":<bool>}

    200/201 {"record_id","kind","external_ref","source_version","status":"created|updated|unchanged"} -> delivered
    409                       -> Company OS holds a newer version: superseded, never retried
    400/422                   -> permanent payload problem: dead letter, listed by ``--status``
    401/403/5xx/network/other -> retry later with exponential backoff (capped at one hour)
"""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import company_os_approvals as approvals
from .database import StateStore, now_iso

LOGGER = logging.getLogger(__name__)

KINDS = ("obligation", "invoice", "case", "deal")
SOURCE_SYSTEM = "mailops"

DEFAULT_TIMEOUT_SECONDS = 10.0
BASE_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 3600
#: How long one drainer owns a record. Longer than a request timeout, short enough that a
#: crashed drainer's record is picked up by the next scheduled run.
LEASE_SECONDS = 300
#: Stop a drain after this many back-to-back failures that look like an outage.
OUTAGE_THRESHOLD = 3
DEFAULT_LIMIT = 50
_ACCEPTED = {"created", "updated", "unchanged"}
_PERMANENT_STATUSES = {400, 422}


# -- payloads ---------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def payload_hash(payload: Any, deleted: bool) -> str:
    return hashlib.sha256(_canonical({"deleted": bool(deleted), "payload": payload}).encode("utf-8")).hexdigest()


def _decode_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Expose ``*_json`` columns as real JSON objects under their unsuffixed name."""
    result: Dict[str, Any] = {}
    for key, value in row.items():
        if key.endswith("_json"):
            try:
                result[key[:-5]] = json.loads(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                result[key] = value
        else:
            result[key] = value
    return result


def _first(connection: Any, sql: str, params: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
    row = connection.execute(sql, params).fetchone()
    return dict(row) if row else None


def load_payload(connection: Any, kind: str, external_ref: str) -> Optional[Tuple[Dict[str, Any], bool]]:
    """The full current local record as ``(payload, deleted)``, or None when it is gone."""
    if kind == "obligation":
        row = _first(connection, "SELECT * FROM obligations WHERE obligation_id=? ORDER BY company_id LIMIT 1", (external_ref,))
        return (_decode_row(row), False) if row else None
    if kind == "invoice":
        row = _first(connection, "SELECT * FROM invoices WHERE invoice_key=?", (external_ref,))
        return (_decode_row(row), False) if row else None
    if kind == "case":
        row = _first(connection, "SELECT * FROM cases WHERE case_key=?", (external_ref,))
        if not row:
            return None
        payload = _decode_row(row)
        payload["assignment"] = _first(connection, "SELECT * FROM case_assignments WHERE case_key=?", (external_ref,))
        payload["watchers"] = [
            item["watcher"] for item in connection.execute(
                "SELECT watcher FROM case_watchers WHERE case_key=? ORDER BY watcher", (external_ref,)
            ).fetchall()
        ]
        payload["participants"] = [
            {"email": item["email"], "role": item["role"]} for item in connection.execute(
                "SELECT email,role FROM case_participants WHERE case_key=? ORDER BY email", (external_ref,)
            ).fetchall()
        ]
        return payload, False
    if kind == "deal":
        row = _first(connection, "SELECT * FROM sales_deals WHERE deal_id=? ORDER BY company_id LIMIT 1", (external_ref,))
        if not row:
            return None
        payload = _decode_row(row)
        stage = _first(
            connection,
            "SELECT name FROM sales_stages WHERE company_id=? AND pipeline_id=? AND stage_id=?",
            (row["company_id"], row["pipeline_id"], row["stage_id"]),
        )
        payload["stage_name"] = stage["name"] if stage else ""
        return payload, bool(row.get("deleted_at"))
    raise ValueError("Unknown Company OS record kind: {}".format(kind))


def _keys(connection: Any, kind: str) -> List[str]:
    table, key = {
        "obligation": ("obligations", "obligation_id"),
        "invoice": ("invoices", "invoice_key"),
        "case": ("cases", "case_key"),
        "deal": ("sales_deals", "deal_id"),
    }[kind]
    return [str(row[0]) for row in connection.execute("SELECT DISTINCT {} FROM {} ORDER BY 1".format(key, table)).fetchall()]


# -- the HTTP leg -----------------------------------------------------------------


@dataclass(frozen=True)
class Delivery:
    """``outcome`` is delivered | superseded | dead | retry."""

    outcome: str
    http_status: int = 0
    detail: str = ""
    record_id: str = ""


def record_endpoint(config: approvals.CompanyOSConfig, kind: str, external_ref: str) -> str:
    return "{}/api/company/companies/{}/external-records/{}/{}".format(
        config.url.rstrip("/"), urllib.parse.quote(config.company_id, safe=""),
        urllib.parse.quote(kind, safe=""), urllib.parse.quote(external_ref, safe=""),
    )


def put_record(
    config: approvals.CompanyOSConfig, kind: str, external_ref: str, body: Dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Delivery:
    request = urllib.request.Request(
        record_endpoint(config, kind, external_ref),
        data=json.dumps(body, separators=(",", ":"), default=str).encode("utf-8"), method="PUT",
        headers={
            "content-type": "application/json",
            "x-hsm-principal-token": config.token,
            "x-hsm-principal-company-id": config.company_id,
        },
    )
    opener = urllib.request.build_opener(approvals._NoRedirect)
    status = 0
    raw = b""
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read(1_000_000)
    except urllib.error.HTTPError as error:
        status = int(error.code)
        try:
            raw = error.read(1_000_000)
        except Exception:  # noqa: BLE001 - the status alone decides
            raw = b""
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as error:
        reason = getattr(error, "reason", error)
        return Delivery("retry", 0, "{}: {}".format(type(reason).__name__, reason))
    answer = approvals._decode(raw)
    detail = str(answer.get("error") or answer.get("message") or answer.get("status") or "")[:500]
    if status in (200, 201):
        remote = str(answer.get("status") or "")
        if remote not in _ACCEPTED or not answer.get("record_id"):
            # A 2xx that is not the contract's answer (a proxy, a captive portal) proves nothing.
            return Delivery("retry", status, "unexpected 2xx body (status={!r})".format(remote))
        return Delivery("delivered", status, remote, str(answer["record_id"]))
    if status == 409:
        return Delivery("superseded", status, detail or "Company OS holds a newer version")
    if status in _PERMANENT_STATUSES:
        return Delivery("dead", status, detail or "payload rejected")
    return Delivery("retry", status, detail or "HTTP {}".format(status))


def backoff_seconds(attempts: int) -> int:
    """60 s, 120 s, 240 s ... capped at one hour. ``attempts`` counts failures so far (>= 1)."""
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** max(0, attempts - 1)))


# -- enqueue / backfill -----------------------------------------------------------


def enqueue_change(connection: Any, kind: str, external_ref: str, deleted: bool = False) -> None:
    """Bump a record's version and mark it pending, inside the caller's transaction.

    The triggers do this for every mutation; this is the explicit form used by backfill.
    """
    timestamp = now_iso()
    connection.execute(
        """INSERT INTO company_os_records(kind,external_ref,source_version,deleted,tombstone_json,status,created_at,updated_at)
        VALUES(?,?,1,?,'','pending',?,?)
        ON CONFLICT(kind,external_ref) DO UPDATE SET
        source_version=company_os_records.source_version+1,deleted=excluded.deleted,
        status='pending',attempts=0,next_attempt_at=0,updated_at=excluded.updated_at""",
        (kind, external_ref, int(bool(deleted)), timestamp, timestamp),
    )


def backfill_company_os_records(state: StateStore) -> Dict[str, Any]:
    """Queue every existing record whose current payload Company OS has not settled yet.

    Idempotent: a record is skipped when it is already queued or when its current payload
    hash equals the hash of its last settled (delivered, superseded or dead-lettered)
    payload, so re-running creates no version churn.
    """
    queued: Dict[str, int] = {kind: 0 for kind in KINDS}
    skipped: Dict[str, int] = {kind: 0 for kind in KINDS}
    with state.connect(immediate=True) as connection:
        for kind in KINDS:
            for ref in _keys(connection, kind):
                loaded = load_payload(connection, kind, ref)
                if loaded is None:
                    continue
                payload, deleted = loaded
                current = _first(
                    connection, "SELECT status,settled_hash,deleted FROM company_os_records WHERE kind=? AND external_ref=?",
                    (kind, ref),
                )
                if current and (current["status"] == "pending" or current["settled_hash"] == payload_hash(payload, deleted)):
                    skipped[kind] += 1
                    continue
                enqueue_change(connection, kind, ref, deleted)
                queued[kind] += 1
    return {"enqueued": sum(queued.values()), "skipped": sum(skipped.values()), "enqueued_by_kind": queued}


def requeue_dead_letters(state: StateStore) -> int:
    """Put dead-lettered records back in the queue (after Company OS fixed what it rejected)."""
    with state.connect(immediate=True) as connection:
        cursor = connection.execute(
            """UPDATE company_os_records SET status='pending',attempts=0,next_attempt_at=0,
            updated_at=? WHERE status='dead'""",
            (now_iso(),),
        )
        return int(cursor.rowcount)


# -- drain ------------------------------------------------------------------------


def _resolve_config() -> Tuple[Optional[approvals.CompanyOSConfig], str]:
    try:
        return approvals.load_config(), ""
    except Exception as error:  # noqa: BLE001 - not configured (or secret store unavailable): keep the queue
        return None, str(error)


def _claim(state: StateStore, kind: str, external_ref: str, now: int) -> bool:
    with state.connect(immediate=True) as connection:
        cursor = connection.execute(
            """UPDATE company_os_records SET lease_until=?
            WHERE kind=? AND external_ref=? AND status='pending' AND next_attempt_at<=? AND lease_until<=?""",
            (now + LEASE_SECONDS, kind, external_ref, now, now),
        )
        return cursor.rowcount == 1


def _snapshot(state: StateStore, kind: str, external_ref: str) -> Optional[Dict[str, Any]]:
    """Version first, then the row, so the version sent is never newer than the payload."""
    with state.connect() as connection:
        connection.execute("BEGIN")
        record = _first(
            connection, "SELECT source_version,deleted,tombstone_json,settled_hash,settled_outcome FROM company_os_records WHERE kind=? AND external_ref=?",
            (kind, external_ref),
        )
        if not record:
            return None
        loaded = load_payload(connection, kind, external_ref)
    if loaded is None:
        if record["deleted"] and record["tombstone_json"]:
            try:
                payload: Optional[Dict[str, Any]] = json.loads(record["tombstone_json"])
            except ValueError:
                payload = {}
            return {**record, "payload": payload, "is_deleted": True}
        return {**record, "payload": None, "is_deleted": False}
    payload, deleted = loaded
    return {**record, "payload": payload, "is_deleted": deleted}


def _settle(
    state: StateStore, kind: str, external_ref: str, version: int, status: str, digest: str,
    delivery: Optional[Delivery],
) -> None:
    """Record a terminal outcome for ``version``; a newer local change stays pending."""
    stamp = now_iso()
    with state.connect(immediate=True) as connection:
        connection.execute(
            """UPDATE company_os_records SET
            status=CASE WHEN source_version=? THEN ? ELSE status END,
            attempts=CASE WHEN source_version=? THEN 0 ELSE attempts END,
            lease_until=0,settled_version=?,settled_hash=?,settled_outcome=?,settled_at=?,
            last_error=?,last_http_status=?,
            company_os_record_id=CASE WHEN ?!='' THEN ? ELSE company_os_record_id END
            WHERE kind=? AND external_ref=?""",
            (
                version, status, version, version, digest, (delivery.outcome if delivery else "delivered"), stamp,
                "" if status == "delivered" else (delivery.detail if delivery else ""),
                delivery.http_status if delivery else 0,
                delivery.record_id if delivery else "", delivery.record_id if delivery else "",
                kind, external_ref,
            ),
        )


def _retry_later(state: StateStore, kind: str, external_ref: str, version: int, now: int, delivery: Delivery) -> int:
    with state.connect(immediate=True) as connection:
        row = connection.execute(
            "SELECT attempts,source_version FROM company_os_records WHERE kind=? AND external_ref=?", (kind, external_ref)
        ).fetchone()
        if row is None or int(row["source_version"]) != version:
            # A newer change arrived while we were sending; it is already pending and due.
            connection.execute(
                "UPDATE company_os_records SET lease_until=0 WHERE kind=? AND external_ref=?", (kind, external_ref)
            )
            return 0
        attempts = int(row["attempts"]) + 1
        delay = backoff_seconds(attempts)
        connection.execute(
            """UPDATE company_os_records SET attempts=?,next_attempt_at=?,lease_until=0,last_error=?,
            last_http_status=?,updated_at=? WHERE kind=? AND external_ref=?""",
            (attempts, now + delay, delivery.detail[:500], delivery.http_status, now_iso(), kind, external_ref),
        )
        return delay


def drain_company_os_outbox(
    state: StateStore,
    limit: int = DEFAULT_LIMIT,
    *,
    config: Optional[approvals.CompanyOSConfig] = None,
    clock: Callable[[], float] = time.time,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Send up to ``limit`` due records to Company OS and record what happened.

    Never raises for a network, auth or server problem: those leave the record queued with
    a longer backoff. Without a Company OS configuration nothing is attempted and nothing
    is lost; the queue drains once ``company-os-connect`` has run.
    """
    limit = max(1, int(limit))
    summary: Dict[str, Any] = {
        "configured": True, "attempted": 0, "delivered": 0, "unchanged_skipped": 0,
        "superseded": 0, "dead_lettered": 0, "retrying": 0, "stopped_early": False,
    }
    if config is None:
        config, problem = _resolve_config()
        if config is None:
            summary.update(configured=False, reason=problem)
            summary["pending"] = _count(state, "pending")
            return summary
    now = int(clock())
    with state.connect() as connection:
        due = [
            (row["kind"], row["external_ref"]) for row in connection.execute(
                """SELECT kind,external_ref FROM company_os_records
                WHERE status='pending' AND next_attempt_at<=? AND lease_until<=?
                ORDER BY next_attempt_at,updated_at,kind,external_ref LIMIT ?""",
                (now, now, limit),
            ).fetchall()
        ]
    consecutive_failures = 0
    for kind, external_ref in due:
        if not _claim(state, kind, external_ref, now):
            continue
        snapshot = _snapshot(state, kind, external_ref)
        if snapshot is None:
            continue
        version = int(snapshot["source_version"])
        payload = snapshot["payload"]
        if payload is None:
            # Nothing local to send (the owning row is absent): there is no change to deliver.
            _settle(state, kind, external_ref, version, "delivered", "", Delivery("delivered", 0, "no local record"))
            continue
        deleted = bool(snapshot["is_deleted"])
        digest = payload_hash(payload, deleted)
        if snapshot["settled_outcome"] == "delivered" and snapshot["settled_hash"] == digest:
            # Same payload Company OS already holds: no need to spend a version on it.
            _settle(state, kind, external_ref, version, "delivered", digest, Delivery("delivered", 0, "unchanged"))
            summary["unchanged_skipped"] += 1
            continue
        summary["attempted"] += 1
        delivery = put_record(
            config, kind, external_ref,
            {"source_system": SOURCE_SYSTEM, "source_version": version, "payload": payload, "deleted": deleted},
            timeout,
        )
        if delivery.outcome == "delivered":
            _settle(state, kind, external_ref, version, "delivered", digest, delivery)
            summary["delivered"] += 1
            consecutive_failures = 0
        elif delivery.outcome == "superseded":
            _settle(state, kind, external_ref, version, "superseded", digest, delivery)
            summary["superseded"] += 1
            consecutive_failures = 0
            LOGGER.warning(
                "Company OS holds a newer version of %s %s; MailOps version %s superseded", kind, external_ref, version,
            )
            state.record_audit(
                "company_os.record.superseded", "company_os_record", "{}:{}".format(kind, external_ref), {},
                {"source_version": version, "http_status": delivery.http_status, "detail": delivery.detail},
                actor="company-os-sync",
            )
        elif delivery.outcome == "dead":
            _settle(state, kind, external_ref, version, "dead", digest, delivery)
            summary["dead_lettered"] += 1
            consecutive_failures = 0
            LOGGER.error("Company OS rejected %s %s (HTTP %s): %s", kind, external_ref, delivery.http_status, delivery.detail)
            state.record_audit(
                "company_os.record.dead_letter", "company_os_record", "{}:{}".format(kind, external_ref), {},
                {"source_version": version, "http_status": delivery.http_status, "detail": delivery.detail},
                actor="company-os-sync",
            )
        else:
            _retry_later(state, kind, external_ref, version, now, delivery)
            summary["retrying"] += 1
            consecutive_failures += 1
            if consecutive_failures >= OUTAGE_THRESHOLD:
                # Looks like an outage: leave the rest queued instead of timing out on each.
                summary["stopped_early"] = True
                break
    summary["pending"] = _count(state, "pending")
    return summary


def _count(state: StateStore, status: str) -> int:
    rows = state.rows("SELECT COUNT(*) AS n FROM company_os_records WHERE status=?", (status,))
    return int(rows[0]["n"]) if rows else 0


# -- status -----------------------------------------------------------------------


def outbox_status(state: StateStore, *, clock: Callable[[], float] = time.time) -> Dict[str, Any]:
    """Counts, retrying records and every dead letter, for ``company-os-sync --status``."""
    now = int(clock())
    config, problem = _resolve_config()
    by_status = {row["status"]: int(row["n"]) for row in state.rows(
        "SELECT status,COUNT(*) AS n FROM company_os_records GROUP BY status")}
    by_kind = {kind: {"pending": 0, "delivered": 0, "superseded": 0, "dead": 0} for kind in KINDS}
    for row in state.rows("SELECT kind,status,COUNT(*) AS n FROM company_os_records GROUP BY kind,status"):
        by_kind[row["kind"]][row["status"]] = int(row["n"])
    oldest = state.rows("SELECT MIN(updated_at) AS oldest FROM company_os_records WHERE status='pending'")
    retrying = state.rows(
        """SELECT kind,external_ref,source_version,attempts,next_attempt_at,last_http_status,last_error
        FROM company_os_records WHERE status='pending' AND attempts>0 ORDER BY next_attempt_at LIMIT 50"""
    )
    for row in retrying:
        row["retry_in_seconds"] = max(0, int(row["next_attempt_at"]) - now)
    return {
        "configured": config is not None,
        "configuration_problem": problem,
        "counts": {status: by_status.get(status, 0) for status in ("pending", "delivered", "superseded", "dead")},
        "by_kind": by_kind,
        "oldest_pending_since": (oldest[0]["oldest"] if oldest else None),
        "retrying": retrying,
        "dead_letters": state.rows(
            """SELECT kind,external_ref,source_version,last_http_status,last_error,settled_at
            FROM company_os_records WHERE status='dead' ORDER BY updated_at DESC LIMIT 100"""
        ),
        "superseded": state.rows(
            """SELECT kind,external_ref,source_version,last_error,settled_at
            FROM company_os_records WHERE status='superseded' ORDER BY updated_at DESC LIMIT 50"""
        ),
    }


def drain_quietly(state: StateStore, limit: int = DEFAULT_LIMIT) -> Dict[str, Any]:
    """Drain for a periodic job: any failure is reported in the result, never raised."""
    try:
        return drain_company_os_outbox(state, limit)
    except Exception as error:  # noqa: BLE001 - the caller's own work must not fail because Company OS did
        LOGGER.warning("Company OS outbox drain failed: %s: %s", type(error).__name__, error)
        return {"error": "{}: {}".format(type(error).__name__, str(error)[:300])}
