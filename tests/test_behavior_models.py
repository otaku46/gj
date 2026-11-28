"""Connect behavior/*.behavior.toml models to executable Python tests.

Each test class mirrors one Surv behavior model and asserts the same
invariants against the real implementation, so a counterexample found by
`surc verify` has a Python-side reproduction and implementation drift is
caught by `python -m unittest`.

- ledger_replay        -> Ledger.publish_idempotent (spec ID-5)
- authority_revocation -> cli._authority_for at historical vs current cuts
- grounded_cut         -> cli._grounded_extension (VS-1 attack fragment;
                          the model's replace/inside vars need scoped
                          supersedes, which is not yet implemented)
- evidence standing    -> cli._evidence_rules decision table (spec EV-2)
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gj import cli, records
from gj.store import KeyConflict, Ledger, StaleParent

import signkeys
import authority_tx


def _scope():
    return records.scope_declared_empty()


def _cut(rid="0" * 64):
    return {"ledger_revision": rid, "operation": "op",
            "context": "c" * 64, "ruleset": "r" * 64}


def _authority(principal, ops, grantor=None, parent=None):
    kw = {}
    if grantor:
        kw = {"grantor": grantor, "grant_cut": _cut(), "parent_grant": parent}
    return records.mk("Authority", principal=principal, operations=ops,
                      scope=_scope(), **kw)


def _defeat(src, dst, guarded=False):
    if guarded == "kv":
        conds = [{"key": "k",
                  "equals": {"kind": "Text", "text_value": "v"}}]
    else:
        conds = ([{"field": "x"}] if guarded else [])
    guard = {"state": "Declared", "conditions": conds}
    conf = {"guard": guard, "recorder": "t", "authority": "a" * 64,
            "evaluation_cut": _cut(), "evidence": []}
    return records.mk("Defeats", **{"from": src, "to": dst,
                                    "confirmation": conf})


class LedgerReplayModelTest(unittest.TestCase):
    """behavior/ledger_replay.behavior.toml — one key, two inputs, one
    parent update. Invariants: single_publication,
    stale_does_not_consume_key, replay_returns_committed_result."""

    def setUp(self):
        self.ledger = Ledger.create(tempfile.mkdtemp())

    def _rec(self, tag):
        return records.mk("PremiseManifest", status="Declared",
                          entries=[records.mk(
                              "Premise", key="k", expected=records.scalar_text(tag),
                              provider="t", observation_condition="c",
                              baseline_revision="0" * 64)])

    def test_single_publication_and_replay(self):
        head = self.ledger.head()
        rid1, labels = self.ledger.publish_idempotent(
            [("m", "PremiseManifest", self._rec("v1"))],
            expected_parent=head, source="s", event_id="e",
            input_digest="d1", result_ids=["m"])
        self.assertIsNotNone(rid1)
        revs_after_commit = self.ledger.head()
        # replay_same_input: same key + same digest returns committed result
        rid2, payload = self.ledger.publish_idempotent(
            [("m", "PremiseManifest", self._rec("v1"))],
            expected_parent=self.ledger.head(), source="s", event_id="e",
            input_digest="d1", result_ids=["m"])
        self.assertIsNone(rid2)
        self.assertEqual(payload["event_id"], "e")
        # single_publication: no new revision was published
        self.assertEqual(self.ledger.head(), revs_after_commit)

    def test_reject_different_input(self):
        self.ledger.publish_idempotent(
            [("m", "PremiseManifest", self._rec("v1"))],
            expected_parent=self.ledger.head(), source="s", event_id="e",
            input_digest="d1", result_ids=["m"])
        with self.assertRaises(KeyConflict):
            self.ledger.publish_idempotent(
                [("m", "PremiseManifest", self._rec("v2"))],
                expected_parent=self.ledger.head(), source="s",
                event_id="e", input_digest="d2", result_ids=["m"])

    def test_stale_does_not_consume_key(self):
        # establish a real head first (None means "don't check")
        self.ledger.publish([("i", "PremiseManifest", self._rec("init"))])
        head = self.ledger.head()
        # advance the parent out from under the caller (model: advance_parent)
        self.ledger.publish([("x", "PremiseManifest", self._rec("other"))],
                            expected_parent=head)
        # reject_stale: stale expected_parent must fail BEFORE consuming key
        with self.assertRaises(StaleParent):
            self.ledger.publish_idempotent(
                [("m", "PremiseManifest", self._rec("v1"))],
                expected_parent=head, source="s", event_id="e",
                input_digest="d1", result_ids=["m"])
        # reprepare + commit: retry against the fresh head succeeds —
        # the earlier stale attempt did not burn the event id
        rid, _ = self.ledger.publish_idempotent(
            [("m", "PremiseManifest", self._rec("v1"))],
            expected_parent=self.ledger.head(), source="s", event_id="e",
            input_digest="d1", result_ids=["m"])
        self.assertIsNotNone(rid)


class AuthorityRevocationModelTest(unittest.TestCase):
    """behavior/authority_revocation.behavior.toml — a confirmation
    prepared under a parent grant must be denied after ancestor
    revocation, while an already-committed confirmation stays visible at
    its historical cut. Invariants: denied_after_ancestor_revocation,
    historical_confirmation_remains_visible."""

    def setUp(self):
        self.ledger = Ledger.create(tempfile.mkdtemp())
        root = _authority("root", ["ConfirmJudgment", "Delegate"])
        root_id = records.oid("Authority", root)
        # N2-R10: the root grant is not revocable through the normal
        # path, so the revocable ancestor sits one level down. Each
        # delegation is issued by a canonical grant transaction in
        # order — grant_cut.ledger_revision must name the parent
        # revision (N2-R7).
        self.ledger.publish([("r", "Authority", root)])
        rev_root = self.ledger.head()
        mid = _authority("mid", ["ConfirmJudgment", "Delegate"],
                         grantor="root", parent=root_id)
        mid["grant_cut"] = {**_cut(), "ledger_revision": rev_root}
        mid_id = records.oid("Authority", mid)
        authority_tx.grant_tx(self.ledger, mid, root_id, "root")
        rev_mid = self.ledger.head()
        child = _authority("child", ["ConfirmJudgment"],
                           grantor="mid", parent=mid_id)
        child["grant_cut"] = {**_cut(), "ledger_revision": rev_mid}
        child_id = records.oid("Authority", child)
        authority_tx.grant_tx(self.ledger, child, mid_id, "mid")
        self.child_id = child_id
        self.mid_id = mid_id
        self.root_id = root_id
        # prepare + commit_early: grants published in order, child
        # holds authority at this cut
        self.rev_early = self.ledger.head()
        self.assertEqual(
            cli._authority_for(self.ledger, "child",
                               "ConfirmJudgment", rid=self.rev_early),
            child_id)

    def _revoke(self, target, recorder="root"):
        # N2-R10: only the canonical revoke transaction counts — the
        # granter is the root authority held by `recorder`
        return authority_tx.revoke_tx(
            self.ledger, target, self.root_id, recorder)

    def test_late_attempt_denied_after_own_revocation(self):
        self._revoke(self.child_id)
        rev_late = self.ledger.head()
        # publish_queued_confirmation evaluated at the NEW cut: denied
        self.assertIsNone(
            cli._authority_for(self.ledger, "child",
                               "ConfirmJudgment", rid=rev_late))
        # read_historical_confirmation at the early cut: still visible
        self.assertEqual(
            cli._authority_for(self.ledger, "child",
                               "ConfirmJudgment", rid=self.rev_early),
            self.child_id)

    def test_ancestor_revocation_denies_descendant(self):
        # revoke the MIDDLE grant: the child loses authority via the
        # parent_grant chain (the root itself is not revocable)
        self._revoke(self.mid_id)  # revoke_ancestor
        rev_late = self.ledger.head()
        self.assertIsNone(
            cli._authority_for(self.ledger, "child",
                               "ConfirmJudgment", rid=rev_late))
        # historical read at the early cut unaffected
        self.assertEqual(
            cli._authority_for(self.ledger, "child",
                               "ConfirmJudgment", rid=self.rev_early),
            self.child_id)


class GroundedCutModelTest(unittest.TestCase):
    """behavior/grounded_cut.behavior.toml — the attack fragment
    (replace=false). Model vars ab/ba are Defeats edges a->b / b->a;
    vars a/b are in-extension membership. The model's replace/inside
    vars model scoped supersedes, covered by
    test_scoped_supersedes_evaluation.
    """

    def _ext(self, edges):
        objs = {}
        for i, (s, d, guarded) in enumerate(edges):
            p = _defeat(s, d, guarded)
            objs[records.oid("Defeats", p)] = ("Defeats", p)
        return cli._grounded_extension(objs, {"A", "B", "C"})

    def test_no_edges_all_in(self):
        # ab=ba=false -> a=true, b=true in the model
        ext = self._ext([])
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "in")
        self.assertEqual(ext["C"], "in")

    def test_single_attack(self):
        # ab=true, ba=false -> a in, b out
        ext = self._ext([("A", "B", False)])
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "out")
        # ba=true, ab=false -> b in, a out
        ext = self._ext([("B", "A", False)])
        self.assertEqual(ext["B"], "in")
        self.assertEqual(ext["A"], "out")

    def test_mutual_attack_neither_in(self):
        # ab=ba=true -> a=false, b=false (undecided, not selected)
        ext = self._ext([("A", "B", False), ("B", "A", False)])
        self.assertEqual(ext["A"], "undecided")
        self.assertEqual(ext["B"], "undecided")

    def test_attack_chain(self):
        # A defeats B defeats C: grounded extension is {A, C}, B out
        ext = self._ext([("A", "B", False), ("B", "C", False)])
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "out")
        self.assertEqual(ext["C"], "in")

    def test_guarded_edge_is_not_an_attack(self):
        # v0: non-empty guard conditions cannot be proven to match, so the
        # edge does not attack — both stay in
        ext = self._ext([("A", "B", True)])
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "in")

    def test_edges_outside_set_ignored(self):
        objs = {}
        p = _defeat("A", "X", False)
        objs[records.oid("Defeats", p)] = ("Defeats", p)
        ext = cli._grounded_extension(objs, {"A", "B"})
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "in")

    def _ext_obs(self, edges, observations):
        objs = {}
        for i, (s, d, guarded) in enumerate(edges):
            p = _defeat(s, d, guarded)
            objs[records.oid("Defeats", p)] = ("Defeats", p)
        return cli._grounded_extension(objs, {"A", "B", "C"},
                                       observations=observations)

    def test_guarded_edge_fires_when_condition_observed(self):
        # guard {key:k, equals:v} + observation k=v -> the edge attacks
        obs = [{"key": "k", "value": "v"}]
        ext = self._ext_obs([("A", "B", "kv")], obs)
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "out")

    def test_guarded_edge_outside_when_value_differs(self):
        obs = [{"key": "k", "value": "other"}]
        ext = self._ext_obs([("A", "B", "kv")], obs)
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "in")

    def test_guarded_edge_unknown_when_attribute_missing(self):
        # unobserved attribute -> guard Unknown -> conservatively no attack
        ext = self._ext_obs([("A", "B", "kv")], [])
        self.assertEqual(ext["A"], "in")
        self.assertEqual(ext["B"], "in")

    def test_scoped_supersedes_evaluation(self):
        """SC-1/PL-1: scope-conditioned replacement is evaluated at the
        query cut — Match excludes the predecessor, Outside keeps it,
        missing attributes yield Unknown (e2e coverage lives in
        rust/parity_check.py scenario_scoped_supersedes)."""
        obs = [{"key": "k", "value": "v"}]
        empty = records.scope_declared_empty()
        self.assertEqual(cli._eval_scope(empty, []), "Match")
        self.assertEqual(cli._eval_scope(records.scope_unknown(), obs),
                         "Unknown")
        narrow = {"state": "Declared",
                  "conditions": [{"key": "k",
                                  "equals": {"kind": "Text",
                                             "text_value": "v"}}]}
        self.assertEqual(cli._eval_scope(narrow, obs), "Match")
        wider = dict(narrow, conditions=[
            {"key": "k", "equals": {"kind": "Text", "text_value": "w"}}])
        self.assertEqual(cli._eval_scope(wider, obs), "Outside")
        missing = dict(narrow, conditions=[
            {"key": "absent", "equals": {"kind": "Text",
                                         "text_value": "v"}}])
        self.assertEqual(cli._eval_scope(missing, obs), "Unknown")
        unreadable = [{"key": "k", "unknown_reason": "gone"}]
        self.assertEqual(cli._eval_scope(narrow, unreadable), "Unknown")


class EvidenceDecisionTableTest(unittest.TestCase):
    """Spec EV-2 as an explicit decision table: enumerate every gate
    combination and assert the first-satisfied rule wins.

    Gates: acquisition record retrievable, ResourceUnavailable resource
    class (acquisition vs replay vs unknown), attestation chain validity
    (each sub-check independently), replay verification binding
    (criterion/environment/commit/runner/closure).
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ledger = Ledger.create(self.tmp)
        self.h = self.ledger.put_artifact(b"output")
        self.target = records.subject("change_anchor", anchor="a" * 64)

    # -- builders ------------------------------------------------------

    def _capsule(self, spec=None, vrid=None, artifact=None):
        return records.mk(
            "EvidenceCapsule",
            target=self.target,
            claim=records.claim("Observation", "t"),
            scope=_scope(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=artifact or self.h, support_strength="Direct",
            replay_spec=spec, verification_result=vrid)

    def _vr(self, result="pass", criterion=None, env="local:" + "e" * 64,
            runner="local-exec", commit="c" * 64, target=None):
        return records.mk(
            "VerificationRecord", commit=commit, runner=runner,
            environment=env, criterion=criterion or self.h, result=result,
            replay_binding="commit-materialized",
            obligation={"requirement_version": "r", "template_key": "t",
                        "target": target if target is not None
                        else self.target,
                        "scope": {"state": "Declared", "conditions": []}})

    def _spec(self, env="local:" + "e" * 64, closure=None, criterion=None,
              runner="local-exec"):
        return {"runner": runner, "contract": "exec-argv-v1",
                "environment": env,
                "criterion": criterion or self.h,
                "closure": closure if closure is not None else [self.h]}

    def _attestation(self, artifact=None, attestor="trusted",
                     guarantee="Provenance", signed=True):
        att = records.mk(
            "Attestation", attestor=attestor,
            artifact=artifact or self.h, guarantee=guarantee,
            content=records.claim("Observation", "ok"),
            captured_at=1)
        # EV-1: only statements signed under the attestor's registered
        # key can reach Attested; unsigned variants stay claim-only.
        return signkeys.sign_attestation(att) if signed else att

    def _av(self, attestation, ruleset, result="pass", signed=True):
        av = records.mk(
            "AttestationVerification", attestation=attestation,
            ruleset=ruleset, result=result, observed_at=1)
        return signkeys.sign_verification(av) if signed else av

    def _event(self, eid, kind="AttestationAdded", attestation=None,
               resource=None, verification=None):
        return records.mk(
            "EvidenceEvent", evidence=eid, kind=kind, recorder="a",
            observed_at=1, attestation=attestation,
            unavailable_resource=resource, verification=verification)

    def _add_event(self, objs, ev):
        objs[records.oid("EvidenceEvent", ev)] = ("EvidenceEvent", ev)

    def _ruleset(self, attestors=None, verifiers=None):
        rs = records.mk(
            "Ruleset", vocabulary_version="v", derivation_version="d",
            providers=[], trusted_attestors=attestors if attestors is not None
            else [signkeys.attestor_rule()],
            trusted_verifiers=verifiers if verifiers is not None
            else [signkeys.verifier_rule()],
            reuse_rules=[])
        rid = records.oid("Ruleset", rs)
        with open(os.path.join(self.ledger.root, "config.json"), "w") as f:
            json.dump({"Ruleset": rid}, f)
        return rid, rs

    def _standing(self, objs, eid):
        return cli._evidence_standing(self.ledger, objs, eid)

    def _base_objs(self, cap, extra=None):
        eid = records.oid("EvidenceCapsule", cap)
        objs = {eid: ("EvidenceCapsule", cap)}
        objs.update(extra or {})
        return objs, eid

    def _replay_chain(self, spec=None):
        """objs pieces for a Replayable candidate: anchor->snapshot->commit
        plus spec/closure."""
        spec = spec or self._spec()
        snap = records.mk("RealizationSnapshot", change="chg", operation="op",
                          commit="c" * 64, tree="t" * 64, captured_by="a",
                          captured_at=1)
        sid = records.oid("RealizationSnapshot", snap)
        anch = records.mk("ChangeAnchor", change="chg", operation="op",
                          snapshot=sid)
        aid = records.oid("ChangeAnchor", anch)
        target = records.subject("change_anchor", anchor=aid)
        cap = records.mk(
            "EvidenceCapsule", target=target,
            claim=records.claim("Observation", "t"),
            scope=_scope(), premises="m" * 64,
            acquired_by="a", method="command", captured_at=1,
            artifact=self.h, support_strength="Direct", replay_spec=spec)
        return cap, {sid: ("RealizationSnapshot", snap),
                     aid: ("ChangeAnchor", anch)}

    # -- Unavailable row ------------------------------------------------

    def test_unavailable_gates(self):
        cases = {
            "artifact_not_in_store": dict(artifact="f" * 64),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                cap = self._capsule(**kw)
                objs, eid = self._base_objs(cap)
                self.assertEqual(self._standing(objs, eid), "Unavailable")
        # ResourceUnavailable naming an acquisition resource
        for res in ("artifact", "acquisition_record", "evidence"):
            with self.subTest(resource=res):
                cap = self._capsule()
                objs, eid = self._base_objs(cap)
                ev = self._event(eid, kind="ResourceUnavailable",
                                 resource=res)
                self._add_event(objs, ev)
                self.assertEqual(self._standing(objs, eid), "Unavailable")
        # capsule itself absent from the visible set
        self.assertEqual(
            self._standing({}, "e" * 64), "Unavailable")

    # -- RecordedOnly row ----------------------------------------------

    def test_recorded_only_baseline_and_replay_resource_loss(self):
        cap = self._capsule()
        objs, eid = self._base_objs(cap)
        self.assertEqual(self._standing(objs, eid), "RecordedOnly")
        # loss of any replay input caps at RecordedOnly, never Unavailable
        for res in ("runner", "environment", "criterion", "closure",
                    "replay_spec", "replay", "something-else", None):
            with self.subTest(resource=res):
                cap2 = self._capsule(spec=self._spec())
                objs2, eid2 = self._base_objs(cap2)
                ev = self._event(eid2, kind="ResourceUnavailable",
                                 resource=res)
                self._add_event(objs2, ev)
                self.assertEqual(self._standing(objs2, eid2), "RecordedOnly")

    # -- Replayable row (spec 1.2: VerificationRecorded events) ---------

    def _replayable_objs(self, vr=None, link=True):
        """Full replay setup; returns (objs, eid, vrid, evid)."""
        spec = self._spec()
        cap, extra = self._replay_chain(spec)
        vr = vr or self._vr()
        vrid = records.oid("VerificationRecord", vr)
        objs, eid = self._base_objs(cap, extra)
        objs[vrid] = ("VerificationRecord", vr)
        evid = None
        if link:
            ev = self._event(eid, kind="VerificationRecorded",
                             verification=vrid)
            evid = records.oid("EvidenceEvent", ev)
            self._add_event(objs, ev)
        return objs, eid, vrid, evid

    def test_replayable_all_bindings(self):
        objs, eid, vrid, evid = self._replayable_objs()
        self.assertEqual(self._standing(objs, eid), "Replayable")

    def test_replayable_requires_event_link(self):
        # spec+closure+matching VR but NO VerificationRecorded event
        objs, eid, vrid, _ = self._replayable_objs(link=False)
        self.assertEqual(self._standing(objs, eid), "RecordedOnly")
        # legacy capsule.verification_result alone never promotes
        objs2, eid2, _, _ = self._replayable_objs(link=False)
        spec = self._spec()
        cap, extra = self._replay_chain(spec)
        vr = self._vr()
        vrid2 = records.oid("VerificationRecord", vr)
        cap2 = records.mk(
            "EvidenceCapsule", target=cap["target"],
            claim=cap["claim"], scope=cap["scope"], premises=cap["premises"],
            acquired_by="a", method="command", captured_at=1,
            artifact=self.h, support_strength="Direct", replay_spec=spec,
            verification_result=vrid2)
        eid2b = records.oid("EvidenceCapsule", cap2)
        o2 = dict(extra)
        o2[eid2b] = ("EvidenceCapsule", cap2)
        o2[vrid2] = ("VerificationRecord", vr)
        self.assertEqual(self._standing(o2, eid2b), "RecordedOnly")

    def test_replayable_each_binding_gate(self):
        cases = {
            "runner_mismatch": self._vr(runner="other-runner"),
            "env_mismatch": self._vr(env="other-env"),
            "commit_mismatch": self._vr(commit="9" * 64),
            "criterion_mismatch": self._vr(criterion="0" * 64),
        }
        # legacy record without runner: cannot be built via records.mk
        # (runner is now required) — simulate the raw payload directly
        cases["legacy_no_runner"] = None
        for name, vr in cases.items():
            with self.subTest(gate=name):
                if vr is None:
                    spec = self._spec()
                    cap, extra = self._replay_chain(spec)
                    raw = {"commit": "c" * 64, "environment": "e" * 64,
                           "criterion": self.h, "result": "pass",
                           "obligation": {"requirement_version": "r",
                                          "template_key": "t",
                                          "target": self.target,
                                          "scope": {"state": "Declared",
                                                    "conditions": []}}}
                    vrid = records.oid("VerificationRecord", raw)
                    objs, eid = self._base_objs(cap, extra)
                    objs[vrid] = ("VerificationRecord", raw)
                    ev = self._event(eid, kind="VerificationRecorded",
                                     verification=vrid)
                    self._add_event(objs, ev)
                else:
                    objs, eid, vrid, _ = self._replayable_objs(vr=vr)
                self.assertEqual(self._standing(objs, eid), "RecordedOnly")
        # closure artifact missing -> RecordedOnly even with bound VR
        spec_bad = self._spec(closure=["f" * 64])
        cap, extra = self._replay_chain(spec_bad)
        vr = self._vr()
        vrid = records.oid("VerificationRecord", vr)
        objs, eid = self._base_objs(cap, extra)
        objs[vrid] = ("VerificationRecord", vr)
        ev = self._event(eid, kind="VerificationRecorded",
                         verification=vrid)
        self._add_event(objs, ev)
        self.assertEqual(self._standing(objs, eid), "RecordedOnly")
        # legacy spec without the contract field -> RecordedOnly even
        # with a fully matching VerificationRecord
        spec_leg = self._spec()
        del spec_leg["contract"]
        cap, extra = self._replay_chain(spec_leg)
        vr = self._vr()
        vrid = records.oid("VerificationRecord", vr)
        objs, eid = self._base_objs(cap, extra)
        objs[vrid] = ("VerificationRecord", vr)
        ev = self._event(eid, kind="VerificationRecorded",
                         verification=vrid)
        self._add_event(objs, ev)
        self.assertEqual(self._standing(objs, eid), "RecordedOnly")

    # -- Attested row ----------------------------------------------------

    def _attested_setup(self):
        """objs for a fully valid Attested chain: capsule + ruleset +
        attestation + AttestationVerification + both events."""
        cap = self._capsule()
        objs, eid = self._base_objs(cap)
        rid_, rs = self._ruleset()
        objs[rid_] = ("Ruleset", rs)
        att = self._attestation()
        aid = records.oid("Attestation", att)
        objs[aid] = ("Attestation", att)
        ev_add = self._event(eid, attestation=aid)
        self._add_event(objs, ev_add)
        av = self._av(aid, rid_)
        avid = records.oid("AttestationVerification", av)
        objs[avid] = ("AttestationVerification", av)
        ev_vr = self._event(eid, kind="VerificationRecorded",
                            verification=avid)
        self._add_event(objs, ev_vr)
        return objs, eid, cap, att, aid, avid, ev_add, ev_vr

    def test_attested_valid_and_priority(self):
        objs, eid, *_ = self._attested_setup()
        self.assertEqual(self._standing(objs, eid), "Attested")
        # replay-resource loss does NOT cap Attested (EV-2 order)
        ev = self._event(eid, kind="ResourceUnavailable", resource="runner")
        self._add_event(objs, ev)
        self.assertEqual(self._standing(objs, eid), "Attested")
        # acquisition-resource loss DOES override to Unavailable
        ev2 = self._event(eid, kind="ResourceUnavailable",
                          resource="artifact")
        self._add_event(objs, ev2)
        self.assertEqual(self._standing(objs, eid), "Unavailable")

    def test_attested_each_gate(self):
        """Every sub-check of the attestation chain independently blocks
        Attested -> RecordedOnly."""
        objs, eid, cap, att, aid, avid, ev_add, ev_vr =             self._attested_setup()
        rid_ = next(o for o, (rt, p) in objs.items() if rt == "Ruleset")
        evid_add = records.oid("EvidenceEvent", ev_add)
        evid_vr = records.oid("EvidenceEvent", ev_vr)

        def att_with(**kw):
            base = {"attestor": "trusted", "artifact": self.h,
                    "guarantee": "Provenance",
                    "content": records.claim("Observation", "ok"),
                    "captured_at": 1}
            base.update(kw)
            # signed so each variant reaches its intended gate instead of
            # stopping at the EV-1 signature check
            return signkeys.sign_attestation(records.mk("Attestation", **base))

        def swap_att(bad_att):
            o = dict(objs)
            o.pop(aid, None)
            bid = records.oid("Attestation", bad_att)
            o[bid] = ("Attestation", bad_att)
            bev = self._event(eid, attestation=bid)
            o[evid_add] = ("EvidenceEvent", bev)
            return o

        def swap_av(bad_av):
            o = dict(objs)
            o.pop(avid, None)
            bvid = records.oid("AttestationVerification", bad_av)
            o[bvid] = ("AttestationVerification", bad_av)
            bev = self._event(eid, kind="VerificationRecorded",
                              verification=bvid)
            o[evid_vr] = ("EvidenceEvent", bev)
            return o

        other_att = att_with(content=records.claim("Observation", "other"))
        cases = {
            "fail_verification": swap_av(
                self._av(aid, rid_, result="fail")),
            "unrelated_attestation": swap_av(
                self._av(records.oid("Attestation", other_att), rid_)),
            "wrong_ruleset": swap_av(
                self._av(aid, "f" * 64)),
            "no_verification_link": {k: v for k, v in objs.items()
                                     if k != evid_vr},
            "wrong_artifact": swap_att(att_with(artifact="0" * 64)),
            "untrusted": swap_att(att_with(attestor="mallory")),
            "bad_guarantee": swap_att(
                att_with(guarantee="VerificationResult")),
            "attestation_record_missing": {
                k: v for k, v in objs.items() if k != aid},
        }
        for name, o in cases.items():
            with self.subTest(gate=name):
                self.assertEqual(self._standing(o, eid), "RecordedOnly")

    def test_ruleset_missing_blocks_attested(self):
        objs, eid, *_ = self._attested_setup()
        # no Ruleset visible -> no trusted attestors -> RecordedOnly
        # (_ruleset_of resolves the newest Ruleset in the visible set;
        # the config pointer is only a fallback for old ledgers)
        objs = {k: v for k, v in objs.items() if v[0] != "Ruleset"}
        self.assertEqual(self._standing(objs, eid), "RecordedOnly")


class DialecticSelectionTest(unittest.TestCase):
    """VS-1/VS-2 acceptance: Conflict records alone create no attacks;
    explicit Defeats shape the grounded extension; Resolves narrows the
    selection set only while its judgment stays `in`."""

    def _judgment(self, tag):
        p = records.mk(
            "Judgment", target=records.subject("change_anchor", anchor="a"*64),
            level="Decision", conclusion=tag,
            claim=records.claim("DesignChoice", tag),
            reason=records.reason(tag), scope=records.scope_declared_empty(),
            premises="m" * 64, evidence=[], recorder="a",
            confirmation=records.mk(
                "EdgeConfirmation",
                guard=records.scope_declared_empty(), recorder="a",
                authority="auth", evaluation_cut="cut",
                evidence=[]),
            acceptance=records.mk("Acceptance", strength="Strong",
                                  maturity="Initial",
                                  defeat_tolerance="Ordinary"),
            vocabulary_version="v", evaluation_cut="cut",
            derived_from=[], supersedes=[], dispositions=[])
        return records.oid("Judgment", p), ("Judgment", p)

    def _edge(self, rt, **kw):
        conf = records.mk(
            "EdgeConfirmation", guard=records.scope_declared_empty(),
            recorder="a", authority="auth", evaluation_cut="cut",
            evidence=[])
        kw["confirmation"] = conf
        p = records.mk(rt, **kw)
        return records.oid(rt, p), (rt, p)

    def _conflict(self, parts, kind="LogicalContradiction"):
        p = records.mk(
            "Conflict", participants=sorted(parts), kind=kind,
            overlap=records.scope_declared_empty(),
            detected_at=1, detector="a", detection_premises="m" * 64,
            evidence=[])
        return records.oid("Conflict", p), ("Conflict", p)

    def _world(self, *entries):
        objs = {}
        ids = []
        for oid_, entry in entries:
            objs[oid_] = entry
            ids.append(oid_)
        return objs, ids

    def test_conflict_alone_creates_no_attacks(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        c, ce = self._judgment("C")  # uninvolved control
        cid, ce2 = self._conflict([a, b])
        objs, ids = self._world((a, ae), (b, be), (c, ce), (cid, ce2))
        confirmed = {a, b, c}
        ext = cli._grounded_extension(objs, confirmed)
        self.assertEqual(ext[a], "in")
        self.assertEqual(ext[b], "in")
        self.assertEqual(ext[c], "in")
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertEqual(excluded, set())
        self.assertEqual(states[cid]["state"], "active")

    def test_explicit_defeat_makes_conflict_inactive(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        cid, ce = self._conflict([a, b])
        did, de = self._edge("Defeats", **{"from": a, "to": b})
        objs, ids = self._world((a, ae), (b, be), (cid, ce), (did, de))
        confirmed = {a, b}
        ext = cli._grounded_extension(objs, confirmed)
        self.assertEqual(ext[a], "in")
        self.assertEqual(ext[b], "out")
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        # attacks narrowed candidates to one -> inactive, NOT resolved
        self.assertEqual(states[cid]["state"], "inactive")
        self.assertEqual(excluded, set())

    def test_resolves_selects_and_excludes(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        r, re_ = self._judgment("R")
        cid, ce = self._conflict([a, b])
        rid, rde = self._edge("Resolves", **{
            "from": r, "to": cid, "selected": [a]})
        objs, ids = self._world((a, ae), (b, be), (r, re_), (cid, ce),
                                (rid, rde))
        confirmed = {a, b, r}
        ext = cli._grounded_extension(objs, confirmed)
        self.assertEqual(ext[r], "in")
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertEqual(states[cid]["state"], "resolved")
        self.assertEqual(excluded, {b})
        # out-of-scope judgment C stays in the selection
        c, cce = self._judgment("C")
        objs[c] = cce
        confirmed.add(c)
        ext = cli._grounded_extension(objs, confirmed)
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertNotIn(c, excluded)
        self.assertEqual(ext[c], "in")

    def test_defeated_resolution_reopens_conflict(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        r, re_ = self._judgment("R")
        x, xe = self._judgment("X")
        cid, ce = self._conflict([a, b])
        rid, rde = self._edge("Resolves", **{
            "from": r, "to": cid, "selected": [a]})
        did, de = self._edge("Defeats", **{"from": x, "to": r})
        objs, ids = self._world((a, ae), (b, be), (r, re_), (x, xe),
                                (cid, ce), (rid, rde), (did, de))
        confirmed = {a, b, r, x}
        ext = cli._grounded_extension(objs, confirmed)
        self.assertEqual(ext[r], "out")
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertEqual(states[cid]["state"], "active")
        self.assertEqual(excluded, set())

    def test_incompatible_resolutions_keep_active(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        r1, r1e = self._judgment("R1")
        r2, r2e = self._judgment("R2")
        cid, ce = self._conflict([a, b])
        e1, e1p = self._edge("Resolves", **{
            "from": r1, "to": cid, "selected": [a]})
        e2, e2p = self._edge("Resolves", **{
            "from": r2, "to": cid, "selected": [b]})
        objs, ids = self._world((a, ae), (b, be), (r1, r1e), (r2, r2e),
                                (cid, ce), (e1, e1p), (e2, e2p))
        confirmed = {a, b, r1, r2}
        ext = cli._grounded_extension(objs, confirmed)
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertEqual(states[cid]["state"], "active")
        self.assertEqual(excluded, set())

    def test_goal_tradeoff_acknowledged_never_excludes(self):
        a, ae = self._judgment("A")
        b, be = self._judgment("B")
        r, re_ = self._judgment("R")
        cid, ce = self._conflict([a, b], kind="GoalTradeoff")
        ak, akp = self._edge("AcknowledgesTension", **{
            "from": r, "to": cid})
        objs, ids = self._world((a, ae), (b, be), (r, re_), (cid, ce),
                                (ak, akp))
        confirmed = {a, b, r}
        ext = cli._grounded_extension(objs, confirmed)
        excluded, states = cli._conflict_selection(objs, confirmed, ext)
        self.assertEqual(states[cid]["state"], "acknowledged")
        self.assertEqual(excluded, set())


class ExpectedResultStatusTest(unittest.TestCase):
    """VO-1/R2: expected_result free text is only honoured on exact
    whole-value or alias matches; machine-readable expected_outcome is
    compared against the canonical result class; anything else is
    'unevaluable' and must surface as a diagnostic, never a silent pass."""

    def _tpl(self, **kw):
        base = {"expected_result": "", "expected_outcome": None}
        base.update(kw)
        return base

    def _vr(self, result="pass"):
        return {"result": result}

    def test_machine_readable_outcome(self):
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_outcome="Success"), self._vr()),
            "ok")
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_outcome="Success"),
                self._vr("fail")),
            "mismatch")
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_outcome="Failure"),
                self._vr("fail")),
            "ok")
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_outcome="bogus"), self._vr()),
            "unevaluable")

    def test_legacy_free_text_strict(self):
        # exact whole-value match against the recorded result
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_result="pass"), self._vr()),
            "ok")
        # whole-value success alias
        self.assertEqual(
            cli._expected_result_status(
                self._tpl(expected_result="Succeeded."), self._vr()),
            "ok")
        # substring tricks are NOT honoured: "must not pass" contains
        # "pass" but is not an exact/alias match -> unevaluable
        for text in ("must not pass", "no token emitted",
                     "smoke passes", "exit code should be zero"):
            self.assertEqual(
                cli._expected_result_status(
                    self._tpl(expected_result=text), self._vr()),
                "unevaluable", text)
        # empty expectation imposes no constraint
        self.assertEqual(
            cli._expected_result_status(self._tpl(), self._vr()), "ok")


if __name__ == "__main__":
    unittest.main()
