//! Premise observation — parity with _eval_premise/_manifest_status in
//! gj/cli.py. Observation results are Fresh | Drifted | Unknown: only a
//! CONFIRMED difference is Drifted; anything unobservable is Unknown
//! with a reason string.

use crate::ledger::{Ledger, LedgerError, VisibleObjects};
use crate::records;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::path::Path;
use std::process::Command;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum PremiseStatus {
    Fresh,
    Drifted,
    Unknown,
}

impl PremiseStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            PremiseStatus::Fresh => "Fresh",
            PremiseStatus::Drifted => "Drifted",
            PremiseStatus::Unknown => "Unknown",
        }
    }
}

fn get_str<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

/// Locate a Python environment that can `import gj.astsig` — used ONLY
/// for the python-ast-signature provider until a native parser lands.
/// Candidates: $GJ_PYTHONPATH, <repo>/ (where gj/ package lives), cwd
/// ancestors containing gj/astsig.py.
fn astsig_pythonpath(repo_root: &Path) -> Option<String> {
    if let Ok(p) = std::env::var("GJ_PYTHONPATH") {
        if !p.is_empty() {
            return Some(p);
        }
    }
    // If `gj.astsig` is importable by the ambient python3 (PYTHONPATH,
    // site-packages, cwd), ask it for the package location.
    if let Ok(out) = std::process::Command::new("python3")
        .args(["-c", "import gj.astsig,os;print(os.path.dirname(os.path.dirname(gj.astsig.__file__)))"])
        .output()
    {
        if out.status.success() {
            let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
            if !s.is_empty() && Path::new(&s).join("gj").join("astsig.py").is_file() {
                return Some(s);
            }
        }
    }
    // .gj lives at the repo root; the gj python package may sit next to it
    for cand in [
        repo_root.to_path_buf(),
        repo_root.join("..").canonicalize().unwrap_or_else(|_| repo_root.to_path_buf()),
    ] {
        if cand.join("gj").join("astsig.py").is_file() {
            return Some(cand.to_string_lossy().to_string());
        }
    }
    // walk up from cwd
    let mut d = std::env::current_dir().ok()?;
    loop {
        if d.join("gj").join("astsig.py").is_file() {
            return Some(d.to_string_lossy().to_string());
        }
        if !d.pop() {
            return None;
        }
    }
}

/// python-ast-signature observation via the Python implementation —
/// guarantees identical signature rendering (ast.unparse parity).
/// Returns Ok(Some(sig)) / Ok(None) = parsed, function absent (Drifted)
/// / Err(reason) = unobservable (Unknown).
pub(crate) fn ast_signature(repo_root: &Path, rel_path: &str, func: &str) -> Result<Option<String>, String> {
    let pp = astsig_pythonpath(repo_root)
        .ok_or_else(|| "astsig-pythonpath-unresolved".to_string())?;
    let fpath = repo_root.join(rel_path);
    let out = Command::new("python3")
        .arg("-c")
        .arg(
            "import sys\nsys.path.insert(0, sys.argv[3])\n\
             from gj.astsig import signature_of_source\n\
             src = open(sys.argv[1], encoding='utf-8').read()\n\
             try:\n    print(signature_of_source(src, sys.argv[2]) or '')\n\
             except (SyntaxError, ValueError):\n    sys.exit(3)\n",
        )
        .arg(&fpath)
        .arg(func)
        .arg(&pp)
        .output()
        .map_err(|e| format!("astsig-exec: {e}"))?;
    if out.status.code() == Some(3) {
        return Err("parse-failed".to_string());
    }
    if !out.status.success() {
        return Err(format!("astsig-exit:{}", out.status.code().unwrap_or(-1)));
    }
    let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
    Ok(if s.is_empty() { None } else { Some(s) })
}

