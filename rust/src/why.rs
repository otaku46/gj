//! `gj why` derivation — parity with cmd_why + dialectic helpers in
//! gj/cli.py. Read-only: no _sync_jj (the Python CLI auto-observes jj
//! before querying; callers compare at the same ledger head).

use crate::canon;
use crate::ledger::{Ledger, LedgerError, VisibleObjects};
use crate::premise::{PremiseCache, PremiseStatus};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

fn err<T>(msg: impl Into<String>) -> Result<T, LedgerError> {
    Err(LedgerError(msg.into()))
}

fn s<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

fn s_vec(v: &Value, key: &str) -> Vec<String> {
    v.get(key)
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default()
}

fn is_confirmed(p: &Value) -> bool {
    !p.get("confirmation").map(Value::is_null).unwrap_or(true)
}

// --- guards / grounded extension (VS-1) ---

fn py_falsy(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Bool(b) => !*b,
        Value::Number(n) => n.as_f64() == Some(0.0),
        Value::String(s) => s.is_empty(),
        Value::Array(a) => a.is_empty(),
        Value::Object(o) => o.is_empty(),
    }
}

fn unconditional_guard(confirmation: Option<&Value>) -> bool {
    let guard = confirmation
        .and_then(|c| c.get("guard"))
        .cloned()
        .unwrap_or(Value::Null);
    if s(&guard, "state") != Some("Declared") {
        return false;
    }
    // Python: `not (guard.get("conditions") or [])` — falsy passes
    match guard.get("conditions") {
        None => true,
        Some(c) => py_falsy(c),
    }
}

/// Dung grounded extension over confirmed Defeats attacks.
/// Returns oid -> "in" | "out" | "undecided" for `ids` only.
fn grounded_extension(
    objs: &VisibleObjects,
    ids: &HashSet<String>,
) -> HashMap<String, &'static str> {
    let mut attackers: HashMap<String, HashSet<String>> =
        ids.iter().map(|j| (j.clone(), HashSet::new())).collect();
    for (_, (rt, p)) in objs.iter_ordered() {
        if rt != "Defeats" {
            continue;
        }
        let (src, dst) = (s(p, "from"), s(p, "to"));
        if let (Some(src), Some(dst)) = (src, dst) {
            if ids.contains(src) && ids.contains(dst)
                && unconditional_guard(p.get("confirmation"))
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
        let parts: HashSet<String> = s_vec(p, "participants").into_iter().collect();
        if parts.is_empty() || parts.intersection(dialectic_ids).next().is_none() {
            continue;
        }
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
        let live: HashSet<String> = parts
            .iter()
            .filter(|j| matches!(extension.get(*j), Some(&"in") | Some(&"undecided")))
            .cloned()
            .collect();
        if live.is_empty() {
            continue;
        }
        if kind == "GoalTradeoff" {
            let acked = objs.iter_ordered().any(|(_, (rt2, pp))| {
                rt2 == "AcknowledgesTension"
                    && eligible.contains(s(pp, "from").unwrap_or(""))
                    && s(pp, "to") == Some(oid.as_str())
                    && extension.get(s(pp, "from").unwrap_or("")) == Some(&"in")
                    && unconditional_guard(pp.get("confirmation"))
            });
            st.state = if acked { "acknowledged" } else { "active" }.into();
            states.insert(oid.clone(), st);
            continue;
        }
        // resolution candidates for this conflict — key = sorted selected
        // ids so set equality is canonical (BTreeSet ordering)
        let mut selected_sets: HashMap<Vec<String>, Vec<String>> = HashMap::new();
        for (_, (rt2, rp)) in objs.iter_ordered() {
            if rt2 != "Resolves" || s(rp, "to") != Some(oid.as_str()) {
                continue;
            }
            let src = s(rp, "from").unwrap_or("");
            if extension.get(src) != Some(&"in")
                || !unconditional_guard(rp.get("confirmation"))
            {
                continue;
            }
            let sel: HashSet<String> = s_vec(rp, "selected").into_iter().collect();
            if !sel.is_empty()
                && sel.is_subset(&parts)
                && sel.iter().all(|j| extension.get(j) == Some(&"in"))
            {
                let mut sel_key: Vec<String> = sel.iter().cloned().collect();
                sel_key.sort();
                selected_sets.entry(sel_key).or_default().push(src.to_string());
            }
        }
        if selected_sets.len() == 1 {
            let (sel_key, mut srcs) = selected_sets.into_iter().next().unwrap();
            srcs.sort();
            let sel: HashSet<String> = sel_key.into_iter().collect();
            candidates.insert(oid.clone(), (sel, srcs));
        } else if selected_sets.len() > 1 {
            st.state = "active".into();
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

fn replay_closure_available(ledger: &Ledger, spec: &Value) -> bool {
    if !spec.is_object() {
        return false;
    }
    let mut refs: Vec<String> = s_vec(spec, "closure");
    if let Some(c) = s(spec, "criterion") {
        refs.push(c.to_string());
    }
    !refs.is_empty() && refs.iter().all(|r| ledger.artifact_available(r))
}

fn evidence_target_commit<'a>(objs: &'a VisibleObjects, ep: &Value) -> Option<String> {
    let anchor = ep.get("target").and_then(|t| t.get("anchor")).and_then(Value::as_str)?;
    let snap_id = objs.get(anchor)?.1.get("snapshot").and_then(Value::as_str)?;
    objs.get(snap_id)?.1.get("commit").and_then(Value::as_str).map(str::to_string)
}

fn attested(ledger: &Ledger, objs: &VisibleObjects, _ep: &Value, artifact: Option<&str>, events: &[(&String, &Value)]) -> bool {
    let ruleset_id = match ledger.latest_of("Ruleset") {
        Some(r) => r,
        None => return false,
    };
    let ruleset = match objs.get(&ruleset_id) {
        Some((rt, p)) if rt == "Ruleset" => p,
        _ => return false,
    };
    // principal -> allowed guarantee set
    let mut rules: HashMap<String, HashSet<String>> = HashMap::new();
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
            continue;
        };
        rules.insert(principal, set);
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
        let attestor = s(ap, "attestor").unwrap_or("");
        let guarantee = s(ap, "guarantee").unwrap_or("");
        match rules.get(attestor) {
            Some(allowed) if allowed.contains(guarantee) => {}
            _ => continue,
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
            // the verification must cite a visible Ruleset
            let rs_ok = s(vp, "ruleset")
                .and_then(|r| objs.get(r))
                .map(|(rt, _)| rt == "Ruleset")
                .unwrap_or(false);
            if rs_ok && s(vp, "attestation") == Some(aid) && verification_success(vp) {
                return true;
            }
        }
    }
    false
}

