"""A throwaway PKI for the certificate monitor tests: a root, an
intermediate, an unrelated intermediate, leaf certificates with the
properties under test, and DER-encoded OCSP responses to staple."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509 import ocsp
from cryptography.x509.oid import (
    AuthorityInformationAccessOID,
    ExtendedKeyUsageOID,
    NameOID,
)

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


@dataclass
class PKI:
    root_key: ec.EllipticCurvePrivateKey = field(default_factory=_key)
    inter_key: ec.EllipticCurvePrivateKey = field(default_factory=_key)
    other_key: ec.EllipticCurvePrivateKey = field(default_factory=_key)
    leaf_key: ec.EllipticCurvePrivateKey = field(default_factory=_key)

    def __post_init__(self):
        self.root = self._cert("Test Root", self.root_key, "Test Root", self.root_key, ca=True)
        self.inter = self._cert("Test Intermediate", self.inter_key, "Test Root", self.root_key, ca=True)
        self.other = self._cert("Other Intermediate", self.other_key, "Test Root", self.root_key, ca=True)

    def _cert(self, subject, key, issuer, issuer_key, *, ca=False, sans=(), days=(-1, 90),
              must_staple=False, ocsp_url=True) -> x509.Certificate:
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(subject))
            .issuer_name(_name(issuer))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW + dt.timedelta(days=days[0]))
            .not_valid_after(NOW + dt.timedelta(days=days[1]))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
        )
        if ca:
            builder = builder.add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False), critical=True)
        else:
            builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        if sans:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), critical=False)
        if must_staple:
            builder = builder.add_extension(x509.TLSFeature([x509.TLSFeatureType.status_request]), critical=False)
        if ocsp_url and not ca:
            builder = builder.add_extension(x509.AuthorityInformationAccess([x509.AccessDescription(
                AuthorityInformationAccessOID.OCSP, x509.UniformResourceIdentifier("http://ocsp.test.invalid"))]),
                critical=False)
        return builder.sign(issuer_key, hashes.SHA256())

    def leaf(self, sans=("localhost",), **kw) -> x509.Certificate:
        return self._cert(sans[0] if sans else "leaf", self.leaf_key, "Test Intermediate", self.inter_key,
                          sans=sans, **kw)

    def staple(self, leaf, status=ocsp.OCSPCertStatus.GOOD, next_update_days=5) -> bytes:
        revoked = status == ocsp.OCSPCertStatus.REVOKED
        builder = ocsp.OCSPResponseBuilder().add_response(
            cert=leaf, issuer=self.inter, algorithm=hashes.SHA1(), cert_status=status,
            this_update=NOW - dt.timedelta(days=2), next_update=NOW + dt.timedelta(days=next_update_days),
            revocation_time=NOW - dt.timedelta(days=1) if revoked else None, revocation_reason=None,
        ).responder_id(ocsp.OCSPResponderEncoding.HASH, self.inter)
        return builder.sign(self.inter_key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


def pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def key_pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
