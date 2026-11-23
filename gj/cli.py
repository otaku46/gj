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

from . import astsig, canon, jjinfo, records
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
        trusted_attestors=[], reuse_rules=[],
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
            })
    for spec in args.proposal or []:
        label, _, summary = spec.partition("=")
        items.append({"label": label, "summary": summary, "proposer": None,
                      "outcome": None, "reason": None, "milestone": None})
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


def _authority_for(ledger, actor, operation, rid=None):
    """Find a visible, non-revoked Authority record granting `operation`.

    Revocation: an AuthorityChange{kind:"Revoke"} names the revoked
    AuthorityId; revocation also propagates to descendants via the
    parent_grant chain (spec SE-2). Returns the AuthorityId or None.
    """
    objs = ledger.visible_objects(rid)
    auths = {oid: p for oid, (rt, p) in objs.items() if rt == "Authority"}
    revoked = {payload.get("authority") for _, (rt, payload) in objs.items()
               if rt == "AuthorityChange" and payload.get("kind") == "Revoke"}

    def alive(aid):
        seen = set()
        while aid and aid in auths and aid not in seen:
            if aid in revoked:
                return False
            seen.add(aid)
            aid = auths[aid].get("parent_grant")
        return True

    for oid, p in auths.items():
        if p.get("principal") == actor \
                and operation in (p.get("operations") or []) \
                and alive(oid):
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
        input_digest = canon.artifact_hash(json.dumps({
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
        }, ensure_ascii=False, sort_keys=True).encode())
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
    ruleset_id = _latest_of(ledger, "Ruleset")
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
    if getattr(args, "conflict", None):
        if args.compared_json or args.proposal or args.evidence_cmd:
            raise LedgerError(
                "--conflict cannot be combined with --compared-json, "
                "--proposal, or --evidence-cmd")
        cobj = ledger.visible_objects(head)
        conflict_id, _cp = _resolve_typed(cobj, args.conflict, "Conflict")
        conflict_target = records.subject("conflict", conflict=conflict_id)

    # --- evidence (optional) ---
    capsule_payload = obs_payload = artifact_hash = None
    evidence_id = None
    if args.evidence_cmd and not conflict_target:
        p = subprocess.run(args.evidence_cmd, shell=True,
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise LedgerError(
                f"evidence command failed with exit code {p.returncode}; "
                "refusing to attach it to a success claim")
        output = (f"exit_code: {p.returncode}\n\n"
                  + (p.stdout or "") + (p.stderr or "")).encode()
        artifact_hash = ledger.put_artifact(output)
        # --replayable: preserve the command itself as an artifact so the
        # replay closure contains actual reproduction inputs, not just the
        # observed output. criterion binds the expected result to the exact
        # command bytes; closure keeps command + output retrievable (EV-2).
        replay_spec = None
        if args.replayable:
            cmd_hash = ledger.put_artifact(args.evidence_cmd.encode())
            replay_spec = records.mk(
                "ReplaySpec", runner="local-shell",
                environment="local", criterion=cmd_hash,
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
            available_artifacts=[artifact_hash], runner_available=True,
            environment_available=True, criterion_available=True,
            trusted_attestations=[])

    # --- context snapshot for this decision cut ---
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id,
        observations=[], inventory=[],
        evidence_inputs=[obs_payload] if obs_payload else [])
    context_id = records.oid("ContextSnapshot", ctx_payload)
    cut = records.mk("CutRef", ledger_revision=head, operation=operation,
                     context=context_id, ruleset=ruleset_id)

    # --- proposals + dispositions ---
    compared = _parse_compared(args)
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
        prop_payload = records.mk(
            "Proposal", target=target_ref, proposer=it["proposer"],
            content=records.claim("DesignChoice", f"[{it['label']}] {it['summary']}"),
            reason=records.reason(it["reason"] or it["summary"]),
            start_cut=cut)
        pid = records.oid("Proposal", prop_payload)
        proposal_ids[it["label"]] = pid
        tx.append((f"proposal:{it['label']}", "Proposal", prop_payload))
        disp = records.mk(
            "Disposition", proposal=pid, outcome=it["outcome"],
            reason=records.reason(it["reason"] or it["summary"]),
            adopted_parts=[], milestone=it["milestone"])
        disposition_payloads.append((it, disp))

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
            rid, out = ledger.publish_idempotent(
                tx, expected_parent=head, source="decide",
                event_id=args.event_id, input_digest=input_digest,
                result_ids=[judgment_id])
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
    if args.event_id:
        ledger.idem_store("decide", args.event_id, input_digest, result)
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

    ruleset_id = _latest_of(ledger, "Ruleset")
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

    # Idempotent replay: if this candidate already has a confirmed descendant,
    # return the first confirmation rather than minting another judgment.
    for oid, (rt, p) in objs.items():
        if rt == "Judgment" and p.get("confirmation") is not None \
                and old_oid in (p.get("derived_from") or []):
            print(json.dumps({"revision": head, "candidate": old_oid,
                              "judgment": oid,
                              "confirmed_by": p.get("recorder"),
                              "replayed": True}, indent=2))
            return

    operation = jjinfo.current_operation(root)
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id, observations=[], inventory=[], evidence_inputs=[])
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


