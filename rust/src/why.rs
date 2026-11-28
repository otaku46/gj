//! `gj why` derivation — parity with cmd_why + dialectic helpers in
//! gj/cli.py. Read-only: no _sync_jj (the Python CLI auto-observes jj
//! before querying; callers compare at the same ledger head).

use crate::canon;
use crate::jjinfo;
use crate::ledger::{Ledger, LedgerError, TxItem, VisibleObjects};
use crate::records;
use crate::premise::{PremiseCache, PremiseStatus};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

fn err<T>(msg: impl Into<String>) -> Result<T, LedgerError> {
    Err(LedgerError(msg.into()))
}

fn s<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

pub(crate) fn s_vec(v: &Value, key: &str) -> Vec<String> {
    v.get(key)
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default()
}

// --- guards / grounded extension (VS-1) ---

pub(crate) fn py_falsy(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Bool(b) => !*b,
        Value::Number(n) => n.as_f64() == Some(0.0),
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
    }
}

/// SC-1 three-valued scope evaluation -> "Match" | "Outside" | "Unknown".
/// Declared + empty conditions = whole domain; state != Declared or any
/// condition whose attribute observation is missing/unreadable =
/// Unknown; any confirmed inequality = Outside; all equalities hold =
/// Match. `observations` are Observation payloads captured at the cut.
fn eval_scope(scope: Option<&Value>, observations: &[Value]) -> &'static str {
    let scope = match scope {
        Some(sc) if sc.get("state").and_then(Value::as_str) == Some("Declared") => sc,
        _ => return "Unknown",
    };
    let conds: &[Value] = match scope.get("conditions") {
        None | Some(Value::Null) => return "Match",
        Some(Value::Array(a)) if a.is_empty() => return "Match",
        Some(Value::Array(a)) => a,
        Some(_) => return "Unknown",
    };
    let mut obs_by_key: HashMap<&str, &Value> = HashMap::new();
    for o in observations {
        if let Some(k) = o.get("key").and_then(Value::as_str) {
            obs_by_key.entry(k).or_insert(o);
        }
    }
    for c in conds {
        let key = c.get("key").and_then(Value::as_str);
        let o = key.and_then(|k| obs_by_key.get(k).copied());
        let unreadable = match o {
            None => true,
            Some(o) => {
                o.get("unknown_reason")
                    .map(|v| !v.is_null())
                    .unwrap_or(false)
                    || !o
                        .as_object()
                        .map(|m| m.contains_key("value"))
                        .unwrap_or(false)
            }
        };
        if unreadable {
            return "Unknown";
        }
        let expected = c.get("equals").and_then(|e| e.get("text_value"));
        if o.unwrap().get("value") != expected {
            return "Outside";
        }
    }
    "Match"
}

/// Edge guard = EdgeConfirmation.guard Scope, three-valued (SC-1).
fn guard_eval(confirmation: Option<&Value>, observations: &[Value]) -> &'static str {
    eval_scope(confirmation.and_then(|c| c.get("guard")), observations)
}

/// Attack-eligible guard: scope evaluates Match at this cut.
fn unconditional_guard(confirmation: Option<&Value>, observations: &[Value]) -> bool {
    guard_eval(confirmation, observations) == "Match"
}

/// Dung grounded extension over confirmed Defeats attacks.
/// Returns oid -> "in" | "out" | "undecided" for `ids` only.
fn grounded_extension(
    objs: &VisibleObjects,
    ids: &HashSet<String>,
    observations: &[Value],
    valid_edges: Option<&HashSet<String>>,
) -> HashMap<String, &'static str> {
    let mut attackers: HashMap<String, HashSet<String>> =
        ids.iter().map(|j| (j.clone(), HashSet::new())).collect();
    for (eid, (rt, p)) in objs.iter_ordered() {
        if rt != "Defeats"
            || valid_edges.map(|ve| !ve.contains(eid)).unwrap_or(false)
        {
            continue;
        }
        let (src, dst) = (s(p, "from"), s(p, "to"));
        if let (Some(src), Some(dst)) = (src, dst) {
            if ids.contains(src) && ids.contains(dst)
                && unconditional_guard(p.get("confirmation"), observations)
            {
                attackers.get_mut(dst).unwrap().insert(src.to_string());
            }
        }
    }
    let mut inn: HashSet<String> = HashSet::new();
    loop {
        let mut added = HashSet::new();
        for x in ids.difference(&inn) {
            let ats = &attackers[x];
            if ats.iter().all(|y| {
                attackers[y].iter().any(|z| inn.contains(z))
            }) {
                added.insert(x.clone());
            }
        }
        if added.is_empty() {
            break;
        }
        inn.extend(added);
    }
    let attacked_by_in: HashSet<String> = ids
        .iter()
        .filter(|x| attackers[*x].iter().any(|y| inn.contains(y)))
        .cloned()
        .collect();
    ids.iter()
        .map(|j| {
            (
                j.clone(),
                if inn.contains(j) {
                    "in"
                } else if attacked_by_in.contains(j) {
                    "out"
                } else {
                    "undecided"
                },
            )
        })
        .collect()
}

// --- conflict selection (VS-2) ---

/// CF-1 conflict kinds (parity with cli.py `_CONFLICT_KINDS`).
const CONFLICT_KINDS: [&str; 5] = [
    "LogicalContradiction",
    "ResourceInterference",
    "ScopeCollision",
    "ArchitecturalIncompatibility",
    "GoalTradeoff",
];

/// Participant id set of a Conflict payload, or None when malformed —
/// `participants` must be an array of strings and `kind` one of the
/// CF-1 kinds (parity with cli.py `_conflict_parts`, N2-R17/R18). A
/// malformed Conflict is excluded from conflict evaluation entirely.
pub(crate) fn conflict_parts(p: &Value) -> Option<HashSet<String>> {
    let arr = p.get("participants")?.as_array()?;
    if !arr.iter().all(Value::is_string) {
        return None;
    }
    let kind = p.get("kind").and_then(Value::as_str)?;
    if !CONFLICT_KINDS.contains(&kind) {
        return None;
    }
    Some(
        arr.iter()
            .filter_map(|x| x.as_str().map(str::to_string))
            .collect(),
    )
}

#[derive(Default)]
struct ConflictState {
    kind: String,
    participants: HashSet<String>,
    state: String,
    resolved_by: Option<String>,
    /// (resolution judgment, selected set) for resolved conflicts
    resolution: Option<(String, Vec<String>)>,
    detection_premise_status: String,
}

#[allow(clippy::too_many_arguments)]
fn conflict_selection(
    objs: &VisibleObjects,
    dialectic_ids: &HashSet<String>,
    extension: &HashMap<String, &'static str>,
    eligible: &HashSet<String>,
    prem_of: &HashMap<String, PremiseStatus>,
    conf_prem: &HashMap<String, PremiseStatus>,
    observations: &[Value],
    valid_edges: Option<&HashSet<String>>,
) -> (HashSet<String>, HashMap<String, ConflictState>) {
    let pstatus = |j: &str| -> PremiseStatus {
        prem_of.get(j).copied().unwrap_or(PremiseStatus::Fresh)
    };
    // phase 1: per-conflict candidates and provisional states
    let mut candidates: HashMap<String, (HashSet<String>, Vec<String>)> =
        HashMap::new();
    let mut states: HashMap<String, ConflictState> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "Conflict" {
            continue;
        }
        let parts: HashSet<String> = match conflict_parts(p) {
            Some(parts)
                if !parts.is_empty()
                    && parts.intersection(dialectic_ids).next().is_some() =>
            {
                parts
            }
            _ => continue,
        };
        let kind = s(p, "kind").unwrap_or("").to_string();
        let dprem = conf_prem.get(oid).copied().unwrap_or(PremiseStatus::Fresh);
        let pstats: Vec<PremiseStatus> = parts.iter().map(|j| pstatus(j)).collect();
        let mut st = ConflictState {
            kind: kind.clone(),
            participants: parts.clone(),
            detection_premise_status: dprem.as_str().to_string(),
            ..Default::default()
        };
        if pstats.contains(&PremiseStatus::Drifted) || dprem == PremiseStatus::Drifted {
            st.state = "stale".into();
            states.insert(oid.clone(), st);
            continue;
        }
        if pstats.contains(&PremiseStatus::Unknown) || dprem == PremiseStatus::Unknown {
            st.state = "unknown".into();
            states.insert(oid.clone(), st);
            continue;
        }
        // SC-1: the conflict's overlap Scope gates resolution edges the
        // same way edge guards do — Outside disables them, Unknown
        // propagates uncertainty instead of silently resolving.
        let ov = eval_scope(
            objs.get(&oid).and_then(|(_, cp)| cp.get("overlap")),
            observations,
        );
        let live: HashSet<String> = parts
            .iter()
            .filter(|j| matches!(extension.get(*j), Some(&"in") | Some(&"undecided")))
            .cloned()
            .collect();
        if live.is_empty() {
            continue;
        }
        if kind == "GoalTradeoff" {
            let mut ack_ok = false;
            let mut ack_unknown = false;
            for (eid2, (rt2, pp)) in objs.iter_ordered() {
                if rt2 != "AcknowledgesTension"
                    || s(pp, "to") != Some(oid.as_str())
                    || valid_edges.map(|ve| !ve.contains(eid2)).unwrap_or(false)
                {
                    continue;
                }
                let src = s(pp, "from").unwrap_or("");
                if !(eligible.contains(src)
                    && extension.get(src) == Some(&"in")
                    && unconditional_guard(pp.get("confirmation"), observations))
                {
                    continue;
                }
                if ov == "Match" {
                    ack_ok = true;
                } else if ov == "Unknown" {
                    ack_unknown = true;
                }
            }
            if ack_unknown && !ack_ok {
                st.state = "unknown".into();
                states.insert(oid.clone(), st);
                continue;
            }
            st.state = if ack_ok { "acknowledged" } else { "active" }.into();
            states.insert(oid.clone(), st);
            continue;
        }
        // resolution candidates for this conflict — key = sorted selected
        // ids so set equality is canonical (BTreeSet ordering)
        let mut selected_sets: HashMap<Vec<String>, Vec<String>> = HashMap::new();
        let mut overlap_unknown_edge = false;
        for (eid2, (rt2, rp)) in objs.iter_ordered() {
            if rt2 != "Resolves"
                || s(rp, "to") != Some(oid.as_str())
                || valid_edges.map(|ve| !ve.contains(eid2)).unwrap_or(false)
            {
                continue;
            }
            let src = s(rp, "from").unwrap_or("");
            if extension.get(src) != Some(&"in")
                || !unconditional_guard(rp.get("confirmation"), observations)
            {
                continue;
            }
            let sel: HashSet<String> = s_vec(rp, "selected").into_iter().collect();
            if sel.is_empty()
                || !sel.is_subset(&parts)
                || !sel.iter().all(|j| extension.get(j) == Some(&"in"))
            {
                continue;
            }
            if ov == "Outside" {
                continue;
            }
            if ov == "Unknown" {
                overlap_unknown_edge = true;
                continue;
            }
            let mut sel_key: Vec<String> = sel.iter().cloned().collect();
            sel_key.sort();
            selected_sets.entry(sel_key).or_default().push(src.to_string());
        }
        if selected_sets.len() == 1 {
            let (sel_key, mut srcs) = selected_sets.into_iter().next().unwrap();
            srcs.sort();
            let sel: HashSet<String> = sel_key.into_iter().collect();
            candidates.insert(oid.clone(), (sel, srcs));
        } else if selected_sets.len() > 1 {
            st.state = "active".into();
            states.insert(oid.clone(), st);
        } else if overlap_unknown_edge {
            st.state = "unknown".into();
            states.insert(oid.clone(), st);
        } else if live.len() <= 1 {
            st.state = "inactive".into();
            states.insert(oid.clone(), st);
        } else {
            st.state = "active".into();
            states.insert(oid.clone(), st);
        }
    }

    // phase 2: resolutions conflict when one's selection intersects
    // another's exclusion set — mark both active, apply neither
    let cids: Vec<String> = candidates.keys().cloned().collect();
    let mut conflicted: HashSet<String> = HashSet::new();
    for i in 0..cids.len() {
        for j in (i + 1)..cids.len() {
            let (c1, c2) = (&cids[i], &cids[j]);
            let parts1: HashSet<String> =
                s_vec(&objs.get(c1).unwrap().1, "participants").into_iter().collect();
            let parts2: HashSet<String> =
                s_vec(&objs.get(c2).unwrap().1, "participants").into_iter().collect();
            let excl1: HashSet<String> =
                parts1.difference(&candidates[c1].0).cloned().collect();
            let excl2: HashSet<String> =
                parts2.difference(&candidates[c2].0).cloned().collect();
            if !candidates[c1].0.is_disjoint(&excl2)
                || !candidates[c2].0.is_disjoint(&excl1)
            {
                conflicted.insert(c1.clone());
                conflicted.insert(c2.clone());
            }
        }
    }

    let mut excluded: HashSet<String> = HashSet::new();
    for (cid, (sel, srcs)) in &candidates {
        let parts: HashSet<String> =
            s_vec(&objs.get(cid).unwrap().1, "participants").into_iter().collect();
        let src = srcs[0].clone();
        let mut st = ConflictState {
            kind: s(&objs.get(cid).unwrap().1, "kind").unwrap_or("").to_string(),
            participants: parts.clone(),
            detection_premise_status: conf_prem
                .get(cid)
                .copied()
                .unwrap_or(PremiseStatus::Fresh)
                .as_str()
                .to_string(),
            ..Default::default()
        };
        if conflicted.contains(cid) {
            st.state = "active".into();
        } else {
            for j in parts.difference(sel) {
                if eligible.contains(j) {
                    excluded.insert(j.clone());
                }
            }
            st.state = "resolved".into();
            st.resolved_by = Some(src.clone());
            let mut sel_sorted: Vec<String> = sel.iter().cloned().collect();
            sel_sorted.sort();
            st.resolution = Some((src, sel_sorted));
        }
        states.insert(cid.clone(), st);
    }
    (excluded, states)
}

// --- evidence standing (EV-2) ---

/// Fixed evaluation inputs (PM-1 / VS-4). Live re-observes artifacts and
/// resolves the latest Ruleset from live config; Cut replays the
/// ContextSnapshot captured at the cut — observations, evidence inputs,
/// and the cut's ruleset — and never touches the working tree.
pub enum EvalView<'a> {
    Live(&'a Ledger),
    Cut {
        observations: &'a [Value],
        evidence_inputs: &'a [Value],
        ruleset: &'a str,
        /// Commit the ContextSnapshot's observations were captured from
        /// (R9): they describe TARGET's version only when this equals
        /// the selected anchor's snapshot commit.
        observations_commit: Option<&'a str>,
    },
}

/// Artifact availability under the view: live = file exists under
/// .gj/artifacts; cut = listed in the evidence's captured
/// EvidenceObservation.available_artifacts.
fn artifact_available(
    view: &EvalView,
    objs: &VisibleObjects,
    eid: &str,
    hash: &str,
) -> bool {
    let _ = objs;
    match view {
        EvalView::Live(l) => l.artifact_available(hash),
        EvalView::Cut { evidence_inputs, .. } => evidence_inputs.iter().any(|o| {
            s(o, "evidence") == Some(eid)
                && o.get("available_artifacts")
                    .and_then(Value::as_array)
                    .map(|a| a.iter().any(|h| h.as_str() == Some(hash)))
                    .unwrap_or(false)
        }),
    }
}

/// Ruleset governing attestation trust at the view's cut. Live resolves
/// the most recently published Ruleset visible at head (first in
/// revision-walk order), matching cli._ruleset_of; Cut uses the cut's
/// own ruleset coordinate.
fn view_ruleset(view: &EvalView, objs: &VisibleObjects) -> Option<String> {
    let rid = match view {
        EvalView::Live(_) => objs
            .iter_ordered()
            .find(|(_, (rt, _))| rt == "Ruleset")
            .map(|(oid, _)| oid.clone())
            .or_else(|| {
                if let EvalView::Live(l) = view {
                    l.latest_of("Ruleset")
                } else {
                    None
                }
            }),
        EvalView::Cut { ruleset, .. } => Some((*ruleset).to_string()),
    };
    rid.filter(|rid| {
        matches!(objs.get(rid), Some((rt, _)) if rt == "Ruleset")
    })
}

const ACQUISITION_RESOURCES: &[&str] = &[
    "artifact", "acquisition_record", "acquisition", "evidence",
    "capsule", "artifact_store",
];
const REPLAY_RESOURCES: &[&str] = &[
    "runner", "environment", "criterion", "closure", "replay_spec", "replay",
];
const VERIFICATION_SUCCESS: &[&str] = &[
    "pass", "passed", "success", "succeeded", "ok", "verified", "true",
];

fn evidence_events<'a>(
    objs: &'a VisibleObjects,
    eid: &str,
) -> Vec<(&'a String, &'a Value)> {
    objs.iter_ordered()
        .filter(|(_, (rt, p))| rt == "EvidenceEvent" && s(p, "evidence") == Some(eid))
        .map(|(oid, (_, p))| (oid, p))
        .collect()
}

fn verification_success(vp: &Value) -> bool {
    let r = s(vp, "result").unwrap_or("").trim().to_lowercase();
    VERIFICATION_SUCCESS.contains(&r.as_str())
}

fn replay_closure_available(
    view: &EvalView,
    objs: &VisibleObjects,
    eid: &str,
    spec: &Value,
) -> bool {
    if !spec.is_object() {
        return false;
    }
    let mut refs: Vec<String> = s_vec(spec, "closure");
    if let Some(c) = s(spec, "criterion") {
        refs.push(c.to_string());
    }
    !refs.is_empty()
        && refs
            .iter()
            .all(|r| artifact_available(view, objs, eid, r))
}

fn evidence_target_commit<'a>(objs: &'a VisibleObjects, ep: &Value) -> Option<String> {
    let anchor = ep.get("target").and_then(|t| t.get("anchor")).and_then(Value::as_str)?;
    let snap_id = objs.get(anchor)?.1.get("snapshot").and_then(Value::as_str)?;
    objs.get(snap_id)?.1.get("commit").and_then(Value::as_str).map(str::to_string)
}

/// VO-2/EV-2 shared check: a candidate VerificationRecord satisfies the
/// capsule's replay binding — commit-materialized, criterion /
/// environment / runner identical to replay_spec, environment a pinned
/// profile, commit equal to the evidence target's realized commit.
/// Shared by capsule standing AND per-candidate obligation checks so the
/// two paths can never disagree (mirrors cli.py _replay_binding_ok).
fn replay_binding_ok(objs: &VisibleObjects, ep: &Value, vrp: &Value) -> bool {
    let spec = ep.get("replay_spec").cloned().unwrap_or(Value::Null);
    let target_commit = evidence_target_commit(objs, ep);
    s(vrp, "replay_binding") == Some("commit-materialized")
        && s(&spec, "criterion").is_some()
        && s(vrp, "criterion") == s(&spec, "criterion")
        && env_profile_ok(s(&spec, "environment"))
        && s(vrp, "environment") == s(&spec, "environment")
        // contract version gate (mirrors cli.py _replay_binding_ok):
        // only specs issued under the CURRENT supported contract+runner
        // prove reproducibility — legacy local-shell / contract-less
        // specs stay RecordedOnly under this derivation.
        && s(&spec, "contract") == Some(crate::records::REPLAY_CONTRACT)
        && s(&spec, "runner") == Some(crate::records::REPLAY_RUNNER)
        && s(vrp, "runner") == s(&spec, "runner")
        && target_commit.is_some()
        && s(vrp, "commit") == target_commit.as_deref()
}

fn lost_resources(events: &[(&String, &Value)]) -> HashSet<Option<String>> {
    events
        .iter()
        .filter(|(_, p)| s(p, "kind") == Some("ResourceUnavailable"))
        .map(|(_, p)| s(p, "unavailable_resource").map(str::to_string))
        .collect()
}

/// EV-2 Unavailable gate (mirrors cli.py _evidence_unavailable).
fn evidence_unavailable(
    view: &EvalView,
    objs: &VisibleObjects,
    eid: &str,
    _ep: &Value,
    artifact: Option<&str>,
    lost: &HashSet<Option<String>>,
) -> bool {
    !objs.map.contains_key(eid)
        || artifact.is_none()
        || !artifact
            .map(|a| artifact_available(view, objs, eid, a))
            .unwrap_or(false)
        || lost.iter().any(|r| {
            r.as_deref()
                .map(|x| ACQUISITION_RESOURCES.contains(&x))
                .unwrap_or(false)
        })
}

/// Replay-path INPUTS for one capsule (mirrors cli.py
/// _replay_inputs_ok): spec present, no replay-class resource lost,
/// closure retrievable. Pair with replay_binding_ok per candidate.
fn replay_inputs_ok(
    view: &EvalView,
    objs: &VisibleObjects,
    eid: &str,
    ep: &Value,
    lost: &HashSet<Option<String>>,
) -> bool {
    let spec = match ep.get("replay_spec") {
        Some(sp) if sp.is_object() => sp,
        _ => return false,
    };
    if lost.iter().any(|r| {
        r.as_deref()
            .map(|x| REPLAY_RESOURCES.contains(&x))
            .unwrap_or(true)
    }) || lost.contains(&None)
    {
        return false;
    }
    replay_closure_available(view, objs, eid, spec)
}

