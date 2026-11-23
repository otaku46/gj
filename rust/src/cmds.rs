//! Write-path commands — parity with gj/cli.py cmd_* functions.
//! Every command prints the same JSON shape as the Python CLI.

use crate::jjinfo::{self, JjError};
use crate::ledger::{self, Ledger, LedgerError, PublishOutcome, TxItem, VisibleObjects};
use crate::records;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

pub const VOCABULARY_VERSION: &str = "gj-spec-1.1/ir-1";

pub type CmdResult<T> = Result<T, CmdError>;

#[derive(Debug)]
pub enum CmdError {
    Ledger(LedgerError),
    Jj(JjError),
    Msg(String),
}

impl std::fmt::Display for CmdError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CmdError::Ledger(e) => write!(f, "{e}"),
            CmdError::Jj(e) => write!(f, "{e}"),
            CmdError::Msg(m) => write!(f, "{m}"),
        }
    }
}
impl std::error::Error for CmdError {}

impl From<LedgerError> for CmdError {
    fn from(e: LedgerError) -> Self { CmdError::Ledger(e) }
}
impl From<JjError> for CmdError {
    fn from(e: JjError) -> Self { CmdError::Jj(e) }
}
impl From<String> for CmdError {
    fn from(m: String) -> Self { CmdError::Msg(m) }
}

fn err<T>(msg: impl Into<String>) -> Result<T, CmdError> {
    Err(CmdError::Msg(msg.into()))
}

// --- argument access ---

/// Minimal CLI arg view: positionals + --key value / --key=value / flags.
pub struct Args {
    pub positional: Vec<String>,
    /// key -> values (repeatable flags append)
    pub opts: HashMap<String, Vec<String>>,
    /// store_true style flags present without value
    pub flags: HashSet<String>,
}

impl Args {
    pub fn opt(&self, key: &str) -> Option<&str> {
        self.opts.get(key).and_then(|v| v.last()).map(String::as_str)
    }
    pub fn all(&self, key: &str) -> Vec<String> {
        self.opts.get(key).cloned().unwrap_or_default()
    }
    pub fn flag(&self, key: &str) -> bool {
        self.flags.contains(key)
    }
    pub fn actor(&self) -> String {
        self.opt("actor")
            .map(str::to_string)
            .or_else(|| std::env::var("GJ_ACTOR").ok())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "local".to_string())
    }
}

/// Does this token look like an option rather than a value? Mirrors
/// argparse: `--x` always does; `-x` does when the char after `-` is a
/// letter (negative numbers like `-1` remain usable as values); a bare
/// `-` is a value.
fn looks_like_option(s: &str) -> bool {
    if s == "-" {
        return false;
    }
    if s.starts_with("--") {
        return s.len() > 2;
    }
    s.starts_with('-')
        && s[1..]
            .chars()
            .next()
            .map(|c| c.is_ascii_alphabetic())
            .unwrap_or(false)
}

/// Parse argv after the subcommand name. `--key value`, `--key=value`,
/// `--` terminator, and known boolean flags (`store_true` names passed in
/// `bools`). Structural errors mirror argparse: a value option with no
/// value, a boolean given `=value`, and stray single-dash tokens are
/// rejected before any command runs.
pub fn parse_args(argv: &[String], bools: &[&str]) -> Result<Args, String> {
    let mut a = Args {
        positional: Vec::new(),
        opts: HashMap::new(),
        flags: HashSet::new(),
    };
    let mut i = 0;
    let mut positional_only = false;
    while i < argv.len() {
        let s = &argv[i];
        if positional_only {
            a.positional.push(s.clone());
            i += 1;
            continue;
        }
        if s == "--" {
            positional_only = true;
            i += 1;
            continue;
        }
        if let Some(rest) = s.strip_prefix("--") {
            let (key, inline) = match rest.split_once('=') {
                Some((k, v)) => (k.to_string(), Some(v.to_string())),
                None => (rest.to_string(), None),
            };
            if bools.contains(&key.as_str()) {
                if inline.is_some() {
                    return Err(format!(
                        "argument --{key}: ignored explicit argument '{inline:?}'"
                    ));
                }
                a.flags.insert(key);
                i += 1;
                continue;
            }
            let val = match inline {
                Some(v) => v,
                None => {
                    i += 1;
                    match argv.get(i) {
                        Some(v) if !looks_like_option(v) => v.clone(),
                        _ => {
                            return Err(format!("argument --{key}: expected one argument"))
                        }
                    }
                }
            };
            a.opts.entry(key).or_default().push(val);
        } else if looks_like_option(s) {
            return Err(format!("unrecognized arguments: {s}"));
        } else {
            a.positional.push(s.clone());
        }
        i += 1;
    }
    Ok(a)
}

// --- shared helpers (cli.py) ---

fn jj_root(cwd: &Path) -> Result<String, CmdError> {
    Ok(jjinfo::jj_root(cwd)?)
}

fn token_path(ledger: &Ledger) -> PathBuf {
    let repo_root = ledger.repo_root.clone();
    let jjdir = repo_root.join(".jj");
    if jjdir.is_dir() {
        jjdir.join("gj-confirm.token")
    } else {
        ledger.root.join("confirm.token")
    }
}

fn ensure_gj_ignored(repo_root: &Path) {
    let gi = repo_root.join(".gitignore");
    let existing = std::fs::read_to_string(&gi).unwrap_or_default();
    if !existing.lines().any(|l| l == ".gj/") {
        let mut content = existing.clone();
        if !content.is_empty() && !content.ends_with('\n') {
            content.push('\n');
        }
        content.push_str(".gj/\n");
        let _ = std::fs::write(&gi, content);
    }
    let _ = std::process::Command::new("jj")
        .args(["file", "untrack", ".gj"])
        .current_dir(repo_root)
        .output();
}

fn random_token_hex() -> String {
    // secrets.token_hex(16): 16 random bytes -> 32 lowercase hex chars
    let mut buf = [0u8; 16];
    if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
        use std::io::Read;
        let _ = f.read_exact(&mut buf);
        return buf.iter().map(|b| format!("{b:02x}")).collect();
    }
    // fallback (non-unix): hash time+pid, take 32 hex chars
    let h = blake3::hash(
        format!("{}:{}", records::now_ms(), std::process::id()).as_bytes(),
    )
    .to_hex()
    .to_string();
    h[..32].to_string()
}

fn require_token(ledger: &Ledger, args: &Args) -> Result<(), CmdError> {
    let tp = token_path(ledger);
    let legacy = ledger.root.join("confirm.token");
    if !tp.exists() && legacy.exists() {
        let _ = std::fs::write(&tp, format!("{}\n", random_token_hex()));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&tp, std::fs::Permissions::from_mode(0o600));
        }
        let _ = std::fs::remove_file(&legacy);
    }
    let expected = std::fs::read_to_string(&tp)
        .map_err(|_| CmdError::Msg("no confirm token found (run `gj init`)".into()))?
        .trim()
        .to_string();
    let provided = args
        .opt("token")
        .map(str::to_string)
        .or_else(|| std::env::var("GJ_CONFIRM_TOKEN").ok())
        .unwrap_or_default();
    if !const_time_eq(provided.as_bytes(), expected.as_bytes()) {
        return err("invalid or missing confirmation token (--token or GJ_CONFIRM_TOKEN)");
    }
    Ok(())
}

fn const_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn latest_of(ledger: &Ledger, rt: &str) -> Option<String> {
    ledger.latest_of(rt)
}

fn find_object<'a>(
    objs: &'a VisibleObjects,
    record_type: &str,
    matches: &[(&str, Value)],
) -> Option<(String, Value)> {
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != record_type {
            continue;
        }
        if matches.iter().all(|(k, v)| p.get(*k) == Some(v)) {
            return Some((oid.clone(), p.clone()));
        }
    }
    None
}

/// cli._resolve_typed: full id or unique prefix -> exactly one object of
/// `record_type`.
fn resolve_typed<'a>(
    objs: &'a VisibleObjects,
    prefix: &str,
    record_type: &str,
) -> Result<(String, Value), CmdError> {
    let prefix = prefix.trim();
    if prefix.is_empty() {
        return err("empty id or prefix");
    }
    let matches: Vec<(String, Value)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == record_type && oid.starts_with(prefix))
        .map(|(o, (_, p))| (o.clone(), p.clone()))
        .collect();
    if matches.len() != 1 {
        return err(format!(
            "expected exactly 1 {record_type} matching {prefix:?}, found {}",
            matches.len()
        ));
    }
    Ok(matches.into_iter().next().unwrap())
}

fn resolve_judgment(
    objs: &VisibleObjects,
    prefix: &str,
    confirmed_only: bool,
) -> Result<(String, Value), CmdError> {
    let (oid, p) = resolve_typed(objs, prefix, "Judgment")?;
    if confirmed_only && p.get("confirmation").map(Value::is_null).unwrap_or(true) {
        return err(format!("judgment {} is not confirmed", &oid[..12.min(oid.len())]));
    }
    Ok((oid, p))
}

fn resolve_confirmed(objs: &VisibleObjects, prefix: &str) -> Result<String, CmdError> {
    let (oid, _) = resolve_judgment(objs, prefix, true)?;
    Ok(oid)
}

fn resolve_confirmed_msg(objs: &VisibleObjects, prefix: &str, what: &str) -> Result<String, CmdError> {
    let (oid, p) = resolve_judgment(objs, prefix, false)?;
    if p.get("confirmation").map(Value::is_null).unwrap_or(true) {
        return err(format!("{what} {} is not confirmed", &oid[..12.min(oid.len())]));
    }
    Ok(oid)
}

