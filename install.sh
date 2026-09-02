#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -f "$SCRIPT_DIR/install.py" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
  exec python3 "$SCRIPT_DIR/install.py" "$@"
fi

DATA_HOME=${MAILOPS_HOME:-$(python3 -c 'import os,sys; from pathlib import Path; print(Path.home()/"Library"/"Application Support"/"CompanyMailOps" if sys.platform=="darwin" else Path(os.environ.get("XDG_DATA_HOME", Path.home()/".local"/"share"))/"company-mailops")')}
RUNTIME="$DATA_HOME/runtime"
python3 -m venv "$RUNTIME"
PYTHON="$RUNTIME/bin/python"
"$PYTHON" -m pip install --upgrade "${MAILOPS_PACKAGE:-velora-mailops}"
exec "$PYTHON" -m velora_mailops.installation install "$@"
