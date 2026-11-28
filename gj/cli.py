"""gj CLI: init / decide / observe / why (MVP).

Run as: python3 -m gj <command> ...
"""

import argparse
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile

from . import astsig, canon, jjinfo, records, signing
from .store import Ledger, LedgerError, StaleParent

VOCABULARY_VERSION = "gj-spec-1.1/ir-1"


def _actor(args):
    return args.actor or os.environ.get("GJ_ACTOR") or "local"


def _jj_root():
    try:
        out = subprocess.run(["jj", "root"], capture_output=True, text=True)
        if out.returncode == 0:
            return out.stdout.strip()
    except FileNotFoundError:
        pass
    raise LedgerError("not inside a jj repository")


def _load_json(text):
    return json.loads(text)


def cmd_init(args):
    root = _jj_root()
    ledger = Ledger.create(root)
    actor = _actor(args)
    head = ledger.head()

    # Genesis authority: grantor/grant_cut/parent_grant omitted (spec genesis
    # exception). This is the trust root for all later AuthorityRefs.
    auth_payload = records.mk(
        "Authority", principal=actor,
        operations=["Record", "ConfirmJudgment", "ConfirmEdge",
                    "RetractLink", "Delegate", "ReviseRuleset"],
        scope=records.scope_declared_empty())
    auth_id = records.oid("Authority", auth_payload)

    ruleset_payload = records.mk(
        "Ruleset", vocabulary_version=VOCABULARY_VERSION,
        derivation_version="derive_decision/1", providers=[],
        trusted_attestors=[], trusted_verifiers=[], reuse_rules=[],
        revision_authority=records.mk(
            "AuthorityRef", principal=actor, grant=auth_id,
            operation="ReviseRuleset"))
    snapshot_payload = records.mk(
        "ContextSnapshot", as_of_revision=head or "genesis",
        operation=jjinfo.current_operation(root), ruleset=records.oid("Ruleset", ruleset_payload),
        observations=[], inventory=[], evidence_inputs=[])
    manifest_payload = records.mk("PremiseManifest", status="Declared", entries=[])

    _, labels = ledger.publish([
        ("authority", "Authority", auth_payload),
        ("ruleset", "Ruleset", ruleset_payload),
        ("context", "ContextSnapshot", snapshot_payload),
        ("manifest", "PremiseManifest", manifest_payload),
    ])
    _save_cfg(ledger, Ruleset=labels["ruleset"],
              PremiseManifest=labels["manifest"], Authority=labels["authority"])
    # OS-protected confirmation token (0600) stored OUTSIDE the tracked
    # working tree: .jj/ is jj metadata and never committed. .gj/ itself is
    # ignored and untracked so ledger objects (and any legacy token) cannot
    # leak into jj history.
    repo_root = os.path.dirname(ledger.root)
    _ensure_gj_ignored(repo_root)
    token_path = _token_path(ledger)
    with open(token_path, "w") as f:
        f.write(secrets.token_hex(16) + "\n")
    os.chmod(token_path, 0o600)
    legacy = os.path.join(ledger.root, "confirm.token")
    if os.path.exists(legacy):
        os.remove(legacy)  # rotate: the tracked copy is revoked
    print(json.dumps({"ledger": ledger.root, "revision": ledger.head(),
                      "authority": labels["authority"],
                      "ruleset": labels["ruleset"],
                      "context": labels["context"],
                      "manifest": labels["manifest"]}, indent=2))


def _find_object(ledger, record_type, **match):
    """Find first visible object of record_type whose payload matches all fields."""
    for oid, (rtype, payload) in ledger.visible_objects().items():
        if rtype != record_type:
            continue
        if all(payload.get(k) == v for k, v in match.items()):
            return oid
    return None


def _ruleset_of(ledger, objs=None, rid=None):
    """Current Ruleset = the most recently published one visible at head:
    the first Ruleset in revision-walk order (newest revision first).
    Falls back to the config pointer for ledgers that predate ruleset
    revisions."""
    if objs is None:
        objs = ledger.visible_objects(rid or ledger.head())
    for oid, (rt, _) in objs.items():
        if rt == "Ruleset":
            return oid
    return _latest_of(ledger, "Ruleset")


def _latest_of(ledger, record_type):
    # Content-addressed ids are stable; the ids chosen at init/decide time are
    # kept in .gj/config.json.
    cfg_path = os.path.join(ledger.root, "config.json")
    if os.path.exists(cfg_path):
        with open(cfg_path) as f:
            cfg = json.load(f)
        return cfg.get(record_type)
    return None


def _save_cfg(ledger, **kv):
    cfg_path = os.path.join(ledger.root, "config.json")
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path) as f:
            cfg = json.load(f)
    cfg.update(kv)
    tmp = cfg_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, cfg_path)


def _parse_compared(args):
    """Return list of {label, summary, proposer, outcome, reason, milestone}."""
    items = []
    if args.compared_json:
        with open(args.compared_json) as f:
            data = _load_json(f.read())
        for c in data.get("compared", []):
            items.append({
                "label": c["label"], "summary": c.get("summary", ""),
                "proposer": c.get("proposer"), "outcome": c.get("outcome"),
                "reason": c.get("reason"), "milestone": c.get("milestone"),
                "proposal": c.get("proposal"),
            })
    for spec in args.proposal or []:
        label, _, summary = spec.partition("=")
        items.append({"label": label, "summary": summary, "proposer": None,
                      "outcome": None, "reason": None, "milestone": None,
                      "proposal": None})
    # --author LABEL=PRINCIPAL
    authors = dict(a.split("=", 1) for a in (args.author or []))
    for it in items:
        it["proposer"] = it["proposer"] or authors.get(it["label"]) or _actor(args)
    # Outcomes must be explicit (--outcome / --compared-json). The reason
    # text is explanation only; it is never parsed for 採否.
    outcomes = dict(o.split("=", 1) for o in (args.outcome or []))
    milestones = dict(m.split("=", 1) for m in (args.milestone or []))
    reasons = dict(r.split("=", 1) for r in (args.item_reason or []))
    for it in items:
        it["outcome"] = it["outcome"] or outcomes.get(it["label"])
        it["milestone"] = it["milestone"] or milestones.get(it["label"])
        it["reason"] = it["reason"] or reasons.get(it["label"]) \
            or (args.reason or "")
    missing = [it["label"] for it in items if not it["outcome"]]
    if missing:
        raise LedgerError(f"cannot determine outcome for: {', '.join(missing)} "
                          "(use --outcome LABEL=Accept|Defer|...)")
    # Labels are embedded in proposal content as "[LABEL] summary" and
    # recovered on receipt replay — restrict them to the recoverable
    # charset so the original response can always be reconstructed.
    bad = [it["label"] for it in items
           if not re.fullmatch(r"[A-Za-z0-9_-]+", it["label"] or "")]
    if bad:
        raise LedgerError(
            f"proposal labels must match [A-Za-z0-9_-]+: {bad}")
    # Labels key both the response `proposals` map and receipt replay —
    # duplicates would silently drop all but one proposal.
    seen = set()
    dups = [it["label"] for it in items
            if it["label"] in seen or seen.add(it["label"])]
    if dups:
        raise LedgerError(f"duplicate proposal labels: {sorted(set(dups))}")
    return items


def _token_path(ledger):
    """Confirmation token lives in .jj/ (untracked jj metadata), never in
    the tracked working tree. Falls back to .gj only if .jj is absent."""
    repo_root = os.path.dirname(ledger.root)
    jjdir = os.path.join(repo_root, ".jj")
    if os.path.isdir(jjdir):
        return os.path.join(jjdir, "gj-confirm.token")
    return os.path.join(ledger.root, "confirm.token")


def _ensure_gj_ignored(repo_root):
    """Keep .gj/ out of jj-tracked content: gitignore entry + untrack."""
    gi = os.path.join(repo_root, ".gitignore")
    try:
        existing = open(gi).read() if os.path.exists(gi) else ""
        if ".gj/" not in existing.splitlines():
            with open(gi, "a") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write(".gj/\n")
    except OSError:
        pass
    try:
        subprocess.run(["jj", "file", "untrack", ".gj"],
                       cwd=repo_root, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def _require_token(ledger, args):
    """OS-protected confirmation path: the token lives outside the tracked
    tree (mode 0600), so only the local ledger owner can seal writes.
    A legacy tracked .gj/confirm.token is rotated: a fresh token is issued
    at the protected path and the tracked copy removed, so the exposed
    value stops working."""
    token_path = _token_path(ledger)
    legacy = os.path.join(ledger.root, "confirm.token")
    if not os.path.exists(token_path) and os.path.exists(legacy):
        with open(token_path, "w") as f:
            f.write(secrets.token_hex(16) + "\n")
        os.chmod(token_path, 0o600)
        os.remove(legacy)
    try:
        with open(token_path) as f:
            expected_token = f.read().strip()
    except OSError:
        raise LedgerError("no confirm token found (run `gj init`)")
    provided = args.token or os.environ.get("GJ_CONFIRM_TOKEN") or ""
    if not hmac.compare_digest(provided, expected_token):
        raise LedgerError(
            "invalid or missing confirmation token "
            "(--token or GJ_CONFIRM_TOKEN)")


def _authority_view(ledger, rid, objs):
    """Publish-time authority context at `rid`: revision chain, first
    publish indices, verified revocations and genesis authorities —
    shared by `_authority_for` and the retraction/revoke validators
    (N2-R10)."""
    revs = _revision_chain(ledger, rid)
    genesis_auths = set()
    if revs:
        for o in revs[0][1]:
            if ledger.get_object(o)[0] == "Authority":
                genesis_auths.add(o)
    pub_idx = _pub_index(revs)
    verified_rev = _verified_revocations(objs, revs, pub_idx,
                                         genesis_auths)
    return revs, pub_idx, verified_rev, genesis_auths


def _verified_revoked_set(ledger, rid, objs):
    """AuthorityIds revoked by VERIFIED Revoke changes visible at
    `rid` — the same publish-time-validated view `why` applies
    (N2-R10), shared with the write path so a bare crafted Revoke
    cannot block legitimate grant/revoke operations."""
    _revs, _pub_idx, verified_rev, _genesis = \
        _authority_view(ledger, rid, objs)
    return set(verified_rev)


def _authority_for(ledger, actor, operation, rid=None):
    """Find a visible Authority record granting `operation` to `actor`
    whose delegation chain is VALID at `rid` — legitimately issued,
    unrevoked ancestors, terminating at a genesis authority (SE-1/2,
    N2-R10: the same contract `why` applies to retraction grants, so
    an imported malformed grant cannot authorize writes that `why`
    would later refuse). Returns the AuthorityId or None."""
    if rid is None:
        rid = ledger.head()
    objs = ledger.visible_objects(rid)
    revs, pub_idx, verified_rev, genesis_auths = \
        _authority_view(ledger, rid, objs)
    auths = {oid: p for oid, (rt, p) in objs.items() if rt == "Authority"}

    for oid, p in auths.items():
        if p.get("principal") == actor \
                and operation in _str_list(p.get("operations")) \
                and _delegation_chain_valid(
                    objs, oid, revs, pub_idx, verified_rev,
                    genesis_auths):
            return oid
    return None


def _receipt_lookup(ledger, source, event_id):
    """Find a published IngestReceipt for (source, event_id) — the durable,
    revision-chained idempotency record (spec ID-5). Returns (oid, payload)."""
    head = ledger.head()
    if head is None:
        return None
    for oid, (rt, p) in ledger.visible_objects(head).items():
        if rt == "IngestReceipt" and p.get("source") == source \
                and p.get("event_id") == event_id:
            return oid, p
    return None


def _revision_containing(ledger, oid):
    """Walk the revision chain from HEAD to find the revision whose record
    set contains oid."""
    cur = ledger.head()
    while cur is not None:
        rtype, payload = ledger.get_object(cur)
        if rtype == "Revision" and oid in (payload.get("records") or []):
            return cur
        cur = payload.get("parent")
    return None


def _replay_response(ledger, receipt_oid, receipt):
    """Reconstruct the original decide response from an IngestReceipt so a
    resend returns the same shape whether or not the file cache survived."""
    result_ids = receipt.get("result_ids") or []
    jid = result_ids[0] if result_ids else None
    head = ledger.head()
    objs = ledger.visible_objects(head) if head else {}
    out = {"replayed": True, "via": "ledger-receipt",
           "judgment": jid,
           "revision": _revision_containing(ledger, receipt_oid)}
    if jid in objs:
        j = objs[jid][1]
        target = j.get("target") or {}
        anchor = target.get("anchor")
        out["anchor"] = anchor
        proposals = {}
        # proposal_labels (N2-R22) persists the input label -> ProposalId
        # map so replay matches the first response even when the input
        # label differs from the proposal's own content label; receipts
        # written before the field fall back to content labels.
        stored = receipt.get("proposal_labels")
        if isinstance(stored, list) and stored:
            for entry in stored:
                label, sep, pid = str(entry).partition("=")
                if sep:
                    proposals[label] = pid
        else:
            for d in j.get("dispositions", []):
                pid = d.get("proposal")
                if pid:
                    proposals[_label_of(objs, pid) or pid[:12]] = pid
        out["proposals"] = proposals
        out["evidence"] = (j.get("evidence") or [None])[0]
        if anchor in objs:
            snap = objs[anchor][1].get("snapshot")
            if snap in objs:
                sp = objs[snap][1]
                out["change"] = sp.get("change")
                out["commit"] = sp.get("commit")
                out["operation"] = sp.get("operation")
    return out


def cmd_decide(args):
    ledger = Ledger.find()
    actor = _actor(args)

    # Idempotent resend is checked BEFORE any jj observation: the digest
    # covers only caller-supplied inputs — auto-captured coordinates
    # (change/commit/operation) must not make a retry look like new input
    # (spec ID-5). File cache first (full stored result), then the
    # revision-chained IngestReceipt.
    input_digest = None
    if args.event_id:
        digest_obj = {
            "reason": args.reason, "claim": args.claim, "level": args.level,
            "conclusion": args.conclusion, "actor": actor,
            "proposal": args.proposal, "author": args.author,
            "compared": (open(args.compared_json).read()
                         if args.compared_json else None),
            "outcome": args.outcome,
            "item_reason": args.item_reason, "milestone": args.milestone,
            "milestone_flag": args.milestone_flag,
            "evidence_cmd": args.evidence_cmd,
            "evidence_claim": args.evidence_claim,
            "evidence_method": args.evidence_method,
            "replayable": args.replayable,
        }
        # --attempt changes the published Proposal payload, so it is
        # part of the caller input (ID-5, N2-R24). Included only when
        # given so receipts written before the flag existed keep their
        # digest.
        if args.attempt is not None:
            digest_obj["attempt"] = args.attempt
        input_digest = canon.artifact_hash(json.dumps(
            digest_obj, ensure_ascii=False, sort_keys=True).encode())
        prior = ledger.idem_lookup("decide", args.event_id)
        if prior is not None:
            if prior.get("input_digest") == input_digest:
                out = dict(prior["result"])
                out["replayed"] = True
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return
            raise LedgerError(
                f"event id {args.event_id!r} already used with different input")
        found = _receipt_lookup(ledger, "decide", args.event_id)
        if found is not None:
            receipt_oid, receipt = found
            if receipt.get("input_digest") == input_digest:
                print(json.dumps(_replay_response(ledger, receipt_oid,
                                                  receipt),
                                 ensure_ascii=False, indent=2))
                return
            raise LedgerError(
                f"event id {args.event_id!r} already used with different input")

    root = _jj_root()
    # Auto-observe: ensure the ledger has an anchor for the current jj
    # operation (publishes snapshot+anchor+rewrite records if stale) before
    # evaluating, so the decision cut includes fresh jj lineage.
    info = _sync_jj(ledger, root, actor)
    anchor_id = info["anchor"]
    change_id = info["change"]
    commit_id = info["commit"]
    operation = info["operation"]

    head = ledger.head()
    ruleset_id = _ruleset_of(ledger)
    if ruleset_id is None:
        raise LedgerError("no Ruleset in ledger (run `gj init` first)")
    # decide always records a CANDIDATE (confirmation=None). Confirmation is
    # a separate act (`gj confirm`) bound to the candidate via derived_from;
    # until principals are authenticated, no decide input can self-confirm.

    # --conflict: the judgment targets a Conflict (resolution reasoning),
    # not a code change — no proposals, no evidence capsule, no
    # RealizationLink. Confirm it with `gj confirm`, then reference it from
    # `gj resolves` / `gj acknowledges`.
    conflict_target = None
    conflict_id = None
    code_conflict_id = None
    if getattr(args, "conflict", None) \
            and getattr(args, "code_conflict", None):
        raise LedgerError(
            "--conflict and --code-conflict are mutually exclusive")
    if getattr(args, "conflict", None):
        if args.compared_json or args.proposal or args.evidence_cmd:
            raise LedgerError(
                "--conflict cannot be combined with --compared-json, "
                "--proposal, or --evidence-cmd")
        cobj = ledger.visible_objects(head)
        conflict_id, _cp = _resolve_typed(cobj, args.conflict, "Conflict")
        conflict_target = records.subject("conflict", conflict=conflict_id)
    elif getattr(args, "code_conflict", None):
        # CA-4: a code-conflict resolution judgment targets the
        # CodeConflict itself (SubjectRef kind=code_conflict); like
        # --conflict it carries no proposals, evidence or link.
        if args.compared_json or args.proposal or args.evidence_cmd:
            raise LedgerError(
                "--code-conflict cannot be combined with "
                "--compared-json, --proposal, or --evidence-cmd")
        cobj = ledger.visible_objects(head)
        code_conflict_id, _cp = _resolve_typed(
            cobj, args.code_conflict, "CodeConflict")
        conflict_target = records.subject(
            "code_conflict", code_conflict=code_conflict_id)

    # --- evidence (optional) ---
    capsule_payload = obs_payload = artifact_hash = None
    evidence_id = None
    if args.evidence_cmd and not conflict_target:
        # exec-argv-v1: --replayable only produces a replay_spec when the
        # criterion satisfies the bounded contract; anything else is
        # acquired as an ordinary observation (RecordedOnly).
        contract = _argv_contract(args.evidence_cmd, _local_env_inputs()) \
            if args.replayable else None
        if contract:
            exe_real, cargs, _ = contract
            rc, out_b, err_b = _exec_in_commit(
                os.path.dirname(ledger.root), commit_id,
                [exe_real] + cargs)
            output = (f"exit_code: {rc}\n\n"
                      + out_b.decode("utf-8", "replace")
                      + err_b.decode("utf-8", "replace")).encode()
        else:
            if args.replayable:
                print("gj: --replayable criterion does not satisfy "
                      "exec-argv-v1; recorded without a replay spec",
                      file=sys.stderr)
            p = subprocess.run(args.evidence_cmd, shell=True,
                               capture_output=True)
            rc = p.returncode
            output = (f"exit_code: {rc}\n\n"
                      + (p.stdout or b"").decode("utf-8", "replace")
                      + (p.stderr or b"").decode("utf-8", "replace")
                      ).encode()
        if rc != 0:
            raise LedgerError(
                f"evidence command failed with exit code {rc}; "
                "refusing to attach it to a success claim")
        artifact_hash = ledger.put_artifact(output)
        # --replayable: preserve the command itself as an artifact so the
        # replay closure contains actual reproduction inputs, not just the
        # observed output. criterion binds the expected result to the exact
        # command bytes; closure keeps command + output retrievable (EV-2).
        replay_spec = None
        avail_artifacts = [artifact_hash]
        if contract:
            cmd_hash = ledger.put_artifact(args.evidence_cmd.encode())
            avail_artifacts.append(cmd_hash)
            replay_spec = records.mk(
                "ReplaySpec", runner=_REPLAY_RUNNER,
                environment=_local_env_profile(contract[2]),
                criterion=cmd_hash, contract=_REPLAY_CONTRACT,
                closure=[artifact_hash, cmd_hash])
        target_ref = records.subject("change_anchor", anchor=anchor_id)
        scope = records.scope_declared_empty()
        capsule_payload = records.mk(
            "EvidenceCapsule", target=target_ref,
            claim=records.claim("Observation", args.evidence_claim or args.evidence_cmd),
            scope=scope, premises=_latest_of(ledger, "PremiseManifest"),
            acquired_by=actor, method=args.evidence_method or "command",
            captured_at=canon.now_ms(), artifact=artifact_hash,
            support_strength="Direct", replay_spec=replay_spec)
        evidence_id = records.oid("EvidenceCapsule", capsule_payload)
        obs_payload = records.mk(
            "EvidenceObservation", evidence=evidence_id,
            available_artifacts=avail_artifacts, runner_available=True,
            environment_available=True, criterion_available=True,
            trusted_attestations=[])

    # --- context snapshot for this decision cut ---
    decide_objs = ledger.visible_objects(head)
    obs_commit, observations = _observations_at_operation(
        ledger, root, decide_objs, operation)
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id, observations_commit=obs_commit,
        observations=observations, inventory=[],
        evidence_inputs=[obs_payload] if obs_payload else [])
    context_id = records.oid("ContextSnapshot", ctx_payload)
    cut = records.mk("CutRef", ledger_revision=head, operation=operation,
                     context=context_id, ruleset=ruleset_id)

    # --- proposals + dispositions ---
    compared = _parse_compared(args)
    # --attempt binds new Proposals to their origin Attempt: resolve it
    # as an AttemptId in the publish view and store the FULL id — an
    # unknown id or another record type must not be recorded as
    # provenance (N2-R24).
    attempt_oid = None
    if args.attempt is not None:
        # explicit empty string is an invalid reference, not "omitted"
        # (N2-R25): it must fail resolution like any other bad id
        attempt_oid, _ = _resolve_typed(decide_objs, args.attempt,
                                        "Attempt")
    target_ref = conflict_target or records.subject(
        "change_anchor", anchor=anchor_id)
    tx = [
        ("context", "ContextSnapshot", ctx_payload),
    ]
    if capsule_payload:
        tx.append(("evidence", "EvidenceCapsule", capsule_payload))

    proposal_ids = {}
    disposition_payloads = []
    for it in compared:
        # `proposal` references an already-recorded Proposal: the
        # integration dispositions it as-is, preserving its proposer,
        # start_cut, attempt and evidence links (N2 acceptance,
        # parity with cmds.rs cmd_decide).
        if it.get("proposal"):
            pid, _pp = _resolve_typed(decide_objs, it["proposal"],
                                      "Proposal")
        else:
            prop_payload = records.mk(
                "Proposal", target=target_ref, proposer=it["proposer"],
                content=records.claim(
                    "DesignChoice", f"[{it['label']}] {it['summary']}"),
                reason=records.reason(it["reason"] or it["summary"]),
                start_cut=cut, attempt=attempt_oid)
            pid = records.oid("Proposal", prop_payload)
            tx.append((f"proposal:{it['label']}", "Proposal",
                       prop_payload))
        proposal_ids[it["label"]] = pid
        disp = records.mk(
            "Disposition", proposal=pid, outcome=it["outcome"],
            reason=records.reason(it["reason"] or it["summary"]),
            adopted_parts=[], milestone=it["milestone"])
        disposition_payloads.append((it, disp))

    # JD-2: one judgment carries each Proposal at most once — two
    # compared entries resolving to the same ProposalId (e.g. full id
    # plus a unique prefix) must be rejected before publish.
    resolved_pids = list(proposal_ids.values())
    if len(set(resolved_pids)) != len(resolved_pids):
        raise LedgerError("duplicate proposal in compared")

    # --- judgment ---
    judgment_payload = records.mk(
        "Judgment", target=target_ref, level=args.level,
        conclusion=args.conclusion,
        claim=records.claim("DesignChoice", args.claim or args.reason),
        reason=records.reason(args.reason),
        scope=records.scope_declared_empty(),
        premises=_latest_of(ledger, "PremiseManifest"),
        evidence=[evidence_id] if evidence_id else [],
        recorder=actor,
        confirmation=None,
        acceptance=records.mk("Acceptance", strength="Strong",
                              maturity="Initial",
                              defeat_tolerance="Ordinary"),
        vocabulary_version=VOCABULARY_VERSION,
        evaluation_cut=cut,
        derived_from=[], supersedes=[],
        dispositions=[d for _, d in disposition_payloads],
        milestone=args.milestone_flag)
    judgment_id = records.oid("Judgment", judgment_payload)
    tx.append(("judgment", "Judgment", judgment_payload))
    if not conflict_target:
        tx.append(("link", "RealizationLink",
                   records.mk("RealizationLink", judgment=judgment_id,
                              anchor=anchor_id, role="Implement",
                              recorder=actor)))

    try:
        if args.event_id:
            # Atomic check-and-publish: receipt lookup, digest comparison,
            # and publish happen inside one flock (spec ID-5).
            # proposal_labels persists the input label -> ProposalId map
            # so a cache-less receipt replay returns the same `proposals`
            # response as the first publish (ID-5, N2-R22).
            rid, out = ledger.publish_idempotent(
                tx, expected_parent=head, source="decide",
                event_id=args.event_id, input_digest=input_digest,
                result_ids=[judgment_id],
                proposal_labels=sorted(
                    f"{label}={pid}"
                    for label, pid in proposal_ids.items()) or None)
            if rid is None:
                receipt_oid = records.oid("IngestReceipt", out)
                print(json.dumps(_replay_response(ledger, receipt_oid, out),
                                 ensure_ascii=False, indent=2))
                return
            labels = out
        else:
            rid, labels = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError(
            "ledger head moved while evaluating this decision; "
            "re-run `gj decide` to re-evaluate against the new cut")
    _save_cfg(ledger, Ruleset=ruleset_id,
              PremiseManifest=_latest_of(ledger, "PremiseManifest"))
    result = {
        "revision": rid, "judgment": judgment_id, "anchor": anchor_id,
        "change": change_id, "commit": commit_id, "operation": operation,
        "proposals": proposal_ids,
        "evidence": evidence_id,
    }
    if conflict_id:
        result["conflict"] = conflict_id
    if code_conflict_id:
        result["code_conflict"] = code_conflict_id
    if args.event_id:
        ledger.idem_store("decide", args.event_id, input_digest, result)
    print(json.dumps(result, indent=2))


def cmd_attempt(args):
    """Record an Attempt + AttemptResults (func.record_attempt, WF-3).

    Parallel work's starting point (start_cut) and its outcomes —
    proposals, change anchors, evidence — as independent appends. The
    ledger picks the publish parent; `--event-id`/`--source` make the
    request resend-safe via the IngestReceipt path."""
    ledger = Ledger.find()
    actor = _actor(args)
    if not args.purpose:
        raise LedgerError("attempt requires --purpose")
    if not args.result:
        raise LedgerError("attempt requires at least one --result KIND=REF")
    idem_src = args.source or "attempt"

    # Idempotent resend is checked BEFORE any jj observation (spec ID-5):
    # the digest covers only caller-supplied inputs — the auto-captured
    # cut coordinates must not make a retry look like new input.
    input_digest = None
    if args.event_id:
        input_digest = canon.artifact_hash(json.dumps({
            "purpose": args.purpose, "actor": actor, "source": idem_src,
            "requirements": args.requirement, "results": args.result,
            "start_cut": args.start_cut,
        }, ensure_ascii=False, sort_keys=True).encode())
        prior = ledger.idem_lookup(idem_src, args.event_id)
        if prior is not None:
            if prior.get("input_digest") == input_digest:
                out = dict(prior["result"])
                out["replayed"] = True
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return
            raise LedgerError(
                f"event id {args.event_id!r} already used with different input")
        found = _receipt_lookup(ledger, idem_src, args.event_id)
        if found is not None:
            receipt_oid, receipt = found
            if receipt.get("input_digest") == input_digest:
                ids = receipt.get("result_ids") or []
                print(json.dumps(
                    {"replayed": True, "via": "ledger-receipt",
                     "attempt": ids[0] if ids else None,
                     "revision": _revision_containing(ledger, receipt_oid)},
                    ensure_ascii=False, indent=2))
                return
            raise LedgerError(
                f"event id {args.event_id!r} already used with different input")

    root = _jj_root()
    info = _sync_jj(ledger, root, actor)
    operation = info["operation"]
    head = ledger.head()
    ruleset_id = _ruleset_of(ledger)
    if ruleset_id is None:
        raise LedgerError("no Ruleset in ledger (run `gj init` first)")
    objs = ledger.visible_objects(head)

    tx = []
    if args.start_cut:
        with open(args.start_cut) as f:
            cut = json.load(f)
        for k in ("ledger_revision", "operation", "context", "ruleset"):
            if not isinstance(cut.get(k), str) or not cut[k]:
                raise LedgerError(f"--start-cut missing {k!r}")
    else:
        obs_commit, observations = _observations_at_operation(
            ledger, root, objs, operation)
        ctx_payload = records.mk(
            "ContextSnapshot", as_of_revision=head, operation=operation,
            ruleset=ruleset_id, observations_commit=obs_commit,
            observations=observations, inventory=[],
            evidence_inputs=[])
        context_id = records.oid("ContextSnapshot", ctx_payload)
        tx.append(("context", "ContextSnapshot", ctx_payload))
        cut = records.mk("CutRef", ledger_revision=head,
                         operation=operation, context=context_id,
                         ruleset=ruleset_id)

    req_ids = []
    for p in args.requirement or []:
        oid, _ = _resolve_typed(objs, p, "Requirement")
        req_ids.append(oid)
    attempt_payload = records.mk(
        "Attempt", actor=actor, start_cut=cut, purpose=args.purpose,
        requirements=req_ids)
    attempt_id = records.oid("Attempt", attempt_payload)
    tx.append(("attempt", "Attempt", attempt_payload))

    result_ids = [attempt_id]
    result_out = {}
    for i, spec in enumerate(args.result):
        kind, sep, ref = spec.partition("=")
        kind, ref = kind.strip(), ref.strip()
        field = {"proposal": "proposal", "change": "anchor",
                 "evidence": "evidence"}.get(kind)
        if not sep or field is None:
            raise LedgerError(
                f"--result expects KIND=REF with KIND in "
                f"proposal|change|evidence: {spec!r}")
        if field == "anchor":
            if ref == "current":
                oid = info["anchor"]
            else:
                oid, _ = _resolve_typed(objs, ref, "ChangeAnchor")
        else:
            rt = "Proposal" if field == "proposal" else "EvidenceCapsule"
            oid, _ = _resolve_typed(objs, ref, rt)
        rp = records.mk("AttemptResult", attempt=attempt_id, recorder=actor,
                        kind=kind, **{field: oid})
        rid = records.oid("AttemptResult", rp)
        tx.append((f"result:{i}", "AttemptResult", rp))
        result_ids.append(rid)
        result_out[f"{kind}:{ref}"] = rid

    try:
        # IndependentAppend: the ledger picks the publish parent, so a
        # concurrent independent ingest must not stale-out on a parent
        # the caller read before evaluating (parity with cmds.rs).
        if args.event_id:
            rid, out = ledger.publish_idempotent(
                tx, expected_parent=None, source=idem_src,
                event_id=args.event_id, input_digest=input_digest,
                result_ids=result_ids)
            if rid is None:
                ids = out.get("result_ids") or []
                print(json.dumps(
                    {"replayed": True, "via": "ledger-receipt",
                     "attempt": ids[0] if ids else None,
                     "revision": _revision_containing(
                         ledger, records.oid("IngestReceipt", out))},
                    ensure_ascii=False, indent=2))
                return
            labels = out
        else:
            rid, labels = ledger.publish(tx)
    except StaleParent:
        raise LedgerError(
            "ledger head moved while recording this attempt; "
            "re-run `gj attempt` to re-evaluate against the new cut")
    result = {"revision": rid, "attempt": attempt_id, "results": result_out}
    if args.event_id:
        ledger.idem_store(idem_src, args.event_id, input_digest, result)
    print(json.dumps(result, indent=2))


