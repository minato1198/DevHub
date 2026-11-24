#!/usr/bin/env bash
set -euo pipefail

: "${OPENCODE_PASSWORD:?OPENCODE_PASSWORD is required}"

mkdir -p "$HOME/.config/opencode"
python3 /usr/local/lib/devhub/configure.py

cd "$HOME/workspace"

exec opencode serve --hostname 0.0.0.0 --port 4096 --service