fn evidence_standing(ledger: &Ledger, objs: &VisibleObjects, eid: &str) -> &'static str {
    let ep = objs.get(eid).map(|(_, p)| p.clone()).unwrap_or(Value::Null);
    let artifact = s(&ep, "artifact").map(str::to_string);
    let events = evidence_events(objs, eid);
    let event_refs: Vec<(&String, &Value)> = events.iter().map(|(o, p)| (*o, *p)).collect();
    let lost: HashSet<Option<String>> = event_refs
        .iter()
        .filter(|(_, p)| s(p, "kind") == Some("ResourceUnavailable"))
        .map(|(_, p)| s(p, "unavailable_resource").map(str::to_string))
        .collect();

    let unavailable = !objs.map.contains_key(eid)
        || artifact.is_none()
        || !artifact.as_deref().map(|a| ledger.artifact_available(a)).unwrap_or(false)
        || lost.iter().any(|r| r.as_deref().map(|x| ACQUISITION_RESOURCES.contains(&x)).unwrap_or(false));

    let is_attested = attested(ledger, objs, &ep, artifact.as_deref(), &event_refs);

    let spec = ep.get("replay_spec").cloned().unwrap_or(Value::Null);
    let target_commit = evidence_target_commit(objs, &ep);
    let mut verified = false;
    for (_, vev) in &event_refs {
        if s(vev, "kind") != Some("VerificationRecorded") {
            continue;
        }
        let vid = match s(vev, "verification") {
            Some(v) => v,
            None => continue,
        };
        let vrp = match objs.get(vid) {
            Some((rt, p)) if rt == "VerificationRecord" => p,
            _ => continue,
        };
        let spec_crit = s(&spec, "criterion");
        let spec_env = s(&spec, "environment");
        let spec_run = s(&spec, "runner");
        if spec_crit.is_some()
            && s(vrp, "criterion") == spec_crit
            && spec_env.is_some()
            && s(vrp, "environment") == spec_env
            && spec_run.is_some()
            && s(vrp, "runner") == spec_run
            && target_commit.is_some()
            && s(vrp, "commit") == target_commit.as_deref()
        {
            verified = true;
            break;
        }
    }
    let replay_blocked = lost.iter().any(|r| {
        r.as_deref()
            .map(|x| REPLAY_RESOURCES.contains(&x))
            .unwrap_or(true) // None resource counts as blocking (lost & {None})
    }) || lost.contains(&None);
    let replayable = spec.is_object()
        && !replay_blocked
        && verified
        && replay_closure_available(ledger, &spec);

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

// --- cmd_why ---

