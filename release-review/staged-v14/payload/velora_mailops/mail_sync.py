"""Cursor-based synchronization between an email provider and Company OS.

The provider owns mailbox state.  Company OS owns the normalized message,
case, task, approval, and audit state.  This service is the narrow boundary
between them: it consumes opaque provider cursors, processes each page, and
checkpoints only after the page has been handled successfully.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

from .database import StateStore
from .engine import EngineOptions, MailOperationsEngine
from .models import MessageSyncPage
from .outlook import OutlookClient, SyncCursorExpired


SCHEMA_VERSION = 1
DEFAULT_MAX_PAGES = 100


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cursor_fingerprint(value: str) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class MailSyncService:
    """Apply provider deltas to one company-scoped MailOps state store."""

    def __init__(
        self,
        state: StateStore,
        engine: Optional[MailOperationsEngine],
        company_id: str,
        provider: str,
        mailbox: str,
    ) -> None:
        self.state = state
        self.engine = engine
        self.company_id = company_id
        self.provider = (provider or "unknown").strip().lower()
        self.mailbox = (mailbox or "").strip().lower()

    def cursor_key(self, folder: str) -> str:
        parts = [self.company_id, self.provider, self.mailbox, folder.lower()]
        return "mail-sync:" + "/".join(quote(value, safe="") for value in parts)

    def sync(
        self,
        folders: Iterable[str] = ("inbox", "sentitems"),
        limit: int = 100,
        options: Optional[EngineOptions] = None,
        full: bool = False,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> Dict[str, Any]:
        """Synchronize each folder and return a stable, token-free report.

        ``full`` means a provider delta bootstrap, not destructive replacement:
        local messages and cases are retained and provider removals become
        tombstones.  Opaque cursors are intentionally fingerprinted in the
        response so a caller can diagnose progress without receiving a token.
        """
        if self.engine is None:
            raise RuntimeError("No configured email provider is available for mail sync")
        if limit < 1 or limit > 500:
            raise ValueError("Mail sync page size must be between 1 and 500")
        if max_pages < 1 or max_pages > 1000:
            raise ValueError("Mail sync max pages must be between 1 and 1000")
        selected = tuple(dict.fromkeys(str(folder).strip().lower() for folder in folders if str(folder).strip()))
        if not selected:
            raise ValueError("At least one mail folder is required")
        options = options or EngineOptions()
        started_at = _now().isoformat()
        folder_results: List[Dict[str, Any]] = []
        for folder in selected:
            folder_results.append(self._sync_folder(folder, limit, options, full, max_pages))
        failures = [item for item in folder_results if item["status"] == "failed"]
        partial = [item for item in folder_results if item["status"] == "partial"]
        status = "failed" if len(failures) == len(folder_results) else "partial" if failures or partial else "succeeded"
        return {
            "schema_version": SCHEMA_VERSION,
            "company_id": self.company_id,
            "provider": self.provider,
            "mailbox": self.mailbox,
            "status": status,
            "started_at": started_at,
            "completed_at": _now().isoformat(),
            "folders": folder_results,
            "fetched": sum(int(item["fetched"]) for item in folder_results),
            "processed": sum(int(item["processed"]) for item in folder_results),
            "removed": sum(int(item["removed"]) for item in folder_results),
            "warnings": [warning for item in folder_results for warning in item.get("warnings", [])],
        }

    def _sync_folder(
        self, folder: str, limit: int, options: EngineOptions,
        full: bool, max_pages: int,
    ) -> Dict[str, Any]:
        key = self.cursor_key(folder)
        if full:
            self.state.clear_sync_cursor(key)
        cursor = "" if full else self.state.get_sync_cursor(key)
        cursor_before = cursor
        run_id = "mail-sync-{}".format(uuid.uuid4().hex)
        self.state.start_mail_sync_run(
            run_id, self.company_id, self.provider, self.mailbox, folder, cursor_before,
        )
        fetched = 0
        processed = 0
        removed = 0
        pages = 0
        reset_count = 0
        warnings: List[str] = []
        try:
            while True:
                try:
                    page = self.engine.outlook.list_message_changes(
                        cursor=cursor, folder=folder, limit=limit,
                    )
                except SyncCursorExpired as exc:
                    if reset_count >= 1:
                        raise
                    reset_count += 1
                    self.state.clear_sync_cursor(key)
                    cursor = ""
                    warnings.append("{} cursor expired; delta bootstrap restarted".format(folder))
                    continue
                except NotImplementedError as exc:
                    raise RuntimeError(
                        "{} does not provide cursor-based mail sync; refusing a repeated full refresh".format(
                            self.provider
                        )
                    ) from exc

                if not isinstance(page, MessageSyncPage):
                    raise RuntimeError("Email provider returned an invalid sync page")
                if page.folder and page.folder.lower() != folder:
                    raise RuntimeError("Email provider returned the wrong folder")
                if page.warnings:
                    warnings.extend(str(item)[:500] for item in page.warnings)

                fetched += len(page.messages)
                removed += len(page.removed_ids)
                # The engine receives exactly this provider page. It does not
                # issue a second broad listing, so this page can be safely
                # checkpointed after successful processing.
                self.engine.run(messages=page.messages, options=options)
                processed += len(page.messages)
                self.state.record_mail_tombstones(
                    self.company_id, self.provider, self.mailbox, folder,
                    page.removed_ids, run_id,
                )
                pages += 1
                next_cursor = page.next_cursor or cursor
                unchanged_cursor = bool(page.next_cursor and page.next_cursor == cursor)
                if unchanged_cursor and (page.messages or page.removed_ids or page.has_more):
                    raise RuntimeError("Email provider returned an unchanged sync cursor")
                if page.next_cursor:
                    self.state.set_sync_cursor(key, page.next_cursor)
                    cursor = page.next_cursor
                self.state.checkpoint_mail_sync_run(
                    run_id, cursor, fetched, processed, removed, pages, reset_count,
                )
                if not page.next_cursor:
                    warnings.append(
                        "{} provider returned no continuation cursor; page was processed "
                        "but the folder remains partial and will be retried".format(folder)
                    )
                    self.state.finish_mail_sync_run(
                        run_id, "partial", cursor, fetched, processed, removed,
                        pages, reset_count, "provider returned no continuation cursor",
                    )
                    return self._folder_result(
                        folder, "partial", cursor_before, cursor, fetched, processed,
                        removed, pages, reset_count, warnings,
                    )
                if not page.has_more:
                    break
                if pages >= max_pages:
                    warnings.append("{} sync stopped at max_pages={}; run again to continue".format(folder, max_pages))
                    self.state.finish_mail_sync_run(
                        run_id, "partial", cursor, fetched, processed, removed,
                        pages, reset_count, "maximum page count reached",
                    )
                    return self._folder_result(
                        folder, "partial", cursor_before, cursor, fetched, processed,
                        removed, pages, reset_count, warnings,
                    )

            self.state.finish_mail_sync_run(
                run_id, "succeeded", cursor, fetched, processed, removed,
                pages, reset_count,
            )
            return self._folder_result(
                folder, "succeeded", cursor_before, cursor, fetched, processed,
                removed, pages, reset_count, warnings,
            )
        except Exception as exc:
            current_cursor = self.state.get_sync_cursor(key) or cursor
            detail = str(exc).strip()[:2000] or exc.__class__.__name__
            self.state.finish_mail_sync_run(
                run_id, "failed", current_cursor, fetched, processed, removed,
                pages, reset_count, detail,
            )
            return self._folder_result(
                folder, "failed", cursor_before, current_cursor, fetched,
                processed, removed, pages, reset_count, warnings + [detail],
            )

    @staticmethod
    def _folder_result(
        folder: str, status: str, cursor_before: str, cursor_after: str,
        fetched: int, processed: int, removed: int, pages: int,
        reset_count: int, warnings: List[str],
    ) -> Dict[str, Any]:
        return {
            "folder": folder,
            "status": status,
            "cursor_before": _cursor_fingerprint(cursor_before),
            "cursor_after": _cursor_fingerprint(cursor_after),
            "fetched": fetched,
            "processed": processed,
            "removed": removed,
            "pages": pages,
            "cursor_resets": reset_count,
            "warnings": list(dict.fromkeys(warnings)),
        }

    def status(self, limit: int = 20) -> Dict[str, Any]:
        """Return sync health without exposing opaque provider tokens."""
        if limit < 0 or limit > 1000:
            raise ValueError("Mail sync status limit must be between 0 and 1000")
        rows = self.state.mail_sync_status(self.company_id)
        cursors = []
        for row in rows:
            value = str(row.get("value") or "")
            cursors.append({
                "key": row["key"],
                "cursor": _cursor_fingerprint(value),
                "updated_at": row["updated_at"],
            })
        runs = self.state.rows(
            """SELECT run_id,provider,mailbox,folder,status,started_at,completed_at,
            cursor_before,cursor_after,fetched_count,processed_count,removed_count,
            pages,reset_count,error
            FROM mail_sync_runs WHERE company_id=? ORDER BY started_at DESC LIMIT ?""",
            (self.company_id, limit),
        )
        # Provider cursors can contain bearer-like continuation URLs or account
        # identifiers.  Status is intentionally diagnostic, never a way to
        # retrieve or replay a provider token.
        for row in runs:
            row["cursor_before"] = _cursor_fingerprint(str(row.pop("cursor_before") or ""))
            row["cursor_after"] = _cursor_fingerprint(str(row.pop("cursor_after") or ""))
        return {
            "schema_version": SCHEMA_VERSION,
            "company_id": self.company_id,
            "provider": self.provider,
            "mailbox": self.mailbox,
            "cursors": cursors,
            "runs": runs,
        }