fn attested(view: &EvalView, objs: &VisibleObjects, _ep: &Value, artifact: Option<&str>, events: &[(&String, &Value)], guarantee_filter: Option<&str>, verification_filter: Option<&str>) -> bool {
    let ruleset_id = match view_ruleset(view, objs) {
        Some(r) => r,
        None => return false,
    };
    let ruleset = match objs.get(&ruleset_id) {
        Some((rt, p)) if rt == "Ruleset" => p,
        _ => return false,
    };
    // principal -> allowed guarantee set; plus registered signing keys
    let mut rules: HashMap<String, HashSet<String>> = HashMap::new();
    let mut attestor_keys: HashMap<String, String> = HashMap::new();
    let mut verifier_keys: HashMap<String, String> = HashMap::new();
    for a in ruleset.get("trusted_attestors").and_then(Value::as_array).cloned().unwrap_or_default() {
        if !a.is_object() {
            continue;
        }
        let principal = s(&a, "principal").unwrap_or("").to_string();
        let val = s(&a, "allowed_guarantees").unwrap_or("");
        let set = if val == "Both" {
            ["Provenance".to_string(), "VerificationResult".to_string()].into_iter().collect()
        } else if !val.is_empty() {
            [val.to_string()].into_iter().collect()
        } else {
            HashSet::new()
        };
        if !set.is_empty() {
            rules.insert(principal.clone(), set);
        }
        if let Some(k) = s(&a, "public_key") {
            attestor_keys.insert(principal, k.to_string());
        }
    }
    for v in ruleset.get("trusted_verifiers").and_then(Value::as_array).cloned().unwrap_or_default() {
        if let (Some(p), Some(k)) = (s(&v, "principal"), s(&v, "public_key")) {
            verifier_keys.insert(p.to_string(), k.to_string());
        }
    }
    for (_, ev) in events {
        if s(ev, "kind") != Some("AttestationAdded") {
            continue;
        }
        let aid = match s(ev, "attestation") {
            Some(a) => a,
            None => continue,
        };
        let ap = match objs.get(aid) {
            Some((_, p)) => p,
            None => continue,
        };
        if s(ap, "artifact") != artifact {
            continue;
        }
        if let Some(g) = guarantee_filter {
            if s(ap, "guarantee") != Some(g) {
                continue;
            }
        }
        if let Some(v) = verification_filter {
            if s(ap, "verification") != Some(v) {
                continue;
            }
        }
        // EV-1/VO-2: a VerificationResult guarantee must name a visible,
        // typed VerificationRecord actually linked to THIS capsule — an
        // unbound result claim can never display as Attested. The bound
        // record must also prove it verified THIS code version: its
        // commit must equal the capsule target's realized commit, and
        // when the capsule declares a replay_spec the record's
        // criterion/runner/environment must match it.
        if s(ap, "guarantee") == Some("VerificationResult") {
            let bvid = match s(ap, "verification") {
                Some(v) => v,
                None => continue,
            };
            let bvr = match objs.get(bvid) {
                Some((rt, p)) if rt == "VerificationRecord" => p,
                _ => continue,
            };
            let linked = events.iter().any(|(_, ve)| {
                s(ve, "kind") == Some("VerificationRecorded")
                    && s(ve, "verification") == Some(bvid)
            });
            if !linked {
                continue;
            }
            let ecommit = match evidence_target_commit(objs, _ep) {
                Some(c) => c,
                None => continue,
            };
            if s(bvr, "commit") != Some(ecommit.as_str()) {
                continue;
            }
            let spec = _ep.get("replay_spec").cloned().unwrap_or(Value::Null);
            let spec_match = ["criterion", "runner", "environment"]
                .iter()
                .all(|f| match s(&spec, f) {
                    Some(want) if *f != "environment" || env_profile_ok(Some(want)) => {
                        s(bvr, f) == Some(want)
                    }
                    Some(_) => false,
                    None => true,
                });
            if !spec_match {
                continue;
            }
        }
        let attestor = s(ap, "attestor").unwrap_or("");
        let guarantee = s(ap, "guarantee").unwrap_or("");
        match rules.get(attestor) {
            Some(allowed) if allowed.contains(guarantee) => {}
            _ => continue,
        }
        // EV-1 trust path: the attestation must carry a signature that
        // verifies under the public key the QUERY ruleset registers for
        // this attestor. Unsigned/forged statements stay claims only.
        let sig_ok = match (s(ap, "signature"), attestor_keys.get(attestor)) {
            (Some(sig), Some(key)) => crate::signing::verify(
                key,
                attestor,
                crate::signing::NS_ATTESTATION,
                &crate::signing::attestation_statement(ap),
                sig,
            ),
            _ => false,
        };
        if !sig_ok {
            continue;
        }
        for (_, vev) in events {
            if s(vev, "kind") != Some("VerificationRecorded") {
                continue;
            }
            let vid = match s(vev, "verification") {
                Some(v) => v,
                None => continue,
            };
            let vp = match objs.get(vid) {
                Some((rt, p)) if rt == "AttestationVerification" => p,
                _ => continue,
            };
            // the verification must cite a visible Ruleset and be
            // signed by a verifier authenticated under the QUERY
            // ruleset's trusted_verifiers keys
            let rs_ok = s(vp, "ruleset")
                .and_then(|r| objs.get(r))
                .map(|(rt, _)| rt == "Ruleset")
                .unwrap_or(false);
            let vsig_ok = match (
                s(vp, "signature"),
                s(vp, "verifier").and_then(|v| verifier_keys.get(v)),
            ) {
                (Some(vsig), Some(vkey)) => {
                    let verifier = s(vp, "verifier").unwrap_or("");
                    crate::signing::verify(
                        vkey,
                        verifier,
                        crate::signing::NS_VERIFICATION,
                        &crate::signing::verification_statement(vp),
                        vsig,
                    )
                }
                _ => false,
            };
            if rs_ok
                && vsig_ok
                && s(vp, "attestation") == Some(aid)
                && verification_success(vp)
            {
                return true;
            }
        }
    }
    false
}

fn evidence_standing(view: &EvalView, objs: &VisibleObjects, eid: &str) -> &'static str {
    let ep = objs.get(eid).map(|(_, p)| p.clone()).unwrap_or(Value::Null);
    let artifact = s(&ep, "artifact").map(str::to_string);
    let events = evidence_events(objs, eid);
    let event_refs: Vec<(&String, &Value)> = events.iter().map(|(o, p)| (*o, *p)).collect();
    let lost: HashSet<Option<String>> = event_refs
        .iter()
        .filter(|(_, p)| s(p, "kind") == Some("ResourceUnavailable"))
        .map(|(_, p)| s(p, "unavailable_resource").map(str::to_string))
        .collect();

    let unavailable = evidence_unavailable(
        view, objs, eid, &ep, artifact.as_deref(), &lost,
    );

    let is_attested = attested(view, objs, &ep, artifact.as_deref(), &event_refs, None, None);

    let spec = ep.get("replay_spec").cloned().unwrap_or(Value::Null);
    // VO-2: only records produced by a bound replay — the criterion
    // executed inside a materialization of the recorded commit — can
    // prove reproducibility (shared _replay_binding_ok semantics).
    let verified = event_refs.iter().any(|(_, vev)| {
        if s(vev, "kind") != Some("VerificationRecorded") {
            return false;
        }
        match s(vev, "verification") {
            Some(vid) => match objs.get(vid) {
                Some((rt, vrp)) if rt == "VerificationRecord" => {
                    replay_binding_ok(objs, &ep, vrp)
                }
                _ => false,
            },
            None => false,
        }
    });
    let replayable = spec.is_object()
        && replay_inputs_ok(view, objs, eid, &ep, &lost)
        && verified;

    if unavailable {
        "Unavailable"
    } else if is_attested {
        "Attested"
    } else if replayable {
        "Replayable"
    } else {
        "RecordedOnly"
    }
}

// --- verdict key (VS-3) ---

#[derive(PartialEq, Eq, Hash)]
pub struct VerdictKey {
    conclusion: Option<String>,
    claim_hash: String,
    disps: Vec<(String, String)>,
}

fn verdict_key(j: &Value) -> VerdictKey {
    // Python: `j.get("claim") or {}` — absent/null claim hashes as {}
    let claim = j.get("claim").filter(|c| !c.is_null()).cloned().unwrap_or(json!({}));
    let claim_hash = canon::claim_hash(&claim);
    let mut disps: Vec<(String, String)> = j
        .get("dispositions")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .map(|d| {
                    // Python: `d.get("proposal") or ""` — None -> ""
                    (
                        d.get("proposal").and_then(Value::as_str).unwrap_or("").to_string(),
                        d.get("outcome").and_then(Value::as_str).unwrap_or("").to_string(),
                    )
                })
                .collect()
        })
        .unwrap_or_default();
    disps.sort();
    VerdictKey {
        conclusion: s(j, "conclusion").map(str::to_string),
        claim_hash,
        disps,
    }
}

fn label_of(objs: &VisibleObjects, pid: Option<&str>) -> Value {
    let pid = match pid {
        Some(p) => p,
        None => return Value::Null,
    };
    let pp = match objs.get(pid) {
        Some((_, p)) => p,
        None => return Value::Null,
    };
    let text = pp
        .get("content")
        .and_then(|c| c.get("text"))
        .and_then(Value::as_str)
        .unwrap_or("");
    // ^\[([A-Za-z0-9_-]+)\]
    if let Some(rest) = text.strip_prefix('[') {
        if let Some(end) = rest.find(']') {
            let inner = &rest[..end];
            if !inner.is_empty()
                && inner
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
            {
                return Value::String(inner.to_string());
            }
        }
    }
    Value::String(pid.chars().take(12).collect())
}

fn strip_label_prefix(text: &str) -> String {
    // re.sub(r"^\[[^\]]+\]\s*", "", raw) — inner must be non-empty
    if let Some(rest) = text.strip_prefix('[') {
        if let Some(end) = rest.find(']') {
            if end > 0 {
                return rest[end + 1..].trim_start().to_string();
            }
        }
    }
    text.to_string()
}

/// Underlying jj change id for a SubjectRef payload (VO-1 target match).
pub(crate) fn subject_change(objs: &VisibleObjects, subj: &Value) -> Option<String> {
    match s(subj, "kind") {
        Some("change") => s(subj, "change_id")
            .or_else(|| s(subj, "change"))
            .map(str::to_string),
        Some("change_anchor") => {
            let a = s(subj, "anchor")?;
            match objs.get(a) {
                Some((rt, p)) if rt == "ChangeAnchor" => {
                    s(p, "change").map(str::to_string)
                }
                _ => None,
            }
        }
        _ => None,
    }
}

/// Logical AND of requirement+template Scope -> the obligation key's
/// fixed applicability scope (VO-1). Inventory bindings cannot be merged
/// in v0, so their presence makes the merge Unknown.
pub(crate) fn merge_scopes(a: Option<&Value>, b: Option<&Value>) -> Value {
    let decl = |v: Option<&Value>| -> bool {
        match v {
            Some(x) => {
                x.get("state").and_then(Value::as_str) == Some("Declared")
                    && x.get("inventory").map(|i| i.is_null()).unwrap_or(true)
            }
            None => false,
        }
    };
    if !(decl(a) && decl(b)) {
        return crate::records::scope_unknown();
    }
    let mut conds: Vec<Value> = Vec::new();
    for v in [a.unwrap(), b.unwrap()] {
        if let Some(Value::Array(c)) = v.get("conditions") {
            conds.extend(c.iter().cloned());
        }
    }
    crate::records::mk_map(
        "Scope",
        &[
            ("state", Value::String("Declared".into())),
            ("conditions", Value::Array(conds)),
        ],
    )
    .unwrap_or_else(|_| crate::records::scope_unknown())
}

const VERIFICATION_FAILURE: &[&str] = &[
    "fail", "failed", "failure", "error", "unsuccessful", "false",
];

fn norm_result(text: &str) -> String {
    text.trim()
        .to_lowercase()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_end_matches(['.', '!', '?'])
        .to_string()
}

/// VO-1: "ok" | "mismatch" | "unevaluable".
///
/// A machine-readable expected_outcome (Success|Failure) is compared
/// against the canonical result class. Legacy free-text
/// expected_result is honoured only on an exact whole-value match
/// against the recorded result or a recognized whole-value outcome
/// alias — substring matches like "must not pass" are rejected.
/// Anything else is unevaluable and surfaces as a diagnostic rather
/// than silently passing.
fn expected_result_status(tpl: &Value, vr: &Value) -> &'static str {
    let res = norm_result(s(vr, "result").unwrap_or(""));
    let outcome = s(tpl, "expected_outcome").unwrap_or("").trim().to_lowercase();
    if !outcome.is_empty() {
        if outcome != "success" && outcome != "failure" {
            return "unevaluable";
        }
        let want = outcome == "success";
        return if verification_success(vr) == want { "ok" } else { "mismatch" };
    }
    let exp = norm_result(s(tpl, "expected_result").unwrap_or(""));
    if exp.is_empty() {
        return "ok";
    }
    if !res.is_empty() && exp == res {
        return "ok";
    }
    if VERIFICATION_SUCCESS.contains(&exp.as_str())
        || VERIFICATION_FAILURE.contains(&exp.as_str())
    {
        let want = VERIFICATION_SUCCESS.contains(&exp.as_str());
        return if verification_success(vr) == want { "ok" } else { "mismatch" };
    }
    "unevaluable"
}

/// S2: only a pinned local environment profile id (`local:` + 64 lowercase
/// hex) can prove environment identity. Legacy values like "local" stay
/// RecordedOnly.
pub(crate) fn env_profile_ok(env: Option<&str>) -> bool {
    let e = match env {
        Some(e) => e,
        None => return false,
    };
    let hex = match e.strip_prefix("local:") {
        Some(h) => h,
        None => return false,
    };
    hex.len() == 64
        && hex
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Evidence that explicitly references the obligation key and meets the
/// template's verification conditions -> [(eid, verification_id)] plus
/// per-candidate miss diagnostics (VO-2). Each accepted path is checked
/// against the candidate record itself: Replayable requires capsule
/// standing AND the candidate VerificationRecord to satisfy the
/// capsule's replay binding; Attested requires a
/// VerificationResult-guarantee attestation bound to THIS record (EV-1).
fn obligation_satisfaction(
    view: &EvalView,
    objs: &VisibleObjects,
    okey_id: &str,
    tpl: &Value,
    target_commit: Option<&str>,
    observations: &[Value],
) -> (Vec<(String, String)>, Vec<String>) {
    let accepted = s(tpl, "accepted_evidence").unwrap_or("Both");
    let allowed: &[&str] = match accepted {
        "Replayable" => &["Replayable"],
        "Attested" => &["Attested"],
        _ => &["Replayable", "Attested"],
    };
    let mut sat: Vec<(String, String)> = Vec::new();
    let mut misses: Vec<String> = Vec::new();
    for (eid, (rt, ep)) in objs.iter_ordered() {
        if rt != "EvidenceCapsule" {
            continue;
        }
        let tag = &eid[..eid.len().min(12)];
        // VO-2/R3: the capsule's scope and premises are evaluated at this
        // cut — evidence captured under conditions that do not apply (or
        // cannot be proven to apply) can never satisfy the obligation.
        match eval_scope(ep.get("scope"), observations) {
            "Outside" => continue,
            "Unknown" => {
                misses.push(format!("{tag}:scope-unknown"));
                continue;
            }
            _ => {}
        }
        let prem = crate::premise::manifest_status_captured(
            objs,
            s(ep, "premises"),
            observations,
        );
        match prem {
            PremiseStatus::Drifted => {
                misses.push(format!("{tag}:premises-drifted"));
                continue;
            }
            PremiseStatus::Unknown => {
                misses.push(format!("{tag}:premises-unknown"));
                continue;
            }
            _ => {}
        }
        let events = evidence_events(objs, eid);
        let artifact = ep.get("artifact").and_then(Value::as_str);
        let spec_env = ep
            .get("replay_spec")
            .and_then(|sp| s(sp, "environment"));
        let mut standing: Option<&'static str> = None;
        for (_, vev) in &events {
            if s(vev, "kind") != Some("VerificationRecorded") {
                continue;
            }
            let vid = match s(vev, "verification") {
                Some(v) => v,
                None => continue,
            };
            let vr = match objs.get(vid) {
                Some((rt2, p)) if rt2 == "VerificationRecord" => p,
                _ => continue,
            };
            if s(vr, "obligation") != Some(okey_id) {
                continue;
            }
            if !verification_success(vr) {
                misses.push(format!(
                    "{tag}:result-{}",
                    s(vr, "result").unwrap_or("")
                ));
                continue;
            }
            match target_commit {
                Some(tc) if !tc.is_empty() => {
                    if s(vr, "commit") != Some(tc) {
                        misses.push(format!("{tag}:commit-mismatch"));
                        continue;
                    }
                }
                _ => {
                    misses.push(format!("{tag}:commit-unresolved"));
                    continue;
                }
            }
            if let Some(c) = s(tpl, "criterion") {
                if s(vr, "criterion") != Some(c) {
                    misses.push(format!("{tag}:criterion-mismatch"));
                    continue;
                }
            }
            if let Some(r) = s(tpl, "runner") {
                if s(vr, "runner") != Some(r) {
                    misses.push(format!("{tag}:runner-mismatch"));
                    continue;
                }
            }
            // S2: the capsule's declared environment must be a pinned
            // profile AND the record must name the template's expected
            // environment when the template pins one.
            if let Some(env) = spec_env {
                if !env_profile_ok(Some(env)) || s(vr, "environment") != Some(env) {
                    misses.push(format!("{tag}:environment-mismatch"));
                    continue;
                }
            }
            if let Some(tpl_env) = s(tpl, "environment") {
                if s(vr, "environment") != Some(tpl_env) {
                    misses.push(format!("{tag}:environment-mismatch"));
                    continue;
                }
            }
            let eres = expected_result_status(tpl, vr);
            if eres != "ok" {
                misses.push(format!("{tag}:expected-result-{eres}"));
                continue;
            }
            // T3: replay and attestation proofs are evaluated
            // INDEPENDENTLY per candidate — the display standing label
            // (which prefers Attested) must not gate the replay path.
            // The acquisition-availability gate applies to BOTH proofs.
            let lost = lost_resources(&events);
            let unavailable = evidence_unavailable(
                view, objs, eid, ep, artifact, &lost,
            );
            let avail = !unavailable;
            let replay_ok = allowed.contains(&"Replayable")
                && avail
                && replay_inputs_ok(view, objs, eid, ep, &lost)
                && replay_binding_ok(objs, ep, vr);
            let att_ok = allowed.contains(&"Attested")
                && avail
                && attested(
                    view,
                    objs,
                    ep,
                    artifact,
                    &events,
                    Some("VerificationResult"),
                    Some(vid),
                );
            if replay_ok || att_ok {
                sat.push((eid.clone(), vid.to_string()));
                continue;
            }
            if allowed.contains(&"Replayable")
                && avail
                && replay_inputs_ok(view, objs, eid, ep, &lost)
            {
                misses.push(format!("{tag}:replay-binding-mismatch"));
            } else if allowed.contains(&"Attested") && avail {
                misses.push(format!("{tag}:attestation-unverified"));
            } else {
                if standing.is_none() {
                    standing = Some(evidence_standing(view, objs, eid));
                }
                misses.push(format!(
                    "{tag}:standing-{}",
                    standing.unwrap().to_lowercase()
                ));
            }
        }
    }
    misses.sort();
    misses.dedup();
    (sat, misses)
}

/// VO-1/VO-2/VS-5: obligations from visible requirement chain tails;
/// verification.state is Pending when a determined obligation is
/// unsatisfied, Unknown when applicability/evaluation is undecided,
/// Verified when every applicable obligation is Satisfied, and
/// NoObligations when none apply.
fn verification_summary(
    view: &EvalView,
    objs: &VisibleObjects,
    observations: &[Value],
    anchor_change: &str,
    target_commit: Option<&str>,
) -> Value {
    let mut has_successor: HashSet<String> = HashSet::new();
    for (_, (rt, p)) in objs.iter_ordered() {
        if rt == "Requirement" {
            if let Some(prev) = s(p, "previous") {
                has_successor.insert(prev.to_string());
            }
        }
    }
    let mut tails: Vec<(String, Value)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == "Requirement" && !has_successor.contains(*oid))
        .map(|(o, (_, p))| (o.clone(), p.clone()))
        .collect();
    tails.sort_by(|a, b| a.0.cmp(&b.0));
    let mut obligations: Vec<Value> = Vec::new();
    let mut cited: HashMap<String, String> = HashMap::new();
    for (req_oid, rp) in tails {
        let tids = rp
            .get("templates")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        for tid in tids {
            let tid_str = match tid.as_str() {
                Some(t) => t.to_string(),
                None => continue,
            };
            let tp = match objs.get(&tid_str) {
                Some((rt, p)) if rt == "Template" => p.clone(),
                _ => continue,
            };
            if subject_change(objs, tp.get("target").unwrap_or(&Value::Null)).as_deref()
                != Some(anchor_change)
            {
                continue;
            }
            let merged = merge_scopes(rp.get("scope"), tp.get("scope"));
            let applicability = eval_scope(Some(&merged), observations);
            if applicability == "Outside" {
                continue;
            }
            let okey = crate::records::mk_map(
                "ObligationKey",
                &[
                    ("requirement_version", Value::String(req_oid.clone())),
                    (
                        "template_key",
                        tp.get("key").cloned().unwrap_or(Value::Null),
                    ),
                    (
                        "target",
                        tp.get("target").cloned().unwrap_or(Value::Null),
                    ),
                    ("scope", merged.clone()),
                ],
            )
            .unwrap_or(Value::Null);
            let okey_id = crate::records::oid("ObligationKey", &okey);
            let mut obl = json!({
                "key": okey_id,
                "template": tp.get("key").cloned().unwrap_or(Value::Null),
                "requirement": req_oid,
                "state": "Required",
                "evidence": [],
                "missing": [],
            });
            if applicability == "Unknown" {
                obl["state"] = json!("Unknown");
                obl["missing"] = json!(["applicability-unknown"]);
            } else {
                let (sat, misses) =
                    obligation_satisfaction(
                        view, objs, &okey_id, &tp, target_commit, observations,
                    );
                if !sat.is_empty() {
                    obl["state"] = json!("Satisfied");
                    let mut eids: Vec<String> =
                        sat.iter().map(|(e, _)| e.clone()).collect();
                    eids.sort();
                    eids.dedup();
                    obl["evidence"] = json!(eids);
                    for (e, v) in sat {
                        cited.insert(e, v);
                    }
                } else {
                    let mut m = misses;
                    if m.is_empty() {
                        m.push("no-satisfying-evidence".to_string());
                    }
                    obl["missing"] = json!(m);
                }
            }
            obligations.push(obl);
        }
    }
    obligations.sort_by(|a, b| {
        s(a, "key").unwrap_or("").cmp(s(b, "key").unwrap_or(""))
    });
    let has = |st: &str| {
        obligations
            .iter()
            .any(|o| s(o, "state") == Some(st))
    };
    let vstate = if obligations.is_empty() {
        "NoObligations"
    } else if has("Required") {
        "Pending"
    } else if has("Unknown") {
        "Unknown"
    } else {
        "Verified"
    };
    let mut eids: Vec<String> = cited.keys().cloned().collect();
    eids.sort();
    let evidence_states: Vec<Value> = eids
        .iter()
        .map(|eid| {
            json!({
                "evidence": eid,
                "state": evidence_standing(view, objs, eid),
                "guarantee": "VerificationResult",
                "reference_only": false,
                "verification_result": cited
                    .get(eid)
                    .map(|v| Value::String(v.clone()))
                    .unwrap_or(Value::Null),
            })
        })
        .collect();
    json!({
        "state": vstate,
        "obligations": obligations,
        "evidence_states": evidence_states,
    })
}