def cmd_confirm(args):
    """Confirm a candidate judgment (spec JD-3): publish a NEW Judgment that
    derives_from the candidate, carries an AuthorityRef confirmation, and a
    fresh evaluation_cut. The candidate itself is never mutated."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)

    ruleset_id = _ruleset_of(ledger)
    auth_id = _authority_for(ledger, actor, "ConfirmJudgment", rid=head)
    if auth_id is None:
        raise LedgerError(
            f"principal {actor!r} holds no ConfirmJudgment authority; "
            "candidate left unconfirmed")

    objs = ledger.visible_objects(head)
    matches = [(oid, p) for oid, (rt, p) in objs.items()
               if rt == "Judgment" and oid.startswith(args.judgment)
               and p.get("confirmation") is None]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 unconfirmed candidate matching "
            f"{args.judgment!r}, found {len(matches)}")
    old_oid, old = matches[0]

    # Idempotent replay: if this candidate already has a VERIFIED
    # confirmed descendant, return it rather than minting another
    # judgment — a crafted confirmation `why` would reject must not
    # satisfy the resend either (N2-R13)
    confirmed_now = _confirmed_set(ledger, head, objs)
    for oid, (rt, p) in objs.items():
        if rt == "Judgment" and oid in confirmed_now \
                and old_oid in (p.get("derived_from") or []):
            print(json.dumps({"revision": head, "candidate": old_oid,
                              "judgment": oid,
                              "confirmed_by": p.get("recorder"),
                              "replayed": True}, indent=2))
            return

    operation = jjinfo.current_operation(root)
    obs_commit, confirm_obs = _observations_at_operation(
        ledger, root, objs, operation)
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id, observations_commit=obs_commit,
        observations=confirm_obs, inventory=[],
        evidence_inputs=[])
    ctx_id = records.oid("ContextSnapshot", ctx_payload)
    cut = records.mk("CutRef", ledger_revision=head, operation=operation,
                     context=ctx_id, ruleset=ruleset_id)

    new_payload = dict(old)
    new_payload["derived_from"] = sorted(
        set(old.get("derived_from", [])) | {old_oid})
    new_payload["confirmation"] = records.mk(
        "AuthorityRef", principal=actor, grant=auth_id,
        operation="ConfirmJudgment")
    new_payload["evaluation_cut"] = cut
    new_payload["recorder"] = actor
    new_jid = records.oid("Judgment", new_payload)

    tx = [("context", "ContextSnapshot", ctx_payload),
          ("judgment", "Judgment", new_payload)]
    for oid, (rt, p) in objs.items():
        if rt == "RealizationLink" and p.get("judgment") == old_oid:
            tx.append(("link", "RealizationLink",
                       records.mk("RealizationLink", judgment=new_jid,
                                  anchor=p["anchor"],
                                  role=p.get("role", "Implement"),
                                  recorder=actor)))
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj confirm`")
    print(json.dumps({"revision": rid, "candidate": old_oid,
                      "judgment": new_jid, "confirmed_by": actor}, indent=2))


def _observations_at_operation(ledger, root, objs, operation):
    """(commit, Observation payloads) for a ContextSnapshot sealed at
    `operation` (M3): values come from the @ commit realized at that
    op, never the possibly-dirty working copy — a dirty file must not
    leak into a sealed cut. The commit is recorded as
    observations_commit so a later --cut can prove the observations
    describe the same version it selects (R9)."""
    try:
        _, commit = jjinfo.rev_template_at_op("@", operation, cwd=root)
    except jjinfo.JjError as e:
        raise LedgerError(
            f"cannot resolve working-copy commit for cut: {e}")
    return commit, _capture_observations(
        ledger, root, objs, commit=commit)


def _seal_cut(ledger, root, ruleset_id, head, operation):
    # PM-1: freeze current premise observations into the snapshot so a
    # later fixed-cut query replays them instead of re-observing.
    objs = ledger.visible_objects(head)
    obs_commit, observations = _observations_at_operation(
        ledger, root, objs, operation)
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id, observations_commit=obs_commit,
        observations=observations, inventory=[],
        evidence_inputs=[])
    ctx_id = records.oid("ContextSnapshot", ctx_payload)
    cut = records.mk("CutRef", ledger_revision=head, operation=operation,
                     context=ctx_id, ruleset=ruleset_id)
    return ctx_payload, cut


def _resolve_typed(objs, prefix, record_type):
    """Resolve a full id or unique prefix to exactly one object of
    `record_type`. Empty, unmatched, and ambiguous prefixes are rejected."""
    prefix = (prefix or "").strip()
    if not prefix:
        raise LedgerError("empty id or prefix")
    matches = [(oid, p) for oid, (rt, p) in objs.items()
               if rt == record_type and oid.startswith(prefix)]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 {record_type} matching {prefix!r}, "
            f"found {len(matches)}")
    return matches[0]


def _resolve_judgment(objs, prefix, confirmed_ids=None):
    """Resolve a Judgment prefix. When `confirmed_ids` (the verified
    publish-time confirmed set, N2-R13) is given, the judgment must be
    a member — a non-null `confirmation` alone is not proof."""
    oid, p = _resolve_typed(objs, prefix, "Judgment")
    if confirmed_ids is not None and oid not in confirmed_ids:
        raise LedgerError(f"judgment {oid[:12]} is not confirmed")
    return oid, p


def _authority_decision_judgment(target_ref, summary, actor, grant_id, cut,
                                 manifest_id, derived_from):
    """Level-2 judgment sealing an authority operation (spec SE-2: published
    in the same transaction as the AuthorityChange it accompanies)."""
    payload = records.mk(
        "Judgment", target=target_ref, level="Level2", conclusion="Accept",
        claim=records.claim("DesignChoice", summary),
        reason=records.reason(summary),
        scope=records.scope_declared_empty(),
        premises=manifest_id, evidence=[], recorder=actor,
        confirmation=records.mk(
            "AuthorityRef", principal=actor, grant=grant_id,
            operation="Delegate"),
        acceptance=records.mk("Acceptance", strength="Strong",
                              maturity="Initial",
                              defeat_tolerance="Ordinary"),
        vocabulary_version=VOCABULARY_VERSION,
        evaluation_cut=cut, derived_from=sorted(derived_from),
        supersedes=[], dispositions=[])
    return payload, records.oid("Judgment", payload)


def cmd_grant(args):
    """Delegate authority (spec SE-2): publish Authority + a confirmed
    Level-2 Judgment + AuthorityChange{kind:Grant} in one transaction.
    Delegated operations must be a subset of the granter's own."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    granter = _authority_for(ledger, actor, "Delegate", rid=head)
    if granter is None:
        raise LedgerError(
            f"principal {actor!r} holds no Delegate authority")
    objs = ledger.visible_objects(head)
    j_oid, _ = _resolve_judgment(
        objs, args.judgment, _confirmed_set(ledger, head, objs))

    granter_ops = set(objs[granter][1].get("operations") or [])
    ops = sorted(granter_ops) if not args.ops else \
        sorted({o.strip() for o in args.ops.split(",") if o.strip()})
    extra = [o for o in ops if o not in granter_ops]
    if extra:
        raise LedgerError(
            f"cannot delegate operations the granter does not hold: {extra}")

    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    auth_payload = records.mk(
        "Authority", principal=args.to, operations=ops,
        scope=records.scope_declared_empty(), grantor=actor,
        grant_cut=cut, parent_grant=granter)
    new_auth = records.oid("Authority", auth_payload)
    j_payload, j_id = _authority_decision_judgment(
        records.subject("authority", authority=new_auth),
        f"Delegate {', '.join(ops)} to {args.to}", actor, granter, cut,
        _latest_of(ledger, "PremiseManifest"), [j_oid])
    change = records.mk("AuthorityChange", kind="Grant",
                        authority=new_auth, judgment=j_id, recorder=actor)
    tx = [("context", "ContextSnapshot", ctx),
          ("authority", "Authority", auth_payload),
          ("judgment", "Judgment", j_payload),
          ("authchange", "AuthorityChange", change)]
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj grant`")
    print(json.dumps({"revision": rid, "authority": new_auth,
                      "judgment": j_id, "granted_to": args.to,
                      "operations": ops}, indent=2))


def cmd_revoke(args):
    """Revoke an Authority (spec SE-2): AuthorityChange{kind:Revoke} plus a
    confirmed Level-2 Judgment in the same transaction. Descendant grants
    stop working from the next revision via the parent_grant chain."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    granter = _authority_for(ledger, actor, "Delegate", rid=head)
    if granter is None:
        raise LedgerError(
            f"principal {actor!r} holds no Delegate authority")
    objs = ledger.visible_objects(head)
    j_oid, _ = _resolve_judgment(
        objs, args.judgment, _confirmed_set(ledger, head, objs))

    auth_matches = [(oid, p) for oid, (rt, p) in objs.items()
                    if rt == "Authority" and oid.startswith(args.authority)]
    if len(auth_matches) != 1:
        raise LedgerError(
            f"expected exactly 1 authority matching {args.authority!r}, "
            f"found {len(auth_matches)}")
    target_auth, target_p = auth_matches[0]
    # The genesis/root grant has no parent_grant: it is outside every
    # delegation subtree and must never be revocable through the normal
    # path — not even by its own holder (spec SE-2 admin boundary).
    if not target_p.get("parent_grant"):
        raise LedgerError(
            f"authority {target_auth[:12]} is the root grant; revoking it "
            "requires a dedicated admin operation (not implemented)")
    # A Delegate holder may only revoke grants INSIDE their own delegation
    # subtree: the target's parent_grant chain must pass through the
    # granter's authority. Ancestors, siblings, and the root grant are not
    # reachable this way — revoking the root requires a dedicated admin
    # operation (not implemented in this MVP).
    chain = target_auth
    seen = set()
    descendant = False
    while chain and chain in objs and chain not in seen:
        seen.add(chain)
        if chain == granter:
            descendant = True
            break
        chain = objs[chain][1].get("parent_grant")
    if not descendant:
        raise LedgerError(
            f"authority {target_auth[:12]} is outside {actor!r}'s "
            "delegation subtree; only descendant grants can be revoked "
            "(root authority requires a dedicated admin operation)")
    already = target_auth in _verified_revoked_set(ledger, head, objs)
    if already:
        raise LedgerError(f"authority {target_auth[:12]} already revoked")

    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    j_payload, j_id = _authority_decision_judgment(
        records.subject("authority", authority=target_auth),
        f"Revoke authority of {target_p.get('principal')}",
        actor, granter, cut,
        _latest_of(ledger, "PremiseManifest"), [j_oid])
    change = records.mk("AuthorityChange", kind="Revoke",
                        authority=target_auth, judgment=j_id, recorder=actor)
    tx = [("context", "ContextSnapshot", ctx),
          ("judgment", "Judgment", j_payload),
          ("authchange", "AuthorityChange", change)]
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj revoke`")
    print(json.dumps({"revision": rid, "revoked": target_auth,
                      "judgment": j_id, "principal": target_p.get("principal")},
                     indent=2))


def _confirmed_by_target(objs, confirmed_ids):
    """Group confirmed judgments by what they actually target.

    A judgment's SubjectRef anchors to a ChangeAnchor, which is per jj
    operation — after an amend, two judgments about the same change carry
    different anchor ids. Resolve anchor -> snapshot -> change so conflict
    detection groups by the stable change identity, falling back to the
    canonical target encoding when the anchor chain is missing.
    `confirmed_ids` is the verified publish-time set (N2-R13).
    """
    groups = {}
    for oid, (rt, p) in objs.items():
        if rt != "Judgment" or oid not in confirmed_ids:
            continue
        target = p.get("target") or {}
        key = None
        anchor = target.get("anchor")
        if anchor in objs:
            snap = objs[anchor][1].get("snapshot")
            if snap in objs:
                key = "change:" + str(objs[snap][1].get("change"))
        if key is None:
            key = canon.artifact_hash(canon.encode(canon.canonicalize(target)))
        groups.setdefault(key, []).append((oid, p))
    return groups


def _eval_scope(scope, observations):
    """SC-1 three-valued scope evaluation -> 'Match' | 'Outside' | 'Unknown'.

    Declared + empty conditions = whole domain (Match); state != Declared
    or any condition whose attribute observation is missing/unreadable =
    Unknown; any confirmed inequality = Outside; all equalities hold =
    Match. `observations` are Observation payloads {key, value?,
    unknown_reason?} captured at the query cut."""
    if not isinstance(scope, dict) or scope.get("state") != "Declared":
        return "Unknown"
    conds = scope.get("conditions") or []
    if not conds:
        return "Match"
    obs_by_key = {}
    for o in observations or []:
        if isinstance(o, dict):
            obs_by_key.setdefault(o.get("key"), o)
    for c in conds:
        if not isinstance(c, dict):
            return "Unknown"
        o = obs_by_key.get(c.get("key"))
        if o is None or o.get("unknown_reason") is not None \
                or "value" not in o:
            return "Unknown"
        expected = (c.get("equals") or {}).get("text_value")
        if o.get("value") != expected:
            return "Outside"
    return "Match"


def _guard_eval(confirmation, observations):
    """Edge guard = EdgeConfirmation.guard Scope, three-valued."""
    return _eval_scope((confirmation or {}).get("guard"), observations)


def _unconditional_guard(confirmation, observations=None):
    """Attack-eligible guard: scope evaluates Match at this cut.
    Outside/Unknown guards never attack; Unknown is tracked separately
    for uncertainty propagation."""
    return _guard_eval(confirmation, observations or []) == "Match"


def _grounded_extension(objs, judgment_ids, observations=None,
                        valid_edges=None):
    """Dung grounded extension over confirmed Defeats attacks (spec VS-1).

    attackers(x) = {y : Defeats y->x, both endpoints in judgment_ids, guard
    matches}. A judgment is `in` iff every attacker is itself attacked by
    an `in` member (vacuously true when unattacked); computed as the least
    fixpoint from the empty set. Members of `in` are selected, judgments
    attacked by `in` are `out`, the rest are `undecided`.

    `valid_edges` (N2-R13): when given, only edges whose ConfirmEdge
    authority was valid at their own publish parent count as attacks.
    """
    ids = set(judgment_ids)
    attackers = {j: set() for j in ids}
    for oid, (rt, p) in objs.items():
        if rt != "Defeats" \
                or (valid_edges is not None and oid not in valid_edges):
            continue
        src, dst = p.get("from"), p.get("to")
        if src in ids and dst in ids \
                and _unconditional_guard(p.get("confirmation"), observations):
            attackers[dst].add(src)
    inn = set()
    while True:
        added = {x for x in ids - inn
                 if all(any(z in inn for z in attackers[y])
                        for y in attackers[x])}
        if not added:
            break
        inn |= added
    attacked_by_in = {x for x in ids
                      if any(y in inn for y in attackers[x])}
    return {j: ("in" if j in inn
                else "out" if j in attacked_by_in else "undecided")
            for j in ids}


_CONFLICT_KINDS = frozenset({
    "LogicalContradiction", "ResourceInterference", "ScopeCollision",
    "ArchitecturalIncompatibility", "GoalTradeoff"})


def _conflict_parts(p):
    """Participant id set of a Conflict payload, or None when the
    record is malformed — `participants` must be a list of strings
    and `kind` one of the CF-1 kinds (N2-R17/R18). A malformed
    Conflict is excluded from conflict evaluation entirely rather
    than crashing or being partially interpreted."""
    parts = p.get("participants")
    kind = p.get("kind")
    if not isinstance(parts, list) \
            or not all(isinstance(x, str) for x in parts) \
            or not isinstance(kind, str) \
            or kind not in _CONFLICT_KINDS:
        return None
    return set(parts)


def _conflict_selection(objs, dialectic_ids, extension, eligible=None,
                        prem_of=None, conf_prem=None, observations=None,
                        valid_edges=None):
    """VS-2 conflict evaluation over the grounded extension.

    Two phases:
    1. collect resolution candidates per conflict — a Resolves applies
       only while its judgment is `in` the (premise-filtered) extension,
       its guard is unconditional (v0), and every selected participant
       is `in`. Candidates agreeing on one selected set collapse to one
       resolution (representative = lowest judgment id).
    2. cross-check resolutions — if one resolution's selected set
       intersects another's exclusion set, BOTH conflicts stay active and
       neither exclusion applies. Only mutually consistent resolutions
       become `resolved`.

    Premise drift: a conflict is "stale" when any participant's premise
    OR its detection_premises manifest is Drifted; "unknown" when nothing
    is confirmed-drifted but a participant or detection premise is
    Unknown. stale/unknown take precedence over resolved/active/
    inactive — a participant or detector leaving the graph never
    silently yields "inactive", and neither state applies exclusions.
    "inactive" is reserved for eligible participants narrowed by
    attacks. Exclusions apply only to genuinely resolved conflicts.

    Returns (excluded, states): states values carry kind, participants,
    state, detection_premise_status, and for resolved conflicts
    resolution={judgment, selected}.
    """
    eligible = set(dialectic_ids) if eligible is None else set(eligible)
    prem_of = prem_of or {}
    conf_prem = conf_prem or {}

    def pstatus(j):
        return prem_of.get(j, "Fresh")

    candidates = {}   # cid -> (frozenset(selected), [src,...])
    states = {}
    for oid, (rt, p) in objs.items():
        if rt != "Conflict":
            continue
        parts = _conflict_parts(p)
        if parts is None or not (parts & set(dialectic_ids)):
            continue
        kind = p.get("kind")
        # premise health — participants AND the manifest the conflict
        # was detected under, evaluated by the same rules — takes
        # precedence over attack outcomes: confirmed drift -> stale,
        # unevaluable -> unknown; neither applies exclusions
        dprem = conf_prem.get(oid, "Fresh")
        pstats = [pstatus(j) for j in parts]
        if "Drifted" in pstats or dprem == "Drifted":
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "stale",
                           "detection_premise_status": dprem}
            continue
        if "Unknown" in pstats or dprem == "Unknown":
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "unknown",
                           "detection_premise_status": dprem}
            continue
        # SC-1: the conflict's overlap Scope gates resolution edges the
        # same way edge guards do — Outside disables them, Unknown
        # propagates uncertainty instead of silently resolving.
        cp = objs.get(oid)
        ov = _eval_scope((cp[1].get("overlap") if cp else None),
                         observations or [])
        live = {j for j in parts
                if extension.get(j) in ("in", "undecided")}
        if not live:
            continue
        if kind == "GoalTradeoff":
            ack_ok = ack_unknown = False
            for eid2, (rt2, pp) in objs.items():
                if rt2 != "AcknowledgesTension" or pp.get("to") != oid \
                        or (valid_edges is not None
                            and eid2 not in valid_edges):
                    continue
                src = pp.get("from")
                if not (src in eligible
                        and extension.get(src) == "in"
                        and _unconditional_guard(pp.get("confirmation"),
                                                 observations)):
                    continue
                if ov == "Match":
                    ack_ok = True
                elif ov == "Unknown":
                    ack_unknown = True
            if ack_unknown and not ack_ok:
                states[oid] = {"kind": kind, "participants": parts,
                               "state": "unknown",
                               "detection_premise_status": dprem}
                continue
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "acknowledged" if ack_ok else "active",
                           "detection_premise_status": dprem}
            continue
        selected_sets = {}
        overlap_unknown_edge = False
        for eid2, (rt2, rp) in objs.items():
            if rt2 != "Resolves" or rp.get("to") != oid \
                    or (valid_edges is not None
                        and eid2 not in valid_edges):
                continue
            src = rp.get("from")
            if extension.get(src) != "in" \
                    or not _unconditional_guard(rp.get("confirmation"),
                                                observations):
                continue
            sel = set(rp.get("selected") or [])
            if not (sel and sel <= parts
                    and all(extension.get(j) == "in" for j in sel)):
                continue
            if ov == "Outside":
                continue
            if ov == "Unknown":
                overlap_unknown_edge = True
                continue
            selected_sets.setdefault(frozenset(sel), []).append(src)
        distinct = set(selected_sets)
        if len(distinct) == 1:
            sel = next(iter(distinct))
            candidates[oid] = (sel, sorted(selected_sets[sel]))
        elif len(distinct) > 1:
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "active",
                           "detection_premise_status": dprem}
        elif overlap_unknown_edge:
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "unknown",
                           "detection_premise_status": dprem}
        elif len(live) <= 1:
            # attacks narrowed candidates to at most one — inactive
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "inactive",
                           "detection_premise_status": dprem}
        else:
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "active",
                           "detection_premise_status": dprem}

    # phase 2: resolutions conflict when one's selection intersects
    # another's exclusion set — mark both active, apply neither
    conflicted = set()
    cids = list(candidates)
    for i, c1 in enumerate(cids):
        parts1 = set(objs[c1][1].get("participants") or [])
        excl1 = parts1 - candidates[c1][0]
        for c2 in cids[i + 1:]:
            parts2 = set(objs[c2][1].get("participants") or [])
            excl2 = parts2 - candidates[c2][0]
            if (candidates[c1][0] & excl2) \
                    or (candidates[c2][0] & excl1):
                conflicted.add(c1)
                conflicted.add(c2)

    excluded = set()
    for cid, (sel, srcs) in candidates.items():
        parts = set(objs[cid][1].get("participants") or [])
        src = srcs[0]  # deterministic representative
        dprem = conf_prem.get(cid, "Fresh")
        if cid in conflicted:
            states[cid] = {"kind": objs[cid][1].get("kind"),
                           "participants": parts, "state": "active",
                           "detection_premise_status": dprem}
        else:
            excluded |= (parts - sel) & eligible
            states[cid] = {"kind": objs[cid][1].get("kind"),
                           "participants": parts, "state": "resolved",
                           "resolved_by": src,
                           "detection_premise_status": dprem,
                           "resolution": {"judgment": src,
                                           "selected": sorted(sel)}}
    return excluded, states


def cmd_conflicts(args):
    """Report conflict CANDIDATES: confirmed judgments on the same target
    whose verdict keys differ. Read-only — per VS-3 v0 does not infer
    incompatibility; recording a Conflict requires an explicit basis via
    `gj conflict`."""
    ledger = Ledger.find()
    head = ledger.head()
    objs = ledger.visible_objects(head)
    confirmed_now = _confirmed_set(ledger, head, objs)
    candidates = []
    for _tkey, members in _confirmed_by_target(
            objs, confirmed_now).items():
        verdicts = {}
        for oid, p in members:
            verdicts.setdefault(_verdict_key(p), []).append((oid, p))
        if len(verdicts) < 2:
            continue
        change = None
        anchor = members[0][1].get("target", {}).get("anchor")
        if anchor in objs:
            snap = objs[anchor][1].get("snapshot")
            if snap in objs:
                change = objs[snap][1].get("change")
        candidates.append({
            "change": change,
            "kind": "candidate",
            "judgments": [{
                "judgment": oid,
                "conclusion": p.get("conclusion"),
                "claim": (p.get("claim") or {}).get("text"),
            } for cluster in verdicts.values() for oid, p in cluster],
            "distinct_verdicts": len(verdicts),
        })
    print(json.dumps({"cut": {"ledger_revision": head},
                      "candidates": candidates,
                      "note": "candidates are not conflicts; record an "
                              "explicit Conflict with `gj conflict`"},
                     ensure_ascii=False, indent=2))


def cmd_conflict(args):
    """Explicitly record a Conflict between confirmed judgments (spec CF-1).

    The caller asserts the incompatibility basis via --kind; the command
    does not infer it. Per spec 1.2 a Conflict records tension ONLY — it
    generates no attack edges. Defeats must be recorded explicitly via
    `gj defeats` with their own basis (auto mutual-Defeats would make
    every participant undecidable and block VS-2 resolution). Idempotent
    on (participants, kind).
    """
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)

    objs = ledger.visible_objects(head)
    confirmed_now = _confirmed_set(ledger, head, objs)
    participants = []
    for prefix in args.participants.split(","):
        prefix = prefix.strip()
        if not prefix:
            continue
        oid, p = _resolve_judgment(objs, prefix, confirmed_now)
        participants.append(oid)
    participants = sorted(set(participants))
    if len(participants) < 2:
        raise LedgerError("a Conflict needs at least 2 participants")

    overlap = records.scope_declared_empty()
    if args.overlap_json is not None:
        try:
            overlap = _scope_from_json(json.loads(args.overlap_json),
                                       "--overlap-json")
        except json.JSONDecodeError as e:
            raise LedgerError(f"--overlap-json: invalid JSON: {e}")
    overlap_key = json.dumps(overlap, sort_keys=True)

    existing = {(frozenset(parts), p.get("kind"),
                 json.dumps(p.get("overlap") or {}, sort_keys=True))
                for rt, p in objs.values() if rt == "Conflict"
                for parts in [_conflict_parts(p)] if parts is not None}
    ckey = (frozenset(participants), args.kind, overlap_key)
    if ckey in existing:
        print(json.dumps({"revision": head, "conflict": "existing",
                          "participants": participants,
                          "kind": args.kind}, indent=2))
        return

    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    manifest = _latest_of(ledger, "PremiseManifest")
    conflict = records.mk(
        "Conflict", participants=participants, kind=args.kind,
        overlap=overlap, detected_at=cut,
        detector=actor, detection_premises=manifest, evidence=[])
    cid = records.oid("Conflict", conflict)
    tx = [("context", "ContextSnapshot", ctx),
          ("conflict", "Conflict", conflict)]
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj conflict`")
    print(json.dumps({"revision": rid, "conflict": cid,
                      "participants": participants, "kind": args.kind},
                     indent=2))


def _edge_confirmation(ledger, objs, actor, operation, cut, evidence=None,
                       auth_id=None):
    """Build the EdgeConfirmation payload shared by dialectic edges."""
    if auth_id is None:
        auth_id = _authority_for(ledger, actor, "ConfirmEdge",
                                 rid=ledger.head())
    if auth_id is None:
        raise LedgerError(
            f"principal {actor!r} holds no ConfirmEdge authority")
    return records.mk(
        "EdgeConfirmation", guard=records.scope_declared_empty(),
        recorder=actor,
        authority=records.mk("AuthorityRef", principal=actor,
                             grant=auth_id, operation="ConfirmEdge"),
        evaluation_cut=cut, evidence=evidence or [])


def _resolve_confirmed(objs, prefix, confirmed_ids, what="judgment"):
    oid, _p = _resolve_judgment(objs, prefix, confirmed_ids)
    return oid


def _find_edge(objs, record_type, frm, to, selected=None,
               valid_edges=None):
    """Idempotent-resend lookup: an existing edge of `record_type` with the
    same endpoints (and same canonical selected set for Resolves) and the
    same unconditional guard. evaluation_cut is publication metadata and
    deliberately NOT part of the key. When `valid_edges` is given, only
    edges whose ConfirmEdge authority verified at their publish parent
    count (N2-R13)."""
    want_sel = None if selected is None else set(selected)
    for oid, (rt, p) in objs.items():
        if rt != record_type or p.get("from") != frm or p.get("to") != to:
            continue
        if valid_edges is not None and oid not in valid_edges:
            continue
        if want_sel is not None \
                and set(p.get("selected") or []) != want_sel:
            continue
        if (p.get("confirmation") or {}).get("guard") \
                != records.scope_declared_empty():
            continue
        return oid, p
    return None, None


def _edge_confirmer_ok(ledger, head, objs, actor, from_jid):
    """SE-2 (N2-R14): issuing an edge requires being the `from`
    judgment's confirmer or holding both ConfirmJudgment and
    ConfirmEdge at `head` — the same rule `_confirmed_sets` applies
    to edge records, so the write path cannot mint an edge `why`
    would later reject."""
    jp = objs.get(from_jid, (None, {}))[1]
    conf = jp.get("confirmation") if isinstance(jp, dict) else None
    if isinstance(conf, dict) and conf.get("principal") == actor:
        return True
    return _authority_for(ledger, actor, "ConfirmJudgment", rid=head) \
        is not None \
        and _authority_for(ledger, actor, "ConfirmEdge", rid=head) \
        is not None


def _edge_replay(ledger, objs, edge_oid, edge, **extra):
    """Return the original publish result for a resent edge — same edge id,
    the revision that first contained it, replayed: true. No new
    ContextSnapshot is created."""
    out = {"revision": _revision_containing(ledger, edge_oid) or ledger.head(),
           "replayed": True}
    out.update(extra)
    return out


def cmd_defeats(args):
    """Record an explicit Defeats attack between confirmed judgments.

    Attacks are claims with their own basis — unlike Conflict records,
    which never generate edges (spec 1.2 / CF-1)."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    objs = ledger.visible_objects(head)
    confirmed_now, edges_now = _confirmed_sets_at(ledger, head, objs)
    src = _resolve_confirmed(objs, args.src, confirmed_now)
    dst = _resolve_confirmed(objs, args.dst, confirmed_now)
    if src == dst:
        raise LedgerError("a judgment cannot defeat itself")
    # an INVALID Defeats edge must not satisfy the resend either —
    # only verified edges count as "existing" (N2-R13)
    existing = {(p.get("from"), p.get("to"))
                for oid, (rt, p) in objs.items()
                if rt == "Defeats" and oid in edges_now}
    if (src, dst) in existing:
        print(json.dumps({"revision": head, "defeats": "existing",
                          "from": src, "to": dst}, indent=2))
        return
    if not _edge_confirmer_ok(ledger, head, objs, actor, src):
        raise LedgerError(
            f"principal {actor!r} is neither the confirmer of "
            f"{src[:12]} nor holds both ConfirmJudgment and "
            f"ConfirmEdge (SE-2)")
    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    conf = _edge_confirmation(ledger, objs, actor, operation, cut)
    defeats = records.mk("Defeats", **{"from": src, "to": dst,
                                       "confirmation": conf})
    did = records.oid("Defeats", defeats)
    try:
        rid, _ = ledger.publish(
            [("context", "ContextSnapshot", ctx),
             ("defeats", "Defeats", defeats)], expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj defeats`")
    print(json.dumps({"revision": rid, "defeats": did,
                      "from": src, "to": dst}, indent=2))


def cmd_qualifies(args):
    """Record a Qualifies edge between confirmed judgments (VS-3).

    When the edge's guard matches, `to`'s applicability is restricted to
    the conjunction of its own scope and --condition. The condition is a
    Scope payload; recording does not evaluate it."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    try:
        condition = _scope_from_json(json.loads(args.condition),
                                     "--condition")
    except json.JSONDecodeError as e:
        raise LedgerError(f"--condition: invalid JSON: {e}")
    objs = ledger.visible_objects(head)
    confirmed_now, edges_now = _confirmed_sets_at(ledger, head, objs)
    src = _resolve_confirmed(objs, args.src, confirmed_now)
    dst = _resolve_confirmed(objs, args.dst, confirmed_now)
    if src == dst:
        raise LedgerError("a judgment cannot qualify itself")
    want_cond = json.dumps(condition, sort_keys=True)
    for oid, (rt, p) in objs.items():
        if rt != "Qualifies" or oid not in edges_now \
                or p.get("from") != src or p.get("to") != dst:
            continue
        if json.dumps(p.get("condition") or {}, sort_keys=True) == want_cond:
            print(json.dumps({"revision": head, "qualifies": "existing",
                              "from": src, "to": dst}, indent=2))
            return
    if not _edge_confirmer_ok(ledger, head, objs, actor, src):
        raise LedgerError(
            f"principal {actor!r} is neither the confirmer of "
            f"{src[:12]} nor holds both ConfirmJudgment and "
            f"ConfirmEdge (SE-2)")
    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    conf = _edge_confirmation(ledger, objs, actor, operation, cut)
    qualifies = records.mk("Qualifies", **{"from": src, "to": dst,
                                           "confirmation": conf,
                                           "condition": condition})
    qid = records.oid("Qualifies", qualifies)
    try:
        rid, _ = ledger.publish(
            [("context", "ContextSnapshot", ctx),
             ("qualifies", "Qualifies", qualifies)], expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj qualifies`")
    print(json.dumps({"revision": rid, "qualifies": qid,
                      "from": src, "to": dst}, indent=2))


def cmd_resolves(args):
    """Record a Resolves edge: a confirmed judgment resolving a Conflict
    by selecting a non-empty subset of its participants (spec CF-1).
    GoalTradeoff conflicts take AcknowledgesTension instead."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    objs = ledger.visible_objects(head)
    confirmed_now, edges_now = _confirmed_sets_at(ledger, head, objs)
    jid, jp = _resolve_judgment(objs, args.judgment, confirmed_now)
    cid, cp = _resolve_typed(objs, args.conflict, "Conflict")
    parts = _conflict_parts(cp)
    if parts is None:
        raise LedgerError(f"conflict {cid[:12]} is malformed")
    if cp.get("kind") == "GoalTradeoff":
        raise LedgerError("GoalTradeoff requires AcknowledgesTension, "
                          "not Resolves")
    # the resolving judgment must target THIS conflict — a judgment about
    # another conflict (or about a change) cannot resolve this one
    jt = jp.get("target") or {}
    if jt.get("kind") != "conflict" or jt.get("conflict") != cid:
        raise LedgerError(
            f"judgment {jid[:12]} does not target conflict {cid[:12]}")
    if jid in parts:
        raise LedgerError("the resolving judgment must not be a "
                          "participant of its own conflict")
    resolved = set()
    for prefix in args.selected.split(","):
        prefix = prefix.strip()
        if not prefix:
            continue
        oid, _ = _resolve_judgment(objs, prefix)
        if oid not in parts:
            raise LedgerError(f"{oid[:12]} is not a participant of {cid[:12]}")
        resolved.add(oid)
    if not resolved:
        raise LedgerError("--selected must name at least one participant")
    resolved = sorted(resolved)
    # inputs + authority verified; resend check runs BEFORE sealing a new
    # cut — evaluation_cut is publication metadata, not part of the key
    edge_auth = _authority_for(ledger, actor, "ConfirmEdge", rid=head)
    if edge_auth is None:
        raise LedgerError(
            f"principal {actor!r} holds no ConfirmEdge authority")
    edge_oid, edge = _find_edge(objs, "Resolves", jid, cid,
                                selected=resolved, valid_edges=edges_now)
    if edge_oid is not None:
        print(json.dumps(_edge_replay(
            ledger, objs, edge_oid, edge, resolves=edge_oid,
            judgment=jid, conflict=cid, selected=resolved), indent=2))
        return
    if not _edge_confirmer_ok(ledger, head, objs, actor, jid):
        raise LedgerError(
            f"principal {actor!r} is neither the confirmer of "
            f"{jid[:12]} nor holds both ConfirmJudgment and "
            f"ConfirmEdge (SE-2)")
    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    conf = _edge_confirmation(ledger, objs, actor, operation, cut,
                              auth_id=edge_auth)
    resolves = records.mk("Resolves", **{"from": jid, "to": cid,
                                         "confirmation": conf,
                                         "selected": resolved})
    rid_ = records.oid("Resolves", resolves)
    try:
        new_head, _ = ledger.publish(
            [("context", "ContextSnapshot", ctx),
             ("resolves", "Resolves", resolves)], expected_parent=head)
    except StaleParent:
        # concurrent publish: re-read and return the first edge if it is
        # the same one; otherwise ask for re-evaluation
        head2 = ledger.head()
        objs2 = ledger.visible_objects(head2)
        _c2, edges2 = _confirmed_sets_at(ledger, head2, objs2)
        edge_oid, edge = _find_edge(objs2, "Resolves", jid, cid,
                                    selected=resolved,
                                    valid_edges=edges2)
        if edge_oid is not None:
            print(json.dumps(_edge_replay(
                ledger, objs2, edge_oid, edge, resolves=edge_oid,
                judgment=jid, conflict=cid, selected=resolved), indent=2))
            return
        raise LedgerError(
            "ledger head moved; re-run `gj resolves`")
    print(json.dumps({"revision": new_head, "resolves": rid_,
                      "judgment": jid, "conflict": cid,
                      "selected": resolved}, indent=2))


