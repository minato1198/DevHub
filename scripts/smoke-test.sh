#!/usr/bin/env bash
# End-to-end smoke test for the DevHub portal (run inside WSL).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
ENV_FILE="${ENV_FILE:-$(dirname "$0")/../.env}"
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-$(grep -m1 '^DEVHUB_ADMIN_PASSWORD=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '\r')}"
TEST_USER="${TEST_USER:-alice}"
TEST_PASSWORD="${TEST_PASSWORD:-alice-test-12345}"
TEMPLATE="${TEMPLATE:-react-vite-fastapi}"
if [ -z "$ADMIN_PASSWORD" ]; then
  echo "ADMIN_PASSWORD is empty. Set it, or put DEVHUB_ADMIN_PASSWORD in $ENV_FILE." >&2
  exit 1
fi
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say() { printf '\n== %s\n' "$*"; }
csrf() { grep -o 'name="csrf" value="[^"]*"' "$1" | head -1 | sed 's/.*value="//;s/"//'; }

say "health"
curl -fsS "$BASE/healthz"
echo

say "login as ${ADMIN_USER}"
curl -fsS -c "$TMP/admin.jar" "$BASE/login" -o "$TMP/login.html"
curl -fsS -c "$TMP/admin.jar" -b "$TMP/admin.jar" \
  -d "username=${ADMIN_USER}" -d "password=${ADMIN_PASSWORD}" \
  "$BASE/login" -o /dev/null -w 'login status %{http_code}\n'

say "dashboard"
curl -fsS -c "$TMP/admin.jar" -b "$TMP/admin.jar" "$BASE/" -o "$TMP/dash.html"
grep -q 'ワークスペース' "$TMP/dash.html"
grep -q 'name="csrf"' "$TMP/dash.html"
echo "dashboard OK"

say "create user ${TEST_USER}"
curl -fsS -c "$TMP/admin.jar" -b "$TMP/admin.jar" "$BASE/admin/users" -o "$TMP/users.html"
ACSRF="$(csrf "$TMP/users.html")"
curl -sS -c "$TMP/admin.jar" -b "$TMP/admin.jar" \
  -d "csrf=${ACSRF}" -d "username=${TEST_USER}" -d "display_name=Alice" \
  -d "password=${TEST_PASSWORD}" -d "template_id=${TEMPLATE}" \
  "$BASE/admin/users" -o /dev/null -w 'create status %{http_code}\n'
curl -fsS -c "$TMP/admin.jar" -b "$TMP/admin.jar" "$BASE/admin/users" -o "$TMP/users2.html"
grep -q "${TEST_USER}" "$TMP/users2.html"
echo "user listed"

say "login as ${TEST_USER}"
curl -fsS -c "$TMP/user.jar" "$BASE/login" -o /dev/null
curl -fsS -c "$TMP/user.jar" -b "$TMP/user.jar" \
  -d "username=${TEST_USER}" -d "password=${TEST_PASSWORD}" \
  "$BASE/login" -o /dev/null -w 'login status %{http_code}\n'
curl -fsS -c "$TMP/user.jar" -b "$TMP/user.jar" "$BASE/" -o "$TMP/user-dash.html"
UCSRF="$(csrf "$TMP/user-dash.html")"
grep -q "${TEST_USER}" "$TMP/user-dash.html"
echo "user dashboard OK"

say "start workspace"
curl -fsS -c "$TMP/user.jar" -b "$TMP/user.jar" \
  -d "csrf=${UCSRF}" "$BASE/workspace/start" -o /dev/null -w 'start status %{http_code}\n'

say "wait for OpenCode"
ready=0
for _ in $(seq 1 60); do
  body="$(curl -fsS -b "$TMP/user.jar" "$BASE/workspace/status")"
  echo "$body"
  if echo "$body" | grep -q '"ready":true'; then ready=1; break; fi
  sleep 2
done
[ "$ready" = 1 ] || { echo "workspace did not become ready" >&2; exit 1; }

say "pairing"
location="$(curl -sS -b "$TMP/user.jar" -o /dev/null -w '%{redirect_url}' "$BASE/workspace/pair")"
echo "pair redirect: ${location%%/auth/*}/auth/connect/***"
curl -sS -L -H 'Accept: text/html' -A 'Mozilla/5.0' \
  -c "$TMP/oc.jar" -b "$TMP/oc.jar" "$location" \
  -o "$TMP/oc.html" -w 'opencode status %{http_code}\n'
grep -qi 'opencode' "$TMP/oc.html"
echo "OpenCode web OK"
