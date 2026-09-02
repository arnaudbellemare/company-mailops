"""Live calendar and phone provider clients used by portable installations."""

from __future__ import annotations

import base64
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .oauth import OAuthTokenManager
from .secret_store import SecretStore


GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class OutlookCalendarClient:
    def __init__(self, tokens: OAuthTokenManager) -> None:
        self.tokens = tokens

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        request = urllib.request.Request(
            "{}/{}".format(GRAPH_BASE, path.lstrip("/")),
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            method=method,
            headers={
                "Authorization": "Bearer {}".format(self.tokens.access_token()),
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as handle:
            body = handle.read().decode("utf-8")
        return json.loads(body) if body else {}

    def list_events(self, limit: int = 10) -> List[Dict[str, Any]]:
        start = datetime.now(timezone.utc).isoformat()
        query = urllib.parse.urlencode({"startDateTime": start, "$top": min(max(limit, 1), 100), "$orderby": "start/dateTime"})
        return list(self._request("GET", "/me/calendarView?{}".format(query)).get("value") or [])

    def create_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/me/events", event)

    def health(self) -> Dict[str, Any]:
        calendar = self._request("GET", "/me/calendar?$select=id,name")
        return {"ok": bool(calendar.get("id")), "calendar": str(calendar.get("name") or "")}


class TwilioPhoneClient:
    """Minimal live Twilio connector; call/SMS writes remain approval-gated upstream."""

    def __init__(
        self,
        account_sid: str,
        auth_token_reference: str,
        from_number: str,
        secrets: Optional[SecretStore] = None,
    ) -> None:
        if not account_sid or not auth_token_reference:
            raise ValueError("Twilio account SID and auth token reference are required")
        self.account_sid = account_sid
        self.auth_token_reference = auth_token_reference
        self.from_number = from_number
        self.secrets = secrets or SecretStore()

    def _request(self, method: str, resource: str, values: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        token = self.secrets.get(self.auth_token_reference)
        authorization = base64.b64encode("{}:{}".format(self.account_sid, token).encode("utf-8")).decode("ascii")
        data = urllib.parse.urlencode(values or {}).encode("utf-8") if values is not None else None
        account_path = urllib.parse.quote(self.account_sid, safe="")
        url = "https://api.twilio.com/2010-04-01/Accounts/{}.json".format(account_path)
        if resource.strip("/"):
            url = "https://api.twilio.com/2010-04-01/Accounts/{}/{}.json".format(account_path, resource.strip("/"))
        request = urllib.request.Request(
            url,
            data=data, method=method,
            headers={"Authorization": "Basic {}".format(authorization), "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(request, timeout=30) as handle:
            return json.loads(handle.read().decode("utf-8"))

    def health(self) -> Dict[str, Any]:
        account = self._request("GET", "")
        return {"ok": str(account.get("status") or "").lower() == "active", "account": str(account.get("friendly_name") or "")}

    def create_call(self, to_number: str, callback_url: str, status_callback: str = "") -> Dict[str, Any]:
        values = {"To": to_number, "From": self.from_number, "Url": callback_url}
        if status_callback:
            values["StatusCallback"] = status_callback
        return self._request("POST", "Calls", values)

    def send_sms(self, to_number: str, body: str) -> Dict[str, Any]:
        return self._request("POST", "Messages", {"To": to_number, "From": self.from_number, "Body": body})
