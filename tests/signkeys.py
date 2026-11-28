"""Real ed25519 signing fixtures for attestation tests (spec EV-1).

Generates one keypair per role on first import and exposes helpers that
attach valid ssh-keygen signatures to Attestation /
AttestationVerification payloads, mirroring `gj attest --key-file` and
`gj attest-verify --key-file`.
"""

import os
import subprocess
import tempfile

from gj import signing

_DIR = tempfile.mkdtemp(prefix="gj-test-keys-")


def _keypair(name):
    path = os.path.join(_DIR, name)
    if not os.path.exists(path):
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", path, "-q"],
            check=True, capture_output=True)
    return path


ATT_KEY = _keypair("attestor")
VER_KEY = _keypair("verifier")
ATT_PUB = signing.public_key_of(ATT_KEY)
VER_PUB = signing.public_key_of(VER_KEY)
VERIFIER = "verifier"


def attestor_rule(principal="trusted", guarantees="Provenance",
                  public_key=ATT_PUB):
    rule = {"principal": principal, "allowed_guarantees": guarantees}
    if public_key:
        rule["public_key"] = public_key
    return rule


def verifier_rule(principal=VERIFIER, public_key=VER_PUB):
    rule = {"principal": principal}
    if public_key:
        rule["public_key"] = public_key
    return rule


def sign_attestation(att):
    """Return a copy of the Attestation payload with a valid signature."""
    att = dict(att)
    att["signature"] = signing.sign(
        ATT_KEY, signing.NS_ATTESTATION,
        signing.attestation_statement(att))
    return att


def sign_verification(vp, verifier=VERIFIER, key=VER_KEY):
    """Return a copy of the AttestationVerification payload carrying
    `verifier` plus a valid signature over the verification statement."""
    vp = dict(vp)
    vp["verifier"] = verifier
    vp["signature"] = signing.sign(
        key, signing.NS_VERIFICATION, signing.verification_statement(vp))
    return vp
