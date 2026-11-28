//! Record construction — parity with gj/records.py `mk` and helpers.
//! Payload keys/optionality follow the Surv IR `fields` tables; omitted
//! optionals stay absent, arrays default to [].

use crate::canon;
use serde_json::{Map, Value};
use std::collections::HashMap;

pub const SCHEMA_VERSION: i64 = 1;

/// The ONE supported replay contract/runner pair — mirrors cli.py
/// `_REPLAY_RUNNER`/`_REPLAY_CONTRACT`. Issuance (decide), replay
/// admission (evidence-replay) and proof derivation (why) all check
/// these SAME constants, so a record written under an older contract
/// can never satisfy a new-policy derivation.
pub const REPLAY_RUNNER: &str = "local-exec";
pub const REPLAY_CONTRACT: &str = "exec-argv-v1";

#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Req,
    Opt,
    Set,
    List,
}

/// record_type -> [(field, kind)] in declaration order (order is not
/// semantically relevant — canon sorts map keys — but kept for parity).
fn fields(record_type: &str) -> Option<&'static [(&'static str, Kind)]> {
    use Kind::*;
    Some(match record_type {
        "CutRef" => &[("ledger_revision", Req), ("operation", Req), ("context", Req), ("ruleset", Req)],
        "SubjectRef" => &[
            ("kind", Req), ("design_key", Opt), ("proposal", Opt), ("requirement", Opt),
            ("anchor", Opt), ("judgment", Opt), ("conflict", Opt),
            ("code_conflict", Opt), ("authority", Opt),
        ],
        "Scalar" => &[
            ("kind", Req), ("bool_value", Opt), ("int_value", Opt),
            ("text_value", Opt), ("object_value", Opt),
        ],
        "Condition" => &[("key", Req), ("equals", Req)],
        "InventoryKey" => &[("inventory_key", Req), ("provider", Req), ("scope_key", Req)],
        "InventoryBinding" => &[("key", Req), ("baseline_members", Set)],
        "Scope" => &[("state", Req), ("conditions", Set), ("inventory", Opt)],
        "Premise" => &[
            ("key", Req), ("expected", Req), ("provider", Req),
            ("observation_condition", Req), ("baseline_revision", Req),
        ],
        "PremiseManifest" => &[("status", Req), ("entries", Set)],
        "Observation" => &[
            ("key", Req), ("provider", Req), ("observation_condition", Req),
            ("value", Opt), ("unknown_reason", Opt),
        ],
        "InventoryObservation" => &[("key", Req), ("members", Opt), ("unknown_reason", Opt)],
        "EvidenceObservation" => &[
            ("evidence", Req), ("available_artifacts", Set), ("runner_available", Req),
            ("environment_available", Req), ("criterion_available", Req),
            ("trusted_attestations", Set), ("unknown_reason", Opt),
        ],
        "ContextSnapshot" => &[
            ("as_of_revision", Req), ("operation", Req), ("ruleset", Req),
            ("observations_commit", Opt),
            ("observations", Set), ("inventory", Set), ("evidence_inputs", Set),
        ],
        "ProviderRule" => &[("key", Req), ("value_kind", Req), ("provider", Req)],
        "AttestorRule" => &[
            ("principal", Req), ("allowed_guarantees", Req), ("public_key", Opt),
        ],
        "VerifierRule" => &[("principal", Req), ("public_key", Opt)],
        "EvidenceReuseRule" => &[
            ("criterion", Req), ("allows_code_change", Req),
            ("allows_environment_change", Req), ("allowed_difference_keys", Set),
        ],
        "Ruleset" => &[
            ("vocabulary_version", Req), ("derivation_version", Req), ("providers", Set),
            ("trusted_attestors", Set), ("trusted_verifiers", Set),
            ("reuse_rules", Set), ("revision_authority", Opt),
        ],
        "AuthorityRef" => &[("principal", Req), ("grant", Req), ("operation", Req)],
        "Claim" => &[("tag", Req), ("text", Req), ("references", Set)],
        "Reason" => &[
            ("summary", Req), ("requirements", Set), ("premises", Set),
            ("evidence", Set), ("alternatives", Set), ("tradeoffs", Set),
            ("protected_reference", Opt),
        ],
        "Diagnostic" => &[("code", Req), ("detail", Req), ("related", Set)],
        "Revision" => &[("parent", Opt), ("records", Set)],
        "IngestReceipt" => &[
            ("source", Req), ("event_id", Req), ("input_digest", Req),
            ("result_ids", Set), ("proposal_labels", Opt),
        ],
        "Authority" => &[
            ("principal", Req), ("operations", Set), ("scope", Req),
            ("grantor", Opt), ("grant_cut", Opt), ("parent_grant", Opt),
        ],
        "AuthorityChange" => &[("kind", Req), ("authority", Req), ("judgment", Req), ("recorder", Req)],
        "Attempt" => &[("actor", Req), ("start_cut", Req), ("purpose", Req), ("requirements", Set)],
        "AttemptResult" => &[
            ("attempt", Req), ("recorder", Req), ("kind", Req),
            ("proposal", Opt), ("anchor", Opt), ("evidence", Opt),
        ],
        "Proposal" => &[
            ("target", Req), ("proposer", Req), ("content", Req), ("reason", Req),
            ("start_cut", Req), ("attempt", Opt),
        ],
        "Disposition" => &[
            ("proposal", Req), ("outcome", Req), ("reason", Req),
            ("adopted_parts", List), ("adopted_scope", Opt),
            ("revisit_scope", Opt), ("milestone", Opt),
        ],
        "Acceptance" => &[("strength", Req), ("maturity", Req), ("defeat_tolerance", Req)],
        "Supersession" => &[("predecessor", Req), ("replacement_scope", Req)],
        "Judgment" => &[
            ("target", Req), ("level", Req), ("conclusion", Req), ("claim", Req),
            ("reason", Req), ("scope", Req), ("premises", Req), ("evidence", Set),
            ("recorder", Req), ("confirmation", Opt), ("acceptance", Req),
            ("vocabulary_version", Req), ("evaluation_cut", Req),
            ("derived_from", Set), ("supersedes", Set), ("dispositions", Set),
            ("revisit_scope", Opt), ("milestone", Opt),
        ],
        "Conflict" => &[
            ("participants", Set), ("kind", Req), ("overlap", Req),
            ("detected_at", Req), ("detector", Req), ("detection_premises", Req),
            ("evidence", Set),
        ],
        "EdgeConfirmation" => &[
            ("guard", Req), ("recorder", Req), ("authority", Req),
            ("evaluation_cut", Req), ("evidence", Set),
        ],
        "Supports" => &[("from", Req), ("to", Req), ("confirmation", Req)],
        "Qualifies" => &[("from", Req), ("to", Req), ("confirmation", Req), ("condition", Req)],
        "Defeats" => &[("from", Req), ("to", Req), ("confirmation", Req)],
        "Resolves" => &[("from", Req), ("to", Req), ("confirmation", Req), ("selected", Set)],
        "AcknowledgesTension" => &[("from", Req), ("to", Req), ("confirmation", Req)],
        "RealizationSnapshot" => &[
            ("change", Req), ("operation", Req), ("commit", Req),
            ("tree", Req), ("tree_scheme", Opt),
            ("captured_by", Req), ("captured_at", Req),
        ],
        "ChangeAnchor" => &[("change", Req), ("operation", Req), ("snapshot", Req)],
        "RealizationLink" => &[("judgment", Req), ("anchor", Req), ("role", Req), ("recorder", Req)],
        "LinkRetraction" => &[("link", Req), ("reason", Req), ("confirmation", Req), ("evaluation_cut", Req)],
        "RewriteMapping" => &[
            ("source", Req), ("destination", Req), ("source_part", Opt), ("destination_part", Opt),
        ],
        "RewriteRecord" => &[
            ("kind", Req), ("before", Req), ("after", Req), ("sources", Set),
            ("destinations", Set), ("mappings", Set), ("provenance", Req),
            ("restore_source", Opt), ("origin_change", Opt),
        ],
        "CodeConflictSide" => &[("label", Req), ("object", Opt), ("missing_reason", Opt)],
        "CodeConflict" => &[("anchor", Req), ("path", Req), ("sides", List), ("observed_at", Req)],
        "CodeResolution" => &[
            ("conflict", Req), ("judgment", Req), ("result_anchor", Req),
            ("chosen_sides", List), ("combined", Req),
        ],
        "Template" => &[
            ("key", Req), ("target", Req), ("scope", Req), ("criterion", Req),
            ("expected_result", Req), ("expected_outcome", Opt),
            ("accepted_evidence", Req), ("runner", Opt), ("environment", Opt),
        ],
        "Requirement" => &[
            ("target", Req), ("scope", Req), ("expected_behavior", Req),
            ("templates", Set), ("previous", Opt),
        ],
        "ObligationKey" => &[
            ("requirement_version", Req), ("template_key", Req),
            ("target", Req), ("scope", Req),
        ],
        "ReplaySpec" => &[
            ("runner", Req), ("environment", Req), ("criterion", Req),
            ("contract", Opt), ("closure", Set),
        ],
        "VerificationRecord" => &[
            ("commit", Req), ("runner", Req), ("environment", Req),
            ("criterion", Req), ("result", Req), ("obligation", Req),
            ("replay_binding", Opt),
        ],
        "AttestationVerification" => &[
            ("attestation", Req), ("ruleset", Req), ("result", Req), ("observed_at", Req),
            ("verifier", Opt), ("signature", Opt),
        ],
        "EvidenceCapsule" => &[
            ("target", Req), ("claim", Req), ("scope", Req), ("premises", Req),
            ("acquired_by", Req), ("method", Req), ("captured_at", Req),
            ("acquisition_record", Opt), ("support_strength", Req),
            ("artifact", Req), ("attempt", Opt), ("extractor", Opt),
            ("excerpt", Opt), ("counterexample", Opt), ("replay_spec", Opt),
            ("verification_result", Opt), ("protected_reference", Opt),
        ],
        "Attestation" => &[
            ("attestor", Req), ("artifact", Req), ("guarantee", Req),
            ("content", Req), ("verification", Opt), ("captured_at", Req),
            ("validation_ref", Opt), ("signature", Opt),
        ],
        "EvidenceEvent" => &[
            ("evidence", Req), ("kind", Req), ("recorder", Req),
            ("observed_at", Req), ("attestation", Opt),
            ("unavailable_resource", Opt), ("verification", Opt),
            ("reason", Opt),
        ],
        _ => return None,
    })
}