def _seal_cut(ledger, root, ruleset_id, head, operation):
    ctx_payload = records.mk(
        "ContextSnapshot", as_of_revision=head, operation=operation,
        ruleset=ruleset_id, observations=[], inventory=[], evidence_inputs=[])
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


def _resolve_judgment(objs, prefix, confirmed_only=False):
    oid, p = _resolve_typed(objs, prefix, "Judgment")
    if confirmed_only and p.get("confirmation") is None:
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
    ruleset_id = _latest_of(ledger, "Ruleset")
    granter = _authority_for(ledger, actor, "Delegate", rid=head)
    if granter is None:
        raise LedgerError(
            f"principal {actor!r} holds no Delegate authority")
    objs = ledger.visible_objects(head)
    j_oid, _ = _resolve_judgment(objs, args.judgment, confirmed_only=True)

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
    ruleset_id = _latest_of(ledger, "Ruleset")
    granter = _authority_for(ledger, actor, "Delegate", rid=head)
    if granter is None:
        raise LedgerError(
            f"principal {actor!r} holds no Delegate authority")
    objs = ledger.visible_objects(head)
    j_oid, _ = _resolve_judgment(objs, args.judgment, confirmed_only=True)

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
    already = any(rt == "AuthorityChange" and p.get("kind") == "Revoke"
                  and p.get("authority") == target_auth
                  for rt, p in objs.values())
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


def _confirmed_by_target(objs):
    """Group confirmed judgments by what they actually target.

    A judgment's SubjectRef anchors to a ChangeAnchor, which is per jj
    operation — after an amend, two judgments about the same change carry
    different anchor ids. Resolve anchor -> snapshot -> change so conflict
    detection groups by the stable change identity, falling back to the
    canonical target encoding when the anchor chain is missing.
    """
    groups = {}
    for oid, (rt, p) in objs.items():
        if rt != "Judgment" or p.get("confirmation") is None:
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


def _unconditional_guard(confirmation):
    """v0 guard matching: only declared-empty scopes match unconditionally.
    Scoped guards need scope-intersection semantics (not yet implemented),
    so guarded edges are conservatively not attacks."""
    guard = (confirmation or {}).get("guard") or {}
    return guard.get("state") == "Declared" \
        and not (guard.get("conditions") or [])


def _grounded_extension(objs, judgment_ids):
    """Dung grounded extension over confirmed Defeats attacks (spec VS-1).

    attackers(x) = {y : Defeats y->x, both endpoints in judgment_ids, guard
    matches}. A judgment is `in` iff every attacker is itself attacked by
    an `in` member (vacuously true when unattacked); computed as the least
    fixpoint from the empty set. Members of `in` are selected, judgments
    attacked by `in` are `out`, the rest are `undecided`.
    """
    ids = set(judgment_ids)
    attackers = {j: set() for j in ids}
    for oid, (rt, p) in objs.items():
        if rt != "Defeats":
            continue
        src, dst = p.get("from"), p.get("to")
        if src in ids and dst in ids \
                and _unconditional_guard(p.get("confirmation")):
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


