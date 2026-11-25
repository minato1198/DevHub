#!/usr/bin/env bash
set -euo pipefail

: "${OPENCODE_PASSWORD:?OPENCODE_PASSWORD is required}"

mkdir -p "$HOME/.config/opencode"

# Commit identity so the agent can commit without git asking who it is.
# (git init for each project directory happens in configure.py.)
if [ -z "$(git config --global user.name || true)" ] || [ -z "$(git config --global user.email || true)" ]; then
  git config --global user.name "${DEVHUB_USERNAME:-dev}"
  git config --global user.email "${DEVHUB_USERNAME:-dev}@devhub.local"
fi
git config --global init.defaultBranch main

python3 /usr/local/lib/devhub/configure.py

cd "$HOME/workspace"

exec opencode serve --hostname 0.0.0.0 --port 4096 --service
