//! ID-3 canonical encoding — byte-for-byte parity with gj/canon.py.
//!
//! Hash input = canonical bytes of [record_type, schema_version, payload].
//! Value tags: null=0, false=1, true=2, int=3, string=4, list=5, map=6.
//! Integers are signed i64 BE; lengths/counts are u64 BE. Strings keep
//! original UTF-8 bytes. Map keys sorted by UTF-8 byte order; absent
//! optional fields are omitted. Set-like fields (SET_NAMES) are sorted by
//! element canonical bytes and deduplicated, recursively.

use serde_json::Value;
use std::collections::BTreeMap;

const TAG_NULL: u8 = 0;
const TAG_FALSE: u8 = 1;
const TAG_TRUE: u8 = 2;
const TAG_INT: u8 = 3;
const TAG_STR: u8 = 4;
const TAG_LIST: u8 = 5;
const TAG_MAP: u8 = 6;

/// Union of all set-like field names declared in canonicalize_record
/// (mirrors canon.py SET_NAMES). Applied to any object key holding an
/// array, at any nesting depth.
const SET_NAMES: &[&str] = &[
    "records", "result_ids", "requirements", "evidence", "derived_from",
    "supersedes", "dispositions", "participants", "selected", "references",
    "premises", "alternatives", "tradeoffs", "conditions", "entries",
    "observations", "inventory", "evidence_inputs", "members",
    "available_artifacts", "trusted_attestations", "providers",
    "trusted_attestors", "reuse_rules", "allowed_difference_keys",
    "operations", "templates", "closure", "sources", "destinations",
    "mappings", "baseline_members",
];

fn tag(v: &Value) -> u8 {
    match v {
        Value::Null => TAG_NULL,
        Value::Bool(false) => TAG_FALSE,
        Value::Bool(true) => TAG_TRUE,
        Value::Number(n) => {
            if n.is_i64() || n.is_u64() {
                TAG_INT
            } else {
                panic!("unsupported value type: non-integer number {n}")
            }
        }
        Value::String(_) => TAG_STR,
        Value::Array(_) => TAG_LIST,
        Value::Object(_) => TAG_MAP,
    }
}

fn push_u64(out: &mut Vec<u8>, n: u64) {
    out.extend_from_slice(&n.to_be_bytes());
}

/// Encode an already-canonicalized value.
pub fn encode(v: &Value) -> Vec<u8> {
    let t = tag(v);
    let mut out = vec![t];
    match v {
        Value::Null | Value::Bool(_) => {}
        Value::Number(n) => {
            // Python ints are arbitrary precision but the schema only uses
            // i64-range values; u64 above i64::MAX cannot occur in records.
            let i = n.as_i64().expect("integer out of i64 range");
            out.extend_from_slice(&i.to_be_bytes());
        }
        Value::String(s) => {
            let b = s.as_bytes();
            push_u64(&mut out, b.len() as u64);
            out.extend_from_slice(b);
        }
        Value::Array(items) => {
            push_u64(&mut out, items.len() as u64);
            for e in items {
                out.extend_from_slice(&encode(e));
            }
        }
        Value::Object(map) => {
            push_u64(&mut out, map.len() as u64);
            // sort explicitly by UTF-8 key bytes (Python sorts map items
            // by key.encode("utf-8")); do not rely on Map ordering
            let mut items: Vec<(&String, &Value)> = map.iter().collect();
            items.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
            for (k, val) in items {
                out.extend_from_slice(&encode(&Value::String(k.clone())));
                out.extend_from_slice(&encode(val));
            }
        }
    }
    out
}

/// Recursively canonicalize: sort+dedupe set fields by element canonical
/// bytes, keep array order elsewhere. Mirrors canon.canonicalize.
pub fn canonicalize(v: &Value) -> Value {
    match v {
        Value::Object(map) => {
            let mut out = serde_json::Map::new();
            for (k, val) in map.iter() {
                let mut cval = canonicalize(val);
                if SET_NAMES.contains(&k.as_str()) {
                    if let Value::Array(items) = &mut cval {
                        let mut keyed: Vec<(Vec<u8>, Value)> = items
                            .drain(..)
                            .map(|e| (encode(&e), e))
                            .collect();
                        keyed.sort_by(|a, b| a.0.cmp(&b.0));
                        let mut deduped: Vec<Value> = Vec::new();
                        let mut seen: Vec<Vec<u8>> = Vec::new();
                        for (enc, e) in keyed {
                            if !seen.contains(&enc) {
                                seen.push(enc);
                                deduped.push(e);
                            }
                        }
                        *items = deduped;
                    }
                }
                out.insert(k.clone(), cval);
            }
            Value::Object(out)
        }
        Value::Array(items) => {
            Value::Array(items.iter().map(canonicalize).collect())
        }
        _ => v.clone(),
    }
}