def _conflict_selection(objs, dialectic_ids, extension, eligible=None,
                        prem_of=None, conf_prem=None):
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
        parts = set(p.get("participants") or [])
        if not (parts & set(dialectic_ids)):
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
        live = {j for j in parts
                if extension.get(j) in ("in", "undecided")}
        if not live:
            continue
        if kind == "GoalTradeoff":
            acked = any(
                rt2 == "AcknowledgesTension"
                and pp.get("from") in eligible
                and pp.get("to") == oid
                and extension.get(pp.get("from")) == "in"
                and _unconditional_guard(pp.get("confirmation"))
                for _, (rt2, pp) in objs.items())
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "acknowledged" if acked else "active",
                           "detection_premise_status": dprem}
            continue
        selected_sets = {}
        for _, (rt2, rp) in objs.items():
            if rt2 != "Resolves" or rp.get("to") != oid:
                continue
            src = rp.get("from")
            if extension.get(src) != "in" \
                    or not _unconditional_guard(rp.get("confirmation")):
                continue
            sel = set(rp.get("selected") or [])
            if sel and sel <= parts \
                    and all(extension.get(j) == "in" for j in sel):
                selected_sets.setdefault(frozenset(sel), []).append(src)
        distinct = set(selected_sets)
        if len(distinct) == 1:
            sel = next(iter(distinct))
            candidates[oid] = (sel, sorted(selected_sets[sel]))
        elif len(distinct) > 1:
            states[oid] = {"kind": kind, "participants": parts,
                           "state": "active",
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
    candidates = []
    for _tkey, members in _confirmed_by_target(objs).items():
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
    ruleset_id = _latest_of(ledger, "Ruleset")

    objs = ledger.visible_objects(head)
    participants = []
    for prefix in args.participants.split(","):
        prefix = prefix.strip()
        if not prefix:
            continue
        oid, p = _resolve_judgment(objs, prefix)
        if p.get("confirmation") is None:
            raise LedgerError(f"judgment {oid[:12]} is not confirmed")
        participants.append(oid)
    participants = sorted(set(participants))
    if len(participants) < 2:
        raise LedgerError("a Conflict needs at least 2 participants")

    existing = {(frozenset(p.get("participants") or []), p.get("kind"))
                for rt, p in objs.values() if rt == "Conflict"}
    ckey = (frozenset(participants), args.kind)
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
        overlap=records.scope_declared_empty(), detected_at=cut,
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


def _resolve_confirmed(objs, prefix, what="judgment"):
    oid, p = _resolve_judgment(objs, prefix)
    if p.get("confirmation") is None:
        raise LedgerError(f"{what} {oid[:12]} is not confirmed")
    return oid


def _find_edge(objs, record_type, frm, to, selected=None):
    """Idempotent-resend lookup: an existing edge of `record_type` with the
    same endpoints (and same canonical selected set for Resolves) and the
    same unconditional guard. evaluation_cut is publication metadata and
    deliberately NOT part of the key."""
    want_sel = None if selected is None else set(selected)
    for oid, (rt, p) in objs.items():
        if rt != record_type or p.get("from") != frm or p.get("to") != to:
            continue
        if want_sel is not None \
                and set(p.get("selected") or []) != want_sel:
            continue
        if (p.get("confirmation") or {}).get("guard") \
                != records.scope_declared_empty():
            continue
        return oid, p
    return None, None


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
    ruleset_id = _latest_of(ledger, "Ruleset")
    objs = ledger.visible_objects(head)
    src = _resolve_confirmed(objs, args.src)
    dst = _resolve_confirmed(objs, args.dst)
    if src == dst:
        raise LedgerError("a judgment cannot defeat itself")
    existing = {(p.get("from"), p.get("to"))
                for rt, p in objs.values() if rt == "Defeats"}
    if (src, dst) in existing:
        print(json.dumps({"revision": head, "defeats": "existing",
                          "from": src, "to": dst}, indent=2))
        return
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


def cmd_resolves(args):
    """Record a Resolves edge: a confirmed judgment resolving a Conflict
    by selecting a non-empty subset of its participants (spec CF-1).
    GoalTradeoff conflicts take AcknowledgesTension instead."""
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    ruleset_id = _latest_of(ledger, "Ruleset")
    objs = ledger.visible_objects(head)
    jid, jp = _resolve_judgment(objs, args.judgment)
    if jp.get("confirmation") is None:
        raise LedgerError(f"judgment {jid[:12]} is not confirmed")
    cid, cp = _resolve_typed(objs, args.conflict, "Conflict")
    if cp.get("kind") == "GoalTradeoff":
        raise LedgerError("GoalTradeoff requires AcknowledgesTension, "
                          "not Resolves")
    # the resolving judgment must target THIS conflict — a judgment about
    # another conflict (or about a change) cannot resolve this one
    jt = jp.get("target") or {}
    if jt.get("kind") != "conflict" or jt.get("conflict") != cid:
        raise LedgerError(
            f"judgment {jid[:12]} does not target conflict {cid[:12]}")
    participants = set(cp.get("participants") or [])
    if jid in participants:
        raise LedgerError("the resolving judgment must not be a "
                          "participant of its own conflict")
    resolved = set()
    for prefix in args.selected.split(","):
        prefix = prefix.strip()
        if not prefix:
            continue
        oid, _ = _resolve_judgment(objs, prefix)
        if oid not in participants:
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
                                selected=resolved)
    if edge_oid is not None:
        print(json.dumps(_edge_replay(
            ledger, objs, edge_oid, edge, resolves=edge_oid,
            judgment=jid, conflict=cid, selected=resolved), indent=2))
        return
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
        objs2 = ledger.visible_objects(ledger.head())
        edge_oid, edge = _find_edge(objs2, "Resolves", jid, cid,
                                    selected=resolved)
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
    ruleset_id = _latest_of(ledger, "Ruleset")
    objs = ledger.visible_objects(head)
    jid, jp = _resolve_judgment(objs, args.judgment)
    if jp.get("confirmation") is None:
        raise LedgerError(f"judgment {jid[:12]} is not confirmed")
    cid, cp = _resolve_typed(objs, args.conflict, "Conflict")
    if cp.get("kind") != "GoalTradeoff":
        raise LedgerError("AcknowledgesTension applies to GoalTradeoff "
                          "conflicts only")
    jt = jp.get("target") or {}
    if jt.get("kind") != "conflict" or jt.get("conflict") != cid:
        raise LedgerError(
            f"judgment {jid[:12]} does not target conflict {cid[:12]}")
    participants = set(cp.get("participants") or [])
    if jid in participants:
        raise LedgerError("the acknowledging judgment must not be a "
                          "participant of its own conflict")
    edge_auth = _authority_for(ledger, actor, "ConfirmEdge", rid=head)
    if edge_auth is None:
        raise LedgerError(
            f"principal {actor!r} holds no ConfirmEdge authority")
    edge_oid, edge = _find_edge(objs, "AcknowledgesTension", jid, cid)
    if edge_oid is not None:
        print(json.dumps(_edge_replay(
            ledger, objs, edge_oid, edge, acknowledges=edge_oid,
            judgment=jid, conflict=cid), indent=2))
        return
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
        objs2 = ledger.visible_objects(ledger.head())
        edge_oid, edge = _find_edge(objs2, "AcknowledgesTension", jid, cid)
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


