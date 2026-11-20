import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from velora_mailops.cli import main as cli_main
from velora_mailops.database import StateStore
from velora_mailops.mail_sync import MailSyncService
from velora_mailops.models import EmailAddress, EmailMessage, MessageSyncPage
from velora_mailops.outlook import GraphOutlookClient, SyncCursorExpired
from velora_mailops.google_connectors import GmailClient


def message(message_id: str, folder: str = "inbox") -> EmailMessage:
    return EmailMessage(
        id=message_id,
        subject="Please review {}".format(message_id),
        sender=EmailAddress("sender@example.com", "Sender"),
        received_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        body_preview="Please review this request.",
        conversation_id="conversation-{}".format(message_id),
        source_folder=folder,
    )


class FakeProvider:
    def __init__(self, callback):
        self.callback = callback
        self.calls = []

    def list_message_changes(self, cursor="", folder="inbox", limit=100):
        self.calls.append((cursor, folder, limit))
        return self.callback(cursor, folder, limit)


class FakeEngine:
    def __init__(self, provider, fail=False):
        self.outlook = provider
        self.fail = fail
        self.calls = []

    def run(self, messages=None, options=None):
        self.calls.append(list(messages or []))
        if self.fail:
            raise RuntimeError("page processing failed")
        return []


class MailSyncServiceTests(unittest.TestCase):
    def service(self, provider, engine=None):
        directory = tempfile.TemporaryDirectory(prefix="mail-sync-test-")
        self.addCleanup(directory.cleanup)
        state = StateStore(str(Path(directory.name) / "mailops.db"))
        engine = engine or FakeEngine(provider)
        return state, MailSyncService(state, engine, "acme", "outlook", "box@example.com"), engine

    def test_failed_page_does_not_advance_cursor(self):
        provider = FakeProvider(lambda *_: MessageSyncPage(
            messages=[message("m1")], next_cursor="cursor-1", folder="inbox",
        ))
        engine = FakeEngine(provider, fail=True)
        state, service, _ = self.service(provider, engine)

        result = service.sync(folders=("inbox",))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "")
        run = state.rows("SELECT status,cursor_after FROM mail_sync_runs")[0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["cursor_after"], "")

    def test_expired_cursor_restarts_one_bootstrap(self):
        def changes(cursor, *_):
            if cursor == "stale":
                raise SyncCursorExpired("expired")
            return MessageSyncPage(messages=[message("m1")], next_cursor="fresh", folder="inbox")

        provider = FakeProvider(changes)
        state, service, _ = self.service(provider)
        state.set_sync_cursor(service.cursor_key("inbox"), "stale")

        result = service.sync(folders=("inbox",))

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["folders"][0]["cursor_resets"], 1)
        self.assertEqual(provider.calls, [("stale", "inbox", 100), ("", "inbox", 100)])
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "fresh")

    def test_missing_provider_cursor_is_partial_and_retried(self):
        provider = FakeProvider(lambda *_: MessageSyncPage(
            messages=[message("m1")], folder="inbox",
        ))
        state, service, engine = self.service(provider)

        result = service.sync(folders=("inbox",))

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["processed"], 1)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "")
        self.assertIn("no continuation cursor", result["warnings"][0])
        self.assertEqual(state.rows("SELECT status FROM mail_sync_runs")[0]["status"], "partial")

    def test_empty_delta_may_reuse_the_existing_cursor(self):
        provider = FakeProvider(lambda cursor, *_: MessageSyncPage(
            next_cursor=cursor or "first", folder="inbox",
        ))
        state, service, _ = self.service(provider)

        first = service.sync(folders=("inbox",))
        second = service.sync(folders=("inbox",))

        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["processed"], 0)
        self.assertEqual(len(state.rows("SELECT * FROM mail_sync_runs WHERE status='succeeded'")), 2)

    def test_tombstones_and_status_never_expose_provider_tokens(self):
        raw_cursor = "https://graph.microsoft.com/delta?$skiptoken=super-secret"
        provider = FakeProvider(lambda *_: MessageSyncPage(
            removed_ids=["deleted-message"], next_cursor=raw_cursor, folder="inbox",
        ))
        state, service, _ = self.service(provider)

        result = service.sync(folders=("inbox",))
        status = service.status()

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(state.rows("SELECT provider_message_id FROM mail_message_tombstones")[0]["provider_message_id"], "deleted-message")
        serialized = json.dumps(status)
        self.assertNotIn("super-secret", serialized)
        self.assertEqual(status["runs"][0]["cursor_after"], result["folders"][0]["cursor_after"])