def cmd_acknowledges(args):
    """Record an AcknowledgesTension edge: a confirmed judgment
    acknowledging a GoalTradeoff conflict without narrowing the
    selection set (spec CF-1 / VS-2)."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    objs = ledger.visible_objects(head)
    confirmed_now, edges_now = _confirmed_sets_at(ledger, head, objs)
    jid, jp = _resolve_judgment(objs, args.judgment, confirmed_now)
    cid, cp = _resolve_typed(objs, args.conflict, "Conflict")
    parts = _conflict_parts(cp)
    if parts is None:
        raise LedgerError(f"conflict {cid[:12]} is malformed")
    if cp.get("kind") != "GoalTradeoff":
        raise LedgerError("AcknowledgesTension applies to GoalTradeoff "
                          "conflicts only")
    jt = jp.get("target") or {}
    if jt.get("kind") != "conflict" or jt.get("conflict") != cid:
        raise LedgerError(
            f"judgment {jid[:12]} does not target conflict {cid[:12]}")
    if jid in parts:
        raise LedgerError("the acknowledging judgment must not be a "
                          "participant of its own conflict")
    edge_auth = _authority_for(ledger, actor, "ConfirmEdge", rid=head)
    if edge_auth is None:
        raise LedgerError(
            f"principal {actor!r} holds no ConfirmEdge authority")
    edge_oid, edge = _find_edge(objs, "AcknowledgesTension", jid, cid,
                                valid_edges=edges_now)
    if edge_oid is not None:
        print(json.dumps(_edge_replay(
            ledger, objs, edge_oid, edge, acknowledges=edge_oid,
            judgment=jid, conflict=cid), indent=2))
        return
    if not _edge_confirmer_ok(ledger, head, objs, actor, jid):
        raise LedgerError(
            f"principal {actor!r} is neither the confirmer of "
            f"{jid[:12]} nor holds both ConfirmJudgment and "
            f"ConfirmEdge (SE-2)")
    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)
    conf = _edge_confirmation(ledger, objs, actor, operation, cut,
                              auth_id=edge_auth)
    edge = records.mk("AcknowledgesTension", **{"from": jid, "to": cid,
                                                "confirmation": conf})
    eid = records.oid("AcknowledgesTension", edge)
    try:
        new_head, _ = ledger.publish(
            [("context", "ContextSnapshot", ctx),
             ("acknowledges", "AcknowledgesTension", edge)],
            expected_parent=head)
    except StaleParent:
        head2 = ledger.head()
        objs2 = ledger.visible_objects(head2)
        _c2, edges2 = _confirmed_sets_at(ledger, head2, objs2)
        edge_oid, edge = _find_edge(objs2, "AcknowledgesTension", jid, cid,
                                    valid_edges=edges2)
        if edge_oid is not None:
            print(json.dumps(_edge_replay(
                ledger, objs2, edge_oid, edge, acknowledges=edge_oid,
                judgment=jid, conflict=cid), indent=2))
            return
        raise LedgerError(
            "ledger head moved; re-run `gj acknowledges`")
    print(json.dumps({"revision": new_head, "acknowledges": eid,
                      "judgment": jid, "conflict": cid}, indent=2))


# --- evidence standing (spec EV-1..3, verification.toml) ---

def _evidence_events(objs, eid):
    return [(oid, p) for oid, (rt, p) in objs.items()
            if rt == "EvidenceEvent" and p.get("evidence") == eid]


# ResourceUnavailable events name WHAT was lost. Loss of the acquisition
# record itself makes evidence Unavailable; loss of replay inputs only
# caps standing at RecordedOnly — the record still explains the judgment.
_ACQUISITION_RESOURCES = {"artifact", "acquisition_record", "acquisition",
                          "evidence", "capsule", "artifact_store"}
_REPLAY_RESOURCES = {"runner", "environment", "criterion", "closure",
                     "replay_spec", "replay"}


def _artifact_ok(ledger, objs, eid, h, view):
    """Artifact retrievability under the evaluation view: live = file
    under .gj/artifacts; fixed cut = listed in the evidence's captured
    EvidenceObservation.available_artifacts (PM-1)."""
    if view is None:
        try:
            return ledger.get_artifact_verified(h) is not None
        except LedgerError:
            return False
    for o in view.get("evidence_inputs") or []:
        if o.get("evidence") == eid \
                and h in (o.get("available_artifacts") or []):
            return True
    return False


def _replay_closure_available(ledger, replay_spec, view=None, eid=None):
    """Replayable requires the declared closure + criterion artifacts to be
    retrievable — declaring --replayable alone is not sufficient (EV-2)."""
    if not isinstance(replay_spec, dict):
        return False
    refs = list(replay_spec.get("closure") or [])
    if replay_spec.get("criterion"):
        refs.append(replay_spec["criterion"])
    if not refs:
        return False
    return all(_artifact_ok(ledger, None, eid, r, view) for r in refs)


_VERIFICATION_SUCCESS = {"pass", "passed", "success", "succeeded",
                         "ok", "verified", "true"}


def _verification_success(vr_payload):
    return str(vr_payload.get("result", "")).strip().lower() \
        in _VERIFICATION_SUCCESS


def _evidence_target_commit(objs, ep):
    """Resolve the capsule's change anchor to the commit it realized."""
    anchor = (ep.get("target") or {}).get("anchor")
    if anchor in objs:
        snap = objs[anchor][1].get("snapshot")
        if snap in objs:
            return objs[snap][1].get("commit")
    return None


def _replay_binding_ok(objs, ep, vrp):
    """VO-2/EV-2 shared check: a candidate VerificationRecord satisfies
    the capsule's replay binding — commit-materialized, criterion /
    environment / runner identical to replay_spec, environment a pinned
    profile, and commit equal to the evidence target's realized commit.
    Used by BOTH capsule standing and per-candidate obligation checks so
    the two paths can never disagree."""
    spec = ep.get("replay_spec") or {}
    target_commit = _evidence_target_commit(objs, ep)
    return (
        vrp.get("replay_binding") == "commit-materialized"
        and bool(spec.get("criterion"))
        and vrp.get("criterion") == spec.get("criterion")
        and _env_profile_ok(spec.get("environment"))
        and vrp.get("environment") == spec.get("environment")
        # contract version gate: only records issued under the CURRENT
        # supported contract+runner can prove reproducibility. Legacy
        # specs (local-shell, or no contract field) stay RecordedOnly —
        # readable, but never Replayable under the new derivation.
        and spec.get("contract") == _REPLAY_CONTRACT
        and spec.get("runner") == _REPLAY_RUNNER
        and vrp.get("runner") == spec.get("runner")
        and target_commit is not None
        and vrp.get("commit") == target_commit)


# S2: the ONE supported local replay environment. The environment id is a
# content hash of everything the replay can observe: the shell that runs
# the criterion, the exact allowlisted environment inputs forwarded to
# it, and the identities of the tools the materialization pipeline uses.
# Anything outside this profile is scrubbed, so two runs sharing the id
# provably shared their observable environment. Records written before
# profiles existed (environment="local") cannot prove identity and stay
# RecordedOnly.
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER",
                  "LOGNAME")
_ENV_PROFILE_RE = re.compile(r"^local:[0-9a-f]{64}$")


def _env_profile_ok(env):
    """True only for a pinned local environment profile id."""
    return isinstance(env, str) and bool(_ENV_PROFILE_RE.match(env))


def _local_env_inputs():
    return {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}


def _bin_identity(path):
    """Identity of an executable ENTITY: resolved path + content hash.
    A same-version binary replaced in place changes the profile."""
    if not path:
        return {"path": "", "hash": "unavailable"}
    real = os.path.realpath(path)
    try:
        with open(real, "rb") as f:
            h = canon.artifact_hash(f.read())
    except OSError:
        h = "unreadable"
    return {"path": real, "hash": h}


def _which(name, env):
    for d in (env.get("PATH") or "").split(os.pathsep):
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


# exec-argv-v1: the ONLY replayable execution contract. The criterion
# must be `<exe> [args...]` — whitespace-separated tokens with no shell
# syntax. Anything else (pipes, substitutions, quoting, relative-path
# launchers whose transitive deps cannot be pinned) stays RecordedOnly.
_ARGV_BAD = set(";|&<>()$`\\'\"")

# v0 admission boundary: only a small set of TRUSTED single-purpose
# tools may be pinned — filters and inspectors that cannot spawn
# subprocesses, eval code, or touch the network. A denylist cannot
# prove a closed dependency set (any compiled launcher can exec a
# child whose bytes are absent from the profile), so the trust
# boundary is an explicit allowlist instead. Scripts (shebang) stay
# rejected regardless of name. v0 limitation: PATH shadowing of a
# trusted NAME is admitted — the profile binds the shadowed bytes,
# and genuine trusted tools do not spawn children.
_ARGV_TRUSTED_TOOLS = frozenset({
    "[", "arch", "base64", "basename", "bc", "cat", "cksum", "cmp",
    "col", "column", "comm", "cut", "date", "dc", "diff", "diff3",
    "dir", "dircolors", "dirname", "du", "echo", "egrep", "expand",
    "expr", "factor", "false", "fgrep", "file", "fmt", "fold", "getconf",
    "groups", "grep", "head", "hexdump", "hostname", "iconv", "id",
    "join", "jot", "look", "locale", "ls", "md5", "md5sum", "nl",
    "nproc", "od",
    "paste", "pr", "printenv", "printf", "pwd", "readlink", "realpath",
    "rev", "sdiff", "seq", "shasum", "sha256sum", "sha512sum", "sleep",
    "sort", "stat", "strings", "sum", "tac", "tail", "test", "tr",
    "true", "tsort", "uname", "uniq", "vdir", "wc", "which", "whoami",
    "xxd",
})


def _argv_native_tool(path):
    """True when `path` resolves to a trusted tool the contract may
    pin: an allowlisted single-purpose executable, never a script
    (no shebang)."""
    real = os.path.realpath(path)
    base = os.path.basename(real).lower()
    if base not in _ARGV_TRUSTED_TOOLS:
        return False
    try:
        with open(real, "rb") as f:
            if f.read(2) == b"#!":
                return False
    except OSError:
        return False
    return True


def _argv_contract(cmd_text, env):
    """Parse the bounded contract. Returns (exe_real_path, args, ident)
    or None when the criterion cannot be reproduced under it."""
    toks = cmd_text.split()
    if not toks:
        return None
    if any(c in t for t in toks for c in _ARGV_BAD):
        return None
    exe_tok = toks[0]
    if "/" in exe_tok:
        # only absolute executable paths are resolvable without a shell
        if not os.path.isabs(exe_tok) \
                or not os.path.isfile(exe_tok) \
                or not os.access(exe_tok, os.X_OK):
            return None
        resolved = exe_tok
    else:
        resolved = _which(exe_tok, env)
        if not resolved:
            return None
    if not _argv_native_tool(resolved):
        return None
    ident = _bin_identity(resolved)
    return ident["path"], toks[1:], ident


# The ONE supported replay contract/runner pair. Issuance (decide),
# replay admission (evidence-replay) and proof derivation
# (_replay_binding_ok) all check these SAME constants, so a record
# written under an older contract can never satisfy a new-policy
# derivation — it stays readable but RecordedOnly.
_REPLAY_RUNNER = "local-exec"
_REPLAY_CONTRACT = "exec-argv-v1"


def _local_env_profile(exe_ident):
    """Pinned local environment id (gj-env-v4): the bound criterion
    executable, the git toolchain entity used for materialization, and
    the allowlisted env inputs — nothing else. Blob-level
    materialization with replacement refs disabled means a given
    commit always yields the same tree, and an executable replaced in
    place changes the profile."""
    env = _local_env_inputs()
    profile = {
        "schema": "gj-env-v4",
        "contract": "exec-argv-v1",
        "exe": exe_ident,
        "tools": {"git": _bin_identity(_which("git", env))},
        "env": env,
    }
    return "local:" + canon.value_hash(profile)


def _write_commit_tree(repo_root, commit, dest):
    """Materialize the commit's COMPLETE tree into dest, blob-verbatim:
    `git ls-tree` enumerates every entry (export-ignore cannot hide
    anything) and `git cat-file --batch` writes raw blob bytes — no
    checkout filters, ident expansion or attribute-driven transforms.
    Symlinks and executable bits are preserved; gitlinks (submodule
    commits) carry no local content and are skipped. Replacement refs
    are disabled: a local `git replace` must never substitute another
    object's bytes under the recorded commit's identity."""
    env = dict(_local_env_inputs(), GIT_NO_REPLACE_OBJECTS="1")
    lt = subprocess.run(
        ["git", "-C", repo_root, "ls-tree", "-r", "-z", "--full-tree",
         commit],
        capture_output=True, env=env)
    if lt.returncode != 0:
        raise LedgerError(
            "cannot list the recorded commit (git backend required)")
    entries = []
    for rec in lt.stdout.split(b"\0"):
        if not rec:
            continue
        meta, _, path = rec.partition(b"\t")
        parts = meta.split()
        if len(parts) != 3:
            raise LedgerError("cannot parse git ls-tree output")
        entries.append((parts[0], parts[1], parts[2], path))
    blobs = [e for e in entries if e[1] == b"blob"]
    contents = {}
    if blobs:
        inp = b"".join(e[2] + b"\n" for e in blobs)
        cf = subprocess.run(["git", "-C", repo_root, "cat-file",
                             "--batch"],
                            input=inp, capture_output=True, env=env)
        if cf.returncode != 0:
            raise LedgerError(
                "cannot read commit blobs (git backend required)")
        data, pos = cf.stdout, 0
        for e in blobs:
            try:
                nl = data.index(b"\n", pos)
            except ValueError:
                raise LedgerError("truncated git cat-file output")
            header = data[pos:nl].split()
            pos = nl + 1
            # Validate the response identity before trusting the bytes:
            # echoed oid, type, size and the trailing delimiter.
            if len(header) < 3 or header[0] != e[2] \
                    or header[1] != b"blob":
                raise LedgerError(
                    "git cat-file returned an unexpected object")
            try:
                size = int(header[2])
            except ValueError:
                raise LedgerError("cannot parse git cat-file size")
            if pos + size >= len(data) or data[pos + size] != 0x0A:
                raise LedgerError("truncated git cat-file output")
            contents[e[2]] = data[pos:pos + size]
            pos += size + 1
    for mode, typ, oid, path in entries:
        if typ != b"blob":
            continue
        rel = path.decode("utf-8", "surrogateescape")
        dest_path = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dest_path) or dest, exist_ok=True)
        content = contents.get(oid)
        if content is None:
            raise LedgerError(
                f"missing blob {oid[:12].decode('ascii', 'replace')} "
                "in commit")
        if mode == b"120000":
            os.symlink(content.decode("utf-8", "surrogateescape"),
                       dest_path)
        else:
            with open(dest_path, "wb") as f:
                f.write(content)
            if mode == b"100755":
                os.chmod(dest_path, 0o755)


def _exec_in_commit(repo_root, commit, argv):
    """The ONE replay/acquisition execution contract (exec-argv-v1):
    materialize the recorded commit's full tree and exec the bound
    executable directly with ONLY the pinned environment inputs —
    identical conditions whether the command runs as first acquisition
    (--replayable) or replay. No shell sits between argv and exec."""
    with tempfile.TemporaryDirectory() as td:
        _write_commit_tree(repo_root, commit, td)
        p = subprocess.run(argv, capture_output=True, cwd=td,
                           env=_local_env_inputs())
        return p.returncode, p.stdout or b"", p.stderr or b""


def _attested(ledger, objs, ep, artifact, events, view=None,
              guarantee=None, verification=None):
    """Attested requires ALL of (EV-1/EV-2, spec 1.2):
    - attestation.artifact == the capsule's content hash
    - the attestor is trusted for the claimed guarantee kind AT THE QUERY
      CUT (later Ruleset revisions/revocations are reflected)
    - the attestation carries a signature that verifies under the
      attestor's key registered in the query Ruleset
    - an AttestationVerification record names THIS attestation id, was
      checked under a visible Ruleset, succeeded, and was signed by a
      verifier authenticated under the query Ruleset's
      trusted_verifiers — the verification binds the attestation
      itself, not a proxy subject
    `guarantee`/`verification` narrow the match for obligation
    satisfaction (VO-2): the Attested path must be backed by a
    VerificationResult-guarantee attestation bound to the actual
    VerificationRecord, not a provenance-only claim.
    """
    if view is not None:
        ruleset_id = view.get("ruleset")
    else:
        ruleset_id = _ruleset_of(ledger, objs)
    if ruleset_id not in objs:
        return False
    rules = {}
    attestor_keys = {}
    verifier_keys = {}
    for a in objs[ruleset_id][1].get("trusted_attestors", []):
        if not isinstance(a, dict):
            continue
        # allowed_guarantees is a single enum value per IR:
        # Provenance | VerificationResult | Both — NOT a set of strings.
        val = a.get("allowed_guarantees")
        if val == "Both":
            rules[a.get("principal")] = {"Provenance", "VerificationResult"}
        elif val:
            rules[a.get("principal")] = {val}
        if a.get("public_key"):
            attestor_keys[a.get("principal")] = a["public_key"]
    rp = objs[ruleset_id][1]
    for v in rp.get("trusted_verifiers") or []:
        if isinstance(v, dict) and v.get("principal") \
                and v.get("public_key"):
            verifier_keys[v["principal"]] = v["public_key"]
    for _, ev in events:
        if ev.get("kind") != "AttestationAdded":
            continue
        aid = ev.get("attestation")
        if aid not in objs:
            continue
        ap = objs[aid][1]
        # target hash must match the capsule's artifact
        if ap.get("artifact") != artifact:
            continue
        if guarantee and ap.get("guarantee") != guarantee:
            continue
        if verification and ap.get("verification") != verification:
            continue
        # EV-1/VO-2: a VerificationResult guarantee must name a visible,
        # typed VerificationRecord actually linked to THIS capsule — an
        # unbound result claim can never display as Attested. The bound
        # record must also prove it verified THIS code version: its
        # commit must equal the capsule target's realized commit, and
        # when the capsule declares a replay_spec the record's
        # criterion/runner/environment must match it.
        if ap.get("guarantee") == "VerificationResult":
            bvid = ap.get("verification")
            if bvid not in objs \
                    or objs[bvid][0] != "VerificationRecord":
                continue
            if not any(ve.get("kind") == "VerificationRecorded"
                       and ve.get("verification") == bvid
                       for _, ve in events):
                continue
            bvr = objs[bvid][1]
            ecommit = _evidence_target_commit(objs, ep)
            if ecommit is None or bvr.get("commit") != ecommit:
                continue
            spec = ep.get("replay_spec") or {}
            if spec.get("criterion") \
                    and bvr.get("criterion") != spec.get("criterion"):
                continue
            if spec.get("runner") \
                    and bvr.get("runner") != spec.get("runner"):
                continue
            if spec.get("environment") \
                    and (not _env_profile_ok(spec.get("environment"))
                         or bvr.get("environment")
                         != spec.get("environment")):
                continue
        allowed = rules.get(ap.get("attestor"))
        if allowed is None or ap.get("guarantee") not in allowed:
            continue
        # EV-1 trust path: the attestation must carry a signature that
        # verifies under the public key the QUERY ruleset registers for
        # this attestor, bound to attestor+artifact+guarantee+content.
        # Unsigned or forged statements remain readable as claims but
        # can never reach Attested.
        sig = ap.get("signature")
        key = attestor_keys.get(ap.get("attestor"))
        if not sig or not key or not signing.verify(
                key, ap.get("attestor"), signing.NS_ATTESTATION,
                signing.attestation_statement(ap), sig):
            continue
        # a VerificationRecorded event must link a successful
        # AttestationVerification for THIS attestation, recorded by an
        # authenticated verifier (signature under the ruleset's
        # trusted_verifiers key, bound to attestation+ruleset+result)
        for _, vev in events:
            if vev.get("kind") != "VerificationRecorded":
                continue
            vid = vev.get("verification")
            if vid not in objs or objs[vid][0] != "AttestationVerification":
                continue
            vp = objs[vid][1]
            if vp.get("attestation") == aid \
                    and vp.get("ruleset") in objs \
                    and objs[vp["ruleset"]][0] == "Ruleset" \
                    and _verification_success(vp):
                vsig = vp.get("signature")
                vkey = verifier_keys.get(vp.get("verifier"))
                if vsig and vkey and signing.verify(
                        vkey, vp.get("verifier"),
                        signing.NS_VERIFICATION,
                        signing.verification_statement(vp), vsig):
                    return True
    return False


def _evidence_unavailable(ledger, objs, eid, ep, events, view):
    """EV-2 Unavailable gate: the capsule or its acquisition record is
    not retrievable under the evaluation view, or an acquisition-class
    resource was declared lost."""
    lost = {p.get("unavailable_resource")
            for _, p in events if p.get("kind") == "ResourceUnavailable"}
    artifact = ep.get("artifact")
    return eid not in objs or not artifact \
        or not _artifact_ok(ledger, objs, eid, artifact, view) \
        or bool(lost & _ACQUISITION_RESOURCES)


def _replay_inputs_ok(ledger, objs, ep, eid, events, view):
    """Replay-path INPUTS for one capsule: a replay_spec exists, no
    replay-class resource was declared lost, and the declared closure +
    criterion artifacts are retrievable. Says nothing about any
    particular VerificationRecord — pair with _replay_binding_ok."""
    spec = ep.get("replay_spec")
    if not isinstance(spec, dict) or not spec:
        return False
    lost = {p.get("unavailable_resource")
            for _, p in events if p.get("kind") == "ResourceUnavailable"}
    if lost & _REPLAY_RESOURCES or None in lost:
        return False
    return _replay_closure_available(ledger, spec, view=view, eid=eid)


def _evidence_rules(ledger, objs, eid, view=None):
    """EV-2 decision table: ordered (state, condition) rules; the first
    satisfied rule wins — Unavailable > Attested > Replayable >
    RecordedOnly. Returning the whole table (not just the winner) lets
    tests enumerate every gate combination. `view` fixes artifact
    availability and the governing Ruleset for historical cuts."""
    ep = objs[eid][1] if eid in objs else {}
    artifact = ep.get("artifact")
    events = _evidence_events(objs, eid)
    lost = {p.get("unavailable_resource")
            for _, p in events if p.get("kind") == "ResourceUnavailable"}

    # the acquisition record itself must be retrievable
    unavailable = _evidence_unavailable(ledger, objs, eid, ep, events,
                                        view)

    attested = _attested(ledger, objs, ep, artifact, events, view=view)

    # Replayable requires a VerificationRecord proving the replay actually
    # ran — a stored command+output closure is provenance, not proof.
    # Spec 1.2: verification results are appended via VerificationRecorded
    # events (capsule.verification_result is legacy provenance only).
    # EV-1/EV-2 binding: criterion AND environment AND runner must be
    # IDENTICAL (content-addressed equality, not mere presence), the
    # verification's commit must equal the code version the evidence
    # target realized. Pass/fail is recorded separately and does not
    # affect reproducibility. Records predating the runner field cannot
    # satisfy this and stay RecordedOnly.
    spec = ep.get("replay_spec") or {}
    verified = any(
        _replay_binding_ok(objs, ep, objs[vev.get("verification")][1])
        for _, vev in events
        if vev.get("kind") == "VerificationRecorded"
        and vev.get("verification") in objs
        and objs[vev["verification"]][0] == "VerificationRecord")
    replayable = _replay_inputs_ok(ledger, objs, ep, eid, events, view) \
        and verified

    return [
        ("Unavailable", unavailable),
        ("Attested", attested),
        ("Replayable", replayable),
        ("RecordedOnly", True),
    ]


def _evidence_standing(ledger, objs, eid, view=None):
    """Derive EvidenceStanding.state per EV-2: first satisfied rule."""
    for state, ok in _evidence_rules(ledger, objs, eid, view=view):
        if ok:
            return state
    return "RecordedOnly"  # unreachable: RecordedOnly rule is unconditional


def _find_evidence(objs, prefix):
    matches = [(oid, p) for oid, (rt, p) in objs.items()
               if rt == "EvidenceCapsule" and oid.startswith(prefix)]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 evidence capsule matching {prefix!r}, "
            f"found {len(matches)}")
    return matches[0]


def cmd_evidence(args):
    """Show the derived EvidenceStanding for a capsule plus its events."""
    ledger = Ledger.find()
    head = ledger.head()
    objs = ledger.visible_objects(head)
    eid, ep = _find_evidence(objs, args.evidence)
    state = _evidence_standing(ledger, objs, eid)
    events = [{"kind": p.get("kind"), "recorder": p.get("recorder"),
               "observed_at": p.get("observed_at"),
               "reason": p.get("reason"),
               "unavailable_resource": p.get("unavailable_resource")}
              for _, p in _evidence_events(objs, eid)]
    print(json.dumps({
        "cut": {"ledger_revision": head},
        "evidence": eid,
        "state": state,
        "claim": (ep.get("claim") or {}).get("text"),
        "method": ep.get("method"),
        "artifact": ep.get("artifact"),
        "replay_spec": ep.get("replay_spec"),
        "events": events,
    }, ensure_ascii=False, indent=2))


def _resolve_event_verification(objs, prefix, ep):
    """Resolve a --verification reference for evidence-event: it must name
    a visible VerificationRecord or AttestationVerification AND bind to
    this evidence — a code verification must target the same realized
    commit; an attestation verification must name an Attestation whose
    artifact hash equals the capsule's."""
    matches = [(oid, rt, p) for oid, (rt, p) in objs.items()
               if oid.startswith(prefix)
               and rt in ("VerificationRecord", "AttestationVerification")]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 verification record matching "
            f"{prefix!r}, found {len(matches)}")
    vid, rt, vp = matches[0]
    if rt == "VerificationRecord":
        commit = _evidence_target_commit(objs, ep)
        if commit and vp.get("commit") != commit:
            raise LedgerError(
                "verification record targets a different commit than "
                "the evidence")
    else:
        aid = vp.get("attestation")
        att = objs.get(aid)
        artifact = (ep or {}).get("artifact")
        if not att or att[0] != "Attestation" \
                or att[1].get("artifact") != artifact:
            raise LedgerError(
                "attestation verification does not bind this evidence's "
                "artifact")
    return vid, vp


