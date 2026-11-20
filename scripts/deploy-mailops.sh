#!/bin/zsh
# Review is the default. Execution requires a separately approved digest and
# an interactive owner confirmation; this script never infers owner approval.
set -euo pipefail
JOBS=(sync daily weekly followups autopilots kanban backup retrieval-index funding obligations verification dispatch receiver-operations receiver-finance receiver-maintenance)
ROOT="${0:A:h:h}"
export PYTHONPATH="$ROOT"
exec /usr/bin/python3 "$ROOT/scripts/deploy-approved.py" "$@"