def _replay_closure_available(ledger, replay_spec):
    """Replayable requires the declared closure + criterion artifacts to be
    retrievable — declaring --replayable alone is not sufficient (EV-2)."""
    if not isinstance(replay_spec, dict):
        return False
    refs = list(replay_spec.get("closure") or [])
    if replay_spec.get("criterion"):
        refs.append(replay_spec["criterion"])
    if not refs:
        return False
    return all(ledger.get_artifact(r) is not None for r in refs)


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


def _attested(ledger, objs, ep, artifact, events):
    """Attested requires ALL of (EV-1/EV-2, spec 1.2):
    - attestation.artifact == the capsule's content hash
    - the attestor is trusted for the claimed guarantee kind AT THE QUERY
      CUT (later Ruleset revisions/revocations are reflected)
    - an AttestationVerification record names THIS attestation id, was
      checked under a visible Ruleset, and succeeded — the verification
      binds the attestation itself, not a proxy subject
    """
    ruleset_id = _latest_of(ledger, "Ruleset")
    if ruleset_id not in objs:
        return False
    rules = {}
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
        allowed = rules.get(ap.get("attestor"))
        if allowed is None or ap.get("guarantee") not in allowed:
            continue
        # a VerificationRecorded event must link a successful
        # AttestationVerification for THIS attestation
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
                return True
    return False


