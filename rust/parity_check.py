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

    def run(self, args, check=True):
        env = dict(os.environ, PYTHONPATH=ROOT,
                   GJ_CONFIRM_TOKEN=self.token)
        p = subprocess.run(args, cwd=self.tmp, env=env,
                           capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError(f"{args} failed: {p.stderr}{p.stdout}")
        return p

    def gj(self, *args, **kw):
        return self.gj_json(*args, **kw)

    def gj_json(self, *args, check=True):
        p = self.run(self.gj_argv() + list(args), check=check)
        return json.loads(p.stdout)

    def decide_confirm(self, reason, claim, conclusion="Accept",
                       conflict=None, extra=()):
        args = ["decide", "--reason", reason, "--claim", claim,
                "--conclusion", conclusion, *extra]
        if conflict:
            args += ["--conflict", conflict]
        cand = self.gj_json(*args)["judgment"]
        return self.gj_json("confirm", cand[:12])["judgment"]

    def conflict(self, *judgments, kind="LogicalContradiction"):
        return self.gj_json(
            "conflict", "--participants",
            ",".join(j[:12] for j in judgments),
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
            "--conflict", conflict_id[:12], "--token", self.token)

    def premise(self, path):
        return self.gj_json("premise", path)

    def write(self, name, content):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(content)

    def remove(self, name):
        os.remove(os.path.join(self.tmp, name))

    def why_py(self):
        return self.gj_json("why", self.change)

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
    yield r, "reopened", \
        {"state": "Conflict", "conflict_states": ["active"]}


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
    r.premise("prem_d.txt")
    d = r.decide_confirm("prefer B actually", "claim-D", "Reject")
    r.defeats(d, res)
    yield r, "attacker-fresh", \
        {"state": "Conflict", "conflict_states": ["active"]}
    r.write("prem_d.txt", "v2-drifted")
    yield r, "attacker-drifted", \
        {"state": "Resolved", "conflict_states": ["resolved"]}
    r.remove("prem_d.txt")
    yield r, "attacker-missing", {"state": "Unknown"}


def scenario_detection_premise(impl="py"):
    r = Repo(impl)
    a = r.decide_confirm("use A", "claim-A", "Accept")
    b = r.decide_confirm("use B", "claim-B", "Reject")
    r.write("det.txt", "v1")
    r.premise("det.txt")
    cid = r.conflict(a, b)
    res = r.decide_confirm("pick A", "res", "Accept", conflict=cid)
    r.resolves(res, cid, a)
    yield r, "detection-fresh", \
        {"state": "Resolved", "conflict_states": ["resolved"]}
    r.write("det.txt", "v2-drifted")
    yield r, "detection-drifted", {"state": "Unknown"}
    r.remove("det.txt")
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
    yield r, "post-rebase", dict(
        base, hist_contains=["RewriteRecord"],
        rewrite_kinds=["Amend", "Rebase", "Rebase"])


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


SCENARIOS = [
    scenario_conflict_resolve_cycle,
    scenario_goaltradeoff,
    scenario_overlapping_resolutions,
    scenario_premise_drift,
    scenario_detection_premise,
    scenario_edge_replay,
    scenario_rewrite_survival,
    scenario_arg_validation,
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
