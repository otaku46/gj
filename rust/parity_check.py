#!/usr/bin/env python3
"""Parity check: `python3 -m gj why` vs `gj-rs why` on real jj+gj repos.

Builds scenarios with the Python CLI (the write path is not ported yet),
then compares the two `why` outputs semantically — array order is
normalized since ledger iteration order is not part of the contract.
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUST_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "target", "debug", "gj-rs")
GJ = [sys.executable, "-m", "gj"]


class Repo:
    """A real jj+gj repo. `impl` selects which CLI writes the ledger:
    "py" = `python3 -m gj`, "rs" = the Rust `gj-rs` binary. Either way,
    BOTH `why` implementations are compared at every checkpoint, so a
    Rust-written ledger is always read back by the Python CLI too."""

    def __init__(self, impl="py"):
        assert impl in ("py", "rs")
        self.impl = impl
        self.tmp = tempfile.mkdtemp()
        self.token = ""
        subprocess.run(["jj", "git", "init"], cwd=self.tmp, check=True,
                       capture_output=True)
        self.run(["jj", "describe", "-m", "init"], check=True)
        self.gj_json("init", check=True)
        with open(os.path.join(self.tmp, ".jj", "gj-confirm.token")) as f:
            self.token = f.read().strip()
        self.change = self.run(
            ["jj", "log", "-r", "@", "--no-graph", "-T", "change_id"],
            check=True).stdout.strip()

    def gj_argv(self):
        return GJ if self.impl == "py" else [RUST_BIN]

    def run(self, args, check=True, env_extra=None):
        env = dict(os.environ, PYTHONPATH=ROOT,
                   GJ_CONFIRM_TOKEN=self.token)
        if env_extra:
            env.update(env_extra)
        p = subprocess.run(args, cwd=self.tmp, env=env,
                           capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError(f"{args} failed: {p.stderr}{p.stdout}")
        return p

    def gj(self, *args, **kw):
        return self.gj_json(*args, **kw)

    def gj_json(self, *args, check=True, env_extra=None):
        p = self.run(self.gj_argv() + list(args), check=check,
                     env_extra=env_extra)
        return json.loads(p.stdout)

    def decide_confirm(self, reason, claim, conclusion="Accept",
                       conflict=None, extra=()):
        args = ["decide", "--reason", reason, "--claim", claim,
                "--conclusion", conclusion, *extra]
        if conflict:
            args += ["--conflict", conflict]
        cand = self.gj_json(*args)["judgment"]
        return self.gj_json("confirm", cand[:12])["judgment"]

    def conflict(self, *judgments, kind="LogicalContradiction",
                 overlap=None):
        args = ["conflict", "--participants",
                ",".join(j[:12] for j in judgments),
                "--kind", kind, "--token", self.token]
        if overlap is not None:
            args += ["--overlap-json", overlap]
        return self.gj_json(*args)["conflict"]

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
            "--conflict", conflict_id[:12], "--token", self.token)

    def premise(self, path):
        return self.gj_json("premise", path)

    def write(self, name, content):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(content)

    def snapshot(self):
        """Commit the working copy into @ (`jj st`). Premise and
        evidence observations are pinned to the realized commit, so
        files must be committed before they can be observed."""
        self.run(["jj", "st"], check=True)

    def remove(self, name):
        os.remove(os.path.join(self.tmp, name))

    def why_py(self):
        # ALWAYS the Python CLI — routing through gj_json would run the
        # repo's own impl (rs) and compare Rust against itself (N2-R23)
        p = self.run(GJ + ["why", self.change])
        return json.loads(p.stdout)

    def why_rs(self):
        p = self.run([RUST_BIN, "why", self.change])
        return json.loads(p.stdout)

    def ledger_py(self):
        """Python-side ground truth: head + visible object type counts."""
        sys.path.insert(0, ROOT)
        from gj.store import Ledger
        ledger = Ledger.find(self.tmp)
        head = ledger.head()
        objs = ledger.visible_objects(head)
        hist = {}
        for rt, _ in objs.values():
            hist[rt] = hist.get(rt, 0) + 1
        return head, len(objs), hist

    def rewrite_kinds_py(self, change=None):
        """Kinds of RewriteRecords visible at HEAD (ledger ground truth,
        independent of which CLI wrote them). When `change` is given, only
        records whose source anchor belongs to that change are counted —
        unrelated @ changes pick up extra Amend records from ordinary jj
        working-copy snapshots, which is expected noise."""
        sys.path.insert(0, ROOT)
        from gj.store import Ledger
        ledger = Ledger.find(self.tmp)
        objs = ledger.visible_objects(ledger.head())
        kinds = []
        for rt, p in objs.values():
            if rt != "RewriteRecord":
                continue
            if change:
                src = objs.get(p["sources"][0])
                if not src or not str(src[1].get("change", "")) \
                        .startswith(change):
                    continue
            kinds.append(p.get("kind"))
        return sorted(kinds)

    def verify_rs(self):
        p = self.run([RUST_BIN, "verify"])
        return json.loads(p.stdout)

    def revinfo_rs(self, rev):
        p = self.run([RUST_BIN, "revinfo", rev])
        return json.loads(p.stdout)


def normalize(why):
    """Semantic comparison: sort judgment/conflict arrays, drop nothing."""
    w = json.loads(json.dumps(why))
    w["decision"]["judgments"].sort(
        key=lambda j: j.get("judgment") or "")
    for j in w["decision"]["judgments"]:
        j["dispositions"].sort(key=lambda d: json.dumps(d, sort_keys=True))
        j["evidence"].sort(key=lambda e: e.get("evidence") or "")
        j["derived_from"] = sorted(j.get("derived_from") or [])
    w["conflicts"].sort(key=lambda c: c.get("conflict") or "")
    for c in w["conflicts"]:
        c["participants"] = sorted(c.get("participants") or [])
    return w


def check(name, repo, expected=None):
    ok = True
    # milestone 1: canon + ledger read — every stored ObjectId must
    # recompute identically, and the visible set at HEAD must match
    v = repo.verify_rs()
    if v.get("mismatched"):
        print(f"FAIL {name}/verify-objects mismatched={v['mismatched'][:3]}")
        ok = False
    head, nobj, hist = repo.ledger_py()
    ri = repo.revinfo_rs(head)
    if ri.get("objects") != nobj or ri.get("types") != hist:
        print(f"FAIL {name}/revinfo py=({nobj},{hist}) rs={ri}")
        ok = False
    py = repo.why_py()
    rs = repo.why_rs()
    a, b = normalize(py), normalize(rs)
    # expected dialectic state (independent of which CLI wrote the ledger)
    if expected:
        exp_state = expected.get("state")
        if exp_state and a["decision"]["state"] != exp_state:
            print(f"FAIL {name}/expected state={exp_state} "
                  f"got {a['decision']['state']}")
            ok = False
        exp_conf = expected.get("conflict_states")
        if exp_conf is not None:
            got = sorted(c.get("state") for c in a.get("conflicts", []))
            if got != sorted(exp_conf):
                print(f"FAIL {name}/expected conflict_states={exp_conf} "
                      f"got {got}")
                ok = False
        # content assertions: the why output must still carry the daily-
        # driver facts (both proposals' reasons, adoption reason, evidence)
        judgments = a["decision"].get("judgments", [])
        for sub in expected.get("judgment_reasons", []):
            if not any(sub in (j.get("reason") or "") for j in judgments):
                print(f"FAIL {name}/missing judgment reason {sub!r}")
                ok = False
        rsn = expected.get("resolution_reason")
        if rsn and not any(
                rsn in ((c.get("resolution") or {}).get("reason") or "")
                for c in a.get("conflicts", [])):
            print(f"FAIL {name}/missing resolution reason {rsn!r}")
            ok = False
        if expected.get("evidence_present") and not any(
                j.get("evidence") for j in judgments):
            print(f"FAIL {name}/expected evidence on a judgment")
            ok = False
        for rt in expected.get("hist_contains", []):
            if rt not in hist:
                print(f"FAIL {name}/ledger missing record type {rt}")
                ok = False
        rk = expected.get("rewrite_kinds")
        if rk is not None and repo.rewrite_kinds_py(repo.change) != sorted(rk):
            print(f"FAIL {name}/rewrite_kinds "
                  f"expected={sorted(rk)} "
                  f"got={repo.rewrite_kinds_py(repo.change)}")
            ok = False
    if a == b and ok:
        print(f"PASS {name}  state={a['decision']['state']}")
        return True
    if a == b:
        print(f"FAIL {name} (ledger/expectation checks failed, why matched)")
        return False
    print(f"FAIL {name}")
    # locate first difference for debugging
    for key in ("decision", "conflicts", "cut", "target"):
        if a.get(key) != b.get(key):
            print(f"  diff in {key}:")
            print("   py:", json.dumps(a.get(key), ensure_ascii=False)[:2000])
            print("   rs:", json.dumps(b.get(key), ensure_ascii=False)[:2000])
            break
    return False


def scenario_conflict_resolve_cycle(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    cid = r.conflict(a, b)
    yield r, "conflict-active", \
        {"state": "Conflict", "conflict_states": ["active"]}
    res = r.decide_confirm("A is correct because reasons",
                           "resolution-A", "Accept", conflict=cid)
    r.resolves(res, cid, a)
    yield r, "resolved", \
        {"state": "Resolved", "conflict_states": ["resolved"]}
    # defeat the resolution judgment -> reopens
    d = r.decide_confirm("prefer B actually", "claim-D", "Reject")
    r.defeats(d, res)
    # N2-R16: a crafted Resolves edge whose `from` is a PARTICIPANT of
    # the conflict must stay invalid — read-side validation mirrors
    # the CLI contract (target match, non-participant, kind, selected)
    from gj import records as _records
    head_m = r.ledger_py()[0]
    ctx_head = next(p for _, (t, p) in _all_objects(r).items()
                    if t == "ContextSnapshot")
    ruleset = ctx_head.get("ruleset")
    ctx_m = _records.mk(
        "ContextSnapshot", as_of_revision=head_m,
        operation="crafted-resolve-op", ruleset=ruleset,
        observations_commit="0" * 64, observations=[],
        inventory=[], evidence_inputs=[])
    ctx_m_oid = _records.oid("ContextSnapshot", ctx_m)
    cut_m = _records.mk(
        "CutRef", ledger_revision=head_m,
        operation="crafted-resolve-op", context=ctx_m_oid,
        ruleset=ruleset)
    genesis_oid = next(
        oid for oid, (rt, p) in _all_objects(r).items()
        if rt == "Authority" and p.get("principal") == "local")
    bad_resolves = _records.mk(
        "Resolves", **{"from": a, "to": cid, "selected": [a],
                       "confirmation": _records.mk(
                           "EdgeConfirmation",
                           guard=_records.scope_declared_empty(),
                           recorder="local",
                           authority=_records.mk(
                               "AuthorityRef", principal="local",
                               grant=genesis_oid,
                               operation="ConfirmEdge"),
                           evaluation_cut=cut_m, evidence=[])})
    # N2-R16: a Resolves whose `from` legitimately targets the conflict
    # (the defeated resolution judgment) but whose `selected` holds
    # non-string elements must be rejected WITHOUT crashing the query
    bad_sel = _records.mk(
        "Resolves", **{"from": res, "to": cid, "selected": [{"bad": 1}],
                       "confirmation": _records.mk(
                           "EdgeConfirmation",
                           guard=_records.scope_declared_empty(),
                           recorder="local",
                           authority=_records.mk(
                               "AuthorityRef", principal="local",
                               grant=genesis_oid,
                               operation="ConfirmEdge"),
                           evaluation_cut=cut_m, evidence=[])})
    # N2-R17: a Conflict whose `participants` holds non-string
    # elements must be excluded from conflict evaluation entirely —
    # neither implementation may crash nor partially interpret it
    bad_conflict = _records.mk(
        "Conflict", participants=[a, {"bad": 1}],
        kind="LogicalContradiction",
        overlap=_records.scope_declared_empty(), detected_at=cut_m,
        detector="local", detection_premises="m" * 64, evidence=[])
    _publish_raw(r, ("ctx-m", "ContextSnapshot", ctx_m),
                 ("res-m", "Resolves", bad_resolves),
                 ("res-m2", "Resolves", bad_sel),
                 ("conf-bad", "Conflict", bad_conflict))
    yield r, "reopened", \
        {"state": "Conflict", "conflict_states": ["active"]}

    # N2-R18: `gj conflict`'s existing check must treat imported
    # duplicate participants as the same SET and must not crash on a
    # non-string kind — both CLIs agree on "existing" vs new publish.
    # NOTE: ledger.publish canonicalizes set fields, so the duplicate
    # is re-injected into the stored object JSON below.
    dup_conflict = _records.mk(
        "Conflict", participants=[a, d],
        kind="LogicalContradiction",
        overlap=_records.scope_declared_empty(), detected_at=cut_m,
        detector="local", detection_premises="m" * 64, evidence=[])
    manifest_oid = next(
        oid for oid, (t, _p) in _all_objects(r).items()
        if t == "PremiseManifest")
    bad_kind = _records.mk(
        "Conflict", participants=[b, d],
        kind={"bad": 1},
        overlap=_records.scope_declared_empty(), detected_at=cut_m,
        detector="local", detection_premises=manifest_oid, evidence=[])
    dup_oid = _records.oid("Conflict", dup_conflict)
    bad_kind_oid = _records.oid("Conflict", bad_kind)
    _publish_raw(r, ("conf-dup", "Conflict", dup_conflict),
                 ("conf-bkind", "Conflict", bad_kind))
    # the malformed-kind Conflict must not surface in `why` at all —
    # it is excluded before conflict evaluation (CF-1 kind check)
    w = r.why_py()
    assert not any(c.get("conflict") == bad_kind_oid
                   for c in w.get("conflicts", [])), \
        f"{impl}: malformed-kind conflict appeared in why: {w}"
    # re-inject the duplicate participant into the STORED payload —
    # publish-time canonicalization already deduplicated it
    obj_path = os.path.join(r.tmp, ".gj", "objects",
                            dup_oid + ".json")
    with open(obj_path) as f:
        doc = json.load(f)
    doc["payload"]["participants"] = [a, a, d]
    with open(obj_path, "w") as f:
        json.dump(doc, f, ensure_ascii=False)
    head_before = r.ledger_py()[0]
    out = r.conflict(a, d)
    assert out == "existing" \
        and r.ledger_py()[0] == head_before, \
        f"{impl}: duplicate-participant conflict not deduped: {out}"
    out2 = r.conflict(b, d)
    assert out2 != "existing", \
        f"{impl}: non-string kind broke conflict issuance: {out2}"


def scenario_goaltradeoff(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    c = r.decide_confirm("use C", "claim-C", "Defer")
    d = r.decide_confirm("use D", "claim-D", "Hold")
    gt1 = r.conflict(a, b, kind="GoalTradeoff")
    gt2 = r.conflict(c, d, kind="GoalTradeoff")
    ack = r.decide_confirm("acknowledge tradeoff 1", "ack-1",
                           "Accept", conflict=gt1)
    r.acknowledges(ack, gt1)
    yield r, "goaltradeoff", \
        {"state": "Unknown",
         "conflict_states": ["acknowledged", "active"]}


def scenario_overlapping_resolutions(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    c = r.decide_confirm("use C", "claim-C", "Defer")
    c1 = r.conflict(a, b)
    c2 = r.conflict(b, c)
    r1 = r.decide_confirm("pick A", "res-1", "Accept", conflict=c1)
    r2 = r.decide_confirm("pick B", "res-2", "Accept", conflict=c2)
    r.resolves(r1, c1, a)
    r.resolves(r2, c2, b)
    yield r, "overlapping", \
        {"state": "Conflict", "conflict_states": ["active", "active"]}


def scenario_premise_drift(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    cid = r.conflict(a, b)
    res = r.decide_confirm("A is correct because reasons",
                           "resolution-A", "Accept", conflict=cid)
    r.resolves(res, cid, a)
    r.write("prem_d.txt", "v1")
    r.snapshot()
    r.premise("prem_d.txt")
    d = r.decide_confirm("prefer B actually", "claim-D", "Reject")
    r.defeats(d, res)
    yield r, "attacker-fresh", \
        {"state": "Conflict", "conflict_states": ["active"]}
    r.write("prem_d.txt", "v2-drifted")
    r.snapshot()
    yield r, "attacker-drifted", \
        {"state": "Resolved", "conflict_states": ["resolved"]}
    r.remove("prem_d.txt")
    r.snapshot()
    yield r, "attacker-missing", {"state": "Unknown"}


def scenario_detection_premise(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    r.write("det.txt", "v1")
    r.snapshot()
    r.premise("det.txt")
    cid = r.conflict(a, b)
    res = r.decide_confirm("pick A", "res", "Accept", conflict=cid)
    r.resolves(res, cid, a)
    yield r, "detection-fresh", \
        {"state": "Resolved", "conflict_states": ["resolved"]}
    r.write("det.txt", "v2-drifted")
    r.snapshot()
    yield r, "detection-drifted", {"state": "Unknown"}
    r.remove("det.txt")
    r.snapshot()
    yield r, "detection-missing", {"state": "Unknown"}


def scenario_edge_replay(impl="py"):
    """Edge resubmission contract: resolves/acknowledges replays return the
    original edge id + revision without advancing HEAD (spec: same key ->
    same result). Runs under whichever CLI is driving the repo."""
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    cid = r.conflict(a, b)
    res = r.decide_confirm("pick A", "res", "Accept", conflict=cid)
    first = r.resolves(res, cid, a)
    head1 = r.ledger_py()[0]
    # resend with participants listed in a different order -> same edge
    replay = r.resolves(res, cid, a)
    head2 = r.ledger_py()[0]
    assert replay.get("replayed") is True, f"{impl}: resolves replay missing"
    assert replay.get("resolves") == first.get("resolves"), \
        f"{impl}: replay edge id differs"
    assert head1 == head2, f"{impl}: HEAD advanced on edge replay"
    yield r, "resolves-replay", \
        {"state": "Resolved", "conflict_states": ["resolved"]}


def scenario_rewrite_survival(impl="py"):
    """Daily-driver flow: two agents' proposals -> conflict -> adopt A with
    a recorded reason (+replayable evidence) -> `jj describe` (amend) ->
    `jj new root()` + `jj rebase` (rebase). At every checkpoint `why` must
    still show both proposals, the adoption resolution and its reason —
    anchored by change_id across all jj operations."""
    r = Repo(impl)
    a = r.decide_confirm(
        "agent-A proposes approach A to keep the API stable",
        "claim-A", "Accept",
        extra=("--evidence-cmd", "echo evidence-A", "--replayable"))
    b = r.decide_confirm(
        "agent-B proposes approach B for a smaller diff",
        "claim-B", "Reject")
    cid = r.conflict(a, b)
    res = r.decide_confirm(
        "adopt A: API stability outweighs diff size",
        "resolution-adopt-A", "Accept", conflict=cid)
    r.resolves(res, cid, a)
    base = {"state": "Resolved", "conflict_states": ["resolved"],
            # the resolution judgment targets the Conflict, not the
            # change — it has no RealizationLink, so its reason surfaces
            # via conflicts[].resolution, not decision.judgments
            "judgment_reasons": ["agent-A proposes", "agent-B proposes"],
            "resolution_reason": "adopt A",
            "evidence_present": True}
    yield r, "pre-rewrite", base

    # amend: rewrite @'s commit in place (same parents -> kind=Amend)
    r.run(["jj", "describe", "-m", "amended proposal set"], check=True)
    r.gj("observe")
    yield r, "post-amend", dict(
        base, hist_contains=["RewriteRecord"], rewrite_kinds=["Amend"])

    # rebase: move the change onto an unrelated new root child
    # (parents change -> kind=Rebase); @ is now the unrelated change, so
    # sync the judged change explicitly via observe --rev.
    # NOTE: `jj new root()` resets the working copy to the empty root
    # tree and deletes .gitignore from disk — without it jj starts
    # tracking .gj/, every ledger write dirties the WC, and each jj call
    # emits a snapshot op (extra anchors + Amend noise, advancing HEAD
    # between the two `why` reads). Restore it before the next jj call.
    r.run(["jj", "new", "root()", "-m", "unrelated dest"], check=True)
    r.write(".gitignore", ".gj/\n")
    r.run(["jj", "rebase", "-s", r.change, "-d", "@"], check=True)
    r.gj("observe", "--rev", r.change)
    # CA-3 op-walk: each jj operation that rewrote the change gets its
    # own chained RewriteRecord — Amend (describe) then Rebase, no
    # fan-out from every historical anchor to the newest one.
    yield r, "post-rebase", dict(
        base, hist_contains=["RewriteRecord"],
        rewrite_kinds=["Amend", "Rebase"])

    # explicit rewrite correspondence — the path for operations jj cannot
    # map itself (split/squash/undo). Anchors come from why's realization
    # section; a resend must be idempotent, and why must surface the
    # record plus per-judgment rewrite-derived provenance (CA-3).
    w = r.why_py()
    aids = {j["realization"]["anchor"]
            for j in w["decision"]["judgments"]
            if (j.get("realization") or {}).get("anchor")}
    srcs, dsts = set(), set()
    for rw in w.get("rewrites", []):
        aids.update(rw.get("sources", []))
        aids.update(rw.get("destinations", []))
        srcs.update(rw.get("sources", []))
        dsts.update(rw.get("destinations", []))
    aids = sorted(aids)
    assert len(aids) >= 2, f"{impl}: expected multiple anchors, got {aids}"
    # chronological ends, not lexicographic: oldest = source-only anchor,
    # newest = destination that is never itself rewritten away
    oldest = sorted(srcs - dsts)
    newest = sorted(dsts - srcs)
    assert oldest and newest, f"{impl}: cannot determine rewrite ends"
    out = r.gj_json("rewrite", "--kind", "Split",
                    "--from", oldest[0], "--to", newest[-1],
                    "--note", "manual split map")
    again = r.gj_json("rewrite", "--kind", "Split",
                      "--from", oldest[0], "--to", newest[-1],
                      "--note", "manual split map")
    assert again.get("replayed") is True, f"{impl}: rewrite resend not idempotent"
    assert again["rewrite"] == out["rewrite"], \
        f"{impl}: rewrite resend produced a different record"
    w2 = r.why_py()
    kinds = [x["kind"] for x in w2.get("rewrites", [])]
    assert "Split" in kinds, f"{impl}: why.rewrites missing Split: {kinds}"

    # via_rewrite is derived from the emitted per-link classes: a
    # judgment whose links are inherited through a confirmed rewrite
    # path reports True, one realized directly on the selected anchor
    # reports False (N2-R3). `jj edit` makes the rebased change current
    # again so plain decide targets its newest anchor.
    r.run(["jj", "edit", r.change], check=True)
    cand = r.gj_json("decide", "--reason", "post-rewrite anchor check",
                     "--claim", "post-rewrite-check",
                     "--conclusion", "Accept")["judgment"]
    jid_new = r.gj_json("confirm", cand[:12])["judgment"]
    new_ids = {cand, jid_new}  # candidate + confirmed records
    w3 = r.why_py()
    jnew = next(j for j in w3["decision"]["judgments"]
                if j.get("judgment") == jid_new)
    # N2-R3: via_rewrite is derived from the emitted links — True iff a
    # link is inherited through a confirmed rewrite path. The new
    # judgment is realized DIRECTLY on the selected (destination)
    # anchor, so it reports False even though that version is itself a
    # rewrite product; the pre-rewrite judgments are inherited and
    # report True.
    assert jnew["realization"].get("via_rewrite") is False, \
        f"{impl}: direct judgment on rewrite destination wrongly " \
        f"via_rewrite: {jnew['realization']}"
    old_via = [j["realization"].get("via_rewrite")
               for j in w3["decision"]["judgments"]
               if j.get("judgment") not in new_ids]
    assert old_via and all(old_via), \
        f"{impl}: pre-rewrite judgments not inherited via_rewrite: {old_via}\n" + \
        "\n".join(f"  {j.get('judgment','?')[:12]} "
                  f"anchor={(j.get('realization') or {}).get('anchor','?')[:12]} "
                  f"via={(j.get('realization') or {}).get('via_rewrite')} "
                  f"reason={(j.get('reason') or '')[:40]!r}"
                  for j in w3["decision"]["judgments"]) + \
        f"\nrewrites={json.dumps(w3.get('rewrites'), indent=1)[:3000]}"
    # the post-rewrite judgment joins the dialectic set, so the aggregate
    # state degrades from Resolved to Unknown; the conflict itself stays
    # resolved and rewrite provenance is what this checkpoint verifies
    yield r, "explicit-rewrite", dict(
        base, state="Unknown", conflict_states=["resolved"],
        hist_contains=["RewriteRecord"],
        rewrite_kinds=r.rewrite_kinds_py(r.change))


def scenario_verification_obligations(impl="py"):
    """P2/VO-1..2/VS-5: requirement chain -> obligations -> evidence-replay
    -> why verification summary. Pending until a successful verification
    matching key/commit/criterion is recorded; a failing replay and a
    superseded requirement version leave obligations Required."""
    sys.path.insert(0, ROOT)
    from gj import canon
    r = Repo(impl)
    cmd_ok = "echo ok-verification"
    marker = os.path.join(tempfile.gettempdir(),
                          f"gj-vmarker-{os.getpid()}")
    with open(marker, "w") as f:
        f.write("x\n")
    cmd_flaky = f"cat {marker}"
    da = r.gj_json("decide", "--reason", "approach A verified",
                   "--claim", "cA", "--conclusion", "Accept",
                   "--evidence-cmd", cmd_ok, "--replayable")
    eid_ok = da["evidence"]
    db = r.gj_json("decide", "--reason", "approach B flaky check",
                   "--claim", "cB", "--conclusion", "Accept",
                   "--evidence-cmd", cmd_flaky, "--replayable")
    eid_flaky = db["evidence"]
    os.remove(marker)  # replay of the flaky command will now fail

    def tpls(path_keys):
        doc = []
        for key, cmd in path_keys:
            doc.append({"key": key,
                        "criterion": canon.artifact_hash(cmd.encode()),
                        "expected_result": f"{key} passes",
                        "expected_outcome": "Success",
                        "accepted_evidence": "Replayable",
                        "runner": "local-exec"})
        # outside the repo: an untracked file in the workdir would be
        # snapshotted into a new commit and invalidate verification
        p = os.path.join(tempfile.gettempdir(),
                         f"gj-tpls-{os.getpid()}-{len(doc)}-{abs(hash(str(doc)))%9999}.json")
        with open(p, "w") as f:
            json.dump(doc, f)
        return p

    req1 = r.gj_json(
        "requirement", "--expected-behavior", "both checks must pass",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json",
        tpls([("smoke", cmd_ok), ("flaky", cmd_flaky)]))["requirement"]

    def verif():
        return r.why_py()["verification"]

    v = verif()
    assert v["state"] == "Pending", f"{impl}: expected Pending, {v['state']}"
    assert len(v["obligations"]) == 2
    assert all(o["state"] == "Required" for o in v["obligations"])
    yield r, "pending", {"hist_contains": ["Requirement", "Template"]}

    rep_ok = r.gj_json("evidence-replay", eid_ok[:12],
                       "--requirement", req1[:12], "--template", "smoke")
    assert rep_ok["result"] == "pass"
    rep_bad = r.gj_json("evidence-replay", eid_flaky[:12],
                        "--requirement", req1[:12], "--template", "flaky")
    assert rep_bad["result"] == "fail"

    v = verif()
    assert v["state"] == "Pending"
    by_tpl = {o["template"]: o for o in v["obligations"]}
    assert by_tpl["smoke"]["state"] == "Satisfied", by_tpl["smoke"]
    assert by_tpl["smoke"]["evidence"] == [eid_ok]
    assert by_tpl["flaky"]["state"] == "Required"
    assert any("result-fail" in m for m in by_tpl["flaky"]["missing"]), \
        by_tpl["flaky"]["missing"]
    assert v["evidence_states"][0]["state"] == "Replayable"
    yield r, "mixed", {"hist_contains": ["VerificationRecord",
                                       "EvidenceEvent"]}

    # requirement v2 supersedes v1 with only the smoke template -> the
    # flaky obligation leaves the visible tail set
    req2 = r.gj_json(
        "requirement", "--expected-behavior", "smoke check must pass",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json", tpls([("smoke", cmd_ok)]),
        "--previous", req1[:12])["requirement"]
    # VO-1: v1 already has a successor -> another branch is rejected
    bad = r.run(r.gj_argv() + [
        "requirement", "--expected-behavior", "branch attempt",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json", tpls([("smoke", cmd_ok)]),
        "--previous", req1[:12]], check=False)
    assert bad.returncode != 0, f"{impl}: requirement branching accepted"

    # the obligation key binds the requirement VERSION, so v2 needs its
    # own successful verification record before it can be Satisfied
    rep_ok2 = r.gj_json("evidence-replay", eid_ok[:12],
                        "--requirement", req2[:12], "--template", "smoke")
    assert rep_ok2["result"] == "pass"

    v = verif()
    assert v["state"] == "Verified", f"{impl}: {v['state']}"
    assert len(v["obligations"]) == 1
    o = v["obligations"][0]
    assert o["state"] == "Satisfied" and o["template"] == "smoke"
    assert o["evidence"] == [eid_ok]
    es = v["evidence_states"]
    assert len(es) == 1 and es[0]["state"] == "Replayable" \
        and es[0]["guarantee"] == "VerificationResult" \
        and es[0]["verification_result"] == rep_ok2["verification"]
    yield r, "verified", {"hist_contains": ["ObligationKey"]}


def scenario_replay_materialization(impl="py"):
    """R1: evidence-replay executes the criterion inside a materialization
    of the RECORDED commit, never the caller's worktree. A command that
    passes at the recorded commit but fails in the current worktree must
    still replay as pass, and the output records the replayed commit."""
    sys.path.insert(0, ROOT)
    from gj import canon
    r = Repo(impl)
    with open(os.path.join(r.tmp, "marker.txt"), "w") as f:
        f.write("A\n")
    r.run(["jj", "st"], check=True)  # snapshot marker into the commit
    cmd = "grep -q A marker.txt"
    d = r.gj_json("decide", "--reason", "commit-bound replay",
                  "--claim", "cM", "--conclusion", "Accept",
                  "--evidence-cmd", cmd, "--replayable")
    eid = d["evidence"]
    tpls = [{"key": "smoke",
             "criterion": canon.artifact_hash(cmd.encode()),
             "expected_result": "smoke passes",
             "expected_outcome": "Success",
             "accepted_evidence": "Replayable",
             "runner": "local-exec"}]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-rm-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json("requirement", "--expected-behavior", "marker check",
                    "--scope-json", '{"state":"Declared","conditions":[]}',
                    "--templates-json", tp)["requirement"]
    # dirty the worktree: the CURRENT tree no longer satisfies the check,
    # so a worktree-bound replay would fail while the commit-bound one
    # must still pass
    with open(os.path.join(r.tmp, "marker.txt"), "w") as f:
        f.write("B\n")
    r.run(["jj", "st"], check=True)
    rep = r.gj_json("evidence-replay", eid[:12],
                    "--requirement", req[:12], "--template", "smoke")
    assert rep["result"] == "pass", rep
    out_path = os.path.join(r.tmp, ".gj", "artifacts",
                            rep["output_artifact"])
    with open(out_path, "rb") as f:
        out = f.read().decode()
    assert "replayed_commit:" in out, out
    # the replayed commit is the VerificationRecord's bound commit — the
    # commit the evidence target realized, not the post-edit worktree
    # commit (the worktree now contains marker.txt=B)
    vr = _payload_of(r, rep["verification"][:12], "VerificationRecord")[1]
    assert vr.get("replay_binding") == "commit-materialized"
    assert f"replayed_commit: {vr['commit']}" in out, (out, vr)
    cur = r.run(["jj", "log", "-r", "@", "--no-graph",
                 "-T", "commit_id"], check=True).stdout.strip()
    assert vr["commit"] != cur, "replay ran against the live worktree"

    # batch-parser regression: two files sharing ONE blob followed by a
    # file with different bytes. A parser that skips an already-seen
    # oid without consuming its response stores the second copy's bytes
    # under the third file's oid — the materialized tree would then
    # differ from the recorded commit.
    r.write("dup-a.txt", "shared-bytes\n")
    r.write("dup-b.txt", "shared-bytes\n")
    r.write("uniq.txt", "unique-bytes\n")
    r.run(["jj", "st"], check=True)
    cmd2 = "cat dup-a.txt dup-b.txt uniq.txt"
    d2 = r.gj_json("decide", "--reason", "dup blobs",
                   "--claim", "cD", "--conclusion", "Accept",
                   "--evidence-cmd", cmd2, "--replayable")
    cap2 = _payload_of(r, d2["evidence"][:12], "EvidenceCapsule")[1]
    with open(os.path.join(r.tmp, ".gj", "artifacts",
                           cap2["artifact"]), "rb") as f:
        blob = f.read()
    assert blob.count(b"shared-bytes") == 2 \
        and b"unique-bytes" in blob, blob

    # replacement-ref regression: `git replace A C` must not let the
    # materializer serve C's tree under A's recorded identity. The
    # criterion passes on A's tree (marker.txt=A) and fails on the
    # current tree (marker.txt=B), so a pass proves the original
    # commit's bytes were used.
    cur_c = r.run(["jj", "log", "-r", "@", "--no-graph",
                   "-T", "commit_id"], check=True).stdout.strip()
    r.run(["git", "-C", r.tmp, "replace", vr["commit"], cur_c],
          check=True)
    try:
        rep_r = r.gj_json("evidence-replay", eid[:12],
                          "--requirement", req[:12],
                          "--template", "smoke")
        assert rep_r["result"] == "pass", rep_r
    finally:
        r.run(["git", "-C", r.tmp, "replace", "-d", vr["commit"]],
              check=True)

    # S1: tamper the criterion artifact's CONTENT under its original
    # name — the replay must refuse before executing or publishing
    ep = _payload_of(r, eid[:12], "EvidenceCapsule")[1]
    crit = ep["replay_spec"]["criterion"]
    crit_path = os.path.join(r.tmp, ".gj", "artifacts", crit)
    head_before = r.ledger_py()[0]
    with open(crit_path, "wb") as f:
        f.write(b"echo TAMPERED")
    bad = r.run(r.gj_argv() + [
        "evidence-replay", eid[:12], "--requirement", req[:12],
        "--template", "smoke"], check=False)
    assert bad.returncode != 0, f"{impl}: tampered criterion replayed"
    assert r.ledger_py()[0] == head_before, \
        f"{impl}: tampered replay published records"
    yield r, "materialized", {"hist_contains": ["VerificationRecord"]}


def scenario_env_profile(impl="py"):
    """S2: the local replay environment is a pinned profile — shell,
    allowlisted env inputs and tool identity hashed into the environment
    id. A drifted environment refuses replay before executing, a
    template-pinned expected environment gates obligation satisfaction,
    and a tracked file excluded from `git archive` via export-ignore is
    still materialized for the criterion."""
    sys.path.insert(0, ROOT)
    from gj import canon
    r = Repo(impl)
    # tracked file that `git archive` would silently drop
    r.write(".gitattributes", "payload.secret export-ignore\n")
    r.write("payload.secret", "topsecret\n")
    r.run(["jj", "st"], check=True)
    cmd = "cat payload.secret"
    d = r.gj_json("decide", "--reason", "env profile",
                  "--claim", "cE", "--conclusion", "Accept",
                  "--evidence-cmd", cmd, "--replayable")
    eid = d["evidence"]
    ep = _payload_of(r, eid[:12], "EvidenceCapsule")[1]
    env_id = ep["replay_spec"]["environment"]
    assert env_id.startswith("local:") and len(env_id) == 70, env_id

    crit = canon.artifact_hash(cmd.encode())
    tpls = [
        {"key": "smoke",
         "criterion": crit, "expected_result": "passes",
         "expected_outcome": "Success",
         "accepted_evidence": "Both", "runner": "local-exec",
         "environment": env_id},
        {"key": "smoke-wrong-env",
         "criterion": crit, "expected_result": "passes",
         "expected_outcome": "Success",
         "accepted_evidence": "Both", "runner": "local-exec",
         "environment": "local:" + "0" * 64},
        {"key": "smoke-ro",
         "criterion": crit, "expected_result": "passes",
         "expected_outcome": "Success",
         "accepted_evidence": "Replayable", "runner": "local-exec",
         "environment": env_id},
    ]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-env-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json("requirement", "--expected-behavior", "env check",
                    "--scope-json", '{"state":"Declared","conditions":[]}',
                    "--templates-json", tp)["requirement"]

    # environment drift: an allowlisted input (USER) changes the pinned
    # profile, so the recorded spec can no longer be reproduced — the
    # replay must refuse BEFORE executing or publishing anything
    head0 = r.ledger_py()[0]
    env2 = dict(os.environ, PYTHONPATH=ROOT,
                GJ_CONFIRM_TOKEN=r.token, USER="drifted-user")
    p = subprocess.run(r.gj_argv() + [
        "evidence-replay", eid[:12], "--requirement", req[:12],
        "--template", "smoke"], cwd=r.tmp, env=env2,
        capture_output=True, text=True)
    assert p.returncode != 0, f"{impl}: drifted env replayed"
    assert r.ledger_py()[0] == head0, f"{impl}: drifted replay published"

    # honest replay: export-ignore must not shrink the materialized tree
    rep = r.gj_json("evidence-replay", eid[:12],
                    "--requirement", req[:12], "--template", "smoke")
    assert rep["result"] == "pass", rep
    out_path = os.path.join(r.tmp, ".gj", "artifacts",
                            rep["output_artifact"])
    with open(out_path, "rb") as f:
        assert b"topsecret" in f.read(), "export-ignored file missing"

    # the wrong-env template records a VR under ITS obligation key, but
    # the pinned template environment rejects it at evaluation time
    rep2 = r.gj_json("evidence-replay", eid[:12],
                     "--requirement", req[:12],
                     "--template", "smoke-wrong-env")
    assert rep2["result"] == "pass", rep2
    rep3 = r.gj_json("evidence-replay", eid[:12],
                     "--requirement", req[:12],
                     "--template", "smoke-ro")
    assert rep3["result"] == "pass", rep3
    w = r.gj_json("why", r.change)
    obs = {o["template"]: o for o in
           (w.get("verification") or {}).get("obligations", [])}
    assert obs["smoke"]["state"] == "Satisfied", obs["smoke"]
    assert obs["smoke-ro"]["state"] == "Satisfied", obs["smoke-ro"]
    wrong = obs["smoke-wrong-env"]
    assert wrong["state"] == "Required", wrong
    assert any("environment-mismatch" in m for m in wrong["missing"]), \
        wrong["missing"]

    # T1: --replayable first acquisition runs under the SAME contract
    # as replay — the recorded commit's materialized tree and ONLY the
    # pinned env inputs (exec-argv-v1, no shell). Run from a
    # subdirectory with a non-allowlisted env var set: the criterion
    # must still see the repo-root tree.
    sub = os.path.join(r.tmp, "sub")
    os.makedirs(sub, exist_ok=True)
    env3 = dict(os.environ, PYTHONPATH=ROOT,
                GJ_CONFIRM_TOKEN=r.token, FEATURE_FLAG="sekret")
    p = subprocess.run(
        r.gj_argv() + ["decide", "--reason", "env contract",
                       "--claim", "cT1", "--conclusion", "Accept",
                       # "./payload.secret" keeps this criterion text
                       # distinct from the template-pinned one, so its
                       # replay cannot satisfy the smoke obligation
                       "--evidence-cmd", "cat ./payload.secret",
                       "--replayable"],
        cwd=sub, env=env3, capture_output=True, text=True)
    assert p.returncode == 0, \
        f"{impl}: subdir decide failed: {p.stderr}{p.stdout}"
    eid2 = json.loads(p.stdout)["evidence"]
    cap2 = _payload_of(r, eid2[:12], "EvidenceCapsule")[1]
    with open(os.path.join(r.tmp, ".gj", "artifacts", cap2["artifact"]),
              "rb") as f:
        blob = f.read()
    assert b"topsecret" in blob and b"sekret" not in blob, blob
    rep4 = r.gj_json("evidence-replay", eid2[:12],
                     "--requirement", req[:12], "--template", "smoke")
    assert rep4["result"] == "pass", rep4
    # the scrubbed environment itself: printenv dumps ONLY allowlisted
    # inputs — FEATURE_FLAG must never appear
    p = subprocess.run(
        r.gj_argv() + ["decide", "--reason", "env scrub",
                       "--claim", "cT1b", "--conclusion", "Accept",
                       "--evidence-cmd", "printenv", "--replayable"],
        cwd=r.tmp, env=env3, capture_output=True, text=True)
    assert p.returncode == 0, \
        f"{impl}: printenv decide failed: {p.stderr}{p.stdout}"
    eid4 = json.loads(p.stdout)["evidence"]
    cap4 = _payload_of(r, eid4[:12], "EvidenceCapsule")[1]
    with open(os.path.join(r.tmp, ".gj", "artifacts", cap4["artifact"]),
              "rb") as f:
        blob4 = f.read()
    assert b"PATH=" in blob4 and b"FEATURE_FLAG" not in blob4 \
        and b"sekret" not in blob4, blob4

    # T2: the criterion's own executable is bound as an entity. A
    # checker replaced IN PLACE at the same PATH must move the pinned
    # profile — replay under the recorded profile refuses before
    # executing. exec-argv-v1 admits only TRUSTED single-purpose
    # tools (the allowlist, not a denylist, is the proof boundary),
    # so the fixture binary takes an allowlisted name and lives
    # OUTSIDE the repo — the worktree (and therefore the realized
    # commit every VerificationRecord binds) stays unchanged.
    fakebin = tempfile.mkdtemp(prefix="gj-fakebin-")
    checker = os.path.join(fakebin, "cat")
    # PATH-shadowed allowlisted name: a compiled binary that returns
    # immediately (macOS kills copied system binaries)
    src = os.path.join(fakebin, "mycheck.c")
    with open(src, "w") as f:
        f.write("int main(void){return 0;}\n")
    subprocess.run(["cc", "-O2", "-o", checker, src], check=True)
    penv = dict(os.environ, PYTHONPATH=ROOT,
                GJ_CONFIRM_TOKEN=r.token,
                PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
    p = subprocess.run(
        r.gj_argv() + ["decide", "--reason", "tool pin",
                       "--claim", "cT2", "--conclusion", "Accept",
                       "--evidence-cmd", "cat", "--replayable"],
        cwd=r.tmp, env=penv, capture_output=True, text=True)
    assert p.returncode == 0, \
        f"{impl}: checker decide failed: {p.stderr}{p.stdout}"
    eid3 = json.loads(p.stdout)["evidence"]
    # same PATH, same reported identity surface — only the binary bytes
    # change. The replacement is never executed (the replay refuses on
    # the environment mismatch first), so arbitrary non-script bytes
    # suffice to move the content hash.
    with open(checker, "wb") as f:
        f.write(b"replaced-binary-v2\n")
    head_b = r.ledger_py()[0]
    p = subprocess.run(
        r.gj_argv() + ["evidence-replay", eid3[:12],
                       "--requirement", req[:12], "--template", "smoke"],
        cwd=r.tmp, env=penv, capture_output=True, text=True)
    assert p.returncode != 0, \
        f"{impl}: replaced checker replayed under old profile"
    assert r.ledger_py()[0] == head_b, \
        f"{impl}: refused replay still published"

    # T3: adding a VALID attestation flips the display standing to
    # Attested, but a Replayable-only obligation must stay Satisfied —
    # replay and attestation proofs are evaluated independently.
    keydir = tempfile.mkdtemp()
    attkey = _ssh_keypair(keydir, "env-att")
    vkey = _ssh_keypair(keydir, "env-vrf")
    r.gj_json("ruleset", "--attestor", "verifier=Provenance",
              "--attestor-key", f"verifier=@{attkey}",
              "--verifier", "verifier",
              "--verifier-key", f"verifier=@{vkey}",
              "--token", r.token)
    att = r.gj_json("attest", eid[:12], "--attestor", "verifier",
                    "--guarantee", "Provenance",
                    "--content", "env-profile verifier",
                    "--key-file", attkey)
    r.gj_json("attest-verify", "--attestation", att["attestation"][:12],
              "--result", "success", "--evidence", eid[:12],
              "--verifier", "verifier", "--key-file", vkey)
    assert r.gj_json("evidence", eid[:12])["state"] == "Attested"
    w2 = r.gj_json("why", r.change)
    obs2 = {o["template"]: o for o in
            (w2.get("verification") or {}).get("obligations", [])}
    assert obs2["smoke-ro"]["state"] == "Satisfied", obs2["smoke-ro"]
    assert obs2["smoke"]["state"] == "Satisfied", obs2["smoke"]

    # T3b: the acquisition-availability gate applies to BOTH proof
    # paths. Freeze a cut at the satisfied state, record the capsule's
    # artifact as lost — the live cut must drop Satisfied while the
    # frozen cut still reports it.
    dcut = r.gj_json("decide", "--reason", "cut marker",
                     "--claim", "cCut", "--conclusion", "Accept")
    cut = _judgment_payload(r, dcut["judgment"])["evaluation_cut"]
    cut_path = os.path.join(tempfile.gettempdir(),
                            f"gj-env-cut-{os.getpid()}.json")
    with open(cut_path, "w") as f:
        json.dump(cut, f)
    r.gj_json("evidence-event", eid[:12],
              "--kind", "ResourceUnavailable",
              "--resource", "artifact", "--reason", "store lost")
    assert r.gj_json("evidence", eid[:12])["state"] == "Unavailable"
    w3 = r.gj_json("why", r.change)
    obs3 = {o["template"]: o for o in
            (w3.get("verification") or {}).get("obligations", [])}
    assert obs3["smoke-ro"]["state"] != "Satisfied", obs3["smoke-ro"]
    assert obs3["smoke"]["state"] != "Satisfied", obs3["smoke"]
    wc = r.gj_json("why", r.change, "--cut", cut_path)
    obsc = {o["template"]: o for o in
            (wc.get("verification") or {}).get("obligations", [])}
    assert obsc["smoke-ro"]["state"] == "Satisfied", obsc["smoke-ro"]
    assert obsc["smoke"]["state"] == "Satisfied", obsc["smoke"]

    # exec-argv-v1 boundary: launchers whose transitive deps cannot be
    # pinned are NOT admissible executables. A committed wrapper
    # script (./check.sh), the same script through an interpreter
    # (/bin/sh check.sh — the profile would pin only the shell), and a
    # wrapper found through PATH (pathwrap) must all downgrade to
    # RecordedOnly — the runner cannot certify a run whose real
    # dependencies are unbound.
    r.write("check.sh", "#!/bin/sh\necho wrapped\n")
    os.chmod(os.path.join(r.tmp, "check.sh"), 0o755)
    pathwrap = os.path.join(fakebin, "pathwrap")
    with open(pathwrap, "w") as f:
        f.write("#!/bin/sh\necho wrap\n")
    os.chmod(pathwrap, 0o755)
    for i, bad_cmd in enumerate(
            ("./check.sh", "/bin/sh check.sh", "pathwrap")):
        p = subprocess.run(
            r.gj_argv() + ["decide", "--reason", f"wrapper {i}",
                           "--claim", f"cWrap{i}", "--conclusion",
                           "Accept", "--evidence-cmd", bad_cmd,
                           "--replayable"],
            cwd=r.tmp, env=penv, capture_output=True, text=True)
        assert p.returncode == 0, \
            f"{impl}: {bad_cmd} decide failed: {p.stderr}{p.stdout}"
        ebad = json.loads(p.stdout)["evidence"]
        capbad = _payload_of(r, ebad[:12], "EvidenceCapsule")[1]
        assert capbad.get("replay_spec") is None, \
            (bad_cmd, capbad.get("replay_spec"))
        assert r.gj_json("evidence", ebad[:12])["state"] \
            == "RecordedOnly", bad_cmd
    bad = subprocess.run(
        r.gj_argv() + ["evidence-replay", ebad[:12],
                       "--requirement", req[:12], "--template", "smoke"],
        cwd=r.tmp, env=penv, capture_output=True, text=True)
    assert bad.returncode != 0, f"{impl}: wrapper replayed"

    # A compiled launcher with an ORDINARY name can still invoke a
    # second checker through PATH: the launcher's own bytes (and
    # therefore its pinned identity) stay identical while the child's
    # output changes. The allowlist — not a denylist — is the proof
    # boundary: executables outside the trusted set stay RecordedOnly
    # even when native, so no replay proof can be produced.
    launcher = os.path.join(fakebin, "mylauncher")
    child = os.path.join(fakebin, "childcheck")
    lsrc = os.path.join(fakebin, "mylauncher.c")
    with open(lsrc, "w") as f:
        f.write('#include <unistd.h>\n'
                'int main(void){execlp("childcheck","childcheck",'
                '(char*)0);return 127;}\n')
    subprocess.run(["cc", "-O2", "-o", launcher, lsrc], check=True)
    with open(child, "w") as f:
        f.write("#!/bin/sh\necho child-v1\n")
    os.chmod(child, 0o755)
    p = subprocess.run(
        r.gj_argv() + ["decide", "--reason", "launcher",
                       "--claim", "cLaunch", "--conclusion", "Accept",
                       "--evidence-cmd", "mylauncher", "--replayable"],
        cwd=r.tmp, env=penv, capture_output=True, text=True)
    assert p.returncode == 0, \
        f"{impl}: launcher decide failed: {p.stderr}{p.stdout}"
    elaunch = json.loads(p.stdout)["evidence"]
    capl = _payload_of(r, elaunch[:12], "EvidenceCapsule")[1]
    assert capl.get("replay_spec") is None, capl.get("replay_spec")
    # the child checker changes while the launcher stays byte-identical
    with open(child, "w") as f:
        f.write("#!/bin/sh\necho child-v2-CHANGED\n")
    os.chmod(child, 0o755)
    assert r.gj_json("evidence", elaunch[:12])["state"] \
        == "RecordedOnly"
    lrep = subprocess.run(
        r.gj_argv() + ["evidence-replay", elaunch[:12],
                       "--requirement", req[:12],
                       "--template", "smoke"],
        cwd=r.tmp, env=penv, capture_output=True, text=True)
    assert lrep.returncode != 0, f"{impl}: launcher replayed"

    yield r, "env-profile", {"hist_contains": ["VerificationRecord"]}


def scenario_legacy_replay_contract(impl="py"):
    """A capsule+VerificationRecord pair written under the LEGACY
    local-shell contract (no ReplaySpec.contract) must stay
    RecordedOnly under the current derivation — `gj evidence` and
    `why` share the contract gate, and evidence-replay refuses before
    executing. The records remain readable; they are not deleted."""
    sys.path.insert(0, ROOT)
    from gj import records
    from gj.store import Ledger
    r = Repo(impl)
    r.gj_json("decide", "--reason", "legacy", "--claim", "cL",
              "--conclusion", "Accept")
    ledger = Ledger.find(r.tmp)
    head = ledger.head()
    objs = ledger.visible_objects(head)
    anchor_oid = next(oid for oid, (rt, _)
                      in objs.items() if rt == "ChangeAnchor")
    commit = objs[objs[anchor_oid][1]["snapshot"]][1]["commit"]
    h = ledger.put_artifact(b"legacy-out")
    ch = ledger.put_artifact(b"cat x")
    # pre-contract spec: runner local-shell, pinned-looking env, NO
    # contract field — exactly what an old gj would have written
    spec = {"runner": "local-shell",
            "environment": "local:" + "e" * 64,
            "criterion": ch, "closure": [h, ch]}
    cap = records.mk(
        "EvidenceCapsule",
        target=records.subject("change_anchor", anchor=anchor_oid),
        claim=records.claim("Observation", "legacy"),
        scope=records.scope_declared_empty(), premises="m" * 64,
        acquired_by="a", method="command", captured_at=1,
        artifact=h, support_strength="Direct", replay_spec=spec)
    eid = records.oid("EvidenceCapsule", cap)
    vr = records.mk(
        "VerificationRecord", commit=commit, runner="local-shell",
        environment="local:" + "e" * 64, criterion=ch, result="pass",
        obligation={"requirement_version": "rq",
                    "template_key": "smoke", "target": "x",
                    "scope": {"state": "Declared", "conditions": []}},
        replay_binding="commit-materialized")
    vrid = records.oid("VerificationRecord", vr)
    ev = records.mk(
        "EvidenceEvent", evidence=eid, kind="VerificationRecorded",
        recorder="a", observed_at=1, verification=vrid)
    evid = records.oid("EvidenceEvent", ev)
    ledger.publish([("cap", "EvidenceCapsule", cap),
                    ("vr", "VerificationRecord", vr),
                    ("ev", "EvidenceEvent", ev)])
    # fully bound EXCEPT the contract version -> RecordedOnly, not
    # Replayable, in both implementations' derivations
    assert r.gj_json("evidence", eid[:12])["state"] == "RecordedOnly"
    # evidence-replay refuses the legacy contract before executing
    tpls = [{"key": "smoke", "criterion": ch,
             "expected_result": "passes", "expected_outcome": "Success",
             "accepted_evidence": "Replayable"}]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-legacy-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json("requirement", "--expected-behavior", "legacy",
                    "--scope-json",
                    '{"state":"Declared","conditions":[]}',
                    "--templates-json", tp)["requirement"]
    bad = subprocess.run(
        r.gj_argv() + ["evidence-replay", eid[:12],
                       "--requirement", req[:12], "--template", "smoke"],
        cwd=r.tmp, capture_output=True, text=True)
    assert bad.returncode != 0, \
        f"{impl}: legacy contract replayed: {bad.stdout}{bad.stderr}"
    yield r, "legacy-contract", {"hist_contains": ["VerificationRecord"]}


def _payload_of(r, oid_prefix, rt):
    """Ground-truth payload of record type `rt` from the ledger (Python
    reader), matched by ObjectId prefix."""
    sys.path.insert(0, ROOT)
    from gj.store import Ledger
    ledger = Ledger.find(r.tmp)
    objs = ledger.visible_objects(ledger.head())
    for oid, (t, p) in objs.items():
        if t == rt and oid.startswith(oid_prefix):
            return oid, p
    raise AssertionError(f"{rt} {oid_prefix} not found")


def _judgment_payload(r, jid_prefix):
    return _payload_of(r, jid_prefix, "Judgment")[1]


def _publish_raw(r, *items):
    """Publish crafted records straight into the ledger, bypassing CLI
    validation — for fixtures covering record shapes no command emits
    (empty/part-scoped rewrite mappings, LinkRetraction). items are
    (label, record_type, payload-dict)."""
    sys.path.insert(0, ROOT)
    from gj.store import Ledger
    ledger = Ledger.find(r.tmp)
    ledger.publish(list(items))


def _all_objects(r):
    sys.path.insert(0, ROOT)
    from gj.store import Ledger
    ledger = Ledger.find(r.tmp)
    return ledger.visible_objects(ledger.head())


def scenario_decide_from_single(impl="py"):
    """P0-1 single-agent: one structured DecideRequest -> candidate ->
    confirm from a separate session -> why exposes the reason. Resend
    returns the same judgment+revision; a different input reusing the
    same event_id is rejected before any write. Omitted scope/premises
    must persist as Unknown (distinct from explicit empty)."""
    if impl != "rs":
        return
    r = Repo(impl)
    req = {"source": "agent-a", "event_id": "evt-single-1",
           "target": "current", "conclusion": "Accept",
           "reason": "single-agent decision recorded via --from"}
    r.write("req.json", json.dumps(req))
    first = r.gj_json("decide", "--from", "req.json")
    head1 = r.ledger_py()[0]

    # idempotent resend: same judgment id AND same published revision
    again = r.gj_json("decide", "--from", "req.json")
    assert again["judgment"] == first["judgment"], \
        f"{impl}: resend produced a different judgment"
    assert again["revision"] == first["revision"], \
        f"{impl}: resend produced a different revision"
    assert again.get("replayed") is True, f"{impl}: resend not flagged"
    assert r.ledger_py()[0] == head1, f"{impl}: HEAD advanced on resend"

    # same event_id, different input -> rejected, HEAD unchanged
    bad = dict(req, reason="tampered")
    r.write("req_bad.json", json.dumps(bad))
    p = r.run([RUST_BIN, "decide", "--from", "req_bad.json"], check=False)
    assert p.returncode != 0, f"{impl}: conflicting resend accepted"
    assert r.ledger_py()[0] == head1, f"{impl}: HEAD advanced on conflict"

    # omitted scope/premises -> Unknown manifests, not empty Declared
    payload = _judgment_payload(r, first["judgment"])
    assert payload["scope"]["state"] == "Unknown", \
        f"{impl}: omitted scope = {payload['scope']}"
    assert payload["premises"] is not None, \
        f"{impl}: omitted premises should publish an Unknown manifest"

    # "another session" confirms the candidate
    r.gj_json("confirm", first["judgment"][:12])
    yield r, "from-single", \
        {"state": "Unknown",
         "judgment_reasons": ["single-agent decision recorded via --from"]}


def scenario_decide_from_integrate(impl="py"):
    """P0-1 parallel: two agents' proposals integrated in ONE DecideRequest
    with per-proposal outcomes+reasons. Explicit empty scope stays
    Declared — distinct from the omitted->Unknown case above."""
    if impl != "rs":
        return
    r = Repo(impl)
    att = r.gj_json("attempt", "--purpose", "integration attempt",
                    "--result", "change=current",
                    "--event-id", "att-int", "--source", "integ")
    req = {"source": "integrator", "event_id": "evt-int-1",
           "target": "current", "conclusion": "Integrate",
           "reason": "compare agent-A vs agent-B proposals",
           "attempt": att["attempt"],
           "compared": [
               {"label": "A", "summary": "use serde for parsing",
                "proposer": "agent-a", "outcome": "Adopted",
                "reason": "serde is already a dependency"},
               {"label": "B", "summary": "hand-rolled parser",
                "proposer": "agent-b", "outcome": "Deferred",
                "reason": "higher maintenance cost", "milestone": "m2"}],
           "scope": {"state": "Declared", "conditions": []}}
    r.write("req_int.json", json.dumps(req))
    out = r.gj_json("decide", "--from", "req_int.json")
    assert set(out["proposals"]) == {"A", "B"}, \
        f"{impl}: proposals {out['proposals']}"
    payload = _judgment_payload(r, out["judgment"])
    assert payload["scope"]["state"] == "Declared", \
        f"{impl}: explicit empty scope = {payload['scope']}"
    r.gj_json("confirm", out["judgment"][:12])
    # why must expose per-proposal outcomes + reasons (adopt/defer readable)
    w = r.why_py()
    disps = [d for j in w["decision"]["judgments"]
             for d in j.get("dispositions", [])]
    by_label = {d["label"]: d for d in disps}
    assert by_label.get("A", {}).get("outcome") == "Adopted", disps
    assert by_label.get("B", {}).get("outcome") == "Deferred", disps
    assert "serde is already a dependency" in \
        (by_label.get("A", {}).get("reason") or ""), disps
    assert "higher maintenance cost" in \
        (by_label.get("B", {}).get("reason") or ""), disps
    # VS-4: dispositions trace back to the recording Attempt
    assert by_label["A"]["attempt"] == att["attempt"], disps
    assert by_label["B"]["attempt"] == att["attempt"], disps
    yield r, "from-integrate", \
        {"state": "Unknown",
         "judgment_reasons": ["compare agent-A vs agent-B"]}


def scenario_parallel_integration(impl="py"):
    """MVP-1/MVP-4 acceptance: A and B start from the SAME CutRef on
    separate jj changes. Each worker OPENS its Attempt first so
    `decide --proposal --attempt` binds Proposal.attempt explicitly at
    publish time (N2-R23 — publish order alone cannot identify the
    origin), then the outcome Attempts are ingested in PARALLEL
    (independent appends — the ledger picks each publish parent, no
    caller parent re-fetch or resubmit). The INTEGRATION attempt is
    published BEFORE the worker outcomes arrive (reversed ingestion
    order) and still must not steal provenance. ONE `decide --from`
    dispositions the ORIGINAL ProposalIds under labels that differ
    from the proposals' own content labels; a cache-less resend must
    replay the identical label->ProposalId map via the IngestReceipt.
    C's proposal is referenced by TWO attempts with no explicit
    binding, so `why` must report its origin as unknown. Fixed cuts
    sealed before/after the integration publish are checked through
    BOTH CLIs."""
    if impl != "rs":
        return
    import threading
    r = Repo(impl)

    def change_id():
        return r.run(["jj", "log", "-r", "@", "--no-graph",
                      "-T", "change_id"], check=True).stdout.strip()

    # common base + shared starting cut, sealed before any work
    r.write("base.txt", "v1")
    r.snapshot()
    j0 = r.gj_json("decide", "--reason", "baseline scout",
                   "--claim", "c-base", "--conclusion", "Defer")
    cut0 = _judgment_payload(r, j0["judgment"])["evaluation_cut"]
    r.write("cut0.json", json.dumps(cut0))
    base_change = r.change

    def open_attempt(tag):
        """Record the worker's Attempt BEFORE its decide so the
        Proposal can bind it explicitly via --attempt (N2-R23)."""
        return r.gj_json(
            "attempt", "--purpose", f"worker {tag} outcome",
            "--start-cut", "cut0.json",
            "--result", "change=current",
            "--event-id", f"attw{tag}-open", "--source", f"worker-{tag}")["attempt"]

    # --- worker A on its own change ---
    r.run(["jj", "new", "-m", "work A"], check=True)
    change_a = change_id()
    r.write("a.txt", "impl A: serde parser")
    r.snapshot()
    att_a = open_attempt("A")
    da = r.gj_json(
        "decide", "--reason", "A proposes serde parsing",
        "--claim", "c-A", "--conclusion", "Accept",
        "--proposal", "A=use serde for parsing",
        "--author", "A=agent-a", "--outcome", "A=Accept",
        "--evidence-cmd", "grep -q 'serde parser' a.txt",
        "--attempt", att_a)
    pa, anchor_a, ea = da["proposals"]["A"], da["anchor"], da["evidence"]

    # --- worker B on a sibling change from the same base ---
    r.run(["jj", "new", base_change, "-m", "work B"], check=True)
    change_b = change_id()
    r.write("b.txt", "impl B: hand-rolled parser")
    r.snapshot()
    att_b = open_attempt("B")
    db = r.gj_json(
        "decide", "--reason", "B proposes hand-rolled parser",
        "--claim", "c-B", "--conclusion", "Accept",
        "--proposal", "B=hand-rolled parser",
        "--author", "B=agent-b", "--outcome", "B=Accept",
        "--evidence-cmd", "grep -q 'hand-rolled parser' b.txt",
        "--attempt", att_b)
    pb, anchor_b, eb = db["proposals"]["B"], db["anchor"], db["evidence"]

    # --- worker C: proposal WITHOUT an explicit attempt binding ---
    r.run(["jj", "new", base_change, "-m", "work C"], check=True)
    change_c = change_id()
    r.write("c.txt", "impl C: third option")
    r.snapshot()
    dc = r.gj_json(
        "decide", "--reason", "C proposes third option",
        "--claim", "c-C", "--conclusion", "Accept",
        "--proposal", "C=third option",
        "--author", "C=agent-c", "--outcome", "C=Accept",
        "--evidence-cmd", "grep -q 'third option' c.txt")
    pc = dc["proposals"]["C"]
    _, pc_prop = _payload_of(r, pc, "Proposal")

    # settle jj sync so the parallel attempts only publish their own tx
    r.gj("observe")

    # --- merge change M with parents A and B, then integrate ---
    r.run(["jj", "new", change_a, change_b, "-m", "integrate A+B"],
          check=True)
    change_m = change_id()
    r.write("merged.txt", "serde parser; hand-rolled deferred")
    r.snapshot()
    r.gj("observe")

    # integration attempt: published BEFORE the worker outcome
    # attempts arrive — reversed ingestion order must not steal
    # provenance (N2-R23). Its default start_cut is the cut sealed
    # just before the integration decide — the fixed cut we query.
    att_i = r.gj_json("attempt", "--purpose", "integrate A and B",
                      "--result", f"proposal={pa}",
                      "--result", f"proposal={pb}",
                      "--result", f"proposal={pc}",
                      "--event-id", "att-int-par", "--source", "integ")
    _, att_i_payload = _payload_of(r, att_i["attempt"], "Attempt")
    pre_cut = att_i_payload["start_cut"]
    r.write("pre_integration_cut.json", json.dumps(pre_cut))

    # a SECOND attempt also references C's unbound proposal -> two
    # distinct candidates -> `why` must report the origin as unknown
    att_j = r.gj_json("attempt", "--purpose", "review C",
                      "--start-cut", "cut0.json",
                      "--result", f"proposal={pc}",
                      "--event-id", "att-j", "--source", "review")

    # --- parallel independent ingestion of the worker OUTCOMES:
    # both publish without the caller re-fetching a parent or
    # resubmitting; the Attempt ids match the decide-time bindings ---
    outs = {}

    def ingest(tag, pid, anchor, ev):
        outs[tag] = r.gj_json(
            "attempt", "--purpose", f"worker {tag} outcome",
            "--start-cut", "cut0.json",
            "--result", f"proposal={pid}",
            "--result", f"change={anchor}",
            "--result", f"evidence={ev}",
            "--event-id", f"att-w{tag}", "--source", f"worker-{tag}")

    threads = [
        threading.Thread(target=ingest, args=("A", pa, anchor_a, ea)),
        threading.Thread(target=ingest, args=("B", pb, anchor_b, eb)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outs["A"]["attempt"] == att_a         and outs["B"]["attempt"] == att_b, outs

    # integration labels deliberately DIFFER from the proposals' own
    # content labels ([A]/[B]/[C]) so the receipt replay must restore
    # the input labels, not the content ones (N2-R23)
    req = {"source": "integrator", "event_id": "evt-par-1",
           "target": "current", "conclusion": "Integrate",
           "reason": "merge agent-A and agent-B proposals",
           "attempt": att_i["attempt"],
           "compared": [
               {"label": "compat", "proposal": pa[:12],
                "outcome": "Adopted",
                "reason": "compat test evidence supports serde"},
               {"label": "next", "proposal": pb[:12],
                "outcome": "Deferred",
                "reason": "defer hand-rolled parser to next major",
                "milestone": "next-major"},
               {"label": "third", "proposal": pc[:12],
                "outcome": "Hold",
                "reason": "origin ambiguous across two attempts"}],
           "scope": {"state": "Declared", "conditions": []}}
    r.write("req_par.json", json.dumps(req))
    out = r.gj_json("decide", "--from", "req_par.json")
    # the ORIGINAL proposal ids are dispositioned — nothing re-minted
    assert out["proposals"] == {"compat": pa, "next": pb,
                                "third": pc}, out["proposals"]

    # cache-less resend: drop the local idem cache so the response can
    # only come from the published IngestReceipt; the replayed
    # proposals map must equal the FIRST response (N2-R23)
    idem_dir = os.path.join(r.tmp, ".gj", "idem")
    for f in os.listdir(idem_dir):
        os.remove(os.path.join(idem_dir, f))
    replay = r.gj_json("decide", "--from", "req_par.json")
    assert replay.get("replayed") is True, replay
    assert replay.get("via") == "ledger-receipt", replay
    assert replay["proposals"] == out["proposals"], replay["proposals"]

    # JD-2: two compared entries resolving to the SAME ProposalId
    # (full id + unique prefix, different labels) are rejected before
    # publish — rs via --from, py via --compared-json (N2-R23)
    req_dup = dict(req, event_id="evt-par-dup",
                   compared=[
                       {"label": "dup1", "proposal": pa, "outcome": "Adopted",
                        "reason": "first ref"},
                       {"label": "dup2", "proposal": pa[:12],
                        "outcome": "Deferred", "reason": "same proposal"}])
    r.write("req_dup.json", json.dumps(req_dup))
    p = r.run([RUST_BIN, "decide", "--from", "req_dup.json"], check=False)
    assert p.returncode != 0 \
        and "duplicate proposal" in p.stderr, \
        (p.returncode, p.stderr, p.stdout)
    r.write("dup_compared.json", json.dumps({"compared": [
        {"label": "dup1", "proposal": pa, "outcome": "Adopted",
         "reason": "first ref"},
        {"label": "dup2", "proposal": pa[:12], "outcome": "Deferred",
         "reason": "same proposal"}]}))
    p = r.run(GJ + ["decide", "--reason", "dup proposal refs",
                    "--compared-json", "dup_compared.json"], check=False)
    assert p.returncode != 0 \
        and "duplicate proposal" in p.stderr, \
        (p.returncode, p.stderr, p.stdout)

    conf = r.gj_json("confirm", out["judgment"][:12])
    jid = conf["judgment"]

    # --- why as the completion check: trace each proposal back ---
    w = r.gj_json("why", change_m)
    ij = [j for j in w["decision"]["judgments"] if j["judgment"] == jid]
    assert len(ij) == 1, w["decision"]["judgments"]
    ij = ij[0]
    assert ij["confirmed"] is True, ij
    assert ij["confirmed_by"] == conf["confirmed_by"], ij
    # the confirmed judgment's evaluation_cut is sealed at confirm
    # time: its ledger_revision must be the confirm transaction's
    # parent — the revision `decide --from` itself published (N2-R23)
    assert ij["evaluation_cut"]["ledger_revision"] == out["revision"], \
        (ij["evaluation_cut"], out["revision"])
    disps = {d["label"]: d for d in ij["dispositions"]}
    assert set(disps) == {"A", "B", "C"}, disps
    for label, pid, att, who in (("A", pa, att_a, "agent-a"),
                                 ("B", pb, att_b, "agent-b")):
        d = disps[label]
        assert d["proposal"] == pid, d
        assert d["attempt"] == att, d
        assert d["proposer"] == who, d
        for k in ("ledger_revision", "operation", "context", "ruleset"):
            assert d["start_cut"][k] == cut0[k], \
                (label, k, d["start_cut"], cut0)
    assert disps["A"]["outcome"] == "Adopted"
    assert "serde" in (disps["A"]["reason"] or "")
    assert ea in disps["A"]["evidence"], disps["A"]
    assert disps["B"]["outcome"] == "Deferred"
    assert disps["B"]["milestone"] == "next-major"
    assert eb in disps["B"]["evidence"], disps["B"]
    # C: two distinct attempts reference the unbound proposal — the
    # origin is unknown, NOT the earliest-published or the integrator's
    d3 = disps["C"]
    assert d3["proposal"] == pc, d3
    assert d3["attempt"] is None, d3
    assert d3["proposer"] == "agent-c", d3
    assert d3["start_cut"] == pc_prop["start_cut"], d3
    assert d3["evidence"] == [], d3

    # fixed-cut checks through BOTH CLIs: the cut sealed before the
    # integration publish must NOT contain the judgment; the cut sealed
    # after it must contain the confirmed judgment WITH provenance
    jpost = r.gj_json("decide", "--reason", "post-integration note",
                      "--claim", "c-post", "--conclusion", "Defer")
    post_cut = _judgment_payload(r, jpost["judgment"])["evaluation_cut"]
    r.write("post_integration_cut.json", json.dumps(post_cut))
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", change_m, "--cut",
                          "pre_integration_cut.json"], check=True)
        wc = json.loads(p.stdout)
        assert all(j["judgment"] != jid
                   for j in wc["decision"]["judgments"]), \
            (argv, "integration judgment leaked into pre-integration cut")
        p = r.run(argv + ["why", change_m, "--cut",
                          "post_integration_cut.json"], check=True)
        wp = json.loads(p.stdout)
        ip = [j for j in wp["decision"]["judgments"]
              if j["judgment"] == jid]
        assert len(ip) == 1, (argv, ip)
        assert ip[0]["confirmed"] is True, (argv, ip[0])
        dp = {d["label"]: d for d in ip[0]["dispositions"]}
        assert dp["A"]["attempt"] == att_a, (argv, dp)
        assert dp["B"]["attempt"] == att_b, (argv, dp)
        assert dp["C"]["attempt"] is None, (argv, dp)

    # ID-5 (N2-R24/R25): --attempt is caller input — each CLI gets its
    # OWN event id so both write paths publish independently; the same
    # input must replay, a different attempt must be rejected, and
    # replays/rejections must not move HEAD.
    for tag, argv, att_ref in (("py", GJ, att_a),
                               ("rs", [RUST_BIN], att_a[:12])):
        base = argv + ["decide", "--reason", "attempt idem probe",
                       "--claim", "c-idem", "--conclusion", "Defer",
                       "--proposal", "I=idem probe", "--outcome", "I=Defer",
                       "--event-id", f"ev-att-idem-{tag}"]
        p1 = r.run(base + ["--attempt", att_ref], check=True)
        out1 = json.loads(p1.stdout)
        # the first publish stores the FULL AttemptId even when the
        # caller passed a unique prefix (N2-R24)
        _, ipp = _payload_of(r, out1["proposals"]["I"], "Proposal")
        assert ipp["attempt"] == att_a, ipp
        head1 = r.ledger_py()[0]
        p2 = r.run(base + ["--attempt", att_ref], check=True)
        j2 = json.loads(p2.stdout)
        assert j2.get("replayed") is True \
            and j2["judgment"] == out1["judgment"], j2
        assert r.ledger_py()[0] == head1, "replay moved HEAD"
        p3 = r.run(base + ["--attempt", att_b], check=False)
        assert p3.returncode != 0 \
            and "different input" in p3.stderr, \
            (argv, p3.returncode, p3.stderr, p3.stdout)
        assert r.ledger_py()[0] == head1, "conflict moved HEAD"
        # unknown id, wrong record type and explicit empty string must
        # not bind as provenance (N2-R24/R25)
        for bad in ("0" * 64, jid, ""):
            p4 = r.run(argv + ["decide", "--reason", "bad attempt",
                               "--claim", "c-bad", "--conclusion", "Defer",
                               "--proposal", "J=bad attempt",
                               "--outcome", "J=Hold",
                               "--attempt", bad], check=False)
            assert p4.returncode != 0, (argv, bad, p4.stdout)
        assert r.ledger_py()[0] == head1, "rejection moved HEAD"
    # rs --from applies the same AttemptId validation, including
    # explicit empty/non-string values (N2-R25)
    for bad_att in ("0" * 64, "", 123):
        req_bad_att = {"source": "t",
                       "event_id": f"evt-bad-att-{bad_att!r}"[:40],
                       "target": "current", "conclusion": "Defer",
                       "reason": "bad attempt ref", "attempt": bad_att,
                       "compared": [{"label": "Z", "summary": "probe",
                                     "outcome": "Hold"}]}
        r.write("req_bad_att.json", json.dumps(req_bad_att))
        p = r.run([RUST_BIN, "decide", "--from", "req_bad_att.json"],
                  check=False)
        assert p.returncode != 0, (bad_att, p.returncode, p.stdout,
                                   p.stderr)

    # parity checkpoint must query the MERGED change, not the stale
    # base change id captured at Repo init (N2-R23)
    r.change = change_m
    yield r, "parallel-integrated", {"state": "Unknown"}


def scenario_mvp2_obligation_lifecycle(impl="py"):
    """MVP-2 acceptance: ONE jj change carries local-only scope ->
    external publish -> auth implementation. A deferral judgment is
    confirmed while local; the scope-gated auth obligation stays
    invisible, turns Required on external publish (premise Drifted),
    reports applicability Unknown when the scope file is unobservable,
    and reaches Satisfied on the SAME ObligationKey after
    evidence-replay. Fixed cuts reproduce each stage through BOTH CLIs
    (VO-1/VO-2)."""
    sys.path.insert(0, ROOT)
    import hashlib
    from gj import canon
    r = Repo(impl)

    LOCAL = 'visibility = "local"\n'
    EXTERNAL = 'visibility = "external"\n'
    AUTH_CMD = "grep -q auth=enabled auth.txt"
    ext_sha = hashlib.sha256(EXTERNAL.encode()).hexdigest()

    def scope_json():
        return json.dumps({"state": "Declared", "conditions": [
            {"key": "scope.conf",
             "equals": {"kind": "Text", "text_value": ext_sha}}]})

    def seal_cut(name):
        j = r.gj_json("decide", "--reason", f"seal {name}",
                      "--claim", f"c-{name}", "--conclusion", "Defer")[
            "judgment"]
        cut = _judgment_payload(r, j)["evaluation_cut"]
        r.write(f"{name}.json", json.dumps(cut))
        return cut

    def auth_obls(w):
        return [o for o in w["verification"]["obligations"]
                if o["template"] == "auth-check"]

    def dj_judgment(w):
        return [j for j in w["decision"]["judgments"]
                if j["judgment"] == dj]

    # --- stage 1: local-only scope; auth explicitly deferred ---
    r.write("scope.conf", LOCAL)
    r.snapshot()
    r.premise("scope.conf")
    dj = r.decide_confirm(
        "defer auth: external publish not planned",
        "claim-auth-defer", "Defer")
    # auth requirement + verification template gated on the EXTERNAL
    # scope value — registered now, must stay invisible while local
    tpls = [{"key": "auth-check",
             "criterion": canon.artifact_hash(AUTH_CMD.encode()),
             "expected_result": "auth check passes",
             "expected_outcome": "Success",
             "accepted_evidence": "Replayable",
             "runner": "local-exec"}]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-mvp2-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json(
        "requirement", "--expected-behavior",
        "external publish requires authentication",
        "--scope-json", scope_json(), "--templates-json", tp
    )["requirement"]
    seal_cut("cut1")

    # fixed cut 1, BOTH CLIs: deferral confirmed+Fresh, NO auth duty
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", r.change, "--cut", "cut1.json"],
                  check=True)
        w = json.loads(p.stdout)
        jj = dj_judgment(w)
        assert len(jj) == 1 and jj[0]["confirmed"] is True, (argv, jj)
        assert "auth" in (jj[0]["reason"] or "").lower(), jj[0]
        assert jj[0]["premise_status"] == "Fresh", jj[0]
        assert auth_obls(w) == [], (argv, auth_obls(w))

    # --- stage 2: external publish on the SAME change ---
    r.write("scope.conf", EXTERNAL)
    r.snapshot()
    r.gj("observe")
    seal_cut("cut2")
    w2 = r.why_py()
    jj2 = dj_judgment(w2)
    assert len(jj2) == 1 and jj2[0]["confirmed"] is True, jj2
    assert jj2[0]["premise_status"] == "Drifted", jj2[0]
    obls = auth_obls(w2)
    assert len(obls) == 1 and obls[0]["state"] == "Required", obls
    assert w2["verification"]["state"] == "Pending", w2["verification"]
    okey = obls[0]["key"]

    # observation lost: scope file missing -> applicability Unknown
    r.remove("scope.conf")
    r.snapshot()
    r.gj("observe")
    w3 = r.why_py()
    o3 = auth_obls(w3)
    assert len(o3) == 1 and o3[0]["state"] == "Unknown", o3
    assert "applicability-unknown" in o3[0]["missing"], o3[0]
    # the missing observation is identified: status reports scope.conf
    # unobservable and the deferral judgment among affected judgments
    st = r.gj_json("status")
    p3 = [p for p in st["premises"] if p["key"] == "scope.conf"
          and p["status"] == "Unknown"]
    assert p3 and any(dj in p["affected_judgments"] for p in p3), st
    assert o3[0]["key"] == okey, (o3[0]["key"], okey)
    jj3 = dj_judgment(w3)
    assert jj3 and jj3[0]["premise_status"] == "Unknown", jj3

    # --- stage 3: auth implemented + verified on the same change ---
    r.write("scope.conf", EXTERNAL)
    r.write("auth.txt", "auth=enabled\n")
    r.snapshot()
    # re-baseline the scope premise at the EXTERNAL content: the
    # deferral judgment stays bound to the OLD manifest (still
    # Drifted), while new evidence is captured under Fresh premises —
    # otherwise VO-2/R3 premises-drifted would block satisfaction
    r.premise("scope.conf")
    d3 = r.gj_json("decide", "--reason", "auth gate implemented",
                   "--claim", "c-auth", "--conclusion", "Accept",
                   "--evidence-cmd", AUTH_CMD, "--replayable")
    eid = d3["evidence"]
    # auth commit + evidence capsule alone do NOT satisfy: before
    # evidence-replay the same obligation key is still Required
    w3b = r.why_py()
    o3b = auth_obls(w3b)
    assert len(o3b) == 1 and o3b[0]["state"] == "Required", o3b
    assert o3b[0]["key"] == okey, (o3b[0]["key"], okey)
    rep = r.gj_json("evidence-replay", eid[:12],
                    "--requirement", req[:12], "--template",
                    "auth-check")
    assert rep["result"] == "pass", rep
    w4 = r.why_py()
    o4 = auth_obls(w4)
    assert len(o4) == 1 and o4[0]["state"] == "Satisfied", o4
    assert w4["verification"]["state"] == "Verified", w4["verification"]
    # SAME obligation key across Required -> Unknown -> Satisfied
    assert o4[0]["key"] == okey, (o4[0]["key"], okey)
    assert o4[0]["evidence"] == [eid], o4[0]
    jj4 = dj_judgment(w4)
    assert len(jj4) == 1 and jj4[0]["confirmed"] is True, jj4
    assert jj4[0]["premise_status"] == "Drifted", jj4[0]
    assert "auth" in (jj4[0]["reason"] or "").lower(), jj4[0]

    # fixed cut sealed right after external publish reproduces the
    # then-Required obligation — through BOTH CLIs (VO-1/VO-2)
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", r.change, "--cut", "cut2.json"],
                  check=True)
        wc = json.loads(p.stdout)
        oc = auth_obls(wc)
        assert len(oc) == 1 and oc[0]["state"] == "Required", \
            (argv, oc)
        assert oc[0]["key"] == okey, (argv, oc[0]["key"], okey)
        jc = dj_judgment(wc)
        assert len(jc) == 1 and jc[0]["confirmed"] is True, (argv, jc)
        assert jc[0]["premise_status"] == "Drifted", (argv, jc[0])
        assert "auth" in (jc[0]["reason"] or "").lower(), jc[0]

    yield r, "mvp2-obligation", \
        {"hist_contains": ["Requirement", "Template", "ObligationKey",
                           "VerificationRecord"]}


def scenario_why_cut(impl="py"):
    """P0-2 fixed CutRef query: a cut is captured, a judgment is confirmed,
    code drifts and the evidence artifact is lost — `why --cut` must keep
    returning the SAME derived result (premises/evidence replayed from the
    captured ContextSnapshot), while live `why` reflects the drift and
    live_availability reports the loss. HEAD must not move."""
    r = Repo(impl)
    r.write("prem_cut.txt", "v1")
    r.snapshot()
    r.premise("prem_cut.txt")
    j1 = r.decide_confirm(
        "use approach A for the parser", "claim-A", "Accept",
        extra=("--evidence-cmd", "echo ev-A", "--replayable"))
    # second (unconfirmed) decide seals a cut whose closed set already
    # contains the confirmed judgment + premise manifest
    j2 = r.gj_json("decide", "--reason", "note follow-up work",
                   "--claim", "claim-note", "--conclusion", "Defer")["judgment"]
    cut = _judgment_payload(r, j2)["evaluation_cut"]
    r.write("cut.json", json.dumps(cut))

    def cut_why():
        """Both CLIs' --cut on the same repo; returns (py, rs)."""
        p1 = r.run(GJ + ["why", r.change, "--cut", "cut.json"], check=True)
        p2 = r.run([RUST_BIN, "why", r.change, "--cut", "cut.json"],
                   check=True)
        return json.loads(p1.stdout), json.loads(p2.stdout)

    py0, rs0 = cut_why()
    assert normalize(py0) == normalize(rs0), \
        f"{impl}: --cut py/rs mismatch at T0"
    d0 = normalize(py0)
    assert d0["cut"] == cut, f"{impl}: --cut did not echo the CutRef"
    assert d0["decision"]["state"] == "Resolved", d0["decision"]["state"]
    j1_row = next(j for j in d0["decision"]["judgments"]
                  if j["judgment"].startswith(j1[:12]))
    assert j1_row["premise_status"] == "Fresh", j1_row
    assert j1_row["confirmed"] is True
    ev_state = j1_row["evidence"][0]["state"]
    assert ev_state == "RecordedOnly", ev_state  # no VerificationRecord yet
    art_hash = j1_row["evidence"][0]["artifact"]

    # drift the premise file and delete the evidence artifact
    r.write("prem_cut.txt", "v2-drifted")
    r.snapshot()
    os.remove(os.path.join(r.tmp, ".gj", "artifacts", art_hash))

    # --cut must not move HEAD (live `why` below DOES auto-sync)
    head1 = r.ledger_py()[0]
    py1, rs1 = cut_why()
    assert r.ledger_py()[0] == head1, f"{impl}: HEAD moved on --cut"
    assert normalize(py1) == normalize(rs1), \
        f"{impl}: --cut py/rs mismatch at T1"
    d1 = normalize(py1)
    # derived (everything except live availability) must be IDENTICAL
    strip = lambda d: {k: v for k, v in d.items() if k != "live_availability"}
    assert strip(d0) == strip(d1), \
        f"{impl}: fixed-cut derived changed after drift/loss"
    # live availability now reports the missing artifact
    la = {e["artifact"]: e["state"] for e in d1["live_availability"]}
    assert la.get(art_hash) == "Missing", la
    # live why sees the drift
    live = normalize(r.why_py())
    live_j1 = next(j for j in live["decision"]["judgments"]
                   if j["judgment"].startswith(j1[:12]))
    assert live_j1["premise_status"] == "Drifted", live_j1
    # Drifted judgments leave the attack graph -> no selectable verdict
    assert live["decision"]["state"] == "Unknown", live["decision"]["state"]
    # live why at this checkpoint is post-drift -> Unknown
    yield r, "cut-fixed", {"state": "Unknown"}