/// cli._authority_for: visible non-revoked Authority granting `operation`
/// to `actor`. Revocation propagates via parent_grant (spec SE-2).
fn authority_for(
    ledger: &Ledger,
    actor: &str,
    operation: &str,
    rid: Option<&str>,
) -> Result<Option<String>, CmdError> {
    let objs = ledger.visible_objects(rid)?;
    let mut auths: HashMap<String, Value> = HashMap::new();
    let mut revoked: HashSet<String> = HashSet::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Authority" {
            auths.insert(oid.clone(), p.clone());
        } else if rt == "AuthorityChange" && p.get("kind").and_then(Value::as_str) == Some("Revoke") {
            if let Some(a) = p.get("authority").and_then(Value::as_str) {
                revoked.insert(a.to_string());
            }
        }
    }
    fn alive(aid: &str, auths: &HashMap<String, Value>, revoked: &HashSet<String>) -> bool {
        let mut seen = HashSet::new();
        let mut cur = Some(aid.to_string());
        while let Some(a) = cur {
            if !auths.contains_key(&a) || seen.contains(&a) {
                break;
            }
            if revoked.contains(&a) {
                return false;
            }
            seen.insert(a.clone());
            cur = auths[&a].get("parent_grant").and_then(Value::as_str).map(str::to_string);
        }
        true
    }
    // Python iterates dict order = visible_objects insertion order
    for (oid, (_, _)) in objs.iter_ordered() {
        let p = match auths.get(oid) {
            Some(p) => p,
            None => continue,
        };
        let principal = p.get("principal").and_then(Value::as_str).unwrap_or("");
        let ops: Vec<&str> = p
            .get("operations")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        if principal == actor && ops.contains(&operation) && alive(oid, &auths, &revoked) {
            return Ok(Some(oid.clone()));
        }
    }
    Ok(None)
}

/// cli._seal_cut: ContextSnapshot + CutRef for (head, operation).
fn seal_cut(
    _ledger: &Ledger,
    ruleset_id: &str,
    head: Option<&str>,
    operation: &str,
) -> Result<(Value, Value), CmdError> {
    let ctx = records::mk_map(
        "ContextSnapshot",
        &[
            ("as_of_revision", head.map(|h| Value::String(h.to_string())).unwrap_or(Value::Null)),
            ("operation", Value::String(operation.to_string())),
            ("ruleset", Value::String(ruleset_id.to_string())),
            ("observations", Value::Array(vec![])),
            ("inventory", Value::Array(vec![])),
            ("evidence_inputs", Value::Array(vec![])),
        ],
    )
    .map_err(CmdError::Msg)?;
    let ctx_id = records::oid("ContextSnapshot", &ctx);
    let cut = records::mk_map(
        "CutRef",
        &[
            ("ledger_revision", head.map(|h| Value::String(h.to_string())).unwrap_or(Value::Null)),
            ("operation", Value::String(operation.to_string())),
            ("context", Value::String(ctx_id)),
            ("ruleset", Value::String(ruleset_id.to_string())),
        ],
    )
    .map_err(CmdError::Msg)?;
    Ok((ctx, cut))
}

fn edge_confirmation(
    ledger: &Ledger,
    actor: &str,
    cut: &Value,
    evidence: Option<Vec<Value>>,
    auth_id: Option<String>,
) -> Result<Value, CmdError> {
    let auth_id = match auth_id {
        Some(a) => a,
        None => authority_for(ledger, actor, "ConfirmEdge", ledger.current_head()?.as_deref())?
            .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no ConfirmEdge authority")))?,
    };
    records::mk_map(
        "EdgeConfirmation",
        &[
            ("guard", records::scope_declared_empty()),
            ("recorder", Value::String(actor.to_string())),
            ("authority", records::mk_map(
                "AuthorityRef",
                &[
                    ("principal", Value::String(actor.to_string())),
                    ("grant", Value::String(auth_id)),
                    ("operation", Value::String("ConfirmEdge".to_string())),
                ],
            ).map_err(CmdError::Msg)?),
            ("evaluation_cut", cut.clone()),
            ("evidence", evidence.map(Value::Array).unwrap_or(Value::Array(vec![]))),
        ],
    )
    .map_err(CmdError::Msg)
}

/// cli._find_edge: idempotent-resend lookup — same type, endpoints,
/// canonical selected set (Resolves), unconditional guard; cut excluded.
fn find_edge(
    objs: &VisibleObjects,
    record_type: &str,
    frm: &str,
    to: &str,
    selected: Option<&[String]>,
) -> (Option<String>, Option<Value>) {
    let want_sel: Option<HashSet<String>> =
        selected.map(|s| s.iter().cloned().collect());
    let empty_scope = records::scope_declared_empty();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != record_type
            || p.get("from").and_then(Value::as_str) != Some(frm)
            || p.get("to").and_then(Value::as_str) != Some(to)
        {
            continue;
        }
        if let Some(want) = &want_sel {
            let have: HashSet<String> = p
                .get("selected")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
                .unwrap_or_default();
            if have != *want {
                continue;
            }
        }
        let guard = p
            .get("confirmation")
            .and_then(|c| c.get("guard"))
            .cloned()
            .unwrap_or(Value::Null);
        // Python compares guard dict == scope_declared_empty() payload
        if canon_eq(&guard, &empty_scope) {
            return (Some(oid.clone()), Some(p.clone()));
        }
    }
    (None, None)
}

fn canon_eq(a: &Value, b: &Value) -> bool {
    crate::canon::encode(&crate::canon::canonicalize(a))
        == crate::canon::encode(&crate::canon::canonicalize(b))
}

fn edge_replay(
    ledger: &Ledger,
    edge_oid: &str,
    extra: &[(&str, Value)],
) -> Result<Value, CmdError> {
    let mut out = serde_json::Map::new();
    let rev = ledger
        .revision_containing(edge_oid)?
        .or(ledger.current_head()?);
    out.insert(
        "revision".into(),
        rev.map(Value::String).unwrap_or(Value::Null),
    );
    out.insert("replayed".into(), Value::Bool(true));
    for (k, v) in extra {
        out.insert((*k).to_string(), v.clone());
    }
    Ok(Value::Object(out))
}

fn label_of(objs: &VisibleObjects, pid: Option<&str>) -> Value {
    crate::why::label_of_pub(objs, pid)
}

fn verdict_key_pub(j: &Value) -> crate::why::VerdictKey {
    crate::why::verdict_key_pub(j)
}

// --- jj sync (cli._sync_jj / _rewrite_txs) ---

fn rewrite_txs(
    _ledger: &Ledger,
    objs: &VisibleObjects,
    change_id: &str,
    operation: &str,
    aid: &str,
    commit_id: &str,
    root: &Path,
) -> Result<Vec<TxItem>, CmdError> {
    let mut tx = Vec::new();
    for (old_oid, (rt, old_p)) in objs.iter_ordered() {
        if rt != "ChangeAnchor" || old_p.get("change").and_then(Value::as_str) != Some(change_id) {
            continue;
        }
        if old_p.get("operation").and_then(Value::as_str) == Some(operation) {
            continue;
        }
        let old_commit = old_p
            .get("snapshot")
            .and_then(Value::as_str)
            .and_then(|sid| objs.get(sid))
            .and_then(|(_, sp)| sp.get("commit").and_then(Value::as_str))
            .map(str::to_string);
        let mut kind = "Amend";
        if let Some(oc) = &old_commit {
            if let (Ok(a), Ok(b)) = (
                jjinfo::parent_commits(oc, root),
                jjinfo::parent_commits(commit_id, root),
            ) {
                let mut a = a;
                let mut b = b;
                a.sort();
                b.sort();
                if a != b {
                    kind = "Rebase";
                }
            }
        }
        let mapping = records::mk_map(
            "RewriteMapping",
            &[
                ("source", Value::String(old_oid.clone())),
                ("destination", Value::String(aid.to_string())),
            ],
        )
        .map_err(CmdError::Msg)?;
        let provenance = crate::canon::artifact_hash(
            format!(
                "{}\u{0}{}",
                old_p.get("operation").and_then(Value::as_str).unwrap_or(""),
                operation
            )
            .as_bytes(),
        );
        let rewrite = records::mk_map(
            "RewriteRecord",
            &[
                ("kind", Value::String(kind.to_string())),
                ("before", old_p.get("operation").cloned().unwrap_or(Value::Null)),
                ("after", Value::String(operation.to_string())),
                ("sources", Value::Array(vec![Value::String(old_oid.clone())])),
                ("destinations", Value::Array(vec![Value::String(aid.to_string())])),
                ("mappings", Value::Array(vec![mapping])),
                ("provenance", Value::String(provenance)),
            ],
        )
        .map_err(CmdError::Msg)?;
        tx.push((
            Some(format!("rewrite:{}", &old_oid[..12.min(old_oid.len())])),
            "RewriteRecord".to_string(),
            rewrite,
        ));
    }
    Ok(tx)
}

