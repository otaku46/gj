"""CLI-level regression tests for the dialectic workflow (spec 1.2).

Each test builds a real temp jj repo + gj ledger and drives the actual
`python3 -m gj` commands: decide -> confirm -> conflict -> decide
--conflict -> confirm -> resolves/defeats/acknowledges -> why.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GJ = [sys.executable, "-m", "gj"]


class CliE2EBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.token = ""
        subprocess.run(["jj", "git", "init"], cwd=self.tmp, check=True,
                       capture_output=True)
        self._run(["jj", "describe", "-m", "init"], check=True)
        self._run(GJ + ["init"], check=True)
        with open(os.path.join(self.tmp, ".jj", "gj-confirm.token")) as f:
            self.token = f.read().strip()
        self.change = self._run(
            ["jj", "log", "-r", "@", "--no-graph", "-T", "change_id"],
            check=True).stdout.strip()

    def _run(self, args, check=True):
        env = dict(os.environ, PYTHONPATH=ROOT,
                   GJ_CONFIRM_TOKEN=self.token)
        p = subprocess.run(args, cwd=self.tmp, env=env,
                           capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError(
                f"{args} failed ({p.returncode}):\n{p.stderr}{p.stdout}")
        return p

    def gj(self, *args, check=True):
        return self._run(GJ + list(args), check=check)

    def gj_json(self, *args, check=True):
        p = self.gj(*args, check=check)
        return json.loads(p.stdout)

    # -- workflow helpers ----------------------------------------------

    def decide_confirm(self, reason, claim, conclusion="Accept",
                       conflict=None):
        args = ["decide", "--reason", reason, "--claim", claim,
                "--conclusion", conclusion]
        if conflict:
            args += ["--conflict", conflict]
        cand = self.gj_json(*args)["judgment"]
        return self.gj_json("confirm", cand[:12])["judgment"]

    def conflict(self, *judgments, kind="LogicalContradiction"):
        return self.gj_json(
            "conflict", "--participants", ",".join(j[:12] for j in judgments),
            "--kind", kind, "--token", self.token)["conflict"]

    def resolves(self, judgment, conflict_id, *selected):
        return self.gj_json(
            "resolves", "--judgment", judgment[:12],
            "--conflict", conflict_id[:12],
            "--selected", ",".join(s[:12] for s in selected),
            "--token", self.token)

    def defeats(self, src, dst):
        return self.gj_json(
            "defeats", "--from", src[:12], "--to", dst[:12],
            "--token", self.token)

    def acknowledges(self, judgment, conflict_id):
        return self.gj_json(
            "acknowledges", "--judgment", judgment[:12],
            "--conflict", conflict_id[:12],
            "--token", self.token)

    def why(self):
        return self.gj_json("why", self.change)

    def defeats_count(self):
        from gj.store import Ledger
        ledger = Ledger.find(self.tmp)
        return sum(1 for rt, _ in ledger.visible_objects().values()
                   if rt == "Defeats")

    def conflict_state(self, why, cid):
        for c in why.get("conflicts", []):
            if c["conflict"].startswith(cid[:12]):
                return c
        return None

    def judgment_state(self, why, jid):
        for j in why["decision"]["judgments"]:
            if j["judgment"].startswith(jid[:12]):
                return j
        return None


class ConflictResolvesCycleTest(CliE2EBase):
    """Rows 1-3: conflict records no attacks; resolves selects; defeating
    the resolution judgment reopens the conflict — all via real CLI."""

    def test_full_cycle(self):
        # row 1: A/B confirmed, conflict recorded -> no attack edges,
        # why reports Conflict
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        cid = self.conflict(a, b)
        self.assertEqual(self.defeats_count(), 0)
        why = self.why()
        self.assertEqual(why["decision"]["state"], "Conflict")
        self.assertEqual(self.conflict_state(why, cid)["state"], "active")

        # row 2: resolution judgment R targeting the conflict, confirmed,
        # resolves selects A -> resolved, B excluded
        r = self.decide_confirm("A is correct because reasons",
                                "resolution-A", "Accept", conflict=cid)
        self.resolves(r, cid, a)
        why = self.why()
        self.assertEqual(why["decision"]["state"], "Resolved")
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "resolved")
        self.assertTrue(cst["resolved_by"].startswith(r[:12]))
        # resolution detail: reason, confirming principal, selected set
        res = cst["resolution"]
        self.assertTrue(res["judgment"].startswith(r[:12]))
        self.assertEqual(res["reason"], "A is correct because reasons")
        self.assertEqual(res["confirmed_by"], "local")
        self.assertEqual([s[:12] for s in res["selected"]], [a[:12]])
        ja = self.judgment_state(why, a)
        jb = self.judgment_state(why, b)
        self.assertNotIn("excluded_by_resolution", ja)
        self.assertTrue(jb.get("excluded_by_resolution"))
        # R's reason is reachable through the resolves edge's judgment
        self.assertIsNotNone(cst["resolved_by"])

        # row 3: D on another anchor defeats R -> conflict reopens
        self._run(["jj", "describe", "-m", "amend"], check=True)
        d = self.decide_confirm("prefer B actually", "claim-D", "Reject")
        self.defeats(d, r)
        why = self.why()
        self.assertEqual(why["decision"]["state"], "Conflict")
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "active")
        # a reopened conflict carries no currently-effective resolution
        self.assertNotIn("resolution", cst)
        jb = self.judgment_state(why, b)
        self.assertNotIn("excluded_by_resolution", jb)


class PremiseDriftDialecticTest(CliE2EBase):
    """Premise evaluation gates the attack graph: a drifted/missing
    attacker is unevaluated, its Defeats edge drops out, and the
    resolution it was suppressing becomes effective again."""

    def _setup(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        cid = self.conflict(a, b)
        r = self.decide_confirm("A is correct because reasons",
                                "resolution-A", "Accept", conflict=cid)
        self.resolves(r, cid, a)
        # premise registered BEFORE D is decided: only D binds this
        # manifest; A/B/R keep the init (empty) manifest -> Fresh
        with open(os.path.join(self.tmp, "prem_d.txt"), "w") as f:
            f.write("v1")
        self._run(["jj", "st"], check=True)
        self.gj("premise", "prem_d.txt")
        d = self.decide_confirm("prefer B actually", "claim-D", "Reject")
        self.defeats(d, r)
        return a, b, cid, r, d

    def _assert_drifted_restores_resolution(self, a, b, cid, d):
        why = self.why()
        self.assertEqual(why["decision"]["state"], "Resolved")
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "resolved")
        self.assertTrue(self.judgment_state(why, b)
                        .get("excluded_by_resolution"))
        jd = self.judgment_state(why, d)
        self.assertEqual(jd["premise_status"], "Drifted")
        self.assertEqual(jd["extension"], "unevaluated")

    def test_fresh_attacker_keeps_conflict_active(self):
        a, b, cid, r, d = self._setup()
        why = self.why()
        # D is Fresh and in the extension: its attack on R suppresses the
        # resolution -> conflict stays active
        self.assertEqual(why["decision"]["state"], "Conflict")
        self.assertEqual(self.conflict_state(why, cid)["state"], "active")
        self.assertEqual(self.judgment_state(why, d)["extension"], "in")

    def test_drifted_attacker_restores_resolution(self):
        a, b, cid, r, d = self._setup()
        with open(os.path.join(self.tmp, "prem_d.txt"), "w") as f:
            f.write("v2-drifted")
        self._run(["jj", "st"], check=True)
        self._assert_drifted_restores_resolution(a, b, cid, d)

    def test_unavailable_attacker_premise_is_unknown(self):
        # the file cannot be observed -> D is Unknown, not Drifted: the
        # attack is not unconditionally valid, R's resolution applies
        # again, but the summary stays Unknown because D could still
        # change the outcome
        a, b, cid, r, d = self._setup()
        os.remove(os.path.join(self.tmp, "prem_d.txt"))
        self._run(["jj", "st"], check=True)
        why = self.why()
        self.assertEqual(why["decision"]["state"], "Unknown")
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "resolved")
        jd = self.judgment_state(why, d)
        self.assertEqual(jd["premise_status"], "Unknown")
        self.assertEqual(jd["extension"], "unevaluated")


class DetectionPremiseTest(CliE2EBase):
    """Conflict.detection_premises is evaluated with the same rules as
    judgment premises: confirmed drift -> stale, unobservable -> unknown,
    and neither state applies resolution exclusions."""

    def _setup(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        # premise registered BEFORE the conflict so detection_premises
        # binds it; A/B keep the init manifest -> Fresh
        with open(os.path.join(self.tmp, "det.txt"), "w") as f:
            f.write("v1")
        self._run(["jj", "st"], check=True)
        self.gj("premise", "det.txt")
        cid = self.conflict(a, b)
        return a, b, cid

    def test_detection_premise_drift_makes_conflict_stale(self):
        a, b, cid = self._setup()
        with open(os.path.join(self.tmp, "det.txt"), "w") as f:
            f.write("v2-drifted")
        self._run(["jj", "st"], check=True)
        why = self.why()
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "stale")
        self.assertEqual(cst["detection_premise_status"], "Drifted")
        # participants themselves remain Fresh
        self.assertEqual(self.judgment_state(why, a)["premise_status"],
                         "Fresh")
        self.assertEqual(self.judgment_state(why, b)["premise_status"],
                         "Fresh")

    def test_detection_premise_unavailable_makes_conflict_unknown(self):
        a, b, cid = self._setup()
        r = self.decide_confirm("pick A", "res", "Accept", conflict=cid)
        self.resolves(r, cid, a)
        why = self.why()
        self.assertEqual(self.conflict_state(why, cid)["state"],
                         "resolved")
        # the detection premise becomes unobservable -> conflict unknown;
        # the current response drops the resolution and the exclusion
        os.remove(os.path.join(self.tmp, "det.txt"))
        self._run(["jj", "st"], check=True)
        why = self.why()
        cst = self.conflict_state(why, cid)
        self.assertEqual(cst["state"], "unknown")
        self.assertEqual(cst["detection_premise_status"], "Unknown")
        self.assertNotIn("resolution", cst)
        self.assertNotIn(
            "excluded_by_resolution", self.judgment_state(why, b) or {})
        self.assertNotEqual(why["decision"]["state"], "Resolved")


class EdgeResendTest(CliE2EBase):
    """Resolves/AcknowledgesTension resubmission is idempotent: same edge
    id, original publish revision, replayed flag, and no HEAD advance."""

    def head(self):
        from gj.store import Ledger
        return Ledger.find(self.tmp).head()

    def test_resolves_resend_reordered_selection(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        c = self.decide_confirm("use C", "claim-C", "Defer")
        cid = self.conflict(a, b, c)
        r = self.decide_confirm("pick A and C", "res", "Accept",
                                conflict=cid)
        first = self.resolves(r, cid, c, a)
        head_after_first = self.head()
        # an unrelated record advances the ledger
        self.decide_confirm("unrelated", "unrelated", "Accept")
        self.assertNotEqual(self.head(), head_after_first)
        # resend with reordered --selected: canonical set is identical
        head_before_resend = self.head()
        second = self.resolves(r, cid, a, c)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["resolves"], first["resolves"])
        self.assertEqual(second["revision"], first["revision"])
        # no new publication: HEAD does not advance on replay
        self.assertEqual(self.head(), head_before_resend)

    def test_acknowledges_resend(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        gt = self.conflict(a, b, kind="GoalTradeoff")
        r = self.decide_confirm("acknowledge tradeoff", "ack",
                                "Accept", conflict=gt)
        first = self.acknowledges(r, gt)
        head_after_first = self.head()
        self.decide_confirm("unrelated", "unrelated", "Accept")
        head_after_unrelated = self.head()
        self.assertNotEqual(head_after_unrelated, head_after_first)
        second = self.acknowledges(r, gt)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["acknowledges"], first["acknowledges"])
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(self.head(), head_after_unrelated)


class CrossResolutionConflictTest(CliE2EBase):
    """Row 4: resolutions whose selections intersect another's exclusion
    set are both kept active — no ordering wins."""

    def test_overlapping_resolutions_both_active(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        c = self.decide_confirm("use C", "claim-C", "Defer")
        c1 = self.conflict(a, b)
        c2 = self.conflict(b, c)
        r1 = self.decide_confirm("pick A", "res-1", "Accept", conflict=c1)
        r2 = self.decide_confirm("pick B", "res-2", "Accept", conflict=c2)
        self.resolves(r1, c1, a)   # excludes B
        self.resolves(r2, c2, b)   # excludes C, but selects excluded B
        why = self.why()
        self.assertEqual(self.conflict_state(why, c1)["state"], "active")
        self.assertEqual(self.conflict_state(why, c2)["state"], "active")
        for j in (a, b, c):
            self.assertNotIn(
                "excluded_by_resolution", self.judgment_state(why, j))


class GoalTradeoffAckTest(CliE2EBase):
    """Row 5: acknowledging one GoalTradeoff leaves the other active and
    never narrows the selection set."""

    def test_partial_acknowledgement(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        c = self.decide_confirm("use C", "claim-C", "Defer")
        d = self.decide_confirm("use D", "claim-D", "Hold")
        gt1 = self.conflict(a, b, kind="GoalTradeoff")
        gt2 = self.conflict(c, d, kind="GoalTradeoff")
        r = self.decide_confirm("acknowledge tradeoff 1", "ack-1",
                                "Accept", conflict=gt1)
        self.acknowledges(r, gt1)
        why = self.why()
        self.assertEqual(self.conflict_state(why, gt1)["state"],
                         "acknowledged")
        self.assertEqual(self.conflict_state(why, gt2)["state"], "active")
        for j in (a, b, c, d):
            self.assertNotIn(
                "excluded_by_resolution", self.judgment_state(why, j))


class ResolvesValidationTest(CliE2EBase):
    """cmd_resolves input validation."""

    def test_rejects_wrong_targets(self):
        a = self.decide_confirm("use A", "claim-A", "Accept")
        b = self.decide_confirm("use B", "claim-B", "Reject")
        cid = self.conflict(a, b)
        # unconfirmed resolution candidate
        cand = self.gj_json("decide", "--conflict", cid[:12],
                            "--reason", "r", "--claim", "c")["judgment"]
        p = self.gj("resolves", "--judgment", cand[:12],
                    "--conflict", cid[:12], "--selected", a[:12],
                    "--token", self.token, check=False)
        self.assertNotEqual(p.returncode, 0)
        # a change-judgment (not targeting the conflict) cannot resolve
        p = self.gj("resolves", "--judgment", a[:12],
                    "--conflict", cid[:12], "--selected", a[:12],
                    "--token", self.token, check=False)
        self.assertNotEqual(p.returncode, 0)
        # non-participant selection rejected
        r = self.decide_confirm("pick A", "res", "Accept", conflict=cid)
        outsider = self.decide_confirm("other", "other", "Accept")
        p = self.gj("resolves", "--judgment", r[:12],
                    "--conflict", cid[:12], "--selected", outsider[:12],
                    "--token", self.token, check=False)
        self.assertNotEqual(p.returncode, 0)
        # judgment that IS a participant cannot resolve its own conflict
        p = self.gj("resolves", "--judgment", a[:12],
                    "--conflict", cid[:12], "--selected", b[:12],
                    "--token", self.token, check=False)
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
