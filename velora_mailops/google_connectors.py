"""Gmail and Google Calendar clients backed by installed-app OAuth."""

from __future__ import annotations

import base64
import json
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import DraftProposal, EmailAddress, EmailMessage, MessageSyncPage
from .oauth import OAuthTokenManager
from .outlook import OutlookClient, SyncCursorExpired


GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"


def _decode_websafe(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _header_map(payload: Dict[str, Any]) -> Dict[str, str]:
    return {
        str(item.get("name") or "").lower(): str(item.get("value") or "")
        for item in payload.get("headers") or [] if isinstance(item, dict)
    }


def _body_text(payload: Dict[str, Any]) -> str:
    body = payload.get("body") or {}
    if body.get("data"):
        return _decode_websafe(str(body["data"])).decode("utf-8", errors="replace")
    plain = []
    html = []
    for part in payload.get("parts") or []:
        text = _body_text(part)
        if not text:
            continue
        (plain if str(part.get("mimeType")) == "text/plain" else html).append(text)
    return "\n".join(plain or html)


class GoogleAPIClient:
    def __init__(self, tokens: OAuthTokenManager) -> None:
        self.tokens = tokens

    def request(self, method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        def attempt() -> Dict[str, Any]:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            request = urllib.request.Request(
                url, data=data, method=method,
                headers={
                    "Authorization": "Bearer {}".format(self.tokens.access_token()),
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as handle:
                body = handle.read().decode("utf-8")
            return json.loads(body) if body else {}

        try:
            return attempt()
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            self.tokens.invalidate()
            return attempt()


class GmailClient(OutlookClient):
    def __init__(self, tokens: OAuthTokenManager, folders: Iterable[str] = ("inbox", "sent"), include_body: bool = True) -> None:
        self.api = GoogleAPIClient(tokens)
        self.folders = tuple(folders)
        self.include_body = include_body

    def list_messages(self, limit: int = 100) -> List[EmailMessage]:
        messages = []
        for folder in self.folders:
            label = "SENT" if folder.lower() in {"sent", "sentitems"} else "INBOX"
            query = urllib.parse.urlencode({"maxResults": min(max(limit, 1), 500), "labelIds": label})
            listing = self.api.request("GET", "{}/messages?{}".format(GMAIL_BASE, query))
            for item in (listing.get("messages") or [])[:limit]:
                message_id = urllib.parse.quote(str(item.get("id") or ""), safe="")
                raw = self.api.request("GET", "{}/messages/{}?format=full".format(GMAIL_BASE, message_id))
                messages.append(self._message(raw, folder.lower()))
        return sorted(messages, key=lambda item: item.received_at, reverse=True)

    def _list_folder_page(
        self, folder: str, limit: int, page_token: str = "",
    ) -> Tuple[List[EmailMessage], str]:
        label = "SENT" if folder.lower() in {"sent", "sentitems"} else "INBOX"
        params = [("maxResults", str(min(max(limit, 1), 500))), ("labelIds", label)]
        if page_token:
            params.append(("pageToken", page_token))
        listing = self.api.request(
            "GET", "{}/messages?{}".format(GMAIL_BASE, urllib.parse.urlencode(params))
        )
        messages = []
        for item in listing.get("messages") or []:
            message_id = urllib.parse.quote(str(item.get("id") or ""), safe="")
            raw = self.api.request("GET", "{}/messages/{}?format=full".format(GMAIL_BASE, message_id))
            messages.append(self._message(raw, folder.lower()))
        return messages, str(listing.get("nextPageToken") or "")

    def _profile_history_id(self) -> str:
        profile = self.api.request("GET", "{}/profile".format(GMAIL_BASE))
        return str(profile.get("historyId") or "")

    @staticmethod
    def _sync_cursor(value: str) -> Dict[str, str]:
        if not value or not value.startswith("{"):
            return {"mode": "history", "history_id": value, "page_token": ""}
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {"mode": "history", "history_id": value, "page_token": ""}
        return {
            "mode": str(parsed.get("mode") or "history"),
            "history_id": str(parsed.get("history_id") or ""),
            "page_token": str(parsed.get("page_token") or ""),
        }

    def list_message_changes(
        self, cursor: str = "", folder: str = "inbox", limit: int = 100,
    ) -> MessageSyncPage:
        """Use Gmail history IDs, with a paged initial folder bootstrap."""
        state = self._sync_cursor(cursor)
        if not cursor:
            state = {"mode": "bootstrap", "history_id": self._profile_history_id(), "page_token": ""}
        if not state["history_id"]:
            raise RuntimeError("Gmail did not return a history id")

        if state["mode"] == "bootstrap":
            messages, next_page = self._list_folder_page(folder, limit, state["page_token"])
            if next_page:
                next_cursor = json.dumps({
                    "mode": "bootstrap", "history_id": state["history_id"],
                    "page_token": next_page,
                }, separators=(",", ":"))
                return MessageSyncPage(
                    messages=messages, next_cursor=next_cursor, has_more=True, folder=folder,
                )
            return MessageSyncPage(
                messages=messages, next_cursor=state["history_id"], folder=folder,
            )

        params = [
            ("startHistoryId", state["history_id"]),
            ("maxResults", str(min(max(limit, 1), 500))),
        ]
        for history_type in ("messageAdded", "messageDeleted", "labelAdded", "labelRemoved"):
            params.append(("historyTypes", history_type))
        if state["page_token"]:
            params.append(("pageToken", state["page_token"]))
        try:
            payload = self.api.request(
                "GET", "{}/history?{}".format(GMAIL_BASE, urllib.parse.urlencode(params))
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SyncCursorExpired("Gmail history cursor expired") from exc
            raise

        affected = set()
        removed = set()
        for entry in payload.get("history") or []:
            for key in ("messagesAdded", "labelsAdded", "labelsRemoved"):
                for item in entry.get(key) or []:
                    message = item.get("message") or {}
                    if message.get("id"):
                        affected.add(str(message["id"]))
            for item in entry.get("messagesDeleted") or []:
                message = item.get("message") or {}
                if message.get("id"):
                    removed.add(str(message["id"]))
        affected -= removed

        messages: List[EmailMessage] = []
        label = "SENT" if folder.lower() in {"sent", "sentitems"} else "INBOX"
        for message_id in sorted(affected):
            encoded = urllib.parse.quote(message_id, safe="")
            raw = self.api.request("GET", "{}/messages/{}?format=full".format(GMAIL_BASE, encoded))
            if label in set(raw.get("labelIds") or []):
                messages.append(self._message(raw, folder.lower()))
            else:
                removed.add(message_id)

        next_page = str(payload.get("nextPageToken") or "")
        history_id = str(payload.get("historyId") or state["history_id"])
        if next_page:
            next_cursor = json.dumps({
                "mode": "history", "history_id": state["history_id"],
                "page_token": next_page,
            }, separators=(",", ":"))
            return MessageSyncPage(
                messages=messages, removed_ids=sorted(removed), next_cursor=next_cursor,
                has_more=True, folder=folder,
            )
        return MessageSyncPage(
            messages=messages, removed_ids=sorted(removed), next_cursor=history_id, folder=folder,
        )

    def _message(self, value: Dict[str, Any], folder: str) -> EmailMessage:
        payload = value.get("payload") or {}
        headers = _header_map(payload)
        from_values = getaddresses([headers.get("from", "")])
        sender_name, sender_address = from_values[0] if from_values else ("", "")
        recipient_values = getaddresses([headers.get("to", "")])
        received_at = parsedate_to_datetime(headers.get("date", "")) if headers.get("date") else datetime.fromtimestamp(int(value.get("internalDate") or 0) / 1000, timezone.utc)
        return EmailMessage(
            id=str(value.get("id") or ""),
            subject=headers.get("subject", ""),
            sender=EmailAddress(sender_address.lower(), sender_name),
            received_at=received_at,
            body_preview=str(value.get("snippet") or ""),
            body_text=_body_text(payload) if self.include_body else "",
            conversation_id=str(value.get("threadId") or ""),
            internet_message_id=headers.get("message-id", ""),
            categories=list(value.get("labelIds") or []),
            web_link="https://mail.google.com/mail/u/0/#all/{}".format(value.get("id") or ""),
            recipients=[EmailAddress(address.lower(), name) for name, address in recipient_values],
            is_read="UNREAD" not in (value.get("labelIds") or []),
            has_attachments=bool(self.list_attachments(str(value.get("id") or ""))),
            source_folder=folder,
        )

    def set_categories(self, message_id: str, categories: List[str]) -> None:
        self.api.request("POST", "{}/messages/{}/modify".format(GMAIL_BASE, urllib.parse.quote(message_id, safe="")), {"addLabelIds": categories})

    def create_reply_draft(self, proposal: DraftProposal) -> str:
        original = self.api.request("GET", "{}/messages/{}?format=metadata&metadataHeaders=Message-ID&metadataHeaders=Subject&metadataHeaders=From".format(GMAIL_BASE, urllib.parse.quote(proposal.message_id, safe="")))
        headers = _header_map(original.get("payload") or {})
        message = "To: {}\r\nSubject: Re: {}\r\nIn-Reply-To: {}\r\nReferences: {}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{}".format(
            headers.get("from", ""), headers.get("subject", ""), headers.get("message-id", ""), headers.get("message-id", ""), proposal.body,
        )
        raw = base64.urlsafe_b64encode(message.encode("utf-8")).decode("ascii").rstrip("=")
        result = self.api.request("POST", "{}/drafts".format(GMAIL_BASE), {"message": {"raw": raw, "threadId": original.get("threadId")}})
        return str(result.get("id") or "")

    def move_message(self, message_id: str, destination_id: str) -> None:
        self.api.request("POST", "{}/messages/{}/modify".format(GMAIL_BASE, urllib.parse.quote(message_id, safe="")), {"addLabelIds": [destination_id], "removeLabelIds": ["INBOX"]})

    def provision_rule(self, definition: Dict[str, Any]) -> str:
        raise NotImplementedError("Gmail filter provisioning is intentionally not enabled")

    def list_attachments(self, message_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        value = self.api.request("GET", "{}/messages/{}?format=full".format(GMAIL_BASE, urllib.parse.quote(message_id, safe="")))
        attachments: List[Dict[str, Any]] = []

        def collect(part: Dict[str, Any]) -> None:
            body = part.get("body") or {}
            if part.get("filename") and body.get("attachmentId") and len(attachments) < limit:
                attachments.append({
                    "id": str(body["attachmentId"]), "name": str(part.get("filename") or ""),
                    "contentType": str(part.get("mimeType") or "application/octet-stream"),
                    "size": int(body.get("size") or 0), "isInline": False,
                })
            for child in part.get("parts") or []:
                collect(child)

        collect(value.get("payload") or {})
        return attachments

    def get_attachment_content(self, message_id: str, attachment_id: str, max_bytes: int) -> bytes:
        value = self.api.request("GET", "{}/messages/{}/attachments/{}".format(
            GMAIL_BASE, urllib.parse.quote(message_id, safe=""), urllib.parse.quote(attachment_id, safe=""),
        ))
        content = _decode_websafe(str(value.get("data") or ""))
        if len(content) > max_bytes:
            raise ValueError("Attachment exceeds the configured preview limit")
        return content

    def health(self) -> Dict[str, Any]:
        profile = self.api.request("GET", "{}/profile".format(GMAIL_BASE))
        inbox = self.api.request("GET", "{}/labels/INBOX".format(GMAIL_BASE))
        sent = self.api.request("GET", "{}/labels/SENT".format(GMAIL_BASE))
        return {
            "ok": bool(profile.get("emailAddress") and inbox.get("id") == "INBOX" and sent.get("id") == "SENT"),
            "account": str(profile.get("emailAddress") or ""),
            "inbox_access": inbox.get("id") == "INBOX",
            "sent_access": sent.get("id") == "SENT",
        }


class GoogleCalendarClient:
    def __init__(self, tokens: OAuthTokenManager, calendar_id: str = "primary") -> None:
        self.api = GoogleAPIClient(tokens)
        self.calendar_id = calendar_id

    def list_events(self, limit: int = 10) -> List[Dict[str, Any]]:
        query = urllib.parse.urlencode({
            "maxResults": min(max(limit, 1), 250), "singleEvents": "true",
            "orderBy": "startTime", "timeMin": datetime.now(timezone.utc).isoformat(),
        })
        path = "{}/calendars/{}/events?{}".format(CALENDAR_BASE, urllib.parse.quote(self.calendar_id, safe=""), query)
        return list(self.api.request("GET", path).get("items") or [])

    def create_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        path = "{}/calendars/{}/events".format(CALENDAR_BASE, urllib.parse.quote(self.calendar_id, safe=""))
        return self.api.request("POST", path, event)

    def health(self) -> Dict[str, Any]:
        path = "{}/calendars/{}".format(CALENDAR_BASE, urllib.parse.quote(self.calendar_id, safe=""))
        calendar = self.api.request("GET", path)
        return {"ok": bool(calendar.get("id")), "calendar": str(calendar.get("summary") or calendar.get("id") or "")}