def _evidence_rules(ledger, objs, eid):
    """EV-2 decision table: ordered (state, condition) rules; the first
    satisfied rule wins — Unavailable > Attested > Replayable >
    RecordedOnly. Returning the whole table (not just the winner) lets
    tests enumerate every gate combination."""
    ep = objs[eid][1] if eid in objs else {}
    artifact = ep.get("artifact")
    events = _evidence_events(objs, eid)
    lost = {p.get("unavailable_resource")
            for _, p in events if p.get("kind") == "ResourceUnavailable"}

    # the acquisition record itself must be retrievable
    unavailable = eid not in objs or not artifact \
        or ledger.get_artifact(artifact) is None \
        or bool(lost & _ACQUISITION_RESOURCES)

    attested = _attested(ledger, objs, ep, artifact, events)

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
    target_commit = _evidence_target_commit(objs, ep)
    verified = False
    for _, vev in events:
        if vev.get("kind") != "VerificationRecorded":
            continue
        vid = vev.get("verification")
        if vid not in objs or objs[vid][0] != "VerificationRecord":
            continue
        vrp = objs[vid][1]
        if (
            bool(spec.get("criterion"))
            and vrp.get("criterion") == spec.get("criterion")
            and bool(spec.get("environment"))
            and vrp.get("environment") == spec.get("environment")
            and bool(spec.get("runner"))
            and vrp.get("runner") == spec.get("runner")
            and target_commit is not None
            and vrp.get("commit") == target_commit
        ):
            verified = True
            break
    replay_blocked = bool(lost & _REPLAY_RESOURCES) or bool(lost & {None})
    replayable = bool(ep.get("replay_spec")) and not replay_blocked \
        and verified and _replay_closure_available(ledger, spec)

    return [
        ("Unavailable", unavailable),
        ("Attested", attested),
        ("Replayable", replayable),
        ("RecordedOnly", True),
    ]


def _evidence_standing(ledger, objs, eid):
    """Derive EvidenceStanding.state per EV-2: first satisfied rule."""
    for state, ok in _evidence_rules(ledger, objs, eid):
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


def cmd_evidence_event(args):
    """Append an EvidenceEvent (e.g. ResourceUnavailable) to a capsule."""
    ledger = Ledger.find()
    actor = _actor(args)
    head = ledger.head()
    _require_token(ledger, args)
    objs = ledger.visible_objects(head)
    eid, _ = _find_evidence(objs, args.evidence)
    event = records.mk(
        "EvidenceEvent", evidence=eid, kind=args.kind, recorder=actor,
        observed_at=canon.now_ms(), attestation=args.attestation,
        unavailable_resource=args.resource,
        verification=args.verification, reason=args.reason)
    try:
        rid, _ = ledger.publish([("event", "EvidenceEvent", event)],
                                expected_parent=head)
    except StaleParent:
        raise LedgerError("ledger head moved; re-run `gj evidence-event`")
    print(json.dumps({"revision": rid, "event_evidence": eid,
                      "kind": args.kind}, indent=2))


def _rewrite_txs(ledger, objs, change_id, operation, aid, commit_id, root):
    """RewriteRecord txs linking prior anchors of this change to the new one.

    Kind is inferred from whether the parent commit set changed
    (Amend vs Rebase). Returns list of (label, rtype, payload).
    """
    tx = []
    old_anchors = [(oid, p) for oid, (rt, p) in objs.items()
                   if rt == "ChangeAnchor" and p.get("change") == change_id
                   and p.get("operation") != operation]
    for old_oid, old_p in old_anchors:
        old_commit = None
        old_snap = old_p.get("snapshot")
        if old_snap in objs:
            old_commit = objs[old_snap][1].get("commit")
        kind = "Amend"
        if old_commit:
            try:
                if set(jjinfo.parent_commits(old_commit, cwd=root)) != \
                        set(jjinfo.parent_commits(commit_id, cwd=root)):
                    kind = "Rebase"
            except jjinfo.JjError:
                pass
        mapping = records.mk("RewriteMapping", source=old_oid,
                             destination=aid)
        rewrite = records.mk(
            "RewriteRecord", kind=kind, before=old_p["operation"],
            after=operation, sources=[old_oid], destinations=[aid],
            mappings=[mapping],
            provenance=canon.artifact_hash(
                f"{old_p['operation']}\x00{operation}".encode()))
        tx.append((f"rewrite:{old_oid[:12]}", "RewriteRecord", rewrite))
    return tx


