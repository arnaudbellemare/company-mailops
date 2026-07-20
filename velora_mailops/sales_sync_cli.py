from __future__ import annotations

import argparse
import json
import os
from typing import List, Optional

from .crm_mcp import DEFAULT_MANIFEST
from .database import StateStore
from .sales_sync import SalesSyncService


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description="Run tenant-scoped CRM sales synchronization")
    value.add_argument("--db", default=os.environ.get("MAILOPS_DB", "var/mailops.db"))
    value.add_argument("--company", default=os.environ.get("MAILOPS_COMPANY_ID", "gestion-velora"))
    value.add_argument("--crm-manifest", default=os.environ.get("MAILOPS_CRM_MANIFEST", DEFAULT_MANIFEST))
    commands = value.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report")
    report.add_argument("--provider", default="")
    pull = commands.add_parser("pull")
    pull.add_argument("--provider", required=True)
    pull.add_argument("--entity", required=True)
    pull.add_argument("--limit", type=int, default=100)
    retry = commands.add_parser("retry")
    retry.add_argument("--operation", required=True)
    retry.add_argument("--approval", default="")
    conflicts = commands.add_parser("conflicts")
    conflicts.add_argument("--provider", default="")
    return value


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    service = SalesSyncService(StateStore(args.db), args.company, args.crm_manifest)
    if args.command == "report":
        result = service.report(args.provider)
    elif args.command == "pull":
        result = service.pull(args.provider, args.entity, args.limit)
    elif args.command == "retry":
        result = service.retry(args.operation, args.approval)
    else:
        clause = " AND provider_id=?" if args.provider else ""
        parameters = (args.company, args.provider) if args.provider else (args.company,)
        values = service.state.rows(
            """SELECT conflict_id,provider_id,entity_type,local_id,external_id,
            base_hash,local_hash,remote_hash,status,detected_at
            FROM sales_sync_conflicts WHERE company_id=?{} AND status='open'
            ORDER BY detected_at""".format(clause), parameters,
        )
        result = {"company_id": args.company, "conflicts": values}
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
