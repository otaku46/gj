"""Canonical authority transactions for tests.

Only the canonical forms count as verified grants/revocations
(N2-R7/R10): a Grant/Revoke AuthorityChange must share its
transaction with a confirmed Level-2 Accept Judgment bound to the
ContextSnapshot-sealed cut. `revoke_tx` mirrors what `gj revoke`
publishes (SE-2).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gj import records
from gj.cli import VOCABULARY_VERSION


def revoke_tx(ledger, target, granter, principal, recorder=None):
    """Publish ContextSnapshot + confirmed Level-2 Accept Judgment +
    AuthorityChange{kind:Revoke} — parity with `gj revoke`.

    `granter` is the Delegate authority under which the revocation is
    performed; `principal` is that authority's holder (the judgment's
    confirmation principal and the change recorder)."""
    recorder = recorder or principal
    head = ledger.head()
    ctx = records.mk(
        "ContextSnapshot", as_of_revision=head, operation="op",
        ruleset="r", observations=[], inventory=[], evidence_inputs=[])
    ctx_oid = records.oid("ContextSnapshot", ctx)
    jp = records.mk(
        "Judgment",
        target=records.subject("authority", authority=target),
        level="Level2", conclusion="Accept",
        claim=records.claim("DesignChoice", "revoke authority"),
        reason=records.reason("revoke authority"),
        scope=records.scope_declared_empty(), premises="0" * 64,
        evidence=[], recorder=recorder,
        confirmation=records.mk(
            "AuthorityRef", principal=principal, grant=granter,
            operation="Delegate"),
        acceptance=records.mk(
            "Acceptance", strength="Strong", maturity="Initial",
            defeat_tolerance="Ordinary"),
        vocabulary_version=VOCABULARY_VERSION,
        evaluation_cut={"ledger_revision": head, "operation": "op",
                        "context": ctx_oid, "ruleset": "r"},
        derived_from=[], supersedes=[], dispositions=[])
    j_oid = records.oid("Judgment", jp)
    ch = records.mk("AuthorityChange", kind="Revoke", authority=target,
                    judgment=j_oid, recorder=recorder)
    return ledger.publish([
        ("ctx", "ContextSnapshot", ctx),
        ("j", "Judgment", jp),
        ("chg", "AuthorityChange", ch)])


def grant_tx(ledger, auth, granter, grantor, recorder=None):
    """Publish Authority + bound Judgment + AuthorityChange{Grant} —
    parity with `gj grant` (SE-2, N2-R7/R9).

    `auth` must already carry `grantor`, `grant_cut` (with
    ledger_revision = the current head, i.e. the publish parent),
    `parent_grant` and a whole-domain scope. `granter` is the parent
    AuthorityId; `grantor` is the delegating principal (the parent
    authority's holder)."""
    recorder = recorder or grantor
    auth_oid = records.oid("Authority", auth)
    jp = records.mk(
        "Judgment",
        target=records.subject("authority", authority=auth_oid),
        level="Level2", conclusion="Accept",
        claim=records.claim("DesignChoice", "delegate authority"),
        reason=records.reason("delegate authority"),
        scope=records.scope_declared_empty(), premises="0" * 64,
        evidence=[], recorder=recorder,
        confirmation=records.mk(
            "AuthorityRef", principal=grantor, grant=granter,
            operation="Delegate"),
        acceptance=records.mk(
            "Acceptance", strength="Strong", maturity="Initial",
            defeat_tolerance="Ordinary"),
        vocabulary_version=VOCABULARY_VERSION,
        evaluation_cut=auth["grant_cut"],
        derived_from=[], supersedes=[], dispositions=[])
    j_oid = records.oid("Judgment", jp)
    ch = records.mk("AuthorityChange", kind="Grant",
                    authority=auth_oid, judgment=j_oid,
                    recorder=recorder)
    return ledger.publish([
        ("a", "Authority", auth),
        ("j", "Judgment", jp),
        ("c", "AuthorityChange", ch)])
