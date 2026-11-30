#!/usr/bin/env bash
#
# check-links.sh
#
# CI check, validate that all internal links on every page in the
# sitemap point to URLs that return 200. The sitemap-driven form of
# the chapter's link check: it reads the page list from the sitemap
# (a sitemap index is followed one level, and .xml.gz sitemaps are
# decompressed), then hands the list to internal-link-validator.sh in
# this directory, which extracts, resolves, and checks the links.
#
# Usage:
#   ./check-links.sh https://example.com
#   ./check-links.sh https://example.com https://example.com/sitemap_index.xml
#   BASE_URL=https://example.com ./check-links.sh
#
# The sitemap defaults to <base-url>/sitemap.xml.
#
# Exit codes: those of internal-link-validator.sh (0 all links return
# 200, 1 at least one problem), or 2 for a usage error or a sitemap
# that lists no URLs.
#
# Reference: SEO for Engineers, Volume 1, Chapter 10.

set -euo pipefail

USER_AGENT="Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; \
+https://github.com/nimajafari/seo-for-engineers)"

BASE_URL="${1:-${BASE_URL:-}}"
case "$BASE_URL" in
    http://*|https://*) ;;
    *)
        echo "Usage: $0 <base-url> [sitemap-url]   (or set BASE_URL)" >&2
        exit 2
        ;;
esac
BASE_URL="${BASE_URL%/}"
SITEMAP_URL="${2:-${BASE_URL}/sitemap.xml}"

for tool in curl perl gzip; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "$0: $tool is required but not installed." >&2
        exit 2
    fi
done

sitemap_file=$(mktemp)
urls_file=$(mktemp)
trap 'rm -f "$sitemap_file" "$urls_file"' EXIT

# Fetch a sitemap into $sitemap_file, decompressing a .gz body.
fetch_sitemap() {
    if ! curl -sSfL --max-time 30 -A "$USER_AGENT" -o "$sitemap_file" "$1"; then
        echo "WARN: could not fetch sitemap $1" >&2
        : > "$sitemap_file"
        return
    fi
    if [ "$(head -c 2 "$sitemap_file" | od -An -tx1 | tr -d ' \n')" = "1f8b" ]; then
        gzip -dc < "$sitemap_file" > "$sitemap_file.xml" && mv "$sitemap_file.xml" "$sitemap_file"
    fi
}

# Print every <loc>, with &amp; decoded.
extract_locs() {
    perl -0777 -ne 'while (/<loc>\s*([^<]+?)\s*<\/loc>/gi) { (my $u = $1) =~ s/&amp;/&/g; print "$u\n" }' "$sitemap_file"
}

echo "Fetching sitemap: $SITEMAP_URL"
fetch_sitemap "$SITEMAP_URL"
if grep -qi '<sitemapindex' "$sitemap_file"; then
    for child in $(extract_locs); do
        fetch_sitemap "$child"
        extract_locs >> "$urls_file"
    done
else
    extract_locs > "$urls_file"
fi

if [ ! -s "$urls_file" ]; then
    echo "ERROR: no URLs found in sitemap $SITEMAP_URL" >&2
    exit 2
fi
echo "Checking links on $(wc -l < "$urls_file" | tr -d ' ') page(s)."

status=0
bash "$(dirname "$0")/internal-link-validator.sh" \
    --base-url "$BASE_URL" --urls-file "$urls_file" || status=$?
exit "$status"