/// cli._sync_jj: ensure a ChangeAnchor for (change, current operation).
/// Publishes RealizationSnapshot + ChangeAnchor (+ RewriteRecord lineage)
/// when stale. Returns the info dict.
pub fn sync_jj(
    ledger: &mut Ledger,
    root: &Path,
    actor: &str,
    rev: &str,
) -> Result<Value, CmdError> {
    let operation = jjinfo::current_operation(root)?;
    let (change_id, commit_id) = jjinfo::rev_template(rev, root)?;
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "ChangeAnchor"
            && p.get("change").and_then(Value::as_str) == Some(change_id.as_str())
            && p.get("operation").and_then(Value::as_str) == Some(operation.as_str())
        {
            return Ok(json!({
                "published": false,
                "anchor": oid,
                "change": change_id,
                "commit": commit_id,
                "operation": operation,
                "snapshot": p.get("snapshot").cloned().unwrap_or(Value::Null),
            }));
        }
    }
    let tree = jjinfo::tree_hash(&commit_id, root)?;
    let snap = records::mk_map(
        "RealizationSnapshot",
        &[
            ("change", Value::String(change_id.clone())),
            ("operation", Value::String(operation.clone())),
            ("commit", Value::String(commit_id.clone())),
            ("tree", Value::String(tree)),
            ("captured_by", Value::String(actor.to_string())),
            ("captured_at", Value::Number(records::now_ms().into())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let sid = records::oid("RealizationSnapshot", &snap);
    let anchor = records::mk_map(
        "ChangeAnchor",
        &[
            ("change", Value::String(change_id.clone())),
            ("operation", Value::String(operation.clone())),
            ("snapshot", Value::String(sid.clone())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let aid = records::oid("ChangeAnchor", &anchor);
    let mut tx: Vec<TxItem> = vec![
        (Some("snapshot".into()), "RealizationSnapshot".into(), snap),
        (Some("anchor".into()), "ChangeAnchor".into(), anchor),
    ];
    tx.extend(rewrite_txs(ledger, &objs, &change_id, &operation, &aid, &commit_id, root)?);
    let (rid, labels) = ledger.publish(&tx, None)?;
    let rewrites: Vec<String> = labels.keys().filter(|l| l.starts_with("rewrite:")).cloned().collect();
    Ok(json!({
        "published": true,
        "revision": rid,
        "anchor": aid,
        "snapshot": sid,
        "change": change_id,
        "commit": commit_id,
        "operation": operation,
        "rewrites": rewrites,
    }))
}

// --- commands ---

pub fn cmd_init(ledger_root_hint: &Path, args: &Args) -> Result<Value, CmdError> {
    let root = jj_root(ledger_root_hint)?;
    let repo_root = PathBuf::from(&root);
    let mut ledger = ledger::create(&repo_root)?;
    let actor = args.actor();
    let head = ledger.current_head()?;

    let auth_payload = records::mk_map(
        "Authority",
        &[
            ("principal", Value::String(actor.clone())),
            ("operations", Value::Array(vec![
                Value::String("Record".into()),
                Value::String("ConfirmJudgment".into()),
                Value::String("ConfirmEdge".into()),
                Value::String("RetractLink".into()),
                Value::String("Delegate".into()),
                Value::String("ReviseRuleset".into()),
            ])),
            ("scope", records::scope_declared_empty()),
        ],
    )
    .map_err(CmdError::Msg)?;
    let auth_id = records::oid("Authority", &auth_payload);

    let ruleset_payload = records::mk_map(
        "Ruleset",
        &[
            ("vocabulary_version", Value::String(VOCABULARY_VERSION.into())),
            ("derivation_version", Value::String("derive_decision/1".into())),
            ("providers", Value::Array(vec![])),
            ("trusted_attestors", Value::Array(vec![])),
            ("reuse_rules", Value::Array(vec![])),
            ("revision_authority", records::mk_map(
                "AuthorityRef",
                &[
                    ("principal", Value::String(actor.clone())),
                    ("grant", Value::String(auth_id.clone())),
                    ("operation", Value::String("ReviseRuleset".into())),
                ],
            ).map_err(CmdError::Msg)?),
        ],
    )
    .map_err(CmdError::Msg)?;
    let ruleset_id = records::oid("Ruleset", &ruleset_payload);
    let operation = jjinfo::current_operation(&repo_root)?;
    let snapshot_payload = records::mk_map(
        "ContextSnapshot",
        &[
            ("as_of_revision", head.map(|h| Value::String(h)).unwrap_or(Value::String("genesis".into()))),
            ("operation", Value::String(operation)),
            ("ruleset", Value::String(ruleset_id.clone())),
            ("observations", Value::Array(vec![])),
            ("inventory", Value::Array(vec![])),
            ("evidence_inputs", Value::Array(vec![])),
        ],
    )
    .map_err(CmdError::Msg)?;
    let manifest_payload = records::mk_map(
        "PremiseManifest",
        &[("status", Value::String("Declared".into())), ("entries", Value::Array(vec![]))],
    )
    .map_err(CmdError::Msg)?;

    let tx: Vec<TxItem> = vec![
        (Some("authority".into()), "Authority".into(), auth_payload),
        (Some("ruleset".into()), "Ruleset".into(), ruleset_payload),
        (Some("context".into()), "ContextSnapshot".into(), snapshot_payload),
        (Some("manifest".into()), "PremiseManifest".into(), manifest_payload),
    ];
    let (_rid, labels) = ledger.publish(&tx, None)?;
    ledger.save_cfg(&[
        ("Ruleset", labels.get("ruleset").map(String::as_str).unwrap_or("")),
        ("PremiseManifest", labels.get("manifest").map(String::as_str).unwrap_or("")),
        ("Authority", labels.get("authority").map(String::as_str).unwrap_or("")),
    ])?;
    ensure_gj_ignored(&repo_root);
    let tp = token_path(&ledger);
    let _ = std::fs::write(&tp, format!("{}\n", random_token_hex()));
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&tp, std::fs::Permissions::from_mode(0o600));
    }
    let legacy = ledger.root.join("confirm.token");
    if legacy.exists() {
        let _ = std::fs::remove_file(&legacy);
    }
    Ok(json!({
        "ledger": ledger.root.to_string_lossy(),
        "revision": ledger.current_head()?,
        "authority": labels.get("authority"),
        "ruleset": labels.get("ruleset"),
        "context": labels.get("context"),
        "manifest": labels.get("manifest"),
    }))
}

struct Compared {
    label: String,
    summary: String,
    proposer: Option<String>,
    outcome: Option<String>,
    reason: Option<String>,
    milestone: Option<String>,
}

fn parse_compared(args: &Args, actor: &str) -> Result<Vec<Compared>, CmdError> {
    let mut items: Vec<Compared> = Vec::new();
    if let Some(path) = args.opt("compared-json") {
        let text = std::fs::read_to_string(path)
            .map_err(|e| CmdError::Msg(format!("cannot read {path}: {e}")))?;
        let data: Value = serde_json::from_str(&text)
            .map_err(|e| CmdError::Msg(format!("bad compared-json: {e}")))?;
        if let Some(arr) = data.get("compared").and_then(Value::as_array) {
            for c in arr {
                items.push(Compared {
                    label: c.get("label").and_then(Value::as_str).unwrap_or("").to_string(),
                    summary: c.get("summary").and_then(Value::as_str).unwrap_or("").to_string(),
                    proposer: c.get("proposer").and_then(Value::as_str).map(str::to_string),
                    outcome: c.get("outcome").and_then(Value::as_str).map(str::to_string),
                    reason: c.get("reason").and_then(Value::as_str).map(str::to_string),
                    milestone: c.get("milestone").and_then(Value::as_str).map(str::to_string),
                });
            }
        }
    }
    for spec in args.all("proposal") {
        let (label, summary) = match spec.split_once('=') {
            Some((l, s)) => (l.to_string(), s.to_string()),
            None => (spec.clone(), String::new()),
        };
        items.push(Compared {
            label,
            summary,
            proposer: None,
            outcome: None,
            reason: None,
            milestone: None,
        });
    }
    let authors: HashMap<String, String> = args
        .all("author")
        .iter()
        .filter_map(|a| a.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
        .collect();
    // Python `or` chains treat "" as absent for these fields
    for it in items.iter_mut() {
        for f in [&mut it.proposer, &mut it.outcome, &mut it.reason, &mut it.milestone] {
            if f.as_deref() == Some("") {
                *f = None;
            }
        }
    }
    for it in items.iter_mut() {
        if it.proposer.is_none() {
            it.proposer = Some(
                authors.get(&it.label).cloned().unwrap_or_else(|| actor.to_string()),
            );
        }
    }
    let outcomes: HashMap<String, String> = args
        .all("outcome")
        .iter()
        .filter_map(|a| a.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
        .collect();
    let milestones: HashMap<String, String> = args
        .all("milestone")
        .iter()
        .filter_map(|a| a.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
        .collect();
    let reasons: HashMap<String, String> = args
        .all("item-reason")
        .iter()
        .filter_map(|a| a.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
        .collect();
    let default_reason = args.opt("reason").unwrap_or("").to_string();
    for it in items.iter_mut() {
        if it.outcome.is_none() {
            it.outcome = outcomes.get(&it.label).cloned();
        }
        if it.milestone.is_none() {
            it.milestone = milestones.get(&it.label).cloned();
        }
        // reason = item.reason or item_reason[label] or args.reason or ""
        it.reason = Some(
            it.reason
                .take()
                .or_else(|| reasons.get(&it.label).cloned())
                .unwrap_or_else(|| default_reason.clone()),
        );
    }
    let missing: Vec<&str> = items
        .iter()
        .filter(|it| it.outcome.as_deref().map(str::is_empty).unwrap_or(true))
        .map(|it| it.label.as_str())
        .collect();
    if !missing.is_empty() {
        return err(format!(
            "cannot determine outcome for: {} (use --outcome LABEL=Accept|Defer|...)",
            missing.join(", ")
        ));
    }
    let bad: Vec<&str> = items
        .iter()
        .filter(|it| {
            it.label.is_empty()
                || !it
                    .label
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
        })
        .map(|it| it.label.as_str())
        .collect();
    if !bad.is_empty() {
        return err(format!(
            "proposal labels must match [A-Za-z0-9_-]+: {bad:?}"
        ));
    }
    let mut seen = HashSet::new();
    let dups: Vec<String> = items
        .iter()
        .filter(|it| !seen.insert(it.label.clone()))
        .map(|it| it.label.clone())
        .collect();
    if !dups.is_empty() {
        let mut d = dups;
        d.sort();
        d.dedup();
        return err(format!("duplicate proposal labels: {d:?}"));
    }
    Ok(items)
}

fn replay_response(ledger: &Ledger, receipt_oid: &str, receipt: &Value) -> Result<Value, CmdError> {
    let result_ids = receipt
        .get("result_ids")
        .and_then(Value::as_array)
        .map(|a| a.clone())
        .unwrap_or_default();
    let jid = result_ids
        .first()
        .and_then(Value::as_str)
        .map(str::to_string);
    let head = ledger.current_head()?;
    let objs = head
        .as_deref()
        .and_then(|h| ledger.visible_objects(Some(h)).ok())
        .unwrap_or_default();
    let mut out = serde_json::Map::new();
    out.insert("replayed".into(), Value::Bool(true));
    out.insert("via".into(), Value::String("ledger-receipt".into()));
    out.insert("judgment".into(), jid.clone().map(Value::String).unwrap_or(Value::Null));
    out.insert(
        "revision".into(),
        ledger
            .revision_containing(receipt_oid)?
            .map(Value::String)
            .unwrap_or(Value::Null),
    );
    if let Some(jid) = jid {
        if let Some((_, j)) = objs.get(&jid) {
            let target = j.get("target").cloned().unwrap_or(Value::Null);
            let anchor = target.get("anchor").cloned().unwrap_or(Value::Null);
            out.insert("anchor".into(), anchor.clone());
            let mut proposals = Map::new();
            for d in j.get("dispositions").and_then(Value::as_array).map(|a| a.clone()).unwrap_or_default() {
                if let Some(pid) = d.get("proposal").and_then(Value::as_str) {
                    let key = label_of(&objs, Some(pid))
                        .as_str()
                        .map(str::to_string)
                        .unwrap_or_else(|| pid[..12.min(pid.len())].to_string());
                    proposals.insert(key, Value::String(pid.to_string()));
                }
            }
            out.insert("proposals".into(), Value::Object(proposals));
            out.insert(
                "evidence".into(),
                j.get("evidence")
                    .and_then(Value::as_array)
                    .and_then(|a| a.first().cloned())
                    .unwrap_or(Value::Null),
            );
            if let Some(anchor) = anchor.as_str() {
                if let Some((_, ap)) = objs.get(anchor) {
                    if let Some(snap) = ap.get("snapshot").and_then(Value::as_str) {
                        if let Some((_, sp)) = objs.get(snap) {
                            out.insert("change".into(), sp.get("change").cloned().unwrap_or(Value::Null));
                            out.insert("commit".into(), sp.get("commit").cloned().unwrap_or(Value::Null));
                            out.insert("operation".into(), sp.get("operation").cloned().unwrap_or(Value::Null));
                        }
                    }
                }
            }
        }
    }
    Ok(Value::Object(out))
}

pub fn cmd_decide(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let event_id = args.opt("event-id").map(str::to_string);

    // idempotent resend BEFORE any jj observation (spec ID-5)
    let reason = args
        .opt("reason")
        .ok_or_else(|| CmdError::Msg("the following arguments are required: --reason".into()))?;
    let mut input_digest: Option<String> = None;
    if let Some(eid) = &event_id {
        // absent repeatable flags are null (argparse default None), not []
        let opt_list = |k: &str| -> Value {
            args.opts.get(k).map(|v| json!(v)).unwrap_or(Value::Null)
        };
        let compared_text = match args.opt("compared-json") {
            Some(p) => Some(
                std::fs::read_to_string(p)
                    .map_err(|e| CmdError::Msg(format!("cannot read {p}: {e}")))?,
            ),
            None => None,
        };
        let digest_input = json!({
            "reason": reason,
            "claim": args.opt("claim"),
            "level": args.opt("level").unwrap_or("Level2"),
            "conclusion": args.opt("conclusion").unwrap_or("Integrate"),
            "actor": actor,
            "proposal": opt_list("proposal"),
            "author": opt_list("author"),
            "compared": compared_text,
            "outcome": opt_list("outcome"),
            "item_reason": opt_list("item-reason"),
            "milestone": opt_list("milestone"),
            "milestone_flag": args.opt("milestone-flag"),
            "evidence_cmd": args.opt("evidence-cmd"),
            "evidence_claim": args.opt("evidence-claim"),
            "evidence_method": args.opt("evidence-method"),
            "replayable": args.flag("replayable"),
        });
        // Python: json.dumps(..., sort_keys=True, ensure_ascii=False)
        // hashed via canon.artifact_hash of the UTF-8 bytes
        let text = crate::canon::py_json_dumps(&digest_input);
        input_digest = Some(crate::canon::artifact_hash(text.as_bytes()));
        if let Some(prior) = ledger.idem_lookup("decide", eid) {
            if prior.get("input_digest").and_then(Value::as_str) == input_digest.as_deref() {
                let mut out = prior.get("result").cloned().unwrap_or(Value::Null);
                if let Some(o) = out.as_object_mut() {
                    o.insert("replayed".into(), Value::Bool(true));
                }
                return Ok(out);
            }
            return err(format!("event id {eid:?} already used with different input"));
        }
        if let Some((roid, receipt)) = ledger.receipt_lookup("decide", eid)? {
            if receipt.get("input_digest").and_then(Value::as_str) == input_digest.as_deref() {
                return replay_response(&ledger, &roid, &receipt);
            }
            return err(format!("event id {eid:?} already used with different input"));
        }
    }

    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let info = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
    let anchor_id = info.get("anchor").and_then(Value::as_str).unwrap_or("").to_string();
    let change_id = info.get("change").and_then(Value::as_str).unwrap_or("").to_string();
    let commit_id = info.get("commit").and_then(Value::as_str).unwrap_or("").to_string();
    let operation = info.get("operation").and_then(Value::as_str).unwrap_or("").to_string();

    let head = ledger.current_head()?;
    let ruleset_id = latest_of(&ledger, "Ruleset")
        .ok_or_else(|| CmdError::Msg("no Ruleset in ledger (run `gj init` first)".into()))?;

    // --conflict mode: judgment targets a Conflict
    let conflict_arg = args.opt("conflict");
    let mut conflict_target: Option<Value> = None;
    let mut conflict_id: Option<String> = None;
    if let Some(carg) = conflict_arg {
        if args.opt("compared-json").is_some()
            || !args.all("proposal").is_empty()
            || args.opt("evidence-cmd").is_some()
        {
            return err("--conflict cannot be combined with --compared-json, --proposal, or --evidence-cmd");
        }
        let cobj = ledger.visible_objects(head.as_deref())?;
        let (cid, _) = resolve_typed(&cobj, carg, "Conflict")?;
        conflict_id = Some(cid.clone());
        conflict_target = Some(records::subject("conflict", &[("conflict", Value::String(cid))]));
    }

    // --- evidence capsule (optional) ---
    let mut capsule_payload: Option<Value> = None;
    let mut obs_payload: Option<Value> = None;
    let mut evidence_id: Option<String> = None;
    if let Some(ecmd) = args.opt("evidence-cmd") {
        if conflict_target.is_some() {
            // Python: `if args.evidence_cmd and not conflict_target` — combined with --conflict is rejected above
        } else {
            let out = std::process::Command::new("sh")
                .arg("-c")
                .arg(ecmd)
                .output()
                .map_err(|e| CmdError::Msg(format!("evidence command failed: {e}")))?;
            if !out.status.success() {
                return err(format!(
                    "evidence command failed with exit code {}; refusing to attach it to a success claim",
                    out.status.code().unwrap_or(-1)
                ));
            }
            let mut buf = format!("exit_code: 0\n\n").into_bytes();
            buf.extend_from_slice(&out.stdout);
            buf.extend_from_slice(&out.stderr);
            let artifact_hash = ledger.put_artifact(&buf)?;
            let replay_spec = if args.flag("replayable") {
                let cmd_hash = ledger.put_artifact(ecmd.as_bytes())?;
                Some(records::mk_map(
                    "ReplaySpec",
                    &[
                        ("runner", Value::String("local-shell".into())),
                        ("environment", Value::String("local".into())),
                        ("criterion", Value::String(cmd_hash.clone())),
                        ("closure", Value::Array(vec![
                            Value::String(artifact_hash.clone()),
                            Value::String(cmd_hash),
                        ])),
                    ],
                ).map_err(CmdError::Msg)?)
            } else {
                None
            };
            let target_ref = records::subject("change_anchor", &[("anchor", Value::String(anchor_id.clone()))]);
            let capsule = records::mk_map(
                "EvidenceCapsule",
                &[
                    ("target", target_ref),
                    ("claim", records::claim(
                        "Observation",
                        args.opt("evidence-claim")
                            .filter(|s| !s.is_empty())
                            .unwrap_or(ecmd),
                        None,
                    )),
                    ("scope", records::scope_declared_empty()),
                    ("premises", latest_of(&ledger, "PremiseManifest").map(Value::String).unwrap_or(Value::Null)),
                    ("acquired_by", Value::String(actor.clone())),
                    ("method", Value::String(
                        args.opt("evidence-method")
                            .filter(|s| !s.is_empty())
                            .unwrap_or("command")
                            .to_string(),
                    )),
                    ("captured_at", Value::Number(records::now_ms().into())),
                    ("support_strength", Value::String("Direct".into())),
                    ("artifact", Value::String(artifact_hash.clone())),
                    ("replay_spec", replay_spec.unwrap_or(Value::Null)),
                ],
            ).map_err(CmdError::Msg)?;
            evidence_id = Some(records::oid("EvidenceCapsule", &capsule));
            capsule_payload = Some(capsule);
            obs_payload = Some(records::mk_map(
                "EvidenceObservation",
                &[
                    ("evidence", Value::String(evidence_id.clone().unwrap())),
                    ("available_artifacts", Value::Array(vec![Value::String(artifact_hash)])),
                    ("runner_available", Value::Bool(true)),
                    ("environment_available", Value::Bool(true)),
                    ("criterion_available", Value::Bool(true)),
                    ("trusted_attestations", Value::Array(vec![])),
                ],
            ).map_err(CmdError::Msg)?);
        }
    }

    // --- context snapshot for this decision cut ---
    // (decide's snapshot carries evidence_inputs, unlike _seal_cut)
    let evidence_inputs = match &obs_payload {
        Some(o) => Value::Array(vec![o.clone()]),
        None => Value::Array(vec![]),
    };
    let ctx_payload = records::mk_map(
        "ContextSnapshot",
        &[
            ("as_of_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
            ("operation", Value::String(operation.clone())),
            ("ruleset", Value::String(ruleset_id.clone())),
            ("observations", Value::Array(vec![])),
            ("inventory", Value::Array(vec![])),
            ("evidence_inputs", evidence_inputs),
        ],
    ).map_err(CmdError::Msg)?;
    let context_id = records::oid("ContextSnapshot", &ctx_payload);
    let cut = records::mk_map(
        "CutRef",
        &[
            ("ledger_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
            ("operation", Value::String(operation.clone())),
            ("context", Value::String(context_id)),
            ("ruleset", Value::String(ruleset_id.clone())),
        ],
    ).map_err(CmdError::Msg)?;

    let compared = parse_compared(args, &actor)?;
    let target_ref = conflict_target.clone().unwrap_or_else(||
        records::subject("change_anchor", &[("anchor", Value::String(anchor_id.clone()))]));

    let mut tx: Vec<TxItem> = vec![(
        Some("context".into()),
        "ContextSnapshot".into(),
        ctx_payload.clone(),
    )];
    if let Some(cap) = &capsule_payload {
        tx.push((Some("evidence".into()), "EvidenceCapsule".into(), cap.clone()));
    }

    let mut proposal_ids: Map<String, Value> = Map::new();
    let mut disposition_payloads: Vec<Value> = Vec::new();
    for it in &compared {
        let prop = records::mk_map(
            "Proposal",
            &[
                ("target", target_ref.clone()),
                ("proposer", Value::String(it.proposer.clone().unwrap_or_else(|| actor.clone()))),
                ("content", records::claim(
                    "DesignChoice",
                    &format!("[{}] {}", it.label, it.summary),
                    None,
                )),
                ("reason", records::reason(
                    it.reason
                        .as_deref()
                        .filter(|s| !s.is_empty())
                        .unwrap_or(&it.summary),
                    &[],
                )),
                ("start_cut", cut.clone()),
            ],
        ).map_err(CmdError::Msg)?;
        let pid = records::oid("Proposal", &prop);
        proposal_ids.insert(it.label.clone(), Value::String(pid.clone()));
        tx.push((Some(format!("proposal:{}", it.label)), "Proposal".into(), prop));
        let disp = records::mk_map(
            "Disposition",
            &[
                ("proposal", Value::String(pid)),
                ("outcome", Value::String(it.outcome.clone().unwrap_or_default())),
                ("reason", records::reason(
                    it.reason
                        .as_deref()
                        .filter(|s| !s.is_empty())
                        .unwrap_or(&it.summary),
                    &[],
                )),
                ("adopted_parts", Value::Array(vec![])),
                ("milestone", it.milestone.clone().map(Value::String).unwrap_or(Value::Null)),
            ],
        ).map_err(CmdError::Msg)?;
        disposition_payloads.push(disp);
    }

    let judgment_payload = records::mk_map(
        "Judgment",
        &[
            ("target", target_ref.clone()),
            ("level", Value::String(args.opt("level").unwrap_or("Level2").to_string())),
            ("conclusion", Value::String(args.opt("conclusion").unwrap_or("Integrate").to_string())),
            ("claim", records::claim(
                "DesignChoice",
                args.opt("claim")
                    .filter(|s| !s.is_empty())
                    .unwrap_or(reason),
                None,
            )),
            ("reason", records::reason(reason, &[])),
            ("scope", records::scope_declared_empty()),
            ("premises", latest_of(&ledger, "PremiseManifest").map(Value::String).unwrap_or(Value::Null)),
            ("evidence", evidence_id.clone().map(|e| Value::Array(vec![Value::String(e)])).unwrap_or(Value::Array(vec![]))),
            ("recorder", Value::String(actor.clone())),
            ("confirmation", Value::Null),
            ("acceptance", records::mk_map(
                "Acceptance",
                &[
                    ("strength", Value::String("Strong".into())),
                    ("maturity", Value::String("Initial".into())),
                    ("defeat_tolerance", Value::String("Ordinary".into())),
                ],
            ).map_err(CmdError::Msg)?),
            ("vocabulary_version", Value::String(VOCABULARY_VERSION.into())),
            ("evaluation_cut", cut.clone()),
            ("derived_from", Value::Array(vec![])),
            ("supersedes", Value::Array(vec![])),
            ("dispositions", Value::Array(disposition_payloads)),
            ("milestone", args.opt("milestone-flag").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
        ],
    ).map_err(CmdError::Msg)?;
    let judgment_id = records::oid("Judgment", &judgment_payload);
    tx.push((Some("judgment".into()), "Judgment".into(), judgment_payload));
    if conflict_target.is_none() {
        tx.push((
            Some("link".into()),
            "RealizationLink".into(),
            records::mk_map(
                "RealizationLink",
                &[
                    ("judgment", Value::String(judgment_id.clone())),
                    ("anchor", Value::String(anchor_id.clone())),
                    ("role", Value::String("Implement".into())),
                    ("recorder", Value::String(actor.clone())),
                ],
            ).map_err(CmdError::Msg)?,
        ));
    }

    let rid;
    if let Some(eid) = &event_id {
        let digest = input_digest.clone().unwrap_or_default();
        match ledger.publish_idempotent(
            &tx,
            head.as_deref(),
            "decide",
            eid,
            &digest,
            &[judgment_id.clone()],
        )? {
            PublishOutcome::Replayed { receipt } => {
                // receipt oid for _revision_containing
                let roid = records::oid("IngestReceipt", &receipt);
                return replay_response(&ledger, &roid, &receipt);
            }
            PublishOutcome::Published { rid: r, .. } => rid = r,
        }
    } else {
        match ledger.publish(&tx, head.as_deref()) {
            Ok((r, _)) => rid = r,
            Err(LedgerError(msg)) if msg.starts_with("StaleParent") => {
                return err("ledger head moved while evaluating this decision; re-run `gj decide` to re-evaluate against the new cut");
            }
            Err(e) => return Err(e.into()),
        }
    }
    ledger.save_cfg(&[
        ("Ruleset", &ruleset_id),
        ("PremiseManifest", latest_of(&ledger, "PremiseManifest").as_deref().unwrap_or("")),
    ])?;
    let mut result = serde_json::Map::new();
    result.insert("revision".into(), Value::String(rid));
    result.insert("judgment".into(), Value::String(judgment_id.clone()));
    result.insert("anchor".into(), Value::String(anchor_id.clone()));
    result.insert("change".into(), Value::String(change_id));
    result.insert("commit".into(), Value::String(commit_id));
    result.insert("operation".into(), Value::String(operation));
    result.insert("proposals".into(), Value::Object(proposal_ids));
    result.insert(
        "evidence".into(),
        evidence_id.map(Value::String).unwrap_or(Value::Null),
    );
    if let Some(cid) = &conflict_id {
        result.insert("conflict".into(), Value::String(cid.clone()));
    }
    let result_v = Value::Object(result);
    if let Some(eid) = &event_id {
        ledger.idem_store("decide", eid, input_digest.as_deref().unwrap_or(""), &result_v)?;
    }
    Ok(result_v)
}

pub fn cmd_confirm(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let judgment_prefix = args.positional.first().cloned().unwrap_or_default();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;

    let ruleset_id = latest_of(&ledger, "Ruleset");
    let auth_id = authority_for(&ledger, &actor, "ConfirmJudgment", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!(
            "principal {actor:?} holds no ConfirmJudgment authority; candidate left unconfirmed"
        )))?;

    let objs = ledger.visible_objects(head.as_deref())?;
    let matches: Vec<(String, Value)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, p))| {
            rt == "Judgment"
                && oid.starts_with(&judgment_prefix)
                && p.get("confirmation").map(Value::is_null).unwrap_or(true)
        })
        .map(|(o, (_, p))| (o.clone(), p.clone()))
        .collect();
    if matches.len() != 1 {
        return err(format!(
            "expected exactly 1 unconfirmed candidate matching {judgment_prefix:?}, found {}",
            matches.len()
        ));
    }
    let (old_oid, old) = matches.into_iter().next().unwrap();

    // idempotent replay: confirmed descendant of the candidate?
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Judgment"
            && !p.get("confirmation").map(Value::is_null).unwrap_or(true)
            && p.get("derived_from")
                .and_then(Value::as_array)
                .map(|a| a.iter().any(|d| d.as_str() == Some(old_oid.as_str())))
                .unwrap_or(false)
        {
            return Ok(json!({
                "revision": head,
                "candidate": old_oid,
                "judgment": oid,
                "confirmed_by": p.get("recorder").cloned().unwrap_or(Value::Null),
                "replayed": true,
            }));
        }
    }

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx_payload, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let ctx_id = records::oid("ContextSnapshot", &ctx_payload);
    let _ = ctx_id;

    // new_payload = dict(old) with overrides
    let mut new_payload = old.as_object().cloned().unwrap_or_default();
    let mut derived: Vec<String> = old
        .get("derived_from")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default();
    derived.push(old_oid.clone());
    derived.sort();
    derived.dedup();
    new_payload.insert(
        "derived_from".into(),
        Value::Array(derived.into_iter().map(Value::String).collect()),
    );
    new_payload.insert(
        "confirmation".into(),
        records::mk_map(
            "AuthorityRef",
            &[
                ("principal", Value::String(actor.clone())),
                ("grant", Value::String(auth_id.clone())),
                ("operation", Value::String("ConfirmJudgment".into())),
            ],
        ).map_err(CmdError::Msg)?,
    );
    new_payload.insert("evaluation_cut".into(), cut);
    new_payload.insert("recorder".into(), Value::String(actor.clone()));
    let new_jpayload = Value::Object(new_payload);
    let new_jid = records::oid("Judgment", &new_jpayload);

    let mut tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx_payload),
        (Some("judgment".into()), "Judgment".into(), new_jpayload),
    ];
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "RealizationLink"
            && p.get("judgment").and_then(Value::as_str) == Some(old_oid.as_str())
        {
            tx.push((
                Some("link".into()),
                "RealizationLink".into(),
                records::mk_map(
                    "RealizationLink",
                    &[
                        ("judgment", Value::String(new_jid.clone())),
                        ("anchor", p.get("anchor").cloned().unwrap_or(Value::Null)),
                        ("role", p.get("role").cloned().unwrap_or(Value::String("Implement".into()))),
                        ("recorder", Value::String(actor.clone())),
                    ],
                ).map_err(CmdError::Msg)?,
            ));
            let _ = oid;
        }
    }
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj confirm`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "candidate": old_oid,
        "judgment": new_jid,
        "confirmed_by": actor,
    }))
}

fn authority_decision_judgment(
    target_ref: Value,
    summary: &str,
    actor: &str,
    grant_id: &str,
    cut: &Value,
    manifest_id: Option<String>,
    derived_from: &[String],
) -> Result<(Value, String), CmdError> {
    let mut derived_sorted = derived_from.to_vec();
    derived_sorted.sort();
    let payload = records::mk_map(
        "Judgment",
        &[
            ("target", target_ref),
            ("level", Value::String("Level2".into())),
            ("conclusion", Value::String("Accept".into())),
            ("claim", records::claim("DesignChoice", summary, None)),
            ("reason", records::reason(summary, &[])),
            ("scope", records::scope_declared_empty()),
            ("premises", manifest_id.map(Value::String).unwrap_or(Value::Null)),
            ("evidence", Value::Array(vec![])),
            ("recorder", Value::String(actor.to_string())),
            ("confirmation", records::mk_map(
                "AuthorityRef",
                &[
                    ("principal", Value::String(actor.to_string())),
                    ("grant", Value::String(grant_id.to_string())),
                    ("operation", Value::String("Delegate".into())),
                ],
            ).map_err(CmdError::Msg)?),
            ("acceptance", records::mk_map(
                "Acceptance",
                &[
                    ("strength", Value::String("Strong".into())),
                    ("maturity", Value::String("Initial".into())),
                    ("defeat_tolerance", Value::String("Ordinary".into())),
                ],
            ).map_err(CmdError::Msg)?),
            ("vocabulary_version", Value::String(VOCABULARY_VERSION.into())),
            ("evaluation_cut", cut.clone()),
            ("derived_from", Value::Array(
                derived_sorted.iter().cloned().map(Value::String).collect(),
            )),
            ("supersedes", Value::Array(vec![])),
            ("dispositions", Value::Array(vec![])),
        ],
    ).map_err(CmdError::Msg)?;
    let id = records::oid("Judgment", &payload);
    Ok((payload, id))
}

pub fn cmd_grant(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let granter = authority_for(&ledger, &actor, "Delegate", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no Delegate authority")))?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let j_oid = resolve_confirmed(&objs, args.opt("judgment").unwrap_or(""))?;

    let granter_p = objs.get(&granter).map(|(_, p)| p.clone()).unwrap_or(Value::Null);
    let granter_ops: HashSet<String> = granter_p
        .get("operations")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default();
    let ops: Vec<String> = match args.opt("ops") {
        Some(spec) => {
            let mut v: Vec<String> = spec
                .split(',')
                .map(|o| o.trim().to_string())
                .filter(|o| !o.is_empty())
                .collect();
            v.sort();
            v.dedup();
            v
        }
        None => {
            let mut v: Vec<String> = granter_ops.iter().cloned().collect();
            v.sort();
            v
        }
    };
    let extra: Vec<&String> = ops.iter().filter(|o| !granter_ops.contains(*o)).collect();
    if !extra.is_empty() {
        return err(format!(
            "cannot delegate operations the granter does not hold: {extra:?}"
        ));
    }
    let to = args.opt("to").ok_or_else(|| CmdError::Msg("--to is required".into()))?.to_string();

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let auth_payload = records::mk_map(
        "Authority",
        &[
            ("principal", Value::String(to.clone())),
            ("operations", Value::Array(ops.iter().cloned().map(Value::String).collect())),
            ("scope", records::scope_declared_empty()),
            ("grantor", Value::String(actor.clone())),
            ("grant_cut", cut.clone()),
            ("parent_grant", Value::String(granter.clone())),
        ],
    ).map_err(CmdError::Msg)?;
    let new_auth = records::oid("Authority", &auth_payload);
    let (j_payload, j_id) = authority_decision_judgment(
        records::subject("authority", &[("authority", Value::String(new_auth.clone()))]),
        &format!("Delegate {} to {}", ops.join(", "), to),
        &actor,
        &granter,
        &cut,
        latest_of(&ledger, "PremiseManifest"),
        &[j_oid],
    )?;
    let change = records::mk_map(
        "AuthorityChange",
        &[
            ("kind", Value::String("Grant".into())),
            ("authority", Value::String(new_auth.clone())),
            ("judgment", Value::String(j_id.clone())),
            ("recorder", Value::String(actor.clone())),
        ],
    ).map_err(CmdError::Msg)?;
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("authority".into()), "Authority".into(), auth_payload),
        (Some("judgment".into()), "Judgment".into(), j_payload),
        (Some("authchange".into()), "AuthorityChange".into(), change),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj grant`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "authority": new_auth,
        "judgment": j_id,
        "granted_to": to,
        "operations": ops,
    }))
}

