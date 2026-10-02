"""Route a MailOps outbound side effect through Company OS's approval gate.

The effect (SMS, call, CRM write) runs only after the gateway queues it in the
same transaction that consumes the human grant. If a human approval is pending,
the effect is held and the pending approval is returned for a human decision —
MailOps never performs the side effect on its own authority.

This is the one seam that makes "anything consequential waits for a person who
is not the agent" true in MailOps code, matching the Company OS outbound gate
(src/company_os/gateway.rs) and the gateway platform taxonomy (Email/Sms/Phone/Crm
always require approval).
"""

from typing import Any, Callable, Dict, Optional

from .company_os_gateway import CompanyOsGatewayClient


def governed_outbound(
    gateway: CompanyOsGatewayClient,
    company_id: str,
    *,
    platform: str,
    task_id: str,
    external_workspace_id: str,
    external_thread_id: str,
    idempotency_key: str,
    text: str,
    connector_key: Optional[str] = None,
    perform: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Queue one outbound side effect through Company OS, then run it only if queued.

    Returns one of:
      {"performed": True, "outbox": {...}, "effect": {...}}
      {"performed": False, "approval_required": True, "approval_request_id", "approval_key", ...}
      {"performed": False, "approval_rejected": True, ...}

    `perform` is the actual side effect (e.g. Twilio send_sms / create_call / CRM
    write). It is never called unless the gateway reports queued.
    """
    result = gateway.queue_outbound(
        company_id,
        platform=platform,
        external_workspace_id=external_workspace_id,
        external_thread_id=external_thread_id,
        idempotency_key=idempotency_key,
        task_id=task_id,
        text=text,
        connector_key=connector_key,
    )
    if not result.get("queued"):
        result["performed"] = False
        return result
    effect = perform() if callable(perform) else None
    return {"performed": True, "outbox": result, "effect": effect}


def demo() -> None:
    """Self-check: the effect fires only when the gateway reports queued."""
    import json
    import urllib.error
    import urllib.request

    calls: Dict[str, int] = {"perform": 0}

    class _Resp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._p = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return json.dumps(self._p).encode("utf-8")

        def close(self) -> None:
            pass

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        text = body["text"]
        if text == "needs-approval":
            raise urllib.error.HTTPError(
                request.full_url, 428, "approval_required", {},
                _Resp({"error": "approval required", "status": "approval_required",
                       "approval_request_id": "r1", "approval_key": "approval:v1:abc"}),
            )
        if text == "rejected":
            raise urllib.error.HTTPError(
                request.full_url, 403, "rejected", {},
                _Resp({"error": "rejected", "status": "approval_rejected",
                       "approval_request_id": "r2", "decided_by": "human"}),
            )
        return _Resp({"outbox_id": "o1", "receipt_id": "rc1", "idempotency_key": body["idempotency_key"]})

    def perform():
        calls["perform"] += 1
        return {"sms_sid": "SM-1"}

    original = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        gw = CompanyOsGatewayClient("http://127.0.0.1:3847", "tok")
        common = dict(company_id="c1", platform="sms", task_id="t1",
                      external_workspace_id="w", external_thread_id="th")

        pending = governed_outbound(gw, **common, idempotency_key="k1", text="needs-approval", perform=perform)
        assert pending["performed"] is False and pending["approval_required"] is True
        assert calls["perform"] == 0

        rejected = governed_outbound(gw, **common, idempotency_key="k2", text="rejected", perform=perform)
        assert rejected["performed"] is False and rejected["approval_rejected"] is True
        assert calls["perform"] == 0

        queued = governed_outbound(gw, **common, idempotency_key="k3", text="go", perform=perform)
        assert queued["performed"] is True and queued["effect"] == {"sms_sid": "SM-1"}
        assert calls["perform"] == 1
    finally:
        urllib.request.urlopen = original

    print("governed_outbound self-check passed (held/rejected/performed)")


if __name__ == "__main__":
    demo()