def scenario_pinned_observation(impl="py"):
    """N1 acceptance: two visible ChangeAnchors exist for one ChangeId and
    ledger (publish) order favors the OLDER one — the op-log walk publishes
    the intermediate op's anchor before the current op's anchor in the same
    revision. Live `why` must still evaluate the version pinned by the
    current jj observation: the premise file is v1 at the older anchor's
    commit but v2 at the pinned commit, so status must be Drifted/Unknown,
    never Fresh/Resolved."""
    r = Repo(impl)
    r.write("pin.txt", "v1")
    r.snapshot()
    r.premise("pin.txt")
    j = r.decide_confirm("pin the parser flag", "claim-pin", "Accept")
    w0 = normalize(r.why_py())
    assert w0["decision"]["state"] == "Resolved", w0["decision"]["state"]
    jrow = next(x for x in w0["decision"]["judgments"]
                if x["judgment"].startswith(j[:12]))
    assert jrow["premise_status"] == "Fresh", jrow

    # op A: describe only — new commit id, tree still v1.
    r.run(["jj", "describe", "-m", "step-a"], check=True)
    # op B: snapshot pin.txt=v2 AND describe — new commit, tree v2.
    r.write("pin.txt", "v2-drifted")
    r.run(["jj", "describe", "-m", "step-b"], check=True)
    # the next sync walks op A..B and publishes BOTH anchors; ledger order
    # lists op A's anchor (v1 tree) before op B's (v2 tree)
    live = normalize(r.why_py())
    assert "anchor_version" not in live, live.get("anchor_version")
    jrow = next(x for x in live["decision"]["judgments"]
                if x["judgment"].startswith(j[:12]))
    assert jrow["premise_status"] == "Drifted", \
        f"{impl}: evaluated stale anchor version: {jrow}"
    assert live["decision"]["state"] == "Unknown", live["decision"]["state"]
    kinds = [x["kind"] for x in live.get("rewrites", [])]
    assert kinds, f"{impl}: expected rewrite records after amend: {live}"
    yield r, "pinned-observation", {"state": "Unknown"}


