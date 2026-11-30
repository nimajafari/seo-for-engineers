#!/usr/bin/env bash
#
# internal-link-validator.sh
#
# Validate that every internal link rendered by a list of URLs
# returns HTTP 200. Designed to run in CI as a regression gate
# against broken internal links, the link-equity-leakage failure
# mode described in Chapter 10.
#
# Pairs with chapter-08-head-management/canonical-status-check.sh.
# Where that script verifies one specific link per page (the
# canonical tag), this script verifies every internal anchor.
#
# Usage:
#
#   ./internal-link-validator.sh \
#       --base-url https://example.com \
#       --urls-file urls.txt
#
# urls.txt should contain one URL per line. Lines starting with
# `#` and blank lines are ignored.
#
# Exit codes:
#   0 - every internal link on every URL returns 200.
#   1 - at least one broken or redirecting internal link was found,
#       or a listed page could not be fetched or returned an error.
#   2 - usage error (missing or empty input file, missing or invalid
#       flag, or curl or perl not installed).
#
# What counts as a link. A Perl extractor (Perl ships with macOS and
# the usual Linux CI images) reads every <a href> in the page with
# double, single, or no quotes, decodes entities such as &amp;, and
# skips HTML comments, <script>, <style>, and <template> contents. It
# resolves each href against the page's final URL (and any <base
# href>), so relative links such as "?page=2", "child", and "../x" are
# checked too, and drops the #fragment. mailto:, tel:, javascript:,
# and fragment-only links are not page links and are skipped. It is
# still a regular expression, not an HTML parser.
#
# Same-host filter. Only links on the host of --base-url are checked;
# a leading "www." on either side is ignored, so example.com and
# www.example.com count as one site.
#
# Status rules. Each page is fetched following redirects, and a page
# that returns an HTTP error fails. Each link is requested without
# following redirects: it has to answer 200 itself, since a link
# that redirects costs a hop on every crawl and is the drift this gate
# exists to catch. Each distinct link is requested once per run.
#
# Reference: SEO for Engineers, Volume 1, Chapter 10.

set -euo pipefail

USER_AGENT="Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; \
+https://github.com/nimajafari/seo-for-engineers)"

usage() {
    echo "Usage: $0 --base-url <url> --urls-file <path>" >&2
    echo "  --base-url   Origin of the site under test (e.g. https://example.com)" >&2
    echo "  --urls-file  Path to a text file with one URL per line" >&2
    exit 2
}

# -----------------------------------------------------------------------------
# Argument parsing
# -----------------------------------------------------------------------------

BASE_URL=""
URLS_FILE=""

while [ $# -gt 0 ]; do
    case "$1" in
        --base-url|--urls-file)
            [ $# -ge 2 ] && [ -n "$2" ] || usage
            if [ "$1" = "--base-url" ]; then BASE_URL="$2"; else URLS_FILE="$2"; fi
            shift 2
            ;;
        *) usage ;;
    esac
done

if [ -z "$BASE_URL" ] || [ -z "$URLS_FILE" ] || [ ! -f "$URLS_FILE" ] || [ ! -r "$URLS_FILE" ]; then
    usage
fi
case "$BASE_URL" in
    http://*|https://*|HTTP://*|HTTPS://*) ;;
    *) echo "$0: --base-url must be an absolute http(s) URL." >&2; exit 2 ;;
esac

for tool in curl perl; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "$0: $tool is required but not installed." >&2
        exit 2
    fi
done

# Host (and port) of the base URL, lowercased, for the same-host filter.
BASE_HOST=$(printf '%s' "$BASE_URL" | perl -ne 'print lc $1 if m{^https?://([^/?#]+)}i')

# -----------------------------------------------------------------------------
# Link extractor: prints each same-host link on the page once, as an
# absolute URL without a fragment. Arguments: page URL, site host.
# -----------------------------------------------------------------------------

# read -d "" returns 1 at end of input, hence the || true.
IFS= read -r -d '' EXTRACT_LINKS <<'PERL' || true
use strict;
use warnings;

my ($base, $site) = @ARGV;
local $/;
my $html = <STDIN> // '';

$html =~ s/<!--.*?-->//gs;
$html =~ s{<(script|style|template)\b[^>]*>.*?</\1\s*>}{}gis;

