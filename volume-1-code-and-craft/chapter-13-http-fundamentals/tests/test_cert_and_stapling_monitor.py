"""Tests for cert-and-stapling-monitor.py. Certificates and OCSP
responses come from a throwaway PKI (tests/pki.py). The end-to-end
tests run `openssl s_server` on localhost and are skipped when the
openssl CLI is missing."""

from __future__ import annotations

import datetime as dt
import shutil
import socket
import subprocess
import sys
import time

import pytest
from conftest import load_script
from cryptography.x509 import ocsp
from pki import NOW, PKI, key_pem, pem

mon = load_script("cert-and-stapling-monitor.py", "cert_and_stapling_monitor")


@pytest.fixture(scope="module")
def pki() -> PKI:
    return PKI()


def evaluate(chain, stapling=None, host="localhost", warn=30, error=7):
    stapling = stapling or {"stapled": False, "cert_status": None, "next_update": None}
    return mon.evaluate(host, chain, stapling, warn, error, now=NOW)


def rules(summary) -> list[str]:
    return sorted(f"{f['severity']}:{f['rule']}" for f in summary["findings"])


GOOD_STAPLE = {"stapled": True, "cert_status": "good", "next_update": (NOW + dt.timedelta(days=3)).isoformat()}


# The checks -------------------------------------------------------------------

def test_healthy_host(pki):
    assert rules(evaluate([pki.leaf(), pki.inter], GOOD_STAPLE)) == []


def test_san_names_are_read_as_strings(pki):
    """The original code called .value on these str values and crashed
    on every certificate with a SAN."""
    assert mon.get_san_names(pki.leaf(sans=("a.test", "b.test"))) == ["a.test", "b.test"]


@pytest.mark.parametrize("host, sans, ok", [
    ("www.e.com", ["*.e.com"], True),
    ("e.com", ["*.e.com"], False),
    ("a.b.e.com", ["*.e.com"], False),
    ("E.COM.", ["e.com"], True),
])
def test_hostname_matches_san(host, sans, ok):
    assert mon.hostname_matches_san(host, sans) is ok


def test_wrong_san(pki):
    assert rules(evaluate([pki.leaf(sans=("other.test",)), pki.inter], GOOD_STAPLE)) == ["error:hostname_not_in_san"]


@pytest.mark.parametrize("days, expected", [
    ((-90, -2), ["error:certificate_expired"]),
    ((-80, 3), ["error:certificate_near_expiry"]),
    ((-60, 20), ["warning:certificate_approaching_expiry"]),
    ((2, 60), ["error:certificate_not_yet_valid"]),
])
def test_expiry_windows(pki, days, expected):
    assert rules(evaluate([pki.leaf(days=days), pki.inter], GOOD_STAPLE)) == expected


def test_certificate_expiring_within_hours_is_not_called_expired(pki):
    leaf = pki._cert("localhost", pki.leaf_key, "Test Intermediate", pki.inter_key, sans=("localhost",), days=(-30, 0.25))
    assert rules(evaluate([leaf, pki.inter], GOOD_STAPLE)) == ["error:certificate_near_expiry"]


def test_leaf_only_chain(pki):
    assert rules(evaluate([pki.leaf()], GOOD_STAPLE)) == ["error:incomplete_chain"]


def test_wrong_intermediate(pki):
    found = evaluate([pki.leaf(), pki.other], GOOD_STAPLE)
    assert rules(found) == ["error:chain_mismatch"]
    assert "not issued by" in found["findings"][0]["message"]


def test_full_chain_with_root(pki):
    assert rules(evaluate([pki.leaf(), pki.inter, pki.root], GOOD_STAPLE)) == []


def test_validity_longer_than_allowed(pki):
    assert rules(evaluate([pki.leaf(days=(-1, 400)), pki.inter], GOOD_STAPLE)) == [
        "warning:exceeds_max_validity_for_issuance_date"
    ]


@pytest.mark.parametrize("issued, days", [
    (dt.datetime(2026, 3, 14, tzinfo=dt.UTC), 398),
    (dt.datetime(2026, 3, 15, tzinfo=dt.UTC), 200),
    (dt.datetime(2027, 3, 15, tzinfo=dt.UTC), 100),
    (dt.datetime(2029, 3, 15, tzinfo=dt.UTC), 47),
])
def test_validity_schedule(issued, days):
    assert mon.get_max_allowed_validity_days(issued) == days


# Stapling ------------------------------------------------------------------------

NO_STAPLE = {"stapled": False, "cert_status": None, "next_update": None}


def test_no_staple_with_an_ocsp_responder_is_a_warning(pki):
    assert rules(evaluate([pki.leaf(), pki.inter], NO_STAPLE)) == ["warning:ocsp_stapling_not_active"]


def test_no_staple_without_an_ocsp_responder_is_fine(pki):
    """Let's Encrypt-style certificates name no OCSP responder."""
    assert rules(evaluate([pki.leaf(ocsp_url=False), pki.inter], NO_STAPLE)) == []


def test_must_staple_without_a_staple(pki):
    assert rules(evaluate([pki.leaf(must_staple=True), pki.inter], NO_STAPLE)) == ["error:must_staple_without_stapling"]


