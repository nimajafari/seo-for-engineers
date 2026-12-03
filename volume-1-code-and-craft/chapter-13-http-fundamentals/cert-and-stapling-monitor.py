#!/usr/bin/env python3
"""
cert-and-stapling-monitor.py

Monitor TLS certificate validity, chain completeness, SAN coverage,
and OCSP stapling status across a hostname inventory. The checks
match the failure modes Chapter 13 of SEO for Engineers, Volume 1,
identifies as the highest-risk production HTTPS problems.

Checks performed.

  1. Certificate expiry window, with configurable warning thresholds.
  2. SAN hostname coverage, accounting for single-label wildcards.
  3. Chain completeness and order, no reliance on local
     intermediate caches: the server must send intermediates, and
     each certificate must be signed by the next one it sends.
  4. OCSP stapling status. Revoked or expired staples are reported;
     a missing staple is a warning only when the certificate names
     an OCSP responder (Let's Encrypt certificates no longer do).
  5. Must-Staple extension presence, flagging hostnames with
     Must-Staple certificates where stapling is not working.
  6. Maximum-validity-period check against the CA/B Forum
     SC-081v3 schedule.

Usage:
    python cert-and-stapling-monitor.py --host example.com
    python cert-and-stapling-monitor.py --hosts-file hosts.txt
    python cert-and-stapling-monitor.py --hosts-file hosts.txt \\
      --warn-days 21 --error-days 5
    python cert-and-stapling-monitor.py --hosts-file hosts.txt \\
      --output report.json

Hosts may be given as "host", "host:port", or a URL. One TLS
handshake per host (openssl s_client -showcerts -status).

Exit codes: 0 no errors, 1 at least one error (including a host that
cannot be reached), 2 usage error.

Install:
    pip install -r requirements.txt

Reference: SEO for Engineers, Volume 1, Chapter 13.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.x509 import TLSFeature, TLSFeatureType
from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID

# CA/Browser Forum SC-081v3 maximum validity schedule (UTC dates).
# Each entry is (issued before this date, maximum validity in days).
VALIDITY_SCHEDULE = [
    (datetime(2026, 3, 15, tzinfo=UTC), 398),
    (datetime(2027, 3, 15, tzinfo=UTC), 200),
    (datetime(2029, 3, 15, tzinfo=UTC), 100),
    (datetime(9999, 12, 31, tzinfo=UTC), 47),  # March 2029 onward
]

# OID for the TLS Feature extension, used to detect Must-Staple.
TLS_FEATURE_OID = "1.3.6.1.5.5.7.1.24"

OPENSSL_TIMEOUT_SECONDS = 10
DEFAULT_PORT = 443

PEM_BLOCK = re.compile(
    r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL
)


def finding(severity: str, rule: str, message: str) -> dict[str, str]:
    return {"severity": severity, "rule": rule, "message": message}


def parse_target(value: str) -> tuple[str, int]:
    """Accept "host", "host:port", or a URL ("https://host:port/path").
    Returns the lowercase ASCII (IDNA) hostname and the port."""
    value = value.strip()
    parts = urlsplit(value if "//" in value else f"//{value}")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise ValueError(f"no hostname in {value!r}")
    try:
        port = parts.port or DEFAULT_PORT
    except ValueError as exc:
        raise ValueError(f"bad port in {value!r}") from exc
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"invalid hostname {value!r}") from exc
    return host.lower(), port


def run_s_client(hostname: str, port: int = DEFAULT_PORT) -> tuple[str, str | None]:
    """
    Run `openssl s_client -showcerts -status` once and return
    (stdout, error). We shell out rather than using Python's ssl
    module so the chain we parse is exactly what the server returned,
    with no client-side completion. That is the point: an incomplete
    chain (leaf only, no intermediates) is one of the failure modes
    this script is meant to detect. The same handshake asks for a
    stapled OCSP response.

    Requires the `openssl` CLI on PATH. error is None on success, or
    a short description of what went wrong.
    """
    try:
        result = subprocess.run(
            [
                "openssl", "s_client",
                "-connect", f"{hostname}:{port}",
                "-servername", hostname,
                "-showcerts",
                "-status",
            ],
            input=b"",
            capture_output=True,
            timeout=OPENSSL_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return "", (
            "openssl CLI not found on PATH; install it via `apk add openssl` "
            "(Alpine) or `apt-get install openssl` (Debian/Ubuntu)"
        )
    except subprocess.TimeoutExpired:
        return "", f"openssl s_client timed out after {OPENSSL_TIMEOUT_SECONDS}s"

    output = result.stdout.decode("utf-8", errors="replace")
    if result.returncode != 0 and "BEGIN CERTIFICATE" not in output:
        # The most common cause is a TLS handshake failure (host
        # unreachable, unsupported protocol). Keep the tail of what
        # openssl said so the finding is actionable.
        err = result.stderr.decode("utf-8", errors="replace").strip()
        return output, f"openssl s_client exited {result.returncode}: {err[-300:]}"
    return output, None


def parse_chain(output: str) -> list[x509.Certificate]:
    """The certificates printed by `s_client -showcerts`, leaf first."""
    certs: list[x509.Certificate] = []
    for block in PEM_BLOCK.findall(output):
        try:
            certs.append(x509.load_pem_x509_certificate(block.encode("ascii")))
        except ValueError:
            continue
    return certs


def _openssl_time(value: str) -> datetime | None:
    """Parse openssl's "Dec  8 05:58:30 2026 GMT"."""
    try:
        return datetime.strptime(" ".join(value.split()), "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


def parse_stapling(output: str) -> dict[str, Any]:
    """What `s_client -status` printed about the stapled OCSP response:
    stapled (bool), cert_status ("good", "revoked", "unknown" or None),
    this_update and next_update (ISO strings or None)."""
    def field(label: str) -> str | None:
        match = re.search(rf"^\s*{label}:\s*(.+?)\s*$", output, re.MULTILINE)
        return match.group(1) if match else None

    stapled = bool(re.search(r"OCSP Response Status:\s*successful", output))
    info: dict[str, Any] = {"stapled": stapled, "cert_status": None,
                            "this_update": None, "next_update": None}
    if stapled:
        status = field("Cert Status")
        info["cert_status"] = status.split()[0].lower() if status else None
        for key, label in (("this_update", "This Update"), ("next_update", "Next Update")):
            raw = field(label)
            parsed = _openssl_time(raw) if raw else None
            info[key] = parsed.isoformat() if parsed else None
    return info


def get_san_names(cert: x509.Certificate) -> list[str]:
    try:
        san_ext = cert.extensions.get_extension_for_oid(
            ExtensionOID.SUBJECT_ALTERNATIVE_NAME
        )
    except x509.ExtensionNotFound:
        return []
    # get_values_for_type(DNSName) already returns the names as str.
    return list(san_ext.value.get_values_for_type(x509.DNSName))


def hostname_matches_san(hostname: str, san_names: list[str]) -> bool:
    hostname_l = hostname.lower().rstrip(".")
    for name in san_names:
        name_l = name.lower().rstrip(".")
        if name_l == hostname_l:
            return True
        if name_l.startswith("*."):
            # Wildcard matches exactly one label.
            wildcard_suffix = name_l[2:]
            host_parts = hostname_l.split(".", 1)
            if len(host_parts) == 2 and host_parts[1] == wildcard_suffix:
                return True
    return False


def has_must_staple(cert: x509.Certificate) -> bool:
    """
    Detect the Must-Staple flag by parsing the TLS Feature
    extension (RFC 7633) and looking for the status_request
    feature ID (5). Checking only for the presence of the OID
    would over-report, since the same extension can carry other
    feature IDs such as status_request_v2 (17) without implying
    Must-Staple semantics.
    """
    try:
        ext = cert.extensions.get_extension_for_class(TLSFeature)
    except x509.ExtensionNotFound:
        return False
    return TLSFeatureType.status_request in ext.value


def ocsp_urls(cert: x509.Certificate) -> list[str]:
    """OCSP responder URLs from the Authority Information Access
    extension. Empty for certificates without OCSP, such as Let's
    Encrypt certificates since it ended OCSP in 2025."""
    try:
        aia = cert.extensions.get_extension_for_oid(
            ExtensionOID.AUTHORITY_INFORMATION_ACCESS
        ).value
    except x509.ExtensionNotFound:
        return []
    return [
        d.access_location.value
        for d in aia
        if d.access_method == AuthorityInformationAccessOID.OCSP
    ]


def chain_problems(chain: list[x509.Certificate]) -> list[str]:
    """Each certificate must be signed by the next one served. Returns
    a description of every broken link."""
    problems = []
    for i, (child, parent) in enumerate(pairwise(chain)):
        try:
            child.verify_directly_issued_by(parent)
        except (ValueError, TypeError, InvalidSignature):
            problems.append(
                f"certificate {i} ({child.subject.rfc4514_string()}) is not "
                f"issued by certificate {i + 1} ({parent.subject.rfc4514_string()})"
            )
    return problems


def get_max_allowed_validity_days(issued_at: datetime) -> int:
    """Return the maximum allowed validity for a cert issued on issued_at."""
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=UTC)
    for cutoff, max_days in VALIDITY_SCHEDULE:
        if issued_at < cutoff:
            return max_days
    return VALIDITY_SCHEDULE[-1][1]