/// records.mk: build a payload from a field map. Optionals that are
/// absent or null are omitted; set/list fields default to []; unknown
/// keys are rejected; required nulls are rejected.
pub fn mk(record_type: &str, fields_map: Map<String, Value>) -> Result<Value, String> {
    let spec = fields(record_type)
        .ok_or_else(|| format!("unknown record_type: {record_type}"))?;
    let mut payload = Map::new();
    for (name, kind) in spec {
        let val = fields_map.get(*name).cloned().unwrap_or(Value::Null);
        match kind {
            Kind::Set | Kind::List => {
                let v = if val.is_null() { Value::Array(vec![]) } else { val };
                if !v.is_array() {
                    return Err(format!("{record_type}.{name}: expected list"));
                }
                payload.insert((*name).to_string(), v);
            }
            Kind::Opt => {
                if !val.is_null() {
                    payload.insert((*name).to_string(), val);
                }
            }
            Kind::Req => {
                if val.is_null() {
                    return Err(format!("{record_type}.{name}: required"));
                }
                payload.insert((*name).to_string(), val);
            }
        }
    }
    let extra: Vec<&String> = fields_map
        .keys()
        .filter(|k| !spec.iter().any(|(n, _)| *n == k.as_str()))
        .collect();
    if !extra.is_empty() {
        let mut names: Vec<String> = extra.iter().map(|s| s.to_string()).collect();
        names.sort();
        return Err(format!("{record_type}: unknown fields {names:?}"));
    }
    Ok(Value::Object(payload))
}