// --- cmd_why ---

/// The (change, commit, operation, anchor, snapshot) coordinates a
/// pre-query jj sync pinned (N1). derive validates the anchor and its
/// snapshot against the pinned object set and evaluates THAT version —
/// never an arbitrary ledger-order pick.
pub struct ObservedAnchor {
    pub change: String,
    pub commit: String,
    pub operation: String,
    pub anchor: String,
    pub snapshot: String,
}

// --- N2 realization trace (parity with cli.py _realization_trace) ---

pub(crate) fn anchor_commit(objs: &VisibleObjects, aid: &str) -> Option<String> {
    let (rt, ap) = objs.get(aid)?;
    if rt != "ChangeAnchor" {
        return None;
    }
    let sid = ap.get("snapshot").and_then(Value::as_str)?;
    let (srt, sp) = objs.get(sid)?;
    if srt != "RealizationSnapshot" {
        return None;
    }
    sp.get("commit").and_then(Value::as_str).map(str::to_string)
}

pub(crate) fn anchor_change(objs: &VisibleObjects, aid: &str) -> Option<String> {
    let (rt, ap) = objs.get(aid)?;
    if rt != "ChangeAnchor" {
        return None;
    }
    ap.get("change").and_then(Value::as_str).map(str::to_string)
}

/// Existing anchor oid realizing (change, operation, commit) —
/// published objects first, then same-transaction prepared payloads
/// (parity with cli.py _anchor_at_coord, N2-R30: one coordinate
/// yields one anchor).
pub(crate) fn anchor_at_coord(
    objs: &VisibleObjects,
    tx: &[TxItem],
    change_id: &str,
    operation: &str,
    commit_id: &str,
) -> Option<String> {
    for (oid, (t, p)) in objs.iter_ordered() {
        if t == "ChangeAnchor"
            && p.get("change").and_then(Value::as_str) == Some(change_id)
            && p.get("operation").and_then(Value::as_str) == Some(operation)
        {
            let ok = p.get("snapshot").and_then(Value::as_str).map_or(
                false,
                |snap| {
                    jjinfo::snapshot_ref_ok(objs, snap, change_id, operation)
                        && objs
                            .get(snap)
                            .and_then(|(_, sp)| {
                                sp.get("commit").and_then(Value::as_str)
                            })
                            == Some(commit_id)
                },
            );
            if ok {
                return Some(oid.clone());
            }
        }
    }
    let tx_snaps: HashMap<String, &Value> = tx
        .iter()
        .filter(|(_, t, _)| t == "RealizationSnapshot")
        .map(|(_, _, p)| (records::oid("RealizationSnapshot", p), p))
        .collect();
    for (_, t, p) in tx {
        if t == "ChangeAnchor"
            && p.get("change").and_then(Value::as_str) == Some(change_id)
            && p.get("operation").and_then(Value::as_str) == Some(operation)
        {
            let sid = p.get("snapshot").and_then(Value::as_str);
            if let Some(sp) = sid.and_then(|x| tx_snaps.get(x)) {
                if sp.get("change").and_then(Value::as_str) == Some(change_id)
                    && sp.get("operation").and_then(Value::as_str)
                        == Some(operation)
                    && sp.get("commit").and_then(Value::as_str)
                        == Some(commit_id)
                {
                    return Some(records::oid("ChangeAnchor", p));
                }
            }
        }
    }
    None
}

/// Verified split-birth RewriteRecord — parity with cli.py
/// _origin_record_ok (N2-R30). Shared by the trace query and the
/// publish-side already-recorded check.
pub(crate) fn origin_record_ok(objs: &VisibleObjects, rp: &Value) -> bool {
    if rp.get("kind").and_then(Value::as_str) != Some("Split") {
        return false;
    }
    let Some(oc) = rp.get("origin_change").and_then(Value::as_str) else {
        return false;
    };
    if oc.is_empty() {
        return false;
    }
    if !py_falsy(&rp.get("sources").cloned().unwrap_or(Value::Null))
        || !py_falsy(&rp.get("mappings").cloned().unwrap_or(Value::Null))
    {
        return false;
    }
    let (Some(before), Some(after)) = (
        rp.get("before").and_then(Value::as_str),
        rp.get("after").and_then(Value::as_str),
    ) else {
        return false;
    };
    if before.is_empty() || after.is_empty() || before == after {
        return false;
    }
    let Some(dsts) = rp.get("destinations").and_then(Value::as_array)
    else {
        return false;
    };
    if dsts.is_empty() {
        return false;
    }
    dsts.iter().all(|d| {
        let Some(d) = d.as_str() else {
            return false;
        };
        let Some((t, ap)) = objs.get(d) else {
            return false;
        };
        if t != "ChangeAnchor" || ap.get("operation").and_then(Value::as_str)
            != Some(after)
        {
            return false;
        }
        let Some(snap) = ap.get("snapshot").and_then(Value::as_str)
        else {
            return false;
        };
        jjinfo::snapshot_ref_ok(
            objs,
            snap,
            ap.get("change").and_then(Value::as_str).unwrap_or(""),
            after,
        )
    })
}

/// A rewrite-mapping endpoint must be a visible ChangeAnchor whose
/// snapshot resolves to a RealizationSnapshot carrying the SAME
/// (change, operation) coordinates — ledger records only, no jj
/// corroboration (parity with cli.py _anchor_endpoint).
pub(crate) fn anchor_endpoint<'a>(
    objs: &'a VisibleObjects,
    aid: &str,
) -> Option<&'a Value> {
    let (rt, ap) = objs.get(aid)?;
    if rt != "ChangeAnchor" {
        return None;
    }
    let snap = ap.get("snapshot").and_then(Value::as_str)?;
    let (srt, sp) = objs.get(snap)?;
    if srt != "RealizationSnapshot" {
        return None;
    }
    if sp.get("change") != ap.get("change")
        || sp.get("operation") != ap.get("operation")
    {
        return None;
    }
    Some(ap)
}

const REWRITE_KINDS: [&str; 5] = ["Amend", "Rebase", "Split", "Squash", "Undo"];

/// Record-level endpoint ids of a RewriteRecord's sources/destinations
/// — used to scope invalid-record diagnostics (parity with cli.py
/// `_record_endpoints`).
fn record_endpoints(p: &Value) -> HashSet<String> {
    let mut out = HashSet::new();
    for k in ["sources", "destinations"] {
        for x in s_vec(p, k) {
            out.insert(x);
        }
    }
    out
}

/// An Authority scope covers an arbitrary link target only when it is
/// Declared with no conditions — parity with cli.py
/// `_scope_whole_domain`.
fn scope_whole_domain(scope: Option<&Value>) -> bool {
    match scope {
        Some(s) => {
            s.get("state").and_then(Value::as_str) == Some("Declared")
                && match s.get("conditions") {
                    // py `scope.get("conditions") or []`: any falsy
                    // value (null, false, 0, "", []) means no
                    // conditions; a truthy non-list cannot be shown
                    // to be empty
                    Some(v) if py_falsy(v) => true,
                    None => true,
                    Some(Value::Array(c)) => c.is_empty(),
                    Some(_) => false,
                }
        }
        None => false,
    }
}

/// destination anchor -> [(source anchor, kind, record oid)] built ONLY
/// from explicit RewriteMapping entries whose endpoints resolve to
/// visible ChangeAnchors. sources/destinations are independently
/// canonicalized sets — their array positions carry no pairing meaning,
/// so records without explicit mappings yield no edges. Mappings with
/// source_part/destination_part are skipped: part membership cannot be
/// confirmed here (parity with cli.py _rewrite_edges).
///
/// Every mapping is validated before it becomes an edge: endpoint ids
/// must be members of the record's own sources/destinations sets, both
/// endpoints must pass anchor_endpoint, the record's before/after
/// operation coordinates must name a source/destination anchor
/// operation, and kinds that cannot cross changes (everything except
/// Squash/Split) require same-change endpoints.
///
/// N2-R5: the record itself must be well-formed — a known kind and two
/// DISTINCT before/after operation ids. Malformed records are returned
/// in `invalid` as (oid, reason, endpoint ids); their mappings never
/// become edges (parity with cli.py _rewrite_edges).
fn rewrite_edges(
    objs: &VisibleObjects,
) -> (
    HashMap<String, Vec<(String, String, String)>>,
    Vec<(String, String, HashSet<String>)>,
) {
    let mut edges: HashMap<String, Vec<(String, String, String)>> = HashMap::new();
    let mut invalid: Vec<(String, String, HashSet<String>)> = Vec::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "RewriteRecord" {
            continue;
        }
        let kind = p.get("kind").and_then(Value::as_str).unwrap_or("");
        let before = p.get("before").and_then(Value::as_str);
        let after = p.get("after").and_then(Value::as_str);
        if !REWRITE_KINDS.contains(&kind) {
            invalid.push((oid.clone(), "unknown-kind".to_string(),
                          record_endpoints(p)));
            continue;
        }
        match (before, after) {
            (Some(b), Some(a)) if b != a => {}
            _ => {
                invalid.push((oid.clone(), "bad-coordinates".to_string(),
                              record_endpoints(p)));
                continue;
            }
        }
        if p.get("origin_change").is_some_and(|v| !v.is_null()) {
            // N2-R31 (parity with cli.py _rewrite_edges): a record
            // claiming split origin is a birth record, never a
            // rewrite-edge source — invalid claims yield diagnostics
            // only and their mappings never become edges.
            if !origin_record_ok(objs, p) {
                invalid.push((
                    oid.clone(),
                    "origin-record-invalid".to_string(),
                    record_endpoints(p),
                ));
            }
            continue;
        }
        let srcs: HashSet<String> = s_vec(p, "sources")
            .into_iter()
            .filter(|x| !x.is_empty())
            .collect();
        let dsts: HashSet<String> = s_vec(p, "destinations")
            .into_iter()
            .filter(|x| !x.is_empty())
            .collect();
        let cross_ok = kind == "Squash" || kind == "Split";
        for m in p.get("mappings").and_then(Value::as_array).cloned().unwrap_or_default() {
            if m.get("source_part").map(|v| !py_falsy(v)).unwrap_or(false)
                || m.get("destination_part").map(|v| !py_falsy(v)).unwrap_or(false)
            {
                continue;
            }
            let (Some(s_), Some(d_)) = (
                m.get("source").and_then(Value::as_str),
                m.get("destination").and_then(Value::as_str),
            ) else {
                continue;
            };
            if !srcs.contains(s_) || !dsts.contains(d_) {
                continue;
            }
            let (Some(sa), Some(da)) =
                (anchor_endpoint(objs, s_), anchor_endpoint(objs, d_))
            else {
                continue;
            };
            // N2-R4: the mapping's OWN endpoints must sit exactly on
            // the record's before/after coordinates — set membership
            // alone would accept reversed or cross-paired coordinates
            if sa.get("operation") != p.get("before")
                || da.get("operation") != p.get("after")
            {
                continue;
            }
            if !cross_ok && sa.get("change") != da.get("change") {
                continue;
            }
            edges.entry(d_.to_string())
                .or_default()
                .push((s_.to_string(), kind.to_string(), oid.clone()));
        }
    }
    (edges, invalid)
}

/// Whether the Revoke AuthorityChange `change` naming authority `aid`,
/// published in revision index `i`, is a VERIFIED revocation — the
/// canonical shape `gj revoke` issues (SE-2, N2-R10): a confirmed
/// Level-2 ACCEPT judgment in the same transaction targeting `aid`,
/// confirmed by a Delegate AuthorityRef from a principal whose
/// authority `grant` held Delegate scope over `aid`'s delegation
/// subtree at that revision, and whose evaluation_cut equals the cut
/// sealed by the transaction's single ContextSnapshot.
/// `verified_rev` holds revocations verified in EARLIER revisions
/// only — revokes in one revision cannot see each other (parity with
/// cli.py `_revoke_verified`).
#[allow(clippy::too_many_arguments)]
fn revoke_verified(
    pre: &HashMap<String, (String, Value)>,
    change: &Value,
    aid: &str,
    i: usize,
    revs: &[(String, Vec<String>)],
    pub_idx: &HashMap<&str, usize>,
    verified_rev: &HashMap<String, usize>,
    genesis_auths: &HashSet<String>,
) -> bool {
    if i == 0 {
        return false;
    }
    match pub_idx.get(aid) {
        Some(&p) if p < i => {}
        _ => return false,
    }
    let ae = match pre.get(aid) {
        Some((rt, ap)) if rt == "Authority" => ap,
        _ => return false,
    };
    // `gj revoke` refuses the root grant (no parent_grant) — mirror it
    if py_falsy(&ae.get("parent_grant").cloned().unwrap_or(Value::Null)) {
        return false;
    }
    let jref = match change.get("judgment").and_then(Value::as_str) {
        Some(j) => j,
        None => return false,
    };
    if !revs[i].1.iter().any(|o| o.as_str() == jref) {
        return false;
    }
    let (jrt, jp) = match pre.get(jref) {
        Some(x) => x,
        None => return false,
    };
    if jrt != "Judgment" {
        return false;
    }
    let jconf = jp.get("confirmation").cloned().unwrap_or(Value::Null);
    let jtgt = jp.get("target").cloned().unwrap_or(Value::Null);
    let jcut = jp.get("evaluation_cut").cloned().unwrap_or(Value::Null);
    if jp.get("level").and_then(Value::as_str) != Some("Level2")
        || jp.get("conclusion").and_then(Value::as_str) != Some("Accept")
        || !jconf.is_object()
        || jconf.get("operation").and_then(Value::as_str) != Some("Delegate")
        || !jtgt.is_object()
        || jtgt.get("kind").and_then(Value::as_str) != Some("authority")
        || jtgt.get("authority").and_then(Value::as_str) != Some(aid)
    {
        return false;
    }
    // the transaction's ContextSnapshot seals the cut the judgment
    // must carry — exactly one, matched in full
    let ctxs: Vec<&String> = revs[i]
        .1
        .iter()
        .filter(|o| {
            matches!(pre.get(o.as_str()), Some((rt2, _)) if rt2 == "ContextSnapshot")
        })
        .collect();
    if ctxs.len() != 1 {
        return false;
    }
    let ctx_oid = ctxs[0].as_str();
    let (_, cp) = match pre.get(ctx_oid) {
        Some(x) => x,
        None => return false,
    };
    // the snapshot must have observed the publish revision's parent
    if cp.get("as_of_revision").and_then(Value::as_str)
        != Some(revs[i - 1].0.as_str())
    {
        return false;
    }
    let expected = serde_json::json!({
        "ledger_revision": revs[i - 1].0,
        "operation": cp.get("operation").cloned().unwrap_or(Value::Null),
        "context": ctx_oid,
        "ruleset": cp.get("ruleset").cloned().unwrap_or(Value::Null),
    });
    if jcut != expected {
        return false;
    }
    let g = match jconf.get("grant").and_then(Value::as_str) {
        Some(g) => g,
        None => return false,
    };
    let principal = match jconf.get("principal").and_then(Value::as_str) {
        Some(p) => p,
        None => return false,
    };
    if change.get("recorder").and_then(Value::as_str) != Some(principal) {
        return false;
    }
    match pub_idx.get(g) {
        Some(&gp) if gp < i => {}
        _ => return false,
    }
    let (grt, gp2) = match pre.get(g) {
        Some(x) => x,
        None => return false,
    };
    if grt != "Authority"
        || !s_vec(gp2, "operations").iter().any(|o| o == "Delegate")
        || gp2.get("principal").and_then(Value::as_str) != Some(principal)
        || !scope_whole_domain(gp2.get("scope"))
    {
        return false;
    }
    // the granter must head a VALID delegation chain at this revision —
    // legitimately issued and with no verified-revoked ancestor — the
    // same contract a retraction grant is held to (N2-R10)
    if !delegation_chain_valid(
        pre,
        g,
        revs,
        pub_idx,
        verified_rev,
        genesis_auths,
    ) {
        return false;
    }
    // the revoked authority must sit inside the granter's delegation
    // subtree at issuance — `gj revoke`'s contract
    let mut chain = aid.to_string();
    let mut seen: HashSet<String> = HashSet::new();
    let mut descendant = false;
    while pre.contains_key(chain.as_str()) && !seen.contains(&chain) {
        seen.insert(chain.clone());
        let node_pub = match pub_idx.get(chain.as_str()) {
            Some(&x) => x,
            None => break,
        };
        if node_pub >= i {
            break;
        }
        if chain == g {
            descendant = true;
            break;
        }
        let ce = match pre.get(chain.as_str()) {
            Some(x) => x,
            None => break,
        };
        if ce.0 != "Authority" {
            break;
        }
        match ce.1.get("parent_grant").and_then(Value::as_str) {
            Some(n) => chain = n.to_string(),
            None => break,
        }
    }
    descendant
}

/// A LinkRetraction only counts when its confirmation establishes
/// RetractLink authority AT PUBLICATION TIME, in the canonical Surv
/// IR form — `confirmation` IS the AuthorityRef {principal, grant,
/// operation} and `evaluation_cut` is a top-level CutRef (N2-R5).
/// `pre` is the object view at the parent revision of the revision
/// that first published the retraction; the retracted RealizationLink
/// must already exist in that view, and the grant chain must reach a
/// root grant whose scope covers the target — missing, mistyped,
/// cyclic, revoked, or non-whole-domain-scoped authorities invalidate
/// it. A grant revoked AFTER publication does not revive the link; a
/// grant first visible later cannot retroactively validate it.
///
/// N2-R7: each non-root Authority must ALSO have been a valid
/// delegation AT ITS OWN publish revision — its grant_cut must name
/// the parent of the revision that first published it, an
/// AuthorityChange{kind:Grant} for it must share that transaction,
/// and its parent grant must already have been published and not yet
/// revoked by then (parity with cli.py `_retraction_valid`).
fn retraction_valid(
    pre: &HashMap<String, (String, Value)>,
    p: &Value,
    parent_rid: &str,
    genesis_auths: &HashSet<String>,
    revs: &[(String, Vec<String>)],
) -> bool {
    let conf = match p.get("confirmation") {
        Some(c) if c.is_object() => c,
        _ => return false,
    };
    if conf.get("operation").and_then(Value::as_str) != Some("RetractLink") {
        return false;
    }
    let cut = p.get("evaluation_cut").cloned().unwrap_or(Value::Null);
    if cut.get("ledger_revision").and_then(Value::as_str) != Some(parent_rid) {
        return false;
    }
    let link = match p.get("link").and_then(Value::as_str) {
        Some(l) => l,
        None => return false,
    };
    match pre.get(link) {
        Some((rt, _)) if rt == "RealizationLink" => {}
        _ => return false,
    }
    authority_ref_valid(
        pre,
        conf,
        "RetractLink",
        revs,
        &pub_index(revs),
        &verified_revocations(pre, revs, genesis_auths),
        genesis_auths,
    )
}