def scenario_history_only_fallback(impl="py"):
    """M1: a change abandoned in jj no longer resolves — `why` must give
    a HISTORY-ONLY answer: recorded judgments stay visible but the
    version is unknown (`anchor_version: "unknown"`), the state can
    never be Resolved, and @ is never synced as a substitute (HEAD must
    not move)."""
    r = Repo(impl)
    r.write("hist.txt", "v1")
    r.snapshot()
    r.premise("hist.txt")
    j = r.decide_confirm("history check", "claim-hist", "Accept")
    head0 = r.ledger_py()[0]
    r.run(["jj", "abandon", r.change], check=True)
    for w in (r.why_py(), r.why_rs()):
        assert w["decision"]["state"] != "Resolved", w["decision"]
        assert w.get("anchor_version") == "unknown", \
            w.get("anchor_version")
        assert w["verification"]["state"] != "Verified"
        assert any(x["judgment"].startswith(j[:12])
                   for x in w["decision"]["judgments"])
    assert r.ledger_py()[0] == head0, \
        f"{impl}: history-only why must not publish"
    yield r, "history-only", {"state": "Unknown"}


def scenario_dirty_cut(impl="py"):
    """M3: a dirty (uncommitted) premise file must not leak into a sealed
    cut — the ContextSnapshot observation reports the COMMITTED value,
    and `why` leaves the jj operation unchanged."""
    import hashlib
    r = Repo(impl)
    r.write("dirty.txt", "v1")
    r.run(["jj", "st"], check=True)  # commit v1 into @
    r.premise("dirty.txt")
    op_t = ("id ++ \"\\n\"")
    op0 = r.run(["jj", "--ignore-working-copy", "op", "log", "--limit", "1",
                 "--no-graph", "-T", op_t], check=True).stdout.strip()
    r.write("dirty.txt", "v2-dirty")  # dirty, never snapshotted by gj
    j = r.decide_confirm("dirty check", "claim-dirty", "Accept")
    op1 = r.run(["jj", "--ignore-working-copy", "op", "log", "--limit", "1",
                 "--no-graph", "-T", op_t], check=True).stdout.strip()
    assert op0 == op1, \
        f"{impl}: decide advanced the jj operation on a clean read"
    # the sealed snapshots must carry the COMMITTED hash, never dirty
    sys.path.insert(0, ROOT)
    from gj.store import Ledger
    ledger = Ledger.find(r.tmp)
    objs = ledger.visible_objects(ledger.head())
    want = hashlib.sha256(b"v1").hexdigest()
    dirty = hashlib.sha256(b"v2-dirty").hexdigest()
    snaps = [p for _, (t, p) in objs.items() if t == "ContextSnapshot"]
    assert snaps, f"{impl}: no ContextSnapshot sealed"
    vals = [o.get("value") for s in snaps
            for o in s.get("observations", [])
            if o.get("key") == "dirty.txt"]
    assert vals and all(v == want for v in vals), \
        f"{impl}: sealed observation leaked worktree state: {vals}"
    assert dirty not in vals, f"{impl}: dirty hash sealed into cut"
    # `why` itself must not advance the operation either
    r.why_py()
    op2 = r.run(["jj", "--ignore-working-copy", "op", "log", "--limit", "1",
                 "--no-graph", "-T", op_t], check=True).stdout.strip()
    assert op1 == op2, f"{impl}: why advanced the jj operation"
    yield r, "dirty-cut", {"state": "Resolved"}


