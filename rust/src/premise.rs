//! Premise observation — parity with _eval_premise/_manifest_status in
//! gj/cli.py. Observation results are Fresh | Drifted | Unknown: only a
//! CONFIRMED difference is Drifted; anything unobservable is Unknown
//! with a reason string.

use crate::ledger::{Ledger, VisibleObjects};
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

/// Per-query manifest cache: manifest id -> status.
pub struct PremiseCache<'a> {
    ledger: &'a Ledger,
    objs: &'a VisibleObjects,
    cache: HashMap<Option<String>, PremiseStatus>,
}

impl<'a> PremiseCache<'a> {
    pub fn new(ledger: &'a Ledger, objs: &'a VisibleObjects) -> Self {
        PremiseCache { ledger, objs, cache: HashMap::new() }
    }

    pub fn status(&mut self, manifest_id: Option<&Value>) -> PremiseStatus {
        let key = manifest_id.and_then(Value::as_str).map(str::to_string);
        if let Some(s) = self.cache.get(&key) {
            return *s;
        }
        let s = manifest_status(self.objs, key.as_deref(), self.ledger);
        self.cache.insert(key, s);
        s
    }
}