def test_revoked_staple(pki):
    stapling = {**GOOD_STAPLE, "cert_status": "revoked"}
    assert rules(evaluate([pki.leaf(), pki.inter], stapling)) == ["error:stapled_ocsp_revoked"]


def test_stale_staple(pki):
    stapling = {**GOOD_STAPLE, "next_update": (NOW - dt.timedelta(hours=1)).isoformat()}
    assert rules(evaluate([pki.leaf(), pki.inter], stapling)) == ["warning:stapled_ocsp_stale"]
    assert rules(evaluate([pki.leaf(must_staple=True), pki.inter], stapling)) == ["error:stapled_ocsp_stale"]


OPENSSL3_STATUS = """\
OCSP response:
======================================
OCSP Response Data:
    OCSP Response Status: successful (0x0)
    Response Type: Basic OCSP Response
    Cert Status: revoked
    Revocation Time: Dec  1 05:58:30 2026 GMT
    This Update: Nov 30 05:58:30 2026 GMT
    Next Update: Dec  8 05:58:30 2026 GMT
"""


def test_parse_stapling_openssl_output():
    assert mon.parse_stapling(OPENSSL3_STATUS) == {
        "stapled": True,
        "cert_status": "revoked",
        "this_update": "2026-11-30T05:58:30+00:00",
        "next_update": "2026-12-08T05:58:30+00:00",
    }


def test_parse_stapling_without_a_response():
    assert mon.parse_stapling("OCSP response: no response sent\n")["stapled"] is False


def test_parse_chain_skips_garbage(pki):
    text = "depth=0\n" + pem(pki.leaf()).decode() + "-----BEGIN CERTIFICATE-----\nbad\n-----END CERTIFICATE-----\n" + pem(pki.inter).decode()
    assert [c.subject.rfc4514_string() for c in mon.parse_chain(text)] == ["CN=localhost", "CN=Test Intermediate"]


# Targets and CLI ------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("example.com", ("example.com", 443)),
    ("Example.COM:8443", ("example.com", 8443)),
    ("https://example.com/path?q=1", ("example.com", 443)),
    ("https://example.com:9443/", ("example.com", 9443)),
    ("bücher.example", ("xn--bcher-kva.example", 443)),
])
def test_parse_target(value, expected):
    assert mon.parse_target(value) == expected


@pytest.mark.parametrize("value", ["", "https://", "e.com:http"])
def test_parse_target_rejects(value):
    with pytest.raises(ValueError):
        mon.parse_target(value)


@pytest.mark.parametrize("argv", [
    [],
    ["--host", "e.com", "--warn-days", "5", "--error-days", "10"],
    ["--host", "e.com", "--warn-days", "-1"],
    ["--hosts-file", "/no/such/file"],
    ["--host", "e.com:notaport"],
])
def test_usage_errors_exit_two(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["mon", *argv])
    with pytest.raises(SystemExit) as exc:
        mon.main()
    assert exc.value.code == 2


# End to end against openssl s_server -------------------------------------------------

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl CLI")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def tls_server(pki, tmp_path):
    procs = []

    def start(leaf, chain=(), staple: bytes | None = None) -> str:
        port = _free_port()
        (tmp_path / "leaf.pem").write_bytes(pem(leaf))
        (tmp_path / "key.pem").write_bytes(key_pem(pki.leaf_key))
        args = ["openssl", "s_server", "-accept", f"127.0.0.1:{port}", "-cert", str(tmp_path / "leaf.pem"),
                "-key", str(tmp_path / "key.pem"), "-www", "-quiet"]
        if chain:
            (tmp_path / "chain.pem").write_bytes(b"".join(pem(c) for c in chain))
            args += ["-cert_chain", str(tmp_path / "chain.pem")]
        if staple:
            (tmp_path / "staple.der").write_bytes(staple)
            args += ["-status_file", str(tmp_path / "staple.der")]
        procs.append(subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return f"localhost:{port}"
            time.sleep(0.05)
        pytest.skip("openssl s_server did not start")

    yield start
    for proc in procs:
        proc.terminate()
        proc.wait(timeout=5)


@needs_openssl
def test_end_to_end_healthy(pki, tls_server):
    leaf = pki.leaf(must_staple=True)
    target = tls_server(leaf, [pki.inter], staple=pki.staple(leaf))
    summary = mon.audit_hostname(target, warn_days=30, error_days=7)
    assert summary["findings"] == [] and summary["chain_length"] == 2
    assert summary["ocsp_stapling"]["cert_status"] == "good"


@needs_openssl
def test_end_to_end_leaf_only_and_revoked(pki, tls_server):
    leaf = pki.leaf()
    target = tls_server(leaf, staple=pki.staple(leaf, status=ocsp.OCSPCertStatus.REVOKED))
    assert rules(mon.audit_hostname(target, warn_days=30, error_days=7)) == [
        "error:incomplete_chain", "error:stapled_ocsp_revoked",
    ]


@needs_openssl
def test_end_to_end_nothing_listening():
    summary = mon.audit_hostname(f"localhost:{_free_port()}", warn_days=30, error_days=7)
    assert rules(summary) == ["error:tls_handshake_failed"]
