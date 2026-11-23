"""Rust port parity: `gj-rs` must match `python3 -m gj` on real jj+gj
ledgers — both directions (Python-written and Rust-written) across the
dialectic scenarios in rust/parity_check.py.
Skipped when the Rust binary has not been built."""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUST_BIN = os.path.join(ROOT, "rust", "target", "debug", "gj-rs")
PARITY = os.path.join(ROOT, "rust", "parity_check.py")


class RustWhyParityTest(unittest.TestCase):
    def test_why_parity_across_scenarios(self):
        if not os.path.exists(RUST_BIN):
            self.skipTest("gj-rs not built (cd rust && cargo build)")
        p = subprocess.run(
            [sys.executable, PARITY], cwd=ROOT,
            capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0,
                         f"parity failures:\n{p.stdout}\n{p.stderr}")
        self.assertIn("PASS", p.stdout)


if __name__ == "__main__":
    unittest.main()
