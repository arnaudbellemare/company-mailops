"""Config-aware local dashboard entry point."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from .kanban import main as kanban_main
from .portable import AppPaths, load_config
from .portable_sync import sync_once


def _background_sync(config_path: Path, interval_seconds: int = 900) -> None:
    while True:
        try:
            sync_once(config_path)
        except Exception as exc:
            print("portable sync failed: {}: {}".format(type(exc).__name__, str(exc)[:300]), file=sys.stderr, flush=True)
        time.sleep(interval_seconds)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the configured Company MailOps dashboard")
    parser.add_argument("--config", default=os.environ.get("MAILOPS_CONFIG", ""))
    args = parser.parse_args(argv)
    config_path = Path(args.config) if args.config else AppPaths.discover().config
    config = load_config(config_path)
    if config.email_provider != "none":
        threading.Thread(target=_background_sync, args=(config_path,), name="mailops-provider-sync", daemon=True).start()
    original = sys.argv
    sys.argv = [original[0], "--config", str(config_path)]
    try:
        return kanban_main()
    finally:
        sys.argv = original


if __name__ == "__main__":
    raise SystemExit(main())