def cmd_evidence_event(args):
    """Append an EvidenceEvent (e.g. ResourceUnavailable) to a capsule."""
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    objs = ledger.visible_objects(head)
    eid, ep = _find_evidence(objs, args.evidence)
    # D-2/EV: verification references must resolve, have the right type,
    # and bind to THIS evidence's target before the event is accepted.
    if args.verification:
        if args.kind != "VerificationRecorded":
            raise LedgerError(
                "--verification requires --kind VerificationRecorded")
        vid, vrt = _resolve_event_verification(objs, args.verification,
                                               ep)
        args._resolved_verification = vid
    if args.attestation:
        if args.kind != "AttestationAdded":
            raise LedgerError(
                "--attestation requires --kind AttestationAdded")
        aid, _ = _resolve_typed(objs, args.attestation, "Attestation")
        args._resolved_attestation = aid
    verif_ref = getattr(args, "_resolved_verification", None) \
        or args.verification
    att_ref = getattr(args, "_resolved_attestation", None) \
        or args.attestation
    event = records.mk(
        "EvidenceEvent", evidence=eid, kind=args.kind, recorder=actor,
        observed_at=canon.now_ms(), attestation=att_ref,
        unavailable_resource=args.resource,
        verification=verif_ref, reason=args.reason)
    try:
        rid, _ = ledger.publish([("event", "EvidenceEvent", event)],
                                expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj evidence-event`")
    print(json.dumps({"revision": rid, "event_evidence": eid,
                      "kind": args.kind}, indent=2))


def _resolve_record(objs, rtype, prefix, what):
    matches = [(oid, p) for oid, (rt, p) in objs.items()
               if rt == rtype and oid.startswith(prefix)]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 {what} matching {prefix!r}, "
            f"found {len(matches)}")
    return matches[0]


def _subject_change(objs, subj):
    """Underlying jj change id for a SubjectRef payload, or None."""
    if not isinstance(subj, dict):
        return None
    kind = subj.get("kind")
    if kind == "change":
        return subj.get("change_id") or subj.get("change")
    if kind == "change_anchor":
        a = objs.get(subj.get("anchor"))
        if a and a[0] == "ChangeAnchor":
            return a[1].get("change")
    return None


def _scope_from_json(doc, field):
    try:
        return records.mk("Scope", **doc)
    except (TypeError, ValueError) as e:
        raise LedgerError(f"{field}: invalid Scope payload: {e}")


def _merge_scopes(a, b):
    """Logical AND of requirement+template Scope -> fixed applicability
    scope for the obligation key (VO-1). Inventory bindings cannot be
    merged in v0, so their presence makes the merge Unknown."""
    if not isinstance(a, dict) or not isinstance(b, dict) \
            or a.get("state") != "Declared" or b.get("state") != "Declared" \
            or a.get("inventory") or b.get("inventory"):
        return records.scope_unknown()
    return records.mk(
        "Scope", state="Declared",
        conditions=list(a.get("conditions") or [])
        + list(b.get("conditions") or []))


def cmd_requirement(args):
    """Record a Requirement version + its Templates (VO-1).

    --previous links this version into a single chain: the referenced
    version must exist and must not already have a visible successor
    (branching from one version is rejected). Omitted --previous starts
    a new chain. --scope-json takes a Scope payload; omitted means
    Unknown, distinct from an explicit Declared empty set.
    """
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    target_arg = args.target or "current"
    if target_arg == "current":
        info = _sync_jj(ledger, root, actor)
        target_ref = records.subject("change_anchor", anchor=info["anchor"])
    else:
        try:
            doc = json.loads(target_arg)
        except json.JSONDecodeError as e:
            raise LedgerError(f"--target: invalid JSON: {e}")
        try:
            target_ref = records.mk("SubjectRef", **doc)
        except (TypeError, ValueError) as e:
            raise LedgerError(f"--target: invalid SubjectRef: {e}")
    head = ledger.head()
    objs = ledger.visible_objects(head)

    scope = records.scope_unknown()
    if args.scope_json is not None:
        try:
            scope = _scope_from_json(json.loads(args.scope_json),
                                     "--scope-json")
        except json.JSONDecodeError as e:
            raise LedgerError(f"--scope-json: invalid JSON: {e}")

    templates = []
    seen_keys = set()
    if args.templates_json:
        with open(args.templates_json) as f:
            tdoc = json.load(f)
        if not isinstance(tdoc, list):
            raise LedgerError("--templates-json: expected a JSON array")
        for t in tdoc:
            if not isinstance(t, dict):
                raise LedgerError("--templates-json: entries must be objects")
            key = t.get("key")
            if not key:
                raise LedgerError("--templates-json: template.key required")
            if key in seen_keys:
                raise LedgerError(
                    f"--templates-json: duplicate template key {key!r}")
            seen_keys.add(key)
            accepted = t.get("accepted_evidence")
            if accepted not in ("Replayable", "Attested", "Both"):
                raise LedgerError(
                    "--templates-json: accepted_evidence must be "
                    "Replayable|Attested|Both")
            outcome = t.get("expected_outcome")
            if outcome is not None and outcome != "Success":
                # VO-2: obligation satisfaction requires the verification
                # command itself to succeed, so a Failure expectation can
                # never be Satisfied — reject it at registration rather
                # than accepting an unreachable template.
                raise LedgerError(
                    "--templates-json: expected_outcome must be Success "
                    "(Failure expectations are not satisfiable)")
            tpl_scope = records.scope_declared_empty()
            if "scope" in t:
                tpl_scope = _scope_from_json(t["scope"],
                                             f"template {key!r} scope")
            try:
                tpl = records.mk(
                    "Template", key=key, target=target_ref,
                    scope=tpl_scope, criterion=t.get("criterion"),
                    expected_result=t.get("expected_result"),
                    expected_outcome=outcome,
                    accepted_evidence=accepted, runner=t.get("runner"),
                    environment=t.get("environment"))
            except (TypeError, ValueError) as e:
                raise LedgerError(f"template {key!r}: {e}")
            templates.append(tpl)

    previous = None
    if args.previous:
        poid, _ = _resolve_record(objs, "Requirement", args.previous,
                                 "requirement")
        for oid2, (rt2, p2) in objs.items():
            if rt2 == "Requirement" and p2.get("previous") == poid:
                raise LedgerError(
                    "requirement chain already has a successor for that "
                    "version (VO-1: no branching)")
        previous = poid

    tpl_ids = sorted(records.oid("Template", t) for t in templates)
    try:
        req = records.mk(
            "Requirement", target=target_ref, scope=scope,
            expected_behavior=records.claim(
                "Requirement", args.expected_behavior),
            templates=tpl_ids, previous=previous)
    except (TypeError, ValueError) as e:
        raise LedgerError(f"requirement: {e}")
    req_id = records.oid("Requirement", req)
    tx = [(f"template:{records.oid('Template', t)[:12]}", "Template", t)
          for t in templates]
    tx.append(("requirement", "Requirement", req))
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj requirement`")
    print(json.dumps({"revision": rid, "requirement": req_id,
                      "templates": tpl_ids}, indent=2))


def cmd_evidence_replay(args):
    """Re-run an evidence capsule's ReplaySpec and record the result.

    The obligation is explicit (--requirement + --template key). Publishes
    ObligationKey (when new), VerificationRecord and
    EvidenceEvent(VerificationRecorded) in ONE transaction (D-2). The run
    result (pass/fail) is recorded independently of replayability.
    """
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    objs = ledger.visible_objects(head)
    eid, ep = _find_evidence(objs, args.evidence)
    req_oid, req = _resolve_record(objs, "Requirement", args.requirement,
                                  "requirement")
    tpl = None
    for tid in req.get("templates") or []:
        if tid in objs and objs[tid][0] == "Template" \
                and objs[tid][1].get("key") == args.template:
            tpl = objs[tid][1]
            break
    if tpl is None:
        raise LedgerError(
            f"no template {args.template!r} in requirement {req_oid[:12]}")
    merged = _merge_scopes(req.get("scope"), tpl.get("scope"))
    okey = records.mk(
        "ObligationKey", requirement_version=req_oid,
        template_key=args.template, target=tpl.get("target"),
        scope=merged)
    okey_id = records.oid("ObligationKey", okey)

    spec = ep.get("replay_spec")
    if not isinstance(spec, dict):
        raise LedgerError("evidence has no replay_spec; nothing to replay")
    etarget = _subject_change(objs, ep.get("target"))
    ktarget = _subject_change(objs, okey.get("target"))
    if etarget is None or ktarget is None or etarget != ktarget:
        raise LedgerError(
            "evidence target does not match the obligation target")
    commit = _evidence_target_commit(objs, ep)
    if not commit:
        raise LedgerError("cannot resolve the evidence target's commit")
    # VO-2: every replay input must be retrievable AND content-verified
    # BEFORE execution — criterion and the whole closure, read once each.
    # A corrupted or renamed artifact aborts the replay; nothing runs.
    spec_refs = [spec.get("criterion")] + list(spec.get("closure") or [])
    verified = {}
    for ref in spec_refs:
        if not ref:
            continue
        try:
            data = ledger.get_artifact_verified(ref)
        except LedgerError as e:
            raise LedgerError(f"replay input artifact invalid: {e}")
        if data is None:
            raise LedgerError(
                f"replay input artifact unavailable: {str(ref)[:12]}")
        verified[ref] = data
    cmd_hash = spec.get("criterion")
    cmd_bytes = verified.get(cmd_hash)
    if cmd_bytes is None:
        raise LedgerError("replay criterion artifact is unavailable")
    try:
        cmd_text = cmd_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise LedgerError("replay criterion is not valid UTF-8")
    # exec-argv-v1: the recorded criterion must still satisfy the bounded
    # contract under the CURRENT environment — the same text resolving
    # to the same executable entity yields the same profile id.
    contract = _argv_contract(cmd_text, _local_env_inputs())
    actual_runner = _REPLAY_RUNNER
    actual_env = _local_env_profile(contract[2]) if contract else None
    if spec.get("contract") != _REPLAY_CONTRACT \
            or spec.get("runner") != actual_runner \
            or not contract \
            or spec.get("environment") != actual_env:
        raise LedgerError(
            f"replay spec requires runner={spec.get('runner')!r} "
            f"environment={spec.get('environment')!r}; the current "
            f"pinned profile is {actual_runner}/{actual_env} — the "
            "recorded environment cannot be reproduced")
    repo_root = os.path.dirname(ledger.root)
    # The ONE execution contract shared with --replayable acquisition:
    # materialize the recorded commit blob-verbatim and exec the bound
    # executable with only the pinned env inputs.
    rc, out_b, err_b = _exec_in_commit(
        repo_root, commit, [contract[0]] + contract[1])
    output = (f"exit_code: {rc}\n"
              f"replayed_commit: {commit}\n\n"
              + out_b.decode("utf-8", "replace")
              + err_b.decode("utf-8", "replace")).encode()
    out_hash = ledger.put_artifact(output)
    result = "pass" if rc == 0 else "fail"
    vr = records.mk(
        "VerificationRecord", commit=commit, runner=actual_runner,
        environment=actual_env, criterion=cmd_hash,
        result=result, obligation=okey_id,
        replay_binding="commit-materialized")
    vr_id = records.oid("VerificationRecord", vr)
    ev = records.mk(
        "EvidenceEvent", evidence=eid, kind="VerificationRecorded",
        recorder=actor, observed_at=canon.now_ms(), verification=vr_id)
    tx = []
    if okey_id not in objs:
        tx.append(("obligation", "ObligationKey", okey))
    tx += [("verification", "VerificationRecord", vr),
           ("event", "EvidenceEvent", ev)]
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj evidence-replay`")
    print(json.dumps({"revision": rid, "verification": vr_id,
                      "obligation": okey_id, "result": result,
                      "output_artifact": out_hash}, indent=2))


_VERIFICATION_FAILURE = {"fail", "failed", "failure", "error",
                         "unsuccessful", "false"}


def _norm_result(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower()) \
        .rstrip(".!?")


def _expected_result_status(tpl, vr):
    """VO-1: 'ok' | 'mismatch' | 'unevaluable'.

    A machine-readable expected_outcome (Success|Failure) is compared
    against the canonical result class. Legacy free-text
    expected_result is honoured only on an exact whole-value match
    against the recorded result or a recognized whole-value outcome
    alias — substring matches like "must not pass" are rejected.
    Anything else is unevaluable and surfaces as a diagnostic rather
    than silently passing."""
    res = _norm_result(vr.get("result"))
    outcome = str(tpl.get("expected_outcome") or "").strip().lower()
    if outcome:
        if outcome not in ("success", "failure"):
            return "unevaluable"
        want = outcome == "success"
        return "ok" if _verification_success(vr) == want else "mismatch"
    exp = _norm_result(tpl.get("expected_result"))
    if not exp:
        return "ok"
    if res and exp == res:
        return "ok"
    if exp in _VERIFICATION_SUCCESS or exp in _VERIFICATION_FAILURE:
        want = exp in _VERIFICATION_SUCCESS
        return "ok" if _verification_success(vr) == want else "mismatch"
    return "unevaluable"


def _obligation_satisfaction(ledger, objs, view, okey_id, tpl,
                             target_commit, observations=None):
    """Evidence that explicitly references the obligation key and meets the
    template's verification conditions -> {eid: verification_id} (VO-2).
    Each accepted path is evaluated against the candidate record itself:
    Replayable requires capsule standing AND the candidate
    VerificationRecord to satisfy the capsule's replay binding;
    Attested requires a VerificationResult-guarantee attestation bound to
    THIS verification record (EV-1). The capsule's own scope and premise
    manifest are evaluated at this cut, the verification must name the
    resolved target commit and the capsule's expected environment, and
    failed runs / mismatched fields / unmet paths are misses."""
    accepted = tpl.get("accepted_evidence") or "Both"
    allowed = {"Replayable": {"Replayable"},
               "Attested": {"Attested"},
               "Both": {"Replayable", "Attested"}}.get(accepted, set())
    sat, misses = {}, []
    for eid, (rt, ep) in objs.items():
        if rt != "EvidenceCapsule":
            continue
        tag = eid[:12]
        # VO-2/R3: the capsule's scope and premises are evaluated at this
        # cut — evidence captured under conditions that do not apply (or
        # cannot be proven to apply) can never satisfy the obligation.
        capp = _eval_scope(ep.get("scope"), observations or [])
        if capp == "Outside":
            continue
        if capp == "Unknown":
            misses.append(f"{tag}:scope-unknown")
            continue
        prem = _manifest_status(
            objs, ep.get("premises"),
            os.path.dirname(ledger.root), observations)
        if prem == "Drifted":
            misses.append(f"{tag}:premises-drifted")
            continue
        if prem == "Unknown":
            misses.append(f"{tag}:premises-unknown")
            continue
        events = _evidence_events(objs, eid)
        artifact = ep.get("artifact")
        spec_env = (ep.get("replay_spec") or {}).get("environment")
        standing = None
        for _, vev in events:
            if vev.get("kind") != "VerificationRecorded":
                continue
            vid = vev.get("verification")
            if vid not in objs or objs[vid][0] != "VerificationRecord":
                continue
            vr = objs[vid][1]
            if vr.get("obligation") != okey_id:
                continue
            if not _verification_success(vr):
                misses.append(f"{tag}:result-{vr.get('result')}")
                continue
            if not target_commit or not str(target_commit).strip():
                misses.append(f"{tag}:commit-unresolved")
                continue
            if vr.get("commit") != target_commit:
                misses.append(f"{tag}:commit-mismatch")
                continue
            if tpl.get("criterion") \
                    and vr.get("criterion") != tpl.get("criterion"):
                misses.append(f"{tag}:criterion-mismatch")
                continue
            if tpl.get("runner") and vr.get("runner") != tpl.get("runner"):
                misses.append(f"{tag}:runner-mismatch")
                continue
            # S2: the capsule's declared environment must be a pinned
            # profile AND the record must name the template's expected
            # environment when the template pins one (frozen in the
            # RequirementVersion, so later edits cannot move the goal).
            if spec_env and (not _env_profile_ok(spec_env)
                             or vr.get("environment") != spec_env):
                misses.append(f"{tag}:environment-mismatch")
                continue
            tpl_env = tpl.get("environment")
            if tpl_env and vr.get("environment") != tpl_env:
                misses.append(f"{tag}:environment-mismatch")
                continue
            eres = _expected_result_status(tpl, vr)
            if eres != "ok":
                misses.append(f"{tag}:expected-result-{eres}")
                continue
            # T3: replay and attestation proofs are evaluated
            # INDEPENDENTLY per candidate — the display standing label
            # (which prefers Attested) must not gate the replay path.
            # Template allowed_evidence applies to each proof kind, and
            # the acquisition-availability gate applies to BOTH: a lost
            # artifact/record invalidates replay proof just as it does
            # attestation proof.
            avail = not _evidence_unavailable(ledger, objs, eid, ep,
                                              events, view)
            replay_ok = "Replayable" in allowed and avail \
                and _replay_inputs_ok(ledger, objs, ep, eid, events,
                                      view) \
                and _replay_binding_ok(objs, ep, vr)
            att_ok = "Attested" in allowed and avail \
                and _attested(ledger, objs, ep, artifact, events,
                              view=view, guarantee="VerificationResult",
                              verification=vid)
            if replay_ok or att_ok:
                sat[eid] = vid
                continue
            if "Replayable" in allowed and avail \
                    and _replay_inputs_ok(ledger, objs, ep, eid, events,
                                          view):
                misses.append(f"{tag}:replay-binding-mismatch")
            elif "Attested" in allowed and avail:
                misses.append(f"{tag}:attestation-unverified")
            else:
                if standing is None:
                    standing = _evidence_standing(ledger, objs, eid,
                                                  view=view)
                misses.append(f"{tag}:standing-{standing.lower()}")
    return sat, misses


def _verification_summary(ledger, objs, view, observations,
                          anchor_change, target_commit):
    """VO-1/VO-2/VS-5: obligations from visible requirement chain tails;
    Satisfied needs evidence that explicitly references the obligation key
    and meets the template's verification conditions."""
    has_successor = {p.get("previous")
                     for _, (rt, p) in objs.items()
                     if rt == "Requirement" and p.get("previous")}
    tails = [(oid, p) for oid, (rt, p) in sorted(objs.items())
             if rt == "Requirement" and oid not in has_successor]
    obligations = []
    cited = {}
    for req_oid, rp in tails:
        for tid in rp.get("templates") or []:
            if tid not in objs or objs[tid][0] != "Template":
                continue
            tp = objs[tid][1]
            if _subject_change(objs, tp.get("target")) != anchor_change:
                continue
            merged = _merge_scopes(rp.get("scope"), tp.get("scope"))
            applicability = _eval_scope(merged, observations or [])
            if applicability == "Outside":
                continue
            okey = records.mk(
                "ObligationKey", requirement_version=req_oid,
                template_key=tp.get("key"), target=tp.get("target"),
                scope=merged)
            okey_id = records.oid("ObligationKey", okey)
            obl = {"key": okey_id, "template": tp.get("key"),
                   "requirement": req_oid, "state": "Required",
                   "evidence": [], "missing": []}
            if applicability == "Unknown":
                obl["state"] = "Unknown"
                obl["missing"] = ["applicability-unknown"]
            else:
                sat, misses = _obligation_satisfaction(
                    ledger, objs, view, okey_id, tp, target_commit,
                    observations)
                if sat:
                    obl["state"] = "Satisfied"
                    obl["evidence"] = sorted(sat)
                    for eid, vid in sat.items():
                        cited[eid] = vid
                else:
                    obl["missing"] = sorted(set(misses)) \
                        or ["no-satisfying-evidence"]
            obligations.append(obl)
    obligations.sort(key=lambda o: o["key"])
    states = [o["state"] for o in obligations]
    if not obligations:
        vstate = "NoObligations"
    elif "Required" in states:
        vstate = "Pending"
    elif "Unknown" in states:
        vstate = "Unknown"
    else:
        vstate = "Verified"
    evidence_states = [{
        "evidence": eid,
        "state": _evidence_standing(ledger, objs, eid, view=view),
        "guarantee": "VerificationResult",
        "reference_only": False,
        "verification_result": cited[eid],
    } for eid in sorted(cited)]
    return {"state": vstate, "obligations": obligations,
            "evidence_states": evidence_states}


def cmd_code_conflict(args):
    """Record a caller-asserted CodeConflict at a change anchor (CA-4).

    jj conflict occurrence is asserted by the caller (side labels, optional
    object ids / missing reasons); the resolution judgment and result
    anchor are recorded separately via `gj code-resolution`.

    `--from-jj` instead imports jj's own conflict state at `--rev`
    (default @): every conflicted path becomes one CodeConflict whose
    sides are the conflict term objects jj reports (`jj debug tree`),
    labeled `side-N` in jj's internal term order.
    """
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _ruleset_of(ledger)
    if getattr(args, "from_jj", False):
        if args.path is not None or args.side or args.missing:
            raise LedgerError(
                "--from-jj cannot be combined with --path/--side/"
                "--missing")
        if (args.anchor or "current") != "current":
            raise LedgerError(
                "--from-jj observes --rev's own anchor; --anchor is "
                "only for caller-asserted mode")
        rev = getattr(args, "rev", None) or "@"
        info = _sync_jj(ledger, root, actor, rev)
        aid = info["anchor"]
        commit_id = info["commit"]
        head = ledger.head()
    elif (args.anchor or "current") == "current":
        info = _sync_jj(ledger, root, actor)
        aid = info["anchor"]
        head = ledger.head()
    else:
        objs = ledger.visible_objects(head)
        aid, _ = _resolve_typed(objs, args.anchor, "ChangeAnchor")
        commit_id = None
    operation = jjinfo.current_operation(root)
    ctx, cut = _seal_cut(ledger, root, ruleset_id, head, operation)

    if getattr(args, "from_jj", False):
        paths = jjinfo.conflicted_paths(commit_id, cwd=root)
        if not paths:
            raise LedgerError(
                f"no conflicted paths at {rev} ({commit_id[:12]})")
        conflicts = []
        for p in paths:
            terms = jjinfo.conflict_terms(commit_id, p, cwd=root)
            sides = [records.mk(
                "CodeConflictSide", label=f"side-{i}",
                object=t["object"],
                missing_reason="absent" if t["object"] is None
                else None)
                for i, t in enumerate(terms)]
            conflicts.append(records.mk(
                "CodeConflict", anchor=aid, path=p, sides=sides,
                observed_at=cut))
        tx = [("context", "ContextSnapshot", ctx)] + [
            ("code_conflict", "CodeConflict", c) for c in conflicts]
        try:
            rid, _ = ledger.publish(tx, expected_parent=head)
        except StaleParent:
            raise LedgerError(
                "ledger head moved; re-run `gj code-conflict`")
        print(json.dumps({
            "revision": rid, "anchor": aid,
            "code_conflicts": [
                {"conflict": records.oid("CodeConflict", c),
                 "path": c["path"],
                 "sides": [s["label"] for s in c["sides"]]}
                for c in conflicts]}, indent=2))
        return

    if args.path is None:
        raise LedgerError("--path is required (or use --from-jj)")
    side_specs = {}
    for spec in args.side or []:
        label, _, obj = spec.partition("=")
        side_specs[label] = {"label": label,
                             "object": obj or None,
                             "missing_reason": None}
    for spec in args.missing or []:
        label, _, reason = spec.partition("=")
        e = side_specs.setdefault(label, {"label": label,
                                          "object": None,
                                          "missing_reason": None})
        e["missing_reason"] = reason or None
    if not side_specs:
        raise LedgerError("code-conflict needs at least one --side")
    sides = [records.mk("CodeConflictSide", **v)
             for _, v in sorted(side_specs.items())]
    conflict = records.mk(
        "CodeConflict", anchor=aid, path=args.path, sides=sides,
        observed_at=cut)
    cid = records.oid("CodeConflict", conflict)
    tx = [("context", "ContextSnapshot", ctx),
          ("code_conflict", "CodeConflict", conflict)]
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj code-conflict`")
    print(json.dumps({"revision": rid, "code_conflict": cid,
                      "anchor": aid, "path": args.path}, indent=2))


def cmd_code_resolution(args):
    """Link a confirmed resolution judgment to a CodeConflict and the
    resulting code version (CA-4). chosen_sides are side labels; combined
    marks a merge of several sides rather than a single pick."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    if (args.anchor or "current") == "current":
        info = _sync_jj(ledger, root, actor)
        result_aid = info["anchor"]
        head = ledger.head()
    else:
        result_aid = None
    objs = ledger.visible_objects(head)
    cid, cp = _resolve_typed(objs, args.conflict, "CodeConflict")
    jid, jp = _resolve_typed(objs, args.judgment, "Judgment")
    if jid not in _confirmed_set(ledger, head, objs):
        raise LedgerError(f"judgment {jid[:12]} is not confirmed")
    if result_aid is None:
        result_aid, _ = _resolve_typed(objs, args.anchor, "ChangeAnchor")
    # CA-4/R27: the resolution judgment must target THIS CodeConflict
    # and every chosen side must be one of its recorded sides.
    jt = jp.get("target") or {}
    if jt.get("kind") != "code_conflict" \
            or jt.get("code_conflict") != cid:
        raise LedgerError(
            f"judgment {jid[:12]} does not target code conflict {cid[:12]}")
    valid_labels = {s.get("label") for s in (cp.get("sides") or [])}
    sides = [s.strip() for s in (args.sides or "").split(",") if s.strip()]
    if not sides:
        raise LedgerError("code-resolution needs at least one --sides label")
    unknown = [s for s in sides if s not in valid_labels]
    if unknown:
        raise LedgerError(
            f"chosen sides {unknown} are not sides of code conflict "
            f"{cid[:12]}")
    # N2-R28/R29: the conflict must actually be RESOLVED at the result
    # anchor's own commit — and that commit must be verifiable through
    # the common anchor/snapshot checks, otherwise no tree query is
    # possible and nothing may be published.
    ra = objs.get(result_aid)
    if not ra or ra[0] != "ChangeAnchor":
        raise LedgerError(
            f"result anchor {result_aid[:12]} is not a ChangeAnchor")
    rap = ra[1]
    snap = rap.get("snapshot")
    if not isinstance(snap, str) or not _snapshot_ref_ok(
            objs, snap, rap.get("change"), rap.get("operation")):
        raise LedgerError(
            f"result anchor {result_aid[:12]} snapshot reference "
            "is invalid")
    rcommit = objs[snap][1].get("commit")
    cpath = cp.get("path")
    if not isinstance(rcommit, str) or not isinstance(cpath, str):
        raise LedgerError(
            f"result anchor {result_aid[:12]} commit cannot be "
            "verified for the conflict path")
    kind, _pay = jjinfo.tree_entry(rcommit, cpath, cwd=root)
    if kind == "conflict":
        raise LedgerError(
            f"code conflict {cid[:12]} is still conflicted at "
            f"result anchor {result_aid[:12]}")
    res = records.mk(
        "CodeResolution", conflict=cid, judgment=jid,
        result_anchor=result_aid, chosen_sides=sides,
        combined=bool(args.combined))
    rid_res = records.oid("CodeResolution", res)
    try:
        rid, _ = ledger.publish(
            [("code_resolution", "CodeResolution", res)],
            expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj code-resolution`")
    print(json.dumps({"revision": rid, "code_resolution": rid_res,
                      "conflict": cid, "judgment": jid}, indent=2))


def _anchor_objs(change_id, operation, commit_id, actor, root):
    """(snapshot_id, anchor_id, snapshot_payload, anchor_payload) for one
    (change, operation, commit) observation."""
    tree, scheme = jjinfo.tree_hash_scoped(commit_id, cwd=root)
    snap = records.mk("RealizationSnapshot", change=change_id,
                      operation=operation, commit=commit_id, tree=tree,
                      tree_scheme=scheme,
                      captured_by=actor, captured_at=canon.now_ms())
    sid = records.oid("RealizationSnapshot", snap)
    anchor = records.mk("ChangeAnchor", change=change_id,
                        operation=operation, snapshot=sid)
    aid = records.oid("ChangeAnchor", anchor)
    return sid, aid, snap, anchor


def _snapshot_ref_ok(objs, snapshot_oid, change_id, operation):
    """Ledger-only snapshot reference check (R10): the object must be a
    RealizationSnapshot at the expected (change, operation) carrying
    commit and tree coordinates. No external jj/git access — a fixed
    cut must stay derivable after those objects disappear (PL-4)."""
    s = objs.get(snapshot_oid)
    if not s or s[0] != "RealizationSnapshot":
        return False
    sp = s[1]
    return isinstance(sp.get("commit"), str) \
        and isinstance(sp.get("tree"), str) \
        and sp.get("change") == change_id \
        and sp.get("operation") == operation


def _tree_state(snapshot_payload, root):
    """Corroborated | Diverged | Unavailable — the snapshot commit's
    CURRENT tree identity vs the recorded tree. Identities compare only
    within the same scheme (git tree id vs fallback digest); an
    unreadable tree or an unknown/foreign scheme is Unavailable, never
    a confirmed mismatch (R11)."""
    commit = snapshot_payload.get("commit")
    stored = snapshot_payload.get("tree")
    scheme_known = "tree_scheme" in snapshot_payload
    stored_scheme = snapshot_payload.get("tree_scheme")
    if not isinstance(commit, str) or not isinstance(stored, str):
        return "Unavailable"
    try:
        current, scheme = jjinfo.tree_hash_scoped(commit, cwd=root)
    except (jjinfo.JjError, OSError):
        return "Unavailable"
    # an EXPLICIT foreign scheme can never corroborate — even when the
    # strings happen to match (R11); an explicit null counts as foreign
    # too. Legacy snapshots without the key fall back to value equality:
    # equal values corroborate, differing values stay Unavailable rather
    # than a false Diverged.
    if scheme_known and stored_scheme != scheme:
        return "Unavailable"
    if current == stored:
        return "Corroborated"
    if scheme_known:
        return "Diverged"
    return "Unavailable"


def _anchor_at_coord(objs, tx, change_id, operation, commit_id):
    """Existing anchor oid realizing (change, operation, commit) —
    published objects first, then same-transaction prepared payloads
    (N2-R30: one coordinate yields one anchor; a split observed at its
    own split op must reuse the current anchor, not mint a second)."""
    for aid, (t, p) in objs.items():
        if t == "ChangeAnchor" and p.get("change") == change_id \
                and p.get("operation") == operation:
            snap = p.get("snapshot")
            sp = objs.get(snap) if isinstance(snap, str) else None
            if sp and sp[0] == "RealizationSnapshot" \
                    and _snapshot_ref_ok(
                        objs, snap, change_id, operation) \
                    and sp[1].get("commit") == commit_id:
                return aid
    tx_snaps = {records.oid("RealizationSnapshot", tp): tp
                for _l, tt, tp in tx if tt == "RealizationSnapshot"}
    for _l, t, p in tx:
        if t == "ChangeAnchor" and p.get("change") == change_id \
                and p.get("operation") == operation:
            sp = tx_snaps.get(p.get("snapshot"))
            if sp and sp.get("change") == change_id \
                    and sp.get("operation") == operation \
                    and sp.get("commit") == commit_id:
                return records.oid("ChangeAnchor", p)
    return None


def _origin_record_ok(objs, rp):
    """Verified split-birth RewriteRecord (N2-R30): kind=Split carrying
    a non-empty origin_change with empty sources/mappings, `before`/
    `after` operation ids, and every destination a ChangeAnchor whose
    snapshot passes the common anchor/snapshot check AND whose
    operation equals the record's `after` — the birth coordinate.
    Shared by the trace query and the publish-side already-recorded
    check so a malformed or stale-format record can neither surface
    as an origin claim nor suppress publication of the correct one."""
    if not isinstance(rp, dict) or rp.get("kind") != "Split":
        return False
    if not isinstance(rp.get("origin_change"), str) \
            or not rp["origin_change"]:
        return False
    if rp.get("sources") or rp.get("mappings"):
        return False
    before = rp.get("before")
    after = rp.get("after")
    if not isinstance(before, str) or not before \
            or not isinstance(after, str) or not after \
            or before == after:
        return False
    dsts = rp.get("destinations")
    if not isinstance(dsts, list) or not dsts:
        return False
    for d in dsts:
        if not isinstance(d, str):
            return False
        a = objs.get(d)
        if not a or a[0] != "ChangeAnchor":
            return False
        ap = a[1]
        if ap.get("operation") != after:
            return False
        snap = ap.get("snapshot")
        if not isinstance(snap, str) or not _snapshot_ref_ok(
                objs, snap, ap.get("change"), after):
            return False
    return True


def _anchor_commit(objs, aid):
    """Snapshot commit of a ChangeAnchor, or None."""
    a = objs.get(aid)
    if not a or a[0] != "ChangeAnchor":
        return None
    sp = objs.get(a[1].get("snapshot"))
    if not sp or sp[0] != "RealizationSnapshot":
        return None
    return sp[1].get("commit")


def _anchor_change(objs, aid):
    a = objs.get(aid)
    if not a or a[0] != "ChangeAnchor":
        return None
    return a[1].get("change")


def _anchor_endpoint(objs, aid):
    """A rewrite-mapping endpoint must be a visible ChangeAnchor whose
    snapshot resolves to a RealizationSnapshot carrying the SAME
    (change, operation) coordinates — ledger records only, no jj
    corroboration (N2 fixed-cut safe)."""
    if not isinstance(aid, str):
        return None
    a = objs.get(aid)
    if not a or a[0] != "ChangeAnchor":
        return None
    snap = a[1].get("snapshot")
    sp = objs.get(snap) if isinstance(snap, str) else None
    if not sp or sp[0] != "RealizationSnapshot":
        return None
    if sp[1].get("change") != a[1].get("change") \
            or sp[1].get("operation") != a[1].get("operation"):
        return None
    return a[1]


_REWRITE_KINDS = ("Amend", "Rebase", "Split", "Squash", "Undo")


def _rewrite_edges(objs):
    """(edges, invalid) — destination anchor -> [(source anchor, kind,
    record oid)] built ONLY from explicit RewriteMapping entries whose
    endpoints resolve to visible ChangeAnchors. sources/destinations
    are independently canonicalized sets — their array positions carry
    no pairing meaning, so records without explicit mappings yield no
    edges. Mappings carrying source_part/destination_part are skipped:
    part membership of a judgment cannot be confirmed here (N2).

    Every mapping is validated before it becomes an edge: the endpoint
    ids must be members of the record's own sources/destinations sets,
    both endpoints must pass _anchor_endpoint, the mapping's OWN
    before/after coordinates must equal the record's declared
    before/after operation ids (set membership alone would accept
    reversed or cross-paired coordinates — N2-R4), and kinds that
    cannot cross changes (everything except Squash/Split) require
    same-change endpoints.

    N2-R5: the record itself must be well-formed — a known kind and
    two DISTINCT before/after operation ids (the issuance contract in
    cmd_rewrite). Records failing that are returned in `invalid` as
    (oid, reason, endpoint ids) so the caller can report them; their
    mappings never become edges."""
    edges = {}
    invalid = []
    for oid, (rt, p) in objs.items():
        if rt != "RewriteRecord":
            continue
        kind = p.get("kind")
        before = p.get("before")
        after = p.get("after")
        if kind not in _REWRITE_KINDS:
            invalid.append((oid, "unknown-kind", _record_endpoints(p)))
            continue
        if not isinstance(before, str) or not isinstance(after, str) \
                or before == after:
            invalid.append((oid, "bad-coordinates",
                            _record_endpoints(p)))
            continue
        if p.get("origin_change") is not None:
            # N2-R31: a record claiming split origin is a birth record,
            # never a rewrite-edge source — it must pass the shared
            # birth-record validation; invalid claims yield diagnostics
            # only and their mappings never become edges.
            if not _origin_record_ok(objs, p):
                invalid.append((oid, "origin-record-invalid",
                                _record_endpoints(p)))
            continue
        srcs = {x for x in (p.get("sources") or [])
                if isinstance(x, str)}
        dsts = {x for x in (p.get("destinations") or [])
                if isinstance(x, str)}
        cross_ok = kind in ("Squash", "Split")
        for m in p.get("mappings") or []:
            if not isinstance(m, dict):
                continue
            if m.get("source_part") or m.get("destination_part"):
                continue
            s_, d_ = m.get("source"), m.get("destination")
            if not isinstance(s_, str) or not isinstance(d_, str):
                continue
            if s_ not in srcs or d_ not in dsts:
                continue
            sa = _anchor_endpoint(objs, s_)
            da = _anchor_endpoint(objs, d_)
            if sa is None or da is None:
                continue
            if sa.get("operation") != p.get("before") \
                    or da.get("operation") != p.get("after"):
                continue
            if not cross_ok and sa.get("change") != da.get("change"):
                continue
            edges.setdefault(d_, []).append((s_, kind, oid))
    return edges, invalid


def _record_endpoints(p):
    """String endpoint ids of a RewriteRecord's sources/destinations —
    used to scope invalid-record diagnostics to visible anchors."""
    out = set()
    for k in ("sources", "destinations"):
        for x in p.get(k) or []:
            if isinstance(x, str):
                out.add(x)
    return out


def _str_list(v):
    """List-of-strings view matching rs s_vec: non-list -> [],
    non-string elements dropped."""
    if not isinstance(v, list):
        return []
    return [x for x in v if isinstance(x, str)]


def _scope_whole_domain(scope):
    """An Authority scope covers an arbitrary link target only when it
    is Declared with no conditions — the same whole-domain scope every
    grant in this codebase is issued with. A conditioned or Unknown
    scope cannot be shown to cover the retraction target (N2-R5)."""
    return isinstance(scope, dict) \
        and scope.get("state") == "Declared" \
        and not (scope.get("conditions") or [])


def _pub_index(revs):
    """First publish revision index of every record in `revs`."""
    pub_idx = {}
    for i, (_rid, recs) in enumerate(revs):
        for o in recs:
            pub_idx.setdefault(o, i)
    return pub_idx


def _delegation_chain_valid(pre, aid, revs, pub_idx, verified_rev,
                            genesis_auths):
    """Whether the Authority `aid` heads a VALID delegation chain in
    `pre` — the same contract `why` applies to a retraction grant and
    `gj revoke` applies to its granter (SE-1/SE-2, N2-R6/R7/R10):
    every non-root Authority carries grantor, grant_cut and
    parent_grant; each step's granter must be the parent grant's
    principal, the parent must hold Delegate, and the child's
    operations must be a subset of the parent's; the chain must
    terminate at a REAL genesis authority (genesis shape AND published
    in the genesis revision — `genesis_auths`). Each non-root grant
    must ALSO have been a valid delegation AT ITS OWN publish
    revision, and no chain member may appear in `verified_rev` — the
    caller controls the cutoff by which revocations are verified so
    far (a granter checked at revision i only sees revokes before i)."""
    rev_ids = [rid for rid, _recs in revs]
    rev_recs = [recs for _rid, recs in revs]
    seen = set()
    child_ops = None      # operations of the child awaiting its parent
    child_grantor = None  # grantor of that same child
    while isinstance(aid, str):
        if aid in seen or aid not in pre:
            return False
        art, ap = pre[aid]
        if art != "Authority" or aid in verified_rev \
                or not _scope_whole_domain(ap.get("scope")):
            return False
        if child_ops is not None:
            # `ap` is the PARENT of the previous child: it must be the
            # delegation subject (grantor == parent principal), hold
            # Delegate, and cover every operation it passed down
            pops = _str_list(ap.get("operations"))
            if ap.get("principal") != child_grantor \
                    or "Delegate" not in pops \
                    or not set(child_ops) <= set(pops):
                return False
        seen.add(aid)
        pg = ap.get("parent_grant")
        if pg is None:
            # root: genesis shape — grantor/grant_cut omitted too —
            # and it must be an authority published in the genesis
            # revision, not a crafted root
            if ap.get("grantor") is not None \
                    or ap.get("grant_cut") is not None \
                    or aid not in genesis_auths:
                return False
            return True
        if not isinstance(pg, str) \
                or not isinstance(ap.get("grantor"), str) \
                or ap.get("grant_cut") is None:
            return False
        # this grant had to be a valid delegation at its OWN publish
        # revision — grant_cut names that revision's parent, an
        # AuthorityChange{Grant} shares the transaction, and the
        # parent grant existed unrevoked by then (N2-R7)
        c_idx = pub_idx.get(aid)
        if c_idx is None or c_idx == 0:
            return False
        gcut = ap.get("grant_cut")
        if not isinstance(gcut, dict) \
                or gcut.get("ledger_revision") != rev_ids[c_idx - 1]:
            return False
        # the Grant AuthorityChange must share the transaction AND be
        # bound to a confirmed Level-2 judgment published in that same
        # revision — the shape `gj grant` issues (SE-2): the judgment
        # ACCEPTS, targets THIS authority, is confirmed by a Delegate
        # AuthorityRef from THIS grantor over THIS parent grant, and
        # carries the SAME evaluation cut as the grant itself. Every
        # Grant change for this authority in the transaction must bind
        # such a judgment — the check is order-independent (N2-R9).
        grant_changes = [pre[o][1] for o in rev_recs[c_idx]
                         if (e := pre.get(o)) is not None
                         and e[0] == "AuthorityChange"
                         and e[1].get("kind") == "Grant"
                         and e[1].get("authority") == aid]
        if not grant_changes:
            return False
        for grant_change in grant_changes:
            jref = grant_change.get("judgment")
            jentry = pre.get(jref) if isinstance(jref, str) else None
            if jentry is None or jentry[0] != "Judgment" \
                    or jref not in rev_recs[c_idx]:
                return False
            jp = jentry[1]
            jconf = jp.get("confirmation")
            jcut = jp.get("evaluation_cut")
            jtgt = jp.get("target")
            if jp.get("level") != "Level2" \
                    or jp.get("conclusion") != "Accept" \
                    or not isinstance(jconf, dict) \
                    or jconf.get("operation") != "Delegate" \
                    or jconf.get("grant") != pg \
                    or jconf.get("principal") != ap.get("grantor") \
                    or jcut != gcut \
                    or not isinstance(jtgt, dict) \
                    or jtgt.get("kind") != "authority" \
                    or jtgt.get("authority") != aid:
                return False
        pidx = pub_idx.get(pg)
        if pidx is None or pidx >= c_idx \
                or verified_rev.get(pg, c_idx) < c_idx:
            return False
        child_ops = _str_list(ap.get("operations"))
        child_grantor = ap.get("grantor")
        aid = pg
    return False


def _verified_revocations(pre, revs, pub_idx, genesis_auths):
    """authority -> earliest verified Revoke publish index, scanning
    revisions in order so a Revoke only sees revocations verified in
    EARLIER revisions (SE-2: revocations take effect from the next
    revision; N2-R10)."""
    verified_rev = {}
    for i in range(len(revs)):
        newly = []
        for o in revs[i][1]:
            e = pre.get(o)
            if e is None or e[0] != "AuthorityChange" \
                    or e[1].get("kind") != "Revoke":
                continue
            aid_r = e[1].get("authority")
            if isinstance(aid_r, str) and _revoke_verified(
                    pre, e[1], aid_r, i, revs, pub_idx, verified_rev,
                    genesis_auths):
                newly.append(aid_r)
        for a2 in newly:
            verified_rev.setdefault(a2, i)
    return verified_rev


def _authority_ref_valid(pre, conf, operation, revs, pub_idx,
                         verified_rev, genesis_auths):
    """Whether AuthorityRef `conf` establishes `operation` in the
    publish-time view `pre` (SE-1/SE-2, N2-R6/R10): canonical
    {principal, grant, operation} naming an Authority that holds the
    operation for that principal under a whole-domain scope and heads
    a valid delegation chain. Shared by retraction grants, revoke
    granters, and confirmed-judgment validation (N2-R12)."""
    if not isinstance(conf, dict) or conf.get("operation") != operation:
        return False
    grant = conf.get("grant")
    if not isinstance(grant, str) or grant not in pre:
        return False
    grt, gp = pre[grant]
    if grt != "Authority" \
            or operation not in _str_list(gp.get("operations")) \
            or gp.get("principal") != conf.get("principal") \
            or not _scope_whole_domain(gp.get("scope")):
        return False
    return _delegation_chain_valid(pre, grant, revs, pub_idx,
                                   verified_rev, genesis_auths)


def _retraction_valid(pre, p, parent_rid, genesis_auths, revs):
    """A LinkRetraction only counts when its confirmation establishes
    RetractLink authority AT PUBLICATION TIME, in the canonical Surv
    IR form: `confirmation` IS the AuthorityRef {principal, grant,
    operation} and `evaluation_cut` is a top-level CutRef (N2-R5).
    `pre` is the object view at the parent revision of the revision
    that first published the retraction; the retracted RealizationLink
    must already exist in that view (a retraction published before its
    link cannot kill a later-published link), and the evaluation_cut's
    ledger_revision must name that same revision. A grant revoked
    AFTER publication does not revive the link; a grant first visible
    later cannot retroactively validate it.

    The grant chain is validated as a delegation chain (SE-1/SE-2,
    N2-R6): every non-root Authority carries grantor, grant_cut and
    parent_grant; each step's granter must be the parent grant's
    principal, the parent must hold Delegate, and the child's
    operations must be a subset of the parent's; the chain must
    terminate at a REAL genesis authority (grantor/grant_cut/
    parent_grant all omitted AND published in the genesis revision —
    `genesis_auths`). Missing, mistyped, cyclic, revoked, or
    non-whole-domain-scoped authorities invalidate it.

    N2-R7: each non-root Authority must ALSO have been a valid
    delegation AT ITS OWN publish revision — its grant_cut must name
    the parent of the revision that first published it, an
    AuthorityChange{kind:Grant} for it must share that transaction,
    and its parent grant must already have been published and not yet
    revoked by then. A child grant imported before its parent is
    therefore inert even if the parent exists by retraction time."""
    conf = p.get("confirmation")
    if not isinstance(conf, dict) \
            or conf.get("operation") != "RetractLink":
        return False
    cut = p.get("evaluation_cut")
    if not isinstance(cut, dict) \
            or cut.get("ledger_revision") != parent_rid:
        return False
    link = p.get("link")
    if not isinstance(link, str) or link not in pre \
            or pre[link][0] != "RealizationLink":
        return False
    # publish-time views: the delegation chain and the verified
    # revocation set are evaluated against the same helpers the write
    # path uses (N2-R10)
    pub_idx = _pub_index(revs)
    verified_rev = _verified_revocations(pre, revs, pub_idx,
                                         genesis_auths)
    return _authority_ref_valid(pre, conf, "RetractLink", revs, pub_idx,
                                verified_rev, genesis_auths)


def _revision_chain(ledger, rid):
    """(revision_id, record-id set) pairs of every Revision from
    genesis up to `rid`, oldest first — the ledger-side publish
    ancestry a fixed-cut query can still consult (PL-4: records
    only, no jj)."""
    revs = []
    cur = rid
    while cur is not None:
        rtype, payload = ledger.get_object(cur)
        if rtype != "Revision":
            break
        revs.append((cur, set(payload.get("records") or [])))
        cur = payload.get("parent")
    revs.reverse()
    return revs


def _retraction_pre_objects(ledger, revs, upto_idx):
    """Authority/AuthorityChange/Judgment/RealizationLink/
    ContextSnapshot objects visible BEFORE revision `upto_idx` — the
    publish-time view a LinkRetraction's authority, its target link,
    and the Grant/Revoke changes' bound judgments must be validated
    against (N2-R4/R5/R7/R10)."""
    wanted = set()
    for _rid, recs in revs[:upto_idx]:
        wanted |= recs
    out = {}
    for oid in wanted:
        rt, p = ledger.get_object(oid)
        if rt in ("Authority", "AuthorityChange", "Judgment",
                  "RealizationLink", "ContextSnapshot", "Ruleset",
                  "Conflict"):
            out[oid] = (rt, p)
    return out


def _revoke_verified(pre, change, aid, i, revs, pub_idx, verified_rev,
                     genesis_auths):
    """Whether the Revoke AuthorityChange `change` (payload) naming
    authority `aid`, published in revision index `i`, is a VERIFIED
    revocation — the canonical shape `gj revoke` issues (SE-2,
    N2-R10): a confirmed Level-2 ACCEPT judgment in the same
    transaction targeting `aid`, confirmed by a Delegate AuthorityRef
    whose grant heads a VALID delegation chain at that revision
    (same contract as a retraction grant — legitimately issued,
    ancestors unrevoked, and the target inside its subtree; the root
    grant itself is not revocable, matching the CLI), and whose
    evaluation_cut equals the cut sealed by the transaction's single
    ContextSnapshot observed at the publish revision's parent.
    `verified_rev` holds revocations verified in EARLIER revisions
    only — revokes in one revision cannot see each other."""
    if i == 0 or not isinstance(aid, str):
        return False
    a_pub = pub_idx.get(aid)
    if a_pub is None or a_pub >= i:
        return False
    ae = pre.get(aid)
    # `gj revoke` refuses the root grant (no parent_grant) — mirror it
    if ae is None or ae[0] != "Authority" \
            or not ae[1].get("parent_grant"):
        return False
    jref = change.get("judgment")
    jentry = pre.get(jref) if isinstance(jref, str) else None
    if jentry is None or jentry[0] != "Judgment" \
            or jref not in revs[i][1]:
        return False
    jp = jentry[1]
    jconf = jp.get("confirmation")
    jtgt = jp.get("target")
    if jp.get("level") != "Level2" \
            or jp.get("conclusion") != "Accept" \
            or not isinstance(jconf, dict) \
            or jconf.get("operation") != "Delegate" \
            or not isinstance(jtgt, dict) \
            or jtgt.get("kind") != "authority" \
            or jtgt.get("authority") != aid:
        return False
    # the transaction's ContextSnapshot seals the cut the judgment
    # must carry — exactly one, observed at the publish revision's
    # parent, matched in full
    ctxs = [o for o in revs[i][1]
            if (e := pre.get(o)) is not None
            and e[0] == "ContextSnapshot"]
    if len(ctxs) != 1:
        return False
    _, cp = pre[ctxs[0]]
    if cp.get("as_of_revision") != revs[i - 1][0] \
            or jp.get("evaluation_cut") != {
                "ledger_revision": revs[i - 1][0],
                "operation": cp.get("operation"),
                "context": ctxs[0],
                "ruleset": cp.get("ruleset")}:
        return False
    g = jconf.get("grant")
    principal = jconf.get("principal")
    if not isinstance(g, str) or not isinstance(principal, str) \
            or change.get("recorder") != principal:
        return False
    g_pub = pub_idx.get(g)
    if g_pub is None or g_pub >= i:
        return False
    ge = pre.get(g)
    if ge is None or ge[0] != "Authority" \
            or "Delegate" not in _str_list(ge[1].get("operations")) \
            or ge[1].get("principal") != principal \
            or not _scope_whole_domain(ge[1].get("scope")):
        return False
    # the granter must head a VALID delegation chain at this revision —
    # legitimately issued and with no verified-revoked ancestor — the
    # same contract a retraction grant is held to (N2-R10)
    if not _delegation_chain_valid(pre, g, revs, pub_idx, verified_rev,
                                   genesis_auths):
        return False
    # the revoked authority must sit inside the granter's delegation
    # subtree at issuance — `gj revoke`'s contract
    chain = aid
    seen = set()
    descendant = False
    while isinstance(chain, str) and chain in pre and chain not in seen:
        seen.add(chain)
        node_pub = pub_idx.get(chain)
        if node_pub is None or node_pub >= i:
            break
        if chain == g:
            descendant = True
            break
        ce = pre.get(chain)
        if ce is None or ce[0] != "Authority":
            break
        chain = ce[1].get("parent_grant")
    return descendant


def _genesis_authorities(ledger, revs):
    """AuthorityIds published in the genesis revision — the only valid
    delegation-chain roots (SE-1)."""
    out = set()
    if revs:
        for o in revs[0][1]:
            if ledger.get_object(o)[0] == "Authority":
                out.add(o)
    return out


def _authority_views(ledger, revs, first_idx, genesis_auths):
    """ Lazily-built per-publish-revision authority views shared by
    the confirmed-record checks: `(pre, verified_rev, tx_ctx)` where
    `pre` is the object view before that revision, `verified_rev` the
    revocations verified within it, and `tx_ctx` the single
    ContextSnapshot the revision's transaction sealed (oid, payload)
    or None."""
    pub_idx = _pub_index(revs)
    views = {}

    def view(u_idx):
        if u_idx not in views:
            pre = _retraction_pre_objects(ledger, revs, u_idx)
            verified_rev = _verified_revocations(
                pre, revs, pub_idx, genesis_auths)
            ctxs = []
            for o in revs[u_idx][1]:
                e = ledger.get_object(o)
                if e[0] == "ContextSnapshot":
                    ctxs.append((o, e[1]))
            views[u_idx] = (pre, verified_rev,
                            ctxs[0] if len(ctxs) == 1 else None)
        return views[u_idx]

    return view


def _cut_matches_publish(cut, parent_rid, tx_ctx):
    """PL-5/N2-R13: a record's evaluation_cut must name the parent
    revision of its first publish revision and the single
    ContextSnapshot that transaction sealed, with matching
    coordinates — the canonical shape `gj confirm`/edge commands
    issue."""
    if not isinstance(cut, dict) \
            or cut.get("ledger_revision") != parent_rid:
        return False
    if tx_ctx is None or cut.get("context") != tx_ctx[0]:
        return False
    _oid, cp = tx_ctx
    return cp.get("as_of_revision") == parent_rid \
        and cp.get("operation") == cut.get("operation") \
        and cp.get("ruleset") == cut.get("ruleset")


def _ruleset_at(pre, oid):
    """The cut's Ruleset must be visible AT THE PUBLISH PARENT — a
    Ruleset object stored later cannot retroactively validate an
    earlier fixed cut (N2-R14, PL-4/5)."""
    return isinstance(oid, str) \
        and pre.get(oid, (None, None))[0] == "Ruleset"


def _dual_edge_authority(pre, principal, revs, pub_idx, verified_rev,
                         genesis_auths):
    """SE-2 (N2-R14): a principal that can confirm BOTH judgments and
    edges in the same whole-domain scope may confirm an edge whose
    `from` judgment it did not confirm. Each operation needs its own
    valid delegation chain in `pre`."""
    if not isinstance(principal, str):
        return False
    j_ok = e_ok = False
    for aid, (rt, ap) in pre.items():
        if rt != "Authority" or ap.get("principal") != principal \
                or not _scope_whole_domain(ap.get("scope")) \
                or not _delegation_chain_valid(
                    pre, aid, revs, pub_idx, verified_rev,
                    genesis_auths):
            continue
        ops = set(_str_list(ap.get("operations")))
        j_ok = j_ok or "ConfirmJudgment" in ops
        e_ok = e_ok or "ConfirmEdge" in ops
        if j_ok and e_ok:
            return True
    return False


def _confirmed_sets(ledger, objs, revs, first_idx, genesis_auths):
    """(valid_confirmed, valid_edges): ids of Judgments and dialectic
    edge records whose confirmation establishes the required authority
    AT THEIR OWN publish revision's parent (VS-1, SE-2, N2-R12/R13/R14).

    A Judgment's `confirmation` IS the AuthorityRef and must establish
    ConfirmJudgment; an edge's `confirmation` is an EdgeConfirmation
    whose `authority` AuthorityRef must establish ConfirmEdge AND whose
    principal must be the `from` judgment's confirmer or hold both
    ConfirmJudgment and ConfirmEdge (SE-2). Both must also carry the
    canonical evaluation_cut sealed by the single ContextSnapshot of
    their publish transaction, naming a Ruleset visible at that parent
    (PL-4/5). Records with no establishable publish parent, a
    missing/malformed confirmation, a stale cut, or a grant that was
    never validly issued are NOT confirmed — they stay visible as
    candidates/records but never enter any derivation. Being
    publish-time, a later revocation does not unconfirm them."""
    view = _authority_views(ledger, revs, first_idx, genesis_auths)
    pub_idx = _pub_index(revs)
    valid_judgments = set()
    edge_pending = []

    def check(oid, rt, p, is_judgment):
        """Shared publish-time validation; returns
        (aref, pre, verified_rev) or None."""
        conf = p.get("confirmation")
        if not isinstance(conf, dict):
            return None
        if is_judgment:
            aref, cut, operation = conf, p.get("evaluation_cut"), \
                "ConfirmJudgment"
        else:
            aref = conf.get("authority")
            cut = conf.get("evaluation_cut")
            operation = "ConfirmEdge"
            if not isinstance(aref, dict):
                return None
        u_idx = first_idx.get(oid)
        if u_idx is None or u_idx == 0:
            return None
        pre, verified_rev, tx_ctx = view(u_idx)
        parent_rid = revs[u_idx - 1][0]
        if not _cut_matches_publish(cut, parent_rid, tx_ctx):
            return None
        if not _ruleset_at(pre, cut.get("ruleset")):
            return None
        if not _authority_ref_valid(pre, aref, operation, revs, pub_idx,
                                    verified_rev, genesis_auths):
            return None
        return aref, pre, verified_rev

    for oid, (rt, p) in objs.items():
        if rt == "Judgment":
            if check(oid, rt, p, True) is not None:
                valid_judgments.add(oid)
        elif rt in _EDGE_TYPES:
            edge_pending.append((oid, rt, p))

    valid_edges = set()
    for oid, rt, p in edge_pending:
        res = check(oid, rt, p, False)
        if res is None:
            continue
        aref, pre, verified_rev = res
        # N2-R15: both endpoints must already be valid AT the edge's
        # own publish parent — judgment endpoints must be confirmed
        # there, a conflict endpoint merely visible. An edge published
        # before its endpoints cannot retroactively take effect.
        frm = p.get("from")
        fp = pre.get(frm) if isinstance(frm, str) else None
        if fp is None or fp[0] != "Judgment" \
                or frm not in valid_judgments:
            continue
        to = p.get("to")
        tp = pre.get(to) if isinstance(to, str) else None
        if rt in ("Resolves", "AcknowledgesTension"):
            if tp is None or tp[0] != "Conflict":
                continue
            # N2-R16: the same per-type contract `gj resolves` /
            # `gj acknowledges` enforce — the from-judgment must
            # target THIS conflict, must not be its own participant,
            # and the conflict kind must match the edge type. A
            # crafted edge cannot resolve a conflict its own
            # participant authored.
            cp = tp[1]
            cparts = _conflict_parts(cp)
            if cparts is None:
                continue
            parts = cparts
            jt = fp[1].get("target") or {}
            if frm in parts \
                    or not (isinstance(jt, dict)
                            and jt.get("kind") == "conflict"
                            and jt.get("conflict") == to):
                continue
            if rt == "Resolves":
                sel = p.get("selected")
                if cp.get("kind") == "GoalTradeoff" \
                        or not isinstance(sel, list) or not sel \
                        or not all(isinstance(s, str) for s in sel) \
                        or not set(sel) <= parts:
                    continue
            elif cp.get("kind") != "GoalTradeoff":
                continue
        else:
            if tp is None or tp[0] != "Judgment" \
                    or to not in valid_judgments:
                continue
            # N2-R16: self-attack/self-qualification — the same
            # rejection the issuing commands apply
            if rt in ("Defeats", "Qualifies") and frm == to:
                continue
        # SE-2 (N2-R14): the edge's confirmer is the `from`
        # judgment's confirmer, or a principal holding both
        # ConfirmJudgment and ConfirmEdge at the publish parent
        confirmer = None
        fc = fp[1].get("confirmation")
        if isinstance(fc, dict):
            confirmer = fc.get("principal")
        principal = aref.get("principal")
        if confirmer != principal and not _dual_edge_authority(
                pre, principal, revs, pub_idx, verified_rev,
                genesis_auths):
            continue
        valid_edges.add(oid)
    return valid_judgments, valid_edges


def _confirmed_judgments(ledger, objs, revs, first_idx, genesis_auths):
    """Ids of Judgments whose `confirmation` establishes
    ConfirmJudgment authority at their own publish parent — see
    `_confirmed_sets` (VS-1, N2-R12)."""
    return _confirmed_sets(ledger, objs, revs, first_idx,
                           genesis_auths)[0]


def _confirmed_sets_at(ledger, rid, objs=None):
    """(valid_confirmed, valid_edges) at `rid` — see `_confirmed_set`."""
    if objs is None:
        objs = ledger.visible_objects(rid)
    revs = _revision_chain(ledger, rid)
    first_idx = {}
    for i, (_r, recs) in enumerate(revs):
        for o in recs:
            first_idx.setdefault(o, i)
    return _confirmed_sets(
        ledger, objs, revs, first_idx,
        _genesis_authorities(ledger, revs))


def _confirmed_set(ledger, rid, objs=None):
    """Verified confirmed JudgmentIds visible at `rid` — the same
    publish-time contract `why` applies (VS-1, N2-R12), shared with
    the write path so replay/resolvers cannot accept a confirmation
    `why` would reject (N2-R13)."""
    return _confirmed_sets_at(ledger, rid, objs)[0]


def _validated_restore_source(objs, dst, rid, first_idx):
    """The Undo record `rid`'s restore_source when it is a usable
    restore partner for destination anchor `dst`, else None — shared
    by the provenance walk (N2-R6) and the restore_unknown diagnostic
    (N2-R4/R5). Requirements: dst has a commit; restore_source names a
    visible same-change anchor realizing the same commit that passes
    the common anchor/snapshot check; and that anchor was published
    BEFORE the Undo record's own publish revision (it had to exist at
    issuance)."""
    c = _anchor_commit(objs, dst)
    rp = objs.get(rid, (None, {}))[1]
    rp = rp if isinstance(rp, dict) else {}
    rs = rp.get("restore_source")
    ra = objs.get(rs) if isinstance(rs, str) else None
    u_idx = first_idx.get(rid)
    rs_idx = first_idx.get(rs) if isinstance(rs, str) else None
    if not (c is not None and ra is not None
            and ra[0] == "ChangeAnchor" and rs != dst
            and _anchor_endpoint(objs, rs) is not None
            and ra[1].get("change") == _anchor_change(objs, dst)
            and _anchor_commit(objs, rs) == c
            and u_idx is not None and rs_idx is not None
            and rs_idx < u_idx):
        return None
    return rs


def _realization_trace(objs, anchor_ids, anchor_id, sel_commit, revs):
    """N2 rewrite-aware provenance walk from the SELECTED anchor.

    Returns a dict with:
      same_version — same-change anchors realizing sel_commit (direct);
                     jj undo restores the exact prior commit, so the
                     restore source is identified by commit equality
      inherited    — {anchor: (rewrite record oids on the path)} reached
                     by walking non-Undo mappings backwards
      dead         — anchors cancelled by an Undo record whose
                     destination is on this lineage; their judgments
                     must not mix into the current conclusion
      unproven     — anchors related to this change's lineage (own
                     anchors plus endpoints of rewrite records
                     touching them) with no confirmed path
      restore_unknown — undo destinations on this lineage whose record
                     names no valid restore_source anchor (same change,
                     same commit, op-ancestor of the undo op at
                     issuance, published before the record)
      records      — RewriteRecord oids examined by the walk
      dest_commits — commits of the mappings' destinations on examined
                     records (path-derived via_rewrite input)
      missing      — Diagnostic dicts for excluded/unproven anchors
                     and malformed rewrite records touching this
                     change's lineage
    """
    edges, invalid_records = _rewrite_edges(objs)
    # publish index of every record visible at this cut — needed both
    # by the walk (validated restore_source propagation, N2-R6) and by
    # the restore_unknown diagnostic below
    first_idx = {}
    for i, (_rid, recs) in enumerate(revs):
        for o in recs:
            first_idx.setdefault(o, i)
    if sel_commit is None:
        same_version = {anchor_id}
    else:
        same_version = {a for a in anchor_ids
                        if _anchor_commit(objs, a) == sel_commit}
        same_version.add(anchor_id)
    inherited = {}
    records_seen = set()
    visited = set(same_version)

    def walk(node, path):
        for src, kind, rid in edges.get(node, []):
            records_seen.add(rid)
            if kind == "Undo":
                # an Undo record never propagates provenance backward
                # to the undone version — but the walk DOES follow the
                # record's validated restore_source: the restored
                # version's provenance IS the source's provenance, so
                # a later edit on top of the restore still reaches the
                # original judgments (N2-R6)
                rs = _validated_restore_source(
                    objs, node, rid, first_idx)
                if rs is None or rs in same_version \
                        or (rs in visited and rs in inherited):
                    continue
                npath = path + (rid,)
                if rs not in inherited:
                    inherited[rs] = npath
                if rs not in visited:
                    visited.add(rs)
                    walk(rs, npath)
                continue
            npath = path + (rid,)
            if src in same_version \
                    or (src in visited and src in inherited):
                continue
            if src not in inherited:
                inherited[src] = npath
            if src not in visited:
                visited.add(src)
                walk(src, npath)

    # every same-version anchor is a valid root: a re-observed anchor
    # has no incoming records of its own, but the version's provenance
    # is the union of the confirmed paths that produced this commit
    for start in sorted(same_version):
        walk(start, ())
    eligible = same_version | set(inherited)
    dead = set()
    for dst, lst in edges.items():
        if dst not in eligible:
            continue
        for src, kind, _rid in lst:
            if kind == "Undo" and src not in eligible:
                dead.add(src)
    # anchors related to this change's lineage: own anchors plus every
    # endpoint of rewrite records touching them — record-level
    # sources/destinations are used here (not just validated mapping
    # edges) so records whose mappings were skipped still surface
    # their endpoints as unproven diagnostics
    related = set(anchor_ids)
    for _rid, (rt, rp) in objs.items():
        if rt != "RewriteRecord":
            continue
        ends = {x for x in (list(rp.get("sources") or [])
                            + list(rp.get("destinations") or []))
                if isinstance(x, str)}
        if ends & set(anchor_ids):
            related |= ends
    related = {a for a in related
               if objs.get(a, (None, {}))[0] == "ChangeAnchor"}
    unproven = related - eligible - dead
    # an undo destination on this lineage needs a NAMED restore
    # source: the record's restore_source must resolve to a visible
    # same-change anchor realizing the same commit — chosen at
    # issuance after an op-graph ancestry check (N2-R4), which the
    # record persists for fixed-cut evaluation (N2-R5). The named
    # anchor must ALSO have been published before the Undo record's
    # own publish revision — a record cannot name a partner that did
    # not exist yet, no matter how well its commit matches. Ledger
    # publish order proves nothing about jj op order: a post-undo
    # re-observation published before a delayed Undo record is not a
    # restore source, and a same-commit anchor published later still
    # serves direct same_version links without establishing undo
    # provenance.
    restore_unknown = set()
    for dst, lst in edges.items():
        if dst not in eligible:
            continue
        for _src, kind, rid in lst:
            if kind != "Undo":
                continue
            if _validated_restore_source(objs, dst, rid, first_idx) \
                    is None:
                restore_unknown.add(dst)
    # N2-R5: malformed rewrite records touching this change's lineage
    # are reported and yield no edges — the same record-level touch
    # rule as `related` above scopes the diagnostic
    own_anchors = set(anchor_ids)
    invalid_missing = []
    invalid_oids = set()
    for oid, reason, ends in sorted(invalid_records):
        invalid_oids.add(oid)
        touch = ends & own_anchors
        if not touch:
            continue
        rel = sorted(a for a in touch
                     if objs.get(a, (None, {}))[0] == "ChangeAnchor")
        invalid_missing.append(
            {"code": "rewrite-record-invalid",
             "detail": f"rewrite record {oid} rejected at read time "
                       f"({reason}); its mappings yield no edges",
             "related": rel})
    # N2-R27/R28 split lineage: a split child keeps a new change id.
    # At observation time _sync_jj persists a verified origin record —
    # kind=Split whose destinations name this change's anchor and
    # whose origin_change is the split parent confirmed against jj
    # before/after state — so unrelated changes observed at the same
    # operation are never claimed. Report each UNRESOLVED origin
    # record: the correspondence is resolved once a validated
    # RewriteMapping edge links an anchor of the same origin_change
    # into this change's anchors (e.g. an explicit `gj rewrite`).
    anchor_change = {}
    for a, (art, ap) in objs.items():
        if art == "ChangeAnchor" and isinstance(ap.get("change"), str):
            anchor_change[a] = ap["change"]
    origin_splits = {}
    for oid, (rt, rp) in objs.items():
        if rt != "RewriteRecord" or rp.get("kind") != "Split" \
                or oid in invalid_oids:
            continue
        oc = rp.get("origin_change")
        if not isinstance(oc, str):
            continue
        dsts = {x for x in (rp.get("destinations") or [])
                if isinstance(x, str)}
        # records carrying origin_change were already validated as
        # birth records by _rewrite_edges — invalid ones sit in
        # invalid_oids and never reach this point (N2-R31)
        if dsts & own_anchors:
            origin_splits[oid] = oc
    unresolved_splits = {}
    for oid, oc in origin_splits.items():
        # the correspondence must map INTO this change's birth anchor
        # — the destination the origin record itself names — not just
        # any later anchor of the change (N2-R29)
        birth_dsts = {x for x in (objs[oid][1].get("destinations") or [])
                      if isinstance(x, str)} & own_anchors
        resolved = any(
            anchor_change.get(src) == oc
            for dst in birth_dsts
            for src, _kind, _rid in edges.get(dst, []))
        if not resolved:
            unresolved_splits[oid] = oc
    split_missing = []
    if unresolved_splits:
        rel = sorted(
            a for oid in unresolved_splits
            for a in (objs[oid][1].get("destinations") or [])
            if isinstance(a, str) and a in own_anchors)
        split_missing.append(
            {"code": "split-correspondence-unknown",
             "detail": "this change was produced by a split whose "
                       "per-part correspondence is not recorded; "
                       "inherited provenance stays unresolved",
             "related": rel})
    missing = [
        {"code": "anchor-undone",
         "detail": "anchor is the source of an Undo rewrite on this "
                   "lineage; its judgments are excluded",
         "related": [a]}
        for a in sorted(dead)] + [
        {"code": "provenance-unproven",
         "detail": "no confirmed rewrite path links this version to "
                   "the selected anchor; its judgments are excluded",
         "related": [a]}
        for a in sorted(unproven)] + [
        {"code": "undo-restore-unknown",
         "detail": "the restored version's commit has no same-change "
                   "partner anchor; its provenance cannot be "
                   "established",
         "related": [a]}
        for a in sorted(restore_unknown)] + invalid_missing \
        + split_missing
    return {"same_version": same_version, "inherited": inherited,
            "dead": dead, "unproven": unproven,
            "restore_unknown": restore_unknown,
            "records": records_seen,
            "origin_splits": unresolved_splits,
            "missing": missing}


def _snapshot_coords_ok(objs, snapshot_oid, change_id, operation, root):
    """CA-2 shared snapshot validator — reused by live anchor selection
    and rewrite-endpoint/provenance checks, where external corroboration
    is part of observation. The referenced object must pass the
    ledger-only reference check AND its recorded tree must equal the
    commit's real tree identity (replace refs disabled)."""
    if not _snapshot_ref_ok(objs, snapshot_oid, change_id, operation):
        return False
    return _tree_state(objs[snapshot_oid][1], root) == "Corroborated"


