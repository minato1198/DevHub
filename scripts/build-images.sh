#!/usr/bin/env bash
# Build the base image and every template image inside the devhub distro.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Files are edited on Windows; make sure Docker never sees CRLF in scripts.
find base templates workspace -type f \( -name '*.sh' -o -name '*.py' -o -name '*.json' -o -name 'Dockerfile' -o -name 'Makefile' -o -name 'devhub-port' \) \
  -exec sed -i 's/\r$//' {} +

echo "==> building devhub/base:latest"
docker build -t devhub/base:latest base

for dir in templates/*/; do
  [ -f "${dir}Dockerfile" ] || continue
  id="$(basename "$dir")"
  image="devhub/${id}:latest"
  if [ -f "${dir}template.json" ]; then
    image="$(python3 - "$dir/template.json" "$id" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    data = {}
print(data.get("image") or f"devhub/{sys.argv[2]}:latest")
PY
)"
  fi
  echo "==> building ${image}"
  docker build -t "$image" "$dir"
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    echo "build failed for ${image}" >&2
    exit 1
  fi
done

echo "==> building devhub/workspace:latest"
docker build -f workspace/Dockerfile -t devhub/workspace:latest .
if ! docker image inspect devhub/workspace:latest >/dev/null 2>&1; then
  echo "build failed for devhub/workspace:latest" >&2
  exit 1
fi

docker image ls --filter reference='devhub/*' --format 'table {{.Repository}}:{{.Tag}}\t{{.Size}}'
