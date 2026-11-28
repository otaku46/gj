"""Authenticated attestation statements (spec EV-1/D-2 trust path).

Statements are canonical-encoded bytes signed/verified with OpenSSH
`ssh-keygen -Y sign|verify`. The Ruleset registers each trusted
attestor/verifier's PUBLIC key; private keys never enter the ledger.
Signatures are stored base64 in the record's `signature` field.
"""

import base64
import os
import re
import subprocess
import tempfile

from . import canon

NS_ATTESTATION = "gj-attestation"
NS_VERIFICATION = "gj-attestation-verification"

# OpenSSH allowed_signers principals are single tokens; anything with
# whitespace or shell/signing metacharacters could inject extra entries.
_PRINCIPAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,255}$")
_PUBKEY_PREFIXES = ("ssh-", "sk-", "ecdsa-")


def _ssh(*args, input_bytes=None):
    p = subprocess.run(["ssh-keygen", *args], input=input_bytes,
                       capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(
            f"ssh-keygen {' '.join(args[:3])} failed: "
            f"{p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def canonical_pubkey(line):
    """Single-line OpenSSH public key -> canonical 'type base64', or
    None. Rejects multiline input (which would inject extra
    allowed_signers entries), unknown key types and malformed blobs."""
    line = (line or "").strip()
    if not line or "\n" in line or "\r" in line:
        return None
    parts = line.split()
    if len(parts) < 2 or not parts[0].startswith(_PUBKEY_PREFIXES):
        return None
    try:
        base64.b64decode(parts[1], validate=True)
    except Exception:
        return None
    return f"{parts[0]} {parts[1]}"


def valid_principal(principal):
    return bool(_PRINCIPAL_RE.match(principal or ""))


def public_key_of(key_path):
    """Canonical public key line for a key file. `.pub` files are read
    directly (they already are public keys); anything else is a private
    key whose public half is exported via `ssh-keygen -y`."""
    key_path = os.path.expanduser(key_path)
    if key_path.endswith(".pub"):
        with open(key_path) as f:
            lines = [l for l in f.read().splitlines() if l.strip()]
        if len(lines) != 1:
            raise RuntimeError(
                f"{key_path}: .pub file must contain exactly one key")
        canon_key = canonical_pubkey(lines[0])
        if canon_key is None:
            raise RuntimeError(f"{key_path}: invalid public key line")
        return canon_key
    out = _ssh("-y", "-f", key_path)
    canon_key = canonical_pubkey(out.decode())
    if canon_key is None:
        raise RuntimeError(
            f"ssh-keygen -y produced an invalid public key for {key_path}")
    return canon_key


def key_spec_to_pubkey(spec):
    """KEYSPEC: literal single-line `ssh-...`/`sk-...`/`ecdsa-...` key,
    `@path` or bare path (`.pub` read directly, private key exported via
    ssh-keygen -y). Multiline specs are rejected outright."""
    spec = spec.strip()
    if "\n" in spec or "\r" in spec:
        raise RuntimeError("key spec must be a single line")
    if spec.startswith("@"):
        spec = spec[1:]
    canon_key = canonical_pubkey(spec)
    if canon_key is not None:
        return canon_key
    return public_key_of(spec)


def key_spec_resolver():
    return key_spec_to_pubkey


def attestation_statement(att):
    """Canonical bytes the attestor signs: binds attestor, artifact,
    guarantee and content claim — not the signature itself."""
    return canon.encode({
        "kind": "gj-attestation-statement",
        "attestor": att.get("attestor"),
        "artifact": att.get("artifact"),
        "guarantee": att.get("guarantee"),
        "verification": att.get("verification"),
        "content": att.get("content"),
    })


def verification_statement(vp):
    """Canonical bytes the verifier signs: binds the attestation id,
    ruleset, result and verifier identity."""
    return canon.encode({
        "kind": "gj-attestation-verification-statement",
        "attestation": vp.get("attestation"),
        "ruleset": vp.get("ruleset"),
        "result": vp.get("result"),
        "verifier": vp.get("verifier"),
    })


def sign(key_path, namespace, statement):
    """Detached ssh-keygen signature over `statement`, base64-encoded."""
    key_path = os.path.expanduser(key_path)
    with tempfile.TemporaryDirectory() as td:
        data = os.path.join(td, "statement")
        sig = os.path.join(td, "statement.sig")
        with open(data, "wb") as f:
            f.write(statement)
        _ssh("-Y", "sign", "-f", key_path, "-n", namespace, data)
        # ssh-keygen writes <data>.sig
        sig_path = data + ".sig"
        if not os.path.exists(sig_path):
            raise RuntimeError("ssh-keygen produced no signature")
        with open(sig_path, "rb") as f:
            return base64.b64encode(f.read()).decode()


def verify(public_key, principal, namespace, statement, signature_b64):
    """True when `signature_b64` verifies under `public_key` for
    `principal` in `namespace` over `statement`. Any failure (bad key,
    missing tool, malformed sig, invalid principal/key syntax) is False —
    unsigned/forged statements simply never reach Attested."""
    if not valid_principal(principal):
        return False
    canon_key = canonical_pubkey(public_key)
    if canon_key is None:
        return False
    try:
        sig = base64.b64decode(signature_b64)
    except Exception:
        return False
    with tempfile.TemporaryDirectory() as td:
        allowed = os.path.join(td, "allowed_signers")
        data = os.path.join(td, "statement")
        sigf = os.path.join(td, "statement.sig")
        with open(allowed, "w") as f:
            f.write(f"{principal} {canon_key}\n")
        with open(data, "wb") as f:
            f.write(statement)
        with open(sigf, "wb") as f:
            f.write(sig)
        p = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", allowed,
             "-I", principal, "-n", namespace, "-s", sigf],
            input=statement, capture_output=True)
        return p.returncode == 0