/// Whether AuthorityRef `conf` establishes `operation` in the
/// publish-time view `pre` (SE-1/SE-2, N2-R6/R10; parity with cli.py
/// `_authority_ref_valid`): canonical {principal, grant, operation}
/// naming an Authority that holds the operation for that principal
/// under a whole-domain scope and heads a valid delegation chain.
/// Shared by retraction grants, revoke granters, and
/// confirmed-judgment validation (N2-R12).
pub(crate) fn authority_ref_valid(
    pre: &HashMap<String, (String, Value)>,
    conf: &Value,
    operation: &str,
    revs: &[(String, Vec<String>)],
    pub_idx: &HashMap<&str, usize>,
    verified_rev: &HashMap<String, usize>,
    genesis_auths: &HashSet<String>,
) -> bool {
    if !conf.is_object()
        || conf.get("operation").and_then(Value::as_str) != Some(operation)
    {
        return false;
    }
    let grant = match conf.get("grant").and_then(Value::as_str) {
        Some(g) => g,
        None => return false,
    };
    let (grt, gp) = match pre.get(grant) {
        Some(x) => x,
        None => return false,
    };
    if grt != "Authority"
        || !s_vec(gp, "operations").iter().any(|o| o == operation)
        || gp.get("principal") != conf.get("principal")
        || !scope_whole_domain(gp.get("scope"))
    {
        return false;
    }
    delegation_chain_valid(pre, grant, revs, pub_idx, verified_rev, genesis_auths)
}

/// Objects visible BEFORE revision `upto_idx` restricted to the types
/// authority validation needs (parity with cli.py
/// `_retraction_pre_objects`).
fn pre_objects(
    ledger: &crate::ledger::Ledger,
    revs: &[(String, Vec<String>)],
    upto_idx: usize,
) -> HashMap<String, (String, Value)> {
    let mut wanted: HashSet<String> = HashSet::new();
    for (_rid, recs) in &revs[..upto_idx] {
        wanted.extend(recs.iter().cloned());
    }
    let mut pre: HashMap<String, (String, Value)> = HashMap::new();
    for o in wanted {
        if let Ok((rt, p)) = ledger.get_object(&o) {
            if rt == "Authority"
                || rt == "AuthorityChange"
                || rt == "Judgment"
                || rt == "RealizationLink"
                || rt == "ContextSnapshot"
                || rt == "Ruleset"
                || rt == "Conflict"
            {
                pre.insert(o, (rt, p));
            }
        }
    }
    pre
}

/// Dialectic edge record types whose EdgeConfirmation must establish
/// ConfirmEdge authority (parity with cli.py `_EDGE_TYPES`).
const EDGE_TYPES: [&str; 5] = [
    "Defeats",
    "Resolves",
    "AcknowledgesTension",
    "Supports",
    "Qualifies",
];

/// PL-5/N2-R13: a record's evaluation_cut must name the parent
/// revision of its first publish revision and the single
/// ContextSnapshot that transaction sealed, with matching
/// coordinates (parity with cli.py `_cut_matches_publish`).
fn cut_matches_publish(
    cut: &Value,
    parent_rid: &str,
    tx_ctx: &Option<(String, Value)>,
) -> bool {
    if !cut.is_object()
        || cut.get("ledger_revision").and_then(Value::as_str) != Some(parent_rid)
    {
        return false;
    }
    let (ctx_oid, cp) = match tx_ctx {
        Some(x) => x,
        None => return false,
    };
    if cut.get("context").and_then(Value::as_str) != Some(ctx_oid.as_str()) {
        return false;
    }
    cp.get("as_of_revision").and_then(Value::as_str) == Some(parent_rid)
        && cp.get("operation") == cut.get("operation")
        && cp.get("ruleset") == cut.get("ruleset")
}

/// The cut's Ruleset must be visible AT THE PUBLISH PARENT — a
/// Ruleset stored later cannot retroactively validate an earlier
/// fixed cut (N2-R14, PL-4/5; parity with cli.py `_ruleset_at`).
fn ruleset_at(
    pre: &HashMap<String, (String, Value)>,
    oid: &Value,
) -> bool {
    match oid.as_str() {
        Some(o) => matches!(pre.get(o), Some((rt, _)) if rt == "Ruleset"),
        None => false,
    }
}

/// SE-2 (N2-R14): a principal that can confirm BOTH judgments and
/// edges in the same whole-domain scope may confirm an edge whose
/// `from` judgment it did not confirm. Each operation needs its own
/// valid delegation chain in `pre` (parity with cli.py
/// `_dual_edge_authority`).
fn dual_edge_authority(
    pre: &HashMap<String, (String, Value)>,
    principal: &Value,
    revs: &[(String, Vec<String>)],
    pub_idx: &HashMap<&str, usize>,
    verified_rev: &HashMap<String, usize>,
    genesis_auths: &HashSet<String>,
) -> bool {
    let principal = match principal.as_str() {
        Some(p) => p,
        None => return false,
    };
    let mut j_ok = false;
    let mut e_ok = false;
    for (aid, (rt, ap)) in pre.iter() {
        if rt != "Authority"
            || ap.get("principal").and_then(Value::as_str) != Some(principal)
            || !scope_whole_domain(ap.get("scope"))
            || !delegation_chain_valid(
                pre, aid, revs, pub_idx, verified_rev, genesis_auths,
            )
        {
            continue;
        }
        let ops: HashSet<&str> = ap
            .get("operations")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        j_ok = j_ok || ops.contains("ConfirmJudgment");
        e_ok = e_ok || ops.contains("ConfirmEdge");
        if j_ok && e_ok {
            return true;
        }
    }
    false
}

type AuthorityViewCache = HashMap<
    usize,
    (
        HashMap<String, (String, Value)>,
        HashMap<String, usize>,
        Option<(String, Value)>,
    ),
>;

/// Shared publish-time validation for confirmed records (parity with
/// the `check` closure inside cli.py `_confirmed_sets`): returns
/// (authority_ref, publish_revision_index) or None.
#[allow(clippy::too_many_arguments)]
fn confirmed_check(
    ledger: &crate::ledger::Ledger,
    revs: &[(String, Vec<String>)],
    first_idx: &HashMap<&str, usize>,
    genesis_auths: &HashSet<String>,
    pub_idx: &HashMap<&str, usize>,
    view_cache: &mut AuthorityViewCache,
    oid: &str,
    p: &Value,
    is_judgment: bool,
) -> Option<(Value, usize)> {
    let conf = match p.get("confirmation") {
        Some(c) if c.is_object() => c,
        _ => return None,
    };
    let (aref, cut, operation): (&Value, &Value, &str) = if is_judgment {
        (conf, p.get("evaluation_cut").unwrap_or(&Value::Null), "ConfirmJudgment")
    } else {
        let aref = match conf.get("authority") {
            Some(a) if a.is_object() => a,
            _ => return None,
        };
        (
            aref,
            conf.get("evaluation_cut").unwrap_or(&Value::Null),
            "ConfirmEdge",
        )
    };
    let Some(&u_idx) = first_idx.get(oid) else {
        return None;
    };
    if u_idx == 0 {
        return None;
    }
    if !view_cache.contains_key(&u_idx) {
        let pre = pre_objects(ledger, revs, u_idx);
        let vrev = verified_revocations(&pre, revs, genesis_auths);
        let mut ctxs: Vec<(String, Value)> = Vec::new();
        for o in &revs[u_idx].1 {
            if let Ok((rt2, p2)) = ledger.get_object(o) {
                if rt2 == "ContextSnapshot" {
                    ctxs.push((o.clone(), p2));
                }
            }
        }
        let tx_ctx = if ctxs.len() == 1 {
            Some(ctxs.remove(0))
        } else {
            None
        };
        view_cache.insert(u_idx, (pre, vrev, tx_ctx));
    }
    let (pre, verified_rev, tx_ctx) = view_cache.get(&u_idx).unwrap();
    let parent_rid = revs[u_idx - 1].0.as_str();
    if !cut_matches_publish(cut, parent_rid, tx_ctx) {
        return None;
    }
    if !ruleset_at(pre, cut.get("ruleset").unwrap_or(&Value::Null)) {
        return None;
    }
    if authority_ref_valid(
        pre,
        aref,
        operation,
        revs,
        pub_idx,
        verified_rev,
        genesis_auths,
    ) {
        Some((aref.clone(), u_idx))
    } else {
        None
    }
}

/// (valid_confirmed, valid_edges): ids of Judgments and dialectic edge
/// records whose confirmation establishes the required authority AT
/// THEIR OWN publish revision's parent (VS-1, SE-2, N2-R12/R13/R14;
/// parity with cli.py `_confirmed_sets`). A Judgment's `confirmation` IS the
/// AuthorityRef and must establish ConfirmJudgment; an edge's
/// `confirmation` is an EdgeConfirmation whose `authority` AuthorityRef
/// must establish ConfirmEdge. Both must carry the canonical
/// evaluation_cut sealed by the single ContextSnapshot of their
/// publish transaction. Records with no establishable publish parent,
/// a missing/malformed confirmation, a stale cut, or a grant that was
/// never validly issued are NOT confirmed — publish-time evaluation
/// means a later revocation does not unconfirm them.
pub(crate) fn confirmed_sets(
    ledger: &crate::ledger::Ledger,
    objs: &HashMap<String, (String, Value)>,
    revs: &[(String, Vec<String>)],
    first_idx: &HashMap<&str, usize>,
    genesis_auths: &HashSet<String>,
) -> (HashSet<String>, HashSet<String>) {
    let pub_idx = pub_index(revs);
    // u_idx -> (pre-publish objects, verified revocations, the single
    // ContextSnapshot of that revision's transaction)
    let mut view_cache: AuthorityViewCache = HashMap::new();
    let mut valid_judgments: HashSet<String> = HashSet::new();
    let mut edge_pending: Vec<(String, String, Value)> = Vec::new();

    for (oid, (rt, p)) in objs.iter() {
        if rt == "Judgment" {
            if confirmed_check(
                ledger, revs, first_idx, genesis_auths, &pub_idx,
                &mut view_cache, oid, p, true,
            )
            .is_some()
            {
                valid_judgments.insert(oid.clone());
            }
        } else if EDGE_TYPES.contains(&rt.as_str()) {
            edge_pending.push((oid.clone(), rt.clone(), p.clone()));
        }
    }

    let mut valid_edges: HashSet<String> = HashSet::new();
    for (oid, rt, p) in edge_pending {
        let Some((aref, u_idx)) = confirmed_check(
            ledger, revs, first_idx, genesis_auths, &pub_idx,
            &mut view_cache, &oid, &p, false,
        ) else {
            continue;
        };
        let (pre, verified_rev, _) = view_cache.get(&u_idx).unwrap();
        // N2-R15: both endpoints must already be valid AT the edge's
        // own publish parent — judgment endpoints must be confirmed
        // there, a conflict endpoint merely visible. An edge
        // published before its endpoints cannot retroactively take
        // effect.
        let frm = p.get("from").and_then(Value::as_str);
        let fp = match frm {
            Some(f) => match pre.get(f) {
                Some((rt2, fp)) if rt2 == "Judgment" => Some(fp),
                _ => None,
            },
            None => None,
        };
        match fp {
            Some(_) if valid_judgments.contains(frm.unwrap()) => {}
            _ => continue,
        }
        let to = p.get("to").and_then(Value::as_str);
        let tp = match to {
            Some(t) => pre.get(t),
            None => None,
        };
        if rt == "Resolves" || rt == "AcknowledgesTension" {
            let cp = match tp {
                Some((rt2, cp)) if rt2 == "Conflict" => cp,
                _ => continue,
            };
            // N2-R16: the same per-type contract `gj resolves` /
            // `gj acknowledges` enforce — the from-judgment must
            // target THIS conflict, must not be its own participant,
            // and the conflict kind must match the edge type.
            let jt = fp
                .and_then(|fp| fp.get("target"))
                .filter(|t| t.is_object())
                .cloned()
                .unwrap_or(Value::Null);
            let parts: HashSet<String> = match conflict_parts(cp) {
                Some(parts) => parts,
                None => continue,
            };
            if parts.contains(frm.unwrap())
                || jt.get("kind").and_then(Value::as_str) != Some("conflict")
                || jt.get("conflict").and_then(Value::as_str) != to
            {
                continue;
            }
            let kind = cp.get("kind").and_then(Value::as_str);
            if rt == "Resolves" {
                let sel_ok = match p.get("selected").and_then(Value::as_array) {
                    Some(sel) if !sel.is_empty() => sel.iter().all(|s| {
                        s.as_str().map_or(false, |x| parts.contains(x))
                    }),
                    _ => false,
                };
                if kind == Some("GoalTradeoff") || !sel_ok {
                    continue;
                }
            } else if kind != Some("GoalTradeoff") {
                continue;
            }
        } else {
            match tp {
                Some((rt2, _)) if rt2 == "Judgment" => {}
                _ => continue,
            }
            if !valid_judgments.contains(to.unwrap()) {
                continue;
            }
            // N2-R16: self-attack/self-qualification — the same
            // rejection the issuing commands apply
            if (rt == "Defeats" || rt == "Qualifies") && frm == to {
                continue;
            }
        }
        // SE-2 (N2-R14): the edge's confirmer is the `from`
        // judgment's confirmer, or a principal holding both
        // ConfirmJudgment and ConfirmEdge at the publish parent
        let confirmer = fp
            .and_then(|fp| fp.get("confirmation"))
            .and_then(|c| c.get("principal"))
            .cloned();
        let principal = aref.get("principal").cloned().unwrap_or(Value::Null);
        let ok = confirmer.as_ref() == Some(&principal)
            || dual_edge_authority(
                pre,
                &principal,
                revs,
                &pub_idx,
                verified_rev,
                genesis_auths,
            );
        if ok {
            valid_edges.insert(oid);
        }
    }
    (valid_judgments, valid_edges)
}

/// First publish revision index of every record in `revs`.
pub(crate) fn pub_index(revs: &[(String, Vec<String>)]) -> HashMap<&str, usize> {
    let mut pub_idx: HashMap<&str, usize> = HashMap::new();
    for (i, (_rid, recs)) in revs.iter().enumerate() {
        for o in recs {
            pub_idx.entry(o.as_str()).or_insert(i);
        }
    }
    pub_idx
}

/// authority -> earliest verified Revoke publish index, scanning
/// revisions in order so a Revoke only sees revocations verified in
/// EARLIER revisions (SE-2: revocations take effect from the next
/// revision; N2-R10; parity with cli.py `_verified_revocations`).
pub(crate) fn verified_revocations(
    pre: &HashMap<String, (String, Value)>,
    revs: &[(String, Vec<String>)],
    genesis_auths: &HashSet<String>,
) -> HashMap<String, usize> {
    let pub_idx = pub_index(revs);
    let mut verified_rev: HashMap<String, usize> = HashMap::new();
    for (i, (_rid, recs)) in revs.iter().enumerate() {
        let mut newly: Vec<String> = Vec::new();
        for o in recs {
            let Some((rt2, pp)) = pre.get(o) else {
                continue;
            };
            if rt2 != "AuthorityChange"
                || pp.get("kind").and_then(Value::as_str) != Some("Revoke")
            {
                continue;
            }
            if let Some(aid_r) = pp.get("authority").and_then(Value::as_str) {
                if revoke_verified(
                    pre,
                    pp,
                    aid_r,
                    i,
                    revs,
                    &pub_idx,
                    &verified_rev,
                    genesis_auths,
                ) {
                    newly.push(aid_r.to_string());
                }
            }
        }
        for a2 in newly {
            verified_rev.entry(a2).or_insert(i);
        }
    }
    verified_rev
}

/// Whether the Authority `aid` heads a VALID delegation chain in
/// `pre` — the same contract `why` applies to a retraction grant and
/// `gj revoke` applies to its granter (SE-1/SE-2, N2-R6/R7/R10;
/// parity with cli.py `_delegation_chain_valid`). `verified_rev`
/// holds revocations verified so far — the caller controls the
/// cutoff.
pub(crate) fn delegation_chain_valid(
    pre: &HashMap<String, (String, Value)>,
    start: &str,
    revs: &[(String, Vec<String>)],
    pub_idx: &HashMap<&str, usize>,
    verified_rev: &HashMap<String, usize>,
    genesis_auths: &HashSet<String>,
) -> bool {
    let mut seen: HashSet<String> = HashSet::new();
    let mut aid = Some(start.to_string());
    let mut child_ops: Option<Vec<String>> = None;
    let mut child_grantor: Option<String> = None;
    while let Some(a) = aid {
        if seen.contains(&a) {
            return false;
        }
        let (art, ap) = match pre.get(&a) {
            Some(x) => x,
            None => return false,
        };
        if art != "Authority"
            || verified_rev.contains_key(&a)
            || !scope_whole_domain(ap.get("scope"))
        {
            return false;
        }
        if let (Some(cops), Some(cg)) = (&child_ops, &child_grantor) {
            let parent_ops = s_vec(ap, "operations");
            if ap.get("principal").and_then(Value::as_str) != Some(cg.as_str())
                || !parent_ops.iter().any(|o| o == "Delegate")
                || !cops.iter().all(|o| parent_ops.contains(o))
            {
                return false;
            }
        }
        seen.insert(a.clone());
        match ap.get("parent_grant") {
            None | Some(Value::Null) => {
                // root: genesis shape — grantor/grant_cut omitted too —
                // and published in the genesis revision
                if ap.get("grantor").is_some() && !ap["grantor"].is_null()
                    || ap.get("grant_cut").is_some() && !ap["grant_cut"].is_null()
                    || !genesis_auths.contains(&a)
                {
                    return false;
                }
                return true;
            }
            Some(Value::String(pg)) => {
                if !ap.get("grantor").map(|v| v.is_string()).unwrap_or(false)
                    || ap.get("grant_cut").is_none()
                    || ap["grant_cut"].is_null()
                {
                    return false;
                }
                // valid delegation at THIS grant's own publish
                // revision — grant_cut names that revision's parent,
                // an AuthorityChange{Grant} shares the transaction,
                // and the parent grant existed unrevoked by then
                let Some(&c_idx) = pub_idx.get(a.as_str()) else {
                    return false;
                };
                if c_idx == 0 {
                    return false;
                }
                let gcut_ok = ap
                    .get("grant_cut")
                    .and_then(|g| g.get("ledger_revision"))
                    .and_then(Value::as_str)
                    == Some(revs[c_idx - 1].0.as_str());
                if !gcut_ok {
                    return false;
                }
                // the Grant AuthorityChange must share the transaction
                // AND be bound to a confirmed Level-2 judgment
                // published in that same revision — the shape
                // `gj grant` issues (SE-2): the judgment ACCEPTS,
                // targets THIS authority, is confirmed by a Delegate
                // AuthorityRef from THIS grantor over THIS parent
                // grant, and carries the SAME evaluation cut. EVERY
                // Grant change for this authority in the transaction
                // must bind such a judgment — order-independent.
                let grant_changes: Vec<&Value> = revs[c_idx]
                    .1
                    .iter()
                    .filter_map(|o| pre.get(o))
                    .filter(|(rt2, p2)| {
                        rt2 == "AuthorityChange"
                            && p2.get("kind").and_then(Value::as_str)
                                == Some("Grant")
                            && p2.get("authority").and_then(Value::as_str)
                                == Some(a.as_str())
                    })
                    .map(|(_, p2)| p2)
                    .collect();
                if grant_changes.is_empty() {
                    return false;
                }
                for gc in grant_changes {
                    let jref = match gc.get("judgment").and_then(Value::as_str)
                    {
                        Some(j) => j,
                        None => return false,
                    };
                    if !revs[c_idx].1.iter().any(|o| o.as_str() == jref) {
                        return false;
                    }
                    let (jrt, jp) = match pre.get(jref) {
                        Some(x) => x,
                        None => return false,
                    };
                    if jrt != "Judgment" {
                        return false;
                    }
                    let jconf = jp.get("confirmation").cloned().unwrap_or(Value::Null);
                    let jtgt = jp.get("target").cloned().unwrap_or(Value::Null);
                    if jp.get("level").and_then(Value::as_str) != Some("Level2")
                        || jp.get("conclusion").and_then(Value::as_str)
                            != Some("Accept")
                        || !jconf.is_object()
                        || jconf.get("operation").and_then(Value::as_str)
                            != Some("Delegate")
                        || jconf.get("grant") != ap.get("parent_grant")
                        || jconf.get("principal") != ap.get("grantor")
                        || jp.get("evaluation_cut") != ap.get("grant_cut")
                        || !jtgt.is_object()
                        || jtgt.get("kind").and_then(Value::as_str)
                            != Some("authority")
                        || jtgt.get("authority").and_then(Value::as_str)
                            != Some(a.as_str())
                    {
                        return false;
                    }
                }
                let parent_ok = match pub_idx.get(pg.as_str()) {
                    Some(&pidx) => {
                        pidx < c_idx
                            && verified_rev
                                .get(pg.as_str())
                                .map(|&r| r >= c_idx)
                                .unwrap_or(true)
                    }
                    None => false,
                };
                if !parent_ok {
                    return false;
                }
                child_ops = Some(s_vec(ap, "operations"));
                child_grantor = ap
                    .get("grantor")
                    .and_then(Value::as_str)
                    .map(str::to_string);
                aid = Some(pg.clone());
            }
            Some(_) => return false,
        }
    }
    false
}