def scenario_rev_classification(impl="py"):
    """M4: rev resolution errors must surface — a malformed revset that
    happens to contain a not-found marker phrase is a parse error, an
    ambiguous revset is an error, and neither silently falls back to
    observing @."""
    r = Repo(impl)
    r.write("rc.txt", "v1")
    r.snapshot()
    r.premise("rc.txt")
    r.decide_confirm("rc check", "claim-rc", "Accept")
    bin_ = GJ if impl == "py" else [RUST_BIN]
    for rev in ("foo bar(", "x doesn't exist", "all()"):
        p = r.run(bin_ + ["why", rev], check=False)
        assert p.returncode != 0, \
            f"{impl}: why {rev!r} unexpectedly succeeded:\n{p.stdout}"
    yield r, "rev-classification", {"state": "Resolved"}


def scenario_cut_unknown_version(impl="py"):
    """M1: a fixed cut whose operation no anchor of the TARGET change was
    realized at must report anchor_version=unknown and suppress
    affirmative verdicts — even when the frozen observations would
    otherwise resolve. The cut itself stays valid: it was sealed for
    change A, but `why B --cut` selects B's anchor at the cut's
    operation, and B was never realized there."""
    r = Repo(impl)
    r.write("uv.txt", "v1")
    r.snapshot()
    r.premise("uv.txt")
    r.decide_confirm("uv check", "claim-uv", "Accept")
    # realize a second change B at an EARLIER operation — its anchor is
    # published into the ledger before the cut below is sealed
    r.run(["jj", "new", "-m", "change B"], check=True)
    change_b = r.run(["jj", "--ignore-working-copy", "log", "-r", "@",
                      "--no-graph", "-T", "change_id"],
                     check=True).stdout.strip()
    r.decide_confirm("uv check on B", "claim-uvB", "Accept")
    # back on A: this decide seals a cut under a LATER operation — B has
    # an anchor inside the cut's closed set, but none at that operation
    r.run(["jj", "edit", r.change], check=True)
    j2 = r.gj_json("decide", "--reason", "follow-up", "--claim", "claim-uv2",
                   "--conclusion", "Defer")["judgment"]
    cut = _judgment_payload(r, j2)["evaluation_cut"]
    r.write("cut_a.json", json.dumps(cut))
    p1 = r.run(GJ + ["why", change_b, "--cut", "cut_a.json"], check=True)
    p2 = r.run([RUST_BIN, "why", change_b, "--cut", "cut_a.json"],
               check=True)
    d1, d2 = json.loads(p1.stdout), json.loads(p2.stdout)
    assert normalize(d1) == normalize(d2), \
        f"{impl}: --cut unknown-version py/rs mismatch"
    assert d1.get("anchor_version") == "unknown", d1.get("anchor_version")
    assert d1["decision"]["state"] != "Resolved", d1["decision"]["state"]
    assert d1["verification"]["state"] != "Verified", \
        d1["verification"]["state"]
    yield r, "cut-unknown-version", {"state": "Resolved"}


def scenario_cut_observation_binding(impl="py"):
    """R9-1: a cut's captured observations describe the @ commit they
    were sealed from — `why OTHER_CHANGE --cut` must NOT evaluate that
    change with @'s file values. When the selected target version's
    commit differs from the snapshot's observations_commit, premise and
    scope inputs report Unknown even though the anchor version itself
    is known."""
    r = Repo(impl)
    r.write("bind.txt", "v-A")
    r.snapshot()
    r.premise("bind.txt")
    r.decide_confirm("bind check on A", "claim-bindA", "Accept")
    # realize change B on top with DIFFERENT committed content
    r.run(["jj", "new", "-m", "change B"], check=True)
    change_b = r.run(["jj", "--ignore-working-copy", "log", "-r", "@",
                      "--no-graph", "-T", "change_id"],
                     check=True).stdout.strip()
    r.write("bind.txt", "v-B")
    r.snapshot()
    r.decide_confirm("bind check on B", "claim-bindB", "Accept")
    # B's decide sealed a cut whose observations describe B's commit
    j2 = r.gj_json("decide", "--reason", "seal", "--claim", "c-sealB",
                   "--conclusion", "Defer")["judgment"]
    cut_b = _judgment_payload(r, j2)["evaluation_cut"]
    r.write("cut_b.json", json.dumps(cut_b))
    # anchor A at the SAME operation the cut was sealed under — without
    # this, `why A --cut` would report version_unknown instead
    r.gj("observe", "--rev", r.change)
    # control: B's own cut stays bound -> Fresh -> Resolved-able
    wb = r.gj_json("why", change_b, "--cut", "cut_b.json")
    # A's version commit differs from B's observations_commit -> the
    # captured file values cannot describe A -> inputs Unknown
    wa = r.gj_json("why", r.change, "--cut", "cut_b.json")
    assert wa["decision"]["state"] != "Resolved", wa["decision"]
    assert all(j.get("premise_status") != "Fresh"
               for j in wa["decision"]["judgments"]
               if j.get("confirmed")), wa["decision"]["judgments"]
    # live A still resolves (its own commit is observed directly)
    wa_live = normalize(r.why_py())
    assert wa_live["decision"]["state"] == "Resolved", \
        wa_live["decision"]["state"]
    yield r, "cut-observation-binding", {"state": "Resolved"}


def scenario_history_only_impact(impl="py"):
    """R9-2: a history-only query (abandoned change) must not evaluate
    version-dependent fields from live or stale inputs — `why --cut`-
    style comparison and premise status stay Unknown, and editing the
    unrelated working copy changes NOTHING in the output."""
    r = Repo(impl)
    r.write("hi.txt", "v1")
    r.snapshot()
    r.premise("hi.txt")
    r.decide_confirm("hi check", "claim-hi", "Accept")
    j2 = r.gj_json("decide", "--reason", "seal", "--claim", "c-hi2",
                   "--conclusion", "Defer")["judgment"]
    cut = _judgment_payload(r, j2)["evaluation_cut"]
    r.run(["jj", "abandon", r.change], check=True)
    # write the cut file only AFTER abandoning — `jj abandon` rewinds
    # the working copy and would delete an untracked file placed there
    r.write("hi_cut.json", json.dumps(cut))

    def q():
        return normalize(r.gj_json(
            "why", r.change, "--compare-from", "hi_cut.json"))

    before = q()
    assert before.get("anchor_version") == "unknown"
    assert before["decision"]["state"] != "Resolved"
    # dirty the unrelated working copy and commit it on @ — the
    # history-only answer must be completely unaffected
    r.write("unrelated.txt", "dirty")
    r.snapshot()
    after = q()
    assert before == after, "history-only why changed with worktree"
    yield r, "history-only-impact", {"state": "Unknown"}


def scenario_replace_ref_tree(impl="py"):
    """R9-3: a git replace ref must not give a commit another commit's
    tree identity — snapshot.tree records the REAL tree (CA-2)."""
    r = Repo(impl)
    r.write("tree.txt", "v1")
    r.snapshot()
    c1 = r.run(["jj", "--ignore-working-copy", "log", "-r", "@",
                "--no-graph", "-T", "commit_id"], check=True).stdout.strip()
    r.write("tree.txt", "v2-different")
    r.snapshot()
    c2 = r.run(["jj", "--ignore-working-copy", "log", "-r", "@",
                "--no-graph", "-T", "commit_id"], check=True).stdout.strip()
    assert c1 != c2
    # replace c2's identity with c1's content, then observe: the new
    # anchor's snapshot.tree must still be c2's REAL tree
    r.run(["git", "replace", c2, c1], check=True)
    try:
        r.gj("observe")
        # ground truth: tree of c2 with replacements DISABLED
        want = r.run(["git", "rev-parse", f"{c2}^{{tree}}"],
                     check=True,
                     env_extra={"GIT_NO_REPLACE_OBJECTS": "1"}) \
            .stdout.strip()
        # sanity: without the guard the replaced view really differs
        replaced = r.run(["git", "rev-parse", f"{c2}^{{tree}}"],
                         check=True).stdout.strip()
        assert replaced != want, "git replace had no effect to test"
        sys.path.insert(0, ROOT)
        from gj.store import Ledger
        ledger = Ledger.find(r.tmp)
        objs = ledger.visible_objects(ledger.head())
        snaps = [p for _, (t, p) in objs.items()
                 if t == "RealizationSnapshot" and p.get("commit") == c2]
        assert snaps, "no snapshot recorded for replaced commit"
        assert all(s.get("tree") == want for s in snaps), \
            f"{impl}: replace ref leaked into snapshot.tree: " \
            f"{[s.get('tree') for s in snaps]} != {want}"
    finally:
        r.run(["git", "replace", "-d", c2], check=True)
    yield r, "replace-ref-tree", {"state": "Unknown"}


def scenario_mismatched_snapshot(impl="py"):
    """R9-3: a ChangeAnchor whose snapshot reference does not resolve
    to a RealizationSnapshot at the anchor's own coordinates is
    rejected on the fixed-cut path — forged ledger records cannot smuggle
    an arbitrary object in as version evidence."""
    sys.path.insert(0, ROOT)
    from gj import records
    from gj.store import Ledger
    r = Repo(impl)
    r.write("ms.txt", "v")
    r.snapshot()
    r.premise("ms.txt")
    r.decide_confirm("ms check", "claim-ms", "Accept")
    # the fake anchor must be visible AT the cut's ledger revision, so
    # publish it before the sealing decide; its operation coordinate is
    # the current jj op, which ledger commands do not move
    from gj import jjinfo
    op = jjinfo.current_op_info(r.tmp)[0]
    ledger = Ledger.find(r.tmp)
    objs = ledger.visible_objects(ledger.head())
    bad_ref = next(oid for oid, (t, _)
                   in objs.items() if t == "Judgment")
    fake = records.mk("ChangeAnchor",
                      change="deadbeef" + "0" * 56,
                      operation=op, snapshot=bad_ref)
    ledger.publish([("fake-anchor", "ChangeAnchor", fake)])
    j2 = r.gj_json("decide", "--reason", "seal", "--claim", "c-ms",
                   "--conclusion", "Defer")["judgment"]
    cut = _judgment_payload(r, j2)["evaluation_cut"]
    assert cut["operation"] == op
    r.write("ms_cut.json", json.dumps(cut))
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", "deadbeef", "--cut", "ms_cut.json"],
                  check=False)
        assert p.returncode != 0, f"{impl}: forged anchor accepted"
        assert "cut anchor snapshot reference is invalid" in p.stderr, \
            f"{impl}: {p.stderr}"
    yield r, "mismatched-snapshot", {"state": "Resolved"}


def scenario_bad_tree_predecessor(impl="py"):
    """R10-1: a recorded predecessor anchor whose snapshot carries the
    right commit but a bad tree is a KNOWN mismatch — sync must fail
    before publishing any RewriteRecord sourced from it."""
    sys.path.insert(0, ROOT)
    from gj import jjinfo, records
    from gj.store import Ledger
    r = Repo(impl)
    r.write("bt.txt", "v1")
    r.snapshot()
    r.write("bt.txt", "v2")
    r.snapshot()
    # the op that realized v1 is the parent of the current op; its
    # commit is the predecessor's valid commit — only the tree is bad
    ops = jjinfo.op_log(r.tmp)
    cur_op, parents, _ = ops[0]
    pred_op = parents[0]
    pred_commit = jjinfo.commit_at_op(r.change, pred_op, cwd=r.tmp)
    assert pred_commit, "no commit at predecessor op"
    ledger = Ledger.find(r.tmp)
    snap = records.mk("RealizationSnapshot", change=r.change,
                      operation=pred_op, commit=pred_commit,
                      tree="0" * 40, tree_scheme="git",
                      captured_by="forged", captured_at=1)
    anchor = records.mk("ChangeAnchor", change=r.change,
                        operation=pred_op,
                        snapshot=records.oid("RealizationSnapshot", snap))
    ledger.publish([("snap", "RealizationSnapshot", snap),
                    ("anchor", "ChangeAnchor", anchor)])
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["observe"], check=False)
        assert p.returncode != 0, \
            f"{impl}: corrupted predecessor sourced a rewrite"
        assert "snapshot disagrees" in p.stderr, \
            f"{impl}: {p.stderr}"
    # the change is poisoned for live queries — abandon it so the
    # yield check takes the history-only path instead
    r.run(["jj", "abandon", r.change], check=True)
    yield r, "bad-tree-predecessor", {"state": "Unknown"}


def scenario_unavailable_predecessor(impl="py"):
    """R11: when the predecessor's commit resolves but its tree cannot
    be corroborated (here: a foreign-scheme stored identity), that is
    UNAVAILABLE history — observe still publishes the new anchor with
    unknown provenance and NO rewrite mapping, rather than failing."""
    sys.path.insert(0, ROOT)
    from gj import jjinfo, records
    from gj.store import Ledger
    r = Repo(impl)
    r.write("up.txt", "v1")
    r.snapshot()
    r.write("up.txt", "v2")
    r.snapshot()
    ops = jjinfo.op_log(r.tmp)
    _, parents, _ = ops[0]
    pred_op = parents[0]
    pred_commit = jjinfo.commit_at_op(r.change, pred_op, cwd=r.tmp)
    assert pred_commit
    ledger = Ledger.find(r.tmp)
    # stored tree carries the FALLBACK scheme while its VALUE is the
    # real git tree id — an explicit foreign scheme can never
    # corroborate, even when the strings match (R11)
    real_tree = r.run(["git", "rev-parse", f"{pred_commit}^{{tree}}"],
                      check=True).stdout.strip()
    snap = records.mk("RealizationSnapshot", change=r.change,
                      operation=pred_op, commit=pred_commit,
                      tree=real_tree, tree_scheme="fallback",
                      captured_by="forged", captured_at=1)
    anchor = records.mk("ChangeAnchor", change=r.change,
                        operation=pred_op,
                        snapshot=records.oid("RealizationSnapshot", snap))
    ledger.publish([("snap", "RealizationSnapshot", snap),
                    ("anchor", "ChangeAnchor", anchor)])
    # the impl's own binary runs FIRST so its sync code takes the
    # degraded-predecessor path; the second run hits the exists branch
    first, second = (GJ, [RUST_BIN]) if impl == "py" \
        else ([RUST_BIN], GJ)
    p = r.run(first + ["observe"], check=True)
    info = json.loads(p.stdout)
    assert info["rewrite_provenance"] == "unknown", info
    assert not info.get("rewrites"), info.get("rewrites")
    p2 = r.run(second + ["observe"], check=True)
    # and no RewriteRecord reached the ledger
    objs = ledger.visible_objects(ledger.head())
    assert not any(rt == "RewriteRecord" for _, (rt, _) in objs.items())
    yield r, "unavailable-predecessor", {"state": "Unknown"}


def scenario_fixed_cut_object_loss(impl="py"):
    """R10-2/PL-4: a fixed cut derives from stored records alone — the
    same `why --cut` yields an equal derived result after git/jj are
    no longer reachable, with tree corroboration reported as
    Unavailable instead of gating the query."""
    r = Repo(impl)
    r.write("fo.txt", "v")
    r.snapshot()
    r.premise("fo.txt")
    r.decide_confirm("fo check", "claim-fo", "Accept")
    j2 = r.gj_json("decide", "--reason", "seal", "--claim", "c-fo",
                   "--conclusion", "Defer")["judgment"]
    cut = _judgment_payload(r, j2)["evaluation_cut"]
    r.write("fo_cut.json", json.dumps(cut))
    before = r.gj_json("why", r.change, "--cut", "fo_cut.json")
    assert before["snapshot_corroboration"]["state"] == "Corroborated"
    # an empty PATH removes git/jj from reach — the fixed query must
    # still derive identically from the ledger alone
    empty_bin = tempfile.mkdtemp()
    after = r.gj_json("why", r.change, "--cut", "fo_cut.json",
                      env_extra={"PATH": empty_bin})
    assert after["snapshot_corroboration"]["state"] == "Unavailable", \
        after["snapshot_corroboration"]
    # real missing-object case while git/jj remain callable: move the
    # git objects aside — corroboration becomes Unavailable through a
    # different code path than tool absence
    gd = r.run(["git", "rev-parse", "--absolute-git-dir"],
               check=True).stdout.strip()
    objects = os.path.join(gd, "objects")
    moved = objects + ".moved"
    os.rename(objects, moved)
    try:
        after2 = r.gj_json("why", r.change, "--cut", "fo_cut.json")
        assert after2["snapshot_corroboration"]["state"] == "Unavailable", \
            after2["snapshot_corroboration"]
    finally:
        os.rename(moved, objects)
    keys = ("decision", "conflicts", "rewrites", "code_conflicts",
            "verification", "cut")
    for key in keys:
        assert before.get(key) == after.get(key), \
            f"{impl}: fixed derivation changed without tools: {key}"
        assert before.get(key) == after2.get(key), \
            f"{impl}: fixed derivation changed without objects: {key}"
    yield r, "fixed-cut-object-loss", {"state": "Resolved"}


def scenario_impact(impl="py"):
    """PM-2: `why --compare-from CUT` reports which changed premise keys
    reach which judgments through the ledger reference graph — both for
    a live 'after' and for a fixed `--cut` after."""
    r = Repo(impl)
    r.write("imp.txt", "v1")
    r.snapshot()
    r.premise("imp.txt")
    j1 = r.decide_confirm("use A", "claim-A", "Accept")
    j2 = r.gj_json("decide", "--reason", "seal cut1",
                   "--claim", "c-seal1", "--conclusion", "Defer")["judgment"]
    cut1 = _judgment_payload(r, j2)["evaluation_cut"]
    r.write("cut1.json", json.dumps(cut1))

    # drift the premise and seal a second cut
    r.write("imp.txt", "v2")
    r.snapshot()
    r.premise("imp.txt")
    j3 = r.decide_confirm("reconsider after drift", "claim-B", "Reject")
    j4 = r.gj_json("decide", "--reason", "seal cut2",
                   "--claim", "c-seal2", "--conclusion", "Defer")["judgment"]
    cut2 = _judgment_payload(r, j4)["evaluation_cut"]
    r.write("cut2.json", json.dumps(cut2))

    def premise_causes(imp):
        return [c for c in imp["candidates"]
                if c["cause"]["kind"] == "Premise"
                and c["cause"]["key"] == "imp.txt"]

    # live after vs cut1
    w = r.gj_json("why", r.change, "--compare-from", "cut1.json")
    imp = w.get("impact")
    assert imp, f"{impl}: no impact report"
    assert imp["before"] == cut1
    pcs = premise_causes(imp)
    assert pcs, f"{impl}: no Premise cause for imp.txt: {imp}"
    assert all(c["cause"]["comparison"] == "Changed" for c in pcs)
    jids = {c["judgment"][:12] for c in pcs}
    assert j1[:12] in jids and j3[:12] in jids, jids
    # every candidate path is non-empty (seed is a manifest, judgment
    # references it) and steps name real records
    for c in pcs:
        assert c["path"], f"{impl}: empty path for {c['judgment'][:12]}"
        assert all(st["record"] for st in c["path"])

    # fixed after (cut2) vs cut1 — identical derived, deterministic
    wf = r.gj_json("why", r.change, "--cut", "cut2.json",
                   "--compare-from", "cut1.json")
    impf = wf.get("impact")
    assert impf and impf["before"] == cut1 and impf["after"] == cut2
    assert premise_causes(impf), f"{impl}: fixed impact empty"
    # no flag -> no impact key
    assert "impact" not in r.why_py(), f"{impl}: unexpected impact"
    yield r, "impact", {"hist_contains": ["PremiseManifest"]}


def scenario_arg_validation(impl="py"):
    """Invalid arguments must be rejected BEFORE any jj observation or
    ledger write — nonzero exit and an unchanged HEAD. Also covers the
    corrupt-HEAD case: a non-UTF-8 .gj/HEAD is a read error, never an
    empty ledger, and must not be overwritten by a parentless revision."""
    r = Repo(impl)
    bin_ = GJ if impl == "py" else [RUST_BIN]
    head_path = os.path.join(r.tmp, ".gj", "HEAD")
    head_before = open(head_path, "rb").read()

    bad_calls = [
        ["observe", "bogus.txt", "--key", "k1"],   # stray positional+opt
        ["observe", "--bogus", "x"],              # unknown option
        ["observe", "--rev"],                     # missing value
        ["observe", "--actor", "-x"],              # option-like value
        ["decide", "--reason", "-x"],              # option-like value
        ["decide", "--claim", "x"],               # missing --reason
        ["confirm"],                              # missing positional
        ["resolves", "--judgment", "a", "--conflict", "b"],  # missing --selected
    ]
    for args in bad_calls:
        p = r.run(bin_ + args, check=False)
        assert p.returncode != 0, \
            f"{impl}: {args} unexpectedly succeeded:\n{p.stdout}"
    after = open(head_path, "rb").read()
    assert after == head_before, f"{impl}: HEAD changed on bad args"

    # corrupt HEAD: invalid UTF-8 must error, never publish an orphan
    # revision, and leave the file byte-identical
    corrupt = b"\xff\xfe\x00bad"
    with open(head_path, "wb") as f:
        f.write(corrupt)
    p = r.run(bin_ + ["observe"], check=False)
    assert p.returncode != 0, f"{impl}: observe succeeded on corrupt HEAD"
    assert open(head_path, "rb").read() == corrupt, \
        f"{impl}: corrupt HEAD was overwritten"
    with open(head_path, "wb") as f:
        f.write(head_before)

    yield r, "args-rejected", {"state": "Unknown"}


