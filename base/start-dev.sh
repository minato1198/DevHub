#!/usr/bin/env bash
set -euo pipefail

: "${OPENCODE_PASSWORD:?OPENCODE_PASSWORD is required}"

mkdir -p "$HOME/.config/opencode"

# The workspace is a project: keep it a git repository with a commit identity so
# the agent can commit without git asking who it is.
if [ ! -d "$HOME/workspace/.git" ]; then
  git init -q --initial-branch=main "$HOME/workspace" || true
fi
if [ -z "$(git config --global user.name || true)" ] || [ -z "$(git config --global user.email || true)" ]; then
  git config --global user.name "${DEVHUB_USERNAME:-dev}"
  git config --global user.email "${DEVHUB_USERNAME:-dev}@devhub.local"
fi
git config --global init.defaultBranch main

python3 /usr/local/lib/devhub/configure.py

cd "$HOME/workspace"

exec opencode serve --hostname 0.0.0.0 --port 4096 --service