/// Convenience builder: mk(record_type, {k: v, ...}).
pub fn mk_map(record_type: &str, pairs: &[(&str, Value)]) -> Result<Value, String> {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert((*k).to_string(), v.clone());
    }
    mk(record_type, m)
}

pub fn oid(record_type: &str, payload: &Value) -> String {
    canon::object_id(record_type, SCHEMA_VERSION, payload)
}

pub fn rid(payload: &Value) -> String {
    oid("Revision", payload)
}

// --- helpers (records.py bottom) ---

pub fn subject(kind: &str, refs: &[(&str, Value)]) -> Value {
    let mut pairs = vec![("kind", Value::String(kind.to_string()))];
    pairs.extend_from_slice(refs);
    mk_map("SubjectRef", &pairs).unwrap()
}

pub fn scalar_text(text: &str) -> Value {
    mk_map(
        "Scalar",
        &[("kind", json_str("Text")), ("text_value", json_str(text))],
    )
    .unwrap()
}

pub fn scope_unknown() -> Value {
    mk_map("Scope", &[("state", json_str("Unknown"))]).unwrap()
}

pub fn scope_declared_empty() -> Value {
    mk_map(
        "Scope",
        &[("state", json_str("Declared")), ("conditions", Value::Array(vec![]))],
    )
    .unwrap()
}

