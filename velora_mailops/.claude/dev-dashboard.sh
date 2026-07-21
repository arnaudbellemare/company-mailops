#!/bin/zsh
# Dev instance of the MailOps dashboard: repo code, real database, its own port.
#
# The port is whatever the caller assigns: the preview harness passes PORT, and
# a bare run falls back to 8766 so this never lands on 8765, which belongs to the
# launchd service. Nothing here needs a fixed port — there is no OAuth callback,
# webhook, or CORS origin to match. The one port-sensitive piece is the Host
# header guard, and that is derived at runtime from whatever is actually bound.
# Lives under .claude because that directory is excluded from the deploy rsync.
set -eu

ROOT="${0:A:h:h:h}"
export PYTHONPATH="$ROOT"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# launch.json carries no environment block, so the Graph credentials are set
# here; without them the dashboard still starts, but document previews and
# thumbnails are disabled.
export MS_GRAPH_TENANT_ID="083236bf-8a33-410c-8ebf-d5bc09b53f12"
export MS_GRAPH_CLIENT_ID="8865e8b7-955e-463f-bc43-702d3efa4021"
export MS_GRAPH_MAILBOX="info@gestionvelora.com"

cd "$ROOT"
exec /usr/bin/python3 -m velora_mailops.kanban \
  --db "$HOME/Library/Application Support/GestionVeloraMailOps/var/mailops.db" \
  --workspace "$ROOT" \
  --host 127.0.0.1 \
  --port "${PORT:-${MAILOPS_DEV_PORT:-8766}}"
