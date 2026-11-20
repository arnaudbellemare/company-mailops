import json
import os
import base64
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from copy import deepcopy
from typing import Any, Dict, Iterable, List, Optional

from .auth import ClientCredentialTokenProvider
from .models import DraftProposal, EmailAddress, EmailMessage, MessageSyncPage


GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class SyncCursorExpired(RuntimeError):
    """The provider rejected an incremental-sync cursor.

    Callers should discard the cursor and perform a bounded/full delta
    bootstrap.  The local message and case evidence remains intact.
    """


def _graph_error_detail(value: str) -> str:
    try:
        payload = json.loads(value)
        error = payload.get("error") or {}
        if isinstance(error, dict):
            code = str(error.get("code") or "GraphError")[:80]
            message = str(error.get("message") or "Request failed")[:500]
            return "{}: {}".format(code, message)
    except (TypeError, ValueError):
        pass
    return "Graph request failed"


class OutlookClient(ABC):
    @abstractmethod
    def list_messages(self, limit: int = 100) -> List[EmailMessage]:
        raise NotImplementedError

    def list_message_changes(
        self, cursor: str = "", folder: str = "inbox", limit: int = 100,
    ) -> MessageSyncPage:
        """Return one incremental page for a provider folder.

        Providers that do not expose a cursor-based API must explicitly
        implement a safe fallback instead of silently pretending that a
        repeated full listing is incremental.
        """
        raise NotImplementedError("This email provider does not support incremental sync")

    @abstractmethod
    def set_categories(self, message_id: str, categories: List[str]) -> None:
        raise NotImplementedError

    @abstractmethod
    def create_reply_draft(self, proposal: DraftProposal) -> str:
        raise NotImplementedError

    @abstractmethod
    def move_message(self, message_id: str, destination_id: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def provision_rule(self, definition: Dict[str, Any]) -> str:
        raise NotImplementedError

    @abstractmethod
    def list_attachments(self, message_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        """Return attachment metadata only; provider bytes must not be included."""
        raise NotImplementedError

    def get_attachment_content(self, message_id: str, attachment_id: str, max_bytes: int) -> bytes:
        """Read bounded attachment bytes for an explicitly requested preview."""
        raise NotImplementedError


class GraphOutlookClient(OutlookClient):
    def __init__(
        self,
        token: Optional[str] = None,
        mailbox: str = "me",
        token_provider: Optional[ClientCredentialTokenProvider] = None,
        include_body: bool = True,
        folders: Optional[Iterable[str]] = None,
    ) -> None:
        self._static_token = token or os.environ.get("MS_GRAPH_TOKEN", "")
        self.token_provider = token_provider
        if not self._static_token and self.token_provider is None:
            self.token_provider = ClientCredentialTokenProvider.from_environment()
        self.mailbox = mailbox
        self.include_body = include_body
        self.folders = tuple(folders or ("inbox",))

    @property
    def mailbox_resource(self) -> str:
        if self.mailbox == "me":
            return "me"
        return "users/{}".format(urllib.parse.quote(self.mailbox, safe=""))

    @property
    def token(self) -> str:
        if self._static_token:
            return self._static_token
        if self.token_provider is None:
            raise ValueError("Microsoft Graph authentication is not configured")
        return self.token_provider.access_token()

    def _forget_token(self) -> bool:
        """Discard a cached access token so the next call mints a fresh one.

        A long-lived process can hold a token the provider still believes is
        valid while Microsoft has already expired it — the cache is keyed on an
        elapsed-time estimate, and any under-count (a suspended machine, a clock
        adjustment) makes it optimistic. The dashboard is exactly such a process,
        and the symptom is a preview that fails until the service is restarted.
        Rather than trusting the estimate, treat a 401 as authoritative.
        """
        if self._static_token or self.token_provider is None:
            return False
        self.token_provider.invalidate()
        return True

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = path if path.startswith("http") else "{}/{}".format(GRAPH_BASE, path.lstrip("/"))
        data = json.dumps(payload).encode("utf-8") if payload is not None else None

        def attempt() -> Dict[str, Any]:
            request = urllib.request.Request(
                url,
                data=data,
                method=method,
                headers={"Authorization": "Bearer {}".format(self.token), "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                content = response.read().decode("utf-8")
                return json.loads(content) if content else {}

        try:
            return attempt()
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and self._forget_token():
                try:
                    return attempt()
                except urllib.error.HTTPError as retry_exc:
                    exc = retry_exc
            if exc.code == 410:
                detail = _graph_error_detail(exc.read().decode("utf-8", errors="replace"))
                raise SyncCursorExpired(detail) from exc
            detail = _graph_error_detail(exc.read().decode("utf-8", errors="replace"))
            raise RuntimeError("Graph {} request failed: {} {}".format(method, exc.code, detail)) from exc

    def _request_bytes(self, method: str, path: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("Attachment byte limit must be positive")
        url = path if path.startswith("http") else "{}/{}".format(GRAPH_BASE, path.lstrip("/"))

        def attempt() -> bytes:
            request = urllib.request.Request(
                url,
                method=method,
                headers={"Authorization": "Bearer {}".format(self.token), "Accept": "application/octet-stream"},
            )
            with urllib.request.urlopen(request, timeout=45) as response:
                content = response.read(max_bytes + 1)
                if len(content) > max_bytes:
                    raise ValueError("Graph attachment exceeded the configured preview size limit")
                return content

        try:
            return attempt()
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and self._forget_token():
                try:
                    return attempt()
                except urllib.error.HTTPError as retry_exc:
                    exc = retry_exc
            detail = _graph_error_detail(exc.read(4096).decode("utf-8", errors="replace"))
            raise RuntimeError("Graph attachment content request failed: {} {}".format(exc.code, detail)) from exc

    def list_messages(self, limit: int = 100) -> List[EmailMessage]:
        page_size = min(max(limit, 1), 500)
        select = self._message_select()
        items: List[Dict[str, Any]] = []
        for folder in self.folders:
            folder_items: List[Dict[str, Any]] = []
            order_field = "sentDateTime" if folder.lower() == "sentitems" else "receivedDateTime"
            params = urllib.parse.urlencode({"$top": page_size, "$orderby": "{} desc".format(order_field), "$select": select})
            next_path = "/{}/mailFolders/{}/messages?{}".format(
                self.mailbox_resource, urllib.parse.quote(folder, safe=""), params
            )
            while next_path and len(folder_items) < limit:
                data = self._request("GET", next_path)
                values = data.get("value", [])
                if not isinstance(values, list):
                    raise RuntimeError("Graph messages response did not contain a list")
                remaining = limit - len(folder_items)
                for value in values[:remaining]:
                    annotated = dict(value)
                    annotated["_mailops_folder"] = folder.lower()
                    folder_items.append(annotated)
                next_link = data.get("@odata.nextLink", "")
                next_path = str(next_link) if next_link and len(folder_items) < limit else ""
            items.extend(folder_items)
        return [EmailMessage.from_graph(item) for item in items]

    def _message_select(self) -> str:
        fields = [
            "id", "subject", "from", "toRecipients", "receivedDateTime", "bodyPreview",
            "sentDateTime", "conversationId", "internetMessageId", "categories", "webLink", "isRead", "hasAttachments",
        ]
        if self.include_body:
            fields.append("body")
        return ",".join(fields)

    def list_message_changes(
        self, cursor: str = "", folder: str = "inbox", limit: int = 100,
    ) -> MessageSyncPage:
        """Read one Graph delta page without mutating Outlook.

        The cursor is an opaque ``@odata.nextLink``/``@odata.deltaLink``.
        Keeping it opaque lets Microsoft change token encoding without a
        database migration and makes retries idempotent.
        """
        page_size = min(max(limit, 1), 500)
        if cursor:
            next_path = cursor
        else:
            params = urllib.parse.urlencode({
                "$top": page_size,
                "$select": self._message_select(),
            })
            next_path = "/{}/mailFolders/{}/messages/delta?{}".format(
                self.mailbox_resource, urllib.parse.quote(folder, safe=""), params,
            )

        values: List[EmailMessage] = []
        removed: List[str] = []
        while next_path:
            data = self._request("GET", next_path)
            raw_values = data.get("value", [])
            if not isinstance(raw_values, list):
                raise RuntimeError("Graph delta response did not contain a list")
            for value in raw_values:
                if not isinstance(value, dict):
                    continue
                message_id = str(value.get("id") or "")
                if not message_id:
                    continue
                if value.get("@removed") is not None:
                    removed.append(message_id)
                    continue
                annotated = dict(value)
                annotated["_mailops_folder"] = folder.lower()
                values.append(EmailMessage.from_graph(annotated))
            next_link = str(data.get("@odata.nextLink") or "")
            delta_link = str(data.get("@odata.deltaLink") or "")
            if next_link:
                # A single provider page is the unit committed by the sync
                # service.  This preserves a retryable cursor and avoids
                # dropping a page if processing fails after this response.
                return MessageSyncPage(
                    messages=values, removed_ids=removed, next_cursor=next_link,
                    has_more=True, folder=folder,
                )
            return MessageSyncPage(
                messages=values, removed_ids=removed, next_cursor=delta_link,
                has_more=False, folder=folder,
            )
        return MessageSyncPage(folder=folder)

    def set_categories(self, message_id: str, categories: List[str]) -> None:
        self._request("PATCH", "/{}/messages/{}".format(self.mailbox_resource, urllib.parse.quote(message_id, safe="")), {"categories": categories})

    def create_reply_draft(self, proposal: DraftProposal) -> str:
        path = "/{}/messages/{}/createReply".format(self.mailbox_resource, urllib.parse.quote(proposal.message_id, safe=""))
        draft = self._request("POST", path, {})
        draft_id = str(draft.get("id", ""))
        if not draft_id:
            raise RuntimeError("Graph did not return a reply draft id")
        self._request(
            "PATCH",
            "/{}/messages/{}".format(self.mailbox_resource, urllib.parse.quote(draft_id, safe="")),
            {"body": {"contentType": "Text", "content": proposal.body}},
        )
        return draft_id

    def move_message(self, message_id: str, destination_id: str) -> None:
        self._request(
            "POST",
            "/{}/messages/{}/move".format(self.mailbox_resource, urllib.parse.quote(message_id, safe="")),
            {"destinationId": destination_id},
        )

    def provision_rule(self, definition: Dict[str, Any]) -> str:
        result = self._request("POST", "/{}/mailFolders/inbox/messageRules".format(self.mailbox_resource), definition)
        return str(result.get("id", ""))

    def get_message_sender(self, message_id: str) -> EmailAddress:
        """The From header of one stored message, for display-name backfill.

        The local store kept only the address for historic mail, so the name has
        to come from Graph once. One request per message, smallest field set.
        """
        payload = self._request(
            "GET",
            "{}/messages/{}?$select=from,sender".format(
                self.mailbox_resource, urllib.parse.quote(message_id, safe="")
            ),
        )
        return EmailAddress.from_graph(payload.get("from") or payload.get("sender") or {})

    def list_attachments(self, message_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("Attachment page limit must be between 1 and 1000")
        # contentId is a fileAttachment subtype property. Selecting it from the
        # base attachment collection makes Graph reject the entire request.
        fields = "id,name,contentType,size,isInline,lastModifiedDateTime"
        params = urllib.parse.urlencode({"$top": min(limit, 500), "$select": fields})
        next_path = "/{}/messages/{}/attachments?{}".format(
            self.mailbox_resource, urllib.parse.quote(message_id, safe=""), params,
        )
        items: List[Dict[str, Any]] = []
        while next_path and len(items) < limit:
            data = self._request("GET", next_path)
            values = data.get("value", [])
            if not isinstance(values, list):
                raise RuntimeError("Graph attachments response did not contain a list")
            for value in values[:limit - len(items)]:
                if not isinstance(value, dict):
                    continue
                clean = {key: item for key, item in value.items() if key != "contentBytes"}
                items.append(clean)
            next_link = data.get("@odata.nextLink", "")
            next_path = str(next_link) if next_link and len(items) < limit else ""
        return items

    def get_attachment_content(self, message_id: str, attachment_id: str, max_bytes: int) -> bytes:
        path = "/{}/messages/{}/attachments/{}/$value".format(
            self.mailbox_resource,
            urllib.parse.quote(message_id, safe=""),
            urllib.parse.quote(attachment_id, safe=""),
        )
        return self._request_bytes("GET", path, max_bytes)


class FixtureOutlookClient(OutlookClient):
    def __init__(
        self,
        messages: Iterable[Dict[str, Any]],
        attachments: Optional[Dict[str, Iterable[Dict[str, Any]]]] = None,
    ) -> None:
        self.raw: Dict[str, Dict[str, Any]] = {str(item["id"]): deepcopy(item) for item in messages}
        self.attachments: Dict[str, List[Dict[str, Any]]] = {
            str(message_id): [deepcopy(item) for item in values]
            for message_id, values in (attachments or {}).items()
        }
        self.drafts: List[Dict[str, Any]] = []
        self.moves: List[Dict[str, str]] = []
        self.rules: List[Dict[str, Any]] = []

    def list_messages(self, limit: int = 100) -> List[EmailMessage]:
        items = sorted(self.raw.values(), key=lambda value: value.get("receivedDateTime", ""), reverse=True)
        return [EmailMessage.from_graph(item) for item in items[:limit]]

    def list_message_changes(
        self, cursor: str = "", folder: str = "inbox", limit: int = 100,
    ) -> MessageSyncPage:
        values = [
            value for value in self.raw.values()
            if str(value.get("_mailops_folder") or "inbox").lower() == folder.lower()
        ]
        values.sort(key=lambda value: value.get("receivedDateTime", ""), reverse=True)
        marker = "fixture:{}:".format(folder.lower())
        offset = 0
        if cursor:
            if not cursor.startswith(marker):
                raise RuntimeError("Fixture cursor does not belong to {}".format(folder))
            position = cursor[len(marker):]
            if position == "complete":
                return MessageSyncPage(next_cursor=cursor, folder=folder)
            try:
                offset = int(position)
            except ValueError as exc:
                raise RuntimeError("Fixture cursor is invalid") from exc
            if offset < 0:
                raise RuntimeError("Fixture cursor is invalid")
        page_size = max(limit, 1)
        batch = values[offset:offset + page_size]
        next_offset = offset + len(batch)
        has_more = next_offset < len(values)
        return MessageSyncPage(
            messages=[EmailMessage.from_graph(value) for value in batch],
            next_cursor=marker + (str(next_offset) if has_more else "complete"),
            has_more=has_more,
            folder=folder,
        )

    def set_categories(self, message_id: str, categories: List[str]) -> None:
        if message_id in self.raw:
            self.raw[message_id]["categories"] = list(categories)

    def create_reply_draft(self, proposal: DraftProposal) -> str:
        draft_id = "draft-{}".format(len(self.drafts) + 1)
        self.drafts.append({"id": draft_id, "message_id": proposal.message_id, "body": proposal.body})
        return draft_id

    def move_message(self, message_id: str, destination_id: str) -> None:
        self.moves.append({"message_id": message_id, "destination_id": destination_id})

    def provision_rule(self, definition: Dict[str, Any]) -> str:
        rule_id = "rule-{}".format(len(self.rules) + 1)
        self.rules.append({"id": rule_id, "definition": deepcopy(definition)})
        return rule_id

    def list_attachments(self, message_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        values = self.attachments.get(message_id, [])[:limit]
        return [
            {key: deepcopy(item) for key, item in value.items() if key not in {"contentBytes", "_content"}}
            for value in values
        ]

    def get_attachment_content(self, message_id: str, attachment_id: str, max_bytes: int) -> bytes:
        value = next(
            (item for item in self.attachments.get(message_id, []) if str(item.get("id")) == attachment_id),
            None,
        )
        if value is None:
            raise ValueError("Fixture attachment was not found")
        raw = value.get("_content", value.get("contentBytes", b""))
        content = raw if isinstance(raw, bytes) else base64.b64decode(str(raw), validate=True)
        if len(content) > max_bytes:
            raise ValueError("Fixture attachment exceeded the configured preview size limit")
        return content