def evaluate(
    hostname: str,
    chain: list[x509.Certificate],
    stapling: dict[str, Any],
    warn_days: int,
    error_days: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """All checks for one host, from the served chain and the stapling
    details. Pure: no network access."""
    findings: list[dict[str, str]] = []
    summary: dict[str, Any] = {"hostname": hostname, "findings": findings}
    if not chain:
        findings.append(finding("error", "no_certificate_returned",
                                "Server returned no certificate."))
        return summary

    leaf = chain[0]
    summary["chain_length"] = len(chain)
    summary["issuer"] = leaf.issuer.rfc4514_string()
    summary["subject"] = leaf.subject.rfc4514_string()
    not_before = leaf.not_valid_before_utc
    not_after = leaf.not_valid_after_utc
    summary["not_before"] = not_before.isoformat()
    summary["not_after"] = not_after.isoformat()

    # 1. Expiry check
    now = now or datetime.now(UTC)
    days_remaining = (not_after - now).days
    summary["days_until_expiry"] = days_remaining
    if not_after <= now:
        findings.append(finding(
            "error", "certificate_expired",
            f"Certificate expired {abs(days_remaining)} days ago, on {not_after.date()}.",
        ))
    elif days_remaining <= error_days:
        findings.append(finding(
            "error", "certificate_near_expiry",
            f"Certificate expires in {days_remaining} days, below error "
            f"threshold of {error_days}.",
        ))
    elif days_remaining <= warn_days:
        findings.append(finding(
            "warning", "certificate_approaching_expiry",
            f"Certificate expires in {days_remaining} days.",
        ))
    if not_before > now:
        findings.append(finding(
            "error", "certificate_not_yet_valid",
            f"Certificate is not valid until {not_before.isoformat()}.",
        ))

    # 2. SAN coverage
    san_names = get_san_names(leaf)
    summary["san_names"] = san_names
    if not hostname_matches_san(hostname, san_names):
        findings.append(finding(
            "error", "hostname_not_in_san",
            f"Hostname {hostname} does not appear in SAN, {san_names}. "
            "Browsers will reject this certificate for this hostname.",
        ))

    # 3. Chain completeness and order
    if len(chain) < 2:
        findings.append(finding(
            "error", "incomplete_chain",
            "Server returned only the leaf certificate. The full chain "
            "should include at least one intermediate. This often works "
            "in browsers with cached intermediates and fails everywhere else.",
        ))
    for problem in chain_problems(chain):
        findings.append(finding(
            "error", "chain_mismatch",
            f"Served chain is broken: {problem}. Clients without that "
            "intermediate cached will fail to build a path.",
        ))

    # 4. OCSP stapling status
    summary["ocsp_stapling"] = stapling
    must_staple = has_must_staple(leaf)
    summary["must_staple"] = must_staple
    responders = ocsp_urls(leaf)
    summary["ocsp_responders"] = responders
    next_update = stapling.get("next_update")
    stale = bool(next_update) and datetime.fromisoformat(next_update) < now

    if stapling.get("cert_status") == "revoked":
        findings.append(finding(
            "error", "stapled_ocsp_revoked",
            "The stapled OCSP response says the certificate is REVOKED. "
            "Replace the certificate.",
        ))
    elif stapling.get("stapled") and stale:
        findings.append(finding(
            "error" if must_staple else "warning", "stapled_ocsp_stale",
            f"The stapled OCSP response expired at {next_update}. The server "
            "is not refreshing it; clients will ignore it"
            + (" and, with Must-Staple, refuse the connection." if must_staple else "."),
        ))
    if must_staple and not stapling.get("stapled"):
        findings.append(finding(
            "error", "must_staple_without_stapling",
            "Certificate has Must-Staple extension but server does not "
            "serve a stapled OCSP response. Compliant clients will refuse "
            "all connections to this host.",
        ))
    elif not stapling.get("stapled") and responders:
        findings.append(finding(
            "warning", "ocsp_stapling_not_active",
            "OCSP stapling is not active although the certificate names an "
            "OCSP responder. Not a hard failure, but clients that check "
            "revocation must contact the responder themselves, which adds "
            "latency to the first connection.",
        ))

    # 5. Maximum validity check (CA/B Forum SC-081v3)
    max_days_allowed = get_max_allowed_validity_days(not_before)
    actual_days = (not_after - not_before).days
    if actual_days > max_days_allowed:
        findings.append(finding(
            "warning", "exceeds_max_validity_for_issuance_date",
            f"Certificate validity ({actual_days} days) exceeds CA/B Forum "
            f"maximum of {max_days_allowed} days for certificates issued on "
            f"{not_before.date()}.",
        ))

    return summary


def audit_hostname(
    target: str,
    warn_days: int,
    error_days: int,
) -> dict[str, Any]:
    """Connect to target ("host" or "host:port") and run every check."""
    hostname, port = parse_target(target)
    output, error = run_s_client(hostname, port)
    if error:
        return {
            "hostname": hostname,
            "port": port,
            "findings": [finding("error", "tls_handshake_failed",
                                 f"Could not complete a TLS handshake: {error}")],
        }
    summary = evaluate(hostname, parse_chain(output), parse_stapling(output),
                       warn_days, error_days)
    summary["port"] = port
    return summary


def non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return number


def read_hosts(path: str) -> list[str]:
    text = Path(path).read_text(encoding="utf-8-sig")
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--host",
        action="append",
        default=[],
        help="Hostname to check (host, host:port, or a URL). Repeatable.",
    )
    parser.add_argument(
        "--hosts-file",
        help="Path to a file with one hostname per line.",
    )
    parser.add_argument(
        "--warn-days",
        type=non_negative_int,
        default=30,
        help="Warn if certificate expires within N days. Default 30.",
    )
    parser.add_argument(
        "--error-days",
        type=non_negative_int,
        default=7,
        help="Error if certificate expires within N days. Default 7.",
    )
    parser.add_argument(
        "--output",
        help="Write the JSON report to this path instead of stdout.",
    )
    args = parser.parse_args()
    if args.error_days > args.warn_days:
        parser.error("--error-days must not be larger than --warn-days.")

    targets: list[str] = list(args.host)
    if args.hosts_file:
        try:
            targets.extend(read_hosts(args.hosts_file))
        except (OSError, UnicodeDecodeError) as exc:
            parser.error(f"cannot read --hosts-file: {exc}")
    if not targets:
        parser.error("Must provide --host or --hosts-file.")
    for target in targets:
        try:
            parse_target(target)
        except ValueError as exc:
            parser.error(str(exc))

    print(f"Checking {len(targets)} hostname(s).", file=sys.stderr)

    results: list[dict[str, Any]] = []
    for target in targets:
        print(f"  {target}", file=sys.stderr)
        try:
            results.append(audit_hostname(
                target,
                warn_days=args.warn_days,
                error_days=args.error_days,
            ))
        # One bad host must not stop the run.
        except Exception as exc:  # noqa: BLE001
            results.append({
                "hostname": target,
                "findings": [finding("error", "audit_exception", f"Audit raised, {exc!r}")],
            })

    error_total = sum(
        1 for r in results for f in r.get("findings", [])
        if f["severity"] == "error"
    )
    warning_total = sum(
        1 for r in results for f in r.get("findings", [])
        if f["severity"] == "warning"
    )

    report = {
        "hostnames_checked": len(targets),
        "error_count": error_total,
        "warning_count": warning_total,
        "hosts": results,
    }

    output_text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(output_text, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)

    print(
        f"\nResult, {error_total} errors, {warning_total} warnings "
        f"across {len(targets)} hosts.",
        file=sys.stderr,
    )

    if not args.output:
        print(output_text)

    return 1 if error_total > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
