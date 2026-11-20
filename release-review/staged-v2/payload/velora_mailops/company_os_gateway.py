"""MailOps -> Company OS outbound gateway client.

Routes MailOps' consequential outbound sends through Company OS's single
approval authority (``gateway::post_outbound`` + ``tool_call_approvals::decide``)
instead of MailOps' own approval store. This is the only path that makes
"anything consequential waits for a person who isn't the agent" true in code:
the queue write and the grant consumption share one Company OS transaction.

Contract (Company OS side, src/company_os/gateway.rs):
  POST /api/company/companies/{company_id}/gateway/outbox
    -> 2xx   queued (or reused); outbox_id / receipt_id / idempotency_key
    -> 428   approval_required; nothing queued; approval_request_id + approval_key
    -> 403   approval_rejected; nothing queued
    -> 409/424/403  not bound to a task / connector not connected / outbound disabled
  POST /api/company/companies/{company_id}/tool-call-approvals/decision
    -> 2xx   receipt (status approved|rejected, decided_by, one_shot, grant TTL)

Idempotency: the caller retries with the SAME idempotency_key and content after
an approve. Company OS derives the approval key from destination + connector +
content + task (not the idempotency key), so the retried call consumes the grant
and queues exactly once.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_API_URL = "http://127.0.0.1:3847"


class GatewayError(RuntimeError):
    """A Company OS gateway call was refused or failed without a decision."""

    def __init__(self, status: int, payload: Dict[str, Any]) -> None:
        super().__init__("Company OS gateway {}: {}".format(status, payload.get("error", payload)))
        self.status = status
        self.payload = payload


class CompanyOsGatewayClient:
    """Minimal client for the Company OS outbound gateway and approval decision."""

    def __init__(self, api_url: str, token: str, timeout: float = 10.0) -> None:
        self.base = api_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        endpoint = urllib.parse.urlsplit(self.base)
        if (endpoint.scheme != "http" or endpoint.hostname not in ("127.0.0.1", "localhost")
                or endpoint.port is None or endpoint.username or endpoint.password
                or endpoint.path or endpoint.query or endpoint.fragment):
            raise ValueError("Company OS endpoint must be loopback")

    def request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload: Dict[str, Any] = {"error": "non-JSON error body"}
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except (ValueError, json.JSONDecodeError):
                pass
            finally:
                exc.close()
            raise GatewayError(exc.code, payload) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GatewayError(0, {"error": "unreachable", "detail": str(exc)}) from exc

    def _post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", path, body)

    def queue_outbound(
        self,
        company_id: str,
        *,
        platform: str,
        external_workspace_id: str,
        external_thread_id: str,
        idempotency_key: str,
        task_id: str,
        text: str,
        connector_key: Optional[str] = None,
        artifact_refs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Queue one outbound message. Returns a result the caller must branch on.

        Result shapes (all have a truthy ``queued`` flag):
          {"queued": True, "reused": bool, "outbox_id", "receipt_id", ...}
          {"queued": False, "approval_required": True, "approval_request_id", "approval_key", ...}
          {"queued": False, "approval_rejected": True, "approval_request_id", "decided_by", ...}
        Other refusals raise GatewayError.
        """
        body: Dict[str, Any] = {
            "platform": platform,
            "externalWorkspaceId": external_workspace_id,
            "externalThreadId": external_thread_id,
            "idempotencyKey": idempotency_key,
            "taskId": task_id,
            "text": text,
            "artifactRefs": artifact_refs or [],
        }
        if connector_key is not None:
            body["connectorKey"] = connector_key
        path = "/api/company/companies/{}/gateway/outbox".format(company_id)
        try:
            response = self._post(path, body)
        except GatewayError as exc:
            if exc.status == 428:
                result = dict(exc.payload)
                result.update({"queued": False, "approval_required": True})
                return result
            if exc.status == 403 and exc.payload.get("status") == "approval_rejected":
                result = dict(exc.payload)
                result.update({"queued": False, "approval_rejected": True})
                return result
            raise
        result = dict(response)
        result.update({"queued": True})
        return result

    def decide(
        self,
        company_id: str,
        approval_key: str,
        decision: str,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Apply a human decision to a pending outbound approval (approve|reject)."""
        if decision not in ("approve", "reject"):
            raise ValueError("decision must be approve or reject")
        body: Dict[str, Any] = {"approval_key": approval_key, "decision": decision}
        if reason is not None:
            body["reason"] = reason
        path = "/api/company/companies/{}/tool-call-approvals/decision".format(company_id)
        return self._post(path, body)


def demo() -> None:
    """Self-check: exercise the three queue outcomes and the decision roundtrip
    against a fake urlopen. Fails loudly (assert) if the contract mapping breaks."""

    class _FakeResponse:
        def __init__(self, status: int, payload: Dict[str, Any]) -> None:
            self._status = status
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

        def close(self) -> None:
            pass


    calls: List[Dict[str, Any]] = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        calls.append(body)
        path = request.full_url
        if path.endswith("/gateway/outbox"):
            if body["text"] == "needs-approval":
                raise urllib.error.HTTPError(
                    path, 428, "approval_required", {}, _FakeResponse(
                        428, {"error": "outbound send requires human approval; nothing was queued",
                              "status": "approval_required",
                              "approval_request_id": "req-1", "approval_key": "approval:v1:abc"})
                )
            if body["text"] == "rejected":
                raise urllib.error.HTTPError(
                    path, 403, "rejected", {}, _FakeResponse(
                        403, {"error": "a human rejected this outbound message", "status": "approval_rejected",
                              "approval_request_id": "req-2", "decided_by": "human@x"})
                )
            return _FakeResponse(200, {"outbox_id": "ob-1", "receipt_id": "rc-1",
                                       "idempotency_key": body["idempotencyKey"], "reused": False})
        if path.endswith("/tool-call-approvals/decision"):
            return _FakeResponse(200, {"schema": "x", "approval_request_id": "req-1",
                                       "approval_key": body["approval_key"], "status": "approved",
                                       "decided_by": "human@x", "one_shot": True,
                                       "grant_expires_in_seconds": 600})
        raise AssertionError("unexpected path " + path)

    original = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        client = CompanyOsGatewayClient("http://127.0.0.1:3847", "tok")

        pending = client.queue_outbound("c1", platform="Email", external_workspace_id="w",
                                        external_thread_id="t", idempotency_key="k1", task_id="task-1",
                                        text="needs-approval")
        assert pending["queued"] is False and pending["approval_required"] is True
        assert pending["approval_key"] == "approval:v1:abc"

        rejected = client.queue_outbound("c1", platform="Email", external_workspace_id="w",
                                        external_thread_id="t", idempotency_key="k2", task_id="task-1",
                                        text="rejected")
        assert rejected["queued"] is False and rejected["approval_rejected"] is True

        queued = client.queue_outbound("c1", platform="Email", external_workspace_id="w",
                                       external_thread_id="t", idempotency_key="k3", task_id="task-1",
                                       text="hello")
        assert queued["queued"] is True and queued["outbox_id"] == "ob-1"

        receipt = client.decide("c1", "approval:v1:abc", "approve", reason="ok")
        assert receipt["status"] == "approved" and receipt["one_shot"] is True

        assert len(calls) == 4
    finally:
        urllib.request.urlopen = original

    print("company_os_gateway self-check passed (pending/rejected/queued/decision)")


if __name__ == "__main__":
    demo()