def scenario_scoped_supersedes(impl="rs"):
    """P1-1: scoped supersedes + three-valued scope evaluation end to end.

    J0 is a universal Accept. Jx supersedes J0 only where ast:m.py:f
    equals "g()" — that range evaluates Outside at this cut, so J0
    survives and Jx stays out of the result set. J2 supersedes J0 over
    the range where f == "f(x)" (Match) — J0 leaves the attack graph
    only there. Drifting the successor's second premise afterwards must
    NOT restore J0: the supersession stands and the state drops to
    Unknown because the successor can no longer be evaluated."""
    if impl != "rs":
        return
    r = Repo(impl)
    r.write("m.py", "def f(x):\n    return x\n\ndef g():\n    return 1\n")
    r.snapshot()
    m1 = r.gj_json("premise", "--ast", "f", "m.py")["manifest"]
    m2 = r.gj_json("premise", "--ast", "g", "m.py")["manifest"]

    def cond(sig):
        return {"key": "ast:m.py:f",
                "equals": {"kind": "Text", "text_value": sig}}

    scope_empty = {"state": "Declared", "conditions": []}
    scope_in = {"state": "Declared", "conditions": [cond("f(x)")]}
    scope_out = {"state": "Declared", "conditions": [cond("g()")]}

    def req(source, eid, scope, reason, claim, premises, **kw):
        d = {"source": source, "event_id": eid, "target": "current",
             "conclusion": "Accept", "reason": reason, "claim": claim,
             "scope": scope, "premises": premises}
        d.update(kw)
        return d

    def judgments(why):
        return {j["judgment"]: j for j in why["decision"]["judgments"]}

    # J0: universal predecessor
    r.write("j0.json", json.dumps(req(
        "s0", "evt-s0", scope_empty, "v0 applies everywhere",
        "v0 everywhere", m1)))
    j0 = r.gj_json("decide", "--from", "j0.json")
    j0 = r.gj_json("confirm", j0["judgment"][:12])

    # Jx: supersedes J0 only in the "g()" range — Outside here
    r.write("jx.json", json.dumps(req(
        "sx", "evt-sx", scope_out, "vX for the g() range",
        "vX", m1,
        supersedes=[{"predecessor": j0["judgment"],
                     "replacement_scope": scope_out}])))
    jx = r.gj_json("decide", "--from", "jx.json")
    jx = r.gj_json("confirm", jx["judgment"][:12])
    w = r.why_py()
    js = judgments(w)
    assert js[j0["judgment"]].get("superseded_by") is None, \
        f"{impl}: Outside replacement still superseded J0"
    assert js[jx["judgment"]].get("scope") == "Outside", js[jx["judgment"]]
    assert w["decision"]["state"] == "Resolved", w["decision"]["state"]
    yield r, "supersedes-outside", {"state": "Resolved"}

    # J2: supersedes J0 over the in-scope range (f == "f(x)")
    r.write("j2.json", json.dumps(req(
        "s2", "evt-s2", scope_in, "v2 for the f(x) range",
        "v2 for f(x)", m2, conclusion="Reject",
        supersedes=[{"predecessor": j0["judgment"],
                     "replacement_scope": scope_in}])))
    j2 = r.gj_json("decide", "--from", "j2.json")
    j2 = r.gj_json("confirm", j2["judgment"][:12])
    w = r.why_py()
    js = judgments(w)
    assert js[j0["judgment"]].get("superseded_by") == j2["judgment"], \
        f"{impl}: J0 not superseded by J2: {js[j0['judgment']]}"
    assert js[j0["judgment"]].get("extension") == "unevaluated"
    assert js[j2["judgment"]].get("scope") == "Match"
    assert w["decision"]["state"] == "Resolved", w["decision"]["state"]
    yield r, "supersedes-match", {"state": "Resolved"}

    # drift the successor's second premise (g's signature) — J2 leaves
    # the graph but J0 must NOT be restored
    r.write("m.py", "def f(x):\n    return x\n\ndef g(a):\n    return a\n")
    r.snapshot()
    w = r.why_py()
    js = judgments(w)
    assert js[j2["judgment"]].get("premise_status") == "Drifted", \
        js[j2["judgment"]]
    assert js[j0["judgment"]].get("superseded_by") == j2["judgment"], \
        "predecessor auto-restored after successor drift"
    assert js[j0["judgment"]].get("extension") == "unevaluated"
    assert w["decision"]["state"] == "Unknown", w["decision"]["state"]
    yield r, "supersedes-successor-drift", {"state": "Unknown"}


def scenario_code_conflict(impl="py"):
    """CA-4: a caller-asserted CodeConflict at the current anchor, then an
    amend + a confirmed resolution judgment recorded via code-resolution.
    `why` must surface the conflict with its sides and the resolution —
    including the reason — reachable from the current code version."""
    r = Repo(impl)
    j = r.decide_confirm("adopt approach A", "claim-A", "Accept")
    cc = r.gj_json(
        "code-conflict", "--path", "src/x.py",
        "--side", "ours=aaaa1111", "--side", "theirs",
        "--missing", "base=removed upstream",
        "--token", r.token)["code_conflict"]
    # unconfirmed judgments cannot carry a code resolution
    cand = r.gj_json("decide", "--reason", "draft", "--claim", "c-draft",
                     "--conclusion", "Accept")["judgment"]
    bad = r.run(r.gj_argv() + [
        "code-resolution", "--conflict", cc[:12],
        "--judgment", cand[:12], "--sides", "ours",
        "--anchor", "current", "--token", r.token], check=False)
    assert bad.returncode != 0, f"{impl}: unconfirmed resolution accepted"
    # amend the change; the resolution judgment targets the
    # CodeConflict itself and lands on the new anchor
    r.run(["jj", "describe", "-m", "merge conflict"], check=True)
    jr = r.decide_confirm("keep side a: smaller diff", "claim-R",
                          "Accept", extra=("--code-conflict", cc[:12]))
    res = r.gj_json(
        "code-resolution", "--conflict", cc[:12], "--judgment", jr[:12],
        "--sides", "ours", "--anchor", "current",
        "--token", r.token)
    assert res["code_resolution"]

    w = r.why_py()
    ccs = w.get("code_conflicts") or []
    assert len(ccs) == 1, f"{impl}: {len(ccs)} code_conflicts"
    c0 = ccs[0]
    assert c0["conflict"] == cc and c0["path"] == "src/x.py"
    labels = [s["label"] for s in c0["sides"]]
    assert labels == ["base", "ours", "theirs"], labels
    assert len(c0["resolutions"]) == 1
    rr = c0["resolutions"][0]
    assert rr["judgment"] == jr and rr["chosen_sides"] == ["ours"]
    assert rr["combined"] is False
    assert rr["reason"] == "keep side a: smaller diff"
    # result anchor is the post-amend anchor, distinct from conflict anchor
    assert rr["result_anchor"] != c0["anchor"]
    yield r, "resolved", {"hist_contains": ["CodeConflict",
                                            "CodeResolution"]}


def scenario_mvp5_jj_conflict(impl="py"):
    """MVP-5/CA-4: a REAL jj merge conflict is imported through the
    public CLI (`code-conflict --from-jj`), resolved with a confirmed
    judgment + CodeResolution, and traced by `why` — including a fixed
    cut sealed before the resolution (VO-1/VO-2: both CLIs)."""
    r = Repo(impl)

    def change_of(rev="@"):
        return r.run(["jj", "log", "--ignore-working-copy", "-r", rev,
                      "--no-graph", "-T", "change_id"],
                     check=True).stdout.strip()

    def commit_of(rev="@"):
        return r.run(["jj", "log", "--ignore-working-copy", "-r", rev,
                      "--no-graph", "-T", "commit_id"],
                     check=True).stdout.strip()

    def why_rev(rev, extra=()):
        return r.gj_json("why", rev, *extra)

    # --- real jj conflict: two siblings edit conf.txt AND a
    # newline-containing path differently (N2-R28: enumeration must
    # stay unambiguous) ---
    import hashlib

    def blob_id(text):
        b = text.encode()
        return hashlib.sha1(
            b"blob %d\x00" % len(b) + b).hexdigest()

    NL = "nl\nfile.txt"
    r.write("conf.txt", "base\n")
    r.write(NL, "nl-base\n")
    r.snapshot()
    base_change = r.change
    r.run(["jj", "new", base_change, "-m", "left"], check=True)
    r.write("conf.txt", "left\n")
    r.write(NL, "nl-left\n")
    r.snapshot()
    left_change = change_of()
    r.run(["jj", "new", base_change, "-m", "right"], check=True)
    r.write("conf.txt", "right\n")
    r.write(NL, "nl-right\n")
    r.snapshot()
    right_change = change_of()
    r.run(["jj", "new", left_change, right_change, "-m", "merge"],
          check=True)
    merge_change = change_of()
    merge_commit = commit_of()
    # jj ground truth: BOTH paths are conflicted; the listing is
    # NUL-separated so the newline path survives verbatim
    fl = [p for p in r.run(
        ["jj", "file", "list", "--ignore-working-copy",
         "-r", merge_commit,
         "-T", 'if(conflict, path ++ "\\x00", "")'],
        check=True).stdout.split("\x00") if p]
    assert sorted(fl) == sorted(["conf.txt", NL]), fl
    dt = r.run(["jj", "debug", "tree", "--ignore-working-copy",
                "-r", merge_commit, "conf.txt"], check=True).stdout
    import re as _re
    side_objs = _re.findall(r'FileId\("([0-9a-f]+)"\)', dt)
    assert len(side_objs) == 3, dt
    # which recorded side carries the actual left-side content
    left_blob = blob_id("left\n")
    assert left_blob in side_objs, (left_blob, side_objs)
    side_left = f"side-{side_objs.index(left_blob)}"

    # --- phase 1: import the conflict through the public CLI ---
    out = r.gj_json("code-conflict", "--from-jj", "--token", r.token)
    assert len(out["code_conflicts"]) == 2, out
    by_path = {c["path"]: c["conflict"] for c in out["code_conflicts"]}
    assert set(by_path) == {"conf.txt", NL}, by_path
    cc = by_path["conf.txt"]
    cc_nl = by_path[NL]
    w = why_rev(merge_change)
    ccs = [c for c in w["code_conflicts"] if c["conflict"] == cc]
    assert len(ccs) == 1, w["code_conflicts"]
    # anchor is the merge change's own anchor; side objects are the
    # exact FileIds jj reports, in jj's term order
    assert ccs[0]["anchor"] == w["realization_trace"]["anchor"]
    assert ccs[0]["path"] == "conf.txt"
    assert [s["object"] for s in ccs[0]["sides"]] == side_objs, \
        ccs[0]["sides"]
    assert [s["label"] for s in ccs[0]["sides"]] == \
        ["side-0", "side-1", "side-2"]
    assert ccs[0]["resolutions"] == []
    # the newline-path conflict imported verbatim with its own sides
    ccn = [c for c in w["code_conflicts"] if c["conflict"] == cc_nl]
    assert len(ccn) == 1 and ccn[0]["path"] == NL, w["code_conflicts"]
    assert len(ccn[0]["sides"]) == 3, ccn[0]

    # seal a cut AFTER import, BEFORE resolution
    jpre = r.gj_json("decide", "--reason", "conflict observed",
                     "--claim", "c-pre", "--conclusion", "Defer")[
        "judgment"]
    cut_pre = _judgment_payload(r, jpre)["evaluation_cut"]
    r.write("cut_pre.json", json.dumps(cut_pre))

    # --- phase 2: resolve in jj keeping the ACTUAL left-side content
    # (its FileId is the recorded side object), confirm a judgment
    # TARGETING the CodeConflict, then link the resolution ---
    # the resolution judgment targets the CodeConflict itself
    jr = r.decide_confirm("keep left side: preserves API",
                          "claim-resolve", "Accept",
                          extra=("--code-conflict", cc[:12]))
    # negative: the conflict is still present at the conflict-time
    # anchor's commit — registering a resolution against it fails
    bad_anchor = r.run(r.gj_argv() + [
        "code-resolution", "--conflict", cc[:12],
        "--judgment", jr[:12], "--sides", side_left,
        "--anchor", ccs[0]["anchor"], "--token", r.token],
        check=False)
    assert bad_anchor.returncode != 0, bad_anchor.stdout + bad_anchor.stderr
    r.write("conf.txt", "left\n")
    r.snapshot()
    # jj ground truth: the chosen side's FileId is what the resolved
    # commit actually carries for conf.txt
    dt2 = r.run(["jj", "debug", "tree", "--ignore-working-copy",
                 "-r", "@", 'root-file:"conf.txt"'],
                check=True).stdout
    assert f'FileId("{left_blob}")' in dt2, dt2
    fl2 = r.run(["jj", "file", "list", "--ignore-working-copy",
                 "-r", "@", "-T",
                 'path ++ " conflict=" ++ '
                 'if(conflict, "yes", "no") ++ "\\x00"'],
                check=True).stdout.split("\x00")
    assert "conf.txt conflict=no" in fl2, fl2
    # negative: a change-targeted judgment cannot resolve the conflict
    jr_wrong = r.decide_confirm("unrelated change judgment",
                                "claim-wrong", "Accept")
    bad = r.run(r.gj_argv() + [
        "code-resolution", "--conflict", cc[:12],
        "--judgment", jr_wrong[:12], "--sides", side_left,
        "--token", r.token], check=False)
    assert bad.returncode != 0, bad.stdout + bad.stderr
    # negative: a side label the conflict does not record
    bad2 = r.run(r.gj_argv() + [
        "code-resolution", "--conflict", cc[:12],
        "--judgment", jr[:12], "--sides", "side-9",
        "--token", r.token], check=False)
    assert bad2.returncode != 0, bad2.stdout + bad2.stderr
    # negative: a result anchor whose snapshot cannot be resolved —
    # the tree query is impossible, so nothing may be published
    sys.path.insert(0, ROOT)
    from gj import records as _records
    crafted = _records.mk(
        "ChangeAnchor", change="craftedchange00000000000000000000",
        operation="f" * 64, snapshot="0" * 64)
    crafted_aid = _records.oid("ChangeAnchor", crafted)
    _publish_raw(r, ("crafted_anchor", "ChangeAnchor", crafted))
    bad_snap = r.run(r.gj_argv() + [
        "code-resolution", "--conflict", cc[:12],
        "--judgment", jr[:12], "--sides", side_left,
        "--anchor", crafted_aid, "--token", r.token], check=False)
    assert bad_snap.returncode != 0, bad_snap.stdout + bad_snap.stderr
    res = r.gj_json(
        "code-resolution", "--conflict", cc[:12],
        "--judgment", jr[:12], "--sides", side_left,
        "--anchor", "current", "--token", r.token)
    assert res["code_resolution"]

    w2 = why_rev(merge_change)
    c2 = [c for c in w2["code_conflicts"] if c["conflict"] == cc][0]
    assert len(c2["resolutions"]) == 1
    rr = c2["resolutions"][0]
    assert rr["judgment"] == jr
    assert rr["chosen_sides"] == [side_left]
    assert rr["combined"] is False
    assert rr["reason"] == "keep left side: preserves API"
    # the result anchor is the post-resolution version of the SAME
    # merge change — distinct from the conflict-time anchor
    assert rr["result_anchor"] == w2["realization_trace"]["anchor"]
    assert rr["result_anchor"] != c2["anchor"]

    # the pre-resolution cut still shows the conflict WITHOUT the
    # later resolution — through BOTH CLIs (VO-1/VO-2)
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", merge_change, "--cut", "cut_pre.json"],
                  check=True)
        wc = json.loads(p.stdout)
        cc_pre = [c for c in wc["code_conflicts"]
                  if c["conflict"] == cc]
        assert len(cc_pre) == 1, (argv, wc["code_conflicts"])
        assert cc_pre[0]["resolutions"] == [], (argv, cc_pre[0])
        assert cc_pre[0]["anchor"] != rr["result_anchor"]

    # --- phase 3: split lineage — the merge change is split; the new
    # child change has no RewriteRecord naming it, but its `why` must
    # surface the split origin and the unresolved correspondence ---
    r.write("extra.txt", "split me\n")
    r.snapshot()
    r.run(["jj", "split", "conf.txt"], check=True,
          env_extra={"EDITOR": "true"})
    child_change = change_of()
    assert child_change != merge_change
    # sync the PARENT first: the parent is not a split child, so no
    # origin record is published for it
    wp_split = r.gj_json("why", merge_change)

    def child_anchors():
        return {oid: p for oid, (t2, p) in _all_objects(r).items()
                if t2 == "ChangeAnchor"
                and p.get("change") == child_change}

    # N2-R30: first observe the child AT the split op through THIS
    # scenario's own CLI — `observe` performs the sync for both
    # implementations (rs `why` is read-only and would not publish
    # the birth anchor). The first sync must reuse the
    # current-version anchor as the birth anchor: exactly one anchor
    # exists at the split coordinate and the origin record's
    # destination IS that anchor
    r.change = child_change
    r.gj_json("observe", "--rev", child_change)
    wc0 = normalize(r.why_py())
    assert wc0 == normalize(r.why_rs()), \
        "child why differs between impls"
    rt0 = wc0["realization_trace"]
    assert rt0["origin_splits"], rt0
    assert any(m.get("code") == "split-correspondence-unknown"
               for m in rt0["missing"]), rt0["missing"]
    origin_oid = rt0["origin_splits"][0]
    _ooid, origin_rec = _payload_of(r, origin_oid, "RewriteRecord")
    child_anchor = origin_rec["destinations"][0]
    a0 = child_anchors()
    assert len(a0) == 1, a0
    assert child_anchor in a0, (child_anchor, a0)
    assert a0[child_anchor]["operation"] == origin_rec["after"], \
        (a0[child_anchor], origin_rec)
    assert rt0["anchor"] == child_anchor, rt0

    # seal a cut AT the split op — before any later observation — so
    # the fixed cut sees exactly the birth coordinate
    jcut0 = r.gj_json("decide", "--reason", "seal split cut",
                      "--claim", "c-cut-split", "--conclusion",
                      "Defer")["judgment"]
    cut_split = _judgment_payload(r, jcut0)["evaluation_cut"]
    r.write("cut_split.json", json.dumps(cut_split))

    # advance the jj op so the NEXT observation sits on a LATER
    # operation — the birth anchor must remain the split-op coordinate
    r.run(["jj", "new", "@", "-m", "advance op"], check=True)
    later_op = r.run(["jj", "op", "log", "-n", "1", "--no-graph",
                      "-T", "id"], check=True).stdout.strip()
    r.gj_json("observe", "--rev", child_change)
    wc_py = normalize(r.why_py())
    wc_rs = normalize(r.why_rs())
    assert wc_py == wc_rs, "child why differs between impls"
    rt = wc_py["realization_trace"]
    assert set(rt["origin_splits"]) == {origin_oid}, rt
    assert any(m.get("code") == "split-correspondence-unknown"
               for m in rt["missing"]), rt["missing"]
    # the child inherits no judgments or rewrite paths from the
    # parent — the only judgment is the cut-sealing one decided
    # directly on the child
    assert [j["judgment"] for j in wc_py["decision"]["judgments"]] \
        == [jcut0], wc_py["decision"]["judgments"]
    # inherited entries are RealizationLink oids — their anchors may
    # only belong to the child's OWN change; nothing from the parent
    # change may appear
    for la in rt["inherited"]:
        l_anchor = _payload_of(r, la, "RealizationLink")[1]["anchor"]
        la_change = _payload_of(r, l_anchor, "ChangeAnchor")[1]["change"]
        assert la_change == child_change, (la, la_change)
    # the child's anchors cover BOTH the split op (birth) and the
    # later observation op — plus honest intermediate rewrite-step
    # anchors — still exactly one anchor per coordinate
    ops = {p["operation"] for p in child_anchors().values()}
    assert {origin_rec["after"], later_op} <= ops, ops
    assert len({p["operation"] for p in child_anchors().values()}) \
        == len(child_anchors()), "duplicate anchors at one coordinate"
    birth_anchor_obj = child_anchors()[child_anchor]
    assert birth_anchor_obj["operation"] == origin_rec["after"], \
        (birth_anchor_obj, origin_rec)

    # N2-R30 negative: a crafted origin record whose destination
    # anchor's operation disagrees with `after` is malformed at read
    # time — it yields no origin claim and does not suppress the real
    # one either
    bad_origin = dict(origin_rec)
    bad_origin["after"] = "f" * 64
    bad_oid = _records.oid("RewriteRecord", bad_origin)
    _publish_raw(r, ("bad_origin", "RewriteRecord", bad_origin))
    wc_bad = normalize(r.why_py())
    assert wc_bad == normalize(r.why_rs()), \
        "child why differs between impls"
    rtb = wc_bad["realization_trace"]
    assert set(rtb["origin_splits"]) == {origin_oid}, rtb
    inv = [m for m in rtb["missing"]
           if m.get("code") == "rewrite-record-invalid"]
    assert any(bad_oid in (m.get("detail") or "") for m in inv), \
        (inv, bad_oid)
    assert any(child_anchor in (m.get("related") or [])
               for m in inv), inv

    # N2-R31 negative: an origin_change record with VALID coordinates
    # and non-empty sources/mappings must not smuggle rewrite edges —
    # it is rejected as a birth record, yields no edges, and the real
    # origin record stays unresolved. The mapping source must be a
    # PARENT anchor sitting exactly on the record's `before` op so the
    # crafted edge would pass ordinary endpoint validation without
    # the origin gate.
    parent_at_before = [
        oid for oid, (t2, p2) in _all_objects(r).items()
        if t2 == "ChangeAnchor" and p2.get("change") == merge_change
        and p2.get("operation") == origin_rec["before"]]
    assert len(parent_at_before) == 1, parent_at_before
    psrc = parent_at_before[0]
    bad2 = dict(origin_rec)
    bad2["sources"] = [psrc]
    bad2["destinations"] = [child_anchor]
    bad2["mappings"] = [{"source": psrc, "destination": child_anchor}]
    # the crafted endpoints DO sit on the record's before/after
    # coordinates — only the origin gate keeps this edge out
    assert _payload_of(r, psrc, "ChangeAnchor")[1]["operation"] \
        == bad2["before"]
    assert _payload_of(r, child_anchor, "ChangeAnchor")[1]["operation"] \
        == bad2["after"]
    bad2_oid = _records.oid("RewriteRecord", bad2)
    _publish_raw(r, ("bad_origin_mapped", "RewriteRecord", bad2))
    wc_bad2 = normalize(r.why_py())
    assert wc_bad2 == normalize(r.why_rs()), \
        "child why differs between impls"
    rtb2 = wc_bad2["realization_trace"]
    assert set(rtb2["origin_splits"]) == {origin_oid}, rtb2
    assert any(m.get("code") == "split-correspondence-unknown"
               for m in rtb2["missing"]), rtb2["missing"]
    # the crafted record's mapping must not become an edge: no
    # inherited link may anchor outside the child's own change
    for la in rtb2["inherited"]:
        l_anchor = _payload_of(r, la, "RealizationLink")[1]["anchor"]
        la_change = _payload_of(r, l_anchor, "ChangeAnchor")[1]["change"]
        assert la_change == child_change, (la, la_change)
    inv2 = [m for m in rtb2["missing"]
            if m.get("code") == "rewrite-record-invalid"]
    assert any(bad2_oid in (m.get("detail") or "") for m in inv2), \
        (inv2, bad2_oid)

    # N2-R28 negative: UNRELATED changes first observed after the same
    # split op must NOT be claimed as split children — they resolve at
    # the split op's parents too, so no origin record is published
    for unrelated in (left_change, right_change):
        wu = normalize(r.gj_json("why", unrelated))
        assert wu["realization_trace"]["origin_splits"] == [], \
            (unrelated, wu["realization_trace"])
        assert not any(
            m.get("code") == "split-correspondence-unknown"
            for m in wu["realization_trace"]["missing"]), unrelated

    # N2-R28 positive: an explicit `gj rewrite` mapping from the split
    # parent's anchor to the child's resolves the correspondence —
    # origin_splits clears and provenance may flow
    rw = r.gj_json("rewrite", "--kind", "Split",
                   "--from", ccs[0]["anchor"], "--to", child_anchor)
    assert rw["rewrite"]
    wc_map = normalize(r.gj_json("why", child_change))
    rt_map = wc_map["realization_trace"]
    assert rt_map["origin_splits"] == [], rt_map
    assert not any(
        m.get("code") == "split-correspondence-unknown"
        for m in rt_map["missing"]), rt_map["missing"]

    # N2-R30/R31: the cut sealed AT the split op selects the birth
    # anchor unambiguously through BOTH CLIs — duplicate anchors at
    # the same coordinate used to fail this lookup
    for argv in (GJ, [RUST_BIN]):
        p = r.run(argv + ["why", child_change, "--cut",
                          "cut_split.json"], check=True)
        wc = json.loads(p.stdout)
        rt_cut = wc["realization_trace"]
        assert rt_cut["anchor"] == child_anchor, (argv, rt_cut)
        assert rt_cut["origin_splits"] == [origin_oid], rt_cut
    r.change = merge_change

    yield r, "mvp5-jj-conflict", \
        {"hist_contains": ["CodeConflict", "CodeResolution",
                           "RewriteRecord"]}


def scenario_overlap_scope(impl="py"):
    """SC-1 overlap gating: a Conflict's overlap Scope decides whether its
    Resolves edge applies — Match resolves, Outside leaves it active,
    Unknown propagates to the conflict state."""
    import hashlib
    r = Repo(impl)
    r.write("ov.txt", "v1")
    r.snapshot()
    r.premise("ov.txt")
    d1 = hashlib.sha256(b"v1").hexdigest()
    d2 = hashlib.sha256(b"v2").hexdigest()

    def scope(key, digest):
        return ('{"state":"Declared","conditions":[{"key":"%s",'
                '"equals":{"kind":"Text","text_value":"%s"}}]}'
                % (key, digest))

    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")

    # overlap Match -> resolution applies
    cid_m = r.conflict(a, b, overlap=scope("ov.txt", d1))
    rm = r.decide_confirm("pick A", "res-m", "Accept", conflict=cid_m)
    r.resolves(rm, cid_m, a)
    yield r, "overlap-match", \
        {"state": "Resolved", "conflict_states": ["resolved"]}

    # overlap Outside (observed digest != expected) -> resolution inert
    cid_o = r.conflict(a, b, overlap=scope("ov.txt", d2))
    ro = r.decide_confirm("pick A again", "res-o", "Accept",
                          conflict=cid_o)
    r.resolves(ro, cid_o, a)
    yield r, "overlap-outside", \
        {"state": "Conflict",
         "conflict_states": ["active", "resolved"]}

    # overlap Unknown (key never observed) -> uncertainty propagates
    cid_u = r.conflict(a, b, overlap=scope("never_registered.txt", d1))
    ru = r.decide_confirm("pick A thrice", "res-u", "Accept",
                          conflict=cid_u)
    r.resolves(ru, cid_u, a)
    # the Outside conflict stays active -> decision Conflict; the
    # overlap-Unknown conflict reports state "unknown" per-conflict
    yield r, "overlap-unknown", \
        {"state": "Conflict",
         "conflict_states": ["active", "resolved", "unknown"]}


def scenario_qualifies(impl="py"):
    """VS-3 recording path: `gj qualifies` links two confirmed judgments
    with a condition Scope; resending the same edge is idempotent."""
    r = Repo(impl)
    j1 = r.decide_confirm("base judgment", "claim-1", "Accept")
    j2 = r.decide_confirm("qualified judgment", "claim-2", "Accept")
    cond = ('{"state":"Declared","conditions":[]}')
    q = r.gj_json("qualifies", "--from", j1[:12], "--to", j2[:12],
                  "--condition", cond, "--token", r.token)
    assert q.get("qualifies") not in (None, "existing"), q
    again = r.gj_json("qualifies", "--from", j1[:12], "--to", j2[:12],
                      "--condition", cond, "--token", r.token)
    assert again["qualifies"] == "existing", again
    yield r, "qualified", {"hist_contains": ["Qualifies"]}