pub fn manifest_declared_empty() -> Value {
    mk_map(
        "PremiseManifest",
        &[("status", json_str("Declared")), ("entries", Value::Array(vec![]))],
    )
    .unwrap()
}

pub fn reason(summary: &str, refs: &[(&str, Value)]) -> Value {
    let mut pairs = vec![("summary", json_str(summary))];
    pairs.extend_from_slice(refs);
    mk_map("Reason", &pairs).unwrap()
}

pub fn claim(tag: &str, text: &str, references: Option<Vec<Value>>) -> Value {
    mk_map(
        "Claim",
        &[
            ("tag", json_str(tag)),
            ("text", json_str(text)),
            ("references", references.map(Value::Array).unwrap_or(Value::Array(vec![]))),
        ],
    )
    .unwrap()
}

pub fn json_str(s: &str) -> Value {
    Value::String(s.to_string())
}

pub fn json_arr(items: Vec<Value>) -> Value {
    Value::Array(items)
}

pub fn json_map(pairs: &[(&str, Value)]) -> Value {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert((*k).to_string(), v.clone());
    }
    Value::Object(m)
}

pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// Small string-map lookup used across command code.
pub fn get<'a>(v: &'a Value, key: &str) -> Option<&'a Value> {
    v.get(key)
}

pub fn as_str_opt(v: Option<&Value>) -> Option<&str> {
    v.and_then(Value::as_str)
}

/// Convert a serde Map into the ordered field list mk expects is
/// unnecessary — mk takes a Map. This helper builds one from pairs.
pub fn field_map(pairs: &[(&str, Value)]) -> Map<String, Value> {
    let mut m = Map::new();
    for (k, v) in pairs {
        m.insert((*k).to_string(), v.clone());
    }
    m
}

/// For tests/debug: sorted field-name -> kind dump.
#[allow(dead_code)]
pub fn spec_names(record_type: &str) -> Option<Vec<String>> {
    fields(record_type).map(|f| {
        f.iter().map(|(n, _)| n.to_string()).collect::<Vec<_>>()
    })
}

#[allow(dead_code)]
pub type FieldSpec = HashMap<String, String>;