/// Hash input bytes for [record_type, schema_version, payload].
pub fn record_bytes(record_type: &str, schema_version: i64, payload: &Value) -> Vec<u8> {
    encode(&Value::Array(vec![
        Value::String(record_type.to_string()),
        Value::Number(schema_version.into()),
        canonicalize(payload),
    ]))
}

/// ObjectId = blake3 hex of record_bytes (canon.object_id).
pub fn object_id(record_type: &str, schema_version: i64, payload: &Value) -> String {
    blake3::hash(&record_bytes(record_type, schema_version, payload))
        .to_hex()
        .to_string()
}

/// artifact_hash = blake3 hex of raw bytes (canon.artifact_hash).
pub fn artifact_hash(data: &[u8]) -> String {
    blake3::hash(data).to_hex().to_string()
}

/// Content id of an arbitrary canonical value (canon.value_hash).
pub fn value_hash(v: &Value) -> String {
    blake3::hash(&encode(&canonicalize(v))).to_hex().to_string()
}

/// Python `json.dumps(v, ensure_ascii=False, sort_keys=True)` — default
/// separators `(", ", ": ")`. Used for decide input_digest so digests
/// match the Python implementation byte-for-byte.
pub fn py_json_dumps(v: &Value) -> String {
    let mut out = String::new();
    py_write(v, &mut out);
    out
}

fn py_write(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                out.push_str(&i.to_string());
            } else if let Some(u) = n.as_u64() {
                out.push_str(&u.to_string());
            } else {
                // floats: Python repr differs from serde; records never
                // carry floats in digest inputs — fall back to ryu-ish
                out.push_str(&n.to_string());
            }
        }
        Value::String(s) => py_write_str(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, e) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                py_write(e, out);
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                py_write_str(k, out);
                out.push_str(": ");
                py_write(&map[*k], out);
            }
            out.push('}');
        }
    }
}

fn py_write_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// _verdict_key claim component: blake3 of canonical bytes of the
/// canonicalized claim object.
pub fn claim_hash(claim: &Value) -> String {
    artifact_hash(&encode(&canonicalize(claim)))
}

/// Convenience: ordered map builder matching Python dict semantics is
/// unnecessary — serde_json::Map sorts keys, which is fine for output
/// since comparisons are semantic.
#[allow(dead_code)]
pub type ObjMap = BTreeMap<String, Value>;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn v(j: Value) -> Value {
        j
    }

    #[test]
    fn golden_object_ids() {
        // golden vectors generated by gj/canon.py (Python implementation)
        let p = json!({
            "records": ["b".repeat(64), "a".repeat(64), "b".repeat(64)],
            "z": 1,
            "a": {"y": [true, null, 3]},
            "n": -5,
        });
        assert_eq!(
            object_id("TestType", 1, &p),
            "824adb3bb4801560fca78319752870913b7795939e50201796058e908de4cdd5"
        );
        // set-field dedup+sort: same set in different order/hash dupes
        let p2 = json!({
            "records": ["a".repeat(64), "b".repeat(64)],
            "z": 1,
            "a": {"y": [true, null, 3]},
            "n": -5,
        });
        assert_eq!(object_id("TestType", 1, &p2), object_id("TestType", 1, &p));
        assert_eq!(
            object_id("Empty", 1, &json!({})),
            "7daf8ac1c25962077ce739a72c2b1c7f6e48aed77d8fe0d45c039bb755e9ae46"
        );
        assert_eq!(
            artifact_hash(b"hello"),
            "ea8f163db38682925e4491c5e58d4bb3506ef8c14eb78a86e908c5624a67200f"
        );
    }

    #[test]
    fn tag_encodings() {
        // ["x", 1, true, null] golden from canon.encode().hex()
        let bytes = encode(&v(json!(["x", 1, true, null])));
        assert_eq!(
            bytes,
            vec![
                0x05, 0, 0, 0, 0, 0, 0, 0, 4, // list, 4 items
                0x04, 0, 0, 0, 0, 0, 0, 0, 1, b'x', // str "x"
                0x03, 0, 0, 0, 0, 0, 0, 0, 1, // int 1 (i64 BE)
                0x02, // true
                0x00, // null
            ]
        );
    }
}