/// Authorities published in the genesis revision — the only valid
/// delegation-chain roots (SE-1; parity with cli.py genesis_auths).
pub(crate) fn genesis_authorities(
    ledger: &Ledger,
    revs: &[(String, Vec<String>)],
) -> HashSet<String> {
    let mut out = HashSet::new();
    if let Some((_rid, recs)) = revs.first() {
        for o in recs {
            if let Ok((rt2, _)) = ledger.get_object(o) {
                if rt2 == "Authority" {
                    out.insert(o.clone());
                }
            }
        }
    }
    out
}

/// AuthorityIds revoked by VERIFIED Revoke changes visible at `rid`
/// — the same publish-time-validated view `why` applies (N2-R10),
/// shared with the write path (`authority_for`, `cmd_revoke`) so a
/// bare crafted Revoke cannot block legitimate operations.
pub fn verified_revoked_set(
    ledger: &Ledger,
    objs: &VisibleObjects,
    rid: Option<&str>,
) -> Result<HashSet<String>, LedgerError> {
    let rid = match rid {
        Some(r) => r.to_string(),
        None => match ledger.current_head()? {
            Some(h) => h,
            None => return Ok(HashSet::new()),
        },
    };
    let revs = ledger.revision_chain(&rid)?;
    if revs.is_empty() {
        return Ok(HashSet::new());
    }
    let genesis_auths = genesis_authorities(ledger, &revs);
    let verified = verified_revocations(&objs.map, &revs, &genesis_auths);
    Ok(verified.into_keys().collect())
}

/// The Undo record `rid`'s restore_source when it is a usable restore
/// partner for destination anchor `dst`, else None — parity with cli.py
/// `_validated_restore_source`; shared by the provenance walk (N2-R6)
/// and the restore_unknown diagnostic (N2-R4/R5).
fn validated_restore_source<'a>(
    objs: &'a VisibleObjects,
    dst: &str,
    rid: &str,
    first_idx: &HashMap<&str, usize>,
) -> Option<&'a str> {
    let c = anchor_commit(objs, dst)?;
    let rp = objs.get(rid).map(|(_, p)| p).unwrap_or(&Value::Null);
    let rs = rp.get("restore_source").and_then(Value::as_str)?;
    if rs == dst {
        return None;
    }
    let ra = objs.get(rs)?;
    if ra.0.as_str() != "ChangeAnchor" || anchor_endpoint(objs, rs).is_none() {
        return None;
    }
    if anchor_change(objs, rs).as_deref() != anchor_change(objs, dst).as_deref() {
        return None;
    }
    if anchor_commit(objs, rs).as_deref() != Some(c.as_str()) {
        return None;
    }
    let u_idx = *first_idx.get(rid)?;
    let rs_idx = *first_idx.get(rs)?;
    if rs_idx >= u_idx {
        return None;
    }
    Some(rs)
}

struct RealizationTrace {
    same_version: HashSet<String>,
    inherited: HashMap<String, Vec<String>>,
    dead: HashSet<String>,
    unproven: HashSet<String>,
    restore_unknown: HashSet<String>,
    records: HashSet<String>,
    origin_splits: HashSet<String>,
    missing: Vec<Value>,
}

/// N2: walk confirmed rewrite mappings backward from the selected
/// anchor. Undo records never propagate provenance — the restore
/// source is the record's named restore_source anchor (same change,
/// same commit, op-ancestor of the undo op at issuance). Undo sources
/// on this lineage are dead.
fn realization_trace(
    objs: &VisibleObjects,
    anchor_ids: &[(String, String)],
    anchor_id: &str,
    sel_commit: Option<&str>,
    revs: &[(String, Vec<String>)],
) -> RealizationTrace {
    let (edges, invalid_records) = rewrite_edges(objs);
    // publish index of every record visible at this cut — needed both
    // by the walk (validated restore_source propagation, N2-R6) and by
    // the restore_unknown diagnostic below (parity with cli.py)
    let mut first_idx: HashMap<&str, usize> = HashMap::new();
    for (i, (_rid, recs)) in revs.iter().enumerate() {
        for o in recs {
            first_idx.entry(o.as_str()).or_insert(i);
        }
    }
    let mut same_version: HashSet<String> = HashSet::new();
    if let Some(c) = sel_commit {
        for (a, _) in anchor_ids {
            if anchor_commit(objs, a).as_deref() == Some(c) {
                same_version.insert(a.clone());
            }
        }
    }
    same_version.insert(anchor_id.to_string());
    let mut inherited: HashMap<String, Vec<String>> = HashMap::new();
    let mut records_seen: HashSet<String> = HashSet::new();
    let mut visited: HashSet<String> = same_version.clone();

    fn walk(
        node: &str,
        path: &mut Vec<String>,
        edges: &HashMap<String, Vec<(String, String, String)>>,
        same_version: &HashSet<String>,
        inherited: &mut HashMap<String, Vec<String>>,
        records_seen: &mut HashSet<String>,
        visited: &mut HashSet<String>,
        objs: &VisibleObjects,
        first_idx: &HashMap<&str, usize>,
    ) {
        let empty = Vec::new();
        let lst = edges.get(node).unwrap_or(&empty);
        for (src, kind, rid) in lst {
            records_seen.insert(rid.clone());
            if kind == "Undo" {
                // an Undo record never propagates provenance backward
                // to the undone version — but the walk DOES follow the
                // record's validated restore_source: the restored
                // version's provenance IS the source's provenance, so
                // a later edit on top of the restore still reaches the
                // original judgments (N2-R6, parity with cli.py)
                let rs = validated_restore_source(objs, node, rid, first_idx);
                let Some(rs) = rs else { continue };
                if same_version.contains(rs)
                    || (visited.contains(rs) && inherited.contains_key(rs))
                {
                    continue;
                }
                path.push(rid.clone());
                inherited.entry(rs.to_string()).or_insert_with(|| path.clone());
                if !visited.contains(rs) {
                    visited.insert(rs.to_string());
                    walk(rs, path, edges, same_version, inherited,
                         records_seen, visited, objs, first_idx);
                }
                path.pop();
                continue;
            }
            path.push(rid.clone());
            if !(same_version.contains(src)
                || (visited.contains(src) && inherited.contains_key(src)))
            {
                inherited.entry(src.clone()).or_insert_with(|| path.clone());
                if !visited.contains(src) {
                    visited.insert(src.clone());
                    walk(src, path, edges, same_version, inherited,
                         records_seen, visited, objs, first_idx);
                }
            }
            path.pop();
        }
    }
    // every same-version anchor is a valid root: a re-observed anchor
    // has no incoming records of its own, but the version's provenance
    // is the union of the confirmed paths that produced this commit
    let mut roots: Vec<String> = same_version.iter().cloned().collect();
    roots.sort();
    for start in roots {
        walk(&start, &mut Vec::new(), &edges, &same_version,
             &mut inherited, &mut records_seen, &mut visited,
             objs, &first_idx);
    }

    let mut eligible = same_version.clone();
    eligible.extend(inherited.keys().cloned());
    let mut dead: HashSet<String> = HashSet::new();
    for (dst, lst) in &edges {
        if !eligible.contains(dst) {
            continue;
        }
        for (src, kind, _) in lst {
            if kind == "Undo" && !eligible.contains(src) {
                dead.insert(src.clone());
            }
        }
    }
    // anchors related to this change's lineage: own anchors plus every
    // endpoint of rewrite records touching them — record-level
    // sources/destinations (not just validated mapping edges) so
    // records whose mappings were skipped still surface endpoints as
    // unproven diagnostics
    let anchor_set: HashSet<&str> =
        anchor_ids.iter().map(|(o, _)| o.as_str()).collect();
    let mut related: HashSet<String> = anchor_ids.iter().map(|(o, _)| o.clone()).collect();
    for (_rid, (rt, rp)) in objs.iter_ordered() {
        if rt != "RewriteRecord" {
            continue;
        }
        let mut ends: HashSet<String> = HashSet::new();
        for k in ["sources", "destinations"] {
            for x in s_vec(rp, k) {
                ends.insert(x);
            }
        }
        if ends.iter().any(|e| anchor_set.contains(e.as_str())) {
            for e in ends {
                if objs.get(&e).map(|(rt, _)| rt.as_str()) == Some("ChangeAnchor") {
                    related.insert(e);
                }
            }
        }
    }
    let unproven: HashSet<String> = related
        .difference(&eligible)
        .filter(|a| !dead.contains(*a))
        .cloned()
        .collect();

    // N2-R4/R5/R6: an undo destination on this lineage needs a NAMED
    // restore source — parity with cli.py; the shared
    // validated_restore_source check is also what the walk follows.
    let mut restore_unknown: HashSet<String> = HashSet::new();
    for (dst, lst) in &edges {
        if !eligible.contains(dst) {
            continue;
        }
        for (_src, kind, rid) in lst {
            if kind != "Undo" {
                continue;
            }
            if validated_restore_source(objs, dst, rid, &first_idx).is_none() {
                restore_unknown.insert(dst.clone());
            }
        }
    }

    // N2-R5: malformed rewrite records touching this change's lineage
    // are reported and yield no edges — the same record-level touch
    // rule as `related` above scopes the diagnostic (parity with
    // cli.py)
    let mut invalid_missing: Vec<Value> = Vec::new();
    let mut invalid_sorted = invalid_records;
    invalid_sorted.sort_by(|a, b| a.0.cmp(&b.0));
    let invalid_oids: HashSet<String> =
        invalid_sorted.iter().map(|(o, _, _)| o.clone()).collect();
    for (oid, reason, ends) in invalid_sorted {
        let mut rel: Vec<String> = ends
            .iter()
            .filter(|e| anchor_set.contains(e.as_str()))
            .filter(|e| {
                objs.get(e.as_str())
                    .map(|(rt, _)| rt == "ChangeAnchor")
                    .unwrap_or(false)
            })
            .cloned()
            .collect();
        if rel.is_empty() {
            continue;
        }
        rel.sort();
        invalid_missing.push(json!({
            "code": "rewrite-record-invalid",
            "detail": format!("rewrite record {} rejected at read time ({}); its mappings yield no edges", oid, reason),
            "related": rel,
        }));
    }

    let mut missing: Vec<Value> = Vec::new();
    let mut dead_sorted: Vec<&String> = dead.iter().collect();
    dead_sorted.sort();
    for a in dead_sorted {
        missing.push(json!({
            "code": "anchor-undone",
            "detail": "anchor is the source of an Undo rewrite on this lineage; its judgments are excluded",
            "related": [a],
        }));
    }
    let mut unp_sorted: Vec<&String> = unproven.iter().collect();
    unp_sorted.sort();
    for a in unp_sorted {
        missing.push(json!({
            "code": "provenance-unproven",
            "detail": "no confirmed rewrite path links this version to the selected anchor; its judgments are excluded",
            "related": [a],
        }));
    }
    let mut ru_sorted: Vec<&String> = restore_unknown.iter().collect();
    ru_sorted.sort();
    for a in ru_sorted {
        missing.push(json!({
            "code": "undo-restore-unknown",
            "detail": "the restored version's commit has no same-change partner anchor; its provenance cannot be established",
            "related": [a],
        }));
    }
    // N2-R27/R28 split lineage (parity with cli.py): a split child
    // keeps a new change id. At observation time sync_jj persists a
    // verified origin record — kind=Split whose destinations name this
    // change's anchor and whose origin_change is the split parent
    // confirmed against jj before/after state — so unrelated changes
    // observed at the same operation are never claimed. Report each
    // UNRESOLVED origin record: the correspondence is resolved once a
    // validated RewriteMapping edge links an anchor of the same
    // origin_change into this change's anchors.
    let mut anchor_change: HashMap<String, String> = HashMap::new();
    for (o, (t, p)) in objs.iter_ordered() {
        if t == "ChangeAnchor" {
            if let Some(c) = p.get("change").and_then(Value::as_str) {
                anchor_change.insert(o.clone(), c.to_string());
            }
        }
    }
    let mut origin_splits: HashSet<String> = HashSet::new();
    let mut unresolved_splits: Vec<(String, String)> = Vec::new();
    for (oid, (rt, rp)) in objs.iter_ordered() {
        if rt != "RewriteRecord"
            || rp.get("kind").and_then(Value::as_str) != Some("Split")
            || invalid_oids.contains(oid.as_str())
        {
            continue;
        }
        let Some(oc) = rp.get("origin_change").and_then(Value::as_str)
        else {
            continue;
        };
        let dsts: HashSet<String> = s_vec(rp, "destinations").into_iter().collect();
        if !dsts.iter().any(|d| anchor_set.contains(d.as_str())) {
            continue;
        }
        // records carrying origin_change were already validated as
        // birth records by rewrite_edges — invalid ones sit in
        // invalid_oids and never reach this point (N2-R31)
        // the correspondence must map INTO this change's birth
        // anchor — the destination the origin record itself names —
        // not just any later anchor of the change (N2-R29)
        let birth_dsts: Vec<&String> = dsts
            .iter()
            .filter(|d| anchor_set.contains(d.as_str()))
            .collect();
        let resolved = birth_dsts.iter().any(|dst| {
            edges.get(*dst).map_or(false, |lst| {
                lst.iter().any(|(src, _k, _r)| {
                    anchor_change.get(src).map_or(false, |c| c == oc)
                })
            })
        });
        if !resolved {
            origin_splits.insert(oid.clone());
            unresolved_splits.push((oid.clone(), oc.to_string()));
        }
    }
    missing.extend(invalid_missing);
    if !unresolved_splits.is_empty() {
        let mut rel: Vec<String> = unresolved_splits
            .iter()
            .flat_map(|(oid, _)| {
                objs.get(oid)
                    .and_then(|(_, rp)| rp.get("destinations"))
                    .and_then(Value::as_array)
                    .map(|ds| {
                        ds.iter()
                            .filter_map(Value::as_str)
                            .filter(|d| anchor_set.contains(*d))
                            .map(str::to_string)
                            .collect::<Vec<_>>()
                    })
                    .unwrap_or_default()
            })
            .collect();
        rel.sort();
        rel.dedup();
        for (oid, _) in &unresolved_splits {
            origin_splits.insert(oid.clone());
        }
        missing.push(json!({
            "code": "split-correspondence-unknown",
            "detail": "this change was produced by a split whose per-part correspondence is not recorded; inherited provenance stays unresolved",
            "related": rel,
        }));
    }

    RealizationTrace {
        same_version,
        inherited,
        dead,
        unproven,
        restore_unknown,
        records: records_seen,
        origin_splits,
        missing,
    }
}