def _sync_jj(ledger, root, actor, rev="@"):
    """Ensure the ledger has a ChangeAnchor for rev's current jj operation.

    Idempotent: if an anchor already exists for (change, operation), nothing
    is published. Otherwise publishes RealizationSnapshot + ChangeAnchor and,
    when prior anchors exist under older operations, RewriteRecord lineage.
    Returns an info dict; "published" indicates whether a revision was added.
    """
    operation = jjinfo.current_operation(root)
    change_id, commit_id = jjinfo.rev_template(rev, cwd=root)
    head = ledger.head()
    objs = ledger.visible_objects(head)
    for oid, (rt, p) in objs.items():
        if rt == "ChangeAnchor" and p.get("change") == change_id \
                and p.get("operation") == operation:
            return {"published": False, "anchor": oid, "change": change_id,
                    "commit": commit_id, "operation": operation,
                    "snapshot": p.get("snapshot")}

    tree = jjinfo.tree_hash(commit_id, cwd=root)
    snap = records.mk("RealizationSnapshot", change=change_id,
                      operation=operation, commit=commit_id, tree=tree,
                      captured_by=actor, captured_at=canon.now_ms())
    sid = records.oid("RealizationSnapshot", snap)
    anchor = records.mk("ChangeAnchor", change=change_id,
                        operation=operation, snapshot=sid)
    aid = records.oid("ChangeAnchor", anchor)
    tx = [("snapshot", "RealizationSnapshot", snap),
          ("anchor", "ChangeAnchor", anchor)]
    tx += _rewrite_txs(ledger, objs, change_id, operation, aid,
                       commit_id, root)
    rid, labels = ledger.publish(tx)
    return {"published": True, "revision": rid, "anchor": aid,
            "snapshot": sid, "change": change_id, "commit": commit_id,
            "operation": operation,
            "rewrites": [l for l in labels if l.startswith("rewrite:")]}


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