def scenario_gc_dry_run(impl="py"):
    """GC-1/GC-2: `gj gc --dry-run` reports artifact retention state;
    referenced evidence artifacts vs a stray unreferenced file; both
    impls produce identical reports and nothing is deleted."""
    r = Repo(impl)
    d = r.gj_json("decide", "--reason", "evidence-backed call",
                  "--claim", "cG", "--conclusion", "Accept",
                  "--evidence-cmd", "echo gc-artifact", "--replayable")
    assert d.get("evidence"), d
    adir = os.path.join(r.tmp, ".gj", "artifacts")
    os.makedirs(adir, exist_ok=True)
    stray = "ab" * 32
    with open(os.path.join(adir, stray), "w") as f:
        f.write("orphan\n")

    # MVP-3: compare the two CLIs explicitly — gj_json/gj_argv would run
    # the scenario's own impl twice and never exercise the other binary.
    gp = json.loads(r.run(GJ + ["gc", "--dry-run"]).stdout)
    gr = json.loads(r.run([RUST_BIN, "gc", "--dry-run"]).stdout)
    assert gp == gr, f"{impl}: gc output differs\npy={gp}\nrs={gr}"
    assert gp["dry_run"] is True and gp["deletions"] == 0
    states = {a["artifact"]: a["state"] for a in gp["artifacts"]}
    assert states.get(stray) == "Unreferenced", states
    referenced = [a for a in gp["artifacts"] if a["state"] == "Referenced"]
    assert referenced, "expected at least one referenced artifact"
    assert os.path.exists(os.path.join(adir, stray)), "gc deleted files"
    yield r, "dry-run", {"hist_contains": ["EvidenceCapsule"]}


def scenario_gc_mutual_defeats(impl="py"):
    """MVP-3 acceptance: mutual Defeats between two evidence-backed
    confirmed judgments leaves both `undecided` at a sealed cut. `gj gc
    --dry-run` is run through BOTH CLIs and must agree; it retains the
    judgments, Defeats edges and referenced artifacts and changes
    neither HEAD nor the artifact store. Deleting part of the replay
    closure keeps the fixed-cut derivation identical while
    live_availability reports the loss — and no attestation is issued."""
    r = Repo(impl)
    da = r.gj_json("decide", "--reason", "use A", "--claim", "claim-A",
                   "--conclusion", "Accept",
                   "--evidence-cmd", "echo ev-A", "--replayable")
    ja = r.gj_json("confirm", da["judgment"][:12])["judgment"]
    ea = da["evidence"]
    db = r.gj_json("decide", "--reason", "use B", "--claim", "claim-B",
                   "--conclusion", "Accept",
                   "--evidence-cmd", "echo ev-B", "--replayable")
    jb = r.gj_json("confirm", db["judgment"][:12])["judgment"]
    eb = db["evidence"]
    r.defeats(ja, jb)
    r.defeats(jb, ja)

    # bind A's capsule to a requirement and replay it so the capsule
    # reaches Replayable BEFORE the cut is sealed — the fixed cut must
    # then keep reporting Replayable even after the criterion artifact
    # is lost (parity with scenario_attestation's setup)
    sys.path.insert(0, ROOT)
    from gj import canon
    cmd_a = "echo ev-A"
    tpls = [{"key": "smoke",
             "criterion": canon.artifact_hash(cmd_a.encode()),
             "expected_result": "smoke passes",
             "expected_outcome": "Success",
             "accepted_evidence": "Both",
             "runner": "local-exec"}]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-gc-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json(
        "requirement", "--expected-behavior", "gc mutual defeats",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json", tp)["requirement"]
    rep = r.gj_json("evidence-replay", ea[:12],
                    "--requirement", req[:12], "--template", "smoke")
    assert rep["result"] == "pass", rep
    assert r.gj_json("evidence", ea[:12])["state"] == "Replayable"

    # seal a cut that already contains both judgments, both Defeats
    # edges, both evidence capsules and A's Replayable standing
    r.decide_confirm("cut marker", "claim-M", "Accept")
    marker_cut = None
    for _oid, (rt, p) in _all_objects(r).items():
        if rt == "Judgment" and (p.get("reason") or {}).get(
                "summary") == "cut marker":
            marker_cut = p.get("evaluation_cut")
    assert marker_cut, f"{impl}: marker cut not found"
    r.write("cut_gc.json", json.dumps(marker_cut))

    cut_py = json.loads(r.run(
        GJ + ["why", r.change, "--cut", "cut_gc.json"]).stdout)
    cut_rs = json.loads(r.run(
        [RUST_BIN, "why", r.change, "--cut", "cut_gc.json"]).stdout)
    assert cut_py == cut_rs, f"{impl}: fixed-cut why differs py/rs"
    jmap = {j["judgment"]: j for j in cut_py["decision"]["judgments"]}
    assert jmap[ja]["extension"] == "undecided", jmap[ja]
    assert jmap[jb]["extension"] == "undecided", jmap[jb]
    assert all(a["state"] == "Available"
               for a in cut_py["live_availability"])

    # gc --dry-run through both CLIs: identical report, nothing changes
    head0 = r.ledger_py()[0]
    adir = os.path.join(r.tmp, ".gj", "artifacts")
    files0 = sorted(os.listdir(adir))
    gp = json.loads(r.run(GJ + ["gc", "--dry-run"]).stdout)
    gr = json.loads(r.run([RUST_BIN, "gc", "--dry-run"]).stdout)
    assert gp == gr, f"{impl}: gc --dry-run differs\npy={gp}\nrs={gr}"
    assert gp["dry_run"] is True and gp["deletions"] == 0
    assert gp["revision"] == head0
    states = {a["artifact"]: a["state"] for a in gp["artifacts"]}
    for eid in (ea, eb):
        _, ep = _payload_of(r, eid[:12], "EvidenceCapsule")
        spec = ep.get("replay_spec") or {}
        refs = {ep.get("artifact"),
                *((spec.get("closure") or [])), spec.get("criterion")}
        for h in refs:
            if h:
                assert states.get(h) == "Referenced", (h, states.get(h))
    objs = _all_objects(r)
    hist = {}
    for rt, _p in objs.values():
        hist[rt] = hist.get(rt, 0) + 1
    assert hist.get("Defeats") == 2 and hist.get("Judgment") >= 3
    assert r.ledger_py()[0] == head0
    assert sorted(os.listdir(adir)) == files0

    # delete the criterion artifact while KEEPING the acquisition
    # artifact: the capsule itself stays retrievable, but the replay
    # closure is incomplete — Replayable must survive only inside the
    # sealed cut's recorded availability (PM-1), never live
    _, epa = _payload_of(r, ea[:12], "EvidenceCapsule")
    spec_a = epa.get("replay_spec") or {}
    victim = spec_a["criterion"]
    assert victim != epa["artifact"]
    os.remove(os.path.join(adir, victim))

    cut2_py = json.loads(r.run(
        GJ + ["why", r.change, "--cut", "cut_gc.json"]).stdout)
    cut2_rs = json.loads(r.run(
        [RUST_BIN, "why", r.change, "--cut", "cut_gc.json"]).stdout)
    assert cut2_py == cut2_rs, f"{impl}: post-loss cut why differs"
    # VS-4/PM-1: the fixed derivation is identical — A's evidence still
    # reports the Replayable standing captured at seal time — and only
    # live_availability reports the missing criterion
    assert {k: v for k, v in cut2_py.items()
            if k != "live_availability"} == {
        k: v for k, v in cut_py.items() if k != "live_availability"}
    ja_ev = [e for e in jmap[ja]["evidence"]
             if e["evidence"] == ea]
    cut2_jmap = {j["judgment"]: j
                 for j in cut2_py["decision"]["judgments"]}
    ja_ev2 = [e for e in cut2_jmap[ja]["evidence"]
              if e["evidence"] == ea]
    assert ja_ev and ja_ev2 \
        and ja_ev[0]["state"] == ja_ev2[0]["state"] == "Replayable", \
        (ja_ev, ja_ev2)
    live = {a["artifact"]: a["state"]
            for a in cut2_py["live_availability"]}
    assert live.get(victim) == "Missing", live
    assert live.get(epa["artifact"]) == "Available", live
    # live standing drops to RecordedOnly: inputs incomplete, no
    # attestation substitutes for the lost replay closure
    ev = r.gj_json("evidence", ea[:12])
    assert ev["state"] == "RecordedOnly", ev["state"]
    # reads and the failed availability check publish nothing: no new
    # attestation, HEAD unchanged
    hist = {}
    for rt, _p in _all_objects(r).values():
        hist[rt] = hist.get(rt, 0) + 1
    assert not hist.get("Attestation") \
        and not hist.get("AttestationVerification"), hist
    assert r.ledger_py()[0] == head0
    yield r, "gc-mutual-defeats", {"hist_contains": ["Defeats"]}


def scenario_attempt(impl="py"):
    """WF-3 record_attempt: Attempt + per-outcome AttemptResults publish
    independently; --start-cut pins the work's starting CutRef;
    --event-id/--source give resend-safe idempotency (same input replays,
    different input is rejected before any write)."""
    r = Repo(impl)
    d = r.gj_json("decide", "--reason", "pick parser approach",
                  "--claim", "cA", "--conclusion", "Accept",
                  "--proposal", "P1=use serde", "--outcome", "P1=Accept",
                  "--evidence-cmd", "echo attempt-artifact",
                  "--replayable")
    pid = d["proposals"]["P1"]
    eid = d["evidence"]
    cut = _judgment_payload(r, d["judgment"])["evaluation_cut"]
    r.write("cut.json", json.dumps(cut))

    argv = ["attempt", "--purpose", "integrate parser proposals",
            "--start-cut", "cut.json",
            "--result", f"proposal={pid}",
            "--result", f"evidence={eid}",
            "--result", "change=current",
            "--event-id", "att-1", "--source", "integ"]
    att = r.gj_json(*argv)
    assert att["attempt"] and att["revision"], att
    assert len(att["results"]) == 3, att["results"]
    head1 = r.ledger_py()[0]

    # idempotent resend: same attempt id AND same published revision
    again = r.gj_json(*argv)
    assert again.get("replayed") is True, f"{impl}: resend not flagged"
    assert again["attempt"] == att["attempt"], \
        f"{impl}: resend produced a different attempt"
    assert again["revision"] == att["revision"], \
        f"{impl}: resend produced a different revision"
    assert r.ledger_py()[0] == head1, f"{impl}: HEAD advanced on resend"

    # same event id, different input -> rejected, HEAD unchanged
    bad = list(argv)
    bad[bad.index("integrate parser proposals")] = "tampered purpose"
    p = r.run(r.gj_argv() + bad, check=False)
    assert p.returncode != 0, f"{impl}: conflicting resend accepted"
    assert r.ledger_py()[0] == head1, f"{impl}: HEAD advanced on conflict"

    # ledger ground truth: Attempt.start_cut + AttemptResult refs
    _, ap = _payload_of(r, att["attempt"], "Attempt")
    assert ap["purpose"] == "integrate parser proposals"
    for k in ("ledger_revision", "operation", "context", "ruleset"):
        assert ap["start_cut"][k] == cut[k], \
            f"{impl}: start_cut.{k} = {ap['start_cut'].get(k)!r}"
    seen = {}
    for key, rid in att["results"].items():
        kind = key.split(":", 1)[0]
        _, rp = _payload_of(r, rid, "AttemptResult")
        assert rp["attempt"] == att["attempt"]
        seen[kind] = rp
    assert set(seen) == {"proposal", "evidence", "change"}, seen
    assert seen["proposal"]["proposal"] == pid
    assert seen["evidence"]["evidence"] == eid
    assert seen["change"]["anchor"]

    yield r, "attempt", {"hist_contains": ["Attempt", "AttemptResult"]}


def _ssh_keypair(dirpath, name):
    subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "",
                    "-f", os.path.join(dirpath, name), "-q"],
                   check=True, capture_output=True)
    return os.path.join(dirpath, name)


def scenario_attestation(impl="py"):
    """P2.4 attestation issuance (EV-1/D-2): a Ruleset revision registers
    a trusted attestor, `gj attest` issues an Attestation bound to the
    capsule's artifact, `gj attest-verify` publishes a successful
    AttestationVerification linked via VerificationRecorded — evidence
    moves RecordedOnly -> Attested. Revoking the attestor in a later
    Ruleset drops it back, while an earlier --cut still reports
    Attested."""
    r = Repo(impl)
    sys.path.insert(0, ROOT)
    from gj import canon
    cmd_ok = "echo attested-artifact"
    d = r.gj_json("decide", "--reason", "evidence-backed call",
                  "--claim", "cV", "--conclusion", "Accept",
                  "--evidence-cmd", cmd_ok, "--replayable")
    eid = d["evidence"]

    # a real VerificationRecord bound to the capsule, produced by a
    # materialized replay — VerificationResult attestations must name it
    tpls = [{"key": "smoke",
             "criterion": canon.artifact_hash(cmd_ok.encode()),
             "expected_result": "smoke passes",
             "expected_outcome": "Success",
             "accepted_evidence": "Both",
             "runner": "local-exec"}]
    tp = os.path.join(tempfile.gettempdir(),
                      f"gj-att-tpl-{os.getpid()}.json")
    with open(tp, "w") as f:
        json.dump(tpls, f)
    req = r.gj_json(
        "requirement", "--expected-behavior", "attested evidence",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json", tp)["requirement"]
    rep = r.gj_json("evidence-replay", eid[:12],
                    "--requirement", req[:12], "--template", "smoke")
    assert rep["result"] == "pass"
    vr = rep["verification"]

    # EV-1 authenticated issuers: ed25519 keypairs for the attestor and
    # an independent verifier; only their PUBLIC keys enter the Ruleset.
    # Keys live OUTSIDE the repo — files in the workdir would be
    # snapshotted into a new jj commit and shift the change's commit.
    keydir = tempfile.mkdtemp()
    attkey = _ssh_keypair(keydir, "attkey")
    vkey = _ssh_keypair(keydir, "vkey")
    wrongkey = _ssh_keypair(keydir, "wrongkey")  # never registered

    def state():
        return r.gj_json("evidence", eid[:12])["state"]

    assert state() == "Replayable", state()

    # unsigned attestation by a not-yet-registered name changes nothing
    # (Provenance needs no verification binding)
    att = r.gj_json("attest", eid[:12], "--attestor", "verifier",
                    "--guarantee", "Provenance",
                    "--content", "verifier ran the suite")
    aid = att["attestation"]
    assert state() == "Replayable", state()

    # register trust WITH signing keys; unsigned attestations still fail
    r.gj_json("ruleset", "--attestor", "verifier=Both",
              "--attestor-key", f"verifier=@{attkey}",
              "--verifier", "verifier",
              "--verifier-key", f"verifier=@{vkey}",
              "--token", r.token)
    r.gj_json("attest-verify", "--attestation", aid[:12],
              "--result", "success", "--evidence", eid[:12],
              "--verifier", "verifier")
    assert state() == "Replayable", state()  # unsigned attestation

    # a VALID signature from a key absent from the query Ruleset must
    # not count — the statement is authentic but not trusted
    wrong = r.gj_json("attest", eid[:12], "--attestor", "verifier",
                      "--guarantee", "VerificationResult",
                      "--verification", vr[:12],
                      "--content", "forged trust",
                      "--key-file", wrongkey)
    waid = wrong["attestation"]
    r.gj_json("attest-verify", "--attestation", waid[:12],
              "--result", "success", "--evidence", eid[:12],
              "--verifier", "verifier", "--key-file", vkey)
    assert state() == "Replayable", state()

    # a recorder naming the registered attestor and supplying success
    # must remain non-Attested — only a signed statement counts. The
    # VerificationResult guarantee must name the actual VerificationRecord.
    signed = r.gj_json("attest", eid[:12], "--attestor", "verifier",
                       "--guarantee", "VerificationResult",
                       "--verification", vr[:12],
                       "--content", "verifier ran the suite",
                       "--key-file", attkey)
    said = signed["attestation"]
    assert said != aid  # signature is part of the content address
    av = r.gj_json("attest-verify", "--attestation", said[:12],
                   "--result", "success", "--evidence", eid[:12],
                   "--verifier", "verifier", "--key-file", vkey)
    assert av["attestation"] == said
    assert state() == "Attested", state()

    # seal a cut while Attested (a later decide captures current ruleset)
    d2 = r.gj_json("decide", "--reason", "post-attestation decision",
                   "--claim", "cV2", "--conclusion", "Accept")
    cut = _judgment_payload(r, d2["judgment"])["evaluation_cut"]
    r.write("attested_cut.json", json.dumps(cut))

    # revoke trust: live state drops back to Replayable
    r.gj_json("ruleset", "--remove-attestor", "verifier",
              "--token", r.token)
    assert state() == "Replayable", state()

    # the earlier cut still derives Attested (frozen ruleset + objects)
    w = r.gj_json("why", r.change, "--cut", "attested_cut.json")
    ev_states = [e.get("state")
                 for j in w["decision"]["judgments"]
                 for e in j.get("evidence", [])]
    assert "Attested" in ev_states, ev_states

    # S4 A/B isolation: a second capsule on a LATER commit producing the
    # SAME artifact hash must not inherit capsule A's signed result. The
    # VerificationRecord binds commit A, so re-binding it to B is
    # rejected at issuance and B can never reach Attested.
    r.write("ab.txt", "v2")
    r.snapshot()
    dB = r.gj_json("decide", "--reason", "second capsule",
                   "--claim", "cAB", "--conclusion", "Accept",
                   "--evidence-cmd", cmd_ok, "--replayable")
    eidB = dB["evidence"]
    artA = r.gj_json("evidence", eid[:12]).get("artifact")
    artB = r.gj_json("evidence", eidB[:12]).get("artifact")
    assert artA == artB, (artA, artB)  # same output -> same hash
    bad = r.run(r.gj_argv() + [
        "attest", eidB[:12], "--attestor", "verifier",
        "--guarantee", "VerificationResult", "--verification", vr[:12],
        "--content", "borrowed result", "--key-file", attkey],
        check=False)
    assert bad.returncode != 0, bad.stdout + bad.stderr
    stB = r.gj_json("evidence", eidB[:12])["state"]
    assert stB != "Attested", stB

    yield r, "attested", \
        {"hist_contains": ["Attestation", "AttestationVerification",
                           "EvidenceEvent"]}


def scenario_obligation_binding(impl="py"):
    """VO-1/VO-2/EV-1: obligation satisfaction binds the proof chain per
    candidate. An Attested-only template is NOT satisfied by capsule
    standing, a provenance-only attestation, or an attestation that does
    not name the actual VerificationRecord; it IS satisfied by a signed
    VerificationResult attestation bound to that record. A template whose
    expected_result names a non-success outcome rejects a passing run."""
    sys.path.insert(0, ROOT)
    from gj import canon
    r = Repo(impl)
    cmd_ok = "echo ok-binding"
    d = r.gj_json("decide", "--reason", "bound evidence",
                  "--claim", "cB", "--conclusion", "Accept",
                  "--evidence-cmd", cmd_ok, "--replayable")
    eid = d["evidence"]

    def tpls(expected, outcome=None):
        doc = [{"key": "smoke",
                "criterion": canon.artifact_hash(cmd_ok.encode()),
                "expected_result": expected,
                "accepted_evidence": "Attested",
                "runner": "local-exec"}]
        if outcome:
            doc[0]["expected_outcome"] = outcome
        p = os.path.join(
            tempfile.gettempdir(),
            f"gj-tplb-{os.getpid()}-{abs(hash(str(doc))) % 9999}.json")
        with open(p, "w") as f:
            json.dump(doc, f)
        return p

    req = r.gj_json(
        "requirement", "--expected-behavior", "smoke must pass",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json",
        tpls("smoke passes", outcome="Success"))["requirement"]
    rep = r.gj_json("evidence-replay", eid[:12],
                    "--requirement", req[:12], "--template", "smoke")
    assert rep["result"] == "pass"
    vr = rep["verification"]

    def obl():
        v = r.why_py()["verification"]
        return v["obligations"][0] if v.get("obligations") else {}

    def missing():
        return obl().get("missing", [])

    o = obl()
    assert o.get("state") == "Required", o
    assert any("attestation-unverified" in m for m in missing()), o

    # keys outside the repo: workdir files would be snapshotted into a
    # new jj commit and invalidate the recorded verification commit
    keydir = tempfile.mkdtemp()
    attkey = _ssh_keypair(keydir, "obatt")
    vkey = _ssh_keypair(keydir, "obver")
    r.gj_json("ruleset", "--attestor", "verifier=Both",
              "--attestor-key", f"verifier=@{attkey}",
              "--verifier", "verifier",
              "--verifier-key", f"verifier=@{vkey}",
              "--token", r.token)

    def attest_and_verify(guarantee, verification=None, content=""):
        argv = ["attest", eid[:12], "--attestor", "verifier",
                "--guarantee", guarantee, "--content", content,
                "--key-file", attkey]
        if verification:
            argv += ["--verification", verification]
        att = r.gj_json(*argv)["attestation"]
        r.gj_json("attest-verify", "--attestation", att[:12],
                  "--result", "success", "--verifier", "verifier",
                  "--key-file", vkey, "--evidence", eid[:12])
        return att

    # provenance-only guarantee never satisfies a VerificationResult need
    attest_and_verify("Provenance", verification=vr[:12],
                      content="provenance claim")
    o = obl()
    assert o.get("state") == "Required", o
    assert any("attestation-unverified" in m for m in missing()), o

    # VerificationResult without --verification is rejected at issuance
    # (EV-1/VO-2: the guarantee must name the record it vouches for)
    bad = r.run(r.gj_argv() + [
        "attest", eid[:12], "--attestor", "verifier",
        "--guarantee", "VerificationResult", "--content", "unbound",
        "--key-file", attkey], check=False)
    assert bad.returncode != 0, f"{impl}: unbound VerificationResult accepted"
    o = obl()
    assert o.get("state") == "Required", o
    assert any("attestation-unverified" in m for m in missing()), o

    # signed + bound to the actual VerificationRecord -> Satisfied
    bound = attest_and_verify("VerificationResult", verification=vr[:12],
                              content="vouches for this run")
    o = obl()
    assert o.get("state") == "Satisfied", o
    assert o.get("evidence") == [eid]
    # the bound chain also lifts the capsule's own standing to Attested
    assert r.gj_json("evidence", eid[:12])["state"] == "Attested"
    yield r, "obligation-bound", \
        {"hist_contains": ["Attestation", "AttestationVerification"]}

    # a successor requirement whose expected_result is free text that
    # cannot be evaluated against the canonical result rejects the same
    # passing run — "must report catastrophic failure" is not an exact
    # match or a recognized whole-value alias (VO-1/R2)
    req2 = r.gj_json(
        "requirement", "--expected-behavior", "smoke must pass v2",
        "--scope-json", '{"state":"Declared","conditions":[]}',
        "--templates-json", tpls("must report catastrophic failure"),
        "--previous", req[:12])["requirement"]
    rep2 = r.gj_json("evidence-replay", eid[:12],
                     "--requirement", req2[:12], "--template", "smoke")
    assert rep2["result"] == "pass"
    v = r.why_py()["verification"]
    o2 = [o for o in v["obligations"]
          if o.get("requirement") == req2]
    assert o2 and o2[0]["state"] == "Required", v["obligations"]
    assert any("expected-result-unevaluable" in m
               for m in o2[0].get("missing", [])), o2[0]
    yield r, "expected-result", {}


def scenario_rewrite_trace(impl="py"):
    """N2: rewrite-aware why — the selected anchor's confirmed mapping
    walk separates direct links from inherited provenance, reaches a
    squash-absorbed change's rationale, and keeps an undone version's
    judgments out of the current conclusion."""
    r = Repo(impl)
    # J_A on the init change @=A
    ja = r.decide_confirm("approach A pre-squash", "claim-A", "Accept")
    # second change B on top, with its own judgment
    r.run(["jj", "new", "-m", "B"], check=True)
    b_change = r.run(["jj", "log", "-r", "@", "--no-graph",
                      "-T", "change_id"], check=True).stdout.strip()
    r.write("b.py", "b = 1\n")
    r.snapshot()
    jb = r.decide_confirm("approach B absorbed", "claim-B", "Accept")
    wb = r.gj_json("why", b_change)
    b_anchor = wb["realization_trace"]["anchor"]
    # back to A and squash B into it (B is emptied -> abandoned)
    r.run(["jj", "edit", r.change], check=True)
    r.run(["jj", "squash", "--from", b_change, "--into", "@",
           "-m", "squashed"], check=True)
    r.gj_json("observe")          # pin A_sq at the squash op
    wa = r.gj_json("why", r.change)
    a_sq_anchor = wa["realization_trace"]["anchor"]
    # a judgment realized ON the squashed version — this anchor is the
    # one the coming undo will cancel
    jsq = r.decide_confirm("squashed-version judgment", "claim-SQ",
                           "Accept")
    # the squashed version's judgment attacks J_a — after the undo it
    # must be excluded from the dialectic fixpoint, not keep defeating
    # J_a through its dead anchor (N2-R4)
    r.defeats(jsq, ja)
    # explicit cross-change correspondence: B's anchor flowed into A_sq
    r.gj_json("rewrite", "--kind", "Squash",
              "--from", b_anchor, "--to", a_sq_anchor,
              "--note", "B absorbed into A")

    # --- checkpoint 1: squashed version is current ---
    w1 = r.why_py()
    jids = {j["judgment"] for j in w1["decision"]["judgments"]}
    assert {ja, jb, jsq} <= jids, \
        f"{impl}: squash trace lost judgments: {jids}"
    tr = w1["realization_trace"]
    # B's judgment must be reachable through the cross-change mapping
    # and classified inherited, not direct
    assert tr["inherited"], \
        f"{impl}: no inherited links after squash: {tr}"
    jb_real = next(j for j in w1["decision"]["judgments"]
                   if j["judgment"] == jb)
    assert jb_real["realization"]["anchor"] == b_anchor, \
        f"{impl}: B judgment not anchored on B anchor: {jb_real}"
    # N2-R5: B's judgment must carry a link-level entry classified
    # inherited with the rewrite path, and that exact link id must be
    # pinned in realization_trace.inherited
    jbl = [l for l in jb_real["realization"]["links"]
           if l["anchor"] == b_anchor]
    assert jbl and jbl[0]["class"] == "inherited" \
        and jbl[0].get("via"), \
        f"{impl}: B link not classified inherited with via: {jbl}"
    assert jbl[0]["link"] in tr["inherited"], \
        f"{impl}: inherited link id not pinned in trace: {tr['inherited']}"
    # via_rewrite is derived from the per-link classes: judgments whose
    # links are inherited report True, the squashed-version judgment
    # realized directly on the selected anchor reports False
    jby_id = {j["judgment"]: j for j in w1["decision"]["judgments"]}
    assert jby_id[jb]["realization"]["via_rewrite"] is True, \
        f"{impl}: inherited judgment via_rewrite not True"
    assert jby_id[jsq]["realization"]["via_rewrite"] is False, \
        f"{impl}: direct judgment via_rewrite not False"
    assert jby_id[ja]["realization"]["via_rewrite"] is True, \
        f"{impl}: pre-squash judgment should inherit via squash"
    yield r, "squashed", {"hist_contains": ["RewriteRecord"]}

    # --- undo the squash: the squashed version is cancelled ---
    r.run(["jj", "undo"], check=True)
    w2 = r.why_py()
    jids2 = {j["judgment"] for j in w2["decision"]["judgments"]}
    assert jsq not in jids2, \
        f"{impl}: undone version's judgment mixed into conclusion"
    assert jb not in jids2, \
        f"{impl}: undone merge's rationale leaked after undo"
    assert ja in jids2, \
        f"{impl}: pre-squash rationale not inherited through undo"
    tr2 = w2["realization_trace"]
    codes = [m["code"] for m in tr2["missing"]]
    assert "anchor-undone" in codes or "provenance-unproven" in codes, \
        f"{impl}: undone anchors not reported missing: {tr2['missing']}"
    # the excluded squashed-version judgment must be listed with its
    # reason — it is kept out of the conclusion AND the dialectic
    # fixpoint, so J_a's defeat edge from jsq cannot fire (N2-R4/R5)
    exc2 = {e["judgment"]: e["reason"]
            for e in tr2.get("excluded", [])}
    assert jsq in exc2, \
        f"{impl}: undone judgment missing from excluded: {tr2}"
    # N2-R6: confirmed judgments excluded only via provenance-unproven
    # could have changed the conclusion — Resolved downgrades to Unknown
    yield r, "undone", {"state": "Unknown"}

    # --- multi-version undo: the restore source is identified by
    # commit equality, not op adjacency (N2-R2). Two commits forward,
    # one undo back — jj restores the exact prior commit id, so the
    # restored version pairs with its earlier same-commit anchor and
    # provenance is NOT unknown.
    r.write("mv1.txt", "one\n")
    r.snapshot()
    # same claim/conclusion as J_a so the verdict set stays singular
    jm1 = r.decide_confirm("mid version one", "claim-A", "Accept")
    r.write("mv2.txt", "two\n")
    r.snapshot()
    jm2 = r.decide_confirm("mid version two", "claim-M2", "Accept")
    r.run(["jj", "undo"], check=True)
    w3 = r.why_py()
    jids3 = {j["judgment"] for j in w3["decision"]["judgments"]}
    assert jm1 in jids3, \
        f"{impl}: restored version's judgment lost: {jids3}"
    assert jm2 not in jids3, \
        f"{impl}: undone-away version's judgment leaked: {jids3}"
    exc3 = {e["judgment"]: e["reason"]
            for e in w3["realization_trace"]["excluded"]}
    assert exc3.get(jm2) == "anchor-undone", \
        f"{impl}: multi-undo exclusion wrong: {exc3}"
    codes3 = [m["code"] for m in w3["realization_trace"]["missing"]]
    assert "undo-restore-unknown" not in codes3, \
        f"{impl}: commit-equal restore misreported unknown: {codes3}"
    yield r, "multi-undo", {"state": "Unknown"}


def scenario_rewrite_gating(impl="py"):
    """N2-R1/R4: rewrite provenance is built ONLY from explicit
    RewriteMapping entries whose endpoints are visible ChangeAnchors.
    A record with empty mappings, or a part-scoped mapping, creates no
    edge — the nominally-connected foreign anchors stay unproven, their
    judgments are excluded, and they cannot enter the dialectic
    fixpoint through Defeats edges."""
    r = Repo(impl)
    ja = r.decide_confirm("use A", "claim-A", "Accept")
    a_anchor = r.gj_json("why", r.change)["realization_trace"]["anchor"]

    # change B with its own confirmed judgment
    r.run(["jj", "new", "-m", "B"], check=True)
    b_change = r.run(["jj", "log", "-r", "@", "--no-graph",
                      "-T", "change_id"], check=True).stdout.strip()
    r.write("b.py", "b = 1\n")
    r.snapshot()
    jxb = r.decide_confirm("use B", "claim-B", "Reject")
    b_anchor = r.gj_json("why", b_change)["realization_trace"]["anchor"]

    # change C likewise
    r.run(["jj", "new", "-m", "C"], check=True)
    c_change = r.run(["jj", "log", "-r", "@", "--no-graph",
                      "-T", "change_id"], check=True).stdout.strip()
    r.write("c.py", "c = 1\n")
    r.snapshot()
    jxc = r.decide_confirm("use C", "claim-C", "Reject")
    c_anchor = r.gj_json("why", c_change)["realization_trace"]["anchor"]

    # crafted RewriteRecords: they NOMINALLY connect A's anchor to B/C
    # anchors, but carry no usable mapping — empty mappings, and a
    # part-scoped mapping whose part membership cannot be confirmed.
    # sources/destinations are independent sets: positions do not pair.
    _, ap = _payload_of(r, a_anchor, "ChangeAnchor")
    op = ap.get("operation", "")
    _, bp = _payload_of(r, b_anchor, "ChangeAnchor")
    bop = bp.get("operation", "")
    _, cp = _payload_of(r, c_anchor, "ChangeAnchor")
    cop = cp.get("operation", "")
    prov = "0" * 64
    _publish_raw(
        r,
        # well-formed record (distinct before/after) whose EMPTY
        # mappings yield no edges and no record-level diagnostic
        ("rw-empty", "RewriteRecord",
         {"kind": "Amend", "before": op, "after": bop,
          "sources": [a_anchor], "destinations": [b_anchor],
          "mappings": [], "provenance": prov}),
        # well-formed record whose only mapping is part-scoped
        ("rw-part", "RewriteRecord",
         {"kind": "Amend", "before": op, "after": cop,
          "sources": [a_anchor], "destinations": [c_anchor],
          "mappings": [{"source": a_anchor, "destination": c_anchor,
                        "source_part": "left",
                        "destination_part": "right"}],
          "provenance": prov}),
    )

    # MALFORMED explicit mappings (N2-R3): each record nominally
    # connects A's anchor toward B's, but fails exactly one validation
    # — endpoint membership, operation coordinates, the kind's
    # cross-change constraint, or the anchor->snapshot reference.
    # None may become a traversable edge.
    from gj import records as _records
    snap_p = _records.mk(
        "RealizationSnapshot", change=b_change, operation="op-mismatch",
        commit="0" * 40, tree="0" * 40, captured_by="local",
        captured_at=0)
    snap_bad = _records.oid("RealizationSnapshot", snap_p)
    anch_p = _records.mk(
        "ChangeAnchor", change=b_change, operation="op-anchor",
        snapshot=snap_bad)
    bad_anchor = _records.oid("ChangeAnchor", anch_p)
    _publish_raw(
        r,
        ("snap-bad", "RealizationSnapshot", snap_p),
        ("anchor-bad", "ChangeAnchor", anch_p),
        # mapping destination is not a member of destinations (coords
        # are valid for the declared endpoints so ONLY membership fails)
        ("rw-xmember", "RewriteRecord",
         {"kind": "Squash", "before": op, "after": cop,
          "sources": [a_anchor], "destinations": [c_anchor],
          "mappings": [{"source": a_anchor, "destination": b_anchor}],
          "provenance": prov}),
        # before/after coordinates name no endpoint anchor operation
        ("rw-xcoord", "RewriteRecord",
         {"kind": "Squash", "before": "0" * 64, "after": bop,
          "sources": [a_anchor], "destinations": [b_anchor],
          "mappings": [{"source": a_anchor, "destination": b_anchor}],
          "provenance": prov}),
        # Amend may not map across changes (only Squash/Split may)
        ("rw-xkind", "RewriteRecord",
         {"kind": "Amend", "before": op, "after": bop,
          "sources": [a_anchor], "destinations": [b_anchor],
          "mappings": [{"source": a_anchor, "destination": b_anchor}],
          "provenance": prov}),
        # destination anchor's snapshot disagrees on operation
        ("rw-xsnap", "RewriteRecord",
         {"kind": "Squash", "before": op, "after": "op-anchor",
          "sources": [a_anchor], "destinations": [bad_anchor],
          "mappings": [{"source": a_anchor,
                        "destination": bad_anchor}],
          "provenance": prov}),
        # N2-R4 reversed endpoints: the record declares the true
        # direction (before=op, after=bop) and both ops appear in BOTH
        # endpoint sets so set-membership alone would accept this —
        # but the mapping runs b@bop -> a@op, the SWAP of the declared
        # pair, so no edge may form and jxb must stay unproven
        ("rw-xrev", "RewriteRecord",
         {"kind": "Squash", "before": op, "after": bop,
          "sources": [a_anchor, b_anchor],
          "destinations": [a_anchor, b_anchor],
          "mappings": [{"source": b_anchor,
                        "destination": a_anchor}],
          "provenance": prov}),
        # N2-R5 record-level contract: an UNKNOWN kind and EQUAL
        # before/after coordinates are rejected at read time even
        # though every mapping endpoint would otherwise validate —
        # the issuance contract (cmd_rewrite) is enforced on read
        ("rw-badkind", "RewriteRecord",
         {"kind": "Meld", "before": op, "after": bop,
          "sources": [a_anchor], "destinations": [b_anchor],
          "mappings": [{"source": a_anchor, "destination": b_anchor}],
          "provenance": prov}),
        ("rw-badeq", "RewriteRecord",
         {"kind": "Squash", "before": op, "after": op,
          "sources": [a_anchor], "destinations": [b_anchor],
          "mappings": [{"source": a_anchor, "destination": b_anchor}],
          "provenance": prov}),
    )

    # both foreign judgments attack J_a — without the exclusion they
    # would enter the dialectic set via these Defeats edges and defeat
    # the only selected verdict (N2-R4)
    r.defeats(jxb, ja)
    r.defeats(jxc, ja)

    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert ja in jids, f"{impl}: J_a lost: {jids}"
    assert jxb not in jids and jxc not in jids, \
        f"{impl}: foreign judgments displayed: {jids}"
    # N2-R6: the unproven attackers are CONFIRMED, so their exclusion
    # downgrades the summary — but they still cannot fire their Defeats
    # edges, so J_a remains in the conclusion
    assert w["decision"]["state"] == "Unknown", \
        f"{impl}: unproven attackers defeated J_a or failed to " \
        f"downgrade: {w['decision']['state']}"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jxb) == "provenance-unproven" \
        and exc.get(jxc) == "provenance-unproven", \
        f"{impl}: gating exclusions wrong: {exc}"
    # N2-R5: the two record-level-malformed records are diagnosed and
    # yield no edges; the well-formed empty/part records produce no
    # record-level diagnostic
    inv = [m for m in w["realization_trace"]["missing"]
           if m["code"] == "rewrite-record-invalid"]
    assert len(inv) == 2, \
        f"{impl}: malformed-record diagnostics wrong: {inv}"
    assert all(a_anchor in (m.get("related") or []) for m in inv), \
        f"{impl}: malformed-record diagnostics lack anchor: {inv}"

    # N2-R4 issuance contract: `gj rewrite` rejects mappings whose
    # pairs do not share one (before, after) coordinate, and rejects
    # direction the op graph cannot order (later op -> earlier op)
    p = r.run(r.gj_argv() + ["rewrite", "--kind", "Squash",
                             "--from", a_anchor, "--from", c_anchor,
                             "--to", b_anchor, "--to", c_anchor],
              check=False)
    assert p.returncode != 0, \
        f"{impl}: mixed-pair rewrite accepted: {p.stdout}{p.stderr}"
    p = r.run(r.gj_argv() + ["rewrite", "--kind", "Squash",
                             "--from", c_anchor, "--to", a_anchor],
              check=False)
    assert p.returncode != 0, \
        f"{impl}: reversed-direction rewrite accepted: {p.stdout}{p.stderr}"
    yield r, "gating", {"state": "Unknown"}


