"""Company OS is the authority for approving protected MailOps operations.

MailOps keeps its local ``approval_requests`` rows as an audit mirror and as the
exact-argument record of what was proposed, but a row in a user-owned SQLite file
proves nothing about who decided it: any process that can open the file or import
:class:`AgentSupervisor` can write ``approved``. A protected executor therefore runs
only after Company OS reports that a human-approved, one-shot grant for that exact
operation was consumed just now. Company OS refuses to let a model-driven principal
(an agent or a run) decide, so the grant is evidence that a person did.

Contract (Company OS side)::

    POST {COMPANY_OS_URL}/api/company/companies/{COMPANY_OS_COMPANY_ID}/external-effect-approvals
    x-hsm-principal-token: <MailOps service principal token>
    x-hsm-principal-company-id: <company uuid>
    {"approval_key": "approval:v1:<sha256>", "tool_name": ..., "summary": ..., "requester_ref": ...}

    200 allowed            -> a human grant was consumed now; execute exactly once
    428 approval_required  -> pending; nothing may run
    403 approval_rejected  -> refused
    anything else          -> fail closed

Every failure mode raises; there is no path that returns without a 200 ``allowed``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from .agents import argument_hash, canonical_json
from .secret_store import SecretStore


#: Secret-store alias holding the MailOps service principal token.
TOKEN_ALIAS = "company_os_principal_token"
#: Secret-store aliases for where Company OS lives. They sit next to the token so a
#: process that merely controls its environment cannot redirect the gate to a server
#: that always answers ``allowed``; the environment is only a fallback.
URL_ALIAS = "company_os_url"
COMPANY_ID_ALIAS = "company_os_company_id"

URL_ENV = "COMPANY_OS_URL"
COMPANY_ID_ENV = "COMPANY_OS_COMPANY_ID"
TOKEN_ENV = "COMPANY_OS_PRINCIPAL_TOKEN"

SETUP_COMMAND = "python -m velora_mailops company-os-connect --url <company-os-url> --company-id <company-uuid>"

KEY_SCHEMA = "hsm.company_os.mailops_effect.v1"
KEY_PREFIX = "approval:v1:"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_TOOL_NAME = 128
MAX_SUMMARY = 2000
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class CompanyOSApprovalError(RuntimeError):
    """The protected operation did not receive a Company OS grant and must not run."""

    #: JSON-RPC style code used when an MCP surface reports this failure.
    code = -32011
    data: Dict[str, Any]

    def __init__(self, message: str, data: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.data = dict(data or {})


class CompanyOSNotConfigured(CompanyOSApprovalError):
    code = -32014


class CompanyOSApprovalPending(CompanyOSApprovalError):
    """A person has to approve this exact operation in Company OS first."""

    code = -32011

    def __init__(self, message: str, approval_request_id: str, approval_key: str, decision_route: str = "") -> None:
        super().__init__(message, {
            "status": "approval_required", "company_os_approval_request_id": approval_request_id,
            "approval_key": approval_key, "decision_route": decision_route,
        })
        self.approval_request_id = approval_request_id
        self.approval_key = approval_key
        self.decision_route = decision_route


class CompanyOSApprovalRejected(CompanyOSApprovalError):
    code = -32012

    def __init__(self, message: str, approval_request_id: str, decided_by: str, approval_key: str) -> None:
        super().__init__(message, {
            "status": "approval_rejected", "company_os_approval_request_id": approval_request_id,
            "decided_by": decided_by, "approval_key": approval_key,
        })
        self.approval_request_id = approval_request_id
        self.decided_by = decided_by
        self.approval_key = approval_key


class CompanyOSUnavailable(CompanyOSApprovalError):
    """Network failure, timeout, or an answer outside the contract. Fails closed."""

    code = -32013


@dataclass(frozen=True)
class CompanyOSConfig:
    url: str
    company_id: str
    token: str

    def endpoint(self) -> str:
        return "{}/api/company/companies/{}/external-effect-approvals".format(
            self.url.rstrip("/"), urllib.parse.quote(self.company_id, safe=""),
        )


def approval_key(company_os_company_id: str, mailops_company: str, action: str, arguments: Mapping[str, Any]) -> str:
    """Deterministic key naming exactly one operation (same inputs, same key)."""
    digest = hashlib.sha256(canonical_json({
        "schema": KEY_SCHEMA,
        "company_id": company_os_company_id,
        "mailops_company": mailops_company,
        "action": action,
        "argument_hash": argument_hash(dict(arguments)),
    }).encode("utf-8")).hexdigest()
    return KEY_PREFIX + digest


def _secret(store: SecretStore, alias: str) -> str:
    try:
        return str(store.get(alias) or "").strip()
    except ValueError:
        return ""


def load_config(store: Optional[SecretStore] = None, environ: Optional[Mapping[str, str]] = None) -> CompanyOSConfig:
    """Resolve the Company OS connection or raise :class:`CompanyOSNotConfigured`.

    The secret store wins over the environment for every field.
    """
    env = os.environ if environ is None else environ
    store = store or SecretStore()
    url = _secret(store, URL_ALIAS) or str(env.get(URL_ENV, "")).strip()
    company_id = _secret(store, COMPANY_ID_ALIAS) or str(env.get(COMPANY_ID_ENV, "")).strip()
    token = _secret(store, TOKEN_ALIAS) or str(env.get(TOKEN_ENV, "")).strip()
    missing = [
        name for name, value in (
            ("{} (or secret {})".format(URL_ENV, URL_ALIAS), url),
            ("{} (or secret {})".format(COMPANY_ID_ENV, COMPANY_ID_ALIAS), company_id),
            ("secret {} (or {})".format(TOKEN_ALIAS, TOKEN_ENV), token),
        ) if not value
    ]
    if missing:
        raise CompanyOSNotConfigured(
            "Protected operations are disabled until Company OS is configured: missing {}. "
            "Run `{}` (the token is read from a prompt or stdin, never from arguments).".format(
                ", ".join(missing), SETUP_COMMAND,
            )
        )
    validate_url(url)
    if any(character in token for character in "\r\n\0"):
        raise CompanyOSNotConfigured("The Company OS principal token contains control characters")
    return CompanyOSConfig(url=url, company_id=company_id, token=token)


def validate_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise CompanyOSNotConfigured("Company OS URL must be an http(s) URL, got {!r}".format(url))
    if parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS:
        raise CompanyOSNotConfigured(
            "Company OS URL must use https unless it is a loopback address; the principal token would travel in clear text"
        )


def store_config(url: str, company_id: str, token: str, store: Optional[SecretStore] = None) -> None:
    """Persist the connection through the secret store (used by ``company-os-connect``)."""
    url = str(url or "").strip().rstrip("/")
    company_id = str(company_id or "").strip()
    token = str(token or "").strip()
    validate_url(url)
    if not company_id:
        raise ValueError("A Company OS company id is required")
    if not token or any(character in token for character in "\r\n\0"):
        raise ValueError("A single-line, non-empty principal token is required")
    store = store or SecretStore()
    store.set(URL_ALIAS, url)
    store.set(COMPANY_ID_ALIAS, company_id)
    store.set(TOKEN_ALIAS, token)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would replay the principal token to another location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _decode(body: bytes) -> Dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def require_company_os_grant(
    action: str,
    arguments: Mapping[str, Any],
    approval_id: str,
    summary: str,
    *,
    mailops_company: str,
    config: Optional[CompanyOSConfig] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Consume a human-approved Company OS grant for one exact operation, or raise.

    Returns ``{"status": "allowed", "approval_request_id", "decided_by", "approval_key"}``
    only on a 200 ``allowed`` answer. Call it immediately before the effect, after every
    local check, and execute exactly once on return.
    """
    action = str(action or "").strip()
    if not action:
        raise ValueError("A protected action name is required")
    config = config or load_config()
    key = approval_key(config.company_id, mailops_company, action, arguments)
    payload = json.dumps({
        "approval_key": key,
        "tool_name": action[:MAX_TOOL_NAME],
        "summary": str(summary or action)[:MAX_SUMMARY],
        "requester_ref": str(approval_id or "")[:MAX_TOOL_NAME * 2],
    }, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        config.endpoint(), data=payload, method="POST",
        headers={
            "content-type": "application/json",
            "x-hsm-principal-token": config.token,
            "x-hsm-principal-company-id": config.company_id,
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    status = 0
    body = b""
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            body = response.read(1_000_000)
    except urllib.error.HTTPError as error:
        status = int(error.code)
        try:
            body = error.read(1_000_000)
        except Exception:  # noqa: BLE001 - the status alone decides; an unreadable body is not a grant
            body = b""
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise CompanyOSUnavailable(
            "Company OS could not be reached ({}: {}); the protected operation was not run".format(
                type(reason).__name__, reason,
            )
        ) from error
    answer = _decode(body)
    answer_status = str(answer.get("status") or "")
    request_id = str(answer.get("approval_request_id") or "")
    if status == 200:
        decided_by = str(answer.get("decided_by") or "").strip()
        if answer_status != "allowed" or not request_id or not decided_by:
            raise CompanyOSUnavailable(
                "Company OS answered 200 without a complete allowed grant (status={!r}, approval_request_id={!r}, "
                "decided_by={!r}); the protected operation was not run".format(answer_status, request_id, decided_by)
            )
        returned_key = answer.get("approval_key")
        if returned_key is not None and returned_key != key:
            raise CompanyOSUnavailable(
                "Company OS granted a different approval key than the one requested; the protected operation was not run"
            )
        return {"status": "allowed", "approval_request_id": request_id, "decided_by": decided_by, "approval_key": key}
    if status == 428:
        route = str(answer.get("decision_route") or "")
        raise CompanyOSApprovalPending(
            "Approval required: a person must approve this exact operation in Company OS "
            "(Console approvals inbox, request {}). Nothing was run; ask again after it is approved.".format(
                request_id or "(id not returned)"
            ),
            request_id, key, route,
        )
    if status == 403:
        decided_by = str(answer.get("decided_by") or "")
        raise CompanyOSApprovalRejected(
            "Company OS refused this operation (request {}, decided by {}). Nothing was run.".format(
                request_id or "(id not returned)", decided_by or "(unknown)"
            ),
            request_id, decided_by, key,
        )
    raise CompanyOSUnavailable(
        "Company OS answered HTTP {} ({}); the protected operation was not run".format(status, answer_status or "no status")
    )