def _rewrite_kind(desc, old_commit, new_commit, root):
    """CA-3 kind: the op description is the cited source; the parent-set
    diff is only a fallback when it carries no recognizable keyword."""
    d = desc.lower()
    if "split" in d:
        return "Split"
    if "squash" in d:
        return "Squash"
    if "restore" in d or "undo" in d:
        return "Undo"
    if "rebase" in d:
        return "Rebase"
    if old_commit:
        try:
            if set(jjinfo.parent_commits(old_commit, cwd=root)) != \
                    set(jjinfo.parent_commits(new_commit, cwd=root)):
                return "Rebase"
        except jjinfo.JjError:
            pass
    return "Amend"


def _op_anc(opmap, ancestor, descendant):
    """Proper-ancestor check on an already-fetched op map
    {op: (parents, desc)} — ops outside the fetched window dead-end
    the walk (N2-R4)."""
    if ancestor == descendant:
        return False
    seen = set()
    stack = list((opmap.get(descendant) or ((), ""))[0])
    while stack:
        cur = stack.pop()
        if cur == ancestor:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend((opmap.get(cur) or ((), ""))[0])
    return False


def _restore_source_for(objs, dst_change, dst_commit, dst_oid,
                        after_op, opmap):
    """Anchor oid of the pre-undo partner for an Undo record's
    destination: a same-change anchor realizing the SAME commit whose
    operation is a proper ancestor of the undo operation on the jj op
    graph (N2-R4). `dst_*` are passed explicitly because the
    destination anchor may be published in the same transaction and
    not yet visible. Deterministic (lowest oid) when several qualify;
    None when none does — the restored version's provenance then
    stays honestly unknown."""
    if opmap is None or dst_commit is None:
        return None
    cands = []
    for oid, (rt, p) in objs.items():
        if rt != "ChangeAnchor" or oid == dst_oid \
                or p.get("change") != dst_change:
            continue
        if _anchor_commit(objs, oid) != dst_commit:
            continue
        op = p.get("operation")
        if not isinstance(op, str) \
                or not _op_anc(opmap, op, after_op):
            continue
        cands.append(oid)
    return sorted(cands)[0] if cands else None


