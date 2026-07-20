from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import List, Optional

from .database import StateStore


def migrate(database: str, backup: str = "") -> dict:
    source_path = Path(database).expanduser().resolve()
    if not source_path.is_file():
        raise ValueError("MailOps database does not exist")
    backup_path = Path(backup).expanduser().resolve() if backup else None
    if backup_path:
        if backup_path.exists():
            raise ValueError("Backup path already exists")
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(str(source_path))
        destination = sqlite3.connect(str(backup_path))
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        backup_path.chmod(0o600)
    state = StateStore(str(source_path))
    integrity = state.rows("PRAGMA integrity_check")
    result = next(iter(integrity[0].values())) if integrity else "missing"
    if result != "ok":
        raise RuntimeError("SQLite integrity check failed: {}".format(result))
    return {
        "database": str(source_path),
        "backup": str(backup_path) if backup_path else "",
        "integrity": result,
        "schema_versions": state.schema_versions(),
    }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Back up and apply MailOps schema migrations")
    result.add_argument("--db", required=True)
    result.add_argument("--backup", default="")
    return result


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    print(json.dumps(migrate(args.db, args.backup), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
