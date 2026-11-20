"""Construct configured live providers without exposing connector secrets."""

from __future__ import annotations

from typing import Optional

from .google_connectors import GmailClient, GoogleCalendarClient
from .live_connectors import OutlookCalendarClient, TwilioPhoneClient
from .oauth import GOOGLE_OAUTH, MICROSOFT_OAUTH, OAuthTokenManager
from .outlook import GraphOutlookClient
from .portable import AppPaths, TenantConfig
from .secret_store import SecretStore


def oauth_manager(config: TenantConfig, name: str, paths: Optional[AppPaths] = None) -> OAuthTokenManager:
    connector = config.connectors.get(name) or {}
    provider = GOOGLE_OAUTH if name == "google" else MICROSOFT_OAUTH
    return OAuthTokenManager(
        provider=provider,
        client_id=str(connector.get("client_id") or ""),
        client_secret_reference=str(connector.get("client_secret_reference") or ""),
        token_reference=str(connector.get("token_reference") or "secret:{}-oauth-token".format(name)),
        secret_store=SecretStore((paths or AppPaths.discover()).root),
    )


def email_client(config: TenantConfig, paths: Optional[AppPaths] = None, folders=("inbox", "sentitems")):
    if config.email_provider == "gmail":
        return GmailClient(oauth_manager(config, "google", paths), folders=folders)
    if config.email_provider == "outlook":
        connector = config.connectors.get("microsoft") or {}
        # Portable installations use delegated OAuth. Legacy client-credential
        # deployments remain supported by GraphOutlookClient's environment path.
        manager = oauth_manager(config, "microsoft", paths)

        class DelegatedTokenProvider:
            def access_token(self) -> str:
                return manager.access_token()

            def invalidate(self) -> None:
                manager.invalidate()

        return GraphOutlookClient(mailbox="me", token_provider=DelegatedTokenProvider(), folders=folders)
    return None


def calendar_client(config: TenantConfig, paths: Optional[AppPaths] = None):
    if config.calendar_provider == "google":
        connector = config.connectors.get("google") or {}
        return GoogleCalendarClient(oauth_manager(config, "google", paths), str(connector.get("calendar_id") or "primary"))
    if config.calendar_provider == "outlook":
        return OutlookCalendarClient(oauth_manager(config, "microsoft", paths))
    return None


def phone_client(config: TenantConfig, paths: Optional[AppPaths] = None):
    if config.phone_provider != "twilio":
        return None
    connector = config.connectors.get("twilio") or {}
    return TwilioPhoneClient(
        account_sid=str(connector.get("account_sid") or ""),
        auth_token_reference=str(connector.get("auth_token_reference") or ""),
        from_number=str(connector.get("from_number") or ""),
        secrets=SecretStore((paths or AppPaths.discover()).root),
    )