def _rewrite_tx(kind, before_op, after_op, src_oid, dst_oid, op_desc,
                restore_source=None):
    mapping = records.mk("RewriteMapping", source=src_oid,
                         destination=dst_oid)
    rewrite = records.mk(
        "RewriteRecord", kind=kind, before=before_op, after=after_op,
        sources=[src_oid], destinations=[dst_oid], mappings=[mapping],
        provenance=canon.artifact_hash(
            f"{op_desc}\x00{before_op}\x00{after_op}".encode()))
    if restore_source is not None:
        rewrite["restore_source"] = restore_source
    return (f"rewrite:{src_oid[:12]}", "RewriteRecord", rewrite)


def _sync_jj(ledger, root, actor, rev="@"):
    """Ensure the ledger has a ChangeAnchor for rev's current jj operation.

    Idempotent: if an anchor already exists for (change, operation), nothing
    is published. Otherwise publishes RealizationSnapshot + ChangeAnchor and,
    when prior anchors exist under older operations, RewriteRecord lineage.

    CA-3 reliable correspondence: the jj op log is walked between the most
    recent recorded operation and the current one. Each operation that
    actually changed this change's commit gets its own
    snapshot+anchor+RewriteRecord with the kind/provenance of *that*
    operation (split/squash/undo/rebase/amend). Ops that left the commit
    untouched are skipped; children of a split keep their own change ids
    and are never auto-mapped (confirmed mappings go through `gj rewrite`).
    When the recorded operation cannot be located in the op log (truncated
    history), the previous all-prior-anchors fallback is kept.
    Returns an info dict; "published" indicates whether a revision was added.
    """
    operation, op_desc = jjinfo.current_op_info(root)
    # PL-5: resolve the rev AT the observed operation so the commit and
    # operation coordinates come from one pinned observation.
    change_id, commit_id = jjinfo.rev_template_at_op(rev, operation,
                                                     cwd=root)

    def decide(_head, objs):
        """Runs inside the publish flock: the (change, operation) anchor
        lookup and the publish are atomic, so two concurrent observers
        cannot both miss and publish duplicate anchors (spec ID-5 style
        check-and-publish)."""
        for oid, (rt, p) in objs.items():
            if rt == "ChangeAnchor" and p.get("change") == change_id \
                    and p.get("operation") == operation:
                # N1/R9: an existing anchor must agree with the pinned
                # observation — its snapshot must be a
                # RealizationSnapshot whose (change, operation, commit)
                # triple AND tree hash match what this (change,
                # operation) realized (CA-2). A disagreement means the
                # stored record cannot be trusted for this query.
                snap = p.get("snapshot")
                sp = objs[snap][1] if snap in objs else {}
                if not _snapshot_coords_ok(
                        objs, snap, change_id, operation, root) \
                        or sp.get("commit") != commit_id:
                    raise LedgerError(
                        f"existing anchor {oid[:12]} snapshot disagrees "
                        "with the pinned observation")
                return ("exists", {"published": False, "anchor": oid,
                                   "change": change_id, "commit": commit_id,
                                   "operation": operation,
                                   "snapshot": p.get("snapshot")})

        prior = {p["operation"]: (oid, p) for oid, (rt, p) in objs.items()
                 if rt == "ChangeAnchor" and p.get("change") == change_id}

        steps = []        # (op_id, desc, commit_id) chronological, commit-changing
        degraded = False  # ancestry unavailable -> anchor only, no mappings
        opmap = None      # {op: (parents, desc)} for restore_source checks
        chain_anchor = chain_op = chain_commit = None
        try:
            ops = jjinfo.op_log(root)
        except jjinfo.JjError:
            ops = None
        if ops is not None and prior:
            # CA-3/M2: rewrite mappings may only link operations lying
            # on ONE parent-edge path from the current operation back to
            # the newest recorded anchor. A flat newest-first slice of
            # `jj op log` would linearize sibling branches at merges —
            # an op that is merely "also an ancestor" is not ordered
            # relative to the path. v0 is conservative: a branch point,
            # a missing op (truncated window), or a non-unique commit
            # resolution degrades to unknown provenance — the anchor is
            # still published, mappings are not.
            opmap = {o: (ps, d) for o, ps, d in ops}
            path = []        # ops strictly between current and pred,
                            # walk order (newest -> oldest)
            descs = {}
            pred_op = None
            seen = {operation}
            cur = operation
            while True:
                if cur != operation and cur in prior:
                    pred_op = cur
                    break
                if cur not in opmap:
                    degraded = True      # outside the fetched window
                    break
                parents, desc = opmap[cur]
                descs[cur] = desc
                if cur != operation:
                    path.append(cur)
                if len(parents) != 1:
                    # 0 parents = root without a recorded anchor;
                    # >1 = merge — the path cannot be ordered uniquely
                    degraded = True
                    break
                nxt = parents[0]
                if nxt in seen:
                    degraded = True      # op-log cycle (corrupt)
                    break
                seen.add(nxt)
                cur = nxt
            if degraded or pred_op is None:
                degraded = True
            else:
                pred_oid, pred_p = prior[pred_op]
                chain_anchor, chain_op = pred_oid, pred_op
                snap = pred_p.get("snapshot")
                snap_ok = isinstance(snap, str) and snap in objs
                sp = objs[snap][1] if snap_ok else {}
                chain_commit = sp.get("commit") \
                    if isinstance(sp, dict) else None
                # R10: the predecessor must pass the same CA-2 checks
                # before it can SOURCE a rewrite — type, (change,
                # operation) coordinates, and tree identity. A snapshot
                # that resolves but disagrees is a KNOWN mismatch: fail
                # before publication. An absent/unresolvable snapshot or
                # an uncorroborated commit is unavailable history: the
                # new anchor still publishes, provenance stays unknown.
                pc = jjinfo.commit_at_op(change_id, pred_op, cwd=root) \
                    if snap_ok else None
                if not snap_ok or pc is None:
                    degraded = True
                elif not _snapshot_ref_ok(
                        objs, snap, change_id, pred_op):
                    # a resolvable but malformed reference is a KNOWN
                    # mismatch — fail before publication (R11)
                    raise LedgerError(
                        f"recorded anchor {pred_oid[:12]} snapshot "
                        "disagrees with the realized commit")
                else:
                    tstate = _tree_state(objs[snap][1], root)
                    if tstate == "Diverged" or chain_commit != pc:
                        raise LedgerError(
                            f"recorded anchor {pred_oid[:12]} snapshot "
                            "disagrees with the realized commit")
                    if tstate == "Unavailable":
                        # the commit resolves but its tree cannot be
                        # corroborated — unavailable history degrades
                        # to unknown provenance, it is NOT a mismatch
                        degraded = True
                if not degraded:
                    # path is newest->oldest; thread oldest->newest so
                    # each step's old commit chains from the previous
                    for op_id in reversed(path):
                        c = jjinfo.commit_at_op(change_id, op_id,
                                                cwd=root)
                        if c is None:
                            # the change must resolve UNIQUELY at every
                            # op on the path — failure means ancestry
                            # cannot be validated, not stability
                            degraded = True
                            break
                        if c == chain_commit:
                            continue
                        steps.append((op_id, descs[op_id], c, chain_commit))
                        chain_commit = c
                    if degraded:
                        steps = []
                        chain_anchor = chain_op = chain_commit = None
        elif prior:
            degraded = True

        tx = []
        # intermediate rewrite steps, oldest first
        for op_id, desc, c, old_c in steps:
            sid, aid, snap_p, anchor_p = _anchor_objs(
                change_id, op_id, c, actor, root)
            if aid not in objs:
                tx.append((f"snapshot:{op_id[:12]}", "RealizationSnapshot",
                           snap_p))
                tx.append((f"anchor:{op_id[:12]}", "ChangeAnchor",
                           anchor_p))
            else:
                # R9: a previously recorded anchor for this op must pass
                # the same CA-2 validation before its snapshot is cited
                # as a rewrite endpoint — a mismatched reference means
                # stored provenance cannot be trusted.
                asp = objs[aid][1].get("snapshot")
                asp_p = objs[asp][1] if asp in objs else {}
                if not _snapshot_coords_ok(
                        objs, asp, change_id, op_id, root) \
                        or asp_p.get("commit") != c:
                    raise LedgerError(
                        f"recorded anchor {aid[:12]} snapshot disagrees "
                        "with the realized commit")
            kind = _rewrite_kind(desc, old_c, c, root)
            tx.append(_rewrite_tx(
                kind, chain_op, op_id, chain_anchor, aid, desc,
                restore_source=_restore_source_for(
                    objs, change_id, c, aid, op_id, opmap)
                if kind == "Undo" else None))
            chain_anchor, chain_op, chain_commit = aid, op_id, c
        # current operation's snapshot + anchor — always published:
        # the observation itself is valid even when rewrite ancestry
        # is not, so the anchor is kept and provenance stays unknown
        sid, aid, snap, anchor = _anchor_objs(change_id, operation,
                                              commit_id, actor, root)
        tx.append(("snapshot", "RealizationSnapshot", snap))
        tx.append(("anchor", "ChangeAnchor", anchor))
        if degraded:
            # do NOT fabricate mappings: every prior anchor is left
            # unlinked and the sync reports unknown provenance
            pass
        elif chain_anchor is not None and chain_commit != commit_id:
            # N2: the final step follows the same commit-change check as
            # intermediate steps — an operation that left this change's
            # commit untouched (e.g. describing another change) is a
            # re-observation, not a rewrite.
            kind = _rewrite_kind(op_desc, chain_commit, commit_id, root)
            tx.append(_rewrite_tx(
                kind, chain_op, operation, chain_anchor, aid, op_desc,
                restore_source=_restore_source_for(
                    objs, change_id, commit_id, aid, operation, opmap)
                if kind == "Undo" else None))
        # N2-R28: persist a verified split-birth record when this
        # change's anchor is a split child — confirmed by jj
        # resolution before/after the split op, never by shared op
        # coordinates, so unrelated changes observed at the same
        # operation are never claimed as split children.
        own_aids = {a for a, (t2, p2) in objs.items()
                    if t2 == "ChangeAnchor"
                    and p2.get("change") == change_id}
        own_aids.add(aid)
        have_origin = any(
            rt == "RewriteRecord" and _origin_record_ok(objs, rp)
            and {x for x in (rp.get("destinations") or [])
                 if isinstance(x, str)} & own_aids
            for _a, (rt, rp) in objs.items())
        if not have_origin:
            birth = jjinfo.split_birth(change_id, operation, cwd=root)
            if birth is not None:
                sop, before_op, parent_change, sop_commit = birth
                # N2-R29/R30: the origin destination is the child's
                # anchor AT the split op — the record's after
                # coordinate and its destination anchor's operation
                # agree. Reuse an existing or same-transaction anchor
                # at that coordinate (e.g. the current anchor when the
                # split op IS the observation op) so one coordinate
                # never yields two anchors.
                baid = _anchor_at_coord(
                    objs, tx, change_id, sop, sop_commit)
                if baid is None:
                    _bsid, baid, bsnap, banchor = _anchor_objs(
                        change_id, sop, sop_commit, actor, root)
                    tx.append((f"origin_snapshot:{sop[:12]}",
                               "RealizationSnapshot", bsnap))
                    tx.append((f"origin_anchor:{sop[:12]}",
                               "ChangeAnchor", banchor))
                origin = records.mk(
                    "RewriteRecord", kind="Split", before=before_op,
                    after=sop, sources=[], destinations=[baid],
                    mappings=[],
                    provenance=canon.artifact_hash(
                        f"split-birth\x00{parent_change}\x00{sop}"
                        .encode()),
                    origin_change=parent_change)
                tx.append((f"origin_split:{baid[:12]}",
                           "RewriteRecord", origin))
        info = {"anchor": aid, "snapshot": sid, "change": change_id,
                "commit": commit_id, "operation": operation,
                "rewrite_provenance": "unknown" if degraded else "op-log",
                "rewrites": [l for l, _, _ in tx
                             if l and l.startswith("rewrite:")]}
        return ("publish", tx, info)

    return ledger.publish_guarded(decide)


def cmd_observe(args):
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    info = _sync_jj(ledger, root, actor, args.rev or "@")
    print(json.dumps(info, indent=2))


def cmd_premise(args):
    """Record a premise. Default provider: file sha256. --ast FUNC uses a
    Python AST signature provider (key = ast:<path>:<func>)."""
    import hashlib
    ledger = Ledger.find()
    root = _jj_root()
    head = ledger.head()

    if args.ast:
        fpath = os.path.join(root, args.path)
        if not os.path.exists(fpath):
            raise LedgerError(f"no such file: {args.path}")
        sig = astsig.signature_of_file(fpath, args.ast)
        if sig is None:
            raise LedgerError(f"function {args.ast!r} not found in {args.path}")
        premise = records.mk(
            "Premise", key=f"ast:{args.path}:{args.ast}",
            expected=records.scalar_text(sig),
            provider="python-ast-signature",
            observation_condition="signature", baseline_revision=head)
        out_key = premise["key"]
    else:
        path = os.path.join(root, args.path)
        if not os.path.exists(path):
            raise LedgerError(f"no such file: {args.path}")
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        premise = records.mk(
            "Premise", key=args.key or args.path,
            expected=records.scalar_text(digest), provider="local-file-sha256",
            observation_condition="sha256", baseline_revision=head)
        out_key = premise["key"]

    # accumulate: carry over entries from the currently configured manifest,
    # replacing any prior entry with the same key (re-registration supersedes;
    # older manifests stay visible for judgments that bound them)
    entries = [premise]
    cur_mid = _latest_of(ledger, "PremiseManifest")
    if cur_mid:
        try:
            _, cur = ledger.get_object(cur_mid)
            entries = [e for e in cur.get("entries", [])
                       if e.get("key") != premise["key"]] + entries
        except (OSError, KeyError):
            pass
    manifest = records.mk("PremiseManifest", status="Declared", entries=entries)
    mid = records.oid("PremiseManifest", manifest)
    rid, _ = ledger.publish([("manifest", "PremiseManifest", manifest)])
    _save_cfg(ledger, PremiseManifest=mid)
    print(json.dumps({"revision": rid, "manifest": mid,
                      "premise": {"key": out_key,
                                  "expected": premise["expected"]["text_value"],
                                  "provider": premise["provider"]}},
                     indent=2))


