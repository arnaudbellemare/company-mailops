"""Provider-neutral Inbox/Sent synchronization for portable installations."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .beads import MemoryTaskStore
from .company_os_records import drain_quietly
from .database import StateStore
from .engine import EngineOptions, MailOperationsEngine
from .mail_sync import MailSyncService
from .portable import AppPaths, load_config
from .provider_factory import email_client
from .rules import RuleEngine


def sync_once(config_path: Path, limit: int = 100) -> Dict[str, Any]:
    paths = AppPaths.discover(config_path.parent)
    try:
        return _sync_once(config_path, paths, limit)
    finally:
        # Company OS is the system of record: every cycle also drains the write-through
        # outbox. It never raises and never delays the mail sync's own result.
        drain_quietly(StateStore(str(paths.database)))


def _sync_once(config_path: Path, paths: AppPaths, limit: int) -> Dict[str, Any]:
    config = load_config(config_path)
    client = email_client(config, paths, folders=("inbox", "sentitems"))
    if client is None:
        return {"processed": 0, "provider": "none", "skipped": True}
    rules_path = Path(__file__).resolve().parent / "defaults" / "inbox-rules.json"
    tasks = MemoryTaskStore()
    engine = MailOperationsEngine(
        client, tasks, StateStore(str(paths.database)), RuleEngine(str(rules_path)),
        company_id=config.company_id,
    )
    result = MailSyncService(
        engine.state, engine, config.company_id, config.email_provider, config.mailbox,
    ).sync(
        folders=("inbox", "sentitems"),
        limit=limit,
        options=EngineOptions(),
    )
    result["attachment_sync"] = engine.last_attachment_sync
    return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Synchronize configured Inbox and Sent Items")
    parser.add_argument("--config", default=os.environ.get("MAILOPS_CONFIG", ""))
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    config_path = Path(args.config) if args.config else AppPaths.discover().config
    print(json.dumps(sync_once(config_path, args.limit), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
