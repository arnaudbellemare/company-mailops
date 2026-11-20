#!/bin/zsh
set -eu
umask 077

ROOT="${0:A:h:h:h}"
export PYTHONPATH="$ROOT"
MANIFEST="${MAILOPS_CRM_MANIFEST:-$ROOT/config/crm-integrations.json}"

exec /usr/bin/python3 -m velora_mailops.crm_mcp --manifest "$MANIFEST" "$@"