sub attrs {
    my ($s) = @_;
    my %a;
    while ($s =~ m{([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?}g) {
        $a{lc $1} //= $2 // $3 // $4 // '';
    }
    return %a;
}

sub decode {
    my ($s) = @_;
    $s =~ s/&#x([0-9a-f]+);/chr(hex $1)/gie;
    $s =~ s/&#(\d+);/chr($1)/ge;
    $s =~ s/&quot;/"/gi;
    $s =~ s/&apos;/'/gi;
    $s =~ s/&lt;/</gi;
    $s =~ s/&gt;/>/gi;
    $s =~ s/&amp;/&/gi;
    return $s;
}

sub remove_dots {
    my @segs = split m{/}, $_[0], -1;
    shift @segs;
    my @out;
    for my $i (0 .. $#segs) {
        my $s = $segs[$i];
        if ($s eq '.' || $s eq '..') {
            pop @out if $s eq '..';
            push @out, '' if $i == $#segs;
            next;
        }
        push @out, $s;
    }
    return '/' . join('/', @out);
}

# RFC 3986 reference resolution, for http(s) results only.
sub resolve {
    my ($b, $ref) = @_;
    return undef unless $b =~ m{^([a-z][a-z0-9+.-]*):(//[^/?#]*)?([^?#]*)(\?[^#]*)?}i;
    my ($scheme, $auth, $path, $query) = (lc $1, $2 // '', $3, $4 // '');
    if ($ref =~ m{^([a-z][a-z0-9+.-]*):}i) {
        return lc($1) =~ /^https?$/ ? $ref : undef;
    }
    return "$scheme:$ref" if $ref =~ m{^//};
    my ($rpath, $rest) = $ref =~ m{^([^?#]*)(.*)$}s;
    if ($rpath eq '') {
        return "$scheme:$auth$path" . ($rest =~ /^\?/ ? $rest : $query . $rest);
    }
    my $merged = $rpath;
    if ($rpath !~ m{^/}) {
        (my $dir = $path) =~ s{[^/]*$}{};
        $merged = ($dir eq '' ? '/' : $dir) . $rpath;
    }
    return "$scheme:$auth" . remove_dots($merged) . $rest;
}

sub host_key {
    my ($h) = @_;
    $h = lc $h;
    $h =~ s/^[^@]*@//;
    $h =~ s/:(?:80|443)$//;
    $h =~ s/^www\.//;
    return $h;
}

if ($html =~ m{<base\b([^>]*)>}i) {
    my %a = attrs($1);
    if (defined $a{href} && length $a{href}) {
        my $resolved = resolve($base, decode($a{href}));
        $base = $resolved if defined $resolved;
    }
}

my $site_key = host_key($site);
my %seen;
while ($html =~ m{<a\b([^>]*)>}gis) {
    my %a = attrs($1);
    next unless defined $a{href};
    my $href = decode($a{href});
    $href =~ s/^\s+|\s+$//g;
    next if $href eq '' || $href =~ /^#/;
    next if $href =~ /^(?:mailto|tel|sms|javascript|data|ftp):/i;
    my $abs = resolve($base, $href);
    next unless defined $abs;
    $abs =~ s/#.*//s;
    my ($host) = $abs =~ m{^https?://([^/?#]+)}i or next;
    next unless host_key($host) eq $site_key;
    print "$abs\n" unless $seen{$abs}++;
}
PERL

# -----------------------------------------------------------------------------
# Main loop
# -----------------------------------------------------------------------------

errors=0
checked_pages=0
checked_links=0
page_file=$(mktemp)
cache_file=$(mktemp)
trap 'rm -f "$page_file" "$cache_file"' EXIT

while IFS= read -r line || [ -n "$line" ]; do
    # Trim surrounding whitespace, including the \r of CRLF files.
    page_url="${line#"${line%%[![:space:]]*}"}"
    page_url="${page_url%"${page_url##*[![:space:]]}"}"
    case "$page_url" in ""|\#*) continue ;; esac
    checked_pages=$((checked_pages + 1))

    # curl prints 000 for http_code when the request itself failed.
    result=$(curl -sSL --connect-timeout 10 --max-time 30 -A "$USER_AGENT" \
        -o "$page_file" -w '%{http_code} %{url_effective}' "$page_url" 2>/dev/null || true)
    page_status="${result%% *}"
    final_url="${result#* }"
    if [ -z "$page_status" ] || [ "$page_status" = "000" ]; then
        echo "FAIL: $page_url could not be fetched"
        errors=$((errors + 1))
        continue
    fi
    if [ "$page_status" -ge 400 ]; then
        echo "FAIL: $page_url returned HTTP $page_status"
        errors=$((errors + 1))
        continue
    fi

    links=$(perl -e "$EXTRACT_LINKS" "$final_url" "$BASE_HOST" < "$page_file")

    # Iterate line-by-line rather than with word splitting so a href
    # containing whitespace cannot break the loop.
    while IFS= read -r link; do
        [ -z "$link" ] && continue

        # Each distinct link is requested once; later pages reuse it.
        result=$(awk -F '\t' -v u="$link" '$1 == u { print $2; exit }' "$cache_file")
        if [ -z "$result" ]; then
            result=$(curl -sS --connect-timeout 10 --max-time 30 -A "$USER_AGENT" \
                -o /dev/null -w '%{http_code} %{redirect_url}' "$link" 2>/dev/null || true)
            [ -n "$result" ] || result="000 "
            printf '%s\t%s\n' "$link" "$result" >> "$cache_file"
            checked_links=$((checked_links + 1))
        fi
        status="${result%% *}"
        location="${result#* }"

        if [ "$status" = "000" ]; then
            echo "FAIL: $page_url -> $link (unreachable)"
            errors=$((errors + 1))
        elif [ "${status:0:1}" = "3" ]; then
            echo "FAIL: $page_url -> $link (HTTP $status, redirects to ${location:-?})"
            errors=$((errors + 1))
        elif [ "$status" != "200" ]; then
            echo "FAIL: $page_url -> $link (HTTP $status)"
            errors=$((errors + 1))
        fi
    done <<EOF
$links
EOF
done < "$URLS_FILE"

# -----------------------------------------------------------------------------
# Report
# -----------------------------------------------------------------------------

if [ "$checked_pages" -eq 0 ]; then
    echo "$0: $URLS_FILE lists no URLs." >&2
    exit 2
fi

echo ""
if [ "$errors" -gt 0 ]; then
    echo "$errors internal link problem(s) found across $checked_pages page(s)." >&2
    exit 1
fi

echo "All $checked_links internal links across $checked_pages page(s) return 200."
