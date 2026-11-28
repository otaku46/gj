//! Write-path commands — parity with gj/cli.py cmd_* functions.
//! Every command prints the same JSON shape as the Python CLI.

use crate::jjinfo::{self, JjError};
use crate::ledger::{self, GuardedValue, Ledger, LedgerError, PublishOutcome, TxItem, VisibleObjects};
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

/// cli._ruleset_of: current Ruleset = the most recently published one
/// visible at head (first Ruleset in revision-walk order, newest first).
/// Falls back to the config pointer for ledgers predating revisions.
fn ruleset_now(ledger: &Ledger) -> Result<Option<String>, CmdError> {
    let objs = ledger.visible_objects(None)?;
    for (oid, (rt, _)) in objs.iter_ordered() {
        if rt == "Ruleset" {
            return Ok(Some(oid.clone()));
        }
    }
    Ok(latest_of(ledger, "Ruleset"))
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

/// (valid_confirmed, valid_edges) at `rid` — the same publish-time
/// verified sets `why` derives (VS-1, N2-R13), shared with the write
/// path so replay/resolvers cannot accept a confirmation `why` would
/// reject. Parity with cli.py `_confirmed_sets_at`.
fn confirmed_sets_at(
    ledger: &Ledger,
    rid: Option<&str>,
) -> Result<(HashSet<String>, HashSet<String>), CmdError> {
    let rid_eff = match rid {
        Some(r) => r.to_string(),
        None => match ledger.current_head()? {
            Some(h) => h,
            None => return Ok((HashSet::new(), HashSet::new())),
        },
    };
    let objs = ledger.visible_objects(Some(&rid_eff))?;
    let revs = ledger.revision_chain(&rid_eff)?;
    let mut first_idx: HashMap<&str, usize> = HashMap::new();
    for (i, (_r, recs)) in revs.iter().enumerate() {
        for o in recs {
            first_idx.entry(o.as_str()).or_insert(i);
        }
    }
    let genesis = crate::why::genesis_authorities(ledger, &revs);
    Ok(crate::why::confirmed_sets(
        ledger,
        &objs.map,
        &revs,
        &first_idx,
        &genesis,
    ))
}

fn confirmed_set_at(ledger: &Ledger, rid: Option<&str>) -> Result<HashSet<String>, CmdError> {
    Ok(confirmed_sets_at(ledger, rid)?.0)
}

fn resolve_judgment(
    objs: &VisibleObjects,
    prefix: &str,
    confirmed_ids: Option<&HashSet<String>>,
) -> Result<(String, Value), CmdError> {
    let (oid, p) = resolve_typed(objs, prefix, "Judgment")?;
    if let Some(ids) = confirmed_ids {
        if !ids.contains(&oid) {
            return err(format!("judgment {} is not confirmed", &oid[..12.min(oid.len())]));
        }
    }
    Ok((oid, p))
}

fn resolve_confirmed(
    objs: &VisibleObjects,
    prefix: &str,
    confirmed_ids: &HashSet<String>,
) -> Result<String, CmdError> {
    let (oid, _) = resolve_judgment(objs, prefix, Some(confirmed_ids))?;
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
    // N2-R10: candidates must head a VALID delegation chain at `rid` —
    // legitimately issued, unrevoked ancestors, genesis-terminated —
    // the same contract `why` applies to retraction grants
    let rid_eff = match rid {
        Some(r) => r.to_string(),
        None => match ledger.current_head()? {
            Some(h) => h,
            None => return Ok(None),
        },
    };
    let revs = ledger.revision_chain(&rid_eff)?;
    let genesis_auths = crate::why::genesis_authorities(ledger, &revs);
    let pub_idx = crate::why::pub_index(&revs);
    let verified_rev =
        crate::why::verified_revocations(&objs.map, &revs, &genesis_auths);
    // Python iterates dict order = visible_objects insertion order
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "Authority" {
            continue;
        }
        let principal = p.get("principal").and_then(Value::as_str).unwrap_or("");
        let ops: Vec<&str> = p
            .get("operations")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        if principal == actor
            && ops.contains(&operation)
            && crate::why::delegation_chain_valid(
                &objs.map,
                oid,
                &revs,
                &pub_idx,
                &verified_rev,
                &genesis_auths,
            )
        {
            return Ok(Some(oid.clone()));
        }
    }
    Ok(None)
}

/// Commit-pinned premise observations for a ContextSnapshot sealed at
/// `operation` (parity with cli.py `_observations_at_operation`, M3):
/// values come from the @ commit realized at that op, never the
/// possibly-dirty working copy. Returns (commit, observations) — the
/// commit is recorded as observations_commit so a later `why --cut`
/// can prove the observations describe the same version it selects
/// (R9).
fn observations_at_operation(
    ledger: &Ledger,
    root: &Path,
    operation: &str,
    rid: Option<&str>,
) -> Result<(String, Vec<Value>), CmdError> {
    let (_, commit) = jjinfo::rev_template_at_op("@", operation, root)
        .map_err(|e| {
            CmdError::Msg(format!("cannot resolve working-copy commit for cut: {e}"))
        })?;
    let objs = ledger.visible_objects(rid)?;
    Ok((
        commit.clone(),
        crate::premise::capture_observations_at_commit(
            ledger, &objs, &commit,
        ),
    ))
}