def _eval_premise(entry, root):
    """Re-observe a premise; return (status, detail).

    status is Fresh | Drifted | Unknown. Only a CONFIRMED difference is
    Drifted: an obtainable file whose content/signature mismatches, or a
    parseable Python file where a previously-present function is gone.
    Anything unobservable — missing file, permission error, parse
    failure, unresolvable key/provider — is Unknown, with `detail`
    carrying the reason ("missing", "unreadable: ...", "parse-failed",
    ...) instead of an observed value."""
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
    path = os.path.join(root, key)
    try:
        with open(path, "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return "Unknown", "missing"
    except OSError as e:
        return "Unknown", f"unreadable: {e.strerror or e}"
    return ("Fresh" if actual == expected else "Drifted"), actual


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


def _manifest_status(objs, manifest_id, root):
    """Aggregate premise status for a PremiseManifestId.

    Reference problems short-circuit to Unknown: the id is absent, the
    object is not a PremiseManifest, or its status is not Declared.
    Otherwise every entry is evaluated: any confirmed Drifted wins over
    any Unknown regardless of order; a Declared manifest with no drift
    and no unknowns is Fresh (empty included)."""
    if manifest_id not in objs:
        return "Unknown"
    rt, man = objs[manifest_id]
    if rt != "PremiseManifest" or man.get("status") != "Declared":
        return "Unknown"
    saw_unknown = False
    for e in man.get("entries", []):
        status, _ = _eval_premise(e, root)
        if status == "Drifted":
            return "Drifted"
        if status == "Unknown":
            saw_unknown = True
    return "Unknown" if saw_unknown else "Fresh"


def cmd_why(args):
    ledger = Ledger.find()
    root = _jj_root()
    actor = _actor(args) if hasattr(args, "actor") else "local"
    _sync_jj(ledger, root, actor)  # auto-observe working copy
    target = args.change
    query_revision = ledger.head()
    objs = ledger.visible_objects(query_revision)

    # find all ChangeAnchors whose change id matches (full or prefix);
    # a change may have several anchors across jj operations (amend etc.)
    anchor_ids = {}
    for oid, (rtype, payload) in objs.items():
        if rtype == "ChangeAnchor" and str(payload.get("change", "")).startswith(target):
            anchor_ids[oid] = payload["change"]
    if not anchor_ids:
        raise LedgerError(f"no ChangeAnchor found for change {target!r}")
    anchor_id = next(iter(anchor_ids))
    anchor_change = anchor_ids[anchor_id]

    # find RealizationLinks -> Judgments across all matching anchors
    judgments = []
    anchor_of_judgment = {}
    for oid, (rtype, payload) in objs.items():
        if rtype != "RealizationLink" or payload.get("anchor") not in anchor_ids:
            continue
        jid = payload["judgment"]
        if jid not in objs:
            continue
        _, jpayload = objs[jid]
        judgments.append((jid, jpayload))
        anchor_of_judgment[jid] = payload["anchor"]

    # Dialectic input set ≠ display set: collect it BEFORE rendering so
    # premise evaluation also covers attackers / resolution judgments
    # arriving from other anchors. The set grows to a fixpoint: conflict
    # participants, judgments targeting those conflicts, and confirmed
    # Defeats endpoints connected to any of these.
    display_confirmed_ids = {jid for jid, p in judgments
                             if p.get("confirmation") is not None}
    all_confirmed = {oid for oid, (rt, p) in objs.items()
                     if rt == "Judgment"
                     and p.get("confirmation") is not None}
    dialectic = set(display_confirmed_ids)
    while True:
        grew = False
        touching = {oid for oid, (rt, p) in objs.items()
                    if rt == "Conflict"
                    and set(p.get("participants") or []) & dialectic}
        for cid in touching:
            for j in objs[cid][1].get("participants") or []:
                if j in all_confirmed and j not in dialectic:
                    dialectic.add(j)
                    grew = True
        for oid in all_confirmed - dialectic:
            t = objs[oid][1].get("target") or {}
            if t.get("kind") == "conflict" and t.get("conflict") in touching:
                dialectic.add(oid)
                grew = True
        for _, (rt, p) in objs.items():
            if rt != "Defeats":
                continue
            f, t = p.get("from"), p.get("to")
            if f in dialectic and t in all_confirmed \
                    and t not in dialectic:
                dialectic.add(t)
                grew = True
            if t in dialectic and f in all_confirmed \
                    and f not in dialectic:
                dialectic.add(f)
                grew = True
        if not grew:
            break

    # premise evaluation for every dialectic judgment, cached per manifest
    # so the same PremiseManifestId is observed only once per query
    manifest_cache = {}

    def _prem(mid):
        if mid not in manifest_cache:
            manifest_cache[mid] = _manifest_status(objs, mid, root)
        return manifest_cache[mid]

    prem_of = {oid: _prem(objs[oid][1].get("premises"))
               for oid in dialectic}
    # only Fresh judgments enter the attack graph; Drifted/Missing are
    # excluded with reason, Unknown stays out but may propagate
    # uncertainty into the summary
    eligible = {oid for oid, s in prem_of.items() if s == "Fresh"}
    uncertain = {oid for oid, s in prem_of.items() if s == "Unknown"}

    out_judgments = []
    payload_of = {jid: p for jid, p in judgments}
    for jid, j in judgments:
        disps = []
        for d in j.get("dispositions", []):
            pid = d.get("proposal")
            proposer = summary = None
            if pid in objs:
                _, pp = objs[pid]
                proposer = pp.get("proposer")
                raw = (pp.get("content") or {}).get("text") or ""
                summary = re.sub(r"^\[[^\]]+\]\s*", "", raw)
            disps.append({
                "label": _label_of(objs, pid),
                "proposal": pid,
                "proposer": proposer,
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
                    "state": _evidence_standing(ledger, objs, eid),
                })
        # realization info from the anchor that links this judgment
        aid = anchor_of_judgment.get(jid, anchor_id)
        _, ap = objs[aid]
        snap = objs.get(ap.get("snapshot"), ({}, {}))[1] if ap.get("snapshot") in objs else {}
        out_judgments.append({
            "judgment": jid,
            "level": j.get("level"),
            "conclusion": j.get("conclusion"),
            "confirmed": j.get("confirmation") is not None,
            "premise_status": _prem(j.get("premises")),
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
    extension = _grounded_extension(objs, eligible)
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
                and set(p.get("participants") or []) & dialectic:
            conf_prem[oid] = _prem(p.get("detection_premises"))

    excluded, conflict_states = _conflict_selection(
        objs, dialectic, extension, eligible=eligible, prem_of=prem_of,
        conf_prem=conf_prem)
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
        for _, (rt, p) in objs.items():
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
    print(json.dumps({
        "cut": {"ledger_revision": query_revision},
        "target": {"kind": "change", "change_id": anchor_change},
        "decision": {"state": state, "judgments": out_judgments},
        "conflicts": out_conflicts,
    }, ensure_ascii=False, indent=2))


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
    p.set_defaults(fn=cmd_decide)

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

    p = sub.add_parser("status")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("conflicts")
    p.set_defaults(fn=cmd_conflicts)

    p = sub.add_parser("conflict")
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

    p = sub.add_parser("why")
    p.add_argument("change")
    p.add_argument("--actor")
    p.set_defaults(fn=cmd_why)

    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except (LedgerError, jjinfo.JjError, ValueError) as e:
        print(f"gj: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
