"""Independent real-jj fixtures for rewrite provenance (P1-2 / CA-3).

Unlike parity_check.py (which asserts py == rs), these tests assert the
*expected* RewriteRecord kinds and commit endpoints against jj ground
truth after real `jj describe/split/squash/undo/rebase` operations.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GJ = [sys.executable, "-m", "gj"]


class RewriteProvenanceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = dict(os.environ, PYTHONPATH=ROOT, EDITOR="true")
        subprocess.run(["jj", "git", "init"], cwd=self.tmp,
                       check=True, capture_output=True, env=self.env)
        self._jj("describe", "-m", "init", check=True)
        self._gj("init", check=True)
        with open(os.path.join(self.tmp, ".jj", "gj-confirm.token")) as f:
            self.token = f.read().strip()
        self.env["GJ_CONFIRM_TOKEN"] = self.token
        self.change = self._jj(
            "log", "-r", "@", "--no-graph", "-T", "change_id",
            check=True).stdout.strip()

    def _run(self, args, check=True):
        p = subprocess.run(args, cwd=self.tmp, env=self.env,
                           capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError(
                f"{args} failed ({p.returncode}):\n{p.stderr}{p.stdout}")
        return p

    def _jj(self, *args, check=True):
        return self._run(["jj"] + list(args), check=check)

    def _gj(self, *args, check=True):
        return self._run(GJ + list(args), check=check)

    def _write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def commit_of(self, rev):
        return self._jj("log", "-r", rev, "--no-graph", "-T",
                        "commit_id", check=True).stdout.strip()

    def sync(self, rev="@"):
        self._gj("observe", "--rev", rev, check=True)

    # -- ledger introspection ------------------------------------------

    def _ledger_objs(self):
        from gj.store import Ledger
        prev = os.getcwd()
        os.chdir(self.tmp)
        try:
            ledger = Ledger.find()
            head = ledger.head()
            return ledger.visible_objects(head)
        finally:
            os.chdir(prev)

    def _anchors(self):
        return {oid: p for oid, (rt, p) in self._ledger_objs().items()
                if rt == "ChangeAnchor"}

    def _snapshots(self):
        return {oid: p for oid, (rt, p) in self._ledger_objs().items()
                if rt == "RealizationSnapshot"}

    def rewrites_for(self, change_id):
        """RewriteRecords touching anchors of `change_id`, with resolved
        endpoint commits."""
        objs = self._ledger_objs()
        anchors = {oid: p for oid, (rt, p) in objs.items()
                   if rt == "ChangeAnchor"}
        snaps = {oid: p for oid, (rt, p) in objs.items()
                 if rt == "RealizationSnapshot"}

        def commit(anchor_oid):
            snap = anchors.get(anchor_oid, {}).get("snapshot")
            return snaps.get(snap, {}).get("commit")

        out = []
        for oid, (rt, p) in objs.items():
            if rt != "RewriteRecord":
                continue
            srcs = [s for s in p.get("sources", [])
                    if anchors.get(s, {}).get("change") == change_id]
            dsts = [d for d in p.get("destinations", [])
                    if anchors.get(d, {}).get("change") == change_id]
            if srcs or dsts:
                out.append({
                    "id": oid, "kind": p.get("kind"),
                    "src_commits": sorted(c for c in
                                          (commit(s) for s in srcs) if c),
                    "dst_commits": sorted(c for c in
                                          (commit(d) for d in dsts) if c),
                })
        return sorted(out, key=lambda r: r["id"])


class TestRewriteProvenance(RewriteProvenanceBase):

    def test_amend_chain(self):
        """describe/edit ops produce Amend records with exact commit
        endpoints matching jj ground truth."""
        self._write("f.txt", "v1")
        self._jj("describe", "-m", "v1", check=True)
        c1 = self.commit_of("@")
        self.sync()

        self._write("f.txt", "v2")
        self._jj("describe", "-m", "v2", check=True)
        c2 = self.commit_of("@")
        self.sync()

        recs = self.rewrites_for(self.change)
        amend = [r for r in recs if r["kind"] == "Amend"]
        self.assertTrue(amend, f"no Amend record in {recs}")
        # per-op walk may chain several Amend records (snapshot +
        # describe are separate ops); assert c1 reaches c2 through
        # Amend-only links.
        srcs = {c for r in amend for c in r["src_commits"]}
        dsts = {c for r in amend for c in r["dst_commits"]}
        self.assertIn(c1, srcs)
        self.assertIn(c2, dsts)
        frontier, seen = {c1}, set()
        links = {(s, d) for r in amend for s in r["src_commits"]
                 for d in r["dst_commits"]}
        while frontier:
            nxt = {d for s, d in links if s in frontier} - seen
            seen |= nxt
            frontier = nxt
        self.assertIn(c2, seen, f"no Amend chain {c1}->{c2}: {links}")

    def test_undo_restores_commit(self):
        """jj undo yields an Undo-kind record whose destination commit is
        the restored (pre-amend) commit."""
        self._write("f.txt", "v1")
        self._jj("describe", "-m", "v1", check=True)
        c_orig = self.commit_of("@")
        self.sync()

        self._write("f.txt", "v2")
        self._jj("describe", "-m", "v2", check=True)
        c_amended = self.commit_of("@")
        self.sync()

        # undo may take several ops (snapshot + describe are separate);
        # keep undoing until the original commit is restored.
        for _ in range(4):
            self._jj("undo", check=True)
            if self.commit_of("@") == c_orig:
                break
        c_restored = self.commit_of("@")
        self.assertEqual(c_restored, c_orig)
        self.sync()

        recs = self.rewrites_for(self.change)
        undo = [r for r in recs if r["kind"] == "Undo"]
        self.assertTrue(undo, f"no Undo record in {recs}")
        # chained per-op Undo records: c_amended must reach c_orig
        links = {(s, d) for r in undo for s in r["src_commits"]
                 for d in r["dst_commits"]}
        frontier, seen = {c_amended}, set()
        while frontier:
            nxt = {d for s, d in links if s in frontier} - seen
            seen |= nxt
            frontier = nxt
        self.assertIn(c_orig, seen, f"no Undo chain: {links}")

    def test_squash_marks_parent_change(self):
        """jj squash rewrites the parent change; syncing the PARENT
        change records a Squash-kind RewriteRecord."""
        self._write("base.txt", "base")
        self._jj("describe", "-m", "base", check=True)
        parent_change = self._jj(
            "log", "-r", "@", "--no-graph", "-T", "change_id",
            check=True).stdout.strip()
        parent_c1 = self.commit_of("@")
        self.sync("@")

        self._jj("new", "-m", "child", check=True)
        self._write("child.txt", "child content")
        self._jj("squash", check=True)
        parent_c2 = self.commit_of(parent_change)
        self.assertNotEqual(parent_c1, parent_c2)
        self.sync(parent_change)

        recs = self.rewrites_for(parent_change)
        squash = [r for r in recs if r["kind"] == "Squash"]
        self.assertTrue(squash, f"no Squash record in {recs}")
        self.assertTrue(
            any(parent_c1 in r["src_commits"] and parent_c2 in r["dst_commits"]
                for r in squash),
            f"Squash endpoints wrong: {squash}")

    def test_rebase_marks_parent_change(self):
        """jj rebase -s rewrites the moved change; a Rebase-kind record
        links old and new commits."""
        self._write("f.txt", "v1")
        self._jj("describe", "-m", "v1", check=True)
        self.sync()
        c1 = self.commit_of(self.change)

        # sibling change to rebase onto
        self._jj("new", "root()", "-m", "other", check=True)
        self._write("other.txt", "other")
        other_change = self._jj(
            "log", "-r", "@", "--no-graph", "-T", "change_id",
            check=True).stdout.strip()

        self._jj("rebase", "-s", self.change, "-d", other_change,
                 check=True)
        c2 = self.commit_of(self.change)
        self.assertNotEqual(c1, c2)
        self.sync(self.change)

        recs = self.rewrites_for(self.change)
        reb = [r for r in recs if r["kind"] == "Rebase"]
        self.assertTrue(reb, f"no Rebase record in {recs}")
        self.assertTrue(
            any(c1 in r["src_commits"] and c2 in r["dst_commits"]
                for r in reb),
            f"Rebase endpoints wrong: {reb}")

    def test_split_never_auto_maps_children(self):
        """jj split: the surviving change gets a Split-kind record; the
        new child change receives NO RewriteRecord claiming lineage from
        the parent (children are only mapped via explicit `gj rewrite`)."""
        self._write("a.txt", "a")
        self._write("b.txt", "b")
        self._jj("describe", "-m", "base", check=True)
        split_change = self.change
        c1 = self.commit_of("@")
        self.sync()

        self._jj("split", "-m", "part1", "a.txt", check=True)
        # @ is now the remaining part (new change id); the described
        # change keeps its id on the split-off part.
        child_change = self._jj(
            "log", "-r", "@", "--no-graph", "-T", "change_id",
            check=True).stdout.strip()
        part1_commit = self.commit_of(split_change)
        self.sync(split_change)
        self.sync(child_change)

        recs = self.rewrites_for(split_change)
        split = [r for r in recs if r["kind"] == "Split"]
        self.assertTrue(split, f"no Split record in {recs}")
        self.assertTrue(
            any(c1 in r["src_commits"] and part1_commit in r["dst_commits"]
                for r in split),
            f"Split endpoints wrong: {split}")

        # the child change must not appear as a rewrite SOURCE of any
        # record — the verified split-origin marker names it as a
        # destination but claims no source/mapping (N2-R28)
        child_recs = self.rewrites_for(child_change)
        claimed = [r for r in child_recs if r["src_commits"]]
        self.assertEqual(claimed, [],
                         f"child change auto-mapped: {child_recs}")
        self.assertTrue(
            any(r["kind"] == "Split" and not r["src_commits"]
                for r in child_recs),
            f"no split-origin marker recorded: {child_recs}")

    def test_split_why_lineage_and_obligation(self):
        """MVP-5: through `why`, the split origin stays visible on the
        surviving change while the child's correspondence remains
        unresolved — the parent's judgments do not leak across, and a
        verification recorded on the pre-split commit does NOT satisfy
        the obligation on the child."""
        sys.path.insert(0, ROOT)
        from gj import canon

        self._write("a.txt", "a")
        self._write("b.txt", "b")
        self._write("marker.txt", "ok\n")
        self._jj("describe", "-m", "base", check=True)
        parent = self.change
        self.sync()

        # confirmed judgment + satisfied verification obligation on
        # the pre-split commit
        cand = json.loads(self._gj(
            "decide", "--reason", "parent judgment",
            "--claim", "c-parent", "--conclusion", "Accept").stdout)[
            "judgment"]
        jpar = json.loads(self._gj("confirm", cand[:12]).stdout)[
            "judgment"]
        tpl_dir = tempfile.mkdtemp()
        tpl_path = os.path.join(tpl_dir, "tpl.json")
        cmd = "grep -q ok marker.txt"
        with open(tpl_path, "w") as f:
            json.dump([{
                "key": "smoke",
                "criterion": canon.artifact_hash(cmd.encode()),
                "expected_result": "smoke passes",
                "expected_outcome": "Success",
                "accepted_evidence": "Replayable",
                "runner": "local-exec"}], f)
        req = json.loads(self._gj(
            "requirement", "--expected-behavior", "marker ok",
            "--scope-json", '{"state":"Declared","conditions":[]}',
            "--templates-json", tpl_path).stdout)["requirement"]
        dec = json.loads(self._gj(
            "decide", "--reason", "marker verified",
            "--claim", "c-evidence", "--conclusion", "Accept",
            "--evidence-cmd", cmd, "--replayable").stdout)
        eid = dec["evidence"]
        rep = json.loads(self._gj(
            "evidence-replay", eid[:12], "--requirement", req[:12],
            "--template", "smoke").stdout)
        self.assertEqual(rep["result"], "pass")
        wp = json.loads(self._gj("why", parent).stdout)
        obl_p = [o for o in wp["verification"]["obligations"]
                 if o["template"] == "smoke"]
        self.assertEqual(len(obl_p), 1)
        self.assertEqual(obl_p[0]["state"], "Satisfied")

        # real jj split: surviving change keeps its id on part1, the
        # remaining part becomes a NEW change id
        self._jj("split", "-m", "part1", "a.txt", check=True)
        child_change = self._jj(
            "log", "-r", "@", "--no-graph", "-T", "change_id",
            check=True).stdout.strip()
        self.assertNotEqual(child_change, parent)
        self.sync(parent)
        self.sync(child_change)

        # child why: no inferred mapping — the parent's confirmed
        # judgment is absent and no rewrite provenance is claimed
        wc = json.loads(self._gj("why", child_change).stdout)
        jids = {j["judgment"] for j in wc["decision"]["judgments"]}
        self.assertNotIn(jpar, jids)
        self.assertNotIn(cand, jids)
        # no record claims a source->child mapping; the split-origin
        # marker (empty sources) is the only RewriteRecord naming it
        self.assertEqual(
            [r for r in (wc.get("rewrites") or []) if r["sources"]],
            [])
        self.assertTrue(any(
            r["kind"] == "Split" and not r["sources"]
            for r in wc.get("rewrites") or []), wc.get("rewrites"))
        # split origin stays confirmable: the parent's verified Split
        # record surfaces as origin_splits and the per-part
        # correspondence is reported unresolved
        rt = wc["realization_trace"]
        self.assertTrue(rt["origin_splits"], rt)
        self.assertTrue(
            any(m["code"] == "split-correspondence-unknown"
                for m in rt["missing"]), rt["missing"])

        # an obligation registered ON the child is not satisfied by the
        # parent's commit-bound verification (obligations are bound to
        # the change their template targeted at registration)
        req2 = json.loads(self._gj(
            "requirement", "--expected-behavior", "marker ok on child",
            "--scope-json", '{"state":"Declared","conditions":[]}',
            "--templates-json", tpl_path).stdout)["requirement"]
        wc2 = json.loads(self._gj("why", child_change).stdout)
        obl_c = [o for o in wc2["verification"]["obligations"]
                 if o["requirement"] == req2]
        self.assertEqual(len(obl_c), 1, obl_c)
        self.assertEqual(obl_c[0]["state"], "Required", obl_c)
        self.assertEqual(obl_c[0]["evidence"], [])
        # the parent's verification is bound to a DIFFERENT obligation
        # key (different requirement version + target), so it is not
        # even a satisfaction candidate for the child
        self.assertNotEqual(obl_c[0]["key"], obl_p[0]["key"])

        # split origin stays visible on the surviving change's why
        wp2 = json.loads(self._gj("why", parent).stdout)
        kinds = [x["kind"] for x in wp2.get("rewrites", [])]
        self.assertIn("Split", kinds)
        # same-obligation-key evidence invalidation: the split moved
        # the parent's selected commit, so the SAME ObligationKey's
        # pre-split verification is now a commit-mismatch — the
        # obligation is no longer Satisfied
        obl_p2 = [o for o in wp2["verification"]["obligations"]
                  if o["template"] == "smoke"]
        self.assertEqual(len(obl_p2), 1, obl_p2)
        self.assertEqual(obl_p2[0]["key"], obl_p[0]["key"])
        self.assertNotEqual(obl_p2[0]["state"], "Satisfied", obl_p2)
        self.assertTrue(
            any("commit-mismatch" in m for m in obl_p2[0]["missing"]),
            obl_p2)


if __name__ == "__main__":
    unittest.main()