/// cli._seal_cut: ContextSnapshot + CutRef for (head, operation).
/// PM-1: observations freeze the current premise/provider readings so a
/// later `why --cut` can replay this cut without re-observing.
fn seal_cut(
    ledger: &Ledger,
    ruleset_id: &str,
    head: Option<&str>,
    operation: &str,
    root: &Path,
) -> Result<(Value, Value), CmdError> {
    let (obs_commit, observations) =
        observations_at_operation(ledger, root, operation, head)?;
    let ctx = records::mk_map(
        "ContextSnapshot",
        &[
            ("as_of_revision", head.map(|h| Value::String(h.to_string())).unwrap_or(Value::Null)),
            ("operation", Value::String(operation.to_string())),
            ("ruleset", Value::String(ruleset_id.to_string())),
            ("observations_commit", Value::String(obs_commit)),
            ("observations", Value::Array(observations)),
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
    valid_edges: Option<&HashSet<String>>,
) -> (Option<String>, Option<Value>) {
    let want_sel: Option<HashSet<String>> =
        selected.map(|s| s.iter().cloned().collect());
    let empty_scope = records::scope_declared_empty();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != record_type
            || p.get("from").and_then(Value::as_str) != Some(frm)
            || p.get("to").and_then(Value::as_str) != Some(to)
            || valid_edges.map(|ve| !ve.contains(oid)).unwrap_or(false)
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

/// SE-2 (N2-R14): issuing an edge requires being the `from`
/// judgment's confirmer or holding both ConfirmJudgment and
/// ConfirmEdge at `head` — the same rule `confirmed_sets` applies
/// to edge records (parity with cli.py `_edge_confirmer_ok`).
fn edge_confirmer_ok(
    ledger: &Ledger,
    head: Option<&str>,
    objs: &VisibleObjects,
    actor: &str,
    from_jid: &str,
) -> Result<bool, CmdError> {
    if let Some((_, fp)) = objs.get(from_jid) {
        if fp
            .get("confirmation")
            .and_then(|c| c.get("principal"))
            .and_then(Value::as_str)
            == Some(actor)
        {
            return Ok(true);
        }
    }
    Ok(authority_for(ledger, actor, "ConfirmJudgment", head)?.is_some()
        && authority_for(ledger, actor, "ConfirmEdge", head)?.is_some())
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

// --- jj sync (cli._sync_jj) ---

/// cli._anchor_objs: (snapshot_id, anchor_id, snapshot, anchor) payloads
/// for one (change, operation, commit) observation.
fn anchor_objs(
    change_id: &str,
    operation: &str,
    commit_id: &str,
    actor: &str,
    root: &Path,
) -> Result<(String, String, Value, Value), CmdError> {
    let (tree, scheme) = jjinfo::tree_hash_scoped(commit_id, root)?;
    let snap = records::mk_map(
        "RealizationSnapshot",
        &[
            ("change", Value::String(change_id.to_string())),
            ("operation", Value::String(operation.to_string())),
            ("commit", Value::String(commit_id.to_string())),
            ("tree", Value::String(tree)),
            ("tree_scheme", Value::String(scheme.to_string())),
            ("captured_by", Value::String(actor.to_string())),
            ("captured_at", Value::Number(records::now_ms().into())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let sid = records::oid("RealizationSnapshot", &snap);
    let anchor = records::mk_map(
        "ChangeAnchor",
        &[
            ("change", Value::String(change_id.to_string())),
            ("operation", Value::String(operation.to_string())),
            ("snapshot", Value::String(sid.clone())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let aid = records::oid("ChangeAnchor", &anchor);
    Ok((sid, aid, snap, anchor))
}

/// cli._rewrite_kind: CA-3 kind — the op description is the cited
/// source; the parent-set diff is only a fallback.
fn rewrite_kind(desc: &str, old_commit: Option<&str>, new_commit: &str, root: &Path) -> String {
    let d = desc.to_lowercase();
    if d.contains("split") {
        return "Split".into();
    }
    if d.contains("squash") {
        return "Squash".into();
    }
    if d.contains("restore") || d.contains("undo") {
        return "Undo".into();
    }
    if d.contains("rebase") {
        return "Rebase".into();
    }
    if let Some(oc) = old_commit {
        if let (Ok(mut a), Ok(mut b)) = (
            jjinfo::parent_commits(oc, root),
            jjinfo::parent_commits(new_commit, root),
        ) {
            a.sort();
            b.sort();
            if a != b {
                return "Rebase".into();
            }
        }
    }
    "Amend".into()
}

/// cli._op_anc: proper-ancestor check on an already-fetched op map
/// {op: (parents, desc)} — ops outside the fetched window dead-end
/// the walk (N2-R4).
fn op_anc(
    opmap: &std::collections::HashMap<&str, (&Vec<String>, &str)>,
    ancestor: &str,
    descendant: &str,
) -> bool {
    if ancestor == descendant {
        return false;
    }
    let mut seen = std::collections::HashSet::new();
    let mut stack: Vec<&str> = opmap
        .get(descendant)
        .map(|(ps, _)| ps.iter().map(String::as_str).collect())
        .unwrap_or_default();
    while let Some(cur) = stack.pop() {
        if cur == ancestor {
            return true;
        }
        if !seen.insert(cur) {
            continue;
        }
        if let Some((ps, _)) = opmap.get(cur) {
            stack.extend(ps.iter().map(String::as_str));
        }
    }
    false
}

/// cli._restore_source_for: pre-undo partner anchor for an Undo
/// record's destination — a same-change anchor realizing the SAME
/// commit whose operation is a proper ancestor of the undo op on the
/// jj op graph (N2-R4). Deterministic lowest oid; None when none
/// qualifies, leaving the restored version's provenance unknown.
fn restore_source_for(
    objs: &VisibleObjects,
    dst_change: &str,
    dst_commit: &str,
    dst_oid: &str,
    after_op: &str,
    opmap: &std::collections::HashMap<&str, (&Vec<String>, &str)>,
) -> Option<String> {
    let mut cands: Vec<String> = Vec::new();
    for (oid, (rt, ap)) in objs.iter_ordered() {
        if rt != "ChangeAnchor" || oid == dst_oid {
            continue;
        }
        if ap.get("change").and_then(Value::as_str) != Some(dst_change) {
            continue;
        }
        if crate::why::anchor_commit(objs, oid).as_deref() != Some(dst_commit) {
            continue;
        }
        let Some(op) = ap.get("operation").and_then(Value::as_str) else {
            continue;
        };
        if !op_anc(opmap, op, after_op) {
            continue;
        }
        cands.push(oid.clone());
    }
    cands.sort();
    cands.into_iter().next()
}

/// cli._rewrite_tx: one RewriteRecord tx item.
fn rewrite_tx(
    kind: &str,
    before_op: &str,
    after_op: &str,
    src_oid: &str,
    dst_oid: &str,
    op_desc: &str,
    restore_source: Option<&str>,
) -> Result<TxItem, CmdError> {
    let mapping = records::mk_map(
        "RewriteMapping",
        &[
            ("source", Value::String(src_oid.to_string())),
            ("destination", Value::String(dst_oid.to_string())),
        ],
    )
    .map_err(CmdError::Msg)?;
    // provenance cites its source: op description + both operations
    let provenance = crate::canon::artifact_hash(
        format!("{op_desc}\u{0}{before_op}\u{0}{after_op}").as_bytes(),
    );
    let rewrite = records::mk_map(
        "RewriteRecord",
        &[
            ("kind", Value::String(kind.to_string())),
            ("before", Value::String(before_op.to_string())),
            ("after", Value::String(after_op.to_string())),
            ("sources", Value::Array(vec![Value::String(src_oid.to_string())])),
            ("destinations", Value::Array(vec![Value::String(dst_oid.to_string())])),
            ("mappings", Value::Array(vec![mapping])),
            ("provenance", Value::String(provenance)),
        ],
    )
    .map_err(CmdError::Msg)?;
    let mut rewrite = rewrite;
    if let Some(rs) = restore_source {
        rewrite
            .as_object_mut()
            .unwrap()
            .insert("restore_source".into(), Value::String(rs.to_string()));
    }
    Ok((
        Some(format!("rewrite:{}", &src_oid[..12.min(src_oid.len())])),
        "RewriteRecord".to_string(),
        rewrite,
    ))
}

/// cli._sync_jj: ensure a ChangeAnchor for (change, current operation).
/// CA-3 reliable correspondence: the jj op log is walked between the
/// most recent recorded operation and the current one; each op that
/// changed this change's commit gets its own snapshot+anchor+
/// RewriteRecord with that op's kind/provenance. When the recorded op
/// cannot be located in the op log, the all-prior-anchors fallback is
/// kept. Returns the info dict.
pub fn sync_jj(
    ledger: &mut Ledger,
    root: &Path,
    actor: &str,
    rev: &str,
) -> Result<Value, CmdError> {
    let (operation, op_desc) = jjinfo::current_op_info(root)?;
    // PL-5: resolve the rev AT the observed operation so the commit and
    // operation coordinates come from one pinned observation.
    let (change_id, commit_id) = jjinfo::rev_template_at_op(rev, &operation, root)?;
    // The (change, operation) anchor lookup and the publish run inside
    // one flock (publish_guarded): two concurrent observers cannot both
    // miss and publish duplicate anchors — parity with py _sync_jj.
    let decide = |_ledger: &Ledger, objs: &VisibleObjects| -> Result<GuardedValue, CmdError> {
        for (oid, (rt, p)) in objs.iter_ordered() {
            if rt == "ChangeAnchor"
                && p.get("change").and_then(Value::as_str) == Some(change_id.as_str())
                && p.get("operation").and_then(Value::as_str) == Some(operation.as_str())
            {
                // N1/R9: an existing anchor must agree with the pinned
                // observation — its snapshot must pass the shared CA-2
                // validator AND record this exact commit. A disagreement
                // means the stored record cannot be trusted.
                let snap_ref = p
                    .get("snapshot")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let sp_commit = objs
                    .get(snap_ref)
                    .and_then(|(_, sp)| sp.get("commit"))
                    .and_then(Value::as_str);
                if !jjinfo::snapshot_coords_ok(
                    objs, snap_ref, &change_id, &operation, root,
                ) || sp_commit != Some(commit_id.as_str())
                {
                    return Err(CmdError::Msg(format!(
                        "existing anchor {} snapshot disagrees with the pinned observation",
                        &oid[..oid.len().min(12)]
                    )));
                }
                return Ok(GuardedValue::Skip(json!({
                    "published": false,
                    "anchor": oid,
                    "change": change_id,
                    "commit": commit_id,
                    "operation": operation,
                    "snapshot": p.get("snapshot").cloned().unwrap_or(Value::Null),
                })));
            }
        }

    // prior anchors of this change keyed by their jj operation
    let mut prior: std::collections::HashMap<String, (String, Value)> =
        std::collections::HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "ChangeAnchor"
            && p.get("change").and_then(Value::as_str) == Some(change_id.as_str())
        {
            if let Some(op) = p.get("operation").and_then(Value::as_str) {
                prior.insert(op.to_string(), (oid.clone(), p.clone()));
            }
        }
    }

    // steps: (op_id, desc, commit_id, old_commit) chronological
    let mut steps: Vec<(String, String, String, Option<String>)> = Vec::new();
    let mut degraded = false; // ancestry unavailable -> anchor only, no mappings
    let mut chain: Option<(String, String, Option<String>)> = None; // (anchor, op, commit)
    let ops = jjinfo::op_log(root, 1000).ok();
    // op -> (parents, desc) map, also consulted by restore_source_for
    // when emitting Undo records below (N2-R4).
    let opmap: Option<std::collections::HashMap<&str, (&Vec<String>, &str)>> =
        ops.as_ref().map(|ops| {
            ops.iter()
                .map(|(o, ps, d)| (o.as_str(), (ps, d.as_str())))
                .collect()
        });
    if let (Some(_ops), false) = (&ops, prior.is_empty()) {
        // CA-3/M2: rewrite mappings may only link operations lying on
        // ONE parent-edge path from the current operation back to the
        // newest recorded anchor. A flat newest-first slice of
        // `jj op log` would linearize sibling branches at merges — an
        // op that is merely "also an ancestor" is not ordered relative
        // to the path. v0 is conservative: a branch point, a missing
        // op (truncated window), or a non-unique commit resolution
        // degrades to unknown provenance — the anchor is still
        // published, mappings are not. Parity with py _sync_jj.
        let opmap = opmap.as_ref().unwrap();
        let mut path: Vec<String> = Vec::new(); // newest -> oldest,
                                               // excl. current & pred
        let mut descs: std::collections::HashMap<String, String> =
            std::collections::HashMap::new();
        let mut pred_op: Option<String> = None;
        let mut walk_degraded = false;
        let mut seen: std::collections::HashSet<String> =
            [operation.clone()].into_iter().collect();
        let mut cur = operation.clone();
        loop {
            if cur != operation && prior.contains_key(&cur) {
                pred_op = Some(cur);
                break;
            }
            let Some((parents, desc)) = opmap.get(cur.as_str()) else {
                walk_degraded = true; // outside the fetched window
                break;
            };
            descs.insert(cur.clone(), desc.to_string());
            if cur != operation {
                path.push(cur.clone());
            }
            if parents.len() != 1 {
                // 0 parents = root without a recorded anchor;
                // >1 = merge — the path cannot be ordered uniquely
                walk_degraded = true;
                break;
            }
            let nxt = parents[0].clone();
            if seen.contains(&nxt) {
                walk_degraded = true; // op-log cycle (corrupt)
                break;
            }
            seen.insert(nxt.clone());
            cur = nxt;
        }
        if walk_degraded || pred_op.is_none() {
            degraded = true;
        } else {
            let pred_op = pred_op.unwrap();
            let (pred_oid, pred_p) = prior.get(&pred_op).unwrap();
            let snap_ref = pred_p.get("snapshot").and_then(Value::as_str);
            let snap_ok = snap_ref
                .map(|sid| objs.get(sid).is_some())
                .unwrap_or(false);
            let mut chain_commit = if snap_ok {
                objs.get(snap_ref.unwrap())
                    .and_then(|(_, sp)| sp.get("commit"))
                    .and_then(Value::as_str)
                    .map(str::to_string)
            } else {
                None
            };
            // R10: the predecessor must pass the same CA-2 checks before
            // it can SOURCE a rewrite — type, (change, operation)
            // coordinates, and tree identity. A snapshot that resolves
            // but disagrees is a KNOWN mismatch: fail before
            // publication. An absent/unresolvable snapshot or an
            // uncorroborated commit is unavailable history: the new
            // anchor still publishes, provenance stays unknown —
            // parity with py _sync_jj.
            let pc = if snap_ok {
                jjinfo::commit_at_op(&change_id, &pred_op, root)
            } else {
                None
            };
            if !snap_ok || pc.is_none() {
                degraded = true;
            } else if !jjinfo::snapshot_ref_ok(
                objs,
                snap_ref.unwrap(),
                &change_id,
                &pred_op,
            ) {
                // a resolvable but malformed reference is a KNOWN
                // mismatch — fail before publication (R11)
                return Err(CmdError::Msg(format!(
                    "recorded anchor {} snapshot disagrees with the realized commit",
                    &pred_oid[..pred_oid.len().min(12)]
                )));
            } else {
                let snap_payload = &objs.get(snap_ref.unwrap()).unwrap().1;
                let tstate = jjinfo::tree_state(snap_payload, root);
                if tstate == "Diverged"
                    || chain_commit.as_deref() != pc.as_deref()
                {
                    return Err(CmdError::Msg(format!(
                        "recorded anchor {} snapshot disagrees with the realized commit",
                        &pred_oid[..pred_oid.len().min(12)]
                    )));
                }
                if tstate == "Unavailable" {
                    // the commit resolves but its tree cannot be
                    // corroborated — unavailable history degrades to
                    // unknown provenance, it is NOT a mismatch
                    degraded = true;
                }
            }
            if !degraded {
                chain = Some((
                    pred_oid.clone(),
                    pred_op.clone(),
                    chain_commit.clone(),
                ));
                // path is newest->oldest; thread oldest->newest so each
                // step's old commit chains from the previous
                for op_id in path.iter().rev() {
                    match jjinfo::commit_at_op(&change_id, op_id, root) {
                        None => {
                            // the change must resolve UNIQUELY at every
                            // op on the path — failure means ancestry
                            // cannot be validated
                            degraded = true;
                            break;
                        }
                        Some(c) => {
                            if chain_commit.as_deref() != Some(c.as_str()) {
                                steps.push((
                                    op_id.clone(),
                                    descs[op_id].clone(),
                                    c.clone(),
                                    chain_commit.clone(),
                                ));
                                chain_commit = Some(c);
                            }
                        }
                    }
                }
                if degraded {
                    steps.clear();
                    chain = None;
                } else if let Some((_, _, cc)) = &mut chain {
                    *cc = chain_commit.clone();
                }
            }
        }
    } else if !prior.is_empty() {
        degraded = true;
    }

    let mut tx: Vec<TxItem> = Vec::new();
    // intermediate rewrite steps, oldest first
    for (op_id, desc, c, old_c) in &steps {
        let (_sid, aid, snap_p, anchor_p) =
            anchor_objs(&change_id, op_id, c, actor, root)?;
        if objs.get(aid.as_str()).is_none() {
            tx.push((
                Some(format!("snapshot:{}", &op_id[..12.min(op_id.len())])),
                "RealizationSnapshot".to_string(),
                snap_p,
            ));
            tx.push((
                Some(format!("anchor:{}", &op_id[..12.min(op_id.len())])),
                "ChangeAnchor".to_string(),
                anchor_p,
            ));
        } else {
            // R9: a previously recorded anchor for this op must pass the
            // same CA-2 validation before its snapshot is cited as a
            // rewrite endpoint — parity with py _sync_jj.
            let asp = objs
                .get(aid.as_str())
                .and_then(|(_, ap)| ap.get("snapshot"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let asp_commit = objs
                .get(asp)
                .and_then(|(_, sp)| sp.get("commit"))
                .and_then(Value::as_str);
            if !jjinfo::snapshot_coords_ok(
                objs, asp, &change_id, op_id, root,
            ) || asp_commit != Some(c.as_str())
            {
                return Err(CmdError::Msg(format!(
                    "recorded anchor {} snapshot disagrees with the realized commit",
                    &aid[..aid.len().min(12)]
                )));
            }
        }
        let kind = rewrite_kind(desc, old_c.as_deref(), c, root);
        let (chain_anchor, chain_op, _) = chain.as_ref().unwrap();
        let restore_source = if kind == "Undo" {
            opmap.as_ref().and_then(|om| {
                restore_source_for(objs, &change_id, c, &aid, op_id, om)
            })
        } else {
            None
        };
        tx.push(rewrite_tx(
            &kind,
            chain_op,
            op_id,
            chain_anchor,
            &aid,
            desc,
            restore_source.as_deref(),
        )?);
        chain = Some((aid, op_id.clone(), Some(c.clone())));
    }
    // current operation's snapshot + anchor
    let (sid, aid, snap, anchor) =
        anchor_objs(&change_id, &operation, &commit_id, actor, root)?;
    tx.push((Some("snapshot".into()), "RealizationSnapshot".into(), snap));
    tx.push((Some("anchor".into()), "ChangeAnchor".into(), anchor));
    if degraded {
        // do NOT fabricate mappings: prior anchors stay unlinked and
        // the sync reports unknown provenance — parity with py
    } else if let Some((chain_anchor, chain_op, chain_commit)) = &chain {
        // N2: the final step follows the same commit-change check as
        // intermediate steps — an operation that left this change's
        // commit untouched is a re-observation, not a rewrite.
        if chain_commit.as_deref() != Some(commit_id.as_str()) {
            let kind = rewrite_kind(
                &op_desc,
                chain_commit.as_deref(),
                &commit_id,
                root,
            );
            let restore_source = if kind == "Undo" {
                opmap.as_ref().and_then(|om| {
                    restore_source_for(
                        objs, &change_id, &commit_id, &aid, &operation, om,
                    )
                })
            } else {
                None
            };
            tx.push(rewrite_tx(
                &kind,
                chain_op,
                &operation,
                chain_anchor,
                &aid,
                &op_desc,
                restore_source.as_deref(),
            )?);
        }
    }
    // N2-R28: persist a verified split-birth record when this change's
    // anchor is a split child — confirmed by jj resolution before and
    // after the split op, never by shared op coordinates, so unrelated
    // changes observed at the same operation are never claimed.
    let mut own_aids: std::collections::HashSet<String> = objs
        .map
        .iter()
        .filter(|(_, (t, p))| {
            *t == "ChangeAnchor"
                && p.get("change").and_then(Value::as_str)
                    == Some(change_id.as_str())
        })
        .map(|(o, _)| o.clone())
        .collect();
    own_aids.insert(aid.clone());
    let have_origin = objs.map.iter().any(|(_, (rt, rp))| {
        rt == "RewriteRecord"
            && crate::why::origin_record_ok(&objs, rp)
            && rp
                .get("destinations")
                .and_then(Value::as_array)
                .map(|ds| {
                    ds.iter()
                        .filter_map(Value::as_str)
                        .any(|d| own_aids.contains(d))
                })
                .unwrap_or(false)
    });
    if !have_origin {
        if let Some((sop, before_op, parent_change, sop_commit)) =
            jjinfo::split_birth(&change_id, &operation, root)
        {
            // N2-R29/R30: the origin destination is the child's anchor
            // AT the split op — reuse an existing or
            // same-transaction anchor at that coordinate so one
            // coordinate never yields two anchors.
            let baid = crate::why::anchor_at_coord(
                &objs, &tx, &change_id, &sop, &sop_commit,
            );
            let baid = match baid {
                Some(b) => b,
                None => {
                    let (_bsid, baid, bsnap, banchor) = anchor_objs(
                        &change_id, &sop, &sop_commit, actor, root,
                    )?;
                    tx.push((
                        Some(format!("origin_snapshot:{}", &sop[..sop.len().min(12)])),
                        "RealizationSnapshot".to_string(),
                        bsnap,
                    ));
                    tx.push((
                        Some(format!("origin_anchor:{}", &sop[..sop.len().min(12)])),
                        "ChangeAnchor".to_string(),
                        banchor,
                    ));
                    baid
                }
            };
            let prov = crate::canon::artifact_hash(
                format!("split-birth\u{0}{parent_change}\u{0}{sop}").as_bytes(),
            );
            let origin = records::mk_map(
                "RewriteRecord",
                &[
                    ("kind", Value::String("Split".into())),
                    ("before", Value::String(before_op)),
                    ("after", Value::String(sop)),
                    ("sources", json!([])),
                    ("destinations", json!([baid.clone()])),
                    ("mappings", json!([])),
                    ("provenance", Value::String(prov)),
                    ("origin_change", Value::String(parent_change)),
                ],
            )?;
            tx.push((
                Some(format!("origin_split:{}", &baid[..baid.len().min(12)])),
                "RewriteRecord".to_string(),
                origin,
            ));
        }
    }
        let rewrites: Vec<String> = tx
            .iter()
            .filter_map(|(l, _, _)| l.clone())
            .filter(|l| l.starts_with("rewrite:"))
            .collect();
        Ok(GuardedValue::Publish(
            tx,
            json!({
                "anchor": aid,
                "snapshot": sid,
                "change": change_id,
                "commit": commit_id,
                "operation": operation,
                "rewrite_provenance": if degraded { "unknown" } else { "op-log" },
                "rewrites": rewrites,
            }),
        ))
    };
    ledger.publish_guarded(decide)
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
            ("trusted_verifiers", Value::Array(vec![])),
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
    /// Existing ProposalId (or unique prefix) to disposition as-is
    /// instead of minting a new Proposal at the integration cut
    /// (parity with cli.py `_parse_compared`, N2 acceptance).
    proposal: Option<String>,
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
                    proposal: c.get("proposal").and_then(Value::as_str).map(str::to_string),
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
            proposal: None,
        });
    }
    let authors: HashMap<String, String> = args
        .all("author")
        .iter()
        .filter_map(|a| a.split_once('=').map(|(k, v)| (k.to_string(), v.to_string())))
        .collect();
    // Python `or` chains treat "" as absent for these fields
    for it in items.iter_mut() {
        for f in [
            &mut it.proposer,
            &mut it.outcome,
            &mut it.reason,
            &mut it.milestone,
            &mut it.proposal,
        ] {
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
    validate_compared(&items)?;
    Ok(items)
}

/// Shared compared-item validation (explicit outcomes, label charset,
/// uniqueness) — used by both the flag path and `decide --from`.
fn validate_compared(items: &[Compared]) -> Result<(), CmdError> {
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
    Ok(())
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
            // proposal_labels (parity with cli.py, N2-R22) persists the
            // input label -> ProposalId map so replay matches the first
            // response even when the input label differs from the
            // proposal's own content label; older receipts fall back.
            let stored = receipt.get("proposal_labels").and_then(Value::as_array);
            if let Some(entries) = stored.filter(|e| !e.is_empty()) {
                for entry in entries {
                    if let Some(s) = entry.as_str() {
                        if let Some((label, pid)) = s.split_once('=') {
                            proposals.insert(
                                label.to_string(),
                                Value::String(pid.to_string()),
                            );
                        }
                    }
                }
            } else {
                for d in j.get("dispositions").and_then(Value::as_array).map(|a| a.clone()).unwrap_or_default() {
                    if let Some(pid) = d.get("proposal").and_then(Value::as_str) {
                        let key = label_of(&objs, Some(pid))
                            .as_str()
                            .map(str::to_string)
                            .unwrap_or_else(|| pid[..12.min(pid.len())].to_string());
                        proposals.insert(key, Value::String(pid.to_string()));
                    }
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

// --- decide: input parsing -> common request -> evaluate -> publish ---
//
// WF-1..3: flag arguments and `decide --from PATH` both normalize into
// DecisionJob; evaluation and publishing are shared. --from rejects any
// decide option duplicating a JSON field before jj observation or writes.

/// Post-sync target resolution for a decision.
enum DecideTarget {
    /// `@`'s ChangeAnchor (flag default / JSON "current")
    Current,
    /// Explicit ChangeAnchor id or unique prefix
    Anchor(String),
    /// Conflict id or unique prefix — resolution-reasoning judgment
    Conflict(String),
    /// CodeConflict id or unique prefix — CA-4 code-conflict
    /// resolution judgment targeting the CodeConflict itself
    CodeConflict(String),
    /// Any other SubjectRef payload, embedded verbatim
    SubjectRef(Value),
}

enum PremisesMode {
    /// flag path: latest configured PremiseManifest
    Latest,
    /// --from explicit manifest id/prefix (resolved post-sync)
    Id(String),
    /// --from omitted: publish a status=Unknown manifest
    Unknown,
}

/// Normalized decide request shared by the flag and --from paths.
struct DecisionJob {
    actor: String,
    /// IngestReceipt/idem source ("decide" for flags, request source for --from)
    idem_source: String,
    event_id: Option<String>,
    input_digest: Option<String>,
    target: DecideTarget,
    /// optional ChangeAnchor override for target/link (--from `anchor`)
    link_anchor: Option<String>,
    /// compared/compared-json/proposal input was explicitly supplied
    /// (drives the --conflict combination check like flag presence did)
    compared_declared: bool,
    conclusion: String,
    level: String,
    reason: String,
    /// resolved claim text; None falls back to `reason` (existing behavior)
    claim: Option<String>,
    /// resolved Scope payload
    scope: Value,
    /// PL-1 supersession entries ({predecessor, replacement_scope})
    supersedes: Vec<Value>,
    premises: PremisesMode,
    /// --from: EvidenceCapsule id prefixes attached by reference
    evidence_refs: Vec<String>,
    compared: Vec<Compared>,
    milestone: Option<String>,
    attempt: Option<String>,
    // flag-path evidence capsule inputs (--from never sets these)
    evidence_cmd: Option<String>,
    evidence_claim: Option<String>,
    evidence_method: Option<String>,
    replayable: bool,
    extra_result: Vec<(String, Value)>,
}

/// Resolve a ChangeAnchor by full id or unique prefix in `objs`.
fn resolve_anchor(objs: &VisibleObjects, prefix: &str) -> Result<String, CmdError> {
    let matches: Vec<String> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == "ChangeAnchor" && oid.starts_with(prefix))
        .map(|(o, _)| o.clone())
        .collect();
    match matches.len() {
        1 => Ok(matches.into_iter().next().unwrap()),
        0 => err(format!("no ChangeAnchor found matching {prefix:?}")),
        _ => err(format!("ambiguous ChangeAnchor prefix {prefix:?}")),
    }
}

/// Scope conditions as key -> equals-Scalar map; None unless Declared.
fn scope_conditions(scope: &Value) -> Option<HashMap<String, Value>> {
    if scope.get("state").and_then(Value::as_str) != Some("Declared") {
        return None;
    }
    let mut m = HashMap::new();
    for c in scope
        .get("conditions")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let k = c.get("key").and_then(Value::as_str)?.to_string();
        m.insert(k, c.get("equals").cloned().unwrap_or(Value::Null));
    }
    Some(m)
}

/// `outer` scope contains `inner` scope: `outer` is wider, i.e. every
/// condition of `outer` must appear identically in `inner` (fewer
/// conditions = wider scope).
fn scope_contains(outer: &Value, inner: &Value) -> bool {
    match (scope_conditions(outer), scope_conditions(inner)) {
        (Some(o), Some(i)) => o.iter().all(|(k, v)| i.get(k) == Some(v)),
        _ => false,
    }
}

/// Canonical subject identity for supersedes target comparison.
/// ChangeAnchor targets compare by the underlying jj change (each sync
/// mints a fresh anchor/snapshot, so anchor ids never match across
/// calls); other kinds compare by canonical payload.
fn subject_key(objs: &VisibleObjects, target: &Value) -> String {
    match target.get("kind").and_then(Value::as_str) {
        Some("change_anchor") => {
            let aid = target.get("anchor").and_then(Value::as_str).unwrap_or("");
            let change = objs
                .get(aid)
                .and_then(|(_, p)| p.get("change"))
                .and_then(Value::as_str)
                .unwrap_or(aid);
            format!("change:{change}")
        }
        _ => crate::canon::py_json_dumps(target),
    }
}

/// PL-1 record-time supersedes validation: each predecessor must be an
/// existing Judgment on the same target, and the replacement scope must
/// be contained in BOTH judgments' scopes. Lineage cycles are impossible
/// here — the new judgment's id does not exist yet, so no stored
/// derived_from/supersedes edge can point back to it.
fn validate_supersedes(
    objs: &VisibleObjects,
    target_ref: &Value,
    scope: &Value,
    supersedes: &[Value],
) -> Result<(), CmdError> {
    if supersedes.is_empty() {
        return Ok(());
    }
    if scope.get("state").and_then(Value::as_str) != Some("Declared") {
        return err(
            "supersedes requires an explicit Declared scope on the new judgment",
        );
    }
    for sup in supersedes {
        let prefix = sup
            .get("predecessor")
            .and_then(Value::as_str)
            .unwrap_or("");
        let (poid, pp) = resolve_typed(objs, prefix, "Judgment")?;
        let new_key = subject_key(objs, target_ref);
        let old_key = subject_key(objs, pp.get("target").unwrap_or(&Value::Null));
        if new_key != old_key {
            return err(format!(
                "supersedes predecessor {poid} targets a different subject"
            ));
        }
        let rs = sup.get("replacement_scope").cloned().unwrap_or(Value::Null);
        let pred_scope = pp.get("scope").cloned().unwrap_or(Value::Null);
        if !scope_contains(&pred_scope, &rs) || !scope_contains(scope, &rs) {
            return err(format!(
                "supersedes replacement_scope is not contained in both judgment scopes ({poid})"
            ));
        }
    }
    Ok(())
}

/// Shared evaluation + publish pipeline for both decide input paths.
fn run_decision(cwd: &Path, job: DecisionJob) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = job.actor.clone();

    // idempotent resend BEFORE any jj observation (spec ID-5)
    if let Some(eid) = &job.event_id {
        let digest = job.input_digest.clone().unwrap_or_default();
        if let Some(prior) = ledger.idem_lookup(&job.idem_source, eid) {
            if prior.get("input_digest").and_then(Value::as_str) == Some(digest.as_str()) {
                let mut out = prior.get("result").cloned().unwrap_or(Value::Null);
                if let Some(o) = out.as_object_mut() {
                    o.insert("replayed".into(), Value::Bool(true));
                }
                return Ok(out);
            }
            return err(format!("event id {eid:?} already used with different input"));
        }
        if let Some((roid, receipt)) = ledger.receipt_lookup(&job.idem_source, eid)? {
            if receipt.get("input_digest").and_then(Value::as_str) == Some(digest.as_str()) {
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
    let ruleset_id = ruleset_now(&ledger)?
        .ok_or_else(|| CmdError::Msg("no Ruleset in ledger (run `gj init` first)".into()))?;
    let objs = ledger.visible_objects(head.as_deref())?;

    // --- target resolution ---
    let mut conflict_target: Option<Value> = None;
    let mut conflict_id: Option<String> = None;
    let mut code_conflict_id: Option<String> = None;
    let mut explicit_target: Option<Value> = None;
    let mut link_anchor: Option<String> = None;
    match &job.target {
        DecideTarget::Current => {}
        DecideTarget::Anchor(p) => {
            let aid = resolve_anchor(&objs, p)?;
            explicit_target = Some(records::subject(
                "change_anchor",
                &[("anchor", Value::String(aid.clone()))],
            ));
            link_anchor = Some(aid);
        }
        DecideTarget::Conflict(p) => {
            let (cid, _) = resolve_typed(&objs, p, "Conflict")?;
            conflict_id = Some(cid.clone());
            conflict_target = Some(records::subject(
                "conflict",
                &[("conflict", Value::String(cid))],
            ));
        }
        DecideTarget::CodeConflict(p) => {
            // CA-4: a code-conflict resolution judgment targets the
            // CodeConflict itself (SubjectRef kind=code_conflict); like
            // --conflict it carries no proposals, evidence or link.
            let (cid, _) = resolve_typed(&objs, p, "CodeConflict")?;
            code_conflict_id = Some(cid.clone());
            conflict_target = Some(records::subject(
                "code_conflict",
                &[("code_conflict", Value::String(cid))],
            ));
        }
        DecideTarget::SubjectRef(payload) => {
            let kind = payload.get("kind").and_then(Value::as_str);
            if kind == Some("conflict") {
                let cp = payload.get("conflict").and_then(Value::as_str).unwrap_or("").to_string();
                let (cid, _) = resolve_typed(&objs, &cp, "Conflict")?;
                conflict_id = Some(cid.clone());
                conflict_target = Some(records::subject(
                    "conflict",
                    &[("conflict", Value::String(cid))],
                ));
            } else if kind == Some("code_conflict") {
                let cp = payload
                    .get("code_conflict")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let (cid, _) = resolve_typed(&objs, &cp, "CodeConflict")?;
                code_conflict_id = Some(cid.clone());
                conflict_target = Some(records::subject(
                    "code_conflict",
                    &[("code_conflict", Value::String(cid))],
                ));
            } else {
                explicit_target = Some(payload.clone());
            }
        }
    }
    if conflict_target.is_some() && (job.compared_declared || job.evidence_cmd.is_some()) {
        return err("--conflict cannot be combined with --compared-json, --proposal, or --evidence-cmd");
    }
    if let Some(p) = &job.link_anchor {
        let aid = resolve_anchor(&objs, p)?;
        link_anchor = Some(aid.clone());
        if explicit_target.is_none() && conflict_target.is_none() {
            explicit_target = Some(records::subject(
                "change_anchor",
                &[("anchor", Value::String(aid))],
            ));
        }
    }
    let link_anchor_oid = link_anchor.unwrap_or_else(|| anchor_id.clone());
    let target_ref = conflict_target
        .clone()
        .or(explicit_target)
        .unwrap_or_else(|| {
            records::subject(
                "change_anchor",
                &[("anchor", Value::String(link_anchor_oid.clone()))],
            )
        });
    validate_supersedes(&objs, &target_ref, &job.scope, &job.supersedes)?;

    // --- evidence capsule (flag path only; --from attaches EvidenceIds) ---
    let mut capsule_payload: Option<Value> = None;
    let mut obs_payload: Option<Value> = None;
    let mut evidence_id: Option<String> = None;
    if let Some(ecmd) = &job.evidence_cmd {
        if conflict_target.is_none() {
            // exec-argv-v1: --replayable only produces a replay_spec
            // when the criterion satisfies the bounded contract;
            // anything else is acquired as an ordinary observation.
            let contract = if job.replayable {
                argv_contract(ecmd)
            } else {
                None
            };
            let (rc, so, se) = if let Some((exe, cargs, _)) = &contract {
                let mut argv = vec![exe.clone()];
                argv.extend(cargs.iter().cloned());
                exec_in_commit(
                    &ledger.repo_root.to_string_lossy(),
                    &commit_id,
                    &argv,
                )?
            } else {
                if job.replayable {
                    eprintln!(
                        "gj: --replayable criterion does not satisfy exec-argv-v1; recorded without a replay spec"
                    );
                }
                let out = std::process::Command::new("sh")
                    .arg("-c")
                    .arg(ecmd)
                    .output()
                    .map_err(|e| CmdError::Msg(format!("evidence command failed: {e}")))?;
                (
                    out.status.code().unwrap_or(-1),
                    String::from_utf8_lossy(&out.stdout).into_owned().into_bytes(),
                    String::from_utf8_lossy(&out.stderr).into_owned().into_bytes(),
                )
            };
            if rc != 0 {
                return err(format!(
                    "evidence command failed with exit code {rc}; refusing to attach it to a success claim"
                ));
            }
            let mut buf = format!("exit_code: {rc}\n\n").into_bytes();
            buf.extend_from_slice(&so);
            buf.extend_from_slice(&se);
            let artifact_hash = ledger.put_artifact(&buf)?;
            let mut avail_artifacts = vec![artifact_hash.clone()];
            let replay_spec = if let Some((_, _, ident)) = &contract {
                let cmd_hash = ledger.put_artifact(ecmd.as_bytes())?;
                avail_artifacts.push(cmd_hash.clone());
                Some(records::mk_map(
                    "ReplaySpec",
                    &[
                        ("runner", Value::String(records::REPLAY_RUNNER.into())),
                        ("environment", Value::String(local_env_profile(ident))),
                        ("criterion", Value::String(cmd_hash.clone())),
                        ("contract", Value::String(records::REPLAY_CONTRACT.into())),
                        ("closure", Value::Array(vec![
                            Value::String(artifact_hash.clone()),
                            Value::String(cmd_hash),
                        ])),
                    ],
                ).map_err(CmdError::Msg)?)
            } else {
                None
            };
            let cap_target = records::subject(
                "change_anchor",
                &[("anchor", Value::String(anchor_id.clone()))],
            );
            let capsule = records::mk_map(
                "EvidenceCapsule",
                &[
                    ("target", cap_target),
                    ("claim", records::claim(
                        "Observation",
                        job.evidence_claim
                            .as_deref()
                            .filter(|s| !s.is_empty())
                            .unwrap_or(ecmd),
                        None,
                    )),
                    ("scope", records::scope_declared_empty()),
                    ("premises", latest_of(&ledger, "PremiseManifest").map(Value::String).unwrap_or(Value::Null)),
                    ("acquired_by", Value::String(actor.clone())),
                    ("method", Value::String(
                        job.evidence_method
                            .as_deref()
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
                    ("available_artifacts", Value::Array(
                        avail_artifacts.iter().map(|h| Value::String(h.clone())).collect())),
                    ("runner_available", Value::Bool(true)),
                    ("environment_available", Value::Bool(true)),
                    ("criterion_available", Value::Bool(true)),
                    ("trusted_attestations", Value::Array(vec![])),
                ],
            ).map_err(CmdError::Msg)?);
        }
    }

    // --- context snapshot for this decision cut ---
    // (decide's snapshot carries evidence_inputs + premise observations,
    // like a sealed cut — PM-1 fixed inputs for later `why --cut`)
    let (obs_commit, observations) =
        observations_at_operation(&ledger, &repo_root, &operation, head.as_deref())?;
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
            ("observations_commit", Value::String(obs_commit)),
            ("observations", Value::Array(observations)),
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

    // --- premises: Latest / explicit id / Unknown manifest ---
    let mut extra_tx: Vec<(Option<String>, String, Value)> = Vec::new();
    let premises_ref = match &job.premises {
        PremisesMode::Latest => latest_of(&ledger, "PremiseManifest"),
        PremisesMode::Id(p) => Some(resolve_typed(&objs, p, "PremiseManifest")?.0),
        PremisesMode::Unknown => {
            let man = records::mk_map(
                "PremiseManifest",
                &[("status", Value::String("Unknown".into()))],
            )
            .map_err(CmdError::Msg)?;
            let mid = records::oid("PremiseManifest", &man);
            extra_tx.push((
                Some("premises-manifest".into()),
                "PremiseManifest".into(),
                man,
            ));
            Some(mid)
        }
    };

    // --- evidence references (--from): resolve prefixes to capsule ids ---
    let mut evidence_list: Vec<String> = Vec::new();
    if let Some(eid) = &evidence_id {
        evidence_list.push(eid.clone());
    }
    for r in &job.evidence_refs {
        evidence_list.push(resolve_typed(&objs, r, "EvidenceCapsule")?.0);
    }

    let mut tx: Vec<TxItem> = vec![(
        Some("context".into()),
        "ContextSnapshot".into(),
        ctx_payload.clone(),
    )];
    tx.extend(extra_tx);
    if let Some(cap) = &capsule_payload {
        tx.push((Some("evidence".into()), "EvidenceCapsule".into(), cap.clone()));
    }

    // --- attempt binding: resolve the caller's reference as an
    // AttemptId in the publish view and store the FULL id — an unknown
    // id or another record type must not be recorded as provenance
    // (parity with cli.py, N2-R24).
    let attempt_oid = match &job.attempt {
        Some(a) => Some(resolve_typed(&objs, a, "Attempt")?.0),
        None => None,
    };

    let mut proposal_ids: Map<String, Value> = Map::new();
    let mut disposition_payloads: Vec<Value> = Vec::new();
    for it in &job.compared {
        // `proposal` references an already-recorded Proposal: the
        // integration dispositions it as-is, preserving its proposer,
        // start_cut, attempt and evidence links (N2 acceptance,
        // parity with cli.py cmd_decide).
        let pid = if let Some(pref) = &it.proposal {
            resolve_typed(&objs, pref, "Proposal")?.0
        } else {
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
                    ("attempt", attempt_oid.clone().map(Value::String).unwrap_or(Value::Null)),
                ],
            ).map_err(CmdError::Msg)?;
            let pid = records::oid("Proposal", &prop);
            tx.push((Some(format!("proposal:{}", it.label)), "Proposal".into(), prop));
            pid
        };
        proposal_ids.insert(it.label.clone(), Value::String(pid.clone()));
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

    // JD-2 (parity with cli.py): one judgment carries each Proposal at
    // most once — two compared entries resolving to the same
    // ProposalId must be rejected before publish.
    {
        let mut seen_pids = HashSet::new();
        for pid in proposal_ids.values() {
            if let Some(s) = pid.as_str() {
                if !seen_pids.insert(s.to_string()) {
                    return err("duplicate proposal in compared".to_string());
                }
            }
        }
    }

    let judgment_payload = records::mk_map(
        "Judgment",
        &[
            ("target", target_ref.clone()),
            ("level", Value::String(job.level.clone())),
            ("conclusion", Value::String(job.conclusion.clone())),
            ("claim", records::claim(
                "DesignChoice",
                job.claim.as_deref().unwrap_or(&job.reason),
                None,
            )),
            ("reason", records::reason(&job.reason, &[])),
            ("scope", job.scope.clone()),
            ("premises", premises_ref.clone().map(Value::String).unwrap_or(Value::Null)),
            ("evidence", Value::Array(evidence_list.iter().map(|e| Value::String(e.clone())).collect())),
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
            ("supersedes", Value::Array(job.supersedes.clone())),
            ("dispositions", Value::Array(disposition_payloads)),
            ("milestone", job.milestone.clone().map(Value::String).unwrap_or(Value::Null)),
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
                    ("anchor", Value::String(link_anchor_oid.clone())),
                    ("role", Value::String("Implement".into())),
                    ("recorder", Value::String(actor.clone())),
                ],
            ).map_err(CmdError::Msg)?,
        ));
    }

    let rid;
    if let Some(eid) = &job.event_id {
        let digest = job.input_digest.clone().unwrap_or_default();
        // proposal_labels persists the input label -> ProposalId map so
        // a cache-less receipt replay returns the same `proposals`
        // response as the first publish (ID-5, parity with cli.py).
        let mut label_entries: Vec<String> = proposal_ids
            .iter()
            .map(|(label, pid)| {
                format!("{label}={}", pid.as_str().unwrap_or(""))
            })
            .collect();
        label_entries.sort();
        let proposal_labels: Option<&[String]> =
            if label_entries.is_empty() { None } else { Some(&label_entries) };
        match ledger.publish_idempotent(
            &tx,
            head.as_deref(),
            &job.idem_source,
            eid,
            &digest,
            &[judgment_id.clone()],
            proposal_labels,
        )? {
            PublishOutcome::Replayed { receipt } => {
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
        ("PremiseManifest", premises_ref.as_deref().unwrap_or("")),
    ])?;
    let mut result = serde_json::Map::new();
    result.insert("revision".into(), Value::String(rid));
    result.insert("judgment".into(), Value::String(judgment_id.clone()));
    result.insert("anchor".into(), Value::String(link_anchor_oid));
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
    if let Some(cid) = &code_conflict_id {
        result.insert("code_conflict".into(), Value::String(cid.clone()));
    }
    for (k, v) in &job.extra_result {
        result.insert(k.clone(), v.clone());
    }
    let result_v = Value::Object(result);
    if let Some(eid) = &job.event_id {
        ledger.idem_store(
            &job.idem_source,
            eid,
            job.input_digest.as_deref().unwrap_or(""),
            &result_v,
        )?;
    }
    Ok(result_v)
}

// S2: the ONE supported local replay environment — mirrors
// cli.py `_local_env_profile`. The id is a content hash of the shell,
// the allowlisted environment inputs forwarded to the criterion, and
// the tool identities the materialization pipeline uses.
const ENV_ALLOWLIST: [&str; 7] =
    ["PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME"];

fn env_pairs() -> Vec<(String, String)> {
    ENV_ALLOWLIST
        .iter()
        .filter_map(|k| std::env::var(k).ok().map(|v| (k.to_string(), v)))
        .collect()
}

fn env_inputs() -> Value {
    let mut m = Map::new();
    for (k, v) in env_pairs() {
        m.insert(k, Value::String(v));
    }
    Value::Object(m)
}

// Mirrors cli.py `_bin_identity`: resolved path + content hash, so a
// same-version binary replaced in place changes the profile.
fn bin_identity(path: Option<&std::path::Path>) -> Value {
    let Some(p) = path else {
        return json!({"path": "", "hash": "unavailable"});
    };
    let real = std::fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf());
    let hash = std::fs::read(&real)
        .map(|b| crate::canon::artifact_hash(&b))
        .unwrap_or_else(|_| "unreadable".to_string());
    json!({"path": real.to_string_lossy(), "hash": hash})
}

fn which(name: &str) -> Option<std::path::PathBuf> {
    use std::os::unix::fs::PermissionsExt;
    let path = std::env::var("PATH").unwrap_or_default();
    for d in path.split(':') {
        let cand = std::path::Path::new(d).join(name);
        if cand.is_file()
            && std::fs::metadata(&cand)
                .map(|m| m.permissions().mode() & 0o111 != 0)
                .unwrap_or(false)
        {
            return Some(cand);
        }
    }
    None
}

fn is_executable(p: &std::path::Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(p)
        .map(|m| m.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}

// exec-argv-v1: the ONLY replayable execution contract — mirrors
// cli.py `_argv_contract`. `<exe> [args...]` whitespace tokens, no
// shell syntax; exe resolves via the pinned PATH or an absolute
// executable path and is bound by realpath + content hash.
const ARGV_BAD: &[char] = &[';', '|', '&', '<', '>', '(', ')', '$', '`', '\\', '\'', '"'];

// v0 admission boundary (mirrors cli.py `_ARGV_TRUSTED_TOOLS`): only
// a small set of TRUSTED single-purpose tools may be pinned —
// filters and inspectors that cannot spawn subprocesses, eval code,
// or touch the network. A denylist cannot prove a closed dependency
// set (any compiled launcher can exec a child whose bytes are absent
// from the profile), so the trust boundary is an explicit allowlist.
// Scripts (shebang) stay rejected regardless of name. v0 limitation:
// PATH shadowing of a trusted NAME is admitted — the profile binds
// the shadowed bytes, and genuine trusted tools spawn no children.
const ARGV_TRUSTED_TOOLS: &[&str] = &[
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
];

fn argv_native_tool(path: &std::path::Path) -> bool {
    let real = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let base = real
        .file_name()
        .map(|n| n.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    if !ARGV_TRUSTED_TOOLS.contains(&base.as_str()) {
        return false;
    }
    std::fs::File::open(&real)
        .and_then(|mut f| {
            use std::io::Read;
            let mut b = [0u8; 2];
            f.read_exact(&mut b).map(|_| b)
        })
        .map(|b| b != *b"#!")
        .unwrap_or(false)
}

fn argv_contract(cmd_text: &str) -> Option<(String, Vec<String>, Value)> {
    let toks: Vec<&str> = cmd_text.split_whitespace().collect();
    if toks.is_empty() {
        return None;
    }
    if toks
        .iter()
        .any(|t| t.chars().any(|c| ARGV_BAD.contains(&c)))
    {
        return None;
    }
    let exe_tok = toks[0];
    let resolved = if exe_tok.contains('/') {
        let p = std::path::Path::new(exe_tok);
        if !p.is_absolute() || !p.is_file() || !is_executable(p) {
            return None;
        }
        p.to_path_buf()
    } else {
        which(exe_tok)?
    };
    if !argv_native_tool(&resolved) {
        return None;
    }
    let ident = bin_identity(Some(&resolved));
    let real = ident.get("path")?.as_str()?.to_string();
    Some((
        real,
        toks[1..].iter().map(|s| s.to_string()).collect(),
        ident,
    ))
}

// gj-env-v4: bound criterion executable + git toolchain entity +
// allowlisted env inputs — mirrors cli.py `_local_env_profile`.
fn local_env_profile(exe_ident: &Value) -> String {
    let profile = json!({
        "schema": "gj-env-v4",
        "contract": "exec-argv-v1",
        "exe": exe_ident,
        "tools": {"git": bin_identity(which("git").as_deref())},
        "env": env_inputs(),
    });
    format!("local:{}", crate::canon::value_hash(&profile))
}

// Mirrors cli.py `_write_commit_tree`: the commit's COMPLETE tree,
// blob-verbatim via `git ls-tree` + `git cat-file --batch` — no
// checkout filters, no export-ignore. Gitlinks are skipped.
fn write_commit_tree(repo_root: &str, commit: &str, dest: &Path) -> Result<(), CmdError> {
    // Replacement refs are disabled: a local `git replace` must never
    // substitute another object's bytes under the recorded commit's
    // identity.
    let git_env = || {
        let mut e = env_pairs();
        e.push(("GIT_NO_REPLACE_OBJECTS".to_string(), "1".to_string()));
        e
    };
    let lt = std::process::Command::new("git")
        .args(["-C", repo_root, "ls-tree", "-r", "-z", "--full-tree", commit])
        .env_clear()
        .envs(git_env())
        .output()
        .map_err(|e| CmdError::Msg(format!("git ls-tree failed: {e}")))?;
    if !lt.status.success() {
        return err("cannot list the recorded commit (git backend required)");
    }
    struct Ent {
        mode: Vec<u8>,
        typ: Vec<u8>,
        oid: Vec<u8>,
        path: Vec<u8>,
    }
    let mut entries: Vec<Ent> = Vec::new();
    for rec in lt.stdout.split(|b| *b == 0) {
        if rec.is_empty() {
            continue;
        }
        let tab = rec
            .iter()
            .position(|b| *b == b'\t')
            .ok_or_else(|| CmdError::Msg("cannot parse git ls-tree output".into()))?;
        let meta = &rec[..tab];
        let parts: Vec<&[u8]> = meta.split(|b| *b == b' ').collect();
        if parts.len() != 3 {
            return err("cannot parse git ls-tree output");
        }
        entries.push(Ent {
            mode: parts[0].to_vec(),
            typ: parts[1].to_vec(),
            oid: parts[2].to_vec(),
            path: rec[tab + 1..].to_vec(),
        });
    }
    // Fetch every DISTINCT blob in ONE `cat-file --batch` round-trip.
    // Duplicate oids are deduplicated BEFORE the query so responses
    // stay aligned 1:1 — skipping an already-seen oid would leave its
    // response unconsumed and misalign every later assignment. The
    // query list goes through a file so large trees cannot deadlock
    // pipes.
    let mut contents: std::collections::HashMap<Vec<u8>, Option<Vec<u8>>> =
        std::collections::HashMap::new();
    let mut seen: std::collections::HashSet<&[u8]> =
        std::collections::HashSet::new();
    let blob_oids: Vec<&[u8]> = entries
        .iter()
        .filter(|e| e.typ == b"blob")
        .map(|e| e.oid.as_slice())
        .filter(|o| seen.insert(*o))
        .collect();
    if !blob_oids.is_empty() {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let inp_path = std::env::temp_dir().join(format!(
            "gjcf-{}-{nanos}",
            std::process::id()
        ));
        let mut inp = Vec::new();
        for o in &blob_oids {
            inp.extend_from_slice(o);
            inp.push(b'\n');
        }
        std::fs::write(&inp_path, &inp)
            .map_err(|e| CmdError::Msg(format!("cannot stage cat-file input: {e}")))?;
        let infile = std::fs::File::open(&inp_path)
            .map_err(|e| CmdError::Msg(format!("cannot open cat-file input: {e}")))?;
        let cf = std::process::Command::new("git")
            .args(["-C", repo_root, "cat-file", "--batch"])
            .env_clear()
            .envs(git_env())
            .stdin(std::process::Stdio::from(infile))
            .output()
            .map_err(|e| CmdError::Msg(format!("git cat-file failed: {e}")))?;
        let _ = std::fs::remove_file(&inp_path);
        if !cf.status.success() {
            return err("cannot read commit blobs (git backend required)");
        }
        let data = &cf.stdout[..];
        let mut pos = 0usize;
        for oid in &blob_oids {
            let nl = data[pos..]
                .iter()
                .position(|b| *b == b'\n')
                .map(|i| pos + i)
                .ok_or_else(|| {
                    CmdError::Msg("truncated git cat-file output".into())
                })?;
            let header: Vec<&[u8]> = data[pos..nl].split(|b| *b == b' ').collect();
            pos = nl + 1;
            // Validate the response identity before trusting the bytes:
            // echoed oid, type, size and the trailing delimiter.
            if header.len() < 3
                || header[0] != *oid
                || header[1] != b"blob"
            {
                return err("git cat-file returned an unexpected object");
            }
            let size: usize = String::from_utf8_lossy(header[2])
                .parse()
                .map_err(|_| CmdError::Msg("cannot parse cat-file size".into()))?;
            if pos + size >= data.len() || data[pos + size] != b'\n' {
                return err("truncated git cat-file output");
            }
            contents.insert(oid.to_vec(), Some(data[pos..pos + size].to_vec()));
            pos += size + 1;
        }
    }
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::PermissionsExt;
    for e in &entries {
        if e.typ != b"blob" {
            continue;
        }
        let rel = std::ffi::OsStr::from_bytes(&e.path);
        let dest_path = dest.join(rel);
        if let Some(parent) = dest_path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|er| CmdError::Msg(format!("cannot create dir: {er}")))?;
        }
        let content = contents
            .get(&e.oid)
            .and_then(|c| c.clone())
            .ok_or_else(|| {
                CmdError::Msg(format!(
                    "missing blob {} in commit",
                    String::from_utf8_lossy(&e.oid[..e.oid.len().min(12)])
                ))
            })?;
        if e.mode == b"120000" {
            let _ = std::fs::remove_file(&dest_path);
            std::os::unix::fs::symlink(
                std::ffi::OsStr::from_bytes(&content),
                &dest_path,
            )
            .map_err(|er| CmdError::Msg(format!("cannot create symlink: {er}")))?;
        } else {
            std::fs::write(&dest_path, &content)
                .map_err(|er| CmdError::Msg(format!("cannot write blob: {er}")))?;
            if e.mode == b"100755" {
                let mut perms = std::fs::metadata(&dest_path)
                    .map_err(|er| CmdError::Msg(format!("cannot stat blob: {er}")))?
                    .permissions();
                perms.set_mode(0o755);
                std::fs::set_permissions(&dest_path, perms)
                    .map_err(|er| CmdError::Msg(format!("cannot chmod blob: {er}")))?;
            }
        }
    }
    Ok(())
}

// Mirrors cli.py `_exec_in_commit`: the ONE replay/acquisition
// contract (exec-argv-v1) — exec the bound executable directly, no
// shell in between.
fn exec_in_commit(
    repo_root: &str,
    commit: &str,
    argv: &[String],
) -> Result<(i32, Vec<u8>, Vec<u8>), CmdError> {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let td = std::env::temp_dir().join(format!(
        "gj-run-{}-{nanos}",
        std::process::id()
    ));
    std::fs::create_dir_all(&td)
        .map_err(|e| CmdError::Msg(format!("cannot create run dir: {e}")))?;
    let res = write_commit_tree(repo_root, commit, &td).and_then(|_| {
        let mut cmd = std::process::Command::new(&argv[0]);
        cmd.args(&argv[1..])
            .current_dir(&td)
            .env_clear()
            .envs(env_pairs());
        cmd.output()
            .map(|o| {
                (
                    o.status.code().unwrap_or(-1),
                    String::from_utf8_lossy(&o.stdout).into_owned().into_bytes(),
                    String::from_utf8_lossy(&o.stderr).into_owned().into_bytes(),
                )
            })
            .map_err(|e| CmdError::Msg(format!("failed to run criterion: {e}")))
    });
    let _ = std::fs::remove_dir_all(&td);
    res
}

pub fn cmd_decide(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    if args.opts.contains_key("from") {
        return cmd_decide_from(cwd, args);
    }
    let actor = args.actor();
    let event_id = args.opt("event-id").map(str::to_string);
    // decide always records a CANDIDATE (confirmation=None). Confirmation is
    // a separate act (`gj confirm`) bound to the candidate via derived_from;
    // until principals are authenticated, no decide input can self-confirm.
    let reason = args
        .opt("reason")
        .ok_or_else(|| CmdError::Msg("the following arguments are required: --reason".into()))?;

    // idempotent resend digest — identical construction to the previous
    // implementation so existing IngestReceipts keep matching.
    let mut input_digest: Option<String> = None;
    if event_id.is_some() {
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
        let mut digest_map = serde_json::Map::new();
        for (k, v) in [
            ("reason", json!(reason)),
            ("claim", json!(args.opt("claim"))),
            ("level", json!(args.opt("level").unwrap_or("Level2"))),
            ("conclusion", json!(args.opt("conclusion").unwrap_or("Integrate"))),
            ("actor", json!(actor)),
            ("proposal", opt_list("proposal")),
            ("author", opt_list("author")),
            ("compared", json!(compared_text)),
            ("outcome", opt_list("outcome")),
            ("item_reason", opt_list("item-reason")),
            ("milestone", opt_list("milestone")),
            ("milestone_flag", json!(args.opt("milestone-flag"))),
            ("evidence_cmd", json!(args.opt("evidence-cmd"))),
            ("evidence_claim", json!(args.opt("evidence-claim"))),
            ("evidence_method", json!(args.opt("evidence-method"))),
            ("replayable", json!(args.flag("replayable"))),
        ] {
            digest_map.insert(k.to_string(), v);
        }
        // --attempt changes the published Proposal payload, so it is
        // part of the caller input (ID-5, parity with cli.py N2-R24).
        // Included only when given so receipts written before the flag
        // existed keep their digest.
        if let Some(a) = args.opt("attempt") {
            digest_map.insert("attempt".to_string(), json!(a));
        }
        let digest_input = Value::Object(digest_map);
        // Python: json.dumps(..., sort_keys=True, ensure_ascii=False)
        // hashed via canon.artifact_hash of the UTF-8 bytes
        let text = crate::canon::py_json_dumps(&digest_input);
        input_digest = Some(crate::canon::artifact_hash(text.as_bytes()));
    }

    let compared = parse_compared(args, &actor)?;
    let compared_declared =
        args.opt("compared-json").is_some() || !args.all("proposal").is_empty();
    let job = DecisionJob {
        actor,
        idem_source: "decide".into(),
        event_id,
        input_digest,
        target: match (args.opt("conflict"), args.opt("code-conflict")) {
            (Some(_), Some(_)) => {
                return err("--conflict and --code-conflict are mutually exclusive")
            }
            (Some(c), None) => DecideTarget::Conflict(c.to_string()),
            (None, Some(c)) => DecideTarget::CodeConflict(c.to_string()),
            (None, None) => DecideTarget::Current,
        },
        link_anchor: None,
        compared_declared,
        conclusion: args.opt("conclusion").unwrap_or("Integrate").to_string(),
        level: args.opt("level").unwrap_or("Level2").to_string(),
        reason: reason.to_string(),
        claim: args.opt("claim").filter(|s| !s.is_empty()).map(str::to_string),
        scope: records::scope_declared_empty(),
        supersedes: Vec::new(),
        premises: PremisesMode::Latest,
        evidence_refs: Vec::new(),
        compared,
        milestone: args.opt("milestone-flag").map(str::to_string),
        attempt: args.opt("attempt").map(str::to_string),
        evidence_cmd: args.opt("evidence-cmd").map(str::to_string),
        evidence_claim: args.opt("evidence-claim").map(str::to_string),
        evidence_method: args.opt("evidence-method").map(str::to_string),
        replayable: args.flag("replayable"),
        extra_result: Vec::new(),
    };
    run_decision(cwd, job)
}

/// `decide --from PATH`: structured DecideRequest JSON (surv/workflow.toml
/// WF-1..3). Required: source, target ("current" or SubjectRef),
/// conclusion, reason. Omitted scope/premises become Unknown — distinct
/// from explicit empty collections. Resends reuse the IngestReceipt path.
fn cmd_decide_from(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let path = args
        .opts
        .get("from")
        .and_then(|v| v.first())
        .cloned()
        .unwrap_or_default();
    // --from may only combine with --actor; every other decide option
    // duplicates a JSON field and is rejected before any observation.
    const FROM_ALLOWED: &[&str] = &["from", "actor"];
    for key in args.opts.keys() {
        if !FROM_ALLOWED.contains(&key.as_str()) {
            return err(format!("cannot combine --from with --{key}"));
        }
    }
    if args.flag("replayable") {
        return err("cannot combine --from with --replayable");
    }
    let text = std::fs::read_to_string(&path)
        .map_err(|e| CmdError::Msg(format!("cannot read {path}: {e}")))?;
    let req: Value = serde_json::from_str(&text)
        .map_err(|e| CmdError::Msg(format!("bad --from JSON: {e}")))?;
    let obj = req
        .as_object()
        .ok_or_else(|| CmdError::Msg("--from input must be a JSON object".to_string()))?;
    const KNOWN: &[&str] = &[
        "source", "event_id", "target", "conclusion", "reason", "claim",
        "level", "compared", "scope", "supersedes", "premises", "evidence",
        "anchor", "attempt", "approval",
    ];
    for k in obj.keys() {
        if !KNOWN.contains(&k.as_str()) {
            return err(format!("--from: unknown field {k:?}"));
        }
    }
    if obj.contains_key("approval") {
        return err(
            "--from does not support approval; confirmation is a separate act (`gj confirm`)",
        );
    }
    let actor = args.actor();
    let get_str = |k: &str| obj.get(k).and_then(Value::as_str).map(str::to_string);
    let source = get_str("source")
        .filter(|s| !s.is_empty())
        .ok_or_else(|| CmdError::Msg("--from: required field \"source\"".to_string()))?;
    let reason = get_str("reason")
        .filter(|s| !s.is_empty())
        .ok_or_else(|| CmdError::Msg("--from: required field \"reason\"".to_string()))?;
    let conclusion = get_str("conclusion")
        .filter(|s| !s.is_empty())
        .ok_or_else(|| CmdError::Msg("--from: required field \"conclusion\"".to_string()))?;
    match conclusion.as_str() {
        "Accept" | "Defer" | "Reject" | "Hold" | "Integrate" => {}
        _ => return err(format!("--from: invalid conclusion {conclusion:?}")),
    }
    // target: "current" or a SubjectRef object
    let target_v = obj
        .get("target")
        .ok_or_else(|| CmdError::Msg("--from: required field \"target\"".to_string()))?;
    let target = if target_v.as_str() == Some("current") {
        DecideTarget::Current
    } else if let Some(t) = target_v.as_object() {
        match t.get("kind").and_then(Value::as_str) {
            Some("conflict") => DecideTarget::Conflict(
                t.get("conflict").and_then(Value::as_str).unwrap_or("").to_string(),
            ),
            Some("code_conflict") => DecideTarget::CodeConflict(
                t
                    .get("code_conflict")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
            ),
            Some("change_anchor") => DecideTarget::Anchor(
                t.get("anchor").and_then(Value::as_str).unwrap_or("").to_string(),
            ),
            Some(_) => {
                let mut m = serde_json::Map::new();
                for (k, v) in t {
                    m.insert(k.clone(), v.clone());
                }
                let payload = records::mk("SubjectRef", m).map_err(CmdError::Msg)?;
                DecideTarget::SubjectRef(payload)
            }
            None => return err("--from: target.kind is required"),
        }
    } else {
        return err("--from: target must be \"current\" or a SubjectRef object");
    };
    // compared proposals: {label, summary, proposer, outcome, reason, milestone}
    let compared_declared = obj.contains_key("compared");
    let mut compared: Vec<Compared> = Vec::new();
    if let Some(cv) = obj.get("compared") {
        let arr = cv
            .as_array()
            .ok_or_else(|| CmdError::Msg("--from: compared must be an array".to_string()))?;
        for c in arr {
            let co = c
                .as_object()
                .ok_or_else(|| CmdError::Msg("--from: compared entries must be objects".to_string()))?;
            let gs = |k: &str| co.get(k).and_then(Value::as_str).map(str::to_string);
            compared.push(Compared {
                label: gs("label").unwrap_or_default(),
                summary: gs("summary").unwrap_or_default(),
                proposer: gs("proposer"),
                outcome: gs("outcome"),
                reason: gs("reason"),
                milestone: gs("milestone"),
                proposal: gs("proposal"),
            });
        }
    }
    // same defaults as the flag path: proposer=actor, reason=judgment reason,
    // empty strings treated as absent
    for it in compared.iter_mut() {
        for f in [
            &mut it.proposer,
            &mut it.outcome,
            &mut it.reason,
            &mut it.milestone,
            &mut it.proposal,
        ] {
            if f.as_deref() == Some("") {
                *f = None;
            }
        }
        if it.proposer.is_none() {
            it.proposer = Some(actor.clone());
        }
        if it.reason.is_none() {
            it.reason = Some(reason.clone());
        }
    }
    validate_compared(&compared)?;
    // attempt must be omitted or a non-empty string — an explicit
    // empty/non-string value is invalid input, not "no binding"
    // (parity with cli.py, N2-R25)
    let attempt = match obj.get("attempt") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if !s.trim().is_empty() => Some(s.clone()),
        Some(_) => {
            return err("--from: attempt must be a non-empty string".to_string())
        }
    };
    if attempt.is_some() && compared.is_empty() {
        return err("--from: attempt requires compared proposals");
    }
    // scope: omitted -> Unknown; explicit -> validated Scope payload
    // (explicit empty collections stay Declared, distinct from omitted)
    let scope = match obj.get("scope") {
        None | Some(Value::Null) => records::scope_unknown(),
        Some(v) => {
            let o = v
                .as_object()
                .ok_or_else(|| CmdError::Msg("--from: scope must be an object".to_string()))?;
            let mut m = serde_json::Map::new();
            for (k, x) in o {
                m.insert(k.clone(), x.clone());
            }
            records::mk("Scope", m).map_err(CmdError::Msg)?
        }
    };
    // supersedes: [{predecessor, replacement_scope}] — validated again
    // against the ledger at publish time (same target, scope containment)
    let mut supersedes: Vec<Value> = Vec::new();
    if let Some(sv) = obj.get("supersedes") {
        let arr = sv
            .as_array()
            .ok_or_else(|| CmdError::Msg("--from: supersedes must be an array".to_string()))?;
        for e in arr {
            let eo = e
                .as_object()
                .ok_or_else(|| CmdError::Msg("--from: supersedes entries must be objects".to_string()))?;
            let mut m = serde_json::Map::new();
            for (k, x) in eo {
                m.insert(k.clone(), x.clone());
            }
            supersedes.push(records::mk("Supersession", m).map_err(CmdError::Msg)?);
        }
    }
    // premises: omitted -> Unknown manifest; explicit -> id/prefix
    let premises = match obj.get("premises") {
        None | Some(Value::Null) => PremisesMode::Unknown,
        Some(Value::String(s)) => PremisesMode::Id(s.clone()),
        Some(_) => return err("--from: premises must be a manifest id string"),
    };
    // evidence: ids of existing capsules attached by reference
    let mut evidence_refs: Vec<String> = Vec::new();
    if let Some(ev) = obj.get("evidence") {
        let arr = ev
            .as_array()
            .ok_or_else(|| CmdError::Msg("--from: evidence must be an array of ids".to_string()))?;
        for e in arr {
            evidence_refs.push(
                e.as_str()
                    .ok_or_else(|| CmdError::Msg("--from: evidence entries must be strings".to_string()))?
                    .to_string(),
            );
        }
    }
    let job = DecisionJob {
        actor,
        idem_source: source.clone(),
        event_id: get_str("event_id"),
        // digest covers the semantic request only — auto-derived CutRef
        // and observation timestamps are never part of the input
        input_digest: Some(crate::canon::artifact_hash(
            crate::canon::py_json_dumps(&req).as_bytes(),
        )),
        target,
        link_anchor: get_str("anchor"),
        compared_declared,
        conclusion,
        level: get_str("level").unwrap_or_else(|| "Level2".into()),
        reason,
        claim: get_str("claim"),
        scope,
        supersedes,
        premises,
        evidence_refs,
        compared,
        milestone: None,
        attempt,
        evidence_cmd: None,
        evidence_claim: None,
        evidence_method: None,
        replayable: false,
        extra_result: vec![("source".into(), Value::String(source))],
    };
    run_decision(cwd, job)
}
pub fn cmd_confirm(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let judgment_prefix = args.positional.first().cloned().unwrap_or_default();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;

    let ruleset_id = ruleset_now(&ledger)?;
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

    // idempotent replay: a VERIFIED confirmed descendant of the
    // candidate? A crafted confirmation `why` would reject must not
    // satisfy the resend either (N2-R13)
    let confirmed_now = confirmed_set_at(&ledger, head.as_deref())?;
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Judgment"
            && confirmed_now.contains(oid)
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
    let (ctx_payload, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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
    let ruleset_id = ruleset_now(&ledger)?;
    let granter = authority_for(&ledger, &actor, "Delegate", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no Delegate authority")))?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let confirmed_now = confirmed_set_at(&ledger, head.as_deref())?;
    let j_oid = resolve_confirmed(&objs, args.opt("judgment").unwrap_or(""), &confirmed_now)?;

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
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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
    let ruleset_id = ruleset_now(&ledger)?;
    let granter = authority_for(&ledger, &actor, "Delegate", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no Delegate authority")))?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let confirmed_now = confirmed_set_at(&ledger, head.as_deref())?;
    let j_oid = resolve_confirmed(&objs, args.opt("judgment").unwrap_or(""), &confirmed_now)?;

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
    // N2-R10: only VERIFIED Revoke changes count as already-revoked —
    // the same view `why` and `authority_for` apply
    let already = crate::why::verified_revoked_set(
        &ledger,
        &objs,
        head.as_deref(),
    )?
    .contains(&target_auth);
    if already {
        return err(format!("authority {} already revoked", &target_auth[..12.min(target_auth.len())]));
    }

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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

fn confirmed_by_target(
    objs: &VisibleObjects,
    confirmed_ids: &HashSet<String>,
) -> HashMap<String, Vec<(String, Value)>> {
    let mut groups: HashMap<String, Vec<(String, Value)>> = HashMap::new();
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt != "Judgment" || !confirmed_ids.contains(oid) {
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
    let confirmed_now = confirmed_set_at(&ledger, head.as_deref())?;
    let mut candidates = Vec::new();
    for (_tkey, members) in confirmed_by_target(&objs, &confirmed_now) {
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
    let ruleset_id = ruleset_now(&ledger)?;
    let kind = args.opt("kind").ok_or_else(|| CmdError::Msg("--kind is required".into()))?;
    let valid_kinds = [
        "LogicalContradiction", "ResourceInterference", "ScopeCollision",
        "ArchitecturalIncompatibility", "GoalTradeoff",
    ];
    if !valid_kinds.contains(&kind) {
        return err(format!("invalid choice: {kind:?}"));
    }

    let objs = ledger.visible_objects(head.as_deref())?;
    let confirmed_now = confirmed_set_at(&ledger, head.as_deref())?;
    let mut participants: Vec<String> = Vec::new();
    for prefix in args.opt("participants").unwrap_or("").split(',') {
        let prefix = prefix.trim();
        if prefix.is_empty() {
            continue;
        }
        let (oid, _) = resolve_judgment(&objs, prefix, Some(&confirmed_now))?;
        participants.push(oid);
    }
    participants.sort();
    participants.dedup();
    if participants.len() < 2 {
        return err("a Conflict needs at least 2 participants");
    }

    let overlap = match args.opt("overlap-json") {
        None => records::scope_declared_empty(),
        Some(raw) => {
            let doc: Value = serde_json::from_str(raw).map_err(|e| {
                CmdError::Msg(format!("--overlap-json: invalid JSON: {e}"))
            })?;
            scope_payload(&doc, "--overlap-json")?
        }
    };
    let overlap_key = crate::canon::py_json_dumps(&overlap);
    let existing: HashSet<(Vec<String>, String, String)> = objs
        .iter_ordered()
        .filter(|(_, (rt, p))| {
            rt == "Conflict"
                && crate::why::conflict_parts(p).is_some()
                && p.get("kind").map(Value::is_string).unwrap_or(false)
        })
        .map(|(_, (_, p))| {
            let mut ps: Vec<String> = crate::why::conflict_parts(p)
                .unwrap()
                .into_iter()
                .collect();
            ps.sort();
            let ov = match p.get("overlap") {
                Some(v) if !crate::why::py_falsy(v) => v.clone(),
                _ => json!({}),
            };
            (
                ps,
                p.get("kind").and_then(Value::as_str).unwrap_or("").to_string(),
                crate::canon::py_json_dumps(&ov),
            )
        })
        .collect();
    if existing.contains(&(participants.clone(), kind.to_string(), overlap_key.clone())) {
        return Ok(json!({
            "revision": head,
            "conflict": "existing",
            "participants": participants,
            "kind": kind,
        }));
    }

    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
    let manifest = latest_of(&ledger, "PremiseManifest");
    let conflict = records::mk_map(
        "Conflict",
        &[
            ("participants", Value::Array(participants.iter().cloned().map(Value::String).collect())),
            ("kind", Value::String(kind.to_string())),
            ("overlap", overlap),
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
    let ruleset_id = ruleset_now(&ledger)?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (confirmed_now, edges_now) = confirmed_sets_at(&ledger, head.as_deref())?;
    let src = resolve_confirmed(&objs, args.opt("from").unwrap_or(""), &confirmed_now)?;
    let dst = resolve_confirmed(&objs, args.opt("to").unwrap_or(""), &confirmed_now)?;
    if src == dst {
        return err("a judgment cannot defeat itself");
    }
    // an INVALID Defeats edge must not satisfy the resend either —
    // only verified edges count as "existing" (N2-R13)
    let existing: HashSet<(String, String)> = objs
        .iter_ordered()
        .filter(|(oid, (rt, _))| rt == "Defeats" && edges_now.contains(*oid))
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
    if !edge_confirmer_ok(&ledger, head.as_deref(), &objs, &actor, &src)? {
        return err(format!(
            "principal {actor:?} is neither the confirmer of {} nor holds both ConfirmJudgment and ConfirmEdge (SE-2)",
            &src[..12.min(src.len())]
        ));
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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

/// cli.cmd_qualifies: record a Qualifies edge (VS-3). When the guard
/// matches, `to`'s applicability is restricted to its scope AND-ed with
/// --condition. Recording does not evaluate the condition.
pub fn cmd_qualifies(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = ruleset_now(&ledger)?;
    let raw = args
        .opt("condition")
        .ok_or_else(|| CmdError::Msg("--condition is required".into()))?;
    let doc: Value = serde_json::from_str(raw)
        .map_err(|e| CmdError::Msg(format!("--condition: invalid JSON: {e}")))?;
    let condition = scope_payload(&doc, "--condition")?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (_confirmed_now, edges_now) = confirmed_sets_at(&ledger, head.as_deref())?;
    let src = resolve_confirmed(&objs, args.opt("from").unwrap_or(""), &_confirmed_now)?;
    let dst = resolve_confirmed(&objs, args.opt("to").unwrap_or(""), &_confirmed_now)?;
    if src == dst {
        return err("a judgment cannot qualify itself");
    }
    for (oid, (rt, p)) in objs.iter_ordered() {
        if rt == "Qualifies"
            && edges_now.contains(oid)
            && p.get("from").and_then(Value::as_str) == Some(src.as_str())
            && p.get("to").and_then(Value::as_str) == Some(dst.as_str())
            && p.get("condition") == Some(&condition)
        {
            return Ok(json!({
                "revision": head,
                "qualifies": "existing",
                "from": src,
                "to": dst,
            }));
        }
    }
    if !edge_confirmer_ok(&ledger, head.as_deref(), &objs, &actor, &src)? {
        return err(format!(
            "principal {actor:?} is neither the confirmer of {} nor holds both ConfirmJudgment and ConfirmEdge (SE-2)",
            &src[..12.min(src.len())]
        ));
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
    let conf = edge_confirmation(&ledger, &actor, &cut, None, None)?;
    let qualifies = records::mk_map(
        "Qualifies",
        &[
            ("from", Value::String(src.clone())),
            ("to", Value::String(dst.clone())),
            ("confirmation", conf),
            ("condition", condition),
        ],
    ).map_err(CmdError::Msg)?;
    let qid = records::oid("Qualifies", &qualifies);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("qualifies".into()), "Qualifies".into(), qualifies),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj qualifies`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "qualifies": qid,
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
    let ruleset_id = ruleset_now(&ledger)?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (confirmed_now, edges_now) = confirmed_sets_at(&ledger, head.as_deref())?;
    let (jid, jp) = resolve_judgment(&objs, args.opt("judgment").unwrap_or(""), Some(&confirmed_now))?;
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
    let participants: HashSet<String> = match crate::why::conflict_parts(&cp) {
        Some(parts) => parts,
        None => {
            return err(format!(
                "conflict {} is malformed",
                &cid[..12.min(cid.len())]
            ))
        }
    };
    if participants.contains(&jid) {
        return err("the resolving judgment must not be a participant of its own conflict");
    }
    let mut resolved_set: HashSet<String> = HashSet::new();
    for prefix in args.opt("selected").unwrap_or("").split(',') {
        let prefix = prefix.trim();
        if prefix.is_empty() {
            continue;
        }
        let (oid, _) = resolve_judgment(&objs, prefix, None)?;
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
    let (edge_oid, _edge) = find_edge(&objs, "Resolves", &jid, &cid, Some(&resolved), Some(&edges_now));
    if let Some(eoid) = edge_oid {
        return edge_replay(&ledger, &eoid, &[
            ("resolves", Value::String(eoid.clone())),
            ("judgment", Value::String(jid.clone())),
            ("conflict", Value::String(cid.clone())),
            ("selected", Value::Array(resolved.iter().cloned().map(Value::String).collect())),
        ]);
    }
    if !edge_confirmer_ok(&ledger, head.as_deref(), &objs, &actor, &jid)? {
        return err(format!(
            "principal {actor:?} is neither the confirmer of {} nor holds both ConfirmJudgment and ConfirmEdge (SE-2)",
            &jid[..12.min(jid.len())]
        ));
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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
            let head2 = ledger.current_head()?;
            let objs2 = ledger.visible_objects(head2.as_deref())?;
            let (_c2, edges2) = confirmed_sets_at(&ledger, head2.as_deref())?;
            let (eo2, _) = find_edge(&objs2, "Resolves", &jid, &cid, Some(&resolved), Some(&edges2));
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
    let ruleset_id = ruleset_now(&ledger)?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (confirmed_now, edges_now) = confirmed_sets_at(&ledger, head.as_deref())?;
    let (jid, jp) = resolve_judgment(&objs, args.opt("judgment").unwrap_or(""), Some(&confirmed_now))?;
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
    let participants: HashSet<String> = match crate::why::conflict_parts(&cp) {
        Some(parts) => parts,
        None => {
            return err(format!(
                "conflict {} is malformed",
                &cid[..12.min(cid.len())]
            ))
        }
    };
    if participants.contains(&jid) {
        return err("the acknowledging judgment must not be a participant of its own conflict");
    }
    let edge_auth = authority_for(&ledger, &actor, "ConfirmEdge", head.as_deref())?
        .ok_or_else(|| CmdError::Msg(format!("principal {actor:?} holds no ConfirmEdge authority")))?;
    let (edge_oid, _e) = find_edge(&objs, "AcknowledgesTension", &jid, &cid, None, Some(&edges_now));
    if let Some(eoid) = edge_oid {
        return edge_replay(&ledger, &eoid, &[
            ("acknowledges", Value::String(eoid.clone())),
            ("judgment", Value::String(jid.clone())),
            ("conflict", Value::String(cid.clone())),
        ]);
    }
    if !edge_confirmer_ok(&ledger, head.as_deref(), &objs, &actor, &jid)? {
        return err(format!(
            "principal {actor:?} is neither the confirmer of {} nor holds both ConfirmJudgment and ConfirmEdge (SE-2)",
            &jid[..12.min(jid.len())]
        ));
    }
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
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
            let head2 = ledger.current_head()?;
            let objs2 = ledger.visible_objects(head2.as_deref())?;
            let (_c2, edges2) = confirmed_sets_at(&ledger, head2.as_deref())?;
            let (eo2, _) = find_edge(&objs2, "AcknowledgesTension", &jid, &cid, None, Some(&edges2));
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
    // D-2/EV: verification references must resolve, have the right type,
    // and bind to THIS evidence's target before the event is accepted.
    let ep = objs.get(&eid).map(|(_, p)| p.clone()).unwrap_or(Value::Null);
    let mut verif_ref = args
        .opt("verification")
        .map(str::to_string);
    if let Some(vref) = args.opt("verification") {
        if kind != "VerificationRecorded" {
            return err("--verification requires --kind VerificationRecorded");
        }
        let matches: Vec<(String, String, Value)> = objs
            .iter_ordered()
            .filter(|(oid, (rt, _))| {
                oid.starts_with(vref)
                    && matches!(rt.as_str(), "VerificationRecord" | "AttestationVerification")
            })
            .map(|(o, (rt, p))| (o.clone(), rt.clone(), p.clone()))
            .collect();
        if matches.len() != 1 {
            return err(format!(
                "expected exactly 1 verification record matching {vref:?}, found {}",
                matches.len()
            ));
        }
        let (vid, rt, vp) = matches.into_iter().next().unwrap();
        if rt == "VerificationRecord" {
            if let Some(commit) = crate::why::evidence_target_commit_pub(&objs, &ep) {
                if crate::why::s_opt(&vp, "commit") != Some(commit.as_str()) {
                    return err(
                        "verification record targets a different commit than the evidence",
                    );
                }
            }
        } else {
            let aid = crate::why::s_opt(&vp, "attestation").unwrap_or("");
            let ok = objs
                .get(aid)
                .map(|(rt2, p2)| {
                    rt2 == "Attestation"
                        && crate::why::s_opt(p2, "artifact")
                            == crate::why::s_opt(&ep, "artifact")
                })
                .unwrap_or(false);
            if !ok {
                return err(
                    "attestation verification does not bind this evidence's artifact",
                );
            }
        }
        verif_ref = Some(vid);
    }
    let mut att_ref = args.opt("attestation").map(str::to_string);
    if let Some(aref) = args.opt("attestation") {
        if kind != "AttestationAdded" {
            return err("--attestation requires --kind AttestationAdded");
        }
        let (aid, _) = resolve_typed(&objs, aref, "Attestation")?;
        att_ref = Some(aid);
    }
    let event = records::mk_map(
        "EvidenceEvent",
        &[
            ("evidence", Value::String(eid.clone())),
            ("kind", Value::String(kind.to_string())),
            ("recorder", Value::String(actor)),
            ("observed_at", Value::Number(records::now_ms().into())),
            ("attestation", att_ref.map(Value::String).unwrap_or(Value::Null)),
            ("unavailable_resource", args.opt("resource").map(|s| Value::String(s.to_string())).unwrap_or(Value::Null)),
            ("verification", verif_ref.map(Value::String).unwrap_or(Value::Null)),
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

// --- requirement / evidence-replay (VO-1/VO-2, D-2) ---

fn scope_payload(doc: &Value, field: &str) -> Result<Value, CmdError> {
    let m = doc
        .as_object()
        .ok_or_else(|| CmdError::Msg(format!("{field}: must be a JSON object")))?;
    records::mk("Scope", m.clone()).map_err(CmdError::Msg)
}

pub fn cmd_requirement(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    ledger.current_head()?;
    require_token(&ledger, args)?;
    let target_arg = args.opt("target").unwrap_or("current");
    let target_ref = if target_arg == "current" {
        let info = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
        records::subject(
            "change_anchor",
            &[("anchor", info.get("anchor").cloned().unwrap_or(Value::Null))],
        )
    } else {
        let doc: Value = serde_json::from_str(target_arg)
            .map_err(|e| CmdError::Msg(format!("--target: invalid JSON: {e}")))?;
        let m = doc
            .as_object()
            .cloned()
            .ok_or_else(|| CmdError::Msg("--target: must be a SubjectRef object".into()))?;
        records::mk("SubjectRef", m).map_err(CmdError::Msg)?
    };
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;

    let scope = match args.opt("scope-json") {
        None => records::scope_unknown(),
        Some(raw) => {
            let doc: Value = serde_json::from_str(raw).map_err(|e| {
                CmdError::Msg(format!("--scope-json: invalid JSON: {e}"))
            })?;
            scope_payload(&doc, "--scope-json")?
        }
    };

    let mut templates: Vec<Value> = Vec::new();
    let mut seen_keys: HashSet<String> = HashSet::new();
    if let Some(tpath) = args.opt("templates-json") {
        let text = std::fs::read_to_string(tpath).map_err(|e| {
            CmdError::Msg(format!("--templates-json: cannot read {tpath:?}: {e}"))
        })?;
        let tdoc: Value = serde_json::from_str(&text).map_err(|e| {
            CmdError::Msg(format!("--templates-json: invalid JSON: {e}"))
        })?;
        let arr = tdoc
            .as_array()
            .ok_or_else(|| CmdError::Msg("--templates-json: expected a JSON array".into()))?;
        for t in arr {
            let o = t
                .as_object()
                .ok_or_else(|| CmdError::Msg("--templates-json: entries must be objects".into()))?;
            let key = o
                .get("key")
                .and_then(Value::as_str)
                .filter(|k| !k.is_empty())
                .ok_or_else(|| {
                    CmdError::Msg("--templates-json: template.key required".into())
                })?
                .to_string();
            if !seen_keys.insert(key.clone()) {
                return err(format!(
                    "--templates-json: duplicate template key {key:?}"
                ));
            }
            let accepted = o
                .get("accepted_evidence")
                .and_then(Value::as_str)
                .unwrap_or("");
            if !["Replayable", "Attested", "Both"].contains(&accepted) {
                return err(
                    "--templates-json: accepted_evidence must be Replayable|Attested|Both",
                );
            }
            if let Some(outcome) = o.get("expected_outcome") {
                // VO-2: obligation satisfaction requires the verification
                // command itself to succeed, so a Failure expectation can
                // never be Satisfied — reject it at registration.
                if outcome.as_str() != Some("Success") {
                    return err(
                        "--templates-json: expected_outcome must be Success (Failure expectations are not satisfiable)",
                    );
                }
            }
            let tpl_scope = match o.get("scope") {
                None | Some(Value::Null) => records::scope_declared_empty(),
                Some(v) => scope_payload(v, &format!("template {key:?} scope"))?,
            };
            let tpl = records::mk_map(
                "Template",
                &[
                    ("key", Value::String(key.clone())),
                    ("target", target_ref.clone()),
                    ("scope", tpl_scope),
                    (
                        "criterion",
                        o.get("criterion").cloned().unwrap_or(Value::Null),
                    ),
                    (
                        "expected_result",
                        o.get("expected_result").cloned().unwrap_or(Value::Null),
                    ),
                    (
                        "expected_outcome",
                        o.get("expected_outcome").cloned().unwrap_or(Value::Null),
                    ),
                    ("accepted_evidence", Value::String(accepted.to_string())),
                    ("runner", o.get("runner").cloned().unwrap_or(Value::Null)),
                    (
                        "environment",
                        o.get("environment").cloned().unwrap_or(Value::Null),
                    ),
                ],
            )
            .map_err(|e| CmdError::Msg(format!("template {key:?}: {e}")))?;
            templates.push(tpl);
        }
    }

    let mut previous = Value::Null;
    if let Some(p) = args.opt("previous") {
        let (poid, _) = resolve_typed(&objs, p, "Requirement")?;
        for (_, (rt, p2)) in objs.iter_ordered() {
            if rt == "Requirement" && crate::why::s_opt(p2, "previous") == Some(poid.as_str()) {
                return err(
                    "requirement chain already has a successor for that version (VO-1: no branching)",
                );
            }
        }
        previous = Value::String(poid);
    }

    let mut tpl_ids: Vec<String> = templates
        .iter()
        .map(|t| records::oid("Template", t))
        .collect();
    tpl_ids.sort();
    let req = records::mk_map(
        "Requirement",
        &[
            ("target", target_ref),
            ("scope", scope),
            (
                "expected_behavior",
                records::claim("Requirement", args.opt("expected-behavior").unwrap_or(""), None),
            ),
            (
                "templates",
                Value::Array(tpl_ids.iter().map(|t| Value::String(t.clone())).collect()),
            ),
            ("previous", previous),
        ],
    )
    .map_err(CmdError::Msg)?;
    let req_id = records::oid("Requirement", &req);
    let mut tx: Vec<TxItem> = templates
        .iter()
        .map(|t| {
            (
                Some(format!("template:{}", records::oid("Template", t)[..12].to_string())),
                "Template".to_string(),
                t.clone(),
            )
        })
        .collect();
    tx.push((Some("requirement".into()), "Requirement".into(), req));
    let head = ledger.current_head()?;
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj requirement`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "requirement": req_id,
        "templates": tpl_ids,
    }))
}

pub fn cmd_evidence_replay(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let prefix = args
        .positional
        .first()
        .cloned()
        .unwrap_or_default();
    let (eid, ep) = find_evidence(&objs, &prefix)?;
    let req_prefix = args
        .opt("requirement")
        .ok_or_else(|| CmdError::Msg("--requirement is required".into()))?;
    let (req_oid, req) = resolve_typed(&objs, req_prefix, "Requirement")?;
    let tkey = args
        .opt("template")
        .ok_or_else(|| CmdError::Msg("--template is required".into()))?;
    let mut tpl: Option<Value> = None;
    for tid in req
        .get("templates")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if let Some(tid_str) = tid.as_str() {
            if let Some((rt, p)) = objs.get(tid_str) {
                if rt == "Template" && crate::why::s_opt(p, "key") == Some(tkey) {
                    tpl = Some(p.clone());
                    break;
                }
            }
        }
    }
    let tpl = tpl.ok_or_else(|| {
        CmdError::Msg(format!(
            "no template {tkey:?} in requirement {}",
            &req_oid[..req_oid.len().min(12)]
        ))
    })?;
    let merged = crate::why::merge_scopes(req.get("scope"), tpl.get("scope"));
    let okey = records::mk_map(
        "ObligationKey",
        &[
            ("requirement_version", Value::String(req_oid.clone())),
            ("template_key", Value::String(tkey.to_string())),
            (
                "target",
                tpl.get("target").cloned().unwrap_or(Value::Null),
            ),
            ("scope", merged),
        ],
    )
    .map_err(CmdError::Msg)?;
    let okey_id = records::oid("ObligationKey", &okey);

    let spec = ep.get("replay_spec").cloned().unwrap_or(Value::Null);
    if !spec.is_object() {
        return err("evidence has no replay_spec; nothing to replay");
    }
    let etarget = crate::why::subject_change(&objs, ep.get("target").unwrap_or(&Value::Null));
    let ktarget = crate::why::subject_change(&objs, okey.get("target").unwrap_or(&Value::Null));
    if etarget.is_none() || ktarget.is_none() || etarget != ktarget {
        return err("evidence target does not match the obligation target");
    }
    let commit = crate::why::evidence_target_commit_pub(&objs, &ep)
        .ok_or_else(|| CmdError::Msg("cannot resolve the evidence target's commit".into()))?;
    // VO-2: every replay input must be retrievable AND content-verified
    // BEFORE execution — criterion and the whole closure, read once
    // each. A corrupted or renamed artifact aborts the replay.
    let mut spec_refs: Vec<String> = Vec::new();
    if let Some(c) = crate::why::s_opt(&spec, "criterion") {
        spec_refs.push(c.to_string());
    }
    for r in crate::why::s_vec(&spec, "closure") {
        spec_refs.push(r);
    }
    let mut verified: std::collections::HashMap<String, Vec<u8>> =
        std::collections::HashMap::new();
    for refr in &spec_refs {
        let data = ledger
            .get_artifact_verified(refr)
            .map_err(|e| CmdError::Msg(format!("replay input artifact invalid: {e}")))?;
        match data {
            Some(d) => {
                verified.insert(refr.clone(), d);
            }
            None => {
                return err(format!(
                    "replay input artifact unavailable: {}",
                    &refr[..refr.len().min(12)]
                ));
            }
        }
    }
    // Only the bound local runner under the CURRENT contract is
    // supported: the criterion must run inside a materialization of
    // the RECORDED commit under the SAME pinned environment profile
    // the capsule declared. Specs naming any other
    // runner/environment/contract — including legacy unpinned
    // "local" and pre-contract "local-shell" records — cannot be
    // honestly executed here.
    let cmd_hash = crate::why::s_opt(&spec, "criterion")
        .ok_or_else(|| CmdError::Msg("replay_spec.criterion missing".into()))?
        .to_string();
    let cmd_bytes = verified
        .get(&cmd_hash)
        .ok_or_else(|| CmdError::Msg("replay criterion artifact is unavailable".into()))?;
    let command = String::from_utf8(cmd_bytes.clone()).map_err(|_| {
        CmdError::Msg("replay criterion is not valid UTF-8".into())
    })?;
    // exec-argv-v1: the recorded criterion must still satisfy the
    // bounded contract under the CURRENT environment.
    let contract = argv_contract(&command);
    let actual_runner = records::REPLAY_RUNNER;
    let actual_env = contract
        .as_ref()
        .map(|(_, _, ident)| local_env_profile(ident));
    let (spec_runner, spec_env, spec_contract) = (
        crate::why::s_opt(&spec, "runner").unwrap_or(""),
        crate::why::s_opt(&spec, "environment").unwrap_or(""),
        crate::why::s_opt(&spec, "contract").unwrap_or(""),
    );
    if spec_contract != records::REPLAY_CONTRACT
        || spec_runner != actual_runner
        || contract.is_none()
        || Some(spec_env) != actual_env.as_deref()
    {
        return err(format!(
            "replay spec requires runner={spec_runner:?} environment={spec_env:?}; the current pinned profile is {actual_runner}/{:?} — the recorded environment cannot be reproduced",
            actual_env
        ));
    }
    // The ONE execution contract shared with --replayable acquisition:
    // materialize the recorded commit blob-verbatim and exec the bound
    // executable with only the pinned env inputs.
    let actual_env = actual_env.expect("contract checked above");
    let (exe, cargs, _) = contract.unwrap();
    let mut argv = vec![exe];
    argv.extend(cargs);
    let repo_root = ledger.repo_root.to_string_lossy().to_string();
    let (rc, so, se) = exec_in_commit(&repo_root, &commit, &argv)?;
    let mut output = format!("exit_code: {}\nreplayed_commit: {}\n\n", rc, commit).into_bytes();
    output.extend_from_slice(&so);
    output.extend_from_slice(&se);
    let out_hash = ledger.put_artifact(&output)?;
    let result = if rc == 0 { "pass" } else { "fail" };
    let vr = records::mk_map(
        "VerificationRecord",
        &[
            ("commit", Value::String(commit)),
            ("runner", Value::String(actual_runner.to_string())),
            ("environment", Value::String(actual_env)),
            ("criterion", Value::String(cmd_hash)),
            ("result", Value::String(result.to_string())),
            ("obligation", Value::String(okey_id.clone())),
            (
                "replay_binding",
                Value::String("commit-materialized".to_string()),
            ),
        ],
    )
    .map_err(CmdError::Msg)?;
    let vr_id = records::oid("VerificationRecord", &vr);
    let ev = records::mk_map(
        "EvidenceEvent",
        &[
            ("evidence", Value::String(eid.clone())),
            ("kind", Value::String("VerificationRecorded".into())),
            ("recorder", Value::String(actor)),
            ("observed_at", Value::Number(records::now_ms().into())),
            ("verification", Value::String(vr_id.clone())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let mut tx: Vec<TxItem> = Vec::new();
    if !objs.map.contains_key(&okey_id) {
        tx.push((
            Some("obligation".into()),
            "ObligationKey".into(),
            okey,
        ));
    }
    tx.push((Some("verification".into()), "VerificationRecord".into(), vr));
    tx.push((Some("event".into()), "EvidenceEvent".into(), ev));
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj evidence-replay`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "verification": vr_id,
        "obligation": okey_id,
        "result": result,
        "output_artifact": out_hash,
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

/// `gj rewrite`: explicit RewriteRecord for operations jj cannot map on
/// its own (split/squash/undo). The caller asserts the anchor
/// correspondence; the record cites kind, both operations, and a
/// provenance digest of the assertion. Idempotent: an identical record
/// is not republished.
pub fn cmd_rewrite(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let kind = args.opt("kind").unwrap_or("");
    if !matches!(kind, "Amend" | "Rebase" | "Split" | "Squash" | "Undo") {
        return err(format!("invalid rewrite kind {kind:?}"));
    }
    let srcs = args.all("from");
    let dsts = args.all("to");
    if srcs.is_empty() || dsts.is_empty() {
        return err("rewrite requires at least one --from and --to");
    }
    if srcs.len() != dsts.len() {
        return err("rewrite --from/--to counts must match pairwise");
    }
    let sources: Vec<String> = srcs.iter().map(|p| resolve_anchor(&objs, p)).collect::<Result<_, _>>()?;
    let dests: Vec<String> = dsts.iter().map(|p| resolve_anchor(&objs, p)).collect::<Result<_, _>>()?;
    // N2: the same contract why::rewrite_edges enforces at read time —
    // endpoints must be well-formed anchors and kinds that cannot
    // cross changes require same-change endpoints. before/after are
    // DERIVED from the endpoints so a valid mapping always satisfies
    // the coordinate check (parity with cli.py cmd_rewrite).
    for s in &sources {
        if crate::why::anchor_endpoint(&objs, s).is_none() {
            return err(format!("rewrite source {} is not a well-formed ChangeAnchor", &s[..s.len().min(12)]));
        }
    }
    for d in &dests {
        if crate::why::anchor_endpoint(&objs, d).is_none() {
            return err(format!("rewrite destination {} is not a well-formed ChangeAnchor", &d[..d.len().min(12)]));
        }
    }
    if kind != "Squash" && kind != "Split" {
        for (s, d) in sources.iter().zip(dests.iter()) {
            let sc = objs.get(s).and_then(|(_, p)| p.get("change")).cloned();
            let dc = objs.get(d).and_then(|(_, p)| p.get("change")).cloned();
            if sc != dc {
                return err(format!("rewrite kind {kind} cannot map across changes"));
            }
        }
    }
    // N2-R4: every mapping must share ONE (before, after) coordinate
    // pair — all source anchors sit on `before`, all destination
    // anchors on `after`; mixed pairs belong in separate records.
    // String order is not jj op order, so direction is validated on
    // the op graph: `before` must be a proper ancestor of `after`
    // (parity with cli.py cmd_rewrite).
    let src_ops: std::collections::HashSet<Value> = sources
        .iter()
        .map(|s| objs.get(s).and_then(|(_, p)| p.get("operation")).cloned().unwrap_or(Value::Null))
        .collect();
    let dst_ops: std::collections::HashSet<Value> = dests
        .iter()
        .map(|d| objs.get(d).and_then(|(_, p)| p.get("operation")).cloned().unwrap_or(Value::Null))
        .collect();
    if src_ops.len() != 1 || dst_ops.len() != 1 {
        return err(
            "rewrite mappings must share one before/after operation pair; issue mixed pairs as separate records",
        );
    }
    let before = src_ops.iter().next().cloned().unwrap_or(Value::Null);
    let after = dst_ops.iter().next().cloned().unwrap_or(Value::Null);
    let (Some(before_s), Some(after_s)) = (before.as_str(), after.as_str()) else {
        return err("rewrite before/after must be distinct operation ids");
    };
    if before_s == after_s {
        return err("rewrite before/after must be distinct operation ids");
    }
    if !jjinfo::op_ancestor(before_s, after_s, &repo_root, 10000)
        .map_err(|e| CmdError::Msg(e.to_string()))?
    {
        return err(
            "rewrite before operation is not an ancestor of after in the jj op graph",
        );
    }
    let before = before_s.to_string();
    let after = after_s.to_string();
    let (_operation, op_desc) = jjinfo::current_op_info(&repo_root)?;
    // N2-R4: an Undo record names its restore source explicitly — the
    // same-change anchor realizing the destination's commit whose op
    // predates the undo op on the jj op graph (parity with cli.py).
    let mut rewrite_fields: Vec<(&str, Value)> = vec![
        ("kind", Value::String(kind.to_string())),
        ("before", Value::String(before.clone())),
        ("after", Value::String(after.clone())),
        ("sources", Value::Array(sources.iter().map(|s| Value::String(s.clone())).collect())),
        ("destinations", Value::Array(dests.iter().map(|d| Value::String(d.clone())).collect())),
    ];
    let mut mappings = Vec::new();
    for (s, d) in sources.iter().zip(dests.iter()) {
        mappings.push(records::mk_map(
            "RewriteMapping",
            &[("source", Value::String(s.clone())), ("destination", Value::String(d.clone()))],
        ).map_err(CmdError::Msg)?);
    }
    rewrite_fields.push(("mappings", Value::Array(mappings)));
    let mut src_sorted = sources.clone();
    let mut dst_sorted = dests.clone();
    src_sorted.sort();
    dst_sorted.sort();
    let prov_input = json!({
        "kind": kind, "before": before, "after": after,
        "sources": src_sorted, "destinations": dst_sorted,
        "note": args.opt("note").unwrap_or(""),
        "actor": args.actor(), "op_desc": op_desc,
    });
    rewrite_fields.push((
        "provenance",
        Value::String(crate::canon::artifact_hash(
            crate::canon::py_json_dumps(&prov_input).as_bytes())),
    ));
    if kind == "Undo" && dests.len() == 1 {
        if let Ok(ops) = jjinfo::op_log(&repo_root, 10000) {
            let opmap: std::collections::HashMap<&str, (&Vec<String>, &str)> = ops
                .iter()
                .map(|(o, ps, d)| (o.as_str(), (ps, d.as_str())))
                .collect();
            let dch = crate::why::anchor_change(&objs, &dests[0]);
            let dcm = crate::why::anchor_commit(&objs, &dests[0]);
            if let (Some(dch), Some(dcm)) = (dch, dcm) {
                if let Some(rs) = restore_source_for(
                    &objs, &dch, &dcm, &dests[0], &after, &opmap,
                ) {
                    rewrite_fields.push((
                        "restore_source",
                        Value::String(rs),
                    ));
                }
            }
        }
    }
    let rewrite = records::mk_map("RewriteRecord", &rewrite_fields)
        .map_err(CmdError::Msg)?;
    let rid = records::oid("RewriteRecord", &rewrite);
    if objs.get(&rid).is_some() {
        return Ok(json!({"revision": head, "rewrite": rid, "replayed": true}));
    }
    let (r, _) = ledger.publish(&[(Some("rewrite".into()), "RewriteRecord".into(), rewrite)], None)?;
    Ok(json!({"revision": r, "rewrite": rid}))
}

/// cli.cmd_code_conflict: caller-asserted CodeConflict at an anchor (CA-4),
/// or `--from-jj` import of jj's own conflict state at --rev.
pub fn cmd_code_conflict(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let mut head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let ruleset_id = ruleset_now(&ledger)?;
    let from_jj = args.flag("from-jj");
    let mut rev_obs = String::new();
    let (aid, commit_id) = if from_jj {
        if args.opt("path").is_some()
            || !args.all("side").is_empty()
            || !args.all("missing").is_empty()
        {
            return err("--from-jj cannot be combined with --path/--side/--missing");
        }
        let anchor_arg = args.opt("anchor").unwrap_or("current");
        if anchor_arg != "current" {
            return err("--from-jj observes --rev's own anchor; --anchor is only for caller-asserted mode");
        }
        let rev = args.opt("rev").unwrap_or("@");
        let info = sync_jj(&mut ledger, &repo_root, &actor, rev)?;
        rev_obs = rev.to_string();
        head = ledger.current_head()?;
        (
            info.get("anchor").and_then(Value::as_str).unwrap_or("").to_string(),
            info.get("commit").and_then(Value::as_str).unwrap_or("").to_string(),
        )
    } else {
        let anchor_arg = args.opt("anchor").unwrap_or("current");
        if anchor_arg == "current" {
            let info = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
            head = ledger.current_head()?;
            (
                info.get("anchor").and_then(Value::as_str).unwrap_or("").to_string(),
                String::new(),
            )
        } else {
            let objs = ledger.visible_objects(head.as_deref())?;
            (resolve_anchor(&objs, anchor_arg)?, String::new())
        }
    };
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;

    if from_jj {
        let paths = jjinfo::conflicted_paths(&commit_id, &repo_root)?;
        if paths.is_empty() {
            return err(&format!(
                "no conflicted paths at {} ({})",
                rev_obs,
                &commit_id[..commit_id.len().min(12)]
            ));
        }
        let mut conflicts: Vec<Value> = Vec::new();
        let mut entries: Vec<Value> = Vec::new();
        for p in &paths {
            let terms = jjinfo::conflict_terms(&commit_id, p, &repo_root)?;
            let sides: Vec<Value> = terms
                .iter()
                .enumerate()
                .map(|(i, t)| {
                    let obj = t.get("object").and_then(Value::as_str);
                    records::mk_map(
                        "CodeConflictSide",
                        &[
                            ("label", Value::String(format!("side-{i}"))),
                            (
                                "object",
                                obj.map(|s| Value::String(s.to_string()))
                                    .unwrap_or(Value::Null),
                            ),
                            (
                                "missing_reason",
                                if obj.is_none() {
                                    Value::String("absent".into())
                                } else {
                                    Value::Null
                                },
                            ),
                        ],
                    )
                    .unwrap_or(Value::Null)
                })
                .collect();
            let conflict = records::mk_map(
                "CodeConflict",
                &[
                    ("anchor", Value::String(aid.clone())),
                    ("path", Value::String(p.clone())),
                    ("sides", Value::Array(sides)),
                    ("observed_at", cut.clone()),
                ],
            )
            .map_err(CmdError::Msg)?;
            let cid = records::oid("CodeConflict", &conflict);
            conflicts.push(conflict);
            entries.push(json!({
                "conflict": cid,
                "path": p,
                "sides": (0..terms.len()).map(|i| format!("side-{i}")).collect::<Vec<_>>(),
            }));
        }
        let mut tx: Vec<TxItem> = vec![
            (Some("context".into()), "ContextSnapshot".into(), ctx),
        ];
        for c in &conflicts {
            tx.push((
                Some("code_conflict".into()),
                "CodeConflict".into(),
                c.clone(),
            ));
        }
        let rid = match ledger.publish(&tx, head.as_deref()) {
            Ok((r, _)) => r,
            Err(LedgerError(m)) if m.starts_with("StaleParent") => {
                return err("ledger head moved; re-run `gj code-conflict`");
            }
            Err(e) => return Err(e.into()),
        };
        return Ok(json!({
            "revision": rid,
            "anchor": aid,
            "code_conflicts": entries,
        }));
    }

    let path = args
        .opt("path")
        .ok_or_else(|| CmdError::Msg("--path is required (or use --from-jj)".into()))?;
    // label -> (object, missing_reason); sorted by label for determinism
    let mut side_map: std::collections::BTreeMap<String, (Option<String>, Option<String>)> =
        std::collections::BTreeMap::new();
    for spec in args.all("side") {
        let (label, obj) = match spec.split_once('=') {
            Some((l, o)) => (l.to_string(), Some(o.to_string())),
            None => (spec.clone(), None),
        };
        side_map.entry(label).or_insert((None, None)).0 = obj;
    }
    for spec in args.all("missing") {
        let (label, reason) = match spec.split_once('=') {
            Some((l, r)) => (l.to_string(), Some(r.to_string())),
            None => (spec.clone(), None),
        };
        side_map.entry(label).or_insert((None, None)).1 = reason;
    }
    if side_map.is_empty() {
        return err("code-conflict needs at least one --side");
    }
    let sides: Vec<Value> = side_map
        .iter()
        .map(|(label, (obj, missing))| {
            records::mk_map(
                "CodeConflictSide",
                &[
                    ("label", Value::String(label.clone())),
                    ("object", obj.clone().map(Value::String).unwrap_or(Value::Null)),
                    ("missing_reason", missing.clone().map(Value::String).unwrap_or(Value::Null)),
                ],
            )
            .unwrap_or(Value::Null)
        })
        .collect();
    let operation = jjinfo::current_operation(&repo_root)?;
    let (ctx, cut) = seal_cut(&ledger, ruleset_id.as_deref().unwrap_or(""), head.as_deref(), &operation, &repo_root)?;
    let conflict = records::mk_map(
        "CodeConflict",
        &[
            ("anchor", Value::String(aid.clone())),
            ("path", Value::String(path.to_string())),
            ("sides", Value::Array(sides)),
            ("observed_at", cut),
        ],
    )
    .map_err(CmdError::Msg)?;
    let cid = records::oid("CodeConflict", &conflict);
    let tx: Vec<TxItem> = vec![
        (Some("context".into()), "ContextSnapshot".into(), ctx),
        (Some("code_conflict".into()), "CodeConflict".into(), conflict),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj code-conflict`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({"revision": rid, "code_conflict": cid, "anchor": aid, "path": path}))
}

/// cli.cmd_code_resolution: link a confirmed judgment + result anchor to a
/// CodeConflict (CA-4).
pub fn cmd_code_resolution(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let mut head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let anchor_arg = args.opt("anchor").unwrap_or("current");
    let result_aid = if anchor_arg == "current" {
        let info = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
        head = ledger.current_head()?;
        Some(info.get("anchor").and_then(Value::as_str).unwrap_or("").to_string())
    } else {
        None
    };
    let objs = ledger.visible_objects(head.as_deref())?;
    let (cid, cp) = resolve_typed(&objs, args.opt("conflict").unwrap_or(""), "CodeConflict")?;
    let (jid, jp) = resolve_typed(&objs, args.opt("judgment").unwrap_or(""), "Judgment")?;
    if !confirmed_set_at(&ledger, head.as_deref())?.contains(&jid) {
        return err(format!("judgment {} is not confirmed", &jid[..12.min(jid.len())]));
    }
    let result_aid = match result_aid {
        Some(a) => a,
        None => resolve_anchor(&objs, anchor_arg)?,
    };
    // CA-4/R27: the resolution judgment must target THIS CodeConflict
    // and every chosen side must be one of its recorded sides.
    let jt = jp.get("target").cloned().unwrap_or(Value::Null);
    if jt.get("kind").and_then(Value::as_str) != Some("code_conflict")
        || jt.get("code_conflict").and_then(Value::as_str) != Some(cid.as_str())
    {
        return err(format!(
            "judgment {} does not target code conflict {}",
            &jid[..12.min(jid.len())],
            &cid[..12.min(cid.len())]
        ));
    }
    let valid_labels: HashSet<&str> = cp
        .get("sides")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|s| s.get("label").and_then(Value::as_str))
                .collect()
        })
        .unwrap_or_default();
    let sides: Vec<String> = args
        .opt("sides")
        .unwrap_or("")
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect();
    if sides.is_empty() {
        return err("code-resolution needs at least one --sides label");
    }
    let unknown: Vec<&String> = sides
        .iter()
        .filter(|s| !valid_labels.contains(s.as_str()))
        .collect();
    if !unknown.is_empty() {
        return err(format!(
            "chosen sides {:?} are not sides of code conflict {}",
            unknown,
            &cid[..12.min(cid.len())]
        ));
    }
    // N2-R28/R29: the conflict must actually be RESOLVED at the result
    // anchor's own commit — and that commit must be verifiable through
    // the common anchor/snapshot checks, otherwise no tree query is
    // possible and nothing may be published.
    let Some((rt, ra)) = objs.get(&result_aid) else {
        return err(format!(
            "result anchor {} is not a ChangeAnchor",
            &result_aid[..12.min(result_aid.len())]
        ));
    };
    if rt != "ChangeAnchor" {
        return err(format!(
            "result anchor {} is not a ChangeAnchor",
            &result_aid[..12.min(result_aid.len())]
        ));
    }
    let snap = ra.get("snapshot").and_then(Value::as_str);
    let snap_ok = snap.map_or(false, |s| {
        jjinfo::snapshot_ref_ok(
            &objs,
            s,
            ra.get("change").and_then(Value::as_str).unwrap_or(""),
            ra.get("operation").and_then(Value::as_str).unwrap_or(""),
        )
    });
    if !snap_ok {
        return err(format!(
            "result anchor {} snapshot reference is invalid",
            &result_aid[..12.min(result_aid.len())]
        ));
    }
    let rcommit = snap
        .and_then(|s| objs.get(s))
        .and_then(|(_, sp)| sp.get("commit"))
        .and_then(Value::as_str);
    let cpath = cp.get("path").and_then(Value::as_str);
    let (Some(rc), Some(path)) = (rcommit, cpath) else {
        return err(format!(
            "result anchor {} commit cannot be verified for the conflict path",
            &result_aid[..12.min(result_aid.len())]
        ));
    };
    if let jjinfo::TreeEntry::Conflict(_) =
        jjinfo::tree_entry(rc, path, &repo_root)?
    {
        return err(format!(
            "code conflict {} is still conflicted at result anchor {}",
            &cid[..12.min(cid.len())],
            &result_aid[..12.min(result_aid.len())]
        ));
    }
    let res = records::mk_map(
        "CodeResolution",
        &[
            ("conflict", Value::String(cid.clone())),
            ("judgment", Value::String(jid.clone())),
            ("result_anchor", Value::String(result_aid)),
            ("chosen_sides", Value::Array(sides.iter().cloned().map(Value::String).collect())),
            ("combined", Value::Bool(args.flag("combined"))),
        ],
    )
    .map_err(CmdError::Msg)?;
    let rid_res = records::oid("CodeResolution", &res);
    let tx: Vec<TxItem> = vec![(Some("code_resolution".into()), "CodeResolution".into(), res)];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj code-resolution`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({"revision": rid, "code_resolution": rid_res, "conflict": cid, "judgment": jid}))
}

/// cli.cmd_attempt: record an Attempt + AttemptResults
/// (func.record_attempt, WF-3). Parallel work's starting point
/// (start_cut) and its proposal/change/evidence outcomes as independent
/// appends; --event-id/--source make the request resend-safe.
pub fn cmd_attempt(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let root = jj_root(cwd)?;
    let repo_root = PathBuf::from(&root);
    let actor = args.actor();
    let purpose = args
        .opt("purpose")
        .ok_or_else(|| CmdError::Msg("the following arguments are required: --purpose".into()))?;
    let results_arg = args.all("result");
    if results_arg.is_empty() {
        return err("the following arguments are required: --result");
    }
    let idem_src = args.opt("source").unwrap_or("attempt").to_string();

    // Idempotent resend is checked BEFORE any jj observation (spec ID-5):
    // the digest covers only caller-supplied inputs.
    let mut input_digest: Option<String> = None;
    if let Some(eid) = args.opt("event-id") {
        let reqs = args.all("requirement");
        let digest_input = json!({
            "purpose": purpose,
            "actor": actor,
            "source": idem_src,
            "requirements": if reqs.is_empty() { Value::Null } else { json!(reqs) },
            "results": json!(results_arg),
            "start_cut": args.opt("start-cut"),
        });
        let text = crate::canon::py_json_dumps(&digest_input);
        let digest = crate::canon::artifact_hash(text.as_bytes());
        input_digest = Some(digest.clone());
        if let Some(prior) = ledger.idem_lookup(&idem_src, eid) {
            if prior.get("input_digest").and_then(Value::as_str) == Some(digest.as_str()) {
                let mut out = prior.get("result").cloned().unwrap_or(Value::Null);
                if let Some(o) = out.as_object_mut() {
                    o.insert("replayed".into(), Value::Bool(true));
                }
                return Ok(out);
            }
            return err(format!("event id {eid:?} already used with different input"));
        }
        if let Some((roid, receipt)) = ledger.receipt_lookup(&idem_src, eid)? {
            if receipt.get("input_digest").and_then(Value::as_str) == Some(digest.as_str()) {
                let ids = receipt
                    .get("result_ids")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                let rev = ledger.revision_containing(&roid)?;
                return Ok(json!({
                    "replayed": true,
                    "via": "ledger-receipt",
                    "attempt": ids.first().cloned().unwrap_or(Value::Null),
                    "revision": rev,
                }));
            }
            return err(format!("event id {eid:?} already used with different input"));
        }
    }

    let info = sync_jj(&mut ledger, &repo_root, &actor, "@")?;
    let operation = info.get("operation").and_then(Value::as_str).unwrap_or("").to_string();
    let head = ledger.current_head()?;
    let ruleset_id = ruleset_now(&ledger)?
        .ok_or_else(|| CmdError::Msg("no Ruleset in ledger (run `gj init` first)".into()))?;
    let objs = ledger.visible_objects(head.as_deref())?;

    let mut tx: Vec<TxItem> = Vec::new();
    let cut = if let Some(path) = args.opt("start-cut") {
        let text = std::fs::read_to_string(path)
            .map_err(|e| CmdError::Msg(format!("cannot read {path}: {e}")))?;
        let cut: Value = serde_json::from_str(&text)
            .map_err(|e| CmdError::Msg(format!("invalid --start-cut JSON: {e}")))?;
        for k in ["ledger_revision", "operation", "context", "ruleset"] {
            match cut.get(k).and_then(Value::as_str) {
                Some(v) if !v.is_empty() => {}
                _ => return err(format!("--start-cut missing {k:?}")),
            }
        }
        cut
    } else {
        let (obs_commit, observations) =
            observations_at_operation(&ledger, &repo_root, &operation, head.as_deref())?;
        let ctx_payload = records::mk_map(
            "ContextSnapshot",
            &[
                ("as_of_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
                ("operation", Value::String(operation.clone())),
                ("ruleset", Value::String(ruleset_id.clone())),
                ("observations_commit", Value::String(obs_commit)),
                ("observations", Value::Array(observations)),
                ("inventory", Value::Array(vec![])),
                ("evidence_inputs", Value::Array(vec![])),
            ],
        ).map_err(CmdError::Msg)?;
        let context_id = records::oid("ContextSnapshot", &ctx_payload);
        tx.push((Some("context".into()), "ContextSnapshot".into(), ctx_payload));
        records::mk_map(
            "CutRef",
            &[
                ("ledger_revision", head.clone().map(Value::String).unwrap_or(Value::Null)),
                ("operation", Value::String(operation.clone())),
                ("context", Value::String(context_id)),
                ("ruleset", Value::String(ruleset_id.clone())),
            ],
        ).map_err(CmdError::Msg)?
    };

    let mut req_ids: Vec<Value> = Vec::new();
    for p in args.all("requirement") {
        req_ids.push(Value::String(resolve_typed(&objs, &p, "Requirement")?.0));
    }
    let attempt_payload = records::mk_map(
        "Attempt",
        &[
            ("actor", Value::String(actor.clone())),
            ("start_cut", cut),
            ("purpose", Value::String(purpose.to_string())),
            ("requirements", Value::Array(req_ids)),
        ],
    ).map_err(CmdError::Msg)?;
    let attempt_id = records::oid("Attempt", &attempt_payload);
    tx.push((Some("attempt".into()), "Attempt".into(), attempt_payload));

    let mut result_ids = vec![attempt_id.clone()];
    let mut result_out = Map::new();
    for (i, spec) in results_arg.iter().enumerate() {
        let (kind, reference) = match spec.split_once('=') {
            Some((k, r)) => (k.trim(), r.trim()),
            None => {
                return err(format!(
                    "--result expects KIND=REF with KIND in proposal|change|evidence: {spec:?}"
                ))
            }
        };
        let (field, rt) = match kind {
            "proposal" => ("proposal", "Proposal"),
            "change" => ("anchor", "ChangeAnchor"),
            "evidence" => ("evidence", "EvidenceCapsule"),
            _ => {
                return err(format!(
                    "--result expects KIND=REF with KIND in proposal|change|evidence: {spec:?}"
                ))
            }
        };
        let oid = if field == "anchor" && reference == "current" {
            info.get("anchor").and_then(Value::as_str).unwrap_or("").to_string()
        } else {
            resolve_typed(&objs, reference, rt)?.0
        };
        let rp = records::mk_map(
            "AttemptResult",
            &[
                ("attempt", Value::String(attempt_id.clone())),
                ("recorder", Value::String(actor.clone())),
                ("kind", Value::String(kind.to_string())),
                (field, Value::String(oid)),
            ],
        ).map_err(CmdError::Msg)?;
        let rid = records::oid("AttemptResult", &rp);
        tx.push((Some(format!("result:{i}")), "AttemptResult".into(), rp));
        result_ids.push(rid.clone());
        result_out.insert(format!("{kind}:{reference}"), Value::String(rid));
    }

    let publish = if let Some(eid) = args.opt("event-id") {
        let digest = input_digest.clone().unwrap_or_default();
        // IndependentAppend: the ledger picks the publish parent, so a
        // concurrent independent ingest must not stale-out on a parent
        // the caller read before evaluating (parity with cli.py).
        match ledger.publish_idempotent(
            &tx,
            None,
            &idem_src,
            eid,
            &digest,
            &result_ids,
            None,
        )? {
            PublishOutcome::Published { rid, .. } => Some(rid),
            PublishOutcome::Replayed { receipt } => {
                let ids = receipt
                    .get("result_ids")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                let roid = records::oid("IngestReceipt", &receipt);
                let rev = ledger.revision_containing(&roid)?;
                return Ok(json!({
                    "replayed": true,
                    "via": "ledger-receipt",
                    "attempt": ids.first().cloned().unwrap_or(Value::Null),
                    "revision": rev,
                }));
            }
        }
    } else {
        Some(ledger.publish(&tx, None)?.0)
    };
    let rid = publish.unwrap();
    let result = json!({
        "revision": rid,
        "attempt": attempt_id,
        "results": Value::Object(result_out),
    });
    if let (Some(eid), Some(digest)) = (args.opt("event-id"), input_digest) {
        ledger.idem_store(&idem_src, eid, &digest, &result)?;
    }
    Ok(result)
}

/// cli.cmd_ruleset: ReviseRuleset — publish a new Ruleset carrying an
/// updated trusted_attestors set (spec EV-1). Requires the confirm
/// token and a live ReviseRuleset Authority.
pub fn cmd_ruleset(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let head = ledger.current_head()?;
    require_token(&ledger, args)?;
    let upserts = args.all("attestor");
    let removals = args.all("remove-attestor");
    let attestor_keys_in = args.all("attestor-key");
    let verifiers_in = args.all("verifier");
    let verifier_keys_in = args.all("verifier-key");
    let verifier_removals = args.all("remove-verifier");
    if upserts.is_empty()
        && removals.is_empty()
        && attestor_keys_in.is_empty()
        && verifiers_in.is_empty()
        && verifier_keys_in.is_empty()
        && verifier_removals.is_empty()
    {
        return err(
            "ruleset revision requires --attestor, --remove-attestor, \
             --verifier, --remove-verifier or a key option",
        );
    }
    let objs = ledger.visible_objects(head.as_deref())?;
    let prev_id = objs
        .iter_ordered()
        .find(|(_, (rt, _))| rt == "Ruleset")
        .map(|(o, _)| o.clone())
        .or_else(|| latest_of(&ledger, "Ruleset"))
        .ok_or_else(|| CmdError::Msg("no Ruleset in ledger (run `gj init` first)".into()))?;
    let prev = objs.get(&prev_id).map(|(_, p)| p.clone()).unwrap_or(Value::Null);
    let mut attestors: std::collections::BTreeMap<String, String> =
        std::collections::BTreeMap::new();
    let mut attestor_keys: std::collections::BTreeMap<String, String> =
        std::collections::BTreeMap::new();
    for a in prev
        .get("trusted_attestors")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if let Some(p) = a.get("principal").and_then(Value::as_str) {
            if let Some(g) = a.get("allowed_guarantees").and_then(Value::as_str) {
                attestors.insert(p.to_string(), g.to_string());
            }
            if let Some(k) = a.get("public_key").and_then(Value::as_str) {
                attestor_keys.insert(p.to_string(), k.to_string());
            }
        }
    }
    let mut verifiers: std::collections::BTreeSet<String> =
        std::collections::BTreeSet::new();
    let mut verifier_keys: std::collections::BTreeMap<String, String> =
        std::collections::BTreeMap::new();
    for v in prev
        .get("trusted_verifiers")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        if let Some(p) = v.get("principal").and_then(Value::as_str) {
            verifiers.insert(p.to_string());
            if let Some(k) = v.get("public_key").and_then(Value::as_str) {
                verifier_keys.insert(p.to_string(), k.to_string());
            }
        }
    }
    for spec in &upserts {
        let (name, g) = spec
            .split_once('=')
            .ok_or_else(|| CmdError::Msg(format!("--attestor expects NAME=Provenance|VerificationResult|Both: {spec:?}")))?;
        let (name, g) = (name.trim(), g.trim());
        if name.is_empty()
            || !["Provenance", "VerificationResult", "Both"].contains(&g)
        {
            return err("--attestor expects NAME=Provenance|VerificationResult|Both");
        }
        attestors.insert(name.to_string(), g.to_string());
    }
    for name in &removals {
        attestors.remove(name.trim());
        attestor_keys.remove(name.trim());
    }
    for spec in &attestor_keys_in {
        let (name, key) = spec.split_once('=').ok_or_else(|| {
            CmdError::Msg(format!("--attestor-key expects NAME=KEY: {spec:?}"))
        })?;
        if name.trim().is_empty() || key.trim().is_empty() {
            return err("--attestor-key expects NAME=KEY (key line, @path or key file)");
        }
        attestor_keys.insert(
            name.trim().to_string(),
            crate::signing::key_spec_to_pubkey(key)?,
        );
    }
    for name in &verifiers_in {
        verifiers.insert(name.trim().to_string());
    }
    for name in &verifier_removals {
        verifiers.remove(name.trim());
        verifier_keys.remove(name.trim());
    }
    for spec in &verifier_keys_in {
        let (name, key) = spec.split_once('=').ok_or_else(|| {
            CmdError::Msg(format!("--verifier-key expects NAME=KEY: {spec:?}"))
        })?;
        if name.trim().is_empty() || key.trim().is_empty() {
            return err("--verifier-key expects NAME=KEY (key line, @path or key file)");
        }
        verifier_keys.insert(
            name.trim().to_string(),
            crate::signing::key_spec_to_pubkey(key)?,
        );
    }
    // a key without a principal entry would be silently dropped — refuse
    let mut orphans: Vec<&String> = attestor_keys
        .keys()
        .filter(|k| !attestors.contains_key(*k))
        .chain(verifier_keys.keys().filter(|k| !verifiers.contains(*k)))
        .collect();
    if !orphans.is_empty() {
        orphans.sort();
        orphans.dedup();
        return err(&format!(
            "key registered for principal with no attestor/verifier entry: \
             {orphans:?} — add --attestor/--verifier first"
        ));
    }
    let new_rules: Vec<Value> = attestors
        .iter()
        .map(|(p, g)| {
            let mut m = serde_json::Map::new();
            m.insert("principal".into(), json!(p));
            m.insert("allowed_guarantees".into(), json!(g));
            if let Some(k) = attestor_keys.get(p) {
                m.insert("public_key".into(), json!(k));
            }
            Value::Object(m)
        })
        .collect();
    let new_verifiers: Vec<Value> = verifiers
        .iter()
        .map(|p| {
            let mut m = serde_json::Map::new();
            m.insert("principal".into(), json!(p));
            if let Some(k) = verifier_keys.get(p) {
                m.insert("public_key".into(), json!(k));
            }
            Value::Object(m)
        })
        .collect();
    let auth_id = authority_for(&ledger, &actor, "ReviseRuleset", head.as_deref())?
        .ok_or_else(|| {
            CmdError::Msg(format!(
                "principal {actor:?} holds no ReviseRuleset authority"
            ))
        })?;
    let payload = records::mk_map(
        "Ruleset",
        &[
            (
                "vocabulary_version",
                prev.get("vocabulary_version")
                    .cloned()
                    .unwrap_or_else(|| Value::String(VOCABULARY_VERSION.into())),
            ),
            (
                "derivation_version",
                prev.get("derivation_version")
                    .cloned()
                    .unwrap_or_else(|| Value::String("derive_decision/1".into())),
            ),
            (
                "providers",
                prev.get("providers").cloned().unwrap_or_else(|| json!([])),
            ),
            ("trusted_attestors", Value::Array(new_rules.clone())),
            ("trusted_verifiers", Value::Array(new_verifiers.clone())),
            (
                "reuse_rules",
                prev.get("reuse_rules").cloned().unwrap_or_else(|| json!([])),
            ),
            (
                "revision_authority",
                records::mk_map(
                    "AuthorityRef",
                    &[
                        ("principal", Value::String(actor.clone())),
                        ("grant", Value::String(auth_id)),
                        ("operation", Value::String("ReviseRuleset".into())),
                    ],
                )
                .map_err(CmdError::Msg)?,
            ),
        ],
    )
    .map_err(CmdError::Msg)?;
    let new_id = records::oid("Ruleset", &payload);
    let mut ledger = ledger;
    let rid = match ledger.publish(
        &[(Some("ruleset".into()), "Ruleset".into(), payload)],
        head.as_deref(),
    ) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj ruleset`");
        }
        Err(e) => return Err(e.into()),
    };
    ledger.save_cfg(&[("Ruleset", &new_id)])?;
    Ok(json!({
        "revision": rid,
        "ruleset": new_id,
        "trusted_attestors": new_rules,
        "trusted_verifiers": new_verifiers,
    }))
}

/// cli.cmd_attest: issue an Attestation for an evidence capsule and link
/// it through an AttestationAdded EvidenceEvent atomically (spec
/// EV-1/D-2). Trust is evaluated at query time against the cut's
/// Ruleset — issuance itself carries no confirmation authority.
pub fn cmd_attest(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (eid, ep) = find_evidence(
        &objs,
        args.positional.first().map(String::as_str).unwrap_or(""),
    )?;
    let artifact = args
        .opt("artifact")
        .map(str::to_string)
        .or_else(|| {
            ep.get("artifact")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .ok_or_else(|| CmdError::Msg("evidence capsule has no artifact hash".into()))?;
    let guarantee = args
        .opt("guarantee")
        .ok_or_else(|| CmdError::Msg("--guarantee is required".into()))?;
    if !["Provenance", "VerificationResult"].contains(&guarantee) {
        return err("--guarantee must be Provenance|VerificationResult");
    }
    let content = args
        .opt("content")
        .ok_or_else(|| CmdError::Msg("--content is required".into()))?;
    let attestor = args
        .opt("attestor")
        .ok_or_else(|| CmdError::Msg("--attestor is required".into()))?;
    let mut att = records::mk_map(
        "Attestation",
        &[
            ("attestor", Value::String(attestor.to_string())),
            ("artifact", Value::String(artifact)),
            ("guarantee", Value::String(guarantee.to_string())),
            ("content", records::claim("Attestation", content, None)),
            ("captured_at", Value::Number(records::now_ms().into())),
        ],
    )
    .map_err(CmdError::Msg)?;
    if let Some(vref) = args.opt("verification") {
        // VO-2: bind the attestation to the actual VerificationRecord so
        // the Attested path can prove it vouches for THIS result. The
        // record must target the same realized commit as this capsule —
        // a result for a different code version cannot be re-bound.
        let (vid, vrp) = resolve_typed(&objs, vref, "VerificationRecord")?;
        let ecommit = crate::why::evidence_target_commit_pub(&objs, &ep);
        let commit_ok = ecommit
            .as_ref()
            .map(|c| vrp.get("commit").and_then(Value::as_str) == Some(c.as_str()))
            .unwrap_or(false);
        if !commit_ok {
            return err(
                "verification record targets a different commit than the evidence",
            );
        }
        let spec = ep.get("replay_spec").cloned().unwrap_or(Value::Null);
        for f in ["criterion", "runner", "environment"] {
            if let Some(want) = spec.get(f).and_then(Value::as_str) {
                if vrp.get(f).and_then(Value::as_str) != Some(want) {
                    return err(&format!(
                        "verification record {f} does not match the capsule's replay_spec"
                    ));
                }
            }
        }
        if let Value::Object(ref mut m) = att {
            m.insert("verification".into(), Value::String(vid));
        }
    } else if guarantee == "VerificationResult" {
        return err(
            "--guarantee VerificationResult requires --verification (the attestation must name the VerificationRecord it vouches for)",
        );
    }
    if let Some(key_file) = args.opt("key-file") {
        // EV-1: sign the statement binding attestor+artifact+guarantee+
        // content with the attestor's private key (never stored).
        let sig = crate::signing::sign(
            key_file,
            crate::signing::NS_ATTESTATION,
            &crate::signing::attestation_statement(&att),
        )?;
        if let Value::Object(ref mut m) = att {
            m.insert("signature".into(), Value::String(sig));
        }
    }
    let aid = records::oid("Attestation", &att);
    let event = records::mk_map(
        "EvidenceEvent",
        &[
            ("evidence", Value::String(eid.clone())),
            ("kind", Value::String("AttestationAdded".into())),
            ("recorder", Value::String(actor)),
            ("observed_at", Value::Number(records::now_ms().into())),
            ("attestation", Value::String(aid.clone())),
        ],
    )
    .map_err(CmdError::Msg)?;
    let tx: Vec<TxItem> = vec![
        (Some("attestation".into()), "Attestation".into(), att),
        (Some("event".into()), "EvidenceEvent".into(), event),
    ];
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj attest`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "attestation": aid,
        "event_evidence": eid,
    }))
}

/// cli.cmd_attest_verify: publish an AttestationVerification binding an
/// AttestationId to a Ruleset and a result (spec D-2). --evidence links
/// the verification to capsules via VerificationRecorded events with
/// the same artifact-binding check as `gj evidence-event`.
pub fn cmd_attest_verify(cwd: &Path, args: &Args) -> Result<Value, CmdError> {
    let mut ledger = ledger::find(cwd)?;
    let actor = args.actor();
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let (aid, att) = resolve_typed(
        &objs,
        args.opt("attestation").unwrap_or(""),
        "Attestation",
    )?;
    let ruleset_id = match args.opt("ruleset") {
        Some(prefix) => resolve_typed(&objs, prefix, "Ruleset")?.0,
        None => ruleset_now(&ledger)?
            .ok_or_else(|| CmdError::Msg("no Ruleset in ledger (run `gj init` first)".into()))?,
    };
    if !matches!(objs.get(&ruleset_id), Some((rt, _)) if rt == "Ruleset") {
        return err("no Ruleset in ledger (run `gj init` first)");
    }
    let result = args
        .opt("result")
        .ok_or_else(|| CmdError::Msg("--result is required".into()))?;
    let mut vp = records::mk_map(
        "AttestationVerification",
        &[
            ("attestation", Value::String(aid.clone())),
            ("ruleset", Value::String(ruleset_id)),
            ("result", Value::String(result.to_string())),
            ("observed_at", Value::Number(records::now_ms().into())),
        ],
    )
    .map_err(CmdError::Msg)?;
    if let Some(verifier) = args.opt("verifier") {
        // EV-1: the verifier is an authenticated principal — its
        // signature binds attestation+ruleset+result+verifier.
        if let Value::Object(ref mut m) = vp {
            m.insert("verifier".into(), Value::String(verifier.to_string()));
        }
    }
    if let Some(key_file) = args.opt("key-file") {
        if args.opt("verifier").is_none() {
            return err("--key-file requires --verifier");
        }
        let sig = crate::signing::sign(
            key_file,
            crate::signing::NS_VERIFICATION,
            &crate::signing::verification_statement(&vp),
        )?;
        if let Value::Object(ref mut m) = vp {
            m.insert("signature".into(), Value::String(sig));
        }
    }
    let vid = records::oid("AttestationVerification", &vp);
    let mut tx: Vec<TxItem> =
        vec![(Some("verification".into()), "AttestationVerification".into(), vp)];
    let mut linked = Vec::new();
    for prefix in args.all("evidence") {
        let (eid, ep) = find_evidence(&objs, &prefix)?;
        if crate::why::s_opt(&att, "artifact") != crate::why::s_opt(&ep, "artifact") {
            return err(
                "attestation artifact does not match the evidence's artifact",
            );
        }
        let ev = records::mk_map(
            "EvidenceEvent",
            &[
                ("evidence", Value::String(eid.clone())),
                ("kind", Value::String("VerificationRecorded".into())),
                ("recorder", Value::String(actor.clone())),
                ("observed_at", Value::Number(records::now_ms().into())),
                ("verification", Value::String(vid.clone())),
            ],
        )
        .map_err(CmdError::Msg)?;
        tx.push((
            Some(format!("event:{}", &eid[..12.min(eid.len())])),
            "EvidenceEvent".into(),
            ev,
        ));
        linked.push(eid);
    }
    let rid = match ledger.publish(&tx, head.as_deref()) {
        Ok((r, _)) => r,
        Err(LedgerError(m)) if m.starts_with("StaleParent") => {
            return err("ledger head moved; re-run `gj attest-verify`");
        }
        Err(e) => return Err(e.into()),
    };
    Ok(json!({
        "revision": rid,
        "attestation_verification": vid,
        "attestation": aid,
        "linked_evidence": linked,
    }))
}

/// cli.cmd_gc: GC-1/GC-2 retention preview. All ledger records are
/// retained; reports which raw artifacts visible objects still
/// reference. Never deletes anything.
pub fn cmd_gc(cwd: &Path, _args: &Args) -> Result<Value, CmdError> {
    let ledger = ledger::find(cwd)?;
    let head = ledger.current_head()?;
    let objs = ledger.visible_objects(head.as_deref())?;
    let mut files: std::collections::HashSet<String> = std::collections::HashSet::new();
    if let Ok(rd) = std::fs::read_dir(ledger.root.join("artifacts")) {
        for e in rd.flatten() {
            if let Some(n) = e.file_name().to_str() {
                files.insert(n.to_string());
            }
        }
    }
    fn collect(node: &Value, files: &std::collections::HashSet<String>, out: &mut std::collections::HashSet<String>) {
        match node {
            Value::String(v) => {
                if files.contains(v) {
                    out.insert(v.clone());
                }
            }
            Value::Object(m) => {
                for v in m.values() {
                    collect(v, files, out);
                }
            }
            Value::Array(items) => {
                for v in items {
                    collect(v, files, out);
                }
            }
            _ => {}
        }
    }
    let mut referenced_by: std::collections::HashMap<String, Vec<String>> =
        std::collections::HashMap::new();
    for (oid, (_, p)) in objs.iter_ordered() {
        let mut refs = std::collections::HashSet::new();
        collect(p, &files, &mut refs);
        for h in refs {
            referenced_by.entry(h).or_default().push(oid.clone());
        }
    }
    let mut artifacts: Vec<Value> = files
        .iter()
        .map(|h| {
            let mut rb = referenced_by.get(h).cloned().unwrap_or_default();
            rb.sort();
            json!({
                "artifact": h,
                "state": if referenced_by.contains_key(h) { "Referenced" } else { "Unreferenced" },
                "referenced_by": rb,
            })
        })
        .collect();
    artifacts.sort_by(|a, b| {
        a.get("artifact")
            .and_then(Value::as_str)
            .unwrap_or("")
            .cmp(b.get("artifact").and_then(Value::as_str).unwrap_or(""))
    });
    Ok(json!({
        "dry_run": true,
        "revision": head,
        "records": objs.map.len(),
        "artifacts": artifacts,
        "deletions": 0,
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