class ProviderPaginationTests(unittest.TestCase):
    @staticmethod
    def graph_message(message_id):
        return {
            "id": message_id,
            "subject": "Subject " + message_id,
            "receivedDateTime": "2026-09-01T12:00:00Z",
            "from": {"emailAddress": {"address": "sender@example.com", "name": "Sender"}},
            "isRead": False,
        }

    def test_graph_delta_returns_one_page_and_preserves_opaque_links(self):
        next_link = "https://graph.microsoft.com/v1.0/me/messages/delta?$skiptoken=secret-page"
        delta_link = "https://graph.microsoft.com/v1.0/me/messages/delta?$deltatoken=secret-delta"
        responses = {
            "first": {"value": [self.graph_message("m1")], "@odata.nextLink": next_link},
            next_link: {"value": [{"id": "deleted", "@removed": {"reason": "deleted"}}], "@odata.deltaLink": delta_link},
        }
        client = GraphOutlookClient(token="token")
        calls = []

        def request(method, path):
            calls.append((method, path))
            return responses["first"] if path.startswith("/me/mailFolders/inbox/messages/delta?") else responses[path]

        client._request = request
        first = client.list_message_changes(folder="inbox", limit=1)
        second = client.list_message_changes(cursor=first.next_cursor, folder="inbox", limit=1)

        self.assertEqual(first.next_cursor, next_link)
        self.assertTrue(first.has_more)
        self.assertEqual([item.id for item in first.messages], ["m1"])
        self.assertEqual(second.next_cursor, delta_link)
        self.assertEqual(second.removed_ids, ["deleted"])
        self.assertEqual(len(calls), 2)

    def test_gmail_bootstrap_and_history_pages_are_explicit(self):
        raw = {
            "payload": {"headers": [
                {"name": "From", "value": "Sender <sender@example.com>"},
                {"name": "Subject", "value": "Subject"},
                {"name": "Date", "value": "Tue, 01 Sep 2026 12:00:00 +0000"},
            ]},
            "labelIds": ["INBOX"], "threadId": "thread", "snippet": "snippet",
        }

        class API:
            def __init__(self):
                self.calls = []

            def request(self, method, url):
                self.calls.append(url)
                if url.endswith("/profile"):
                    return {"historyId": "h1"}
                if "/history?" in url:
                    query = parse_qs(urlparse(url).query)
                    if query.get("pageToken"):
                        return {"history": [{"messagesDeleted": [{"message": {"id": "deleted"}}]}], "historyId": "h3"}
                    return {
                        "history": [{"messagesAdded": [{"message": {"id": "h-message"}}]}],
                        "nextPageToken": "history-page-2", "historyId": "h2",
                    }
                if "/messages?" in url:
                    query = parse_qs(urlparse(url).query)
                    if query.get("pageToken"):
                        return {"messages": [{"id": "bootstrap-2"}]}
                    return {"messages": [{"id": "bootstrap-1"}], "nextPageToken": "bootstrap-page-2"}
                if "/messages/" in url:
                    return dict(raw, id=url.split("/messages/", 1)[1].split("?", 1)[0])
                raise AssertionError(url)

        api = API()
        client = GmailClient.__new__(GmailClient)
        client.api = api
        client.include_body = False
        client.folders = ("inbox",)

        bootstrap_page = client.list_message_changes(folder="inbox", limit=1)
        bootstrap_cursor = json.loads(bootstrap_page.next_cursor)
        final_bootstrap_page = client.list_message_changes(
            cursor=bootstrap_page.next_cursor, folder="inbox", limit=1,
        )
        history_page = client.list_message_changes(cursor="h1", folder="inbox", limit=1)
        history_cursor = json.loads(history_page.next_cursor)
        final_history_page = client.list_message_changes(
            cursor=history_page.next_cursor, folder="inbox", limit=1,
        )

        self.assertTrue(bootstrap_page.has_more)
        self.assertEqual(bootstrap_cursor, {"mode": "bootstrap", "history_id": "h1", "page_token": "bootstrap-page-2"})
        self.assertEqual([item.id for item in final_bootstrap_page.messages], ["bootstrap-2"])
        self.assertEqual(final_bootstrap_page.next_cursor, "h1")
        self.assertTrue(history_page.has_more)
        self.assertEqual(history_cursor, {"mode": "history", "history_id": "h1", "page_token": "history-page-2"})
        self.assertEqual(final_history_page.removed_ids, ["deleted"])
        self.assertEqual(final_history_page.next_cursor, "h3")

    def test_gmail_history_404_is_cursor_expired(self):
        class API:
            def request(self, method, url):
                raise urllib.error.HTTPError(url, 404, "expired", {}, io.BytesIO(b""))

        client = GmailClient.__new__(GmailClient)
        client.api = API()
        client.include_body = False
        client.folders = ("inbox",)
        with self.assertRaises(SyncCursorExpired):
            client.list_message_changes(cursor="old-history-id", folder="inbox")


class MigrationAndCLITests(unittest.TestCase):
    def test_v11_database_receives_mail_sync_migration(self):
        with tempfile.TemporaryDirectory(prefix="mail-migration-test-") as directory:
            path = Path(directory) / "mailops.db"
            StateStore(str(path))
            with sqlite3.connect(str(path)) as connection:
                connection.execute("DELETE FROM schema_migrations WHERE version=12")
                connection.execute("PRAGMA user_version=11")
            migrated = StateStore(str(path))
            with migrated.connect() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()}
            self.assertEqual(version, 12)
            self.assertTrue(migrated.rows("SELECT name FROM sqlite_master WHERE type='table' AND name='mail_sync_runs'"))
            self.assertIn("is_read", columns)

    def test_cli_status_is_a_json_envelope(self):
        with tempfile.TemporaryDirectory(prefix="mail-cli-test-") as directory:
            path = str(Path(directory) / "mailops.db")
            StateStore(path)
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli_main(["--db", path, "--company", "acme", "mail-sync-status"])
            value = json.loads(output.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(value["schema_version"], 1)
            self.assertEqual(value["company_id"], "acme")
            self.assertIn("cursors", value)
            self.assertIn("runs", value)


if __name__ == "__main__":
    unittest.main()