pub fn cmd_revoke(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let granter = authority_for(&ledger, &actor, "Delegate", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no Delegate authority")))?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let j_oid = resolve_confirmed(&objs, args.opt("judgment").unwrap_or(""))?;

    let auth_prefix = args.opt("authority").unwrap_or("");
    let auth_matches: Vec<(String, Value)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == "Authority" && oid.starts_with(auth_prefix))
        .map(|(o, (_, p))| (o.clone(), p.clone()))
        .collect();
    if auth_matches.len() != 1 {
        return err(format!(
            "expected exactly 1 authority matching {auth_prefix:?}, found {}",
            auth_matches.len()
        ));
    }
    let (target_auth, target_p) = auth_matches.into_iter().next().unwrap();
    if target_p.get("parent_grant").map(Value::is_null).unwrap_or(true) {
        return err(format!(
            "authority {} is the root grant; revoking it requires a dedicated admin operation (not implemented)",
            &target_auth[..12.min(target_auth.len())]
        ));
    }
    // descendant check: target's parent_grant chain must pass through granter
    let mut chain = Some(target_auth.clone());
    let mut seen = HashSet::new();
    let mut descendant = false;
    while let Some(c) = chain {
        if !objs.map.contains_key(&c) || seen.contains(&c) {
            break;
        }
        seen.insert(c.clone());
        if c == granter {
            descendant = true;
            break;
        }
        chain = objs.get(&c).and_then(|(_, p)| p.get("parent_grant"))
            .and_then(Value::as_str).map(str::to_string);
    }
    if !descendant {
        return err(format!(
            "authority {} is outside {actor:?}'s delegation subtree; only descendant grants can be revoked (root authority requires a dedicated admin operation)",
            &target_auth[..12.min(target_auth.len())]
        ));
    }
    let already = objs.iter_ordered().any(|(_, (rt, p))| {
        rt == "AuthorityChange"
            && p.get("kind").and_then(Value::as_str) == Some("Revoke")
            && p.get("authority").and_then(Value::as_str) == Some(target_auth.as_str())
    });
    if already {
        return err(format!("authority {} already revoked", &target_auth[..12.min(target_auth.len())]));
    }

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let (j_payload, j_id) = authority_decision_judgment(
        records::subject("authority", &[("authority", Value::String(target_auth.clone()))]),
        &format!(
            "Revoke authority of {}",
            target_p.get("principal").and_then(Value::as_str).unwrap_or("")
        ),
        &actor,
        &granter,
        &cut,
        latest_of(&ledger, "PremiseManifest"),
        &[j_oid],
    )?;
    let change = records::mk_map(
        "AuthorityChange",
        &[
            ("kind", Value::String("Revoke".into())),
            ("authority", Value::String(target_auth.clone())),
            ("judgment", Value::String(j_id.clone())),
            ("recorder", Value::String(actor.clone())),
        ],
    ).map_err(CmdError::Msg)?;
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("judgment".into()), "Judgment".into(), j_payload),
        (Some("authchange".into()), "AuthorityChange".into(), change),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj revoke`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "revoked": target_auth,
        "judgment": j_id,
        "principal": target_p.get("principal").cloned().unwrap_or(Value::Null),
    }))
}

// --- conflict candidates (read-only) ---

fn confirmed_by_target(objs: &VisibleObjects) -> HashMap<String, Vec<(String, Value)>> {
    let mut groups: HashMap<String, Vec<(String, Value)>> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "Judgment" || p.get("confirmation").map(Value::is_null).unwrap_or(true) {
            continue;
        }
        let target = p.get("target").cloned().unwrap_or(Value::Null);
        let mut key: Option<String> = None;
        if let Some(anchor) = target.get("anchor").and_then(Value::as_str) {
            if let Some((_, ap)) = objs.get(anchor) {
                if let Some(snap) = ap.get("snapshot").and_then(Value::as_str) {
                    if let Some((_, sp)) = objs.get(snap) {
                        if let Some(change) = sp.get("change").and_then(Value::as_str) {
                            key = Some(format!("change:{change}"));
                        }
                    }
                }
            }
        }
        let key = key.unwrap_or_else(|| {
            crate::canon::artifact_hash(
                &crate::canon::encode(&crate::canon::canonicalize(&target)),
            )
        });
        groups.entry(key).or_default().push((oid.clone(), p.clone()));
    }
    groups
}

pub fn cmd_conflicts(ledger: &Ledger) -> Result<Value, CmdError> {
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let mut candidates = Vec::new();
    for (_tkey, members) in confirmed_by_target(&objs) {
        let mut verdicts: HashMap<crate::why::VerdictKey, Vec<(String, Value)>> = HashMap::new();
        for (oid, p) in &members {
            verdicts.entry(verdict_key_pub(p)).or_default().push((oid.clone(), p.clone()));
        }
        if verdicts.len() < 2 {
            continue;
        }
        let mut change = Value::Null;
        if let Some(anchor) = members[0].1.get("target").and_then(|t| t.get("anchor")).and_then(Value::as_str) {
            if let Some((_, ap)) = objs.get(anchor) {
                if let Some(snap) = ap.get("snapshot").and_then(Value::as_str) {
                    if let Some((_, sp)) = objs.get(snap) {
                        change = sp.get("change").cloned().unwrap_or(Value::Null);
                    }
                }
            }
        }
        let mut js = Vec::new();
        for cluster in verdicts.values() {
            for (oid, p) in cluster {
                js.push(json!({
                    "judgment": oid,
                    "conclusion": p.get("conclusion").cloned().unwrap_or(Value::Null),
                    "claim": p.get("claim").and_then(|c| c.get("text")).cloned().unwrap_or(Value::Null),
                }));
            }
        }
        candidates.push(json!({
            "change": change,
            "kind": "candidate",
            "judgments": js,
            "distinct_verdicts": verdicts.len(),
        }));
    }
    Ok(json!({
        "cut": {"ledger_revision": head},
        "candidates": candidates,
        "note": "candidates are not conflicts; record an explicit Conflict with `gj conflict`",
    }))
}

pub fn cmd_conflict(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let kind = args.opt("kind").ok_or_else(|| CmdError::Msg("--kind is required".into()))?;
    let valid_kinds = [
        "LogicalContradiction", "ResourceInterference", "ScopeCollision",
        "ArchitecturalIncompatibility", "GoalTradeoff",
    ];
    if !valid_kinds.contains(&kind) {
        return err(format!("invalid choice: {kind:?}"));
    }

    let objs = ledger.visible_objects(head.as_deref())?;
    let mut participants: Vec<String> = Vec::new();
    for prefix in args.opt("participants").unwrap_or("").split(',') {
        let prefix = prefix.trim();
        if prefix.is_empty() {
            continue;
        }
        let (oid, p) = resolve_judgment(&objs, prefix, false)?;
        if p.get("confirmation").map(Value::is_null).unwrap_or(true) {
            return err(format!("judgment {} is not confirmed", &oid[..12.min(oid.len())]));
        }
        participants.push(oid);
    }
    participants.sort();
    participants.dedup();
    if participants.len() < 2 {
        return err("a Conflict needs at least 2 participants");
    }

    let existing: HashSet<(Vec<String>, String)> = objs
        .iter_ordered()
        .filter(|(_, (rt, _))| rt == "Conflict")
        .map(|(_, (_, p))| {
            let mut ps: Vec<String> = p
                .get("participants")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
                .unwrap_or_default();
            ps.sort();
            (
                ps,
                p.get("kind").and_then(Value::as_str).unwrap_or("").to_string(),
            )
        })
        .collect();
    if existing.contains(&(participants.clone(), kind.to_string())) {
        return Ok(json!({
            "revision": head,
            "conflict": "existing",
            "participants": participants,
            "kind": kind,
        }));
    }

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let manifest = latest_of(&ledger, "PremiseManifest");
    let conflict = records::mk_map(
        "Conflict",
        &[
            ("participants", Value::Array(participants.iter().cloned().map(Value::String).collect())),
            ("kind", Value::String(kind.to_string())),
            ("overlap", records::scope_declared_empty()),
            ("detected_at", cut),
            ("detector", Value::String(actor.clone())),
            ("detection_premises", manifest.map(Value::String).unwrap_or(Value::Null)),
            ("evidence", Value::Array(vec![])),
        ],
    ).map_err(CmdError::Msg)?;
    let cid = records::oid("Conflict", &conflict);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("conflict".into()), "Conflict".into(), conflict),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj conflict`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "conflict": cid,
        "participants": participants,
        "kind": kind,
    }))
}