def scenario_restore_unknown(impl="py"):
    """N2-R3: an undo whose restored commit was NEVER observed before
    the undo cannot borrow a LATER same-commit re-observation as its
    restore source — ledger publish ancestry, not commit equality,
    decides. Without the pre-undo partner the restored version's
    provenance stays unknown and the verdict cannot be Resolved."""
    r = Repo(impl)
    # commit C1 with NO gj observation — no anchor exists for it yet
    r.write("u1.txt", "one\n")
    r.snapshot()                       # jj st -> C1
    # move to C2 and observe: only the C2 anchor is recorded
    r.write("u2.txt", "two\n")
    r.snapshot()                       # jj st -> C2
    r.decide_confirm("version two judgment", "claim-U2", "Accept")
    # undo back to C1 — the restored version has no pre-undo anchor
    r.run(["jj", "undo"], check=True)
    r.gj("observe")                    # undo anchor + Undo record
    # a SECOND observation of the restored commit at a later jj op:
    # an unrelated change keeps this change's commit at C1, so the
    # sync publishes another same-commit anchor AFTER the undo record
    r.run(["jj", "new", "-m", "unrelated"], check=True)
    r.gj("observe", "--rev", r.change)
    # a judgment on the restored version would read Resolved if the
    # later anchor could pose as the restore source
    r.decide_confirm("restored version judgment", "claim-U1", "Accept")
    w = r.why_py()
    codes = [m["code"] for m in w["realization_trace"]["missing"]]
    assert "undo-restore-unknown" in codes, \
        f"{impl}: late re-observation satisfied restore check: {codes}"

    # N2-R4 delayed publish: a same-commit anchor published BEFORE a
    # later-crafted Undo record is still not a restore source —
    # ledger publish order is not jj op order. The crafted record
    # maps the undo-op anchor onto the post-undo re-observation
    # anchor with valid coordinates but no restore_source.
    v_anchor = r.gj_json("why", r.change)["realization_trace"]["anchor"]
    objs2 = _all_objects(r)
    info = {}
    for oid, (rt, p) in objs2.items():
        if rt == "ChangeAnchor" and p.get("change") == r.change:
            sp = objs2.get(p.get("snapshot"))
            c = sp[1].get("commit") \
                if sp and sp[0] == "RealizationSnapshot" else None
            info[oid] = (p.get("operation"), c)
    u_anchor = next(
        o for o in info
        if o != v_anchor and info[o][1] == info[v_anchor][1])
    # N2-R5: name a restore_source anchor that is published only AFTER
    # this record — commit equality alone must not satisfy the check;
    # the partner had to exist at the record's publish revision
    from gj import records as _records
    v_snap = None
    for _o, (rt, p) in objs2.items():
        if rt == "ChangeAnchor" and _o == v_anchor:
            v_snap = objs2[p["snapshot"]][1]
    assert v_snap, f"{impl}: v_anchor snapshot not found"
    x_snap = dict(v_snap)
    x_snap["operation"] = "op-late-x"
    x_snap_oid = _records.oid("RealizationSnapshot", x_snap)
    x_anchor = _records.mk("ChangeAnchor", change=r.change,
                           operation="op-late-x", snapshot=x_snap_oid)
    x_oid = _records.oid("ChangeAnchor", x_anchor)
    _publish_raw(
        r,
        ("undo-delayed", "RewriteRecord",
         {"kind": "Undo", "before": info[u_anchor][0],
          "after": info[v_anchor][0],
          "sources": [u_anchor], "destinations": [v_anchor],
          "mappings": [{"source": u_anchor,
                        "destination": v_anchor}],
          "provenance": "0" * 64,
          "restore_source": x_oid}),
    )
    # the named partner arrives only now — same change, same commit,
    # well-formed snapshot coords, but too late to have been the
    # issuance-time restore source
    _publish_raw(
        r,
        ("snap-late", "RealizationSnapshot", x_snap),
        ("anchor-late", "ChangeAnchor", x_anchor),
    )
    w = r.why_py()
    ru = [m for m in w["realization_trace"]["missing"]
          if m["code"] == "undo-restore-unknown"]
    assert any(v_anchor in (m.get("related") or []) for m in ru), \
        f"{impl}: delayed-publish partner satisfied restore check: {ru}"
    yield r, "restore-unknown", {"state": "Unknown"}


def scenario_restore_walk(impl="py"):
    """N2-R6: edit -> undo -> re-edit. The provenance walk must follow
    the Undo record's VALIDATED restore_source, so the post-restore
    edit still reaches the ORIGINAL version's judgments through the
    restored anchor — while the undone version's judgments stay
    excluded."""
    r = Repo(impl)
    r.write("w.txt", "v1\n")
    r.snapshot()
    ja = r.decide_confirm("version A judgment", "claim-A1", "Accept")
    r.write("w.txt", "v2\n")
    r.snapshot()
    jb = r.decide_confirm("version B judgment", "claim-B1", "Reject")
    r.run(["jj", "undo"], check=True)
    r.gj("observe")                    # restored-A anchor + Undo record
    r.write("w.txt", "v3\n")
    r.snapshot()
    r.gj("observe")                    # C anchor + Amend restored-A->C
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert ja in jids, \
        f"{impl}: original judgment lost after undo+re-edit: {jids}"
    assert jb not in jids, \
        f"{impl}: undone judgment still shown: {jids}"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jb) == "anchor-undone", \
        f"{impl}: undone exclusion wrong: {exc}"
    ja_j = next(j for j in w["decision"]["judgments"]
                if j["judgment"] == ja)
    assert any(l.get("class") == "inherited"
               for l in ja_j["realization"]["links"]), \
        f"{impl}: original judgment not inherited: {ja_j}"
    yield r, "restore-walk", {"state": "Resolved"}


def scenario_unproven_downgrade(impl="py"):
    """N2-R6: a CONFIRMED judgment realized only on an anchor whose
    provenance is unproven could have changed the conclusion — the
    summary must be Unknown, not Resolved. The unproven anchor itself
    carries no judgment and would not downgrade on its own."""
    r = Repo(impl)
    r.write("u.txt", "one\n")
    r.snapshot()
    jb = r.decide_confirm("old version claim", "claim-OLD", "Reject")
    objs = _all_objects(r)
    # clone the confirmed judgment under a new id and realize it ONLY
    # on a crafted anchor of this change that no rewrite record can
    # reach — its provenance is unproven
    jb_p = None
    link_p = None
    for oid, (rt, p) in objs.items():
        if rt == "Judgment" and oid == jb:
            jb_p = dict(p)
        if rt == "RealizationLink" and p.get("judgment") == jb:
            link_p = dict(p)
    assert jb_p and link_p, f"{impl}: judgment/link payload missing"
    from gj import records as _records
    jb_p["reason"] = dict(jb_p.get("reason") or {})
    jb_p["reason"]["summary"] = "old version claim (unproven copy)"
    # N2-R13: "confirmed" is publish-time verified — the clone must
    # carry a canonical evaluation_cut sealed by THIS transaction's
    # single ContextSnapshot (reusing jb's AuthorityRef, whose grant
    # is still valid at this publish parent)
    head_now = r.ledger_py()[0]
    ctx_head = next(p for _, (t, p) in _all_objects(r).items()
                    if t == "ContextSnapshot")
    ruleset = ctx_head.get("ruleset")
    ctx_cl = _records.mk(
        "ContextSnapshot", as_of_revision=head_now,
        operation="clone-op", ruleset=ruleset,
        observations_commit="0" * 64, observations=[],
        inventory=[], evidence_inputs=[])
    ctx_cl_oid = _records.oid("ContextSnapshot", ctx_cl)
    jb_p["evaluation_cut"] = _records.mk(
        "CutRef", ledger_revision=head_now, operation="clone-op",
        context=ctx_cl_oid, ruleset=ruleset)
    jb2 = _records.oid("Judgment", jb_p)
    snap_p = _records.mk(
        "RealizationSnapshot", change=r.change, operation="op-old-x",
        commit="0" * 40, tree="0" * 40, captured_by="local",
        captured_at=0)
    snap_oid = _records.oid("RealizationSnapshot", snap_p)
    anch_p = _records.mk("ChangeAnchor", change=r.change,
                         operation="op-old-x", snapshot=snap_oid)
    old_anchor = _records.oid("ChangeAnchor", anch_p)
    link2 = dict(link_p)
    link2["judgment"] = jb2
    link2["anchor"] = old_anchor
    _publish_raw(
        r,
        ("ctx-clone", "ContextSnapshot", ctx_cl),
        ("judg-clone", "Judgment", jb_p),
        ("snap-old", "RealizationSnapshot", snap_p),
        ("anchor-old", "ChangeAnchor", anch_p),
        ("link-clone", "RealizationLink", link2),
    )
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jb in jids, f"{impl}: base judgment lost: {jids}"
    assert jb2 not in jids, \
        f"{impl}: unproven judgment shown: {jids}"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jb2) == "provenance-unproven", \
        f"{impl}: clone exclusion wrong: {exc}"
    assert w["decision"]["state"] == "Unknown", \
        f"{impl}: unproven judgment did not downgrade: " \
        f"{w['decision']['state']}"
    yield r, "unproven-downgrade", {"state": "Unknown"}


