"""Canonicalization and store tests for the gj MVP."""

import hashlib
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gj import canon, cli, records
from gj.store import Ledger, StaleParent


def edge_payload(kind, **extra):
    base = {"from": "a" * 64, "to": "b" * 64,
            "confirmation": {"guard": {"state": "Declared", "conditions": []},
                             "recorder": "tester", "authority": "c" * 64,
                             "evaluation_cut": {"ledger_revision": "d" * 64,
                                                "operation": "op",
                                                "context": "e" * 64,
                                                "ruleset": "f" * 64},
                             "evidence": []}}
    base.update(extra)
    return records.mk(kind, **base)


class EdgeCanonicalizationTest(unittest.TestCase):
    def test_all_edge_kinds_require_from_to(self):
        for kind in ("Supports", "Qualifies", "Defeats",
                     "Resolves", "AcknowledgesTension"):
            with self.subTest(kind=kind):
                extra = {}
                if kind == "Qualifies":
                    extra["condition"] = {"state": "Declared", "conditions": []}
                if kind == "Resolves":
                    extra["selected"] = ["j" * 64]
                payload = edge_payload(kind, **extra)
                # hash must compute end-to-end from the canonical form
                oid = records.oid(kind, payload)
                self.assertEqual(len(oid), 64)
                self.assertIn("from", payload)
                self.assertIn("to", payload)

    def test_edge_missing_from_rejected(self):
        with self.assertRaises(ValueError):
            records.mk("Defeats", to="b" * 64,
                       confirmation=edge_payload("Supports")["confirmation"])

    def test_selected_is_canonical_set(self):
        p1 = edge_payload("Resolves", selected=["b" * 64, "a" * 64])
        p2 = edge_payload("Resolves", selected=["a" * 64, "b" * 64])
        self.assertEqual(records.oid("Resolves", p1), records.oid("Resolves", p2))


class StorePublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = Ledger.create(self.tmp)

    def test_stale_expected_parent_rejected(self):
        r1, _ = self.ledger.publish([("x", "Revision",
                                      {"records": []})])
        # expected_parent=None means "don't check" -> allowed
        self.ledger.publish([("y", "Revision", {"records": []})],
                            expected_parent=None)
        # a stale explicit parent must fail, not silently rebase
        with self.assertRaises(StaleParent):
            self.ledger.publish([("z", "Revision", {"records": []})],
                                expected_parent="0" * 64)
        # the current head works for a fresh evaluation
        rid, _ = self.ledger.publish([("w", "Revision", {"records": []})],
                                     expected_parent=self.ledger.head())
        self.assertIsNotNone(rid)

    def _manifest(self, key):
        premise = records.mk(
            "Premise", key=key, expected=records.scalar_text("v"),
            provider="test", observation_condition="c",
            baseline_revision="0" * 64)
        return records.mk("PremiseManifest", status="Declared",
                          entries=[premise])

    def test_revision_chain_visible(self):
        rid1, _ = self.ledger.publish([("a", "PremiseManifest",
                                        self._manifest("k1"))])
        rid2, _ = self.ledger.publish([("b", "PremiseManifest",
                                        self._manifest("k2"))],
                                      expected_parent=rid1)
        objs = self.ledger.visible_objects(rid2)
        rts = sorted(rt for rt, _ in objs.values())
        self.assertEqual(rts, ["PremiseManifest", "PremiseManifest"])


class AuthorityRevocationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = Ledger.create(self.tmp)
        scope = records.scope_declared_empty()
        genesis = records.mk(
            "Authority", principal="alice",
            operations=["ConfirmJudgment", "Delegate"], scope=scope)
        gid = records.oid("Authority", genesis)
        child = records.mk(
            "Authority", principal="bob", operations=["ConfirmJudgment"],
            scope=scope, grantor="alice",
            grant_cut={"ledger_revision": "0" * 64, "operation": "op",
                       "context": "c" * 64, "ruleset": "r" * 64},
            parent_grant=gid)
        cid = records.oid("Authority", child)
        self.ledger.publish([
            ("g", "Authority", genesis), ("c", "Authority", child)])
        # before revocation bob holds ConfirmJudgment
        self.assertEqual(
            cli._authority_for(self.ledger, "bob", "ConfirmJudgment"), cid)
        revoke = records.mk(
            "AuthorityChange", kind="Revoke", authority=cid,
            judgment="j" * 64, recorder="alice")
        self.ledger.publish([("r", "AuthorityChange", revoke)])
        # after revocation bob's grant (and any descendant) is dead
        self.assertIsNone(
            cli._authority_for(self.ledger, "bob", "ConfirmJudgment"))
        self.assertIsNotNone(
            cli._authority_for(self.ledger, "alice", "ConfirmJudgment"))

    def test_ancestor_revocation_propagates(self):
        # SE-2: revoking a parent grant kills descendant grants too.
        ledger = Ledger.create(tempfile.mkdtemp())
        scope = records.scope_declared_empty()
        cut = {"ledger_revision": "0" * 64, "operation": "op",
               "context": "c" * 64, "ruleset": "r" * 64}
        root = records.mk("Authority", principal="root",
                          operations=["ConfirmJudgment", "Delegate"],
                          scope=scope)
        rid_ = records.oid("Authority", root)
        mid = records.mk("Authority", principal="mid",
                         operations=["ConfirmJudgment", "Delegate"],
                         scope=scope, grantor="root", grant_cut=cut,
                         parent_grant=rid_)
        mid_id = records.oid("Authority", mid)
        leaf = records.mk("Authority", principal="leaf",
                          operations=["ConfirmJudgment"], scope=scope,
                          grantor="mid", grant_cut=cut, parent_grant=mid_id)
        leaf_id = records.oid("Authority", leaf)
        ledger.publish([("r", "Authority", root), ("m", "Authority", mid),
                        ("l", "Authority", leaf)])
        self.assertEqual(
            cli._authority_for(ledger, "leaf", "ConfirmJudgment"), leaf_id)
        # revoke the MIDDLE grant: leaf must lose authority via the chain
        ledger.publish([("rv", "AuthorityChange", records.mk(
            "AuthorityChange", kind="Revoke", authority=mid_id,
            judgment="j" * 64, recorder="root"))])
        self.assertIsNone(
            cli._authority_for(ledger, "leaf", "ConfirmJudgment"))
        self.assertIsNotNone(
            cli._authority_for(ledger, "root", "ConfirmJudgment"))


class ConflictGroupingTest(unittest.TestCase):
    def _judgment(self, anchor, confirmed=True):
        return records.mk(
            "Judgment",
            target=records.subject("change_anchor", anchor=anchor),
            level="Level2", conclusion="Accept",
            claim=records.claim("DesignChoice", "x"),
            reason=records.reason("x"),
            scope=records.scope_declared_empty(),
            premises="m" * 64, evidence=[], recorder="a",
            confirmation=({"principal": "a", "grant": "g" * 64,
                           "operation": "ConfirmJudgment"}
                          if confirmed else None),
            acceptance=records.mk("Acceptance", strength="Strong",
                                  maturity="Initial",
                                  defeat_tolerance="Ordinary"),
            vocabulary_version="v", evaluation_cut={"ledger_revision": "0" * 64,
                "operation": "op", "context": "c" * 64, "ruleset": "r" * 64},
            derived_from=[], supersedes=[], dispositions=[])

    def test_same_change_different_anchors_grouped(self):
        # two anchors (different jj ops) of the SAME change must group
        objs = {}
        for op in ("op1", "op2"):
            snap = records.mk(
                "RealizationSnapshot", change="chg1", operation=op,
                commit="c" * 64, tree="t" * 64, captured_by="a",
                captured_at=1)
            sid = records.oid("RealizationSnapshot", snap)
            anchor = records.mk("ChangeAnchor", change="chg1",
                                operation=op, snapshot=sid)
            aid = records.oid("ChangeAnchor", anchor)
            objs[sid] = ("RealizationSnapshot", snap)
            objs[aid] = ("ChangeAnchor", anchor)
            j = self._judgment(aid)
            jid = records.oid("Judgment", j)
            objs[jid] = ("Judgment", j)
        groups = cli._confirmed_by_target(objs)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(next(iter(groups.values()))), 2)


class EvidenceStandingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = Ledger.create(self.tmp)

    def test_recorded_only_then_unavailable(self):
        h = self.ledger.put_artifact(b"output")
        cap = records.mk(
            "EvidenceCapsule",
            target=records.subject("change_anchor", anchor="a" * 64),
            claim=records.claim("Observation", "t"),
            scope=records.scope_declared_empty(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=h, support_strength="Direct")
        eid = records.oid("EvidenceCapsule", cap)
        objs = {eid: ("EvidenceCapsule", cap)}
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "RecordedOnly")
        # losing a REPLAY input must not destroy the acquisition record
        ev = records.mk(
            "EvidenceEvent", evidence=eid, kind="ResourceUnavailable",
            recorder="a", observed_at=2, reason="runner gone",
            unavailable_resource="runner")
        evid = records.oid("EvidenceEvent", ev)
        objs[evid] = ("EvidenceEvent", ev)
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "RecordedOnly")
        # losing the artifact itself makes it Unavailable
        ev2 = records.mk(
            "EvidenceEvent", evidence=eid, kind="ResourceUnavailable",
            recorder="a", observed_at=3, reason="store pruned",
            unavailable_resource="artifact")
        evid2 = records.oid("EvidenceEvent", ev2)
        objs[evid2] = ("EvidenceEvent", ev2)
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "Unavailable")

    def _anchor_chain(self, objs, commit="c" * 64):
        """Register anchor->snapshot->commit objects and return anchor oid."""
        snap = records.mk(
            "RealizationSnapshot", change="chg1", operation="op1",
            commit=commit, tree="t" * 64, captured_by="a", captured_at=1)
        sid = records.oid("RealizationSnapshot", snap)
        anch = records.mk("ChangeAnchor", change="chg1", operation="op1",
                          snapshot=sid)
        aid = records.oid("ChangeAnchor", anch)
        objs[sid] = ("RealizationSnapshot", snap)
        objs[aid] = ("ChangeAnchor", anch)
        return aid

    def _vr(self, criterion, runner="local-shell", env="e" * 64,
            commit="c" * 64, result="pass"):
        return records.mk(
            "VerificationRecord", commit=commit, runner=runner,
            environment=env, criterion=criterion, result=result,
            obligation={"requirement_version": "r", "template_key": "t",
                        "target": "x",
                        "scope": {"state": "Declared", "conditions": []}})

    def _vrec_event(self, eid, vrid):
        ev = records.mk(
            "EvidenceEvent", evidence=eid, kind="VerificationRecorded",
            recorder="a", observed_at=9, verification=vrid)
        return records.oid("EvidenceEvent", ev), ("EvidenceEvent", ev)

    def test_replayable_requires_bound_verification(self):
        h = self.ledger.put_artifact(b"output")
        spec = {"runner": "local-shell", "environment": "e" * 64,
                "criterion": h, "closure": [h]}
        objs0 = {}
        aid = self._anchor_chain(objs0)
        target = records.subject("change_anchor", anchor=aid)
        cap = records.mk(
            "EvidenceCapsule", target=target,
            claim=records.claim("Observation", "t"),
            scope=records.scope_declared_empty(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=h, support_strength="Direct", replay_spec=spec)
        eid = records.oid("EvidenceCapsule", cap)
        objs = dict(objs0)
        objs[eid] = ("EvidenceCapsule", cap)
        # spec+closure alone is provenance -> RecordedOnly
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "RecordedOnly")
        # a VerificationRecord exists but is NOT linked via event -> still
        # RecordedOnly (spec 1.2: capsule.verification_result is legacy)
        vr = self._vr(criterion=h)
        vrid = records.oid("VerificationRecord", vr)
        objs[vrid] = ("VerificationRecord", vr)
        cap_vr = records.mk(
            "EvidenceCapsule", target=target,
            claim=records.claim("Observation", "t"),
            scope=records.scope_declared_empty(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=h, support_strength="Direct", replay_spec=spec,
            verification_result=vrid)
        eid_vr = records.oid("EvidenceCapsule", cap_vr)
        objs[eid_vr] = ("EvidenceCapsule", cap_vr)
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid_vr), "RecordedOnly")
        # link it via VerificationRecorded event -> all bindings match ->
        # Replayable (pass/fail irrelevant to reproducibility)
        evid, evp = self._vrec_event(eid, vrid)
        objs[evid] = evp
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "Replayable")
        # each broken binding stays RecordedOnly — the good link must be
        # absent so only the broken record is considered
        evid, _ = self._vrec_event(eid, vrid)
        for name, kw in {
            "runner_mismatch": {"runner": "other-runner"},
            "env_mismatch": {"env": "other-env"},
            "commit_mismatch": {"commit": "9" * 64},
            "criterion_mismatch": {"criterion": "0" * 64},
        }.items():
            with self.subTest(gate=name):
                kw.setdefault("criterion", h)
                bad = self._vr(**kw)
                bvid = records.oid("VerificationRecord", bad)
                o2 = {k: v for k, v in objs.items() if k != evid}
                o2[bvid] = ("VerificationRecord", bad)
                bevid, bevp = self._vrec_event(eid, bvid)
                o2[bevid] = bevp
                self.assertEqual(
                    cli._evidence_standing(self.ledger, o2, eid),
                    "RecordedOnly")
        # a failing run is still Replayable (result kept separately)
        vfail = self._vr(criterion=h, result="fail")
        vfid = records.oid("VerificationRecord", vfail)
        o3 = {k: v for k, v in objs.items() if k != evid}
        o3[vfid] = ("VerificationRecord", vfail)
        fevid, fevp = self._vrec_event(eid, vfid)
        o3[fevid] = fevp
        self.assertEqual(
            cli._evidence_standing(self.ledger, o3, eid), "Replayable")

    def _attested_setup(self):
        """objs with ruleset + attestation + AttestationVerification +
        events wired for a fully valid Attested."""
        h = self.ledger.put_artifact(b"output")
        target = records.subject("change_anchor", anchor="a" * 64)
        cap = records.mk(
            "EvidenceCapsule", target=target,
            claim=records.claim("Observation", "t"),
            scope=records.scope_declared_empty(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=h, support_strength="Direct")
        eid = records.oid("EvidenceCapsule", cap)
        rs = records.mk(
            "Ruleset", vocabulary_version="v", derivation_version="d",
            providers=[], trusted_attestors=[records.mk(
                "AttestorRule", principal="trusted",
                allowed_guarantees="Provenance")],
            reuse_rules=[])
        rid_ = records.oid("Ruleset", rs)
        with open(os.path.join(self.ledger.root, "config.json"), "w") as f:
            json.dump({"Ruleset": rid_}, f)
        att = records.mk(
            "Attestation", attestor="trusted", artifact=h,
            guarantee="Provenance", content=records.claim("Observation", "ok"),
            captured_at=1)
        aid = records.oid("Attestation", att)
        av = records.mk(
            "AttestationVerification", attestation=aid, ruleset=rid_,
            result="pass", observed_at=1)
        avid = records.oid("AttestationVerification", av)
        ev1 = records.mk(
            "EvidenceEvent", evidence=eid, kind="AttestationAdded",
            recorder="a", observed_at=2, attestation=aid)
        ev2 = records.mk(
            "EvidenceEvent", evidence=eid, kind="VerificationRecorded",
            recorder="a", observed_at=3, verification=avid)
        objs = {eid: ("EvidenceCapsule", cap), rid_: ("Ruleset", rs),
                aid: ("Attestation", att), avid: ("AttestationVerification", av),
                records.oid("EvidenceEvent", ev1): ("EvidenceEvent", ev1),
                records.oid("EvidenceEvent", ev2): ("EvidenceEvent", ev2)}
        return objs, eid, h, cap, att, aid, avid, rs, rid_

    def test_attested_requires_bound_verification(self):
        objs, eid, h, cap, att, aid, avid, rs, rid_ = self._attested_setup()
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "Attested")

    def test_attested_each_gate(self):
        objs, eid, h, cap, att, aid, avid, rs, rid_ = self._attested_setup()
        evid1 = next(o for o, (rt, p) in objs.items()
                     if rt == "EvidenceEvent" and p.get("kind") == "AttestationAdded")
        evid2 = next(o for o, (rt, p) in objs.items()
                     if rt == "EvidenceEvent" and p.get("kind") == "VerificationRecorded")

        def standing_with(att_payload=None, av_payload=None,
                          drop=(), extra=None):
            o = {k: v for k, v in objs.items() if k not in drop}
            o.update(extra or {})
            if att_payload is not None:
                naid = records.oid("Attestation", att_payload)
                o[naid] = ("Attestation", att_payload)
                # rewire the AttestationAdded event to the new attestation
                ev = records.mk(
                    "EvidenceEvent", evidence=eid, kind="AttestationAdded",
                    recorder="a", observed_at=2, attestation=naid)
                o[evid1] = ("EvidenceEvent", ev)
            if av_payload is not None:
                navid = records.oid("AttestationVerification", av_payload)
                o[navid] = ("AttestationVerification", av_payload)
                ev = records.mk(
                    "EvidenceEvent", evidence=eid,
                    kind="VerificationRecorded", recorder="a",
                    observed_at=3, verification=navid)
                o[evid2] = ("EvidenceEvent", ev)
            return cli._evidence_standing(self.ledger, o, eid)

        # baseline sanity
        self.assertEqual(standing_with(), "Attested")
        cases = {
            # verification of a DIFFERENT attestation cannot attest this one
            "unrelated_attestation": (
                records.mk("Attestation", attestor="trusted", artifact=h,
                           guarantee="Provenance",
                           content=records.claim("Observation", "other"),
                           captured_at=1),
                records.mk("AttestationVerification", attestation="f" * 64,
                           ruleset=rid_, result="pass", observed_at=1)),
            # failed authenticity check
            "fail_result": (
                att,
                records.mk("AttestationVerification", attestation=aid,
                           ruleset=rid_, result="fail", observed_at=1)),
            # missing VerificationRecorded link
            "no_event": (None, None),
            # artifact mismatch
            "wrong_artifact": (
                records.mk("Attestation", attestor="trusted",
                           artifact="0" * 64, guarantee="Provenance",
                           content=records.claim("Observation", "ok"),
                           captured_at=1), None),
            # untrusted attestor
            "untrusted": (
                records.mk("Attestation", attestor="mallory", artifact=h,
                           guarantee="Provenance",
                           content=records.claim("Observation", "ok"),
                           captured_at=1), None),
            # guarantee not allowed by the rule
            "bad_guarantee": (
                records.mk("Attestation", attestor="trusted", artifact=h,
                           guarantee="VerificationResult",
                           content=records.claim("Observation", "ok"),
                           captured_at=1), None),
        }
        for name, (ap, avp) in cases.items():
            with self.subTest(gate=name):
                if name == "no_event":
                    self.assertEqual(
                        standing_with(drop=(evid2,)), "RecordedOnly")
                elif name == "unrelated_attestation":
                    # attestation points at 'other' content; verification
                    # still names the ORIGINAL aid -> mismatch
                    self.assertEqual(
                        standing_with(att_payload=ap, av_payload=avp),
                        "RecordedOnly")
                else:
                    self.assertEqual(
                        standing_with(att_payload=ap, av_payload=avp),
                        "RecordedOnly")
        # attestation record itself missing
        self.assertEqual(
            standing_with(drop=(next(o for o,(rt,p) in objs.items()
                                     if rt=="Attestation"),)), "RecordedOnly")


    def test_missing_artifact_is_unavailable(self):
        cap = records.mk(
            "EvidenceCapsule",
            target=records.subject("change_anchor", anchor="a" * 64),
            claim=records.claim("Observation", "t"),
            scope=records.scope_declared_empty(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact="0" * 64, support_strength="Direct")
        eid = records.oid("EvidenceCapsule", cap)
        objs = {eid: ("EvidenceCapsule", cap)}
        self.assertEqual(
            cli._evidence_standing(self.ledger, objs, eid), "Unavailable")


class ManifestStatusTest(unittest.TestCase):
    """_manifest_status aggregation: reference/type/status problems are
    Unknown; confirmed Drifted beats Unknown regardless of order; an
    empty Declared manifest is Fresh."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.objs = {}

    def _pub(self, rt, payload):
        oid = records.oid(rt, payload)
        self.objs[oid] = (rt, payload)
        return oid

    def _premise(self, key, expected):
        return records.mk(
            "Premise", key=key, expected=records.scalar_text(expected),
            provider="local-file-sha256", observation_condition="c",
            baseline_revision="0" * 64)

    def _manifest(self, entries, status="Declared"):
        return self._pub("PremiseManifest",
                         records.mk("PremiseManifest", status=status,
                                    entries=entries))

    def _file(self, name, content):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(content)
        return hashlib.sha256(content.encode()).hexdigest()

    def status(self, mid):
        return cli._manifest_status(self.objs, mid, self.tmp)

    def test_empty_declared_is_fresh(self):
        mid = self._manifest([])
        self.assertEqual(self.status(mid), "Fresh")

    def test_missing_reference_is_unknown(self):
        self.assertEqual(self.status("f" * 64), "Unknown")
        self.assertEqual(self.status(None), "Unknown")

    def test_wrong_type_is_unknown(self):
        bogus = "e" * 64
        self.objs[bogus] = ("Judgment", {"x": 1})
        self.assertEqual(self.status(bogus), "Unknown")

    def test_undeclared_status_is_unknown(self):
        mid = self._manifest([], status="Retired")
        self.assertEqual(self.status(mid), "Unknown")

    def test_fresh_entries(self):
        digest = self._file("ok.txt", "hello")
        mid = self._manifest([self._premise("ok.txt", digest)])
        self.assertEqual(self.status(mid), "Fresh")

    def test_drifted_entry(self):
        self._file("ok.txt", "hello")
        mid = self._manifest([self._premise("ok.txt", "0" * 64)])
        self.assertEqual(self.status(mid), "Drifted")

    def test_unobservable_entry_is_unknown_not_drifted(self):
        mid = self._manifest([self._premise("gone.txt", "0" * 64)])
        self.assertEqual(self.status(mid), "Unknown")

    def test_drifted_beats_unknown_regardless_of_order(self):
        self._file("ok.txt", "hello")
        digest = self._file("ok2.txt", "world")
        drifted = self._premise("ok.txt", "0" * 64)
        unknown = self._premise("gone.txt", "0" * 64)
        fresh = self._premise("ok2.txt", digest)
        # unknown listed before drifted must still aggregate to Drifted
        mid1 = self._manifest([unknown, drifted, fresh])
        mid2 = self._manifest([fresh, drifted, unknown])
        self.assertEqual(self.status(mid1), "Drifted")
        self.assertEqual(self.status(mid2), "Drifted")

    def test_unknown_only_is_unknown(self):
        mid = self._manifest([self._premise("gone.txt", "0" * 64)])
        self.assertEqual(self.status(mid), "Unknown")


if __name__ == "__main__":
    unittest.main()
