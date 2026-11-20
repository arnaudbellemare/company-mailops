"""OAuth 2.0 authorization-code + PKCE support for installed MailOps apps."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Iterable, Optional

from .secret_store import SecretStore


@dataclass(frozen=True)
class OAuthProvider:
    name: str
    authorize_url: str
    token_url: str
    scopes: Iterable[str]


GOOGLE_OAUTH = OAuthProvider(
    name="google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    scopes=(
        "openid", "email",
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/calendar",
    ),
)

MICROSOFT_OAUTH = OAuthProvider(
    name="microsoft",
    authorize_url="https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
    token_url="https://login.microsoftonline.com/common/oauth2/v2.0/token",
    scopes=(
        "offline_access", "openid", "profile", "email",
        "https://graph.microsoft.com/Mail.ReadWrite",
        "https://graph.microsoft.com/Calendars.ReadWrite",
    ),
)


class OAuthTokenManager:
    def __init__(
        self,
        provider: OAuthProvider,
        client_id: str,
        token_reference: str,
        client_secret_reference: str = "",
        secret_store: Optional[SecretStore] = None,
    ) -> None:
        if not client_id:
            raise ValueError("OAuth client ID is required")
        self.provider = provider
        self.client_id = client_id
        self.token_reference = token_reference
        self.client_secret_reference = client_secret_reference
        self.secrets = secret_store or SecretStore()

    def authorize(self, callback_port: int = 0, timeout: int = 180) -> Dict[str, Any]:
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        state = secrets.token_urlsafe(24)
        response: Dict[str, str] = {}

        class Callback(BaseHTTPRequestHandler):
            def do_GET(inner_self) -> None:  # noqa: N802 - stdlib callback name
                values = urllib.parse.parse_qs(urllib.parse.urlparse(inner_self.path).query)
                response["code"] = str((values.get("code") or [""])[0])
                response["state"] = str((values.get("state") or [""])[0])
                response["error"] = str((values.get("error") or [""])[0])
                body = b"MailOps connection received. You can close this window."
                inner_self.send_response(200)
                inner_self.send_header("Content-Type", "text/plain; charset=utf-8")
                inner_self.send_header("Content-Length", str(len(body)))
                inner_self.end_headers()
                inner_self.wfile.write(body)

            def log_message(self, _format: str, *_args: Any) -> None:
                return

        server = HTTPServer(("127.0.0.1", callback_port), Callback)
        server.timeout = timeout
        # Both Google installed apps and Microsoft public clients recognize the
        # loopback localhost redirect; the random port avoids machine-wide setup.
        redirect_uri = "http://localhost:{}/callback".format(server.server_port)
        query = urllib.parse.urlencode({
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.provider.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
        })
        webbrowser.open("{}?{}".format(self.provider.authorize_url, query))
        server.handle_request()
        server.server_close()
        if response.get("error"):
            raise RuntimeError("{} authorization failed: {}".format(self.provider.name, response["error"]))
        if not response.get("code") or response.get("state") != state:
            raise RuntimeError("{} authorization did not return a valid callback".format(self.provider.name))
        token = self._token_request({
            "grant_type": "authorization_code",
            "code": response["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        })
        self._save_token(token)
        return self._safe_token(token)

    def access_token(self) -> str:
        token = self._load_token()
        if token.get("access_token") and float(token.get("expires_at") or 0) > time.time() + 120:
            return str(token["access_token"])
        refresh_token = str(token.get("refresh_token") or "")
        if not refresh_token:
            raise ValueError("{} OAuth connection requires authorization".format(self.provider.name))
        refreshed = self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
        if not refreshed.get("refresh_token"):
            refreshed["refresh_token"] = refresh_token
        self._save_token(refreshed)
        return str(refreshed["access_token"])

    def status(self) -> Dict[str, Any]:
        try:
            token = self._load_token()
        except ValueError:
            return {"connected": False, "provider": self.provider.name, "expires_at": 0}
        return {
            "connected": bool(token.get("refresh_token") or token.get("access_token")),
            "provider": self.provider.name,
            "expires_at": int(token.get("expires_at") or 0),
        }

    def invalidate(self) -> None:
        """Expire the cached access token while preserving refresh authority."""
        token = self._load_token()
        token["expires_at"] = 0
        self._save_token(token)

    def _token_request(self, values: Dict[str, str]) -> Dict[str, Any]:
        payload = {"client_id": self.client_id, **values}
        if self.client_secret_reference:
            payload["client_secret"] = self.secrets.get(self.client_secret_reference)
        request = urllib.request.Request(
            self.provider.token_url,
            data=urllib.parse.urlencode(payload).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as handle:
            token = json.loads(handle.read().decode("utf-8"))
        if not token.get("access_token"):
            raise RuntimeError("{} token response did not contain an access token".format(self.provider.name))
        token["expires_at"] = int(time.time()) + int(token.get("expires_in") or 3600)
        return token

    def _save_token(self, token: Dict[str, Any]) -> None:
        self.secrets.set(self.token_reference.replace("secret:", "", 1), json.dumps(token, sort_keys=True))

    def _load_token(self) -> Dict[str, Any]:
        return json.loads(self.secrets.get(self.token_reference))

    @staticmethod
    def _safe_token(token: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "connected": bool(token.get("access_token")),
            "expires_at": int(token.get("expires_at") or 0),
            "has_refresh_token": bool(token.get("refresh_token")),
        }