pub fn cmd_defeats(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let objs = ledger.visible_objects(head.as_deref())?;
    let src = resolve_confirmed_msg(&objs, args.opt("from").unwrap_or(""), "judgment")?;
    let dst = resolve_confirmed_msg(&objs, args.opt("to").unwrap_or(""), "judgment")?;
    if src == dst {
        return err("a judgment cannot defeat itself");
    }
    let existing: HashSet<(String, String)> = objs
        .iter_ordered()
        .filter(|(_, (rt, _))| rt == "Defeats")
        .map(|(_, (_, p))| (
            p.get("from").and_then(Value::as_str).unwrap_or("").to_string(),
            p.get("to").and_then(Value::as_str).unwrap_or("").to_string(),
        ))
        .collect();
    if existing.contains(&(src.clone(), dst.clone())) {
        return Ok(json!({
            "revision": head,
            "defeats": "existing",
            "from": src,
            "to": dst,
        }));
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let conf = edge_confirmation(&ledger, &actor, &cut, None, None)?;
    let defeats = records::mk_map(
        "Defeats",
        &[
            ("from", Value::String(src.clone())),
            ("to", Value::String(dst.clone())),
            ("confirmation", conf),
        ],
    ).map_err(CmdError::Msg)?;
    let did = records::oid("Defeats", &defeats);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("defeats".into()), "Defeats".into(), defeats),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj defeats`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "defeats": did,
        "from": src,
        "to": dst,
    }))
}

pub fn cmd_resolves(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let objs = ledger.visible_objects(head.as_deref())?;
    let (jid, jp) = resolve_judgment(&objs, args.opt("judgment").unwrap_or(""), false)?;
    if jp.get("confirmation").map(Value::is_null).unwrap_or(true) {
        return err(format!("judgment {} is not confirmed", &jid[..12.min(jid.len())]));
    }
    let (cid, cp) = resolve_typed(&objs, args.opt("conflict").unwrap_or(""), "Conflict")?;
    if cp.get("kind").and_then(Value::as_str) == Some("GoalTradeoff") {
        return err("GoalTradeoff requires AcknowledgesTension, not Resolves");
    }
    // the resolving judgment must target THIS conflict
    let jt = jp.get("target").cloned().unwrap_or(Value::Null);
    if jt.get("kind").and_then(Value::as_str) != Some("conflict")
        || jt.get("conflict").and_then(Value::as_str) != Some(cid.as_str())
    {
        return err(format!(
            "judgment {} does not target conflict {}",
            &jid[..12.min(jid.len())],
            &cid[..12.min(cid.len())]
        ));
    }
    let participants: HashSet<String> = cp
        .get("participants")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default();
    if participants.contains(&jid) {
        return err("the resolving judgment must not be a participant of its own conflict");
    }
    let mut resolved_set: HashSet<String> = HashSet::new();
    for prefix in args.opt("selected").unwrap_or("").split(',') {
        let prefix = prefix.trim();
        if prefix.is_empty() {
            continue;
        }
        let (oid, _) = resolve_judgment(&objs, prefix, false)?;
        if !participants.contains(&oid) {
            return err(format!("{} is not a participant of {}", &oid[..12.min(oid.len())], &cid[..12.min(cid.len())]));
        }
        resolved_set.insert(oid);
    }
    if resolved_set.is_empty() {
        return err("--selected must name at least one participant");
    }
    let mut resolved: Vec<String> = resolved_set.into_iter().collect();
    resolved.sort();

    // inputs + authority verified; resend check BEFORE sealing a new cut
    let edge_auth = authority_for(&ledger, &actor, "ConfirmEdge", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no ConfirmEdge authority")))?;
    let (edge_oid, _edge) = find_edge(&objs, "Resolves", &jid, &cid, Some(&resolved));
    if let Some(eoid) = edge_oid {
        return edge_replay(&ledger, &eoid, &[
            ("resolves", Value::String(eoid.clone())),
            ("judgment", Value::String(jid.clone())),
            ("conflict", Value::String(cid.clone())),
            ("selected", Value::Array(resolved.iter().cloned().map(Value::String).collect())),
        ]);
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let conf = edge_confirmation(&ledger, &actor, &cut, None, Some(edge_auth))?;
    let resolves = records::mk_map(
        "Resolves",
        &[
            ("from", Value::String(jid.clone())),
            ("to", Value::String(cid.clone())),
            ("confirmation", conf),
            ("selected", Value::Array(resolved.iter().cloned().map(Value::String).collect())),
        ],
    ).map_err(CmdError::Msg)?;
    let rid_edge = records::oid("Resolves", &resolves);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("resolves".into()), "Resolves".into(), resolves),
    ];
    match ledger.publish(&tx, head.as_deref()) {
        Ok((new_head, _)) => Ok(json!({
            "revision": new_head,
            "resolves": rid_edge,
            "judgment": jid,
            "conflict": cid,
            "selected": resolved,
        })),
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            let objs2 = ledger.visible_objects(ledger.current_head()?.as_deref())?;
            let (eo2, _) = find_edge(&objs2, "Resolves", &jid, &cid, Some(&resolved));
            if let Some(eoid) = eo2 {
                return edge_replay(&ledger, &eoid, &[
                    ("resolves", Value::String(eoid.clone())),
                    ("judgment", Value::String(jid.clone())),
                    ("conflict", Value::String(cid.clone())),
                    ("selected", Value::Array(resolved.iter().cloned().map(Value::String).collect())),
                ]);
            }
            err("ledger head moved; re-run `gj resolves`")
        }
        Err(e) => Err(e.into()),
    }
}

pub fn cmd_acknowledges(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = latest_of(&ledger, "Ruleset");
    let objs = ledger.visible_objects(head.as_deref())?;
    let (jid, jp) = resolve_judgment(&objs, args.opt("judgment").unwrap_or(""), false)?;
    if jp.get("confirmation").map(Value::is_null).unwrap_or(true) {
        return err(format!("judgment {} is not confirmed", &jid[..12.min(jid.len())]));
    }
    let (cid, cp) = resolve_typed(&objs, args.opt("conflict").unwrap_or(""), "Conflict")?;
    if cp.get("kind").and_then(Value::as_str) != Some("GoalTradeoff") {
        return err("AcknowledgesTension applies to GoalTradeoff conflicts only");
    }
    let jt = jp.get("target").cloned().unwrap_or(Value::Null);
    if jt.get("kind").and_then(Value::as_str) != Some("conflict")
        || jt.get("conflict").and_then(Value::as_str) != Some(cid.as_str())
    {
        return err(format!(
            "judgment {} does not target conflict {}",
            &jid[..12.min(jid.len())],
            &cid[..12.min(cid.len())]
        ));
    }
    let participants: HashSet<String> = cp
        .get("participants")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default();
    if participants.contains(&jid) {
        return err("the acknowledging judgment must not be a participant of its own conflict");
    }
    let edge_auth = authority_for(&ledger, &actor, "ConfirmEdge", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no ConfirmEdge authority")))?;
    let (edge_oid, _e) = find_edge(&objs, "AcknowledgesTension", &jid, &cid, None);
    if let Some(eoid) = edge_oid {
        return edge_replay(&ledger, &eoid, &[
            ("acknowledges", Value::String(eoid.clone())),
            ("judgment", Value::String(jid.clone())),
            ("conflict", Value::String(cid.clone())),
        ]);
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation)?;
    let conf = edge_confirmation(&ledger, &actor, &cut, None, Some(edge_auth))?;
    let edge = records::mk_map(
        "AcknowledgesTension",
        &[
            ("from", Value::String(jid.clone())),
            ("to", Value::String(cid.clone())),
            ("confirmation", conf),
        ],
    ).map_err(CmdError::Msg)?;
    let eid = records::oid("AcknowledgesTension", &edge);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("acknowledges".into()), "AcknowledgesTension".into(), edge),
    ];
    match ledger.publish(&tx, head.as_deref()) {
        Ok((new_head, _)) => Ok(json!({
            "revision": new_head,
            "acknowledges": eid,
            "judgment": jid,
            "conflict": cid,
        })),
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            let objs2 = ledger.visible_objects(ledger.current_head()?.as_deref())?;
            let (eo2, _) = find_edge(&objs2, "AcknowledgesTension", &jid, &cid, None);
            if let Some(eoid) = eo2 {
                return edge_replay(&ledger, &eoid, &[
                    ("acknowledges", Value::String(eoid.clone())),
                    ("judgment", Value::String(jid.clone())),
                    ("conflict", Value::String(cid.clone())),
                ]);
            }
            err("ledger head moved; re-run `gj acknowledges`")
        }
        Err(e) => Err(e.into()),
    }
}

// --- evidence ---

fn find_evidence(objs: &VisibleObjects, prefix: &str) -> Result<(String, Value), CmdError> {
    let matches: Vec<(String, Value)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == "EvidenceCapsule" && oid.starts_with(prefix))
        .map(|(o, (_, p))| (o.clone(), p.clone()))
        .collect();
    if matches.len() != 1 {
        return err(format!(
            "expected exactly 1 evidence capsule matching {prefix:?}, found {}",
            matches.len()
        ));
    }
    Ok(matches.into_iter().next().unwrap())
}

pub fn cmd_evidence(ledger: &Ledger, args: &Args) -> Result<Value, CmdError> {
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (eid, ep) = find_evidence(&objs, args.positional.first().map(String::as_str).unwrap_or(""))?;
    let state = crate::why::evidence_standing_pub(ledger, &objs, &eid);
    let events: Vec<Value> = objs
        .iter_ordered()
        .filter(|(_, (rt, p))| {
            rt == "EvidenceEvent" && p.get("evidence").and_then(Value::as_str) == Some(eid.as_str())
        })
        .map(|(_, (_, p))| {
            json!({
                "kind": p.get("kind").cloned().unwrap_or(Value::Null),
                "recorder": p.get("recorder").cloned().unwrap_or(Value::Null),
                "observed_at": p.get("observed_at").cloned().unwrap_or(Value::Null),
                "reason": p.get("reason").cloned().unwrap_or(Value::Null),
                "unavailable_resource": p.get("unavailable_resource").cloned().unwrap_or(Value::Null),
            })
        })
        .collect();
    Ok(json!({
        "cut": {"ledger_revision": head},
        "evidence": eid,
        "state": state,
        "claim": ep.get("claim").and_then(|c| c.get("text")).cloned().unwrap_or(Value::Null),
        "method": ep.get("method").cloned().unwrap_or(Value::Null),
        "artifact": ep.get("artifact").cloned().unwrap_or(Value::Null),
        "replay_spec": ep.get("replay_spec").cloned().unwrap_or(Value::Null),
        "events": events,
    }))
}

pub fn cmd_evidence_event(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (eid, _) = find_evidence(&objs, args.positional.first().map(String::as_str).unwrap_or(""))?;
    let kind = args.opt("kind").ok_or_else(|| CmdError::Msg("--kind is required".into()))?;
    let valid = ["AttestationAdded", "ResourceUnavailable", "VerificationRecorded"];
    if !valid.contains(&kind) {
        return err(format!("invalid choice: {kind:?}"));
    }
    let event = records::mk_map(
        "EvidenceEvent",
        &[
            ("evidence", Value::String(eid.clone())),
            ("kind", Value::String(kind.to_string())),
            ("recorder", Value::String(actor)),
            ("observed_at", Value::Number(records::now_ms().into())),
            ("attestation", args.opt("attestation").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
            ("unavailable_resource", args.opt("resource").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
            ("verification", args.opt("verification").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
            ("reason", args.opt("reason").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
        ],
    ).map_err(CmdError::Msg)?;
    let tx: Vec<TxItem> = vec![(Some("event".into()), "EvidenceEvent".into(), event)];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj evidence-event`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "event_evidence": eid,
        "kind": kind,
    }))
}