/// Re-observe one premise entry. Returns (status, detail) where detail is
/// the observed value on Fresh/Drifted and the reason on Unknown.
pub fn eval_premise(ledger: &Ledger, entry: &Value) -> (PremiseStatus, String) {
    let provider = get_str(entry, "provider").unwrap_or("");
    let key = get_str(entry, "key").unwrap_or("");
    let expected = entry
        .get("expected")
        .and_then(|e| e.get("text_value"))
        .and_then(Value::as_str)
        .unwrap_or("");

    if provider == "python-ast-signature" {
        // key = ast:<path>:<func>
        let rest = match key.strip_prefix("ast:") {
            Some(r) => r,
            None => return (PremiseStatus::Unknown, "unresolvable-key".into()),
        };
        let (path, func) = match rest.rsplit_once(':') {
            Some(t) => t,
            None => return (PremiseStatus::Unknown, "unresolvable-key".into()),
        };
        let fpath = ledger.repo_root.join(path);
        // classify observability ourselves; the worker re-reads content
        match std::fs::read_to_string(&fpath) {
            Ok(_) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return (PremiseStatus::Unknown, "missing".into())
            }
            Err(e) => {
                return (PremiseStatus::Unknown, format!("unreadable: {}", e.kind()))
            }
        }
        match ast_signature(&ledger.repo_root, path, func) {
            Err(reason) => (PremiseStatus::Unknown, reason),
            Ok(None) => (PremiseStatus::Drifted, String::new()),
            Ok(Some(actual)) => (
                if actual == expected { PremiseStatus::Fresh } else { PremiseStatus::Drifted },
                actual,
            ),
        }
    } else if provider == "local-file-sha256" {
        let path = ledger.repo_root.join(key);
        let bytes = match std::fs::read(&path) {
            Ok(b) => b,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return (PremiseStatus::Unknown, "missing".into())
            }
            Err(e) => {
                return (PremiseStatus::Unknown, format!("unreadable: {}", e.kind()))
            }
        };
        let actual = hex(&Sha256::digest(&bytes));
        (
            if actual == expected { PremiseStatus::Fresh } else { PremiseStatus::Drifted },
            actual,
        )
    } else {
        (PremiseStatus::Unknown, format!("unsupported-provider:{provider}"))
    }
}

/// Re-observe one premise entry pinned to `commit`'s tree (N1) —
/// parity with cli.py `_eval_premise(commit=...)`.
pub fn eval_premise_at(
    ledger: &Ledger,
    entry: &Value,
    commit: &str,
) -> (PremiseStatus, String) {
    let provider = get_str(entry, "provider").unwrap_or("");
    let key = get_str(entry, "key").unwrap_or("");
    let expected = entry
        .get("expected")
        .and_then(|e| e.get("text_value"))
        .and_then(Value::as_str)
        .unwrap_or("");

    if provider == "python-ast-signature" {
        let rest = match key.strip_prefix("ast:") {
            Some(r) => r,
            None => return (PremiseStatus::Unknown, "unresolvable-key".into()),
        };
        let (path, func) = match rest.rsplit_once(':') {
            Some(t) => t,
            None => return (PremiseStatus::Unknown, "unresolvable-key".into()),
        };
        let data = match crate::jjinfo::file_at_commit(commit, path, &ledger.repo_root) {
            Ok(Some(b)) => b,
            Ok(None) => return (PremiseStatus::Unknown, "missing".into()),
            Err(e) => return (PremiseStatus::Unknown, format!("unreadable: {e}")),
        };
        // the signature worker reads a file path; stage the pinned
        // bytes outside the repo so the worktree stays untouched
        let tmp = std::env::temp_dir().join(format!(
            "gj-astsig-{}-{}",
            std::process::id(),
            hex(&Sha256::digest(path.as_bytes()))[..16].to_string()
        ));
        if std::fs::write(&tmp, &data).is_err() {
            return (PremiseStatus::Unknown, "unreadable: temp-write".into());
        }
        let result = ast_signature(&ledger.repo_root, tmp.to_str().unwrap_or(""), func);
        let _ = std::fs::remove_file(&tmp);
        match result {
            Err(reason) => (PremiseStatus::Unknown, reason),
            Ok(None) => (PremiseStatus::Drifted, String::new()),
            Ok(Some(actual)) => (
                if actual == expected { PremiseStatus::Fresh } else { PremiseStatus::Drifted },
                actual,
            ),
        }
    } else if provider == "local-file-sha256" {
        let data = match crate::jjinfo::file_at_commit(commit, key, &ledger.repo_root) {
            Ok(Some(b)) => b,
            Ok(None) => return (PremiseStatus::Unknown, "missing".into()),
            Err(e) => return (PremiseStatus::Unknown, format!("unreadable: {e}")),
        };
        let actual = hex(&Sha256::digest(&data));
        (
            if actual == expected { PremiseStatus::Fresh } else { PremiseStatus::Drifted },
            actual,
        )
    } else {
        (PremiseStatus::Unknown, format!("unsupported-provider:{provider}"))
    }
}