/// Pure derivation over a fixed visible-object set and evaluation view.
/// Never reads HEAD, syncs jj, or re-observes the working tree — callers
/// fix the view first (PM-1). Returns (result, effective scope
/// observations): the observation set the derivation actually used,
/// bound to the selected version's commit (R9) — empty when the version
/// or the observation source cannot be established.
fn derive(
    ledger: &Ledger,
    objs: &VisibleObjects,
    view: &EvalView,
    target: &str,
    observed: Option<&ObservedAnchor>,
    anchor_operation: Option<&str>,
    force_version_unknown: bool,
    revs: &[(String, Vec<String>)],
) -> Result<(Value, Vec<Value>, String), LedgerError> {
    // ChangeAnchors whose change id matches (full or prefix); an
    // observed sync resolves the rev to exactly one change id.
    let mut anchor_ids: Vec<(String, String)> = Vec::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "ChangeAnchor" {
            if let Some(change) = s(p, "change") {
                let matched = match observed {
                    Some(o) => change == o.change.as_str(),
                    None => change.starts_with(target),
                };
                if matched {
                    anchor_ids.push((oid.clone(), change.to_string()));
                }
            }
        }
    }
    if anchor_ids.is_empty() {
        return err(format!("no ChangeAnchor found for change {target:?}"));
    }
    if observed.is_none() {
        let changes: HashSet<&str> =
            anchor_ids.iter().map(|(_, c)| c.as_str()).collect();
        if changes.len() > 1 {
            let mut v: Vec<&str> = changes.into_iter().collect();
            v.sort();
            return err(format!(
                "change prefix {target:?} is ambiguous: matches {}",
                v.join(", ")
            ));
        }
    }
    // N1: the PRIMARY anchor (anchor_ids[0] downstream) is the one the
    // pinned observation resolved — ledger order alone may surface an
    // anchor from a different jj operation first. Live queries pass the
    // sync-observed anchor; fixed cuts prefer the anchor realized at
    // the cut's own operation.
    let mut version_unknown = force_version_unknown;
    if let Some(o) = observed {
        // validate the FULL anchor->snapshot reference: the anchor must
        // be a ChangeAnchor in the matched set whose own snapshot
        // pointer is the observed snapshot, which must be a
        // RealizationSnapshot agreeing on (change, operation, commit)
        let a_rt = objs.get(o.anchor.as_str()).map(|(rt, _)| rt.as_str());
        let a_snap = objs
            .get(o.anchor.as_str())
            .and_then(|(_, p)| s(p, "snapshot"));
        let s_rt = objs.get(o.snapshot.as_str()).map(|(rt, _)| rt.as_str());
        let pos = anchor_ids
            .iter()
            .position(|(oid, _)| oid == &o.anchor)
            .filter(|_| {
                a_rt == Some("ChangeAnchor")
                    && a_snap == Some(o.snapshot.as_str())
                    && s_rt == Some("RealizationSnapshot")
            })
            .ok_or_else(|| {
                crate::ledger::LedgerError(
                    "observed anchor/snapshot not visible at query revision".into(),
                )
            })?;
        let sp = objs
            .get(o.snapshot.as_str())
            .map(|(_, p)| p.clone())
            .unwrap_or(Value::Null);
        if sp.get("change").and_then(Value::as_str) != Some(o.change.as_str())
            || sp.get("operation").and_then(Value::as_str)
                != Some(o.operation.as_str())
            || sp.get("commit").and_then(Value::as_str) != Some(o.commit.as_str())
        {
            return err("observed snapshot disagrees with the pinned observation");
        }
        let item = anchor_ids.remove(pos);
        anchor_ids.insert(0, item);
    } else if let Some(op) = anchor_operation {
        // the cut's operation must match a UNIQUE anchor — ambiguity
        // means the version cannot be established
        let matches: Vec<usize> = anchor_ids
            .iter()
            .enumerate()
            .filter(|(_, (oid, _))| {
                objs.get(oid.as_str())
                    .and_then(|(_, p)| s(p, "operation"))
                    == Some(op)
            })
            .map(|(i, _)| i)
            .collect();
        if matches.len() > 1 {
            return err("multiple anchors match the cut's jj operation");
        }
        if matches.is_empty() {
            // the change's version at the cut's jj operation cannot be
            // established — keep the history but report applicability
            // as unknown rather than guessing a version
            version_unknown = true;
        } else {
            // R9/R10: the cut-selected anchor's snapshot reference must
            // pass the LEDGER-ONLY coordinate check — a fixed query
            // derives from stored records alone and must not depend on
            // current git/jj object availability (PL-4). Current tree
            // corroboration is reported separately.
            let m = matches[0];
            let asp = objs
                .get(anchor_ids[m].0.as_str())
                .and_then(|(_, ap)| ap.get("snapshot"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if !jjinfo::snapshot_ref_ok(
                objs, asp, anchor_ids[m].1.as_str(), op,
            ) {
                return err("cut anchor snapshot reference is invalid");
            }
            let item = anchor_ids.remove(m);
            anchor_ids.insert(0, item);
        }
    }
    let anchor_change = anchor_ids[0].1.clone();
    let anchor_set: HashSet<String> = anchor_ids.iter().map(|(o, _)| o.clone()).collect();
    // R9: premise/scope observations are usable only when bound to the
    // version this query selected. Live queries capture them at the
    // selected anchor's snapshot commit; fixed cuts reuse the
    // ContextSnapshot's captured observations ONLY when its recorded
    // observations_commit equals that same commit — @ and TARGET can be
    // different changes at one operation, so an unbound capture would
    // evaluate one change with another's file values. An unknown
    // version, a missing snapshot, or a mismatched source yields NO
    // observations: every version-dependent input reports Unknown
    // rather than falling back to the worktree or a guessed commit.
    let sel_commit: Option<&str> = anchor_ids
        .first()
        .and_then(|(oid, _)| objs.get(oid))
        .and_then(|(_, p)| s(p, "snapshot"))
        .and_then(|sid| objs.get(sid))
        .and_then(|(_, sp)| s(sp, "commit"));
    let obs_unbound = version_unknown
        || sel_commit.is_none()
        || match view {
            EvalView::Live(_) => false,
            EvalView::Cut {
                observations_commit,
                ..
            } => *observations_commit != sel_commit,
        };

    // N2: rewrite-aware provenance — walk confirmed mappings backward
    // from the selected anchor; links on mapping-reachable anchors
    // (including cross-change squash sources) are inherited, undone or
    // unproven versions are excluded. An unknown version keeps the
    // legacy all-anchors view with no gating — parity with cli.py.
    let trace = if version_unknown {
        None
    } else {
        Some(realization_trace(
            objs,
            &anchor_ids,
            &anchor_ids[0].0,
            sel_commit,
            revs,
        ))
    };
    let link_scope: HashSet<String> = match &trace {
        Some(t) => {
            let mut sc = t.same_version.clone();
            sc.extend(t.inherited.keys().cloned());
            sc
        }
        None => anchor_set.clone(),
    };
    let mut link_class: HashMap<String, &'static str> = HashMap::new();

    // PL-3/N2: links withdrawn by a VALID LinkRetraction are dead at
    // this cut — parity with cli.py. N2-R4: validity is evaluated at
    // the retraction's OWN publish revision — authority must have
    // been visible at the parent revision and the confirmation's
    // evaluation_cut must name it, so later revocations cannot revive
    // the link and later grants cannot validate it.
    let mut retracted_links: HashSet<String> = HashSet::new();
    let mut first_idx: HashMap<&str, usize> = HashMap::new();
    for (i, (_rid, recs)) in revs.iter().enumerate() {
        for o in recs {
            first_idx.entry(o.as_str()).or_insert(i);
        }
    }
    let mut pre_cache: HashMap<usize, HashMap<String, (String, Value)>> =
        HashMap::new();
    // authorities published in the genesis revision — the only valid
    // chain roots (SE-1: grantor/grant_cut/parent_grant omitted)
    let mut genesis_auths: HashSet<String> = HashSet::new();
    if let Some((_rid, recs)) = revs.first() {
        for o in recs {
            if let Ok((rt2, _)) = ledger.get_object(o) {
                if rt2 == "Authority" {
                    genesis_auths.insert(o.clone());
                }
            }
        }
    }
    // VS-1/N2-R12/R13: "confirmed" means the confirmation's
    // AuthorityRef established the required authority (ConfirmJudgment
    // for judgments, ConfirmEdge for dialectic edges) at the record's
    // OWN publish revision's parent, with the canonical evaluation_cut
    // sealed by that transaction — non-null fields alone are not
    // proof. Invalid records stay visible but never enter any
    // derivation.
    let (valid_confirmed, valid_edges) = confirmed_sets(
        ledger,
        &objs.map,
        revs,
        &first_idx,
        &genesis_auths,
    );
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "LinkRetraction" {
            continue;
        }
        let Some(&u_idx) = first_idx.get(oid.as_str()) else {
            continue;
        };
        if u_idx == 0 {
            continue; // no establishable publish parent: inert
        }
        let parent_rid = revs[u_idx - 1].0.clone();
        if !pre_cache.contains_key(&u_idx) {
            let mut wanted: HashSet<String> = HashSet::new();
            for (_rid, recs) in &revs[..u_idx] {
                wanted.extend(recs.iter().cloned());
            }
            let mut pre: HashMap<String, (String, Value)> = HashMap::new();
            for o in wanted {
                if let Ok((rt2, p2)) = ledger.get_object(&o) {
                    if rt2 == "Authority"
                        || rt2 == "AuthorityChange"
                        || rt2 == "Judgment"
                        || rt2 == "RealizationLink"
                        || rt2 == "ContextSnapshot"
                    {
                        pre.insert(o, (rt2, p2));
                    }
                }
            }
            pre_cache.insert(u_idx, pre);
        }
        if retraction_valid(
            pre_cache.get(&u_idx).unwrap(),
            p,
            parent_rid.as_str(),
            &genesis_auths,
            revs,
        ) {
            if let Some(l) = p.get("link").and_then(Value::as_str) {
                retracted_links.insert(l.to_string());
            }
        }
    }

    // RealizationLinks -> Judgments across all matching anchors
    let mut judgments: Vec<(String, Value)> = Vec::new();
    let mut anchor_of_judgment: HashMap<String, String> = HashMap::new();
    let mut links_of_judgment: HashMap<String, Vec<(String, String)>> = HashMap::new();
    for (loid, (rt, p)) in objs.iter_ordered() {
        if rt != "RealizationLink" || retracted_links.contains(loid.as_str()) {
            continue;
        }
        let anchor = s(p, "anchor").unwrap_or("");
        if !link_scope.contains(anchor) {
            continue;
        }
        let jid = match s(p, "judgment") {
            Some(j) => j.to_string(),
            None => continue,
        };
        if !objs.map.contains_key(&jid) {
            continue;
        }
        let jpayload = objs.get(&jid).unwrap().1.clone();
        if !anchor_of_judgment.contains_key(&jid) {
            judgments.push((jid.clone(), jpayload));
        }
        anchor_of_judgment.insert(jid.clone(), anchor.to_string());
        links_of_judgment
            .entry(jid.clone())
            .or_default()
            .push((loid.clone(), anchor.to_string()));
        if let Some(t) = &trace {
            link_class.insert(
                loid.clone(),
                if t.same_version.contains(anchor) {
                    "direct"
                } else {
                    "inherited"
                },
            );
        }
    }

    // N2: judgments whose EVERY visible link sits on a dead or
    // unproven anchor of this change's lineage — or whose links were
    // all validly retracted — are excluded from the conclusion,
    // including the dialectic fixpoint below. The retracted-only case
    // does not need a trace (parity with cli.py).
    let mut excluded_judgments: HashMap<String, String> = HashMap::new();
    // every visible link per judgment, flagged when withdrawn
    let mut all_links: HashMap<String, Vec<(String, bool)>> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "RealizationLink" {
            continue;
        }
        if let Some(la) = s(p, "anchor") {
            if let Some(j) = s(p, "judgment") {
                all_links
                    .entry(j.to_string())
                    .or_default()
                    .push((
                        la.to_string(),
                        retracted_links.contains(oid.as_str()),
                    ));
            }
        }
    }
    for (jid, lps) in &all_links {
        if !objs.map.contains_key(jid) {
            continue;
        }
        let live: Vec<&str> = lps
            .iter()
            .filter(|(_, ret)| !ret)
            .map(|(la, _)| la.as_str())
            .collect();
        if live.is_empty() && !lps.is_empty() {
            excluded_judgments.insert(jid.clone(), "link-retracted".to_string());
        }
    }
    if let Some(t) = &trace {
        let ineligible: HashSet<String> = {
            let mut s_ = t.dead.clone();
            s_.extend(t.unproven.iter().cloned());
            s_
        };
        for (jid, lps) in &all_links {
            if excluded_judgments.contains_key(jid) || !objs.map.contains_key(jid) {
                continue;
            }
            let live: Vec<&str> = lps
                .iter()
                .filter(|(_, ret)| !ret)
                .map(|(la, _)| la.as_str())
                .collect();
            if !live.is_empty() && live.iter().all(|la| ineligible.contains(*la)) {
                let mut reasons: Vec<&str> = Vec::new();
                if live.iter().any(|la| t.dead.contains(*la)) {
                    reasons.push("anchor-undone");
                }
                if live.iter().any(|la| t.unproven.contains(*la)) {
                    reasons.push("provenance-unproven");
                }
                reasons.sort();
                excluded_judgments.insert(jid.clone(), reasons[0].to_string());
            }
        }
    }

    // dialectic fixpoint (see cli.py cmd_why)
    let display_confirmed: HashSet<String> = judgments
        .iter()
        .filter(|(j, _)| valid_confirmed.contains(j))
        .map(|(j, _)| j.clone())
        .collect();
    let all_confirmed: HashSet<String> = objs
        .iter_ordered()
        .filter(|(o, (rt, _))| rt == "Judgment" && valid_confirmed.contains(o.as_str()))
        .map(|(o, _)| o.clone())
        .collect();
    let mut dialectic = display_confirmed.clone();
    loop {
        let mut grew = false;
        let touching: HashSet<String> = objs
            .iter_ordered()
            .filter(|(_, (rt, p))| {
                rt == "Conflict"
                    && conflict_parts(p)
                        .map(|parts| {
                            parts.iter().any(|j| dialectic.contains(j))
                        })
                        .unwrap_or(false)
            })
            .map(|(o, _)| o.clone())
            .collect();
        for cid in &touching {
            if let Some((_, cp)) = objs.get(cid) {
                for j in s_vec(cp, "participants") {
                    if all_confirmed.contains(&j) && !dialectic.contains(&j)
                        && !excluded_judgments.contains_key(&j)
                    {
                        dialectic.insert(j);
                        grew = true;
                    }
                }
            }
        }
        for oid in all_confirmed.difference(&dialectic).cloned().collect::<Vec<_>>() {
            if let Some((_, jp)) = objs.get(&oid) {
                let t = jp.get("target").cloned().unwrap_or(Value::Null);
                if s(&t, "kind") == Some("conflict")
                    && s(&t, "conflict").map(|c| touching.contains(c)).unwrap_or(false)
                    && !excluded_judgments.contains_key(&oid)
                {
                    dialectic.insert(oid);
                    grew = true;
                }
            }
        }
        for (eid, (rt, p)) in objs.iter_ordered() {
            if rt != "Defeats" || !valid_edges.contains(eid) {
                continue;
            }
            let f = s(p, "from").unwrap_or("");
            let t = s(p, "to").unwrap_or("");
            if dialectic.contains(f) && all_confirmed.contains(t) && !dialectic.contains(t)
                && !excluded_judgments.contains_key(t)
            {
                dialectic.insert(t.to_string());
                grew = true;
            }
            if dialectic.contains(t) && all_confirmed.contains(f) && !dialectic.contains(f)
                && !excluded_judgments.contains_key(f)
            {
                dialectic.insert(f.to_string());
                grew = true;
            }
        }
        if !grew {
            break;
        }
    }

    // premise evaluation for every dialectic judgment, cached per manifest
    let mut pcache = if obs_unbound {
        PremiseCache::captured(objs, &[])
    } else {
        match (view, sel_commit) {
            (EvalView::Live(l), Some(c)) => PremiseCache::at_commit(l, objs, c),
            (EvalView::Live(_), None) => PremiseCache::captured(objs, &[]),
            (EvalView::Cut { observations, .. }, _) => {
                PremiseCache::captured(objs, observations)
            }
        }
    };
    let mut prem_of: HashMap<String, PremiseStatus> = HashMap::new();
    for oid in &dialectic {
        let mid = objs.get(oid).and_then(|(_, p)| p.get("premises"));
        let st = pcache.status(mid);
        prem_of.insert(oid.clone(), st);
    }
    // SC-1: judgment applicability at this cut. Outside removes the
    // judgment from the result set; Unknown cannot prove applicability
    // so it stays out of the graph but propagates uncertainty (same
    // channel as Unknown premises). Live queries re-observe premise
    // keys (scope attributes share the Observation key space); fixed
    // cuts replay the query context's captured observations.
    let scope_obs: Vec<Value> = if obs_unbound {
        Vec::new()
    } else {
        match (view, sel_commit) {
            (EvalView::Live(l), Some(c)) => {
                crate::premise::capture_observations_at_commit(l, &objs, c)
            }
            (EvalView::Live(_), None) => Vec::new(),
            (EvalView::Cut { observations, .. }, _) => observations.to_vec(),
        }
    };
    // VS-3/Qualifies: a confirmed Qualifies edge whose guard Matches adds
    // its condition Scope's conditions to the target's effective scope
    // (logical AND). Match -> restriction applies; Outside -> inert;
    // Unknown -> compare with/without and propagate Unknown only when
    // the outcome would differ. The restriction survives the source's
    // defeat — it is removed only by revising the target judgment.
    let mut qual_extra: HashMap<String, Vec<Value>> = HashMap::new();
    let mut qual_pending: HashMap<String, Vec<Value>> = HashMap::new();
    for (eid, (rt, p)) in objs.iter_ordered() {
        if rt != "Qualifies" || !valid_edges.contains(eid) {
            continue;
        }
        let dst = match s(p, "to") {
            Some(d) if dialectic.contains(d) => d.to_string(),
            _ => continue,
        };
        if guard_eval(p.get("confirmation"), &scope_obs) != "Match" {
            continue;
        }
        let cond_scope = p.get("condition");
        match eval_scope(cond_scope, &scope_obs) {
            "Match" => {
                let conds = cond_scope
                    .and_then(|c| c.get("conditions"))
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                qual_extra.entry(dst).or_default().extend(conds);
            }
            "Unknown" => {
                let conds = cond_scope
                    .and_then(|c| c.get("conditions"))
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                qual_pending.entry(dst).or_default().extend(conds);
            }
            _ => {}
        }
    }
    let effective_scope = |oid: &str| -> &'static str {
        let own = objs.get(oid).and_then(|(_, p)| p.get("scope"));
        let declared = own
            .map(|sc| sc.get("state").and_then(Value::as_str) == Some("Declared"))
            .unwrap_or(false);
        if !declared {
            return "Unknown";
        }
        let mut conds: Vec<Value> = own
            .and_then(|sc| sc.get("conditions"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        if let Some(extra) = qual_extra.get(oid) {
            conds.extend(extra.iter().cloned());
        }
        let r0 = eval_scope(
            Some(&json!({"state": "Declared", "conditions": conds})),
            &scope_obs,
        );
        if let Some(pending) = qual_pending.get(oid) {
            let mut conds2 = conds.clone();
            conds2.extend(pending.iter().cloned());
            let r1 = eval_scope(
                Some(&json!({"state": "Declared", "conditions": conds2})),
                &scope_obs,
            );
            if r1 != r0 {
                return "Unknown";
            }
        }
        r0
    };
    let scope_of: HashMap<String, &'static str> = dialectic
        .iter()
        .map(|oid| (oid.clone(), effective_scope(oid)))
        .collect();
    let scope_out: HashSet<String> = scope_of
        .iter()
        .filter(|(_, s)| **s == "Outside")
        .map(|(o, _)| o.clone())
        .collect();
    let scope_unknown: HashSet<String> = scope_of
        .iter()
        .filter(|(_, s)| **s == "Unknown")
        .map(|(o, _)| o.clone())
        .collect();
    // only Fresh + in-scope judgments enter the attack graph;
    // Drifted/Missing/Unknown never enter the graph.
    let mut eligible: HashSet<String> = prem_of
        .iter()
        .filter(|(_, s)| **s == PremiseStatus::Fresh)
        .map(|(o, _)| o.clone())
        .collect();
    eligible = eligible
        .difference(&scope_out)
        .filter(|o| !scope_unknown.contains(*o))
        .cloned()
        .collect();
    let mut uncertain: HashSet<String> = prem_of
        .iter()
        .filter(|(_, s)| **s == PremiseStatus::Unknown)
        .map(|(o, _)| o.clone())
        .collect();
    uncertain.extend(scope_unknown.iter().cloned());

    // PL-1: scoped supersedes — a confirmed successor's
    // replacement_scope evaluated at this cut excludes the predecessor
    // from the attack graph only where it matches. Outside keeps the
    // predecessor; Unknown propagates uncertainty. A Drifted successor
    // never auto-restores the predecessor.
    let mut superseded_by: HashMap<String, String> = HashMap::new();
    let mut sorted_dialectic: Vec<String> = dialectic.iter().cloned().collect();
    sorted_dialectic.sort();
    for oid in &sorted_dialectic {
        let sups = objs
            .get(oid)
            .and_then(|(_, p)| p.get("supersedes"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        for sup in &sups {
            let pred = sup.get("predecessor").and_then(Value::as_str);
            let pred = match pred {
                Some(p) if dialectic.contains(p) => p,
                _ => continue,
            };
            match eval_scope(sup.get("replacement_scope"), &scope_obs) {
                "Match" => {
                    superseded_by.insert(pred.to_string(), oid.clone());
                    eligible.remove(pred);
                }
                "Unknown" => {
                    uncertain.insert(pred.to_string());
                }
                _ => {}
            }
        }
    }
    for p in superseded_by.keys() {
        eligible.remove(p);
    }

    // ProposalTrace provenance (parity with cli.py, N2-R23): a
    // disposition's attempt may live on the Proposal itself (explicit
    // publish-time binding, `Proposal.attempt`) or on AttemptResult
    // records that reference it. Publish ORDER cannot identify the
    // origin, so without the explicit binding only a SINGLE distinct
    // referencing attempt resolves; multiple candidates report no
    // attempt rather than guessing.
    let mut prop_attempts: HashMap<String, HashSet<String>> = HashMap::new();
    let mut attempt_evidence: HashMap<String, HashSet<String>> = HashMap::new();
    let mut attempt_objs: HashMap<String, &Value> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "AttemptResult" {
            if let (Some(proposal), Some(attempt)) = (
                p.get("proposal").and_then(Value::as_str),
                p.get("attempt").and_then(Value::as_str),
            ) {
                prop_attempts
                    .entry(proposal.to_string())
                    .or_default()
                    .insert(attempt.to_string());
            }
            if let (Some(evidence), Some(attempt)) = (
                p.get("evidence").and_then(Value::as_str),
                p.get("attempt").and_then(Value::as_str),
            ) {
                attempt_evidence
                    .entry(attempt.to_string())
                    .or_default()
                    .insert(evidence.to_string());
            }
        } else if rt == "Attempt" {
            attempt_objs.insert(oid.clone(), p);
        }
    }
    let prop_attempt: HashMap<String, String> = prop_attempts
        .iter()
        .filter(|(_, ands)| ands.len() == 1)
        .map(|(pid, ands)| (pid.clone(), ands.iter().next().unwrap().clone()))
        .collect();

    // out_judgments
    let mut out_judgments: Vec<Value> = Vec::new();
    let payload_of: HashMap<String, Value> =
        judgments.iter().map(|(j, p)| (j.clone(), p.clone())).collect();
    for (jid, j) in &judgments {
        let mut disps = Vec::new();
        for d in j.get("dispositions").and_then(Value::as_array).cloned().unwrap_or_default() {
            let pid = d.get("proposal").and_then(Value::as_str);
            let (mut proposer, mut summary, mut attempt) =
                (Value::Null, Value::Null, Value::Null);
            let (mut start_cut, mut disp_actor) = (Value::Null, Value::Null);
            let mut disp_evidence: Vec<String> = Vec::new();
            if let Some(pid) = pid {
                if let Some((_, pp)) = objs.get(pid) {
                    proposer = pp.get("proposer").cloned().unwrap_or(Value::Null);
                    attempt = pp.get("attempt").cloned().unwrap_or(Value::Null);
                    let raw = pp
                        .get("content")
                        .and_then(|c| c.get("text"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    summary = Value::String(strip_label_prefix(raw));
                }
            }
            if attempt.is_null() || attempt.as_str() == Some("") {
                if let Some(pid) = pid {
                    if let Some(a) = prop_attempt.get(pid) {
                        attempt = Value::String(a.clone());
                    }
                }
            }
            if let Some(aid) = attempt.as_str() {
                if let Some(ap) = attempt_objs.get(aid) {
                    start_cut = ap.get("start_cut").cloned().unwrap_or(Value::Null);
                    disp_actor = ap.get("actor").cloned().unwrap_or(Value::Null);
                    if let Some(set) = attempt_evidence.get(aid) {
                        let mut ev: Vec<String> = set.iter().cloned().collect();
                        ev.sort();
                        disp_evidence = ev;
                    }
                }
            }
            if start_cut.is_null() {
                if let Some(pid) = pid {
                    if let Some((_, pp)) = objs.get(pid) {
                        start_cut = pp.get("start_cut").cloned().unwrap_or(Value::Null);
                    }
                }
            }
            disps.push(json!({
                "label": label_of(&objs, pid),
                "proposal": pid,
                "proposer": proposer,
                "actor": if disp_actor.is_null() || disp_actor.as_str() == Some("") {
                    proposer.clone()
                } else {
                    disp_actor.clone()
                },
                "attempt": attempt,
                "start_cut": start_cut,
                "evidence": disp_evidence,
                "outcome": d.get("outcome").cloned().unwrap_or(Value::Null),
                "summary": summary,
                "reason": d.get("reason").and_then(|r| r.get("summary")).cloned().unwrap_or(Value::Null),
                "milestone": d.get("milestone").cloned().unwrap_or(Value::Null),
            }));
        }
        let mut evs = Vec::new();
        for eid in s_vec(j, "evidence") {
            if let Some((_, ep)) = objs.get(&eid) {
                evs.push(json!({
                    "evidence": eid,
                    "claim": ep.get("claim").and_then(|c| c.get("text")).cloned().unwrap_or(Value::Null),
                    "artifact": ep.get("artifact").cloned().unwrap_or(Value::Null),
                    "method": ep.get("method").cloned().unwrap_or(Value::Null),
                    "state": evidence_standing(view, objs, &eid),
                }));
            }
        }
        let aid = anchor_of_judgment.get(jid).cloned().unwrap_or_else(|| anchor_ids[0].0.clone());
        let snap = objs
            .get(&aid)
            .and_then(|(_, ap)| ap.get("snapshot").and_then(Value::as_str))
            .and_then(|sid| objs.get(sid))
            .map(|(_, sp)| sp.clone())
            .unwrap_or(Value::Null);
        let ext_placeholder = Value::Null; // filled below
        let _ = ext_placeholder;
        out_judgments.push(json!({
            "judgment": jid,
            "level": j.get("level").cloned().unwrap_or(Value::Null),
            "conclusion": j.get("conclusion").cloned().unwrap_or(Value::Null),
            "confirmed": valid_confirmed.contains(jid.as_str()),
            "confirmed_by": if valid_confirmed.contains(jid.as_str()) {
                j.get("confirmation")
                    .and_then(|c| c.get("principal"))
                    .cloned()
                    .unwrap_or(Value::Null)
            } else {
                Value::Null
            },
            "premise_status": pcache.status(j.get("premises")).as_str(),
            "scope": scope_of.get(jid).map(|s| json!(s)).unwrap_or(Value::Null),
            "superseded_by": superseded_by
                .get(jid)
                .cloned()
                .map(Value::String)
                .unwrap_or(Value::Null),
            "derived_from": j.get("derived_from").cloned().unwrap_or(json!([])),
            "decided_by": j.get("recorder").cloned().unwrap_or(Value::Null),
            "reason": j.get("reason").and_then(|r| r.get("summary")).cloned().unwrap_or(Value::Null),
            "dispositions": disps,
            "evidence": evs,
            "evaluation_cut": j.get("evaluation_cut").cloned().unwrap_or(Value::Null),
            "realization": {
                // Python: `snap.get("change") or anchor_change`
                "change": snap.get("change").filter(|c| !c.is_null())
                    .cloned().unwrap_or(Value::String(anchor_change.clone())),
                "commit": snap.get("commit").cloned().unwrap_or(Value::Null),
                "role": "Implement",
            },
        }));
    }

    let confirmed_ids: HashSet<String> = out_judgments
        .iter()
        .filter(|j| j.get("confirmed").and_then(Value::as_bool).unwrap_or(false))
        .filter_map(|j| j.get("judgment").and_then(Value::as_str).map(str::to_string))
        .collect();

    let extension = grounded_extension(&objs, &eligible, &scope_obs, Some(&valid_edges));
    // set extension field on out_judgments
    for j in out_judgments.iter_mut() {
        let jid = j.get("judgment").and_then(Value::as_str).unwrap_or("").to_string();
        if let Some(e) = extension.get(&jid) {
            j.as_object_mut().unwrap().insert("extension".into(), json!(e));
        } else if dialectic.contains(&jid) {
            j.as_object_mut().unwrap().insert("extension".into(), json!("unevaluated"));
        } else {
            j.as_object_mut().unwrap().insert("extension".into(), Value::Null);
        }
    }

    // detection premises through the same cache
    let mut conf_prem: HashMap<String, PremiseStatus> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Conflict"
            && conflict_parts(p)
                .map(|parts| parts.iter().any(|j| dialectic.contains(j)))
                .unwrap_or(false)
        {
            let st = pcache.status(p.get("detection_premises"));
            conf_prem.insert(oid.clone(), st);
        }
    }

    let (excluded, conflict_states) = conflict_selection(
        &objs, &dialectic, &extension, &eligible, &prem_of, &conf_prem,
        &scope_obs, Some(&valid_edges),
    );
    let display_states: HashMap<String, &ConflictState> = conflict_states
        .iter()
        .filter(|(_, st)| st.participants.iter().any(|p| confirmed_ids.contains(p)))
        .map(|(c, s)| (c.clone(), s))
        .collect();
    for j in out_judgments.iter_mut() {
        let jid = j.get("judgment").and_then(Value::as_str).unwrap_or("");
        if excluded.contains(jid) {
            j.as_object_mut().unwrap().insert("excluded_by_resolution".into(), json!(true));
        }
    }

    let mut out_conflicts: Vec<Value> = Vec::new();
    let mut hard_conflict = false;
    for (cid, st) in &display_states {
        let mut entry = json!({
            "conflict": cid,
            "kind": st.kind,
            "state": st.state,
            "resolved_by": st.resolved_by.clone(),
            "detection_premise_status": st.detection_premise_status,
        });
        let mut parts_sorted: Vec<String> = st.participants.iter().cloned().collect();
        parts_sorted.sort();
        entry.as_object_mut().unwrap().insert("participants".into(), json!(parts_sorted));
        if let Some((rj_id, sel)) = &st.resolution {
            if let Some((_, rjp)) = objs.get(rj_id) {
                entry.as_object_mut().unwrap().insert("resolution".into(), json!({
                    "judgment": rj_id,
                    "reason": rjp.get("reason").and_then(|r| r.get("summary")).cloned().unwrap_or(Value::Null),
                    "confirmed_by": rjp.get("confirmation").and_then(|c| c.get("principal")).cloned().unwrap_or(Value::Null),
                    "selected": sel,
                }));
            }
        }
        out_conflicts.push(entry);
        if st.state == "active" && st.kind != "GoalTradeoff" {
            hard_conflict = true;
        }
    }

    // verdicts over DISPLAY selection set only
    let display_selection: HashSet<String> = extension
        .iter()
        .filter(|(_, s)| **s == "in")
        .map(|(j, _)| j.clone())
        .filter(|j| !excluded.contains(j) && confirmed_ids.contains(j))
        .collect();
    let verdict_keys: HashSet<VerdictKey> = display_selection
        .iter()
        .filter_map(|j| payload_of.get(j))
        .map(verdict_key)
        .collect();

    let state: &str = if hard_conflict {
        "Conflict"
    } else if verdict_keys.is_empty() {
        "Unknown"
    } else if verdict_keys.len() > 1 {
        "Unknown"
    } else {
        let sel_confirmed: Vec<&Value> = out_judgments
            .iter()
            .filter(|j| {
                j.get("confirmed").and_then(Value::as_bool).unwrap_or(false)
                    && display_selection.contains(
                        j.get("judgment").and_then(Value::as_str).unwrap_or(""),
                    )
            })
            .collect();
        let pstatuses: HashSet<&str> = sel_confirmed
            .iter()
            .filter_map(|j| j.get("premise_status").and_then(Value::as_str))
            .collect();
        let pstatuses = if pstatuses.is_empty() {
            HashSet::from(["Unknown"])
        } else {
            pstatuses
        };
        if pstatuses.contains("Drifted") || pstatuses.contains("Missing") {
            "Drifted"
        } else if pstatuses.contains("Unknown") {
            "Unknown"
        } else {
            "Resolved"
        }
    };

    // conservative propagation: Unknown-premise judgments connected to
    // the dialectic graph may change the outcome — never claim Resolved
    let mut uncertain_edges: HashSet<String> = HashSet::new();
    for oid in &uncertain {
        for (eid, (rt, p)) in objs.iter_ordered() {
            if !valid_edges.contains(eid) {
                continue;
            }
            if rt == "Defeats" {
                if s(p, "from") == Some(oid.as_str()) || s(p, "to") == Some(oid.as_str()) {
                    uncertain_edges.insert(oid.clone());
                }
            } else if (rt == "Resolves" || rt == "AcknowledgesTension")
                && s(p, "from") == Some(oid.as_str())
                && s(p, "to").map(|t| conflict_states.contains_key(t)).unwrap_or(false)
            {
                uncertain_edges.insert(oid.clone());
            }
        }
    }
    let mut state = state.to_string();
    if state == "Resolved" && !uncertain_edges.is_empty() {
        state = "Unknown".into();
    }
    if state == "Resolved"
        && display_states.values().any(|st| st.state == "unknown")
    {
        state = "Unknown".into();
    }
    // SC-1/edge guards: an applicability or guard that cannot be
    // evaluated at this cut could change the outcome — never claim a
    // clean Resolved over that doubt
    let mut guard_unknown: HashSet<String> = HashSet::new();
    for (eid, (rt, p)) in objs.iter_ordered() {
        if !valid_edges.contains(eid)
            || !matches!(
            rt.as_str(),
            "Defeats" | "Resolves" | "AcknowledgesTension" | "Supports" | "Qualifies"
        ) {
            continue;
        }
        if guard_eval(p.get("confirmation"), &scope_obs) == "Unknown" {
            for ep in [s(p, "from"), s(p, "to")].into_iter().flatten() {
                if dialectic.contains(ep) {
                    guard_unknown.insert(ep.to_string());
                }
            }
        }
    }
    if state == "Resolved"
        && (!guard_unknown.is_empty()
            || scope_unknown.iter().any(|j| confirmed_ids.contains(j)))
    {
        state = "Unknown".into();
    }
    if version_unknown && state == "Resolved" {
        // the change's version at the cut's jj operation could not be
        // established — applicability is unproven, never a clean Resolved
        state = "Unknown".into();
    }
    if let Some(t) = &trace {
        if !t.restore_unknown.is_empty() && state == "Resolved" {
            // an undo destination on this lineage cannot name its
            // restore source — the restored version's provenance is
            // unknown (parity with cli.py)
            state = "Unknown".into();
        }
    }
    if state == "Resolved" {
        if let Some(t) = &trace {
            // N2-R6: a CONFIRMED judgment realized only on anchors
            // whose provenance is unproven could have entered the
            // conclusion had the mapping been confirmed — never claim
            // a clean Resolved over that doubt. Exclusions on dead
            // (undone) or retracted links are definitive and do not
            // downgrade; mere unproven anchors without judgments do
            // not either (parity with cli.py).
            let ineligible: HashSet<&str> = t
                .dead
                .iter()
                .chain(t.unproven.iter())
                .map(|s| s.as_str())
                .collect();
            'outer: for (jid, reason) in &excluded_judgments {
                if reason == "link-retracted"
                    || !valid_confirmed.contains(jid.as_str())
                {
                    continue;
                }
                let live: Vec<&str> = all_links
                    .get(jid)
                    .map(|lps| {
                        lps.iter()
                            .filter(|(_, ret)| !ret)
                            .map(|(la, _)| la.as_str())
                            .collect()
                    })
                    .unwrap_or_default();
                if !live.is_empty()
                    && live.iter().all(|la| ineligible.contains(*la))
                    && live.iter().any(|la| t.unproven.contains(*la))
                {
                    state = "Unknown".into();
                    break 'outer;
                }
            }
        }
    }

    // CA-3: rewrite provenance for this change's anchors — RewriteRecords
    // whose sources or destinations touch the target's anchor set.
    // Judgments anchored on a rewrite destination carry inherited code
    // provenance; the distinction is reported per judgment.
    let mut rewrites: Vec<Value> = Vec::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "RewriteRecord" {
            continue;
        }
        let srcs: HashSet<String> = s_vec(p, "sources").into_iter().collect();
        let dsts: HashSet<String> = s_vec(p, "destinations").into_iter().collect();
        let touches = srcs.iter().chain(dsts.iter()).any(|a| anchor_set.contains(a.as_str()));
        if !touches {
            continue;
        }
        let mut src_sorted: Vec<String> = srcs.iter().cloned().collect();
        let mut dst_sorted: Vec<String> = dsts.iter().cloned().collect();
        src_sorted.sort();
        dst_sorted.sort();
        rewrites.push(json!({
            "record": oid,
            "kind": p.get("kind").cloned().unwrap_or(Value::Null),
            "before": p.get("before").cloned().unwrap_or(Value::Null),
            "after": p.get("after").cloned().unwrap_or(Value::Null),
            "sources": src_sorted,
            "destinations": dst_sorted,
            "provenance": p.get("provenance").cloned().unwrap_or(Value::Null),
        }));
    }
    rewrites.sort_by(|a, b| {
        a.get("record").and_then(Value::as_str).unwrap_or("")
            .cmp(b.get("record").and_then(Value::as_str).unwrap_or(""))
    });
    for j in out_judgments.iter_mut() {
        let jid = j.get("judgment").and_then(Value::as_str).unwrap_or("").to_string();
        let aid = anchor_of_judgment
            .get(&jid)
            .cloned()
            .unwrap_or_else(|| anchor_ids[0].0.clone());
        if let Some(real) = j.get_mut("realization").and_then(Value::as_object_mut) {
            real.insert("anchor".into(), Value::String(aid.clone()));
            // link-level provenance: every visible link with its class
            // and, for inherited links, the rewrite records on the
            // path taken — parity with cli.py
            let mut jl: Vec<(String, String)> =
                links_of_judgment.get(&jid).cloned().unwrap_or_default();
            jl.sort();
            let mut jlinks: Vec<Value> = Vec::new();
            for (loid, la) in &jl {
                let mut entry = json!({
                    "link": loid,
                    "anchor": la,
                    "class": match &trace {
                        Some(t) => {
                            if t.same_version.contains(la.as_str()) {
                                "direct"
                            } else {
                                "inherited"
                            }
                        }
                        None => "direct",
                    },
                });
                if let Some(t) = &trace {
                    if let Some(via) = t.inherited.get(la.as_str()) {
                        entry.as_object_mut().unwrap()
                            .insert("via".into(), json!(via));
                    }
                }
                jlinks.push(entry);
            }
            real.insert("links".into(), json!(jlinks));
            // via_rewrite is derived from the per-link output itself —
            // parity with cli.py
            real.insert(
                "via_rewrite".into(),
                Value::Bool(jlinks.iter().any(|l| {
                    l.get("class").and_then(Value::as_str) == Some("inherited")
                        && l.get("via")
                            .and_then(Value::as_array)
                            .map(|v| !v.is_empty())
                            .unwrap_or(false)
                })),
            );
        }
    }

    // CA-4: code conflicts observed at this change's anchors, with their
    // resolutions (chosen sides / combined result / resolution judgment).
    let mut code_conflicts: Vec<Value> = Vec::new();
    let mut conflict_oids: Vec<String> = Vec::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "CodeConflict"
            && p.get("anchor")
                .and_then(Value::as_str)
                .map(|a| anchor_set.contains(a))
                .unwrap_or(false)
        {
            conflict_oids.push(oid.clone());
        }
    }
    conflict_oids.sort();
    for coid in conflict_oids {
        let (_, cp) = objs.get(&coid).unwrap();
        let mut resolutions: Vec<(String, Value)> = Vec::new();
        for (rid_, (rt2, rp)) in objs.iter_ordered() {
            if rt2 != "CodeResolution" || s(rp, "conflict") != Some(coid.as_str()) {
                continue;
            }
            let reason = rp
                .get("judgment")
                .and_then(Value::as_str)
                .and_then(|j| objs.get(j))
                .and_then(|(_, jp)| jp.get("reason"))
                .and_then(|r| r.get("summary"))
                .cloned()
                .unwrap_or(Value::Null);
            resolutions.push((
                rid_.clone(),
                json!({
                    "record": rid_,
                    "judgment": rp.get("judgment").cloned().unwrap_or(Value::Null),
                    "result_anchor": rp.get("result_anchor").cloned().unwrap_or(Value::Null),
                    "chosen_sides": rp.get("chosen_sides").cloned().unwrap_or(Value::Array(vec![])),
                    "combined": rp.get("combined").cloned().unwrap_or(Value::Bool(false)),
                    "reason": reason,
                }),
            ));
        }
        resolutions.sort_by(|a, b| a.0.cmp(&b.0));
        let sides: Vec<Value> = cp
            .get("sides")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
            .iter()
            .map(|sd| {
                json!({
                    "label": sd.get("label").cloned().unwrap_or(Value::Null),
                    "object": sd.get("object").cloned().unwrap_or(Value::Null),
                    "missing_reason": sd.get("missing_reason").cloned().unwrap_or(Value::Null),
                })
            })
            .collect();
        code_conflicts.push(json!({
            "conflict": coid,
            "path": cp.get("path").cloned().unwrap_or(Value::Null),
            "anchor": cp.get("anchor").cloned().unwrap_or(Value::Null),
            "sides": sides,
            "resolutions": resolutions.into_iter().map(|(_, v)| v).collect::<Vec<_>>(),
        }));
    }

    // Python preserves RealizationLink iteration order — no sorting.

    // VS-5/VO-2: verification summary over the same fixed view. The
    // obligation's code version is the target change's newest visible
    // anchor's realized commit. An unknown version supplies NO commit —
    // commit-bound verification results cannot be claimed for a version
    // that was never established (M1).
    let target_commit = if version_unknown {
        None
    } else {
        anchor_ids
            .first()
            .and_then(|(aid, _)| objs.get(aid))
            .and_then(|(_, p)| s(p, "snapshot"))
            .and_then(|sid| objs.get(sid))
            .and_then(|(_, sp)| s(sp, "commit"))
            .map(str::to_string)
    };
    let verification = verification_summary(
        view,
        objs,
        &scope_obs,
        &anchor_change,
        target_commit.as_deref(),
    );

    // N2: realization trace — direct vs inherited links, traversed
    // rewrite records, and missing diagnostics (parity with cli.py).
    let realization_trace_json = match &trace {
        Some(t) => {
            let mut direct: Vec<String> = link_class
                .iter()
                .filter(|(_, c)| **c == "direct")
                .map(|(o, _)| o.clone())
                .collect();
            direct.sort();
            let mut inherited: Vec<String> = link_class
                .iter()
                .filter(|(_, c)| **c == "inherited")
                .map(|(o, _)| o.clone())
                .collect();
            inherited.sort();
            let mut recs: Vec<String> = t.records.iter().cloned().collect();
            recs.sort();
            let mut splits: Vec<String> = t.origin_splits.iter().cloned().collect();
            splits.sort();
            // judgments kept out of the conclusion by provenance, with
            // their ids and exclusion reasons preserved (parity with
            // cli.py)
            let mut excl: Vec<(&String, &String)> =
                excluded_judgments.iter().collect();
            excl.sort();
            let excluded_list: Vec<Value> = excl
                .into_iter()
                .map(|(jid, reason)| {
                    json!({"judgment": jid, "reason": reason})
                })
                .collect();
            json!({
                "anchor": anchor_ids[0].0,
                "direct": direct,
                "inherited": inherited,
                "rewrites": recs,
                "origin_splits": splits,
                "missing": t.missing,
                "excluded": excluded_list,
            })
        }
        None => json!({
            "anchor": anchor_ids[0].0,
            "direct": [],
            "inherited": [],
            "rewrites": [],
            "origin_splits": [],
            "excluded": [],
            "missing": [{
                "code": "version-unknown",
                "detail": "the change's version could not be established; no provenance path was traced",
                "related": [anchor_ids[0].0],
            }],
        }),
    };

    let mut result = json!({
        "target": {"kind": "change", "change_id": anchor_change},
        "decision": {"state": state, "judgments": out_judgments},
        "conflicts": out_conflicts,
        "rewrites": rewrites,
        "realization_trace": realization_trace_json,
        "code_conflicts": code_conflicts,
        "verification": verification,
    });
    if version_unknown {
        result["anchor_version"] = json!("unknown");
    }
    Ok((result, scope_obs, anchor_ids[0].0.clone()))
}

