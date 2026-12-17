#!/usr/bin/env bash
# End-to-end smoke test for the DevHub portal (run inside WSL).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8090}"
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
grep -q 'name="csrf"' "$TMP/login.html" || { echo "login form has no CSRF token" >&2; exit 1; }
curl -fsS -c "$TMP/admin.jar" -b "$TMP/admin.jar" \
  -d "csrf=$(csrf "$TMP/login.html")" \
  -d "username=${ADMIN_USER}" -d "password=${ADMIN_PASSWORD}" \
  "$BASE/login" -o /dev/null -w 'login status %{http_code}\n'

say "reject a login without the CSRF token"
code="$(curl -sS -o /dev/null -w '%{http_code}' -b "$TMP/admin.jar" \
  -d "csrf=wrong" -d "username=${ADMIN_USER}" -d "password=${ADMIN_PASSWORD}" "$BASE/login")"
[ "$code" = 400 ] || { echo "expected 400 for a bad CSRF token, got $code" >&2; exit 1; }
echo "CSRF enforced on login"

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
curl -fsS -c "$TMP/user.jar" "$BASE/login" -o "$TMP/user-login.html"
curl -fsS -c "$TMP/user.jar" -b "$TMP/user.jar" \
  -d "csrf=$(csrf "$TMP/user-login.html")" \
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

say "open workspace session"
curl -sS -b "$TMP/user.jar" "$BASE/workspace/pair" -o "$TMP/pair.out" -D "$TMP/pair.headers" \
  -w 'pair status %{http_code}\n'
SESSION_URL="$(grep -i '^location:' "$TMP/pair.headers" | tail -1 | sed -E 's/^[Ll]ocation: *//' | tr -d '\r')"
OC_COOKIE="$(grep -i '^set-cookie:' "$TMP/pair.headers" | tail -1 | sed -E 's/^[Ss]et-cookie: *([^;]+).*/\1/' | tr -d '\r')"
[ -n "$SESSION_URL" ] || { echo "pair did not redirect to a session URL" >&2; exit 1; }
SESSION_ID="$(sed -E 's/.*[?&]session=([^&#]+).*/\1/' <<<"$SESSION_URL")"
case "$SESSION_URL" in
  *"#pair="*|*"#token="*)
    # OpenCode 2.6+: the browser exchanges the one-time fragment for a token.
    echo "session: ${SESSION_ID}  pairing: #fragment"
    ;;
  *)
    [ -n "$OC_COOKIE" ] || { echo "pair did not set an OpenCode session cookie" >&2; exit 1; }
    SESSION_ID="${SESSION_URL##*/}"
    echo "session: ${SESSION_ID}  cookie: ${OC_COOKIE%%=*}"
    ;;
esac
# WSL cannot hairpin the LAN address, so reach the same published port on loopback.
BASE_URL="$(sed -E 's#(https?://[^/]+).*#\1#' <<<"$SESSION_URL")"
LOOPBACK_BASE="$(sed -E 's#^https?://[^/:]+(:[0-9]+)#http://127.0.0.1\1#' <<<"$BASE_URL")"
if [ -n "$OC_COOKIE" ]; then
  curl -sS -m 20 -H 'Accept: text/html' -A 'Mozilla/5.0' -b "$OC_COOKIE" \
    "$LOOPBACK_BASE/?session=${SESSION_ID}" -o "$TMP/oc.html" -w 'opencode status %{http_code}\n'
else
  curl -sS -m 20 -H 'Accept: text/html' -A 'Mozilla/5.0' \
    "$LOOPBACK_BASE/?session=${SESSION_ID}" -o "$TMP/oc.html" -w 'opencode status %{http_code}\n'
fi
grep -qi 'opencode' "$TMP/oc.html"
docker exec -u dev "devhub-ws-${TEST_USER}" opencode api GET "/api/session/${SESSION_ID}" \
  | grep -q '/home/dev/workspace' \
  || { echo "the session is not rooted at /home/dev/workspace" >&2; exit 1; }
echo "workspace session OK"

say "spoofed Host header cannot redirect pairing"
curl -sS -b "$TMP/user.jar" -H 'Host: spoofed.example.com' "$BASE/workspace/pair" \
  -o "$TMP/spoof.html" -D "$TMP/spoof.h" -w 'spoofed host status %{http_code}\n'
if grep -qi 'spoofed\.example\.com' "$TMP/spoof.h" "$TMP/spoof.html"; then
  echo "the spoofed Host header reached the pairing target" >&2
  exit 1
fi
echo "pairing target stayed on the declared host"
