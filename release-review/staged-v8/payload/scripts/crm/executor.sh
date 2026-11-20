#!/bin/zsh
set -eu
umask 077

ROOT="${0:A:h:h:h}"
export PYTHONPATH="$ROOT"
MANIFEST="${MAILOPS_CRM_MANIFEST:-$ROOT/config/crm-integrations.json}"
DB="${MAILOPS_DB:-$ROOT/var/mailops.db}"

if (( $# < 2 )); then
  echo "usage: executor.sh <integration-id> <tool-name> [approval-id]" >&2
  echo "Pass the exact JSON tool arguments on stdin." >&2
  exit 64
fi

INTEGRATION_ID="$1"
TOOL_NAME="$2"
APPROVAL_ID="${3:-}"

ARGS=(
  --db "$DB"
  crm-call
  --manifest "$MANIFEST"
  --integration "$INTEGRATION_ID"
  --tool "$TOOL_NAME"
  --arguments-stdin
)
if [[ -n "$APPROVAL_ID" ]]; then
  ARGS+=(--approval-id "$APPROVAL_ID")
fi

exec /usr/bin/python3 -m velora_mailops "${ARGS[@]}"