/// Live query: observe is the caller's job (run_why syncs first); the
/// derivation runs at the post-sync head with live artifact/premise
/// observation.
pub fn cmd_why(ledger: &Ledger, target: &str) -> Result<Value, LedgerError> {
    cmd_why_cmp(ledger, target, None, None, false)
}

/// Live query with optional PM-2 comparison against an earlier CutRef.
/// `observed` carries the (change, commit, operation, anchor, snapshot)
/// coordinates the pre-query jj sync pinned (N1): the anchor is
/// validated against the pinned object set and THAT version is
/// evaluated.
pub fn cmd_why_cmp(
    ledger: &Ledger,
    target: &str,
    compare_from: Option<&str>,
    observed: Option<&ObservedAnchor>,
    version_unknown: bool,
) -> Result<Value, LedgerError> {
    // N1: pin the head read — the reported cut.ledger_revision and the
    // evaluated object set must come from ONE head observation, or a
    // concurrent publish between the two reads would mix revisions.
    let query_revision = ledger.current_head()?;
    let objs = ledger.visible_objects(query_revision.as_deref())?;
    let view = EvalView::Live(ledger);
    // N2-R3: publish ancestry for the restore-source check — records
    // only, pinned to the same query revision as `objs`.
    let revs = match &query_revision {
        Some(rid) => ledger.revision_chain(rid)?,
        None => Vec::new(),
    };
    let (mut out, aobs, _sel_anchor) = derive(
        ledger, &objs, &view, target, observed, None, version_unknown, &revs,
    )?;
    if let Some(o) = out.as_object_mut() {
        // insert cut first for readability; object order is not contractual
        let mut m = serde_json::Map::new();
        m.insert("cut".into(), json!({"ledger_revision": query_revision}));
        for (k, v) in o.iter() {
            m.insert(k.clone(), v.clone());
        }
        *o = m;
    }
    if let Some(cf) = compare_from {
        let (bobjs, bobs, binv, bcut, _, _, _) = load_cut(ledger, cf)?;
        let after_cut = json!({"ledger_revision": query_revision});
        out["impact"] = trace_impact(
            &objs, &aobs, &bobs, &bobjs, &bcut, &after_cut,
            &binv, &Value::Array(vec![]),
        );
    }
    Ok(out)
}

// --- PM-2 impact analysis ---

