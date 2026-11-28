"""EV-1/R5: public-key and principal parsing hardening.

A key spec must resolve to exactly ONE validated public key — multiline
input would otherwise inject extra allowed_signers entries at verify
time, `.pub` paths must be read as public keys (not pushed through the
private-key export path), and principals must be single tokens."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gj import signing

import signkeys


class CanonicalPubkeyTest(unittest.TestCase):
    def test_valid_line_canonicalized(self):
        line = f"{signkeys.ATT_PUB} some comment"
        self.assertEqual(signing.canonical_pubkey(line), signkeys.ATT_PUB)

    def test_multiline_rejected(self):
        evil = f"{signkeys.ATT_PUB}\nattacker {signkeys.VER_PUB}"
        self.assertIsNone(signing.canonical_pubkey(evil))
        self.assertIsNone(signing.canonical_pubkey(
            f"{signkeys.ATT_PUB}\n{signkeys.VER_PUB}"))

    def test_malformed_rejected(self):
        self.assertIsNone(signing.canonical_pubkey("ssh-ed25519 !!!"))
        self.assertIsNone(signing.canonical_pubkey("not-a-key AAAA"))
        self.assertIsNone(signing.canonical_pubkey("ssh-ed25519"))
        self.assertIsNone(signing.canonical_pubkey(""))
        self.assertIsNone(signing.canonical_pubkey(None))


class KeySpecTest(unittest.TestCase):
    def test_literal_key_with_comment(self):
        spec = f"{signkeys.ATT_PUB} trailing comment"
        self.assertEqual(signing.key_spec_to_pubkey(spec), signkeys.ATT_PUB)

    def test_multiline_spec_rejected(self):
        spec = f"{signkeys.ATT_PUB}\n{signkeys.VER_PUB}"
        with self.assertRaises(RuntimeError):
            signing.key_spec_to_pubkey(spec)

    def test_pub_path_read_directly(self):
        pub = signkeys.ATT_KEY + ".pub"
        self.assertTrue(os.path.exists(pub))
        self.assertEqual(signing.key_spec_to_pubkey("@" + pub),
                         signkeys.ATT_PUB)
        self.assertEqual(signing.key_spec_to_pubkey(pub),
                         signkeys.ATT_PUB)

    def test_private_path_still_works(self):
        self.assertEqual(signing.key_spec_to_pubkey("@" + signkeys.ATT_KEY),
                         signkeys.ATT_PUB)

    def test_multi_key_pub_file_rejected(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".pub", delete=False) as f:
            f.write(f"{signkeys.ATT_PUB}\n{signkeys.VER_PUB}\n")
            path = f.name
        try:
            with self.assertRaises(RuntimeError):
                signing.key_spec_to_pubkey(path)
        finally:
            os.unlink(path)


class PrincipalTest(unittest.TestCase):
    def test_valid(self):
        for p in ("verifier", "attestor-1", "team.alpha", "a@b.c"):
            self.assertTrue(signing.valid_principal(p), p)

    def test_invalid(self):
        for p in ("", "has space", "line\nbreak", "semi;colon",
                  "-lead", ".dot", "@at", " white", "x" * 300):
            self.assertFalse(signing.valid_principal(p), repr(p))


class VerifyHardeningTest(unittest.TestCase):
    def test_valid_signature_still_verifies(self):
        att = {"attestor": "trusted", "artifact": "a" * 64,
               "guarantee": "Provenance",
               "content": {"kind": "Claim", "text": "ok"}}
        sig = signing.sign(signkeys.ATT_KEY, signing.NS_ATTESTATION,
                           signing.attestation_statement(att))
        self.assertTrue(signing.verify(
            signkeys.ATT_PUB, "trusted", signing.NS_ATTESTATION,
            signing.attestation_statement(att), sig))

    def test_multiline_principal_rejected(self):
        att = {"attestor": "trusted", "artifact": "a" * 64,
               "guarantee": "Provenance",
               "content": {"kind": "Claim", "text": "ok"}}
        sig = signing.sign(signkeys.ATT_KEY, signing.NS_ATTESTATION,
                           signing.attestation_statement(att))
        evil = f"trusted\ntrusted {signkeys.VER_PUB}"
        self.assertFalse(signing.verify(
            signkeys.ATT_PUB, evil, signing.NS_ATTESTATION,
            signing.attestation_statement(att), sig))

    def test_multiline_public_key_rejected(self):
        att = {"attestor": "trusted", "artifact": "a" * 64,
               "guarantee": "Provenance",
               "content": {"kind": "Claim", "text": "ok"}}
        sig = signing.sign(signkeys.ATT_KEY, signing.NS_ATTESTATION,
                           signing.attestation_statement(att))
        evil_key = f"{signkeys.ATT_PUB}\ntrusted {signkeys.VER_PUB}"
        self.assertFalse(signing.verify(
            evil_key, "trusted", signing.NS_ATTESTATION,
            signing.attestation_statement(att), sig))

    def test_wrong_key_fails(self):
        att = {"attestor": "trusted", "artifact": "a" * 64,
               "guarantee": "Provenance",
               "content": {"kind": "Claim", "text": "ok"}}
        sig = signing.sign(signkeys.ATT_KEY, signing.NS_ATTESTATION,
                           signing.attestation_statement(att))
        # valid signature but under a key the query ruleset does NOT
        # register for this principal
        self.assertFalse(signing.verify(
            signkeys.VER_PUB, "trusted", signing.NS_ATTESTATION,
            signing.attestation_statement(att), sig))


if __name__ == "__main__":
    unittest.main()
