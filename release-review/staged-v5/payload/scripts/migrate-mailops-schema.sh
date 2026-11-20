#!/bin/zsh
set -eu
umask 077

ROOT="${0:A:h:h}"
export PYTHONPATH="$ROOT"

exec /usr/bin/python3 -m velora_mailops.schema_migrate "$@"