fn scope_keys(node: &Value, out: &mut HashSet<String>) {
    match node {
        Value::Object(m) => {
            if let Some(Value::Array(conds)) = m.get("conditions") {
                for c in conds {
                    if let Some(k) = c.get("key").and_then(Value::as_str) {
                        out.insert(k.to_string());
                    }
                }
            }
            for v in m.values() {
                scope_keys(v, out);
            }
        }
        Value::Array(items) => {
            for v in items {
                scope_keys(v, out);
            }
        }
        _ => {}
    }
}

fn ref_kind(rt: &str, path: &[String]) -> &'static str {
    let last = path.last().map(String::as_str).unwrap_or("");
    if matches!(rt, "Defeats" | "Resolves" | "AcknowledgesTension" | "Supports" | "Qualifies")
        && matches!(last, "from" | "to" | "selected")
    {
        return "Dialectic";
    }
    if rt == "Judgment" && path.iter().any(|p| p == "supersedes") && last == "predecessor" {
        return "Supersession";
    }
    if rt == "Conflict" && last == "participants" {
        return "ConflictParticipation";
    }
    "Reference"
}

/// cli._build_ref_graph: undirected reference graph. Every string value
/// equal to a visible ObjectId is a reference; adjacency entries are
/// (neighbor, step_kind, record_oid) sorted deterministically.
fn build_ref_graph(
    objs: &VisibleObjects,
) -> HashMap<String, Vec<(String, String, String)>> {
    let mut adj: HashMap<String, Vec<(String, String, String)>> = HashMap::new();
    for oid in objs.map.keys() {
        adj.insert(oid.clone(), Vec::new());
    }
    fn walk(
        node: &Value,
        path: &mut Vec<String>,
        rt: &str,
        owner: &str,
        objs: &VisibleObjects,
        adj: &mut HashMap<String, Vec<(String, String, String)>>,
    ) {
        match node {
            Value::String(v) => {
                if v != owner && objs.map.contains_key(v.as_str()) {
                    let kind = ref_kind(rt, path).to_string();
                    adj.get_mut(v.as_str())
                        .unwrap()
                        .push((owner.to_string(), kind.clone(), owner.to_string()));
                    adj.get_mut(owner)
                        .unwrap()
                        .push((v.clone(), kind, owner.to_string()));
                }
            }
            Value::Object(m) => {
                for (k, v) in m {
                    path.push(k.clone());
                    walk(v, path, rt, owner, objs, adj);
                    path.pop();
                }
            }
            Value::Array(items) => {
                for v in items {
                    path.push("[]".to_string());
                    walk(v, path, rt, owner, objs, adj);
                    path.pop();
                }
            }
            _ => {}
        }
    }
    for (oid, (rt, p)) in objs.iter_ordered() {
        let mut path = Vec::new();
        walk(p, &mut path, rt, oid, objs, &mut adj);
    }
    for nb in adj.values_mut() {
        nb.sort();
        nb.dedup();
    }
    adj
}

fn obs_map(obs: &[Value]) -> HashMap<String, Value> {
    let mut m = HashMap::new();
    for o in obs {
        if let Some(k) = o.get("key").and_then(Value::as_str) {
            m.insert(k.to_string(), o.clone());
        }
    }
    m
}

fn obs_sig(o: &Value) -> String {
    crate::canon::py_json_dumps(&json!({
        "value": o.get("value").cloned().unwrap_or(Value::Null),
        "unknown_reason": o.get("unknown_reason").cloned().unwrap_or(Value::Null),
    }))
}

fn obs_truthy_unknown(o: &Value) -> bool {
    o.get("unknown_reason")
        .map(|v| !py_falsy(v))
        .unwrap_or(false)
}

fn obs_has_value(o: &Value) -> bool {
    o.as_object()
        .map(|m| m.contains_key("value"))
        .unwrap_or(false)
}

/// cli._trace_impact: PM-2 — diff two cuts' captured observations and
/// visible Requirement versions, then BFS reference paths from each
/// changed cause to affected judgments. Fixed views only.
#[allow(clippy::too_many_arguments)]
pub fn trace_impact(
    after_objs: &VisibleObjects,
    after_obs: &[Value],
    before_obs: &[Value],
    before_objs: &VisibleObjects,
    before_cut: &Value,
    after_cut: &Value,
    before_inv: &Value,
    after_inv: &Value,
) -> Value {
    let bmap = obs_map(before_obs);
    let amap = obs_map(after_obs);
    let mut keys: Vec<String> = bmap.keys().chain(amap.keys()).cloned().collect();
    keys.sort();
    keys.dedup();

    let mut manifest_keys: HashMap<String, HashSet<String>> = HashMap::new();
    let mut scope_key_objs: HashMap<String, Vec<String>> = HashMap::new();
    for (oid, (rt, p)) in after_objs.iter_ordered() {
        if rt == "PremiseManifest" {
            let ks: HashSet<String> = p
                .get("entries")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|e| e.get("key").and_then(Value::as_str))
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default();
            manifest_keys.insert(oid.clone(), ks);
        }
        let mut sk = HashSet::new();
        scope_keys(p, &mut sk);
        for k in sk {
            scope_key_objs.entry(k).or_default().push(oid.clone());
        }
    }
    for v in scope_key_objs.values_mut() {
        v.sort();
    }

    let mut causes: Vec<Value> = Vec::new();
    let mut seeds: Vec<Vec<String>> = Vec::new();
    for k in &keys {
        let bo = bmap.get(k);
        let ao = amap.get(k);
        if let (Some(b), Some(a)) = (bo, ao) {
            if obs_sig(b) == obs_sig(a) {
                continue;
            }
        }
        let side_unknown = |o: Option<&Value>| -> bool {
            match o {
                None => true,
                Some(o) => !obs_has_value(o) || obs_truthy_unknown(o),
            }
        };
        let comp = if side_unknown(bo) || side_unknown(ao) {
            "Unknown"
        } else {
            "Changed"
        };
        let is_premise = manifest_keys.values().any(|mks| mks.contains(k));
        let hash = |o: Option<&Value>| -> Value {
            o.map(|o| Value::String(crate::canon::artifact_hash(obs_sig(o).as_bytes())))
                .unwrap_or(Value::Null)
        };
        causes.push(json!({
            "kind": if is_premise { "Premise" } else { "ScopeAttribute" },
            "key": k,
            "comparison": comp,
            "before": hash(bo),
            "after": hash(ao),
        }));
        let mut sd: HashSet<String> = HashSet::new();
        for (mid, mks) in &manifest_keys {
            if mks.contains(k) {
                sd.insert(mid.clone());
            }
        }
        if let Some(v) = scope_key_objs.get(k) {
            for o in v {
                sd.insert(o.clone());
            }
        }
        let mut sd: Vec<String> = sd.into_iter().collect();
        sd.sort();
        seeds.push(sd);
    }

    // Requirement versions visible on exactly one side
    let breq: HashSet<String> = before_objs
        .iter_ordered()
        .filter(|(_, (rt, _))| rt == "Requirement")
        .map(|(o, _)| o.clone())
        .collect();
    let areq: HashSet<String> = after_objs
        .iter_ordered()
        .filter(|(_, (rt, _))| rt == "Requirement")
        .map(|(o, _)| o.clone())
        .collect();
    let mut req_diff: Vec<String> = breq.symmetric_difference(&areq).cloned().collect();
    req_diff.sort();
    for oid in req_diff {
        causes.push(json!({
            "kind": "RequirementVersion",
            "key": oid,
            "comparison": "Changed",
            "before": if breq.contains(&oid) { json!(oid) } else { Value::Null },
            "after": if areq.contains(&oid) { json!(oid) } else { Value::Null },
        }));
        seeds.push(vec![oid]);
    }

    let adj = build_ref_graph(after_objs);
    let mut candidates: Vec<Value> = Vec::new();
    for (ci, cause) in causes.iter().enumerate() {
        // multi-source BFS; neighbors pre-sorted -> deterministic shortest
        let mut dist: HashMap<String, (Vec<Value>, String)> = HashMap::new();
        let mut queue: Vec<String> = Vec::new();
        for s in &seeds[ci] {
            if after_objs.get(s).is_some() && !dist.contains_key(s) {
                dist.insert(s.clone(), (Vec::new(), s.clone()));
                queue.push(s.clone());
            }
        }
        queue.sort();
        let mut head = 0;
        while head < queue.len() {
            let cur = queue[head].clone();
            head += 1;
            let (steps, seed) = dist.get(&cur).cloned().unwrap();
            if let Some(nbs) = adj.get(&cur) {
                for (nb, kind, rec) in nbs {
                    if dist.contains_key(nb) {
                        continue;
                    }
                    let mut ns = steps.clone();
                    ns.push(json!({
                        "kind": kind, "from_id": cur, "to_id": nb,
                        "record": rec,
                    }));
                    dist.insert(nb.clone(), (ns, seed.clone()));
                    queue.push(nb.clone());
                }
            }
        }
        for (oid, (rt, _)) in after_objs.iter_ordered() {
            if rt != "Judgment" {
                continue;
            }
            if let Some((steps, seed)) = dist.get(oid) {
                candidates.push(json!({
                    "judgment": oid,
                    "cause": cause,
                    "seed": seed,
                    "path": steps,
                }));
            }
        }
    }
    candidates.sort_by(|a, b| {
        let ka = (
            s(a.get("cause").unwrap_or(&Value::Null), "kind").unwrap_or("").to_string(),
            s(a.get("cause").unwrap_or(&Value::Null), "key").unwrap_or("").to_string(),
            s(a, "judgment").unwrap_or("").to_string(),
        );
        let kb = (
            s(b.get("cause").unwrap_or(&Value::Null), "kind").unwrap_or("").to_string(),
            s(b.get("cause").unwrap_or(&Value::Null), "key").unwrap_or("").to_string(),
            s(b, "judgment").unwrap_or("").to_string(),
        );
        ka.cmp(&kb)
    });
    let missing = if crate::canon::py_json_dumps(before_inv)
        != crate::canon::py_json_dumps(after_inv)
    {
        vec![json!({
            "code": "inventory-impact-unmodeled",
            "detail": "inventory binding diffs are not linked to judgments in v0",
            "related": [],
        })]
    } else {
        Vec::new()
    };
    json!({
        "before": before_cut,
        "after": after_cut,
        "candidates": candidates,
        "missing": missing,
    })
}

/// Load + validate a CutRef JSON: closed visible set, captured
/// observations, inventory, evidence inputs (shared by --cut and
/// --compare-from).
fn load_cut(
    ledger: &Ledger,
    cut_path: &str,
) -> Result<
    (
        VisibleObjects,
        Vec<Value>,
        Value,
        Value,
        String,
        Vec<Value>,
        Option<String>,
    ),
    LedgerError,
> {
    let text = std::fs::read_to_string(cut_path)
        .map_err(|e| LedgerError(format!("cannot read cut {cut_path:?}: {e}")))?;
    let cut: Value = serde_json::from_str(&text)
        .map_err(|e| LedgerError(format!("bad cut JSON in {cut_path:?}: {e}")))?;
    let cobj = cut
        .as_object()
        .ok_or_else(|| LedgerError("cut must be a JSON object".to_string()))?;
    let coord = |k: &str| -> Result<String, LedgerError> {
        cobj.get(k)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .ok_or_else(|| LedgerError(format!("cut missing coordinate {k:?}")))
    };
    let ledger_rev = coord("ledger_revision")?;
    let operation = coord("operation")?;
    let context_id = coord("context")?;
    let ruleset_id = coord("ruleset")?;

    let objs = ledger
        .visible_objects(Some(&ledger_rev))
        .map_err(|e| LedgerError(format!("cut ledger_revision {ledger_rev:?}: {e}")))?;

    let (crt, ctx) = ledger
        .get_object(&context_id)
        .map_err(|e| LedgerError(format!("cut context {context_id:?}: {e}")))?;
    if crt != "ContextSnapshot" {
        return err(format!("cut context {context_id:?} is a {crt}, not ContextSnapshot"));
    }
    let ctx_str = |k: &str| ctx.get(k).and_then(Value::as_str).unwrap_or("");
    if ctx_str("as_of_revision") != ledger_rev {
        return err(format!(
            "cut inconsistent: context.as_of_revision={:?} != ledger_revision={ledger_rev:?}",
            ctx_str("as_of_revision")
        ));
    }
    if ctx_str("operation") != operation {
        return err(format!(
            "cut inconsistent: context.operation={:?} != operation={operation:?}",
            ctx_str("operation")
        ));
    }
    if ctx_str("ruleset") != ruleset_id {
        return err(format!(
            "cut inconsistent: context.ruleset={:?} != ruleset={ruleset_id:?}",
            ctx_str("ruleset")
        ));
    }
    match objs.get(&ruleset_id) {
        Some((rt, _)) if rt == "Ruleset" => {}
        _ => {
            return err(format!(
                "cut ruleset {ruleset_id:?} not visible at ledger_revision {ledger_rev:?}"
            ))
        }
    }
    let observations = ctx
        .get("observations")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let inventory = ctx.get("inventory").cloned().unwrap_or(Value::Array(vec![]));
    let mut ei_seen: HashSet<String> = HashSet::new();
    let mut evidence_inputs: Vec<Value> = Vec::new();
    let mut push_ei = |o: &Value| {
        let k = canon::py_json_dumps(o);
        if ei_seen.insert(k) {
            evidence_inputs.push(o.clone());
        }
    };
    for o in ctx
        .get("evidence_inputs")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        push_ei(&o);
    }
    for (_, (rt, cp)) in objs.iter_ordered() {
        if rt != "ContextSnapshot" {
            continue;
        }
        for o in cp
            .get("evidence_inputs")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
        {
            push_ei(&o);
        }
    }
    let observations_commit = ctx
        .get("observations_commit")
        .and_then(Value::as_str)
        .map(str::to_string);
    Ok((
        objs,
        observations,
        inventory,
        cut,
        ruleset_id,
        evidence_inputs,
        observations_commit,
    ))
}

/// Fixed-cut query (`why TARGET --cut PATH`): the CutRef's four
/// coordinates select a CLOSED visible set at ledger_revision; premise
/// and evidence evaluation replay the ContextSnapshot captured there.
/// No sync, no HEAD movement, no working-tree re-observation (PM-1).
/// `--compare-from PATH` adds a PM-2 impact report against an earlier cut.
pub fn cmd_why_cut(
    ledger: &Ledger,
    target: &str,
    cut_path: &str,
    compare_from: Option<&str>,
) -> Result<Value, LedgerError> {
    let (objs, observations, inventory, cut, ruleset_id, evidence_inputs, obs_commit_ctx) =
        load_cut(ledger, cut_path)?;
    let view = EvalView::Cut {
        observations: &observations,
        evidence_inputs: &evidence_inputs,
        ruleset: &ruleset_id,
        observations_commit: obs_commit_ctx.as_deref(),
    };
    // N1: fixed cuts resolve the primary anchor against the cut's own
    // jj operation — ledger order may surface an older-operation
    // anchor of the same change first.
    let cut_op = cut.get("operation").and_then(Value::as_str);
    // N2-R3: publish ancestry pinned to the CUT's ledger_revision —
    // objects published after the cut cannot serve as restore sources.
    let revs = match cut.get("ledger_revision").and_then(Value::as_str) {
        Some(rid) => ledger.revision_chain(rid)?,
        None => Vec::new(),
    };
    let (mut out, aobs, sel_anchor) = derive(
        ledger, &objs, &view, target, None, cut_op, false, &revs,
    )?;

    // deterministic order for fixed queries (VS-4: sets sort by id /
    // canonical bytes); the live path keeps realization order for compat
    if let Some(d) = out.get("decision").and_then(|d| d.get("judgments")).and_then(Value::as_array).cloned() {
        let mut js = d;
        js.sort_by(|a, b| {
            s(a, "judgment").unwrap_or("").cmp(s(b, "judgment").unwrap_or(""))
        });
        for j in js.iter_mut() {
            if let Some(disps) = j.get("dispositions").and_then(Value::as_array).cloned() {
                let mut ds = disps;
                ds.sort_by(|a, b| canon::py_json_dumps(a).cmp(&canon::py_json_dumps(b)));
                j.as_object_mut().unwrap().insert("dispositions".into(), Value::Array(ds));
            }
            if let Some(evs) = j.get("evidence").and_then(Value::as_array).cloned() {
                let mut es = evs;
                es.sort_by(|a, b| {
                    s(a, "evidence").unwrap_or("").cmp(s(b, "evidence").unwrap_or(""))
                });
                j.as_object_mut().unwrap().insert("evidence".into(), Value::Array(es));
            }
            if let Some(df) = j.get("derived_from").and_then(Value::as_array).cloned() {
                let mut v: Vec<String> =
                    df.iter().filter_map(Value::as_str).map(str::to_string).collect();
                v.sort();
                j.as_object_mut()
                    .unwrap()
                    .insert("derived_from".into(), json!(v));
            }
        }
        out["decision"]["judgments"] = Value::Array(js);
    }
    if let Some(cs) = out.get("conflicts").and_then(Value::as_array).cloned() {
        let mut cs = cs;
        cs.sort_by(|a, b| s(a, "conflict").unwrap_or("").cmp(s(b, "conflict").unwrap_or("")));
        for c in cs.iter_mut() {
            if let Some(ps) = c.get("participants").and_then(Value::as_array).cloned() {
                let mut v: Vec<String> =
                    ps.iter().filter_map(Value::as_str).map(str::to_string).collect();
                v.sort();
                c.as_object_mut().unwrap().insert("participants".into(), json!(v));
            }
        }
        out["conflicts"] = Value::Array(cs);
    }

    // live_availability: CURRENT artifact retrievability, reported
    // separately so it never enters the fixed derived equality (VS-4)
    let mut hashes: Vec<String> = Vec::new();
    if let Some(judgments) = out
        .get("decision")
        .and_then(|d| d.get("judgments"))
        .and_then(Value::as_array)
    {
        for j in judgments {
            for ev in j
                .get("evidence")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
            {
                let eid = match s(&ev, "evidence") {
                    Some(e) => e.to_string(),
                    None => continue,
                };
                if let Some((_, ep)) = objs.get(&eid) {
                    if let Some(a) = s(ep, "artifact") {
                        hashes.push(a.to_string());
                    }
                    if let Some(spec) = ep.get("replay_spec") {
                        for r in s_vec(spec, "closure") {
                            hashes.push(r);
                        }
                        if let Some(c) = s(spec, "criterion") {
                            hashes.push(c.to_string());
                        }
                    }
                }
            }
        }
    }
    hashes.sort();
    hashes.dedup();
    let live_availability: Vec<Value> = hashes
        .iter()
        .map(|h| {
            json!({
                "artifact": h,
                "state": if ledger.artifact_available(h) { "Available" } else { "Missing" },
            })
        })
        .collect();

    // PM-2: impact report only when --compare-from names an earlier cut
    if let Some(cf) = compare_from {
        let (bobjs, bobs, binv, bcut, _, _, _) = load_cut(ledger, cf)?;
        out["impact"] = trace_impact(
            &objs, &aobs, &bobs, &bobjs, &bcut, &cut, &binv, &inventory,
        );
    }

    // R10/R11: current external corroboration of the selected snapshot's
    // recorded tree — reported separately and NEVER part of the fixed
    // derived equality, so a cut stays readable after the underlying
    // git/jj objects disappear (PL-4). With no anchor selected at the
    // cut's operation (anchor_version unknown) there is nothing to
    // corroborate: report null/Unavailable — parity with cli.py.
    let version_unknown = out
        .get("anchor_version")
        .and_then(Value::as_str)
        == Some("unknown");
    let snapshot_corroboration = if version_unknown {
        json!({"snapshot": Value::Null, "state": "Unavailable"})
    } else {
        let snap_id = objs
            .get(sel_anchor.as_str())
            .and_then(|(_, ap)| ap.get("snapshot"))
            .and_then(Value::as_str);
        let state = snap_id
            .and_then(|sid| objs.get(sid))
            .filter(|(rt, _)| rt == "RealizationSnapshot")
            .map(|(_, sp)| jjinfo::tree_state(sp, &ledger.repo_root))
            .unwrap_or("Unavailable");
        json!({
            "snapshot": snap_id,
            "state": state,
        })
    };

    let mut m = serde_json::Map::new();
    m.insert("cut".into(), cut);
    for (k, v) in out.as_object().unwrap().iter() {
        m.insert(k.clone(), v.clone());
    }
    m.insert("live_availability".into(), Value::Array(live_availability));
    m.insert("snapshot_corroboration".into(), snapshot_corroboration);
    Ok(Value::Object(m))
}

// --- pub(crate) exports for cmds.rs ---

pub fn label_of_pub(objs: &VisibleObjects, pid: Option<&str>) -> Value {
    label_of(objs, pid)
}

pub fn verdict_key_pub(j: &Value) -> VerdictKey {
    verdict_key(j)
}

pub fn evidence_standing_pub(
    ledger: &Ledger,
    objs: &VisibleObjects,
    eid: &str,
) -> &'static str {
    evidence_standing(&EvalView::Live(ledger), objs, eid)
}

/// Commit realized by an evidence capsule's change-anchor target.
pub fn evidence_target_commit_pub(objs: &VisibleObjects, ep: &Value) -> Option<String> {
    evidence_target_commit(objs, ep)
}

/// String field accessor shared with cmds.rs.
pub(crate) fn s_opt<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    s(v, key)
}
