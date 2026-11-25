#!/usr/bin/env bash
set -euo pipefail

mkdir -p /home/dev/workspace /home/dev/projects

# Seed the persistent home volume with the template's starter project once.
# Template images carry /opt/starter; the common devhub/workspace image has
# none — the portal provisions each project directory instead (spec 13.5).
if [ ! -e /home/dev/workspace/.devhub-initialized ]; then
  if [ -d /opt/starter ]; then
    cp -a /opt/starter/. /home/dev/workspace/
    rm -rf /home/dev/workspace/.git
  fi
  touch /home/dev/workspace/.devhub-initialized
fi

chown -R dev:dev /home/dev

exec gosu dev /usr/local/bin/devhub-start-dev