/// manifest_status pinned to a commit's tree — same aggregation rules
/// as manifest_status (parity with observations captured at commit).
pub fn manifest_status_at(
    ledger: &Ledger,
    objs: &VisibleObjects,
    manifest_id: Option<&str>,
    commit: &str,
) -> PremiseStatus {
    let mid = match manifest_id {
        Some(m) => m,
        None => return PremiseStatus::Unknown,
    };
    let (rt, man) = match objs.get(mid) {
        Some(x) => x,
        None => return PremiseStatus::Unknown,
    };
    if rt != "PremiseManifest" || get_str(man, "status") != Some("Declared") {
        return PremiseStatus::Unknown;
    }
    let mut saw_unknown = false;
    if let Some(entries) = man.get("entries").and_then(Value::as_array) {
        for e in entries {
            let (st, _) = eval_premise_at(ledger, e, commit);
            if st == PremiseStatus::Drifted {
                return PremiseStatus::Drifted;
            }
            if st == PremiseStatus::Unknown {
                saw_unknown = true;
            }
        }
    }
    if saw_unknown { PremiseStatus::Unknown } else { PremiseStatus::Fresh }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Aggregate a PremiseManifestId to one status. Reference problems
/// (missing id, wrong type, non-Declared status) short-circuit to
/// Unknown; otherwise any Drifted wins over any Unknown regardless of
/// order; empty Declared is Fresh.
pub fn manifest_status(
    objs: &VisibleObjects,
    manifest_id: Option<&str>,
    ledger: &Ledger,
) -> PremiseStatus {
    let mid = match manifest_id {
        Some(m) => m,
        None => return PremiseStatus::Unknown,
    };
    let (rt, man) = match objs.get(mid) {
        Some(x) => x,
        None => return PremiseStatus::Unknown,
    };
    if rt != "PremiseManifest" || get_str(man, "status") != Some("Declared") {
        return PremiseStatus::Unknown;
    }
    let mut saw_unknown = false;
    if let Some(entries) = man.get("entries").and_then(Value::as_array) {
        for e in entries {
            let (st, _) = eval_premise(ledger, e);
            if st == PremiseStatus::Drifted {
                return PremiseStatus::Drifted;
            }
            if st == PremiseStatus::Unknown {
                saw_unknown = true;
            }
        }
    }
    if saw_unknown { PremiseStatus::Unknown } else { PremiseStatus::Fresh }
}

// --- fixed-cut observations (PM-1) ---
//
// ContextSnapshot.observations freezes an Observation payload per unique
// premise key at seal time: {key, provider, observation_condition,
// value?|unknown_reason?}. value holds the observed text (Fresh always,
// Drifted when a value was obtained); a Drifted entry with NO value is an
// observed absence (e.g. an ast function that parsed but is gone);
// unknown_reason marks anything unobservable.

/// Capture Observation payloads for every premise entry in the manifests
/// visible in `objs`. Dedup by (key, provider, observation_condition).
pub fn capture_observations(ledger: &Ledger, objs: &VisibleObjects) -> Vec<Value> {
    let mut seen: std::collections::HashSet<(String, String, String)> =
        std::collections::HashSet::new();
    let mut out = Vec::new();
    for (_, (rt, man)) in objs.iter_ordered() {
        if rt != "PremiseManifest" {
            continue;
        }
        let entries = man
            .get("entries")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        for e in entries {
            let key = get_str(&e, "key").unwrap_or("").to_string();
            let provider = get_str(&e, "provider").unwrap_or("").to_string();
            let cond = get_str(&e, "observation_condition").unwrap_or("").to_string();
            if !seen.insert((key.clone(), provider.clone(), cond.clone())) {
                continue;
            }
            let (st, detail) = eval_premise(ledger, &e);
            let mut pairs = vec![
                ("key", Value::String(key)),
                ("provider", Value::String(provider)),
                ("observation_condition", Value::String(cond)),
            ];
            match st {
                PremiseStatus::Unknown => {
                    pairs.push(("unknown_reason", Value::String(detail)));
                }
                PremiseStatus::Fresh => {
                    pairs.push(("value", Value::String(detail)));
                }
                PremiseStatus::Drifted => {
                    // empty detail = parsed ok but the recorded value is
                    // absent (ast function gone); store no value so the
                    // captured eval can distinguish it from a mismatch
                    if !detail.is_empty() {
                        pairs.push(("value", Value::String(detail)));
                    }
                }
            }
            if let Ok(obs) = records::mk_map("Observation", &pairs) {
                out.push(obs);
            }
        }
    }
    out
}

/// Capture Observation payloads pinned to `commit`'s tree (N1) —
/// parity with cli.py `_capture_observations(commit=...)`.
pub fn capture_observations_at_commit(
    ledger: &Ledger,
    objs: &VisibleObjects,
    commit: &str,
) -> Vec<Value> {
    let mut seen: std::collections::HashSet<(String, String, String)> =
        std::collections::HashSet::new();
    let mut out = Vec::new();
    for (_, (rt, man)) in objs.iter_ordered() {
        if rt != "PremiseManifest" {
            continue;
        }
        let entries = man
            .get("entries")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        for e in entries {
            let key = get_str(&e, "key").unwrap_or("").to_string();
            let provider = get_str(&e, "provider").unwrap_or("").to_string();
            let cond = get_str(&e, "observation_condition").unwrap_or("").to_string();
            if !seen.insert((key.clone(), provider.clone(), cond.clone())) {
                continue;
            }
            let (st, detail) = eval_premise_at(ledger, &e, commit);
            let mut pairs = vec![
                ("key", Value::String(key)),
                ("provider", Value::String(provider)),
                ("observation_condition", Value::String(cond)),
            ];
            match st {
                PremiseStatus::Unknown => {
                    pairs.push(("unknown_reason", Value::String(detail)));
                }
                PremiseStatus::Fresh => {
                    pairs.push(("value", Value::String(detail)));
                }
                PremiseStatus::Drifted => {
                    if !detail.is_empty() {
                        pairs.push(("value", Value::String(detail)));
                    }
                }
            }
            if let Ok(obs) = records::mk_map("Observation", &pairs) {
                out.push(obs);
            }
        }
    }
    out
}

/// Capture observations against the visible set at `rid` (None = HEAD).
pub fn capture_observations_at(
    ledger: &Ledger,
    rid: Option<&str>,
) -> Result<Vec<Value>, LedgerError> {
    let objs = ledger.visible_objects(rid)?;
    Ok(capture_observations(ledger, &objs))
}

/// Evaluate one premise entry against CAPTURED observations only — never
/// re-observes the working tree (PM-1: 歴史照会は観測し直さない).
pub fn eval_entry_captured(
    entry: &Value,
    observations: &[Value],
) -> (PremiseStatus, String) {
    let key = get_str(entry, "key").unwrap_or("");
    let provider = get_str(entry, "provider").unwrap_or("");
    let cond = get_str(entry, "observation_condition").unwrap_or("");
    let expected = entry
        .get("expected")
        .and_then(|e| e.get("text_value"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let obs = observations.iter().find(|o| {
        get_str(o, "key") == Some(key)
            && get_str(o, "provider") == Some(provider)
            && get_str(o, "observation_condition") == Some(cond)
    });
    let obs = match obs {
        Some(o) => o,
        None => return (PremiseStatus::Unknown, "no-captured-observation".into()),
    };
    if let Some(reason) = get_str(obs, "unknown_reason") {
        return (PremiseStatus::Unknown, reason.to_string());
    }
    match obs.get("value").and_then(Value::as_str) {
        Some(actual) => (
            if actual == expected {
                PremiseStatus::Fresh
            } else {
                PremiseStatus::Drifted
            },
            actual.to_string(),
        ),
        // captured observation with neither value nor reason = observed
        // absence (e.g. ast function present at baseline, gone at capture)
        None => (PremiseStatus::Drifted, String::new()),
    }
}

/// manifest_status against captured observations — same aggregation rules.
pub fn manifest_status_captured(
    objs: &VisibleObjects,
    manifest_id: Option<&str>,
    observations: &[Value],
) -> PremiseStatus {
    let mid = match manifest_id {
        Some(m) => m,
        None => return PremiseStatus::Unknown,
    };
    let (rt, man) = match objs.get(mid) {
        Some(x) => x,
        None => return PremiseStatus::Unknown,
    };
    if rt != "PremiseManifest" || get_str(man, "status") != Some("Declared") {
        return PremiseStatus::Unknown;
    }
    let mut saw_unknown = false;
    if let Some(entries) = man.get("entries").and_then(Value::as_array) {
        for e in entries {
            let (st, _) = eval_entry_captured(e, observations);
            if st == PremiseStatus::Drifted {
                return PremiseStatus::Drifted;
            }
            if st == PremiseStatus::Unknown {
                saw_unknown = true;
            }
        }
    }
    if saw_unknown {
        PremiseStatus::Unknown
    } else {
        PremiseStatus::Fresh
    }
}

/// Per-query manifest cache: manifest id -> status.
pub struct PremiseCache<'a> {
    ledger: Option<&'a Ledger>,
    observations: Option<&'a [Value]>,
    commit: Option<&'a str>,
    objs: &'a VisibleObjects,
    cache: HashMap<Option<String>, PremiseStatus>,
}

impl<'a> PremiseCache<'a> {
    /// Live mode: re-observe premise providers against the working tree.
    pub fn new(ledger: &'a Ledger, objs: &'a VisibleObjects) -> Self {
        PremiseCache {
            ledger: Some(ledger),
            observations: None,
            commit: None,
            objs,
            cache: HashMap::new(),
        }
    }

    /// Live mode pinned to a jj commit's tree (N1): providers observe
    /// the pinned version, never the drifted worktree.
    pub fn at_commit(
        ledger: &'a Ledger,
        objs: &'a VisibleObjects,
        commit: &'a str,
    ) -> Self {
        PremiseCache {
            ledger: Some(ledger),
            observations: None,
            commit: Some(commit),
            objs,
            cache: HashMap::new(),
        }
    }

    /// Fixed-cut mode: evaluate against ContextSnapshot.observations only.
    pub fn captured(objs: &'a VisibleObjects, observations: &'a [Value]) -> Self {
        PremiseCache {
            ledger: None,
            observations: Some(observations),
            commit: None,
            objs,
            cache: HashMap::new(),
        }
    }

    pub fn status(&mut self, manifest_id: Option<&Value>) -> PremiseStatus {
        let key = manifest_id.and_then(Value::as_str).map(str::to_string);
        if let Some(s) = self.cache.get(&key) {
            return *s;
        }
        let s = match (self.ledger, self.observations, self.commit) {
            (Some(l), _, Some(c)) => {
                manifest_status_at(l, self.objs, key.as_deref(), c)
            }
            (Some(l), _, None) => manifest_status(self.objs, key.as_deref(), l),
            (None, Some(obs), _) => {
                manifest_status_captured(self.objs, key.as_deref(), obs)
            }
            (None, None, _) => PremiseStatus::Unknown,
        };
        self.cache.insert(key, s);
        s
    }
}
