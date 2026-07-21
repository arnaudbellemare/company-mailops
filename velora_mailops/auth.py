import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional


DEFAULT_KEYCHAIN_SERVICE = "gestion-velora-mailops-client-secret"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"


def read_client_secret(
    client_id: str,
    service: str = DEFAULT_KEYCHAIN_SERVICE,
) -> str:
    environment_secret = os.environ.get("MS_GRAPH_CLIENT_SECRET", "")
    if environment_secret:
        return environment_secret
    if sys.platform != "darwin":
        raise ValueError("MS_GRAPH_CLIENT_SECRET is required outside macOS")
    result = subprocess.run(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-w",
            "-a",
            client_id,
            "-s",
            service,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise ValueError(
            "Microsoft Graph client secret was not found in macOS Keychain "
            "for account {} and service {}".format(client_id, service)
        )
    return result.stdout.strip()


class ClientCredentialTokenProvider:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        secret_loader: Optional[Callable[[], str]] = None,
        # Wall clock, not time.monotonic: a token's lifetime is counted by the
        # issuer in real seconds, and on macOS the monotonic clock does not
        # advance while the machine is asleep. A laptop that sleeps for an hour
        # wakes holding a token the provider still considers fresh and Microsoft
        # has already expired. Wall clock can be stepped by NTP, which is why the
        # client also treats a 401 as authoritative and re-mints.
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not tenant_id or not client_id:
            raise ValueError("MS_GRAPH_TENANT_ID and MS_GRAPH_CLIENT_ID are required")
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.secret_loader = secret_loader or (lambda: read_client_secret(client_id))
        self.clock = clock
        self._token = ""
        self._expires_at = 0.0

    @classmethod
    def from_environment(cls) -> "ClientCredentialTokenProvider":
        return cls(
            tenant_id=os.environ.get("MS_GRAPH_TENANT_ID", ""),
            client_id=os.environ.get("MS_GRAPH_CLIENT_ID", ""),
        )

    def invalidate(self) -> None:
        """Drop the cached token so the next call mints a fresh one."""
        self._token = ""
        self._expires_at = 0.0

    def access_token(self) -> str:
        if self._token and self.clock() < self._expires_at - 300:
            return self._token
        endpoint = "https://login.microsoftonline.com/{}/oauth2/v2.0/token".format(
            urllib.parse.quote(self.tenant_id, safe="")
        )
        payload = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "client_secret": self.secret_loader(),
                "scope": GRAPH_SCOPE,
                "grant_type": "client_credentials",
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                "Microsoft identity token request failed: {} {}".format(exc.code, detail)
            ) from exc
        token = str(body.get("access_token", ""))
        if not token:
            raise RuntimeError("Microsoft identity response did not contain an access token")
        self._token = token
        self._expires_at = self.clock() + int(body.get("expires_in", 3600))
        return token