def scenario_link_retraction(impl="py"):
    """N2-R3/R5/R6: a LinkRetraction only counts when its confirmation
    establishes RetractLink authority — a forged ConfirmEdge
    confirmation is inert and the link stays live. A valid retraction
    of the ATTACKER's sole link excludes it from the dialectic
    fixpoint, so the defeated target becomes `in` again; retracting
    the target's own link removes it from the conclusion entirely.
    A cut sealed BEFORE the retractions keeps every original link."""
    r = Repo(impl)
    ja = r.decide_confirm("use A", "claim-A", "Accept")
    jb = r.decide_confirm("prefer B", "claim-B", "Reject")
    r.defeats(jb, ja)
    # marker judgment seals a cut that already contains both links and
    # the defeats edge, but precedes every retraction
    jm = r.decide_confirm("cut marker", "claim-M", "Accept")
    # capture the marker's evaluation_cut by judgment reason
    objs = _all_objects(r)
    marker_cut = None
    for oid, (rt, p) in objs.items():
        if rt == "Judgment" and (p.get("reason") or {}).get(
                "summary") == "cut marker":
            marker_cut = p.get("evaluation_cut")
    assert marker_cut, f"{impl}: marker cut not found"
    r.write("cut_pre.json", json.dumps(marker_cut))

    # the links realizing ja and jb, plus an EdgeConfirmation to reuse
    w0 = r.why_py()
    jmap = {j["judgment"]: j for j in w0["decision"]["judgments"]}
    link_a = jmap[ja]["realization"]["links"][0]["link"]
    link_b = jmap[jb]["realization"]["links"][0]["link"]
    edge_conf = None
    for _oid, (rt, p) in objs.items():
        if rt == "Defeats":
            edge_conf = p.get("confirmation")
    assert edge_conf, f"{impl}: no Defeats confirmation to reuse"
    # canonical form (Surv IR): confirmation IS the AuthorityRef
    # {principal, grant, operation} and evaluation_cut is a top-level
    # CutRef — a nested EdgeConfirmation-shaped record is inert
    from gj import records as _records
    edge_auth = edge_conf["authority"]
    actor_p = edge_auth["principal"]
    grant_g = edge_auth["grant"]

    def authref(operation, grant=None):
        return _records.mk(
            "AuthorityRef", principal=actor_p,
            grant=grant or grant_g, operation=operation)

    def retract(link, aref, label):
        # N2-R4/R5: authority is evaluated at PUBLISH time — the
        # top-level evaluation_cut must name the ledger head the
        # retraction is published on top of (its parent revision)
        sys.path.insert(0, ROOT)
        from gj.store import Ledger
        head = Ledger.find(r.tmp).head()
        _publish_raw(
            r,
            (label, "LinkRetraction",
             {"link": link, "reason": "withdrawn by author",
              "confirmation": aref,
              "evaluation_cut": {**marker_cut,
                                 "ledger_revision": head}}),
        )

    # wrong authority: a ConfirmEdge AuthorityRef does NOT establish
    # RetractLink — the retraction is inert and jb keeps defeating ja
    # (its evaluation_cut is valid, so ONLY the authority fails)
    retract(link_b, authref("ConfirmEdge"), "retract-bad")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jb in jids, f"{impl}: inert retraction hid the judgment"
    ja_ext = next(j for j in w["decision"]["judgments"]
                  if j["judgment"] == ja).get("extension")
    assert ja_ext == "out", \
        f"{impl}: forged retraction freed the defeated target: {ja_ext}"

    # N2-R4: a grant first published AFTER the retraction cannot
    # retroactively validate it — authority must be visible at the
    # retraction's publish revision
    link_m = jmap[jm]["realization"]["links"][0]["link"]
    genesis_p = None
    for oid, (rt, p) in _all_objects(r).items():
        if rt == "Authority" and oid == edge_auth["grant"]:
            genesis_p = p
    assert genesis_p, f"{impl}: genesis Authority not found"
    future_p = dict(genesis_p)
    future_p["parent_grant"] = edge_auth["grant"]
    future_oid = _records.oid("Authority", future_p)
    retract(link_m, authref("RetractLink", grant=future_oid),
            "retract-future-grant")
    # the grant arrives only now — well-formed and rooted, but too late
    _publish_raw(r, ("grant-later", "Authority", future_p))
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm in jids, \
        f"{impl}: late grant retroactively retracted: {jids}"

    # valid retraction of the ATTACKER's sole link: jb is excluded as
    # link-retracted, its Defeats edge cannot fire, ja becomes `in`
    retract(link_b, authref("RetractLink"), "retract-attacker")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jb not in jids, f"{impl}: retracted attacker still shown"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jb) == "link-retracted", \
        f"{impl}: attacker exclusion reason wrong: {exc}"
    ja_ext = next(j for j in w["decision"]["judgments"]
                  if j["judgment"] == ja).get("extension")
    assert ja_ext == "in", \
        f"{impl}: target did not recover after attacker retraction"

    # valid retraction of the TARGET's own link: ja disappears too
    retract(link_a, authref("RetractLink"), "retract-target")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert ja not in jids and jb not in jids, \
        f"{impl}: retracted judgments still shown: {jids}"
    assert jm in jids, f"{impl}: unrelated judgment lost: {jids}"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(ja) == "link-retracted", \
        f"{impl}: target exclusion reason wrong: {exc}"

    # N2-R5: a grant whose scope is not whole-domain cannot be shown
    # to cover the link target — the retraction is inert
    scoped_p = dict(genesis_p)
    scoped_p["scope"] = {"state": "Declared",
                         "conditions": [{"key": "k",
                                         "equals": {"kind": "Text",
                                                    "text_value": "v"}}]}
    scoped_p["parent_grant"] = edge_auth["grant"]
    scoped_oid = _records.oid("Authority", scoped_p)
    _publish_raw(r, ("grant-scoped", "Authority", scoped_p))
    retract(link_m, authref("RetractLink", grant=scoped_oid),
            "retract-scoped")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm in jids, \
        f"{impl}: scoped grant retracted a link: {jids}"

    # N2-R5: a retraction published BEFORE its link cannot kill the
    # later-published link — the target is absent from the
    # retraction's parent view, so the retraction is inert
    new_link = dict(objs[link_m][1])
    new_link["role"] = "Test"
    new_link_oid = _records.oid("RealizationLink", new_link)
    retract(new_link_oid, authref("RetractLink"), "retract-early")
    _publish_raw(r, ("link-late", "RealizationLink", new_link))
    w = r.why_py()
    jm_j = next(j for j in w["decision"]["judgments"]
                if j["judgment"] == jm)
    live = {l["link"] for l in jm_j["realization"]["links"]}
    assert new_link_oid in live, \
        f"{impl}: early retraction killed a later link: {live}"

    # N2-R6 delegation chain: a child grant whose operations exceed
    # its parent's cannot retract — and a root that is not the genesis
    # authority is not a valid chain end either
    del_p = dict(genesis_p)
    del_p["principal"] = "delegator"
    del_p["operations"] = ["Record", "Delegate"]
    del_p["grantor"] = actor_p
    del_p["grant_cut"] = marker_cut
    del_p["parent_grant"] = edge_auth["grant"]
    del_oid = _records.oid("Authority", del_p)
    child_p = dict(genesis_p)
    child_p["principal"] = actor_p
    child_p["operations"] = ["RetractLink"]
    child_p["grantor"] = "delegator"
    child_p["grant_cut"] = marker_cut
    child_p["parent_grant"] = del_oid
    child_oid = _records.oid("Authority", child_p)
    root_p = dict(genesis_p)   # genesis SHAPE (no grantor/grant_cut/
    # parent_grant) but a DIFFERENT payload published now — not the
    # genesis revision's authority, so not a valid chain root
    root_p["operations"] = [o for o in genesis_p["operations"]
                            if o != "ReviseRuleset"]
    root_oid = _records.oid("Authority", root_p)
    _publish_raw(
        r,
        ("grant-delegator", "Authority", del_p),
        ("grant-overreach", "Authority", child_p),
        ("grant-fakeroot", "Authority", root_p),
    )
    retract(link_m, authref("RetractLink", grant=child_oid),
            "retract-overreach")
    retract(link_m, authref("RetractLink", grant=root_oid),
            "retract-fakeroot")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm in jids, \
        f"{impl}: overreaching/fake-root grant retracted: {jids}"

    # N2-R7: a delegation must be valid AT THE CHILD'S OWN publish
    # revision — checked BEFORE the genesis revoke below, since the
    # revoke would itself invalidate any later delegation. Parent and
    # child are published in ONE revision — every per-grant check
    # (grant_cut, bound Level-2 judgment, Grant change) is satisfied
    # for BOTH, so the ONLY defect is that the parent did not exist
    # before the child: the retraction is inert. A second child
    # published in a LATER revision — same payload shape but a
    # grant_cut naming the parent revision — retracts validly, which
    # pins that the ordering check itself is what rejects the first.
    sys.path.insert(0, ROOT)
    from gj.store import Ledger as _Ledger
    jm_p = None
    for oid, (rt, p) in _all_objects(r).items():
        if rt == "Judgment" and oid == jm:
            jm_p = p
    assert jm_p, f"{impl}: marker judgment payload missing"

    def grant_judgment(auth_oid, granter_oid, grantor_p, head_rid, tag):
        """The confirmed Level-2 judgment `gj grant` binds to a Grant
        AuthorityChange — target/confirmation/evaluation_cut all name
        the delegation being issued."""
        jp = dict(jm_p)
        jp["target"] = _records.subject("authority", authority=auth_oid)
        jp["level"] = "Level2"
        jp["conclusion"] = "Accept"
        jp["claim"] = _records.claim("DesignChoice", f"delegate {tag}")
        jp["reason"] = _records.reason(f"delegate {tag}")
        jp["scope"] = _records.scope_declared_empty()
        jp["premises"] = []
        jp["evidence"] = []
        jp["recorder"] = grantor_p
        jp["confirmation"] = _records.mk(
            "AuthorityRef", principal=grantor_p, grant=granter_oid,
            operation="Delegate")
        jp["acceptance"] = _records.mk(
            "Acceptance", strength="Strong", maturity="Initial",
            defeat_tolerance="Ordinary")
        jp["evaluation_cut"] = {**marker_cut,
                                "ledger_revision": head_rid}
        jp["derived_from"] = []
        jp["supersedes"] = []
        jp["dispositions"] = []
        return jp

    def grant_auth(principal_p, ops, grantor_p, parent_oid, head_rid):
        return {"principal": principal_p, "operations": ops,
                "scope": dict(genesis_p["scope"]), "grantor": grantor_p,
                "grant_cut": {**marker_cut, "ledger_revision": head_rid},
                "parent_grant": parent_oid}

    def grant_tx(auth_p, granter_oid, grantor_p, head_rid, tag):
        """(Authority, bound Judgment, AuthorityChange) triple for one
        delegation step — publish all three in ONE revision."""
        auth_oid = _records.oid("Authority", auth_p)
        jp = grant_judgment(auth_oid, granter_oid, grantor_p,
                            head_rid, tag)
        j_oid = _records.oid("Judgment", jp)
        return (auth_oid, jp, {
            "kind": "Grant", "authority": auth_oid, "judgment": j_oid,
            "recorder": grantor_p})

    head0 = _Ledger.find(r.tmp).head()
    par_p = grant_auth("lateparent", ["Delegate", "RetractLink"],
                       actor_p, edge_auth["grant"], head0)
    par_oid, par_jp, par_ch = grant_tx(
        par_p, edge_auth["grant"], actor_p, head0, "parent")
    chi_p = grant_auth(actor_p, ["RetractLink"], "lateparent",
                       par_oid, head0)
    chi_oid, chi_jp, chi_ch = grant_tx(
        chi_p, par_oid, "lateparent", head0, "child")
    _publish_raw(
        r,
        ("grant-parent", "Authority", par_p),
        ("j-parent", "Judgment", par_jp),
        ("chg-parent", "AuthorityChange", par_ch),
        ("grant-child", "Authority", chi_p),
        ("j-child", "Judgment", chi_jp),
        ("chg-child", "AuthorityChange", chi_ch),
    )
    retract(link_m, authref("RetractLink", grant=chi_oid),
            "retract-sametx")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm in jids, \
        f"{impl}: same-transaction parent grant retracted: {jids}"

    # N2-R9 negative cases, each isolating ONE defect in the bound
    # judgment while the delegation order stays correct: a REJECT
    # conclusion, and an evaluation_cut that differs from the grant's
    # own grant_cut in a non-ledger coordinate
    def publish_bad_child(tag, mutate):
        head_r = _Ledger.find(r.tmp).head()
        bp = grant_auth(actor_p, ["RetractLink"], "lateparent",
                        par_oid, head_r)
        b_oid, b_jp, _ = grant_tx(bp, par_oid, "lateparent",
                                  head_r, tag)
        mutate(b_jp)
        b_j = _records.oid("Judgment", b_jp)
        _publish_raw(
            r,
            (f"grant-{tag}", "Authority", bp),
            (f"j-{tag}", "Judgment", b_jp),
            (f"chg-{tag}", "AuthorityChange",
             {"kind": "Grant", "authority": b_oid, "judgment": b_j,
              "recorder": "lateparent"}),
        )
        return b_oid

    chi3_oid = publish_bad_child(
        "reject", lambda jp: jp.__setitem__("conclusion", "Reject"))
    retract(link_m, authref("RetractLink", grant=chi3_oid),
            "retract-reject")
    chi4_oid = publish_bad_child(
        "cutdiff",
        lambda jp: jp.__setitem__(
            "evaluation_cut",
            {**jp["evaluation_cut"], "operation": "bogus-op"}))
    retract(link_m, authref("RetractLink", grant=chi4_oid),
            "retract-cutdiff")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm in jids, \
        f"{impl}: reject/cut-mismatch grant retracted: {jids}"

    # positive control: identical child shape published one revision
    # LATER — now the parent predates it and the retraction is valid
    head1 = _Ledger.find(r.tmp).head()
    chi2_p = grant_auth(actor_p, ["RetractLink"], "lateparent",
                        par_oid, head1)
    chi2_oid, chi2_jp, chi2_ch = grant_tx(
        chi2_p, par_oid, "lateparent", head1, "child2")
    _publish_raw(
        r,
        ("grant-child2", "Authority", chi2_p),
        ("j-child2", "Judgment", chi2_jp),
        ("chg-child2", "AuthorityChange", chi2_ch),
    )
    # jm may carry several links (including ones outside the displayed
    # scope) — withdraw every visible link through the ordered
    # delegation so the exclusion is observable
    jm_links = [oid for oid, (rt, p) in _all_objects(r).items()
                if rt == "RealizationLink" and p.get("judgment") == jm]
    assert jm_links, f"{impl}: marker links missing"
    for lid in jm_links:
        retract(lid, authref("RetractLink", grant=chi2_oid),
                f"retract-ordered-{lid[:8]}")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jm not in jids, \
        f"{impl}: properly ordered delegation failed to retract"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jm) == "link-retracted", \
        f"{impl}: ordered retraction exclusion wrong: {exc}"

    # N2-R10: only VERIFIED Revoke changes enter the revocation set.
    # A bare crafted Revoke — no bound judgment — is inert and must
    # NOT stop the still-live grant from retracting later links.
    # Clone ja's confirmed judgment + link so a fresh live judgment
    # exists to observe the still-working retraction with.
    objs_now = _all_objects(r)
    ja_pl = objs_now[ja][1]
    link_a_pl = objs_now[link_a][1]
    jb3 = dict(ja_pl)
    jb3["reason"] = _records.reason("claim-A live-check")
    jb3_oid = _records.oid("Judgment", jb3)
    link3 = dict(link_a_pl)
    link3["judgment"] = jb3_oid
    link3_oid = _records.oid("RealizationLink", link3)
    _publish_raw(
        r,
        ("revoke-bad", "AuthorityChange",
         {"kind": "Revoke", "authority": edge_auth["grant"],
          "judgment": jm, "recorder": actor_p}),
        ("judg-live", "Judgment", jb3),
        ("link-live", "RealizationLink", link3),
    )
    retract(link3_oid, authref("RetractLink"), "retract-live")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jb3_oid not in jids, \
        f"{impl}: invalid revoke blocked a valid retraction"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(jb3_oid) == "link-retracted", \
        f"{impl}: live-check exclusion wrong: {exc}"

    # N2-R10 negative: a Revoke transaction whose ContextSnapshot
    # observed a DIFFERENT revision than the publish parent is not a
    # verified revocation — everything else canonical, so the
    # as_of_revision mismatch is the ONLY defect
    head_b = _Ledger.find(r.tmp).head()
    ctx_bad = _records.mk(
        "ContextSnapshot",
        as_of_revision=marker_cut["ledger_revision"],
        operation=marker_cut["operation"],
        ruleset=marker_cut["ruleset"], observations=[],
        inventory=[], evidence_inputs=[])
    ctx_bad_oid = _records.oid("ContextSnapshot", ctx_bad)
    rjb_p = dict(jm_p)
    rjb_p["target"] = _records.subject("authority", authority=par_oid)
    rjb_p["level"] = "Level2"
    rjb_p["conclusion"] = "Accept"
    rjb_p["claim"] = _records.claim("DesignChoice", "bad revoke")
    rjb_p["reason"] = _records.reason("bad revoke")
    rjb_p["scope"] = _records.scope_declared_empty()
    rjb_p["premises"] = []
    rjb_p["evidence"] = []
    rjb_p["recorder"] = actor_p
    rjb_p["confirmation"] = _records.mk(
        "AuthorityRef", principal=actor_p, grant=edge_auth["grant"],
        operation="Delegate")
    rjb_p["acceptance"] = _records.mk(
        "Acceptance", strength="Strong", maturity="Initial",
        defeat_tolerance="Ordinary")
    rjb_p["evaluation_cut"] = {
        "ledger_revision": head_b,
        "operation": marker_cut["operation"],
        "context": ctx_bad_oid,
        "ruleset": marker_cut["ruleset"]}
    rjb_p["derived_from"] = []
    rjb_p["supersedes"] = []
    rjb_p["dispositions"] = []
    rjb_oid = _records.oid("Judgment", rjb_p)
    jb5 = dict(ja_pl)
    jb5["reason"] = _records.reason("claim-A asof-check")
    jb5_oid = _records.oid("Judgment", jb5)
    link5 = dict(link_a_pl)
    link5["judgment"] = jb5_oid
    link5_oid = _records.oid("RealizationLink", link5)
    _publish_raw(
        r,
        ("ctx-revoke-bad", "ContextSnapshot", ctx_bad),
        ("j-revoke-bad", "Judgment", rjb_p),
        ("chg-revoke-bad", "AuthorityChange",
         {"kind": "Revoke", "authority": par_oid, "judgment": rjb_oid,
          "recorder": actor_p}),
        ("judg-asof", "Judgment", jb5),
        ("link-asof", "RealizationLink", link5),
    )
    retract(link5_oid, authref("RetractLink", grant=chi2_oid),
            "retract-asof")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert jb5_oid not in jids \
        and exc.get(jb5_oid) == "link-retracted", \
        f"{impl}: as_of-mismatched revoke took effect: {exc}"

    # a VALID revoke — the canonical ContextSnapshot + Accept judgment
    # + Revoke transaction `gj revoke` issues — DOES revoke par_oid:
    # retractions through its now-dead delegation chain are inert,
    # while retractions already completed stay retracted
    head_r = _Ledger.find(r.tmp).head()
    ctx_p = _records.mk(
        "ContextSnapshot", as_of_revision=head_r,
        operation=marker_cut["operation"],
        ruleset=marker_cut["ruleset"], observations=[],
        inventory=[], evidence_inputs=[])
    ctx_oid = _records.oid("ContextSnapshot", ctx_p)
    rj_p = dict(jm_p)
    rj_p["target"] = _records.subject("authority", authority=par_oid)
    rj_p["level"] = "Level2"
    rj_p["conclusion"] = "Accept"
    rj_p["claim"] = _records.claim("DesignChoice", "revoke lateparent")
    rj_p["reason"] = _records.reason("revoke lateparent")
    rj_p["scope"] = _records.scope_declared_empty()
    rj_p["premises"] = []
    rj_p["evidence"] = []
    rj_p["recorder"] = actor_p
    rj_p["confirmation"] = _records.mk(
        "AuthorityRef", principal=actor_p, grant=edge_auth["grant"],
        operation="Delegate")
    rj_p["acceptance"] = _records.mk(
        "Acceptance", strength="Strong", maturity="Initial",
        defeat_tolerance="Ordinary")
    rj_p["evaluation_cut"] = {
        "ledger_revision": head_r,
        "operation": marker_cut["operation"],
        "context": ctx_oid,
        "ruleset": marker_cut["ruleset"]}
    rj_p["derived_from"] = []
    rj_p["supersedes"] = []
    rj_p["dispositions"] = []
    rj_oid = _records.oid("Judgment", rj_p)
    _publish_raw(
        r,
        ("ctx-revoke", "ContextSnapshot", ctx_p),
        ("j-revoke", "Judgment", rj_p),
        ("chg-revoke", "AuthorityChange",
         {"kind": "Revoke", "authority": par_oid, "judgment": rj_oid,
          "recorder": actor_p}),
    )
    # post-revoke: the same link retracts through the dead chain
    # (chi2_oid descends from par_oid) — inert — but still retracts
    # through the untouched genesis grant
    jb4 = dict(ja_pl)
    jb4["reason"] = _records.reason("claim-A post-revoke")
    jb4_oid = _records.oid("Judgment", jb4)
    link4 = dict(link_a_pl)
    link4["judgment"] = jb4_oid
    link4_oid = _records.oid("RealizationLink", link4)
    _publish_raw(
        r,
        ("judg-post", "Judgment", jb4),
        ("link-post", "RealizationLink", link4),
    )
    retract(link4_oid, authref("RetractLink", grant=chi2_oid),
            "retract-post-revoke")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert jb4_oid in jids, \
        f"{impl}: revoked delegation chain still retracted"
    retract(link4_oid, authref("RetractLink"), "retract-post-ok")
    w = r.why_py()
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert jb4_oid not in jids \
        and exc.get(jb4_oid) == "link-retracted", \
        f"{impl}: live grant failed after unrelated revoke: {exc}"
    # retractions completed BEFORE the revoke stay retracted — a
    # later revocation cannot revive them
    jids = {j["judgment"] for j in w["decision"]["judgments"]}
    assert ja not in jids and jb not in jids and jm not in jids, \
        f"{impl}: revoke revived completed retractions: {jids}"
    exc = {e["judgment"]: e["reason"]
           for e in w["realization_trace"]["excluded"]}
    assert exc.get(ja) == "link-retracted" \
        and exc.get(jb) == "link-retracted" \
        and exc.get(jm) == "link-retracted", \
        f"{impl}: exclusions lost after grant revoke: {exc}"

    # fixed pre-retraction cut: no retraction is in that view, so the
    # confirmed judgments' links still realize them (the marker's own
    # judgment postdates its cut; unconfirmed candidates may also
    # appear — only the confirmed ids are pinned here)
    wc = r.gj_json("why", r.change, "--cut", "cut_pre.json")
    jc = {j["judgment"] for j in wc["decision"]["judgments"]}
    assert {ja, jb} <= jc, \
        f"{impl}: pre-retraction cut lost links: {jc}"
    # every confirmed judgment is now excluded — no clean Resolved
    yield r, "retracted", {"state": "Unknown"}


def scenario_authority_chain_gate(impl="py"):
    """N2-R11: the write path applies the SAME delegation-chain
    contract `why` does — a bare crafted Authority (well-formed shape,
    parent_grant set, but no canonical Grant tx) must NOT authorize
    `gj confirm`, while a `gj grant`-issued authority does."""
    r = Repo(impl)
    # genesis authority principal is the default actor "local"
    genesis_oid = next(
        oid for oid, (rt, p) in _all_objects(r).items()
        if rt == "Authority" and p.get("principal") == "local")
    # confirmed judgment motivating the later `gj grant`
    jseed = r.decide_confirm("seed grant motive", "claim-seed", "Accept")
    # candidate that the crafted authority will try (and fail) to confirm
    cand = r.gj_json(
        "decide", "--reason", "crafted auth attempt",
        "--claim", "claim-X", "--conclusion", "Accept")["judgment"]
    # crafted Authority: correct shape and a real parent_grant, but
    # published WITHOUT the AuthorityChange{Grant} + bound judgment tx
    from gj import records as _records
    crafted = _records.mk(
        "Authority", principal="mallory",
        operations=["ConfirmJudgment"],
        scope=_records.scope_declared_empty(), grantor="local",
        grant_cut={"ledger_revision": "0" * 64, "operation": "op",
                   "context": "c" * 64, "ruleset": "r" * 64},
        parent_grant=genesis_oid)
    _publish_raw(r, ("crafted-auth", "Authority", crafted))
    p = r.run(r.gj_argv() + ["confirm", cand[:12], "--actor", "mallory"],
              check=False)
    assert p.returncode != 0, \
        f"{impl}: crafted authority authorized confirm: {p.stdout}"
    # positive control: `gj grant` issues bob a real ConfirmJudgment
    # authority — confirm then succeeds for bob
    r.gj("grant", "--to", "bob", "--ops", "ConfirmJudgment",
         "--judgment", jseed[:12], "--token", r.token, check=True)
    cand2 = r.gj_json(
        "decide", "--reason", "real grant confirm",
        "--claim", "claim-Y", "--conclusion", "Accept")["judgment"]
    out = r.gj_json("confirm", cand2[:12], "--actor", "bob")
    assert out.get("judgment"), \
        f"{impl}: grant-issued authority could not confirm: {out}"
    bob_j = out["judgment"]

    # N2-R12 control: a LATER revocation of bob's grant must not
    # unconfirm the judgment published under it (publish-time check)
    bob_auth = next(
        oid for oid, (rt, p) in _all_objects(r).items()
        if rt == "Authority" and p.get("principal") == "bob")
    r.gj("revoke", "--authority", bob_auth[:12],
         "--judgment", bob_j[:12], "--token", r.token, check=True)
    w = r.why_py()
    jb_entry = next((j for j in w["decision"]["judgments"]
                     if j["judgment"] == bob_j), None)
    assert jb_entry and jb_entry.get("confirmed"), \
        f"{impl}: later revocation unconfirmed a valid judgment"

    # N2-R12: a judgment IMPORTED with a confirmation naming the
    # crafted (chain-invalid) authority is not "confirmed" — it stays
    # a candidate and never enters the dialectic
    forged = dict(_all_objects(r)[bob_j][1])
    forged["reason"] = _records.reason("forged confirmation")
    forged["confirmation"] = _records.mk(
        "AuthorityRef", principal="mallory",
        grant=_records.oid("Authority", crafted),
        operation="ConfirmJudgment")
    forged_oid = _records.oid("Judgment", forged)
    src_link = next(
        (oid, p) for oid, (rt, p) in _all_objects(r).items()
        if rt == "RealizationLink" and p.get("judgment") == bob_j)
    forged_link = dict(src_link[1])
    forged_link["judgment"] = forged_oid
    _publish_raw(
        r,
        ("forged-judg", "Judgment", forged),
        ("forged-link", "RealizationLink", forged_link))
    w = r.why_py()
    fj = next((j for j in w["decision"]["judgments"]
               if j["judgment"] == forged_oid), None)
    assert fj is not None and not fj.get("confirmed"), \
        f"{impl}: forged confirmation counted as confirmed: {fj}"

    # N2-R14: isolate the cut check — a VALID authority ref (jseed's
    # local AuthorityRef) with a STALE evaluation_cut must still fail
    stale = dict(_all_objects(r)[jseed][1])
    stale["reason"] = _records.reason("stale cut confirmation")
    stale_oid = _records.oid("Judgment", stale)
    stale_link = dict(src_link[1])
    stale_link["judgment"] = stale_oid
    _publish_raw(
        r,
        ("stale-judg", "Judgment", stale),
        ("stale-link", "RealizationLink", stale_link))
    w = r.why_py()
    sj = next((j for j in w["decision"]["judgments"]
               if j["judgment"] == stale_oid), None)
    assert sj is not None and not sj.get("confirmed"), \
        f"{impl}: stale-cut judgment counted as confirmed: {sj}"

    # N2-R13-2: `gj confirm` replay must use the VERIFIED confirmed
    # set — a crafted descendant (derived_from the candidate, forged
    # confirmation, stale cut) must not satisfy the resend
    cand3 = r.gj_json(
        "decide", "--reason", "replay probe", "--claim", "claim-Z",
        "--conclusion", "Accept")["judgment"]
    d3 = dict(_all_objects(r)[bob_j][1])
    d3["reason"] = _records.reason("crafted replay descendant")
    d3["derived_from"] = [cand3]
    d3["confirmation"] = _records.mk(
        "AuthorityRef", principal="mallory",
        grant=_records.oid("Authority", crafted),
        operation="ConfirmJudgment")
    d3_oid = _records.oid("Judgment", d3)
    _publish_raw(r, ("d3", "Judgment", d3))
    out = r.gj_json("confirm", cand3[:12])
    assert out.get("judgment") != d3_oid \
        and not out.get("replayed"), \
        f"{impl}: crafted descendant satisfied confirm replay: {out}"

    # N2-R13-3: edge confirmations are verified the same way — a
    # Defeats edge whose EdgeConfirmation names the crafted authority
    # (canonical cut, so ONLY the authority is invalid) must not count
    # as "existing" for the resend check
    jB = r.decide_confirm("edge endpoint B", "claim-B")
    head_now = r.ledger_py()[0]
    ctx_head = next(p for _, (t, p) in _all_objects(r).items()
                    if t == "ContextSnapshot")
    ruleset = ctx_head.get("ruleset")
    ctx_bad = _records.mk(
        "ContextSnapshot", as_of_revision=head_now,
        operation="crafted-edge-op", ruleset=ruleset,
        observations_commit="0" * 64, observations=[],
        inventory=[], evidence_inputs=[])
    ctx_bad_oid = _records.oid("ContextSnapshot", ctx_bad)
    cut_bad = _records.mk(
        "CutRef", ledger_revision=head_now,
        operation="crafted-edge-op", context=ctx_bad_oid,
        ruleset=ruleset)
    edge_bad = _records.mk(
        "Defeats", **{"from": bob_j, "to": jB,
                      "confirmation": _records.mk(
                          "EdgeConfirmation",
                          guard=_records.scope_declared_empty(),
                          recorder="mallory",
                          authority=_records.mk(
                              "AuthorityRef", principal="mallory",
                              grant=_records.oid("Authority", crafted),
                              operation="ConfirmEdge"),
                          evaluation_cut=cut_bad, evidence=[])})
    _publish_raw(r, ("ctx-bad", "ContextSnapshot", ctx_bad),
                 ("edge-bad", "Defeats", edge_bad))
    out = r.defeats(bob_j, jB)
    assert out.get("defeats") not in (None, "existing"), \
        f"{impl}: invalid Defeats edge satisfied resend: {out}"

    # SE-2 (N2-R14): ConfirmEdge alone cannot confirm an edge whose
    # `from` was confirmed by someone else — dave's first attempt
    # must be rejected
    jC = r.decide_confirm("dave motive", "claim-D")
    r.gj("grant", "--to", "dave", "--ops", "ConfirmEdge",
         "--judgment", jC[:12], "--token", r.token, check=True)
    dave_edge_auth = next(
        oid for oid, (rt, p) in _all_objects(r).items()
        if rt == "Authority" and p.get("principal") == "dave"
        and "ConfirmEdge" in (p.get("operations") or []))
    p = r.run(r.gj_argv() + [
        "defeats", "--from", jB[:12], "--to", bob_j[:12],
        "--actor", "dave", "--token", r.token], check=False)
    assert p.returncode != 0, \
        f"{impl}: ConfirmEdge-only principal issued edge: {p.stdout}"
    # holding BOTH ConfirmJudgment and ConfirmEdge satisfies SE-2 —
    # dave's edge is then real, and revoking the ConfirmEdge grant
    # afterwards must NOT invalidate it (publish-time semantics):
    # the resend still reports "existing"
    r.gj("grant", "--to", "dave", "--ops", "ConfirmJudgment",
         "--judgment", jC[:12], "--token", r.token, check=True)
    r.gj("defeats", "--from", jB[:12], "--to", bob_j[:12],
         "--actor", "dave", "--token", r.token, check=True)
    r.gj("revoke", "--authority", dave_edge_auth[:12],
         "--judgment", jC[:12], "--token", r.token, check=True)
    again = r.gj_json("defeats", "--from", jB[:12], "--to", bob_j[:12],
                      "--actor", "dave")
    assert again.get("defeats") == "existing", \
        f"{impl}: revoked ConfirmEdge grant invalidated live edge: {again}"

    # N2-R15: an edge whose endpoints are NOT visible at its own
    # publish parent must stay invalid — endpoint checks run against
    # the publish-parent view, not the query-time object set. The
    # crafted judgments carry valid confirmations (same revision, so
    # they are absent from the edge's `pre` view) and no
    # RealizationLink, keeping `why` output stable; validity is
    # observed through the write path's "existing" check, which
    # shares the same verified edge set.
    head_x = r.ledger_py()[0]
    ctx_x = _records.mk(
        "ContextSnapshot", as_of_revision=head_x,
        operation="late-endpoints-op", ruleset=ruleset,
        observations_commit="0" * 64, observations=[],
        inventory=[], evidence_inputs=[])
    ctx_x_oid = _records.oid("ContextSnapshot", ctx_x)
    cut_x = _records.mk(
        "CutRef", ledger_revision=head_x,
        operation="late-endpoints-op", context=ctx_x_oid,
        ruleset=ruleset)
    jseed_p = _all_objects(r)[jseed][1]

    def _late_judgment(reason):
        p = dict(jseed_p)
        p["reason"] = _records.reason(reason)
        p["evaluation_cut"] = cut_x
        return p

    j1p = _records.oid("Judgment", _late_judgment("late endpoint attacker"))
    j2p = _records.oid("Judgment", _late_judgment("late endpoint target"))
    edge_late = _records.mk(
        "Defeats", **{"from": j1p, "to": j2p,
                      "confirmation": _records.mk(
                          "EdgeConfirmation",
                          guard=_records.scope_declared_empty(),
                          recorder="local",
                          authority=_records.mk(
                              "AuthorityRef", principal="local",
                              grant=genesis_oid,
                              operation="ConfirmEdge"),
                          evaluation_cut=cut_x, evidence=[])})
    _publish_raw(
        r,
        ("ctx-late", "ContextSnapshot", ctx_x),
        ("edge-late", "Defeats", edge_late),
        ("j1-late", "Judgment", _late_judgment("late endpoint attacker")),
        ("j2-late", "Judgment", _late_judgment("late endpoint target")))
    out = r.defeats(j1p, j2p)
    assert out.get("defeats") not in (None, "existing"), \
        f"{impl}: endpoint-late Defeats satisfied resend: {out}"
    again = r.defeats(j1p, j2p)
    assert again.get("defeats") == "existing", \
        f"{impl}: valid Defeats edge not recognized: {again}"

    yield r, "gate", {"state": "Unknown",
                      "judgment_reasons": ["seed grant motive",
                                           "real grant confirm",
                                           "forged confirmation",
                                           "stale cut confirmation",
                                           "replay probe",
                                           "edge endpoint B",
                                           "dave motive"]}


SCENARIOS = [
    scenario_conflict_resolve_cycle,
    scenario_goaltradeoff,
    scenario_overlapping_resolutions,
    scenario_premise_drift,
    scenario_detection_premise,
    scenario_edge_replay,
    scenario_rewrite_survival,
    scenario_rewrite_trace,
    scenario_rewrite_gating,
    scenario_restore_unknown,
    scenario_restore_walk,
    scenario_unproven_downgrade,
    scenario_link_retraction,
    scenario_authority_chain_gate,
    scenario_decide_from_single,
    scenario_decide_from_integrate,
    scenario_parallel_integration,
    scenario_mvp2_obligation_lifecycle,
    scenario_why_cut,
    scenario_pinned_observation,
    scenario_history_only_fallback,
    scenario_dirty_cut,
    scenario_rev_classification,
    scenario_cut_unknown_version,
    scenario_cut_observation_binding,
    scenario_history_only_impact,
    scenario_replace_ref_tree,
    scenario_mismatched_snapshot,
    scenario_bad_tree_predecessor,
    scenario_unavailable_predecessor,
    scenario_fixed_cut_object_loss,
    scenario_scoped_supersedes,
    scenario_verification_obligations,
    scenario_replay_materialization,
    scenario_env_profile,
    scenario_code_conflict,
    scenario_mvp5_jj_conflict,
    scenario_qualifies,
    scenario_overlap_scope,
    scenario_impact,
    scenario_gc_dry_run,
    scenario_gc_mutual_defeats,
    scenario_attempt,
    scenario_attestation,
    scenario_obligation_binding,
    scenario_arg_validation,
    scenario_legacy_replay_contract,
]

IMPLS = ["py", "rs"]


def main():
    only = sys.argv[1:] or None
    ok = True
    for impl in IMPLS:
        for fn in SCENARIOS:
            name = f"{fn.__name__}[{impl}]"
            if only and fn.__name__ not in only and name not in only:
                continue
            for repo, label, expected in fn(impl):
                if not check(f"{name}/{label}", repo, expected):
                    ok = False
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

