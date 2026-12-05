#!/usr/bin/env bash
# check-robots-google-parser.sh
#
# Validate that critical URLs remain crawlable by Googlebot, using
# Google's open-source robots.txt parser (github.com/google/robotstxt).
#
# Prerequisites:
#   - The `robots` binary built from github.com/google/robotstxt is
#     available on PATH, or its path is in $ROBOTS_BIN. See the README
#     for build instructions.
#
# Usage:
#   ./check-robots-google-parser.sh [path/to/robots.txt]
#
# If no path is given, defaults to public/robots.txt.
#
# The binary prints "user-agent '<agent>' with URI '<url>': ALLOWED"
# (or DISALLOWED) and exits 0 when the URL is allowed, 1 when it is
# disallowed, and anything else on a usage or read error. This script
# decides on the exit code.
#
# Keep the URL lists in sync with the Googlebot entries in
# tests/robots-tests.yaml (the pytest suite checks that they match).

set -uo pipefail

ROBOTS_FILE="${1:-public/robots.txt}"
ROBOTS_BIN="${ROBOTS_BIN:-robots}"

if [[ ! -f "$ROBOTS_FILE" ]]; then
  echo "FAIL: robots.txt not found at $ROBOTS_FILE"
  exit 2
fi

if ! command -v "$ROBOTS_BIN" >/dev/null 2>&1; then
  echo "FAIL: the '$ROBOTS_BIN' binary is not on PATH."
  echo "Build it from github.com/google/robotstxt and add it to PATH,"
  echo "or set ROBOTS_BIN to its path."
  exit 2
fi

CRAWLABLE_URLS=(
  "https://www.example.com/"
  "https://www.example.com/products/"
  "https://www.example.com/products/category/shoes"
  "https://www.example.com/blog/"
  "https://www.example.com/sitemap.xml"
  "https://www.example.com/static/app.css"
  "https://www.example.com/static/app.js"
)

BLOCKED_URLS=(
  "https://www.example.com/admin/"
  "https://www.example.com/admin/users"
  "https://www.example.com/cart"
  "https://www.example.com/account/settings"
  "https://www.example.com/search?q=anything"
)

fail=0

# Prints ALLOWED or DISALLOWED, or returns 2 if the binary failed.
verdict() {
  local output status
  output=$("$ROBOTS_BIN" "$ROBOTS_FILE" "Googlebot" "$1" 2>&1)
  status=$?
  case $status in
    0) echo "ALLOWED" ;;
    1) echo "DISALLOWED" ;;
    *) echo "ERROR (exit $status): $output"; return 2 ;;
  esac
}

for url in "${CRAWLABLE_URLS[@]}"; do
  result=$(verdict "$url") || { echo "FAIL: $url: $result"; fail=1; continue; }
  if [[ "$result" != "ALLOWED" ]]; then
    echo "FAIL: $url should be ALLOWED but got $result"
    fail=1
  fi
done

for url in "${BLOCKED_URLS[@]}"; do
  result=$(verdict "$url") || { echo "FAIL: $url: $result"; fail=1; continue; }
  if [[ "$result" != "DISALLOWED" ]]; then
    echo "FAIL: $url should be DISALLOWED but got $result"
    fail=1
  fi
done

if [[ $fail -eq 0 ]]; then
  echo "OK: all assertions passed"
fi

exit $fail