pub fn cmd_why(ledger: &Ledger, target: &str) -> Result<Value, LedgerError> {
    let query_revision = ledger.current_head()?;
    let objs = ledger.visible_objects(None)?;

    // ChangeAnchors whose change id matches (full or prefix)
    let mut anchor_ids: Vec<(String, String)> = Vec::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "ChangeAnchor" {
            if let Some(change) = s(p, "change") {
                if change.starts_with(target) {
                    anchor_ids.push((oid.clone(), change.to_string()));
                }
            }
        }
    }
    if anchor_ids.is_empty() {
        return err(format!("no ChangeAnchor found for change {target:?}"));
    }
    let anchor_change = anchor_ids[0].1.clone();
    let anchor_set: HashSet<String> = anchor_ids.iter().map(|(o, _)| o.clone()).collect();

    // RealizationLinks -> Judgments across all matching anchors
    let mut judgments: Vec<(String, Value)> = Vec::new();
    let mut anchor_of_judgment: HashMap<String, String> = HashMap::new();
    for (_, (rt, p)) in objs.iter_ordered() {
        if rt != "RealizationLink" {
            continue;
        }
        let anchor = s(p, "anchor").unwrap_or("");
        if !anchor_set.contains(anchor) {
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
        judgments.push((jid.clone(), jpayload));
        anchor_of_judgment.insert(jid, anchor.to_string());
    }

    // dialectic fixpoint (see cli.py cmd_why)
    let display_confirmed: HashSet<String> = judgments
        .iter()
        .filter(|(_, p)| is_confirmed(p))
        .map(|(j, _)| j.clone())
        .collect();
    let all_confirmed: HashSet<String> = objs
        .iter_ordered()
        .filter(|(_, (rt, p))| rt == "Judgment" && is_confirmed(p))
        .map(|(o, _)| o.clone())
        .collect();
    let mut dialectic = display_confirmed.clone();
    loop {
        let mut grew = false;
        let touching: HashSet<String> = objs
            .iter_ordered()
            .filter(|(_, (rt, p))| {
                rt == "Conflict"
                    && s_vec(p, "participants")
                        .iter()
                        .any(|j| dialectic.contains(j))
            })
            .map(|(o, _)| o.clone())
            .collect();
        for cid in &touching {
            if let Some((_, cp)) = objs.get(cid) {
                for j in s_vec(cp, "participants") {
                    if all_confirmed.contains(&j) && !dialectic.contains(&j) {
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
                {
                    dialectic.insert(oid);
                    grew = true;
                }
            }
        }
        for (_, (rt, p)) in objs.iter_ordered() {
            if rt != "Defeats" {
                continue;
            }
            let f = s(p, "from").unwrap_or("");
            let t = s(p, "to").unwrap_or("");
            if dialectic.contains(f) && all_confirmed.contains(t) && !dialectic.contains(t) {
                dialectic.insert(t.to_string());
                grew = true;
            }
            if dialectic.contains(t) && all_confirmed.contains(f) && !dialectic.contains(f) {
                dialectic.insert(f.to_string());
                grew = true;
            }
        }
        if !grew {
            break;
        }
    }

    // premise evaluation for every dialectic judgment, cached per manifest
    let mut pcache = PremiseCache::new(ledger, &objs);
    let mut prem_of: HashMap<String, PremiseStatus> = HashMap::new();
    for oid in &dialectic {
        let mid = objs.get(oid).and_then(|(_, p)| p.get("premises"));
        let st = pcache.status(mid);
        prem_of.insert(oid.clone(), st);
    }
    let eligible: HashSet<String> = prem_of
        .iter()
        .filter(|(_, s)| **s == PremiseStatus::Fresh)
        .map(|(o, _)| o.clone())
        .collect();
    let uncertain: HashSet<String> = prem_of
        .iter()
        .filter(|(_, s)| **s == PremiseStatus::Unknown)
        .map(|(o, _)| o.clone())
        .collect();

    // out_judgments
    let mut out_judgments: Vec<Value> = Vec::new();
    let payload_of: HashMap<String, Value> =
        judgments.iter().map(|(j, p)| (j.clone(), p.clone())).collect();
    for (jid, j) in &judgments {
        let mut disps = Vec::new();
        for d in j.get("dispositions").and_then(Value::as_array).cloned().unwrap_or_default() {
            let pid = d.get("proposal").and_then(Value::as_str);
            let (mut proposer, mut summary) = (Value::Null, Value::Null);
            if let Some(pid) = pid {
                if let Some((_, pp)) = objs.get(pid) {
                    proposer = pp.get("proposer").cloned().unwrap_or(Value::Null);
                    let raw = pp
                        .get("content")
                        .and_then(|c| c.get("text"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    summary = Value::String(strip_label_prefix(raw));
                }
            }
            disps.push(json!({
                "label": label_of(&objs, pid),
                "proposal": pid,
                "proposer": proposer,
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
                    "state": evidence_standing(ledger, &objs, &eid),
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
            "confirmed": is_confirmed(j),
            "premise_status": pcache.status(j.get("premises")).as_str(),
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

    let extension = grounded_extension(&objs, &eligible);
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
            && s_vec(p, "participants").iter().any(|j| dialectic.contains(j))
        {
            let st = pcache.status(p.get("detection_premises"));
            conf_prem.insert(oid.clone(), st);
        }
    }

    let (excluded, conflict_states) = conflict_selection(
        &objs, &dialectic, &extension, &eligible, &prem_of, &conf_prem,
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
        for (_, (rt, p)) in objs.iter_ordered() {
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

    // Python preserves RealizationLink iteration order — no sorting.

    Ok(json!({
        "cut": {"ledger_revision": query_revision},
        "target": {"kind": "change", "change_id": anchor_change},
        "decision": {"state": state, "judgments": out_judgments},
        "conflicts": out_conflicts,
    }))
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
    evidence_standing(ledger, objs, eid)
}