// --- observe / premise / status ---

pub fn cmd_observe(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let rev = args.opt("rev").unwrap_or("@");
    sync_jj(&mut ledger, &repo_root, &actor, rev)
}

pub fn cmd_premise(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let path = args.positional.first().cloned().unwrap_or_default();
    let head = ledger.current_head()?;

    let premise;
    let out_key;
    if let Some(func) = args.opt("ast") {
        let fpath = repo_root.join(&path);
        if !fpath.exists() {
            return err(format!("no such file: {path}"));
        }
        let sig = match crate::premise::ast_signature(&repo_root, &path, func) {
            Ok(Some(s)) => s,
            Ok(None) => {
                return err(format!("function {func:?} not found in {path}"));
            }
            Err(r) => return err(format!("cannot record premise: {r}")),
        };
        premise = records::mk_map(
            "Premise",
            &[
                ("key", Value::String(format!("ast:{path}:{func}"))),
                ("expected", records::scalar_text(&sig)),
                ("provider", Value::String("python-ast-signature".into())),
                ("observation_condition", Value::String("signature".into())),
                ("baseline_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
            ],
        ).map_err(CmdError::Msg)?;
        out_key = premise.get("key").and_then(Value::as_str).unwrap_or("").to_string();
    } else {
        let fpath = repo_root.join(&path);
        if !fpath.exists() {
            return err(format!("no such file: {path}"));
        }
        let bytes = std::fs::read(&fpath)
            .map_err(|e| CmdError::Msg(format!("cannot read {path}: {e}")))?;
        use sha2::{Digest, Sha256};
        let digest = Sha256::digest(&bytes).iter().map(|b| format!("{b:02x}")).collect::<String>();
        premise = records::mk_map(
            "Premise",
            &[
                ("key", Value::String(args.opt("key").unwrap_or(&path).to_string())),
                ("expected", records::scalar_text(&digest)),
                ("provider", Value::String("local-file-sha256".into())),
                ("observation_condition", Value::String("sha256".into())),
                ("baseline_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
            ],
        ).map_err(CmdError::Msg)?;
        out_key = premise.get("key").and_then(Value::as_str).unwrap_or("").to_string();
    }

    // accumulate: carry over entries from the current manifest, replacing
    // same-key entries
    let mut entries = vec![premise.clone()];
    if let Some(cur_mid) = latest_of(&ledger, "PremiseManifest") {
        if let Ok((_, cur)) = ledger.get_object(&cur_mid) {
            let mut kept: Vec<Value> = cur
                .get("entries")
                .and_then(Value::as_array)
                .map(|a| a.clone())
                .unwrap_or_default()
                .into_iter()
                .filter(|e| e.get("key") != premise.get("key"))
                .collect();
            kept.extend(entries.drain(..));
            entries = kept;
        }
    }
    let manifest = records::mk_map(
        "PremiseManifest",
        &[
            ("status", Value::String("Declared".into())),
            ("entries", Value::Array(entries)),
        ],
    ).map_err(CmdError::Msg)?;
    let mid = records::oid("PremiseManifest", &manifest);
    let tx: Vec<TxItem> = vec![(Some("manifest".into()), "PremiseManifest".into(), manifest)];
    let (rid, _) = ledger.publish(&tx, None)?;
    ledger.save_cfg(&[("PremiseManifest", &mid)])?;
    Ok(json!({
        "revision": rid,
        "manifest": mid,
        "premise": {
            "key": out_key,
            "expected": premise.get("expected").and_then(|e| e.get("text_value")).cloned().unwrap_or(Value::Null),
            "provider": premise.get("provider").cloned().unwrap_or(Value::Null),
        },
    }))
}

pub fn cmd_status(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let _ = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;

    let mut out = serde_json::Map::new();
    out.insert("head".into(), head.clone().map(Value::String).unwrap_or(Value::Null));
    let mut premises_out = Vec::new();
    let mut judgments_out = Vec::new();

    let mut j_by_manifest: HashMap<Option<String>, Vec<String>> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Judgment" {
            j_by_manifest
                .entry(p.get("premises").and_then(Value::as_str).map(str::to_string))
                .or_default()
                .push(oid.clone());
        }
    }
    for (moid, (rt, man)) in objs.iter_ordered() {
        if rt != "PremiseManifest" {
            continue;
        }
        for e in man.get("entries").and_then(Value::as_array).map(|a| a.clone()).unwrap_or_default() {
            let (status, actual) = crate::premise::eval_premise(&ledger, &e);
            let mut affected: Vec<String> = j_by_manifest
                .get(&Some(moid.clone()))
                .cloned()
                .unwrap_or_default();
            affected.sort();
            premises_out.push(json!({
                "key": e.get("key").cloned().unwrap_or(Value::Null),
                "manifest": moid,
                "provider": e.get("provider").cloned().unwrap_or(Value::Null),
                "status": status.as_str(),
                "expected": e.get("expected").and_then(|x| x.get("text_value")).cloned().unwrap_or(Value::Null),
                "actual": if actual.is_empty() { Value::Null } else { Value::String(actual) },
                "affected_judgments": affected,
            }));
        }
    }

    let (change_id, _) = jjinfo::rev_template("@", &repo_root)?;
    let anchor_ids: HashSet<String> = objs
        .iter_ordered()
        .filter(|(_, (rt, p))| {
            rt == "ChangeAnchor" && p.get("change").and_then(Value::as_str) == Some(change_id.as_str())
        })
        .map(|(o, _)| o.clone())
        .collect();
    for (_, (rt, p)) in objs.iter_ordered() {
        if rt == "RealizationLink"
            && p.get("anchor")
                .and_then(Value::as_str)
                .map(|a| anchor_ids.contains(a))
                .unwrap_or(false)
        {
            if let Some(jid) = p.get("judgment").and_then(Value::as_str) {
                if let Some((_, jp)) = objs.get(jid) {
                    judgments_out.push(json!({
                        "judgment": jid,
                        "conclusion": jp.get("conclusion").cloned().unwrap_or(Value::Null),
                        "level": jp.get("level").cloned().unwrap_or(Value::Null),
                        "premises": jp.get("premises").cloned().unwrap_or(Value::Null),
                    }));
                }
            }
        }
    }
    out.insert("premises".into(), Value::Array(premises_out));
    out.insert("judgments".into(), Value::Array(judgments_out));
    Ok(Value::Object(out))
}