def _eval_premise(entry, root, commit=None):
    """Re-observe a premise; return (status, detail).

    status is Fresh | Drifted | Unknown. Only a CONFIRMED difference is
    Drifted: an obtainable file whose content/signature mismatches, or a
    parseable Python file where a previously-present function is gone.
    Anything unobservable — missing file, permission error, parse
    failure, unresolvable key/provider — is Unknown, with `detail`
    carrying the reason ("missing", "unreadable: ...", "parse-failed",
    ...) instead of an observed value.

    `commit` pins observation to that jj commit's tree (N1) instead of
    the drifted working copy."""
    import hashlib
    provider = entry.get("provider")
    key = entry.get("key")
    expected = (entry.get("expected") or {}).get("text_value")

    if provider == "python-ast-signature":
        # key = ast:<path>:<func>
        try:
            _, rest = key.split("ast:", 1)
            path, func = rest.rsplit(":", 1)
        except (ValueError, AttributeError):
            return "Unknown", "unresolvable-key"
        if commit is not None:
            try:
                data = jjinfo.file_at_commit(commit, path, cwd=root)
            except jjinfo.JjError as e:
                return "Unknown", f"unreadable: {e}"
            if data is None:
                return "Unknown", "missing"
            try:
                source = data.decode("utf-8")
            except UnicodeDecodeError as e:
                return "Unknown", f"unreadable: {e}"
        else:
            fpath = os.path.join(root, path)
            try:
                with open(fpath, encoding="utf-8") as f:
                    source = f.read()
            except FileNotFoundError:
                return "Unknown", "missing"
            except OSError as e:
                return "Unknown", f"unreadable: {e.strerror or e}"
        try:
            actual = astsig.signature_of_source(source, func)
        except (SyntaxError, ValueError):
            return "Unknown", "parse-failed"
        if actual is None:
            # parsed fine, but the function recorded at baseline is gone
            return "Drifted", None
        return ("Fresh" if actual == expected else "Drifted"), actual

    if provider != "local-file-sha256":
        return "Unknown", f"unsupported-provider:{provider}"
    if commit is not None:
        try:
            data = jjinfo.file_at_commit(commit, key, cwd=root)
        except jjinfo.JjError as e:
            return "Unknown", f"unreadable: {e}"
        if data is None:
            return "Unknown", "missing"
        actual = hashlib.sha256(data).hexdigest()
        return ("Fresh" if actual == expected else "Drifted"), actual
    path = os.path.join(root, key)
    try:
        with open(path, "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return "Unknown", "missing"
    except OSError as e:
        return "Unknown", f"unreadable: {e.strerror or e}"
    return ("Fresh" if actual == expected else "Drifted"), actual


# --- fixed-cut observations (PM-1) ---
#
# ContextSnapshot.observations freezes an Observation payload per unique
# premise key at seal time: {key, provider, observation_condition,
# value?|unknown_reason?}. value holds the observed text (Fresh always,
# Drifted when a value was obtained); a Drifted entry with NO value is an
# observed absence (e.g. an ast function that parsed but is gone);
# unknown_reason marks anything unobservable.

def _capture_observations(ledger, root, objs, commit=None):
    """Observation payloads for every premise entry in the manifests
    visible in `objs`, deduped by (key, provider, observation_condition).
    `commit` pins observation to that jj commit's tree (N1)."""
    seen = set()
    out = []
    for _, (rt, man) in objs.items():
        if rt != "PremiseManifest":
            continue
        for e in man.get("entries", []):
            key = (e.get("key"), e.get("provider"),
                   e.get("observation_condition"))
            if key in seen:
                continue
            seen.add(key)
            status, detail = _eval_premise(e, root, commit=commit)
            obs = {"key": e.get("key"), "provider": e.get("provider"),
                   "observation_condition": e.get("observation_condition")}
            if status == "Unknown":
                obs["unknown_reason"] = detail
            elif status == "Fresh":
                obs["value"] = detail
            elif detail:
                # Drifted with an observed value; empty detail = parsed ok
                # but the recorded value is absent (ast function gone)
                obs["value"] = detail
            out.append(records.mk("Observation", **obs))
    return out


def _eval_premise_captured(entry, observations):
    """Evaluate one premise entry against CAPTURED observations only —
    never re-observes the working tree (PM-1: 歴史照会は観測し直さない)."""
    key = entry.get("key")
    provider = entry.get("provider")
    cond = entry.get("observation_condition")
    expected = (entry.get("expected") or {}).get("text_value")
    obs = next((o for o in observations
                if o.get("key") == key and o.get("provider") == provider
                and o.get("observation_condition") == cond), None)
    if obs is None:
        return "Unknown", "no-captured-observation"
    if obs.get("unknown_reason") is not None:
        return "Unknown", obs["unknown_reason"]
    if "value" in obs:
        actual = obs["value"]
        return ("Fresh" if actual == expected else "Drifted"), actual
    # captured observation with neither value nor reason = observed
    # absence (e.g. ast function present at baseline, gone at capture)
    return "Drifted", None


def _resolve_anchor_oid(objs, prefix):
    matches = [oid for oid, (rt, _)
               in objs.items()
               if rt == "ChangeAnchor" and oid.startswith(prefix)]
    if len(matches) != 1:
        raise LedgerError(
            f"expected exactly 1 ChangeAnchor matching {prefix!r}, "
            f"found {len(matches)}")
    return matches[0]


def cmd_rewrite(args):
    """Explicit RewriteRecord for operations jj cannot map on its own
    (split/squash/undo). The caller asserts the anchor correspondence;
    the record cites kind, both operations, and a provenance digest of
    the assertion. Idempotent: an identical record is not republished."""
    ledger = Ledger.find()
    root = _jj_root()
    head = ledger.head()
    objs = ledger.visible_objects(head)
    kind = args.kind
    if kind not in ("Amend", "Rebase", "Split", "Squash", "Undo"):
        raise LedgerError(f"invalid rewrite kind {kind!r}")
    sources = [_resolve_anchor_oid(objs, p) for p in args.src]
    dests = [_resolve_anchor_oid(objs, p) for p in args.dst]
    if not sources or not dests:
        raise LedgerError("rewrite requires at least one --from and --to")
    if len(sources) != len(dests):
        raise LedgerError("rewrite --from/--to counts must match pairwise")
    # N2: the same contract _rewrite_edges enforces at read time —
    # endpoints must be well-formed anchors and kinds that cannot
    # cross changes require same-change endpoints. before/after are
    # DERIVED from the endpoints so a valid mapping always satisfies
    # the coordinate check.
    for s_ in sources:
        if _anchor_endpoint(objs, s_) is None:
            raise LedgerError(f"rewrite source {s_[:12]} is not a "
                              "well-formed ChangeAnchor")
    for d_ in dests:
        if _anchor_endpoint(objs, d_) is None:
            raise LedgerError(f"rewrite destination {d_[:12]} is not a "
                              "well-formed ChangeAnchor")
    if kind not in ("Squash", "Split"):
        for s_, d_ in zip(sources, dests):
            if objs[s_][1].get("change") != objs[d_][1].get("change"):
                raise LedgerError(
                    f"rewrite kind {kind} cannot map across changes")
    # N2-R4: every mapping must share ONE (before, after) coordinate
    # pair — all source anchors sit on `before`, all destination
    # anchors on `after`; mixed pairs belong in separate records.
    # String order is not jj op order, so direction is validated on
    # the op graph: `before` must be a proper ancestor of `after`.
    src_ops = {objs[s][1].get("operation") for s in sources}
    dst_ops = {objs[d][1].get("operation") for d in dests}
    if len(src_ops) != 1 or len(dst_ops) != 1:
        raise LedgerError(
            "rewrite mappings must share one before/after operation "
            "pair; issue mixed pairs as separate records")
    before = src_ops.pop()
    after = dst_ops.pop()
    if not isinstance(before, str) or not isinstance(after, str) \
            or before == after:
        raise LedgerError(
            "rewrite before/after must be distinct operation ids")
    if not jjinfo.op_ancestor(before, after, cwd=root):
        raise LedgerError(
            "rewrite before operation is not an ancestor of after "
            "in the jj op graph")
    mappings = [records.mk("RewriteMapping", source=s, destination=d)
                for s, d in zip(sources, dests)]
    operation, op_desc = jjinfo.current_op_info(root)
    prov_input = {"kind": kind, "before": before, "after": after,
                  "sources": sorted(sources), "destinations": sorted(dests),
                  "note": args.note or "", "actor": _actor(args),
                  "op_desc": op_desc}
    # N2-R4: an Undo record names its restore source explicitly — the
    # same-change anchor realizing the destination's commit whose op
    # predates the undo op on the jj op graph. Without one the
    # restored version's provenance stays unknown at read time.
    restore_source = None
    if kind == "Undo" and len(dests) == 1:
        try:
            ops = jjinfo.op_log(root)
            opmap = {o: (ps, d) for o, ps, d in ops}
        except jjinfo.JjError:
            opmap = None
        restore_source = _restore_source_for(
            objs, _anchor_change(objs, dests[0]),
            _anchor_commit(objs, dests[0]), dests[0], after, opmap)
    rewrite = records.mk(
        "RewriteRecord", kind=kind, before=before, after=after,
        sources=sources, destinations=dests, mappings=mappings,
        provenance=canon.artifact_hash(
            json.dumps(prov_input, sort_keys=True,
                       ensure_ascii=False).encode()))
    if restore_source is not None:
        rewrite["restore_source"] = restore_source
    rid = records.oid("RewriteRecord", rewrite)
    if rid in objs:
        print(json.dumps({"revision": head, "rewrite": rid,
                          "replayed": True}, indent=2))
        return
    r, _ = ledger.publish([("rewrite", "RewriteRecord", rewrite)])
    print(json.dumps({"revision": r, "rewrite": rid}, indent=2))


def _artifact_refs(node, files, out):
    """Collect payload strings that name files in .gj/artifacts."""
    if isinstance(node, str):
        if node in files:
            out.add(node)
    elif isinstance(node, dict):
        for v in node.values():
            _artifact_refs(v, files, out)
    elif isinstance(node, list):
        for v in node:
            _artifact_refs(v, files, out)


def cmd_gc(args):
    """GC-1/GC-2 retention preview (`gj gc --dry-run`).

    All ledger records are retained; this only estimates which raw
    artifacts are still referenced by visible objects (evidence
    artifacts, replay closures, criteria). Never deletes anything."""
    ledger = Ledger.find()
    head = ledger.head()
    objs = ledger.visible_objects(head)
    try:
        files = set(os.listdir(ledger.artifacts_dir))
    except OSError:
        files = set()
    referenced_by = {}
    for oid, (_, p) in objs.items():
        refs = set()
        _artifact_refs(p, files, refs)
        for h in refs:
            referenced_by.setdefault(h, []).append(oid)
    artifacts = [{
        "artifact": h,
        "state": "Referenced" if h in referenced_by else "Unreferenced",
        "referenced_by": sorted(referenced_by.get(h, [])),
    } for h in sorted(files)]
    print(json.dumps({
        "dry_run": True,
        "revision": head,
        "records": len(objs),
        "artifacts": artifacts,
        "deletions": 0,
    }, indent=2))


def cmd_ruleset(args):
    """ReviseRuleset: publish a new Ruleset carrying an updated
    trusted_attestors set. Attestor registration and revocation happen
    through Ruleset revision (spec EV-1), independent of judgment
    confirmation — but the revision itself requires the confirm token
    and a live ReviseRuleset Authority."""
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    if not (args.attestor or args.remove_attestor or args.verifier
            or args.remove_verifier or args.attestor_key
            or args.verifier_key):
        raise LedgerError("ruleset revision requires --attestor, "
                          "--remove-attestor, --verifier, "
                          "--remove-verifier or a key option")
    objs = ledger.visible_objects(head)
    ruleset_id = _ruleset_of(ledger, objs)
    if ruleset_id is None or ruleset_id not in objs:
        raise LedgerError("no Ruleset in ledger (run `gj init` first)")
    prev = objs[ruleset_id][1]
    attestors = {}
    attestor_keys = {}
    for a in prev.get("trusted_attestors") or []:
        if isinstance(a, dict) and a.get("principal"):
            attestors[a["principal"]] = a.get("allowed_guarantees")
            if a.get("public_key"):
                attestor_keys[a["principal"]] = a["public_key"]
    verifiers = {}
    verifier_keys = {}
    for v in prev.get("trusted_verifiers") or []:
        if isinstance(v, dict) and v.get("principal"):
            verifiers[v["principal"]] = True
            if v.get("public_key"):
                verifier_keys[v["principal"]] = v["public_key"]
    for spec in args.attestor or []:
        name, sep, g = spec.partition("=")
        name, g = name.strip(), g.strip()
        if not sep or not name \
                or g not in ("Provenance", "VerificationResult", "Both"):
            raise LedgerError("--attestor expects "
                              "NAME=Provenance|VerificationResult|Both")
        attestors[name] = g
    for name in args.remove_attestor or []:
        attestors.pop(name.strip(), None)
        attestor_keys.pop(name.strip(), None)
    for spec in args.attestor_key or []:
        name, sep, key = spec.partition("=")
        name = name.strip()
        if not sep or not name or not key.strip():
            raise LedgerError("--attestor-key expects NAME=KEY "
                              "(key line, @path or key file)")
        try:
            attestor_keys[name] = signing.key_spec_to_pubkey(key)
        except RuntimeError as e:
            raise LedgerError(f"--attestor-key {name}: {e}")
    for name in args.verifier or []:
        verifiers[name.strip()] = True
    for name in args.remove_verifier or []:
        verifiers.pop(name.strip(), None)
        verifier_keys.pop(name.strip(), None)
    for spec in args.verifier_key or []:
        name, sep, key = spec.partition("=")
        name = name.strip()
        if not sep or not name or not key.strip():
            raise LedgerError("--verifier-key expects NAME=KEY "
                              "(key line, @path or key file)")
        try:
            verifier_keys[name] = signing.key_spec_to_pubkey(key)
        except RuntimeError as e:
            raise LedgerError(f"--verifier-key {name}: {e}")
    orphan = (set(attestor_keys) - set(attestors)) | \
        (set(verifier_keys) - set(verifiers))
    if orphan:
        raise LedgerError(
            "key registered for principal with no attestor/verifier "
            f"entry: {sorted(orphan)} — add --attestor/--verifier first")
    new_rules = [{"principal": p, "allowed_guarantees": g,
                  **({"public_key": attestor_keys[p]}
                     if p in attestor_keys else {})}
                 for p, g in sorted(attestors.items())]
    new_verifiers = [{"principal": p,
                      **({"public_key": verifier_keys[p]}
                         if p in verifier_keys else {})}
                     for p in sorted(verifiers)]
    auth_id = _authority_for(ledger, actor, "ReviseRuleset", rid=head)
    if auth_id is None:
        raise LedgerError(
            f"principal {actor!r} holds no ReviseRuleset authority")
    payload = records.mk(
        "Ruleset",
        vocabulary_version=prev.get("vocabulary_version")
        or VOCABULARY_VERSION,
        derivation_version=prev.get("derivation_version")
        or "derive_decision/1",
        providers=prev.get("providers") or [],
        trusted_attestors=new_rules,
        trusted_verifiers=new_verifiers,
        reuse_rules=prev.get("reuse_rules") or [],
        revision_authority=records.mk(
            "AuthorityRef", principal=actor, grant=auth_id,
            operation="ReviseRuleset"))
    new_id = records.oid("Ruleset", payload)
    try:
        rid, _ = ledger.publish([("ruleset", "Ruleset", payload)],
                                expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj ruleset`")
    _save_cfg(ledger, Ruleset=new_id)
    print(json.dumps({"revision": rid, "ruleset": new_id,
                      "trusted_attestors": new_rules,
                      "trusted_verifiers": new_verifiers}, indent=2))


def cmd_attest(args):
    """Issue an Attestation for an evidence capsule and link it through
    an AttestationAdded EvidenceEvent in the same transaction (spec
    EV-1/D-2). Whether the attestation is trusted is evaluated at query
    time against the queried cut's Ruleset — issuance itself carries no
    confirmation authority."""
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    objs = ledger.visible_objects(head)
    eid, ep = _find_evidence(objs, args.evidence)
    artifact = args.artifact or ep.get("artifact")
    if not artifact:
        raise LedgerError("evidence capsule has no artifact hash")
    if args.guarantee not in ("Provenance", "VerificationResult"):
        raise LedgerError("--guarantee must be "
                          "Provenance|VerificationResult")
    att = records.mk(
        "Attestation", attestor=args.attestor, artifact=artifact,
        guarantee=args.guarantee,
        content=records.claim("Attestation", args.content),
        captured_at=canon.now_ms())
    if args.verification:
        # VO-2: bind the attestation to the actual VerificationRecord so
        # the Attested path can prove it vouches for THIS result. The
        # record must target the same realized commit as this capsule —
        # a result for a different code version cannot be re-bound.
        vid, vrp = _resolve_typed(objs, args.verification,
                                  "VerificationRecord")
        ecommit = _evidence_target_commit(objs, ep)
        if ecommit is None or vrp.get("commit") != ecommit:
            raise LedgerError(
                "verification record targets a different commit than "
                "the evidence")
        spec = ep.get("replay_spec") or {}
        for f in ("criterion", "runner", "environment"):
            if spec.get(f) and vrp.get(f) != spec.get(f):
                raise LedgerError(
                    f"verification record {f} does not match the "
                    "capsule's replay_spec")
        att["verification"] = vid
    elif args.guarantee == "VerificationResult":
        raise LedgerError(
            "--guarantee VerificationResult requires --verification "
            "(the attestation must name the VerificationRecord it "
            "vouches for)")
    if args.key_file:
        # EV-1: sign the statement binding attestor+artifact+guarantee+
        # content with the attestor's private key (never stored).
        att["signature"] = signing.sign(
            args.key_file, signing.NS_ATTESTATION,
            signing.attestation_statement(att))
    aid = records.oid("Attestation", att)
    event = records.mk(
        "EvidenceEvent", evidence=eid, kind="AttestationAdded",
        recorder=actor, observed_at=canon.now_ms(), attestation=aid)
    try:
        rid, _ = ledger.publish(
            [("attestation", "Attestation", att),
             ("event", "EvidenceEvent", event)], expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj attest`")
    print(json.dumps({"revision": rid, "attestation": aid,
                      "event_evidence": eid}, indent=2))


def cmd_attest_verify(args):
    """Publish an AttestationVerification binding an AttestationId to a
    Ruleset and a result (spec D-2). --evidence links the verification
    to capsules through VerificationRecorded events, applying the same
    artifact-binding check as `gj evidence-event`."""
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    objs = ledger.visible_objects(head)
    aid, att = _resolve_typed(objs, args.attestation, "Attestation")
    if args.ruleset:
        ruleset_id, _ = _resolve_typed(objs, args.ruleset, "Ruleset")
    else:
        ruleset_id = _ruleset_of(ledger, objs)
    if ruleset_id is None or ruleset_id not in objs:
        raise LedgerError("no Ruleset in ledger (run `gj init` first)")
    vp = records.mk("AttestationVerification", attestation=aid,
                    ruleset=ruleset_id, result=args.result,
                    observed_at=canon.now_ms())
    if args.verifier:
        # EV-1: the verifier is an authenticated principal — its
        # signature binds attestation+ruleset+result+verifier.
        vp["verifier"] = args.verifier
    if args.key_file:
        if not args.verifier:
            raise LedgerError("--key-file requires --verifier")
        vp["signature"] = signing.sign(
            args.key_file, signing.NS_VERIFICATION,
            signing.verification_statement(vp))
    vid = records.oid("AttestationVerification", vp)
    tx = [("verification", "AttestationVerification", vp)]
    linked = []
    for prefix in args.evidence or []:
        eid, ep = _find_evidence(objs, prefix)
        if att.get("artifact") != ep.get("artifact"):
            raise LedgerError(
                "attestation artifact does not match the evidence's "
                "artifact")
        ev = records.mk(
            "EvidenceEvent", evidence=eid, kind="VerificationRecorded",
            recorder=actor, observed_at=canon.now_ms(), verification=vid)
        tx.append((f"event:{eid[:12]}", "EvidenceEvent", ev))
        linked.append(eid)
    try:
        rid, _ = ledger.publish(tx, expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj attest-verify`")
    print(json.dumps({"revision": rid, "attestation_verification": vid,
                      "attestation": aid, "linked_evidence": linked},
                     indent=2))


def cmd_status(args):
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args) if hasattr(args, "actor") else "local"
    _sync_jj(ledger, root, actor)  # auto-observe working copy
    head = ledger.head()
    objs = ledger.visible_objects(head)
    out = {"head": head, "premises": [], "judgments": []}

    # Evaluate EVERY PremiseManifest independently: the same premise key can
    # carry different expected values across manifests, and each judgment is
    # judged against the manifest it actually references. Re-registering a
    # premise must not hide drift for judgments bound to older manifests.
    j_by_manifest = {}
    for oid, (rtype, payload) in objs.items():
        if rtype == "Judgment":
            j_by_manifest.setdefault(payload.get("premises"), []).append(oid)

    for moid, (rtype, man) in objs.items():
        if rtype != "PremiseManifest":
            continue
        for e in man.get("entries", []):
            status, actual = _eval_premise(e, root)
            out["premises"].append({
                "key": e.get("key"),
                "manifest": moid,
                "provider": e.get("provider"),
                "status": status,
                "expected": (e.get("expected") or {}).get("text_value"),
                "actual": actual,
                "affected_judgments": sorted(j_by_manifest.get(moid, [])),
            })

    # judgment status for current change @
    change_id, _ = jjinfo.rev_template("@", cwd=root)
    anchor_ids = {oid for oid, (rt, p) in objs.items()
                  if rt == "ChangeAnchor" and p.get("change") == change_id}
    for oid, (rt, p) in objs.items():
        if rt == "RealizationLink" and p.get("anchor") in anchor_ids:
            jid = p["judgment"]
            if jid in objs:
                jp = objs[jid][1]
                out["judgments"].append({
                    "judgment": jid, "conclusion": jp.get("conclusion"),
                    "level": jp.get("level"),
                    "premises": jp.get("premises"),
                })
    print(json.dumps(out, ensure_ascii=False, indent=2))


def _prefix_match(oid, prefix):
    return oid.startswith(prefix)


def _verdict_key(j):
    """VS-3 verdict identity from the raw judgment payload:
    (conclusion, canonical claim hash, sorted (proposal, outcome) pairs).
    Two confirmed judgments agreeing only on `conclusion` are different
    verdicts when their claims or dispositions differ."""
    claim_hash = canon.artifact_hash(
        canon.encode(canon.canonicalize(j.get("claim") or {})))
    disps = tuple(sorted(
        (d.get("proposal") or "", d.get("outcome") or "")
        for d in j.get("dispositions", [])))
    return (j.get("conclusion"), claim_hash, disps)


def _manifest_status(objs, manifest_id, root, observations=None):
    """Aggregate premise status for a PremiseManifestId.

    Reference problems short-circuit to Unknown: the id is absent, the
    object is not a PremiseManifest, or its status is not Declared.
    Otherwise every entry is evaluated: any confirmed Drifted wins over
    any Unknown regardless of order; a Declared manifest with no drift
    and no unknowns is Fresh (empty included). When `observations` is
    given (fixed-cut query), entries are evaluated against the captured
    ContextSnapshot observations instead of live providers."""
    if manifest_id not in objs:
        return "Unknown"
    rt, man = objs[manifest_id]
    if rt != "PremiseManifest" or man.get("status") != "Declared":
        return "Unknown"
    saw_unknown = False
    for e in man.get("entries", []):
        if observations is not None:
            status, _ = _eval_premise_captured(e, observations)
        else:
            status, _ = _eval_premise(e, root)
        if status == "Drifted":
            return "Drifted"
        if status == "Unknown":
            saw_unknown = True
    return "Unknown" if saw_unknown else "Fresh"


def _load_cut(ledger, path):
    """Parse + validate a CutRef JSON for `why --cut` (PM-1).

    Returns the closed visible set at cut.ledger_revision, the captured
    ContextSnapshot observations/evidence inputs, and the evaluation view.
    Raises LedgerError on any coordinate inconsistency."""
    with open(path) as f:
        cut = json.load(f)
    if not isinstance(cut, dict):
        raise LedgerError("cut must be a JSON object")
    for k in ("ledger_revision", "operation", "context", "ruleset"):
        if not cut.get(k):
            raise LedgerError(f"cut missing coordinate {k!r}")
    lrev = cut["ledger_revision"]
    try:
        objs = ledger.visible_objects(lrev)
    except Exception as e:
        raise LedgerError(f"cut ledger_revision {lrev!r}: {e}")
    try:
        crt, ctx = ledger.get_object(cut["context"])
    except Exception as e:
        raise LedgerError(f"cut context {cut['context']!r}: {e}")
    if crt != "ContextSnapshot":
        raise LedgerError(
            f"cut context {cut['context']!r} is a {crt}, not ContextSnapshot")
    if ctx.get("as_of_revision") != lrev:
        raise LedgerError(
            "cut inconsistent: context.as_of_revision="
            f"{ctx.get('as_of_revision')!r} != ledger_revision={lrev!r}")
    if ctx.get("operation") != cut["operation"]:
        raise LedgerError(
            "cut inconsistent: context.operation="
            f"{ctx.get('operation')!r} != operation={cut['operation']!r}")
    if ctx.get("ruleset") != cut["ruleset"]:
        raise LedgerError(
            "cut inconsistent: context.ruleset="
            f"{ctx.get('ruleset')!r} != ruleset={cut['ruleset']!r}")
    if objs.get(cut["ruleset"], (None,))[0] != "Ruleset":
        raise LedgerError(
            f"cut ruleset {cut['ruleset']!r} not visible at "
            f"ledger_revision {lrev!r}")
    # evidence inputs: the query cut's own inputs PLUS every
    # EvidenceObservation captured by ContextSnapshots visible inside the
    # closed set — an earlier decide's observation is still the fixed
    # record of availability at that time (PM-1).
    evidence_inputs = []
    seen_ei = set()

    def _push_ei(o):
        k = json.dumps(o, sort_keys=True)
        if k not in seen_ei:
            seen_ei.add(k)
            evidence_inputs.append(o)

    for o in ctx.get("evidence_inputs") or []:
        _push_ei(o)
    for _, (rt, cp) in objs.items():
        if rt != "ContextSnapshot":
            continue
        for o in cp.get("evidence_inputs") or []:
            _push_ei(o)
    return {"ledger_revision": lrev, "objs": objs, "cut": cut,
            "observations": ctx.get("observations") or [],
            "observations_commit": ctx.get("observations_commit"),
            "inventory": ctx.get("inventory") or [],
            "view": {"evidence_inputs": evidence_inputs,
                     "ruleset": cut["ruleset"]}}


def _live_availability(ledger, objs, result):
    """Current artifact retrievability for the derived evidence — reported
    separately so it never enters the fixed derived equality (VS-4)."""
    hashes = set()
    for j in result["decision"].get("judgments", []):
        for ev in j.get("evidence", []):
            eid = ev.get("evidence")
            if eid not in objs:
                continue
            ep = objs[eid][1]
            if ep.get("artifact"):
                hashes.add(ep["artifact"])
            spec = ep.get("replay_spec") or {}
            for r in (spec.get("closure") or []):
                hashes.add(r)
            if spec.get("criterion"):
                hashes.add(spec["criterion"])
    return [{"artifact": h,
             "state": "Available" if ledger.get_artifact(h) is not None
             else "Missing"}
            for h in sorted(hashes)]


_EDGE_TYPES = {"Defeats", "Resolves", "AcknowledgesTension", "Supports",
               "Qualifies"}


def _scope_keys(node, out):
    """Collect every condition `key` inside Scope-shaped dicts
    ({"conditions": [{"key": ...}]}) anywhere in a payload."""
    if isinstance(node, dict):
        conds = node.get("conditions")
        if isinstance(conds, list):
            for c in conds:
                if isinstance(c, dict) and c.get("key") is not None:
                    out.add(c["key"])
        for v in node.values():
            _scope_keys(v, out)
    elif isinstance(node, list):
        for v in node:
            _scope_keys(v, out)


def _ref_kind(rt, path):
    """Classify a payload reference for ImpactStep.kind."""
    last = path[-1] if path else ""
    if rt in _EDGE_TYPES and last in ("from", "to", "selected"):
        return "Dialectic"
    if rt == "Judgment" and "supersedes" in path and last == "predecessor":
        return "Supersession"
    if rt == "Conflict" and last == "participants":
        return "ConflictParticipation"
    return "Reference"


def _build_ref_graph(objs):
    """Undirected reference graph over visible objects.

    Returns adj: oid -> list of (neighbor_oid, kind, record_oid) where
    record_oid is the object holding the reference (the referencer).
    Every string value equal to a visible ObjectId is a reference."""
    adj = {oid: [] for oid in objs}

    def walk(node, path, rt, owner):
        if isinstance(node, str):
            if node in objs and node != owner:
                kind = _ref_kind(rt, path)
                adj[node].append((owner, kind, owner))
                adj[owner].append((node, kind, owner))
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, path + [k], rt, owner)
        elif isinstance(node, list):
            for v in node:
                walk(v, path + ["[]"], rt, owner)

    for oid, (rt, p) in objs.items():
        walk(p, [], rt, oid)
    # deterministic neighbor order
    for oid in adj:
        adj[oid].sort(key=lambda e: (e[0], e[1], e[2]))
    return adj


def _obs_map(observations):
    return {o.get("key"): o for o in (observations or [])
            if isinstance(o, dict)}


def _obs_sig(o):
    return json.dumps({"value": o.get("value"),
                       "unknown_reason": o.get("unknown_reason")},
                      sort_keys=True, ensure_ascii=False)


def _trace_impact(after_objs, after_obs, before_obs, before_objs,
                  before_cut, after_cut, before_inv=None, after_inv=None):
    """PM-2: diff two cuts' captured observations (+ visible Requirement
    versions) and return reference paths from each changed cause to the
    judgments it can affect. Fixed views only — nothing is re-observed."""
    bmap = _obs_map(before_obs)
    amap = _obs_map(after_obs)
    keys = sorted(set(bmap) | set(amap))
    causes = []
    seeds = {}   # cause index -> [seed oids]
    manifest_keys = {}  # PremiseManifest oid -> set(entry keys)
    scope_key_objs = {}  # scope condition key -> [owner oids]
    for oid, (rt, p) in after_objs.items():
        if rt == "PremiseManifest":
            ks = {e.get("key") for e in (p.get("entries") or [])
                  if isinstance(e, dict)}
            manifest_keys[oid] = {k for k in ks if k is not None}
        sk = set()
        _scope_keys(p, sk)
        for k in sk:
            scope_key_objs.setdefault(k, []).append(oid)

    for k in keys:
        bo, ao = bmap.get(k), amap.get(k)
        if bo is not None and ao is not None \
                and _obs_sig(bo) == _obs_sig(ao):
            continue
        if (bo is None or "value" not in bo or bo.get("unknown_reason")) \
                or (ao is None or "value" not in ao
                    or ao.get("unknown_reason")):
            comp = "Unknown"
        else:
            comp = "Changed"
        is_premise = any(k in mks for mks in manifest_keys.values())
        causes.append({
            "kind": "Premise" if is_premise else "ScopeAttribute",
            "key": k, "comparison": comp,
            "before": canon.artifact_hash(_obs_sig(bo).encode())
            if bo else None,
            "after": canon.artifact_hash(_obs_sig(ao).encode())
            if ao else None})
        sd = set()
        for mid, mks in manifest_keys.items():
            if k in mks:
                sd.add(mid)
        sd.update(scope_key_objs.get(k, []))
        seeds[len(causes) - 1] = sorted(sd)

    # Requirement versions visible on exactly one side
    breq = {o for o, (rt, _) in before_objs.items() if rt == "Requirement"}
    areq = {o for o, (rt, _) in after_objs.items() if rt == "Requirement"}
    for oid in sorted(breq ^ areq):
        causes.append({
            "kind": "RequirementVersion", "key": oid,
            "comparison": "Changed",
            "before": oid if oid in breq else None,
            "after": oid if oid in areq else None})
        seeds[len(causes) - 1] = [oid]

    adj = _build_ref_graph(after_objs)
    candidates = []
    for ci, cause in enumerate(causes):
        # multi-source BFS; first arrival = shortest, neighbors sorted
        dist = {}   # oid -> (steps, seed)
        queue = []
        for s in seeds.get(ci, []):
            if s in after_objs and s not in dist:
                dist[s] = ([], s)
                queue.append(s)
        queue.sort()
        head_i = 0
        while head_i < len(queue):
            cur = queue[head_i]
            head_i += 1
            steps, seed = dist[cur]
            for nb, kind, rec in adj.get(cur, []):
                if nb in dist:
                    continue
                step = {"kind": kind, "from_id": cur, "to_id": nb,
                        "record": rec}
                dist[nb] = (steps + [step], seed)
                queue.append(nb)
        for oid, (rt, _) in after_objs.items():
            if rt != "Judgment" or oid not in dist:
                continue
            steps, seed = dist[oid]
            candidates.append({
                "judgment": oid, "cause": cause, "seed": seed,
                "path": steps})
    candidates.sort(key=lambda c: (
        c["cause"]["kind"], c["cause"]["key"], c["judgment"]))
    missing = []
    if json.dumps(before_inv or [], sort_keys=True) \
            != json.dumps(after_inv or [], sort_keys=True):
        missing.append({"code": "inventory-impact-unmodeled",
                        "detail": "inventory binding diffs are not "
                                  "linked to judgments in v0",
                        "related": []})
    return {"before": before_cut, "after": after_cut,
            "candidates": candidates, "missing": missing}


def cmd_why(args):
    ledger = Ledger.find()
    # --cut is a fixed historical query: closed object set at the cut's
    # ledger_revision, captured observations — no sync, no re-observation
    fixed = _load_cut(ledger, args.cut) if getattr(args, "cut", None) else None
    # R10/PL-4: a fixed query derives from stored records alone and must
    # not require jj — the repo root for optional corroboration comes
    # from the ledger location. Live queries still resolve via jj.
    root = (os.path.dirname(ledger.root) if fixed is not None
            else _jj_root())
    actor = _actor(args) if hasattr(args, "actor") else "local"
    target = args.change
    observed_change = None
    sync_info = None
    version_unknown = False
    if fixed is not None:
        query_revision = fixed["ledger_revision"]
        objs = fixed["objs"]
        observations = fixed["observations"]
        view = fixed["view"]
        cut_out = fixed["cut"]
    else:
        # PL-5: prepare the TARGET being queried, not the working copy —
        # `why OTHER_CHANGE` must observe that change's anchors/lineage
        # even when @ sits elsewhere. N1: the jj resolution must be
        # UNIQUE — ambiguity and observation errors surface directly.
        # A genuinely missing rev (e.g. an abandoned change) gets a
        # HISTORY-ONLY answer: recorded anchors are still reported, but
        # the version is unknown — @ is never observed as a substitute
        # and no commit is chosen for obligation evaluation.
        try:
            sync_info = _sync_jj(ledger, root, actor, rev=target)
            observed_change = sync_info.get("change")
        except jjinfo.RevNotFound:
            version_unknown = True
        query_revision = ledger.head()
        objs = ledger.visible_objects(query_revision)
        observations = view = None
        cut_out = {"ledger_revision": query_revision}
        if sync_info is not None \
                and jjinfo.current_operation(root) \
                != sync_info.get("operation"):
            # the observation boundary moved mid-query (a concurrent jj
            # op) — the pinned coordinates can no longer be trusted
            raise LedgerError(
                "jj operation moved during why; retry the query")

    # find all ChangeAnchors whose change id matches (full or prefix);
    # a change may have several anchors across jj operations (amend etc.)
    anchor_ids = {}
    for oid, (rtype, payload) in objs.items():
        if rtype != "ChangeAnchor":
            continue
        ch = str(payload.get("change", ""))
        if observed_change is not None:
            if ch == observed_change:
                anchor_ids[oid] = ch
        elif ch.startswith(target):
            anchor_ids[oid] = ch
    if not anchor_ids:
        raise LedgerError(f"no ChangeAnchor found for change {target!r}")
    if observed_change is None \
            and len(set(anchor_ids.values())) > 1:
        raise LedgerError(
            f"change prefix {target!r} is ambiguous: matches "
            + ", ".join(sorted(set(anchor_ids.values()))))
    if sync_info is not None:
        # N1: the PRIMARY anchor is the one the pinned observation
        # resolved — never an arbitrary ledger-order pick (the first
        # anchor in ledger order may belong to another jj operation).
        # Validate the FULL anchor->snapshot reference against the
        # pinned view: record types, the anchor's own snapshot pointer,
        # and the snapshot's (change, operation, commit) triple must
        # all agree with the observation.
        a = sync_info.get("anchor")
        s = sync_info.get("snapshot")
        if a not in anchor_ids or objs.get(a, (None, {}))[0] \
                != "ChangeAnchor" \
                or objs.get(a, (None, {}))[1].get("snapshot") != s \
                or objs.get(s, (None, {}))[0] != "RealizationSnapshot":
            raise LedgerError(
                "observed anchor/snapshot not visible at query revision")
        sp = objs[s][1]
        if sp.get("change") != observed_change \
                or sp.get("operation") != sync_info.get("operation") \
                or sp.get("commit") != sync_info.get("commit"):
            raise LedgerError(
                "observed snapshot disagrees with the pinned observation")
        anchor_id = a
    elif fixed is not None:
        # --cut: select the version realized at the cut's own jj
        # operation. When no anchor matches, the version cannot be
        # established — keep the history but report applicability as
        # unknown rather than guessing from ledger order.
        cut_op = (fixed.get("cut") or {}).get("operation")
        matches = [oid for oid in anchor_ids
                   if objs[oid][1].get("operation") == cut_op]
        if len(matches) > 1:
            raise LedgerError(
                "multiple anchors match the cut's jj operation")
        match = matches[0] if matches else None
        if match is None:
            version_unknown = True
        else:
            # R9/R10: the cut-selected anchor's snapshot reference must
            # pass the LEDGER-ONLY coordinate check — a fixed query
            # derives from stored records alone and must not depend on
            # current git/jj object availability (PL-4). Current tree
            # corroboration is reported separately in
            # snapshot_corroboration.
            asp = objs[match][1].get("snapshot")
            if not _snapshot_ref_ok(
                    objs, asp, anchor_ids[match], cut_op):
                raise LedgerError(
                    "cut anchor snapshot reference is invalid")
        anchor_id = match or next(iter(anchor_ids))
    else:
        anchor_id = next(iter(anchor_ids))
    anchor_change = anchor_ids[anchor_id]
    # R9: premise/scope observations are usable only when bound to the
    # version this query selected. Live queries capture them at the
    # selected anchor's snapshot commit; fixed cuts reuse the
    # ContextSnapshot's captured observations ONLY when its recorded
    # observations_commit equals that same commit — @ and TARGET can be
    # different changes at one operation, so an unbound capture would
    # evaluate one change with another's file values. An unknown
    # version, a missing snapshot, or a mismatched source yields NO
    # observations: every version-dependent input reports Unknown
    # rather than falling back to the worktree or a guessed commit.
    snap_id = objs[anchor_id][1].get("snapshot")
    sel_commit = objs[snap_id][1].get("commit") \
        if snap_id in objs else None
    if fixed is not None:
        if version_unknown \
                or fixed.get("observations_commit") != sel_commit:
            observations = []
    elif version_unknown or not sel_commit:
        observations = []
    else:
        observations = _capture_observations(
            ledger, root, objs, commit=sel_commit)

    # N2: rewrite-aware provenance — walk confirmed mappings backward
    # from the selected anchor. Links on the selected version's anchors
    # are direct; links on mapping-reachable anchors (including
    # cross-change squash sources) are inherited; anchors cancelled by
    # an Undo record on this lineage and versions with no confirmed
    # path are excluded and reported in realization_trace.missing.
    # An unknown version cannot establish a lineage, so the legacy
    # all-anchors view is kept and no gating is applied.
    revs = _revision_chain(ledger, query_revision)
    if version_unknown:
        trace = None
        link_scope = set(anchor_ids)
    else:
        trace = _realization_trace(
            objs, anchor_ids, anchor_id, sel_commit, revs)
        link_scope = trace["same_version"] | set(trace["inherited"])
    link_class = {}

    # PL-3/N2: links withdrawn by a VALID LinkRetraction are dead at
    # this cut — they feed neither the conclusion nor the trace. A cut
    # sealed before the retraction keeps the original link because the
    # retraction is simply not in that fixed view. N2-R4: validity is
    # evaluated at the retraction's OWN publish revision — authority
    # must have been visible at the parent revision and the
    # confirmation's evaluation_cut must name it, so later revocations
    # cannot revive the link and later grants cannot validate it.
    retracted_links = set()
    rev_ids = [rid for rid, _recs in revs]
    rev_recs = [recs for _rid, recs in revs]
    first_idx = {}
    for i, recs in enumerate(rev_recs):
        for o in recs:
            first_idx.setdefault(o, i)
    pre_cache = {}
    # authorities published in the genesis revision — the only valid
    # chain roots (SE-1: grantor/grant_cut/parent_grant omitted)
    genesis_auths = set()
    if revs:
        for o in revs[0][1]:
            if ledger.get_object(o)[0] == "Authority":
                genesis_auths.add(o)
    # VS-1/N2-R12/R13: "confirmed" means the confirmation's
    # AuthorityRef established the required authority (ConfirmJudgment
    # for judgments, ConfirmEdge for dialectic edges) at the record's
    # OWN publish revision's parent, with the canonical evaluation_cut
    # sealed by that transaction — non-null fields alone are not
    # proof. Invalid records stay visible but never enter any
    # derivation.
    valid_confirmed, valid_edges = _confirmed_sets(
        ledger, objs, revs, first_idx, genesis_auths)
    for oid, (rt, p) in objs.items():
        if rt != "LinkRetraction":
            continue
        u_idx = first_idx.get(oid)
        if u_idx is None or u_idx == 0:
            continue    # no establishable publish parent: inert
        parent_rid = rev_ids[u_idx - 1]
        if u_idx not in pre_cache:
            pre_cache[u_idx] = _retraction_pre_objects(
                ledger, revs, u_idx)
        if _retraction_valid(pre_cache[u_idx], p, parent_rid,
                             genesis_auths, revs):
            l = p.get("link")
            if isinstance(l, str):
                retracted_links.add(l)

    # find RealizationLinks -> Judgments across all matching anchors
    judgments = []
    anchor_of_judgment = {}
    links_of_judgment = {}
    for oid, (rtype, payload) in objs.items():
        if rtype != "RealizationLink" or oid in retracted_links:
            continue
        la = payload.get("anchor")
        if la not in link_scope:
            continue
        jid = payload["judgment"]
        if jid not in objs:
            continue
        _, jpayload = objs[jid]
        if jid not in anchor_of_judgment:
            judgments.append((jid, jpayload))
        anchor_of_judgment[jid] = la
        links_of_judgment.setdefault(jid, []).append((oid, la))
        if trace is not None:
            link_class[oid] = ("direct" if la in trace["same_version"]
                               else "inherited")

    # N2: judgments whose EVERY visible link sits on a dead or
    # unproven anchor of this change's lineage are excluded from the
    # conclusion — including the dialectic fixpoint below, so an
    # undone version's judgment cannot keep attacking through
    # Defeats/Conflict edges. A judgment with any valid link elsewhere
    # (same version, inherited path, or another change's anchor) is
    # not excluded.
    excluded_judgments = {}
    # every visible link per judgment, flagged when withdrawn — a
    # judgment whose links were ALL validly retracted is as unrealized
    # as one on a dead anchor and must stay out of the dialectic
    # fixpoint too (independent of whether a trace exists)
    all_links = {}
    for oid, (rt, p) in objs.items():
        if rt != "RealizationLink":
            continue
        la = p.get("anchor")
        if not isinstance(la, str):
            continue
        all_links.setdefault(p.get("judgment"), []).append(
            (la, oid in retracted_links))
    for jid, lps in all_links.items():
        if jid not in objs:
            continue
        live = [la for la, ret in lps if not ret]
        if not live and lps:
            excluded_judgments[jid] = "link-retracted"
    if trace is not None:
        ineligible_anchors = trace["dead"] | trace["unproven"]
        for jid, lps in all_links.items():
            if jid in excluded_judgments or jid not in objs:
                continue
            live = [la for la, ret in lps if not ret]
            if live and all(la in ineligible_anchors for la in live):
                reasons = {"anchor-undone" if la in trace["dead"]
                           else "provenance-unproven" for la in live}
                excluded_judgments[jid] = sorted(reasons)[0]

    # Dialectic input set ≠ display set: collect it BEFORE rendering so
    # premise evaluation also covers attackers / resolution judgments
    # arriving from other anchors. The set grows to a fixpoint: conflict
    # participants, judgments targeting those conflicts, and confirmed
    # Defeats endpoints connected to any of these.
    display_confirmed_ids = {jid for jid, p in judgments
                             if jid in valid_confirmed}
    all_confirmed = {oid for oid, (rt, p) in objs.items()
                     if rt == "Judgment" and oid in valid_confirmed}
    dialectic = set(display_confirmed_ids)
    while True:
        grew = False
        touching = {oid for oid, (rt, p) in objs.items()
                    if rt == "Conflict"
                    and (cp_ := _conflict_parts(p)) is not None
                    and cp_ & dialectic}
        for cid in touching:
            for j in objs[cid][1].get("participants") or []:
                if j in all_confirmed and j not in dialectic \
                        and j not in excluded_judgments:
                    dialectic.add(j)
                    grew = True
        for oid in all_confirmed - dialectic:
            t = objs[oid][1].get("target") or {}
            if t.get("kind") == "conflict" and t.get("conflict") in touching \
                    and oid not in excluded_judgments:
                dialectic.add(oid)
                grew = True
        for eid, (rt, p) in objs.items():
            if rt != "Defeats" or eid not in valid_edges:
                continue
            f, t = p.get("from"), p.get("to")
            if f in dialectic and t in all_confirmed \
                    and t not in dialectic \
                    and t not in excluded_judgments:
                dialectic.add(t)
                grew = True
            if t in dialectic and f in all_confirmed \
                    and f not in dialectic \
                    and f not in excluded_judgments:
                dialectic.add(f)
                grew = True
        if not grew:
            break

    # premise evaluation for every dialectic judgment, cached per manifest
    # so the same PremiseManifestId is observed only once per query
    manifest_cache = {}

    def _prem(mid):
        if mid not in manifest_cache:
            manifest_cache[mid] = _manifest_status(
                objs, mid, root, observations)
        return manifest_cache[mid]

    prem_of = {oid: _prem(objs[oid][1].get("premises"))
               for oid in dialectic}
    # SC-1: judgment applicability at this cut. Outside removes the
    # judgment from the result set entirely; Unknown cannot prove
    # applicability so it stays out of the graph but propagates
    # uncertainty (same channel as Unknown premises).
    scope_obs = observations if observations is not None \
        else _capture_observations(ledger, root, objs)
    # VS-3/Qualifies: a confirmed Qualifies edge whose guard Matches adds
    # its condition Scope's conditions to the target's effective scope
    # (logical AND). Match -> restriction applies; Outside -> inert;
    # Unknown -> compare with/without and propagate Unknown only when
    # the outcome would differ. The restriction survives the source's
    # defeat — it is removed only by revising the target judgment.
    qual_extra = {}
    qual_pending = {}
    for eid, (rt, p) in objs.items():
        if rt != "Qualifies" or eid not in valid_edges:
            continue
        dst = p.get("to")
        if dst not in dialectic:
            continue
        if _guard_eval(p.get("confirmation"), scope_obs) != "Match":
            continue
        cond_scope = p.get("condition")
        r = _eval_scope(cond_scope, scope_obs)
        conds = (cond_scope or {}).get("conditions") or [] \
            if isinstance(cond_scope, dict) else []
        if r == "Match":
            qual_extra.setdefault(dst, []).extend(conds)
        elif r == "Unknown":
            qual_pending.setdefault(dst, []).extend(conds)

    def _effective_scope(oid):
        own = objs[oid][1].get("scope")
        if not isinstance(own, dict) or own.get("state") != "Declared":
            return "Unknown"
        conds = list(own.get("conditions") or []) \
            + qual_extra.get(oid, [])
        r0 = _eval_scope({"state": "Declared", "conditions": conds},
                         scope_obs)
        if oid in qual_pending:
            r1 = _eval_scope(
                {"state": "Declared",
                 "conditions": conds + qual_pending[oid]}, scope_obs)
            if r1 != r0:
                return "Unknown"
        return r0

    scope_of = {oid: _effective_scope(oid) for oid in dialectic}
    scope_out = {oid for oid, s in scope_of.items() if s == "Outside"}
    scope_unknown = {oid for oid, s in scope_of.items()
                     if s == "Unknown"}
    # only Fresh + in-scope judgments enter the attack graph;
    # Drifted/Missing/Unknown never enter the graph.
    eligible = {oid for oid, s in prem_of.items()
                if s == "Fresh"} - scope_out - scope_unknown
    uncertain = {oid for oid, s in prem_of.items() if s == "Unknown"} \
        | scope_unknown

    # PL-1: scoped supersedes — a confirmed successor's replacement_scope
    # evaluated at this cut excludes the predecessor from the attack
    # graph only where it matches. Outside keeps the predecessor;
    # Unknown propagates uncertainty. A Drifted successor never
    # auto-restores the predecessor — the exclusion stands and the
    # reason is reported via superseded_by.
    superseded_by = {}
    for oid in sorted(dialectic):
        for sup in objs[oid][1].get("supersedes") or []:
            pred = sup.get("predecessor")
            if pred not in dialectic:
                continue
            r = _eval_scope(sup.get("replacement_scope"), scope_obs)
            if r == "Match":
                superseded_by[pred] = oid
                eligible.discard(pred)
            elif r == "Unknown":
                uncertain.add(pred)
    eligible -= set(superseded_by)

    # ProposalTrace provenance (N2 acceptance): a disposition's attempt
    # may live on the Proposal itself (explicit publish-time binding,
    # `Proposal.attempt`) or on AttemptResult records that reference it.
    # Publish ORDER cannot identify the origin — an integrator's attempt
    # may reference a proposal before the worker's attempt arrives — so
    # without the explicit binding only a SINGLE distinct referencing
    # attempt resolves; multiple candidates report no attempt rather
    # than guessing (N2-R23, parity with why.rs).
    prop_attempts = {}
    attempt_evidence = {}
    attempt_objs = {}
    for oid, (rt, p) in objs.items():
        if rt == "AttemptResult":
            if p.get("proposal") and p.get("attempt"):
                prop_attempts.setdefault(p["proposal"], set()).add(
                    p["attempt"])
            if p.get("evidence") and p.get("attempt"):
                attempt_evidence.setdefault(p["attempt"], set()).add(
                    p["evidence"])
        elif rt == "Attempt":
            attempt_objs[oid] = p
    prop_attempt = {pid: next(iter(ands))
                    for pid, ands in prop_attempts.items()
                    if len(ands) == 1}

    out_judgments = []
    payload_of = {jid: p for jid, p in judgments}
    for jid, j in judgments:
        disps = []
        for d in j.get("dispositions", []):
            pid = d.get("proposal")
            proposer = summary = attempt = None
            start_cut = disp_actor = None
            disp_evidence = []
            if pid in objs:
                _, pp = objs[pid]
                proposer = pp.get("proposer")
                attempt = pp.get("attempt")
                raw = (pp.get("content") or {}).get("text") or ""
                summary = re.sub(r"^\[[^\]]+\]\s*", "", raw)
            if not attempt:
                attempt = prop_attempt.get(pid)
            if attempt and attempt in attempt_objs:
                ap = attempt_objs[attempt]
                start_cut = ap.get("start_cut")
                disp_actor = ap.get("actor")
                disp_evidence = sorted(attempt_evidence.get(attempt, ()))
            if start_cut is None and pid in objs:
                start_cut = objs[pid][1].get("start_cut")
            disps.append({
                "label": _label_of(objs, pid),
                "proposal": pid,
                "proposer": proposer,
                "actor": disp_actor or proposer,
                "attempt": attempt,
                "start_cut": start_cut,
                "evidence": disp_evidence,
                "outcome": d.get("outcome"),
                "summary": summary,
                "reason": (d.get("reason") or {}).get("summary"),
                "milestone": d.get("milestone"),
            })
        evs = []
        for eid in j.get("evidence", []):
            if eid in objs:
                _, ep = objs[eid]
                evs.append({
                    "evidence": eid,
                    "claim": (ep.get("claim") or {}).get("text"),
                    "artifact": ep.get("artifact"),
                    "method": ep.get("method"),
                    "state": _evidence_standing(ledger, objs, eid,
                                                view=view),
                })
        # realization info from the anchor that links this judgment
        aid = anchor_of_judgment.get(jid, anchor_id)
        _, ap = objs[aid]
        snap = objs.get(ap.get("snapshot"), ({}, {}))[1] if ap.get("snapshot") in objs else {}
        out_judgments.append({
            "judgment": jid,
            "level": j.get("level"),
            "conclusion": j.get("conclusion"),
            "confirmed": jid in valid_confirmed,
            "confirmed_by": ((j.get("confirmation") or {}).get("principal")
                             if jid in valid_confirmed else None),
            "premise_status": _prem(j.get("premises")),
            "scope": scope_of.get(jid),
            "superseded_by": superseded_by.get(jid),
            "derived_from": j.get("derived_from", []),
            "decided_by": j.get("recorder"),
            "reason": (j.get("reason") or {}).get("summary"),
            "dispositions": disps,
            "evidence": evs,
            "evaluation_cut": j.get("evaluation_cut"),
            "realization": {
                "change": snap.get("change") or anchor_change,
                "commit": snap.get("commit"),
                "role": "Implement",
            },
        })

    # The query cut is the ledger head at query time — captured ONCE and used
    # for both the visible set and the reported revision (no read tearing).
    # decision.state is derived only from CONFIRMED judgments: candidates
    # alone can never yield Resolved. Verdicts are compared by
    # (conclusion, canonical claim, per-proposal outcomes) per VS-3 — two
    # confirmed judgments with the same conclusion but different claims or
    # dispositions are NOT the same verdict -> Unknown.
    # query_revision was captured once above; objs and the reported cut
    # share the same ledger revision (no read tearing).
    confirmed = [j for j in out_judgments if j.get("confirmed")]
    confirmed_ids = {j["judgment"] for j in confirmed}

    # VS-1: grounded extension over ELIGIBLE (Fresh-premise) dialectic
    # judgments only — Drifted/Missing/Unknown never enter the graph.
    # VS-2 then narrows the selection set via applicable Resolves.
    extension = _grounded_extension(objs, eligible,
                                    observations=scope_obs,
                                    valid_edges=valid_edges)
    for j in out_judgments:
        jid = j["judgment"]
        if jid in extension:
            j["extension"] = extension[jid]
        elif jid in dialectic:
            j["extension"] = "unevaluated"
        else:
            j["extension"] = None

    # detection premises of every relevant conflict go through the same
    # manifest cache — compared against the manifest the Conflict
    # recorded at detection time, never the currently-configured latest
    conf_prem = {}
    for oid, (rt, p) in objs.items():
        if rt == "Conflict" \
                and (cp_ := _conflict_parts(p)) is not None \
                and cp_ & dialectic:
            conf_prem[oid] = _prem(p.get("detection_premises"))

    excluded, conflict_states = _conflict_selection(
        objs, dialectic, extension, eligible=eligible, prem_of=prem_of,
        conf_prem=conf_prem, observations=scope_obs,
        valid_edges=valid_edges)
    # report only conflicts that involve the queried change's judgments
    display_states = {cid: st for cid, st in conflict_states.items()
                      if set(st["participants"]) & confirmed_ids}
    for j in out_judgments:
        if j["judgment"] in excluded:
            j["excluded_by_resolution"] = True

    out_conflicts = []
    hard_conflict = False
    for cid, st in display_states.items():
        entry = {
            "conflict": cid, "kind": st["kind"],
            "participants": sorted(st["participants"]),
            "state": st["state"],
            "resolved_by": st.get("resolved_by"),
            "detection_premise_status":
                st.get("detection_premise_status")}
        res = st.get("resolution")
        if res and res["judgment"] in objs:
            rj = objs[res["judgment"]][1]
            entry["resolution"] = {
                "judgment": res["judgment"],
                "reason": (rj.get("reason") or {}).get("summary"),
                "confirmed_by": (rj.get("confirmation") or {})
                .get("principal"),
                "selected": res["selected"]}
        out_conflicts.append(entry)
        if st["state"] == "active" and st["kind"] != "GoalTradeoff":
            hard_conflict = True

    # verdicts are evaluated over the DISPLAY selection set only:
    # `in` judgments minus participants excluded by applied resolutions.
    # Resolution judgments' own propositions never mix into A/B verdicts.
    display_selection = {j for j, s in extension.items()
                         if s == "in" and j not in excluded} \
        & confirmed_ids
    verdict_keys = [_verdict_key(payload_of[jid])
                    for jid in display_selection]
    # An unresolved conflict on the target reports Conflict even when no
    # adoptable verdict remains (mutual attacks -> all undecided must not
    # hide behind Unknown).
    if hard_conflict:
        state = "Conflict"
    elif not verdict_keys:
        state = "Unknown"
    elif len(set(verdict_keys)) > 1:
        state = "Unknown"
    else:
        sel_confirmed = [j for j in confirmed
                         if j["judgment"] in display_selection]
        states = {j.get("premise_status") for j in sel_confirmed} \
            or {"Unknown"}
        if states & {"Drifted", "Missing"}:
            state = "Drifted"
        elif "Unknown" in states:
            state = "Unknown"
        else:
            state = "Resolved"

    # conservative propagation (v0): an unevaluable (Unknown-premise)
    # judgment connected to the dialectic graph by an attack or a
    # resolution edge could have changed the outcome — never report a
    # clean Resolved while that doubt exists
    uncertain_edges = set()
    for oid in uncertain:
        for eid, (rt, p) in objs.items():
            if eid not in valid_edges:
                continue
            if rt == "Defeats" and (p.get("from") == oid
                                    or p.get("to") == oid):
                uncertain_edges.add(oid)
            elif rt in ("Resolves", "AcknowledgesTension") \
                    and p.get("from") == oid \
                    and p.get("to") in conflict_states:
                uncertain_edges.add(oid)
    if state == "Resolved" and uncertain_edges:
        state = "Unknown"
    # a conflict whose premises cannot be evaluated (unknown) may change
    # the adoption outcome — never claim Resolved over that doubt;
    # stale alone never produces Conflict either (only "active" does)
    if state == "Resolved" and any(
            st["state"] == "unknown" for st in display_states.values()):
        state = "Unknown"
    # SC-1/edge guards: an applicability or guard that cannot be
    # evaluated at this cut could change the outcome — never claim a
    # clean Resolved over that doubt
    guard_unknown = set()
    for eid, (rt, p) in objs.items():
        if eid not in valid_edges \
                or rt not in ("Defeats", "Resolves", "AcknowledgesTension",
                              "Supports", "Qualifies"):
            continue
        if _guard_eval(p.get("confirmation"), scope_obs) == "Unknown":
            for ep in (p.get("from"), p.get("to")):
                if ep in dialectic:
                    guard_unknown.add(ep)
    if state == "Resolved" and (guard_unknown
                                or (scope_unknown & confirmed_ids)):
        state = "Unknown"
    if version_unknown and state == "Resolved":
        # the change's version at the cut's jj operation could not be
        # established — applicability is unproven, never a clean Resolved
        state = "Unknown"
    if trace is not None and trace["restore_unknown"] \
            and state == "Resolved":
        # an undo destination on this lineage cannot name its restore
        # source — the restored version's provenance is unknown
        state = "Unknown"
    if state == "Resolved" and trace is not None:
        # N2-R6: a CONFIRMED judgment realized only on anchors whose
        # provenance is unproven could have entered the conclusion had
        # the mapping been confirmed — never claim a clean Resolved
        # over that doubt. Exclusions on dead (undone) or retracted
        # links are definitive and do not downgrade; mere unproven
        # anchors without judgments do not either.
        ineligible = trace["dead"] | trace["unproven"]
        for jid in excluded_judgments:
            if jid not in valid_confirmed:
                continue
            live = [la for la, ret in all_links.get(jid, [])
                    if not ret]
            if live and all(la in ineligible for la in live) \
                    and any(la in trace["unproven"] for la in live):
                state = "Unknown"
                break
    # CA-3: rewrite provenance for this change's anchors — RewriteRecords
    # whose sources or destinations touch the target's anchor set.
    # Judgments anchored on a rewrite destination carry inherited code
    # provenance; the distinction is reported per judgment.
    anchor_set = set(anchor_ids)
    rewrites = []
    for oid, (rt, p) in objs.items():
        if rt != "RewriteRecord":
            continue
        srcs = set(p.get("sources") or [])
        dsts = set(p.get("destinations") or [])
        if (srcs | dsts) & anchor_set:
            rewrites.append({
                "record": oid, "kind": p.get("kind"),
                "before": p.get("before"), "after": p.get("after"),
                "sources": sorted(srcs), "destinations": sorted(dsts),
                "provenance": p.get("provenance")})
    rewrites.sort(key=lambda r: r["record"])

    for j in out_judgments:
        jid = j["judgment"]
        mapped = anchor_of_judgment.get(jid)
        aid = mapped if mapped is not None else anchor_id
        j["realization"]["anchor"] = aid
        # link-level provenance: every visible link with its class and,
        # for inherited links, the rewrite records on the path taken —
        # a judgment can hold direct and inherited links at once
        jlinks = []
        for loid, la in sorted(links_of_judgment.get(jid, [])):
            entry = {"link": loid, "anchor": la,
                     "class": ("direct" if la in trace["same_version"]
                               else "inherited") if trace is not None
                              else "direct"}
            if trace is not None and la in trace["inherited"]:
                entry["via"] = list(trace["inherited"][la])
            jlinks.append(entry)
        j["realization"]["links"] = jlinks
        # via_rewrite is derived from the per-link output itself: the
        # judgment's code arrived through a confirmed rewrite path iff
        # at least one of its links is inherited and carries the record
        # path that produced it — never a contradictory commit guess
        j["realization"]["via_rewrite"] = any(
            l["class"] == "inherited" and l.get("via")
            for l in jlinks)

    # CA-4: code conflicts observed at this change's anchors, with their
    # resolutions (chosen sides / combined result / resolution judgment).
    code_conflicts = []
    for oid, (rt, p) in sorted(objs.items()):
        if rt != "CodeConflict" or p.get("anchor") not in anchor_set:
            continue
        resolutions = []
        for rid_, (rt2, rp) in sorted(objs.items()):
            if rt2 != "CodeResolution" or rp.get("conflict") != oid:
                continue
            rj = objs.get(rp.get("judgment"))
            rjp = rj[1] if rj else {}
            resolutions.append({
                "record": rid_,
                "judgment": rp.get("judgment"),
                "result_anchor": rp.get("result_anchor"),
                "chosen_sides": rp.get("chosen_sides") or [],
                "combined": bool(rp.get("combined")),
                "reason": (rjp.get("reason") or {}).get("summary")})
        code_conflicts.append({
            "conflict": oid, "path": p.get("path"),
            "anchor": p.get("anchor"),
            "sides": [{"label": s.get("label"),
                       "object": s.get("object"),
                       "missing_reason": s.get("missing_reason")}
                      for s in (p.get("sides") or [])],
            "resolutions": resolutions})

    # VS-5/VO-2: verification summary — obligations derived from visible
    # requirement chain tails; satisfaction from VerificationRecorded ->
    # VerificationRecord links. Same fixed view as the dialectic pass.
    snap_id = objs[anchor_id][1].get("snapshot")
    # an unknown version supplies NO commit to obligation evaluation —
    # commit-bound verification results cannot be claimed for a version
    # that was never established (M1)
    target_commit = None if version_unknown else (
        objs[snap_id][1].get("commit") if snap_id in objs else None)
    verification = _verification_summary(
        ledger, objs, view, scope_obs, anchor_change, target_commit)

    # N2: the realization trace separates links realized directly on
    # the selected version from provenance inherited through confirmed
    # rewrite mappings, lists the records on the paths taken, and
    # reports excluded (undone/unproven) anchors as diagnostics.
    if trace is not None:
        direct_links = sorted(oid for oid, c in link_class.items()
                              if c == "direct")
        inherited_links = sorted(oid for oid, c in link_class.items()
                                 if c == "inherited")
        # judgments kept out of the conclusion by provenance, with
        # their ids and exclusion reasons preserved for history
        excluded_list = [
            {"judgment": jid, "reason": excluded_judgments[jid]}
            for jid in sorted(excluded_judgments)]
        realization_trace = {
            "anchor": anchor_id,
            "direct": direct_links,
            "inherited": inherited_links,
            "rewrites": sorted(trace["records"]),
            "origin_splits": sorted(trace["origin_splits"]),
            "missing": trace["missing"],
            "excluded": excluded_list,
        }
    else:
        realization_trace = {
            "anchor": anchor_id, "direct": [], "inherited": [],
            "rewrites": [], "origin_splits": [], "excluded": [],
            "missing": [{"code": "version-unknown",
                         "detail": "the change's version could not be "
                                   "established; no provenance path "
                                   "was traced",
                         "related": [anchor_id]}]}

    result = {
        "cut": cut_out,
        "target": {"kind": "change", "change_id": anchor_change},
        "decision": {"state": state, "judgments": out_judgments},
        "conflicts": out_conflicts,
        "rewrites": rewrites,
        "realization_trace": realization_trace,
        "code_conflicts": code_conflicts,
        "verification": verification,
    }
    if version_unknown:
        result["anchor_version"] = "unknown"
    # PM-2: impact analysis only when a comparison cut is given — diff
    # the two fixed observation sets and trace reference paths. Without
    # --compare-from the report is omitted entirely.
    if getattr(args, "compare_from", None):
        before = _load_cut(ledger, args.compare_from)
        result["impact"] = _trace_impact(
            objs, scope_obs, before["observations"], before["objs"],
            before["cut"], cut_out,
            before_inv=before.get("inventory"),
            after_inv=(fixed or {}).get("inventory") or [])
    if fixed is not None:
        # VS-4: fixed queries return sets in deterministic order and
        # report CURRENT artifact availability separately — it never
        # enters the derived equality for the same CutRef.
        result["live_availability"] = _live_availability(
            ledger, objs, result)
        # R10/R11: current external corroboration of the selected
        # snapshot's recorded tree — reported separately and NEVER part
        # of the fixed derived equality. With no anchor selected at the
        # cut's operation (anchor_version unknown) there is nothing to
        # corroborate: report null/Unavailable rather than letting a
        # fallback anchor's tree look authoritative.
        if version_unknown:
            result["snapshot_corroboration"] = {
                "snapshot": None, "state": "Unavailable"}
        else:
            srt, sp = objs.get(snap_id, (None, {})) \
                if isinstance(snap_id, str) else (None, {})
            state = _tree_state(sp, root) \
                if srt == "RealizationSnapshot" and isinstance(sp, dict) \
                else "Unavailable"
            result["snapshot_corroboration"] = {
                "snapshot": snap_id if isinstance(snap_id, str) else None,
                "state": state}
        js = result["decision"]["judgments"]
        js.sort(key=lambda j: j.get("judgment") or "")
        for j in js:
            j["dispositions"].sort(
                key=lambda d: json.dumps(d, sort_keys=True))
            j["evidence"].sort(key=lambda e: e.get("evidence") or "")
            j["derived_from"] = sorted(j.get("derived_from") or [])
        result["conflicts"].sort(key=lambda c: c.get("conflict") or "")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _label_of(objs, pid):
    """Recover display label A/B/... from proposal content prefix if present."""
    if pid not in objs:
        return None
    _, pp = objs[pid]
    text = (pp.get("content") or {}).get("text", "")
    m = re.match(r"^\[([A-Za-z0-9_-]+)\]", text)
    return m.group(1) if m else pid[:12]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gj")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("decide")
    p.add_argument("--event-id",
                   help="stable caller event id; resend with same input replays")
    p.add_argument("--reason", required=True)
    p.add_argument("--claim")
    p.add_argument("--level", default="Level2")
    p.add_argument("--conclusion", default="Integrate")
    p.add_argument("--proposal", action="append",
                   help="LABEL=summary (repeatable)")
    p.add_argument("--compared-json",
                   help="JSON file with {compared: [{label, summary, outcome, reason, milestone, proposer}]}")
    p.add_argument("--author", action="append", help="LABEL=PrincipalId")
    p.add_argument("--outcome", action="append", help="LABEL=Accept|Defer|Reject|Hold|Partial")
    p.add_argument("--item-reason", action="append", help="LABEL=reason text")
    p.add_argument("--milestone", action="append", help="LABEL=name")
    p.add_argument("--milestone-flag")
    p.add_argument("--actor")
    p.add_argument("--evidence-cmd")
    p.add_argument("--evidence-claim")
    p.add_argument("--evidence-method")
    p.add_argument("--replayable", action="store_true",
                   help="mark evidence replayable (records a ReplaySpec)")
    p.add_argument("--conflict",
                   help="target a ConflictId instead of the current change "
                        "(resolution reasoning; confirm via `gj confirm`)")
    p.add_argument("--code-conflict",
                   help="target a CodeConflictId instead of the current "
                        "change (CA-4 code-conflict resolution judgment)")
    p.add_argument("--attempt", help="AttemptId that produced the "
                   "proposals (explicit provenance binding, N2-R23)")
    p.set_defaults(fn=cmd_decide)

    p = sub.add_parser("attempt")
    p.add_argument("--actor")
    p.add_argument("--source", help="integration source label (idempotency "
                                    "namespace; default 'attempt')")
    p.add_argument("--event-id", help="caller request id for safe resend")
    p.add_argument("--purpose", required=True,
                   help="what this parallel work attempt is for")
    p.add_argument("--start-cut",
                   help="CutRef JSON for the work's starting point "
                        "(default: capture the current cut)")
    p.add_argument("--requirement", action="append",
                   help="RequirementId prefix this attempt serves")
    p.add_argument("--result", action="append", required=True,
                   help="KIND=REF outcome: proposal=ID, change=ANCHOR, "
                        "evidence=ID (repeatable)")
    p.set_defaults(fn=cmd_attempt)

    p = sub.add_parser("confirm")
    p.add_argument("judgment", help="candidate JudgmentId (prefix ok)")
    p.add_argument("--actor")
    p.add_argument("--token", help="confirmation token (or GJ_CONFIRM_TOKEN)")
    p.set_defaults(fn=cmd_confirm)

    p = sub.add_parser("grant")
    p.add_argument("--to", required=True, help="principal to delegate to")
    p.add_argument("--ops", help="comma-separated AuthorityOperations "
                   "(default: all operations the granter holds)")
    p.add_argument("--judgment", required=True,
                   help="confirmed judgment motivating the grant")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_grant)

    p = sub.add_parser("revoke")
    p.add_argument("--authority", required=True, help="AuthorityId prefix")
    p.add_argument("--judgment", required=True,
                   help="confirmed judgment motivating the revocation")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_revoke)

    p = sub.add_parser("observe")
    p.add_argument("--rev", default="@")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_observe)

    p = sub.add_parser("premise")
    p.add_argument("path")
    p.add_argument("--key")
    p.add_argument("--ast", metavar="FUNC",
                   help="record a Python AST signature premise for FUNC")
    p.set_defaults(fn=cmd_premise)

    p = sub.add_parser("rewrite")
    p.add_argument("--kind", required=True,
                   choices=["Amend", "Rebase", "Split", "Squash", "Undo"])
    p.add_argument("--from", dest="src", action="append", required=True,
                   help="source ChangeAnchor id/prefix (repeatable)")
    p.add_argument("--to", dest="dst", action="append", required=True,
                   help="destination ChangeAnchor id/prefix (repeatable)")
    p.add_argument("--note")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_rewrite)

    p = sub.add_parser("code-conflict")
    p.add_argument("--anchor", default="current",
                   help="ChangeAnchor id/prefix, or 'current' (default)")
    p.add_argument("--from-jj", action="store_true",
                   help="import jj's conflicted paths/side objects at "
                        "--rev instead of caller-asserted sides")
    p.add_argument("--rev", default=None,
                   help="jj rev to observe conflicts at (with "
                        "--from-jj; default @)")
    p.add_argument("--path", default=None,
                   help="conflicted path (caller-asserted mode)")
    p.add_argument("--side", action="append",
                   help="side spec: label or label=objectid (repeatable)")
    p.add_argument("--missing", action="append",
                   help="missing side spec: label=reason (repeatable)")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_code_conflict)

    p = sub.add_parser("code-resolution")
    p.add_argument("--conflict", required=True,
                   help="CodeConflict id/prefix")
    p.add_argument("--judgment", required=True,
                   help="confirmed Judgment id/prefix carrying the reason")
    p.add_argument("--anchor", default="current",
                   help="result ChangeAnchor id/prefix, or 'current'")
    p.add_argument("--sides", required=True,
                   help="comma-separated chosen side labels")
    p.add_argument("--combined", action="store_true",
                   help="resolution merged several sides")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_code_resolution)

    p = sub.add_parser("gc")
    p.add_argument("--dry-run", action="store_true",
                   help="preview retention candidates; never deletes")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_gc)

    p = sub.add_parser("status")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("conflicts")
    p.set_defaults(fn=cmd_conflicts)

    p = sub.add_parser("conflict")
    p.add_argument("--overlap-json",
                   help="Scope JSON for the conflict overlap region "
                        "(default: declared empty)")
    p.add_argument("--participants", required=True,
                   help="comma-separated JudgmentId prefixes (>=2)")
    p.add_argument("--kind", required=True,
                   choices=["LogicalContradiction", "ResourceInterference",
                            "ScopeCollision", "ArchitecturalIncompatibility",
                            "GoalTradeoff"])
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_conflict)

    p = sub.add_parser("defeats")
    p.add_argument("--from", dest="src", required=True,
                   help="attacking JudgmentId (prefix ok)")
    p.add_argument("--to", dest="dst", required=True,
                   help="defeated JudgmentId (prefix ok)")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_defeats)

    p = sub.add_parser("qualifies")
    p.add_argument("--from", dest="src", required=True,
                   help="source JudgmentId (prefix ok)")
    p.add_argument("--to", dest="dst", required=True,
                   help="target JudgmentId (prefix ok)")
    p.add_argument("--condition", required=True,
                   help="Scope JSON restricting the target's applicability")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_qualifies)

    p = sub.add_parser("resolves")
    p.add_argument("--judgment", required=True,
                   help="confirmed resolution JudgmentId (prefix ok)")
    p.add_argument("--conflict", required=True,
                   help="ConflictId being resolved (prefix ok)")
    p.add_argument("--selected", required=True,
                   help="comma-separated participant JudgmentId prefixes")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_resolves)

    p = sub.add_parser("acknowledges")
    p.add_argument("--judgment", required=True,
                   help="confirmed judgment targeting the conflict")
    p.add_argument("--conflict", required=True,
                   help="GoalTradeoff ConflictId (prefix ok)")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_acknowledges)

    p = sub.add_parser("evidence")
    p.add_argument("evidence", help="EvidenceCapsule id (prefix ok)")
    p.set_defaults(fn=cmd_evidence)

    p = sub.add_parser("evidence-event")
    p.add_argument("evidence", help="EvidenceCapsule id (prefix ok)")
    p.add_argument("--kind", required=True,
                   choices=["AttestationAdded", "ResourceUnavailable",
                            "VerificationRecorded"])
    p.add_argument("--reason")
    p.add_argument("--resource", help="unavailable resource description")
    p.add_argument("--attestation", help="AttestationId for AttestationAdded")
    p.add_argument("--verification",
                   help="VerificationRecord/AttestationVerification id "
                        "for VerificationRecorded")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_evidence_event)

    p = sub.add_parser("requirement")
    p.add_argument("--target",
                   help="\"current\" or a SubjectRef JSON object "
                        "(default: current change anchor)")
    p.add_argument("--expected-behavior", required=True)
    p.add_argument("--scope-json",
                   help="Scope payload JSON; omitted -> Unknown, explicit "
                        "Declared empty stays distinct")
    p.add_argument("--templates-json",
                   help="JSON file: array of {key, criterion, "
                        "expected_result, accepted_evidence, runner?, "
                        "scope?}")
    p.add_argument("--previous",
                   help="previous RequirementId (prefix ok); the chain "
                        "rejects branching from one version")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_requirement)

    p = sub.add_parser("ruleset")
    p.add_argument("--attestor", action="append",
                   help="NAME=Provenance|VerificationResult|Both "
                        "(repeatable; upserts into trusted_attestors)")
    p.add_argument("--remove-attestor", action="append",
                   help="principal name to revoke (repeatable)")
    p.add_argument("--attestor-key", action="append",
                   help="NAME=KEY: register/replace the attestor's "
                        "signing public key (key line, @path or key "
                        "file; repeatable)")
    p.add_argument("--verifier", action="append",
                   help="principal name to register as a verification "
                        "signer (repeatable)")
    p.add_argument("--verifier-key", action="append",
                   help="NAME=KEY: register/replace a verifier's public "
                        "key (repeatable)")
    p.add_argument("--remove-verifier", action="append",
                   help="verifier principal name to revoke (repeatable)")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_ruleset)

    p = sub.add_parser("attest")
    p.add_argument("evidence", help="EvidenceCapsule id (prefix ok)")
    p.add_argument("--attestor", required=True,
                   help="PrincipalId of the attesting party")
    p.add_argument("--guarantee", required=True,
                   choices=["Provenance", "VerificationResult"])
    p.add_argument("--content", required=True,
                   help="claim text the attestation stands behind")
    p.add_argument("--artifact",
                   help="ArtifactHash attested (default: the capsule's)")
    p.add_argument("--verification",
                   help="VerificationRecordId (prefix ok) this "
                        "attestation vouches for (VO-2 binding)")
    p.add_argument("--key-file",
                   help="OpenSSH private key that signs the attestation "
                        "statement (EV-1 authenticated issuer)")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_attest)

    p = sub.add_parser("attest-verify")
    p.add_argument("--attestation", required=True,
                   help="AttestationId (prefix ok)")
    p.add_argument("--result", required=True,
                   help="verification result text "
                        "(success-family values count as success)")
    p.add_argument("--ruleset",
                   help="RulesetId the check ran under "
                        "(default: current ruleset)")
    p.add_argument("--evidence", action="append",
                   help="EvidenceCapsule id (prefix ok) to link via a "
                        "VerificationRecorded event (repeatable)")
    p.add_argument("--verifier",
                   help="PrincipalId of the authenticated verifier")
    p.add_argument("--key-file",
                   help="OpenSSH private key that signs the verification "
                        "statement (requires --verifier)")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_attest_verify)

    p = sub.add_parser("evidence-replay")
    p.add_argument("evidence", help="EvidenceCapsule id (prefix ok)")
    p.add_argument("--requirement", required=True,
                   help="RequirementId (prefix ok) owning the obligation")
    p.add_argument("--template", required=True,
                   help="template key inside that requirement")
    p.add_argument("--actor")
    p.add_argument("--token")
    p.set_defaults(fn=cmd_evidence_replay)

    p = sub.add_parser("why")
    p.add_argument("change")
    p.add_argument("--actor")
    p.add_argument("--cut",
                   help="CutRef JSON path: fixed historical query, no sync")
    p.add_argument("--compare-from",
                   help="CutRef JSON path: PM-2 impact analysis against "
                        "this earlier cut")
    p.set_defaults(fn=cmd_why)

    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except (LedgerError, jjinfo.JjError, ValueError) as e:
        print(f"gj: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
