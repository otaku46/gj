//! jj/git integration — parity with gj/jjinfo.py. All queries shell out
//! to the same `jj`/`git` binaries so behavior (and error text shape)
//! matches the Python implementation.

use crate::ledger::VisibleObjects;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::path::Path;
use std::process::Command;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JjErrorKind {
    Other,
    /// The rev genuinely does not resolve (missing/abandoned).
    RevNotFound,
    /// The rev resolved to more than one revision.
    RevAmbiguous,
}

#[derive(Debug)]
pub struct JjError {
    pub msg: String,
    pub kind: JjErrorKind,
    /// stderr of the failing invocation, kept SEPARATE from `msg`:
    /// rev classification must only inspect jj's own diagnostics, never
    /// caller-supplied revset text echoed in the command line.
    pub stderr: String,
}

impl JjError {
    fn new(msg: String) -> Self {
        JjError { msg, kind: JjErrorKind::Other, stderr: String::new() }
    }
    fn with_stderr(msg: String, stderr: String) -> Self {
        JjError { msg, kind: JjErrorKind::Other, stderr }
    }
    pub fn is_rev_not_found(&self) -> bool {
        self.kind == JjErrorKind::RevNotFound
    }
}

impl std::fmt::Display for JjError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.msg)
    }
}
impl std::error::Error for JjError {}

fn run(args: &[&str], cwd: Option<&Path>) -> Result<String, JjError> {
    let mut cmd = Command::new(args[0]);
    cmd.args(&args[1..]);
    if let Some(c) = cwd {
        cmd.current_dir(c);
    }
    let out = cmd
        .output()
        .map_err(|e| JjError::new(format!("{}: {e}", args.join(" "))))?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        return Err(JjError::with_stderr(
            format!("{} failed: {}", args.join(" "), stderr.trim()),
            stderr.to_string(),
        ));
    }
    Ok(String::from_utf8_lossy(&out.stdout).to_string())
}

// jj stderr phrasing for unresolvable/ambiguous revs (parity with
// jjinfo._classify_rev_error). A revset that merely CONTAINS a marker
// phrase inside a parse error is not a resolution outcome — parse
// failures classify as Other.
fn classify_rev(err: JjError) -> JjError {
    let low = err.stderr.to_lowercase();
    if low.contains("failed to parse") {
        return err;
    }
    // narrowed to diagnostics that NAME a revision context — an
    // unrelated jj failure whose stderr happens to contain a marker
    // phrase must not enter the not-found fallback (R9)
    let names_rev = low.contains("revision")
        || low.contains("revset")
        || low.contains("change id")
        || low.contains("commit id");
    if !names_rev {
        return err;
    }
    let kind = if low.contains("doesn't exist")
        || low.contains("didn't resolve to any revisions")
    {
        JjErrorKind::RevNotFound
    } else if low.contains("resolved to more than one")
        || low.contains("is ambiguous")
    {
        JjErrorKind::RevAmbiguous
    } else {
        JjErrorKind::Other
    };
    JjError { kind, ..err }
}

/// Exactly one (change_id, commit_id) line — a revset matching several
/// commits is ambiguous, never silently first-match (parity with
/// jjinfo._one_rev).
fn one_rev(out: &str, rev: &str) -> Result<(String, String), JjError> {
    let lines: Vec<&str> = out.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() != 1 {
        if lines.is_empty() {
            return Err(JjError {
                msg: format!("cannot resolve rev {rev:?}: {out:?}"),
                kind: JjErrorKind::RevNotFound,
                stderr: String::new(),
            });
        }
        return Err(JjError {
            msg: format!("rev {rev:?} resolved to {} revisions", lines.len()),
            kind: JjErrorKind::RevAmbiguous,
            stderr: String::new(),
        });
    }
    let parts: Vec<&str> = lines[0].split_whitespace().collect();
    let valid = parts.len() == 2
        && parts.iter().all(|p| {
            p.len() >= 32
                && p.len() <= 64
                && p.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
        });
    if !valid {
        // a single malformed row is an observation error, not a
        // resolution outcome (parity with jjinfo._one_rev)
        return Err(JjError::new(format!(
            "malformed rev resolution for {rev:?}: {out:?}"
        )));
    }
    Ok((parts[0].to_string(), parts[1].to_string()))
}

/// jj root of the repo containing `cwd` (jj root must run inside it).
pub fn jj_root(cwd: &Path) -> Result<String, JjError> {
    let out = run(&["jj", "root"], Some(cwd))?;
    Ok(out.trim().to_string())
}

/// (change_id, commit_id) for a jj rev.
pub fn rev_template(rev: &str, cwd: &Path) -> Result<(String, String), JjError> {
    let out = run(
        &[
            "jj", "log", "--ignore-working-copy", "-r", rev, "--no-graph", "-T",
            "change_id ++ \" \" ++ commit_id ++ \"\\n\"",
        ],
        Some(cwd),
    )
    .map_err(classify_rev)?;
    one_rev(&out, rev)
}

/// (change_id, commit_id) for `rev` resolved AT `operation` — pins the
/// commit coordinate to the same op observation as the operation id
/// (PL-5; parity with jjinfo.rev_template_at_op).
pub fn rev_template_at_op(
    rev: &str,
    operation: &str,
    cwd: &Path,
) -> Result<(String, String), JjError> {
    let out = run(
        &[
            "jj", "--at-op", operation, "log", "-r", rev, "--no-graph", "-T",
            "change_id ++ \" \" ++ commit_id ++ \"\\n\"",
        ],
        Some(cwd),
    )
    .map_err(classify_rev)?;
    one_rev(&out, rev)
}

/// Parent commit ids of a commit.
pub fn parent_commits(commit_id: &str, cwd: &Path) -> Result<Vec<String>, JjError> {
    let out = run(
        &[
            "jj", "log", "--ignore-working-copy", "-r", commit_id, "--no-graph", "-T",
            "parents.map(|c| c.commit_id()).join(\",\") ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let line = out.trim().lines().next().unwrap_or("");
    Ok(line.split(',').filter(|p| !p.is_empty()).map(str::to_string).collect())
}

/// (tree_id, scheme) of the commit's tree — parity with
/// jjinfo.tree_hash_scoped. scheme is "git" for a git tree id read with
/// replace refs disabled (GIT_NO_REPLACE_OBJECTS, R9/CA-2), or
/// "fallback" for the sorted (path, blob) SHA-256 digest. Identities
/// are only comparable within the same scheme (R11).
pub fn tree_hash_scoped(commit_id: &str, cwd: &Path) -> Result<(String, &'static str), JjError> {
    let git = Command::new("git")
        .args(["rev-parse", &format!("{commit_id}^{{tree}}")])
        .current_dir(cwd)
        .env("GIT_NO_REPLACE_OBJECTS", "1")
        .output()
        .map_err(|e| JjError::new(format!("git rev-parse: {e}")))?;
    if git.status.success() {
        return Ok((
            String::from_utf8_lossy(&git.stdout).trim().to_string(),
            "git",
        ));
    }
    // Fallback: hash sorted (path, blob-hash) listing via jj file list.
    // NUL-separated: paths may contain newlines, NUL cannot appear in
    // a filename, so the listing is unambiguous (N2-R28).
    let files = run(
        &[
            "jj", "file", "list", "--ignore-working-copy", "-r", commit_id, "-T",
            "path ++ \"\\x00\"",
        ],
        Some(cwd),
    )?;
    let mut h = Sha256::new();
    let mut paths: Vec<&str> = files.split('\x00').filter(|p| !p.is_empty()).collect();
    paths.sort();
    for path in paths {
        let content = run(
            &[
                "jj",
                "file",
                "show",
                "--ignore-working-copy",
                "-r",
                commit_id,
                &fileset_literal(path),
            ],
            Some(cwd),
        )?;
        h.update(path.as_bytes());
        h.update([0u8]);
        h.update(content.as_bytes());
        h.update([0u8]);
    }
    Ok((hex(&h.finalize()), "fallback"))
}

/// Content hash of the commit's tree — parity with jjinfo.tree_hash.
pub fn tree_hash(commit_id: &str, cwd: &Path) -> Result<String, JjError> {
    tree_hash_scoped(commit_id, cwd).map(|(t, _)| t)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Ledger-only snapshot reference check (R10) — parity with cli.py
/// `_snapshot_ref_ok`. The object must be a RealizationSnapshot at the
/// expected (change, operation) carrying commit and tree coordinates.
/// No external jj/git access — a fixed cut must stay derivable after
/// those objects disappear (PL-4).
pub fn snapshot_ref_ok(
    objs: &VisibleObjects,
    snapshot_oid: &str,
    change: &str,
    operation: &str,
) -> bool {
    let Some((rt, sp)) = objs.get(snapshot_oid) else {
        return false;
    };
    rt == "RealizationSnapshot"
        && sp.get("change").and_then(Value::as_str) == Some(change)
        && sp.get("operation").and_then(Value::as_str) == Some(operation)
        && sp.get("commit").and_then(Value::as_str).is_some()
        && sp.get("tree").and_then(Value::as_str).is_some()
}

/// Corroborated | Diverged | Unavailable — parity with cli.py
/// `_tree_state`. The snapshot commit's CURRENT tree identity vs the
/// recorded tree; identities compare only within the same scheme and an
/// unreadable tree or unknown/foreign scheme is Unavailable, never a
/// confirmed mismatch (R11).
pub fn tree_state(snapshot: &Value, cwd: &Path) -> &'static str {
    let commit = snapshot.get("commit").and_then(Value::as_str);
    let stored = snapshot.get("tree").and_then(Value::as_str);
    let (Some(commit), Some(stored)) = (commit, stored) else {
        return "Unavailable";
    };
    let Ok((current, scheme)) = tree_hash_scoped(commit, cwd) else {
        return "Unavailable";
    };
    // an EXPLICIT foreign scheme can never corroborate — even when the
    // strings happen to match (R11). Legacy snapshots without
    // tree_scheme fall back to value equality: equal values corroborate,
    // differing values stay Unavailable rather than a false Diverged.
    let stored_scheme = snapshot.get("tree_scheme");
    if stored_scheme.is_some()
        && stored_scheme.and_then(Value::as_str) != Some(scheme)
    {
        return "Unavailable";
    }
    if current == stored {
        return "Corroborated";
    }
    if stored_scheme.is_some() {
        return "Diverged";
    }
    "Unavailable"
}

/// CA-2 shared anchor/snapshot validator — parity with cli.py
/// `_snapshot_coords_ok`, reused by live anchor selection and
/// rewrite-endpoint/provenance checks, where external corroboration is
/// part of observation. The referenced object must pass the ledger-only
/// reference check AND its recorded tree must equal the commit's real
/// tree identity (replace refs disabled). Callers that know the
/// expected commit compare it separately.
pub fn snapshot_coords_ok(
    objs: &VisibleObjects,
    snapshot_oid: &str,
    change: &str,
    operation: &str,
    cwd: &Path,
) -> bool {
    if !snapshot_ref_ok(objs, snapshot_oid, change, operation) {
        return false;
    }
    let sp = &objs.get(snapshot_oid).unwrap().1;
    tree_state(sp, cwd) == "Corroborated"
}

/// (operation id, description) of the latest jj operation — read in a
/// single op-log query so both coordinates come from the same
/// observation point (CA-3: provenance must cite its source).
pub fn current_op_info(cwd: &Path) -> Result<(String, String), JjError> {
    let out = run(
        &[
            "jj", "--ignore-working-copy", "op", "log", "--limit", "1",
            "--no-graph", "-T",
            "id ++ \" \" ++ description ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let line = out.trim_end().lines().next().unwrap_or("");
    let (op, desc) = line.split_once(' ').unwrap_or((line, ""));
    if op.is_empty() {
        return Err(JjError::new("no jj operation found".into()));
    }
    Ok((op.to_string(), desc.to_string()))
}

/// Latest jj operation id.
pub fn current_operation(cwd: &Path) -> Result<String, JjError> {
    Ok(current_op_info(cwd)?.0)
}

/// [(operation id, parent operation ids, description)] newest-first
/// from `jj op log`. Parent ids let callers validate that walked ops
/// are genuine ancestors of the current operation before publishing
/// rewrite mappings (CA-3; parity with jjinfo.op_log).
pub fn op_log(
    cwd: &Path,
    limit: usize,
) -> Result<Vec<(String, Vec<String>, String)>, JjError> {
    let out = run(
        &[
            "jj", "--ignore-working-copy", "op", "log", "--limit",
            &limit.to_string(), "--no-graph", "-T",
            "id ++ \"|\" ++ parents.map(|p| p.id()).join(\",\") ++ \"|\" ++ description.first_line() ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let mut ops = Vec::new();
    for line in out.lines() {
        let mut parts = line.splitn(3, '|');
        let (Some(op), Some(parents), Some(desc)) =
            (parts.next(), parts.next(), parts.next())
        else {
            continue;
        };
        if op.is_empty() {
            continue;
        }
        ops.push((
            op.to_string(),
            parents.split(',').filter(|p| !p.is_empty()).map(str::to_string).collect(),
            desc.to_string(),
        ));
    }
    Ok(ops)
}

/// True when `ancestor` is a PROPER ancestor of `descendant` in the jj
/// op graph — a parent-edge walk from `descendant`. False when the ops
/// are equal/unrelated or the walk cannot reach `ancestor` inside the
/// fetched op-log window (N2-R4 issuance check; parity with
/// jjinfo.op_ancestor).
pub fn op_ancestor(
    ancestor: &str,
    descendant: &str,
    cwd: &Path,
    limit: usize,
) -> Result<bool, JjError> {
    if ancestor == descendant {
        return Ok(false);
    }
    let ops = op_log(cwd, limit)?;
    let parents: std::collections::HashMap<&str, &Vec<String>> =
        ops.iter().map(|(o, ps, _)| (o.as_str(), ps)).collect();
    if !parents.contains_key(ancestor) || !parents.contains_key(descendant) {
        return Ok(false);
    }
    let mut seen = std::collections::HashSet::new();
    let mut stack: Vec<&str> = parents
        .get(descendant)
        .map(|ps| ps.iter().map(String::as_str).collect())
        .unwrap_or_default();
    while let Some(cur) = stack.pop() {
        if cur == ancestor {
            return Ok(true);
        }
        if !seen.insert(cur) {
            continue;
        }
        if let Some(ps) = parents.get(cur) {
            stack.extend(ps.iter().map(String::as_str));
        }
    }
    Ok(false)
}

/// Raw bytes of `path` in `commit_id`, or None when the path is absent
/// from that commit (parity with jjinfo.file_at_commit).
pub fn file_at_commit(
    commit_id: &str,
    path: &str,
    cwd: &Path,
) -> Result<Option<Vec<u8>>, JjError> {
    let mut cmd = Command::new("jj");
    cmd.args(["file", "show", "--ignore-working-copy", "-r", commit_id, "--", path])
        .current_dir(cwd);
    let out = cmd
        .output()
        .map_err(|e| JjError::new(format!("jj file show {path:?}: {e}")))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr).to_lowercase();
        if err.contains("no such path") || err.contains("not found") {
            return Ok(None);
        }
        return Err(JjError::new(format!(
            "jj file show {path:?} failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        )));
    }
    Ok(Some(out.stdout))
}

/// ("unique", commit) | ("absent"|"ambiguous"|"error", None) — the
/// resolution state of `change_id` at `operation`, distinguishing a
/// genuinely absent change from divergence or a read failure
/// (N2-R29). Parity with jjinfo.change_state_at_op.
pub fn change_state_at_op(
    change_id: &str,
    operation: &str,
    cwd: &Path,
) -> (&'static str, Option<String>) {
    let out = run(
        &[
            "jj", "--at-op", operation, "log", "-r", change_id, "--no-graph", "-T",
            "commit_id ++ \"\\n\"",
        ],
        Some(cwd),
    );
    let out = match out {
        Ok(o) => o,
        Err(e) => {
            // a revset that does not resolve at this op is genuine
            // absence; divergence or a read failure is NOT absence
            // (parity with jjinfo.change_state_at_op, N2-R29)
            return match classify_rev(e).kind {
                JjErrorKind::RevNotFound => ("absent", None),
                JjErrorKind::RevAmbiguous => ("ambiguous", None),
                _ => ("error", None),
            };
        }
    };
    let lines: Vec<&str> =
        out.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    match lines.len() {
        1 => ("unique", Some(lines[0].to_string())),
        0 => ("absent", None),
        _ => ("ambiguous", None),
    }
}

/// Commit id of `change_id` as seen at `operation`, or None when the
/// change cannot be resolved UNIQUELY at that op — absent,
/// unresolvable, or divergent (multiple visible commits) all mean the
/// version cannot be established (parity with jjinfo.commit_at_op).
pub fn commit_at_op(change_id: &str, operation: &str, cwd: &Path) -> Option<String> {
    let out = run(
        &[
            "jj", "--at-op", operation, "log", "-r", change_id, "--no-graph", "-T",
            "commit_id ++ \"\\n\"",
        ],
        Some(cwd),
    )
    .ok()?;
    let lines: Vec<&str> =
        out.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
    if lines.len() == 1 {
        Some(lines[0].to_string())
    } else {
        None
    }
}

/// Paths whose tree entry is a merge conflict at `commit_id`, via the
/// stable `jj file list` template (`conflict` flag). Parity with
/// jjinfo.conflicted_paths.
pub fn conflicted_paths(commit_id: &str, cwd: &Path) -> Result<Vec<String>, JjError> {
    let out = run(
        &[
            "jj", "file", "list", "--ignore-working-copy", "-r", commit_id, "-T",
            "if(conflict, path ++ \"\\x00\", \"\")",
        ],
        Some(cwd),
    )?;
    let mut v: Vec<String> = out
        .split('\x00')
        .filter(|p| !p.is_empty())
        .map(str::to_string)
        .collect();
    v.sort();
    Ok(v)
}

/// (split_op, before_op, parent_change, split_commit) when
/// `change_id` was born by a jj `split` on `operation` or one of its
/// op-ancestors; else None. Parity with jjinfo.split_birth (N2-R28/
/// R29): the change must resolve UNIQUELY at the split op and be
/// explicitly ABSENT at its parents — divergence or a read failure
/// leaves the origin unknown. `split_commit` is the child's commit AT
/// the split op, the birth coordinate of the origin destination.
pub fn split_birth(
    change_id: &str,
    operation: &str,
    cwd: &Path,
) -> Option<(String, String, String, String)> {
    let ops = op_log(cwd, 1000).ok()?;
    let opmap: std::collections::HashMap<&str, (&Vec<String>, &str)> = ops
        .iter()
        .map(|(o, ps, d)| (o.as_str(), (ps, d.as_str())))
        .collect();
    if !opmap.contains_key(operation) {
        return None;
    }
    let order: std::collections::HashMap<&str, usize> = ops
        .iter()
        .enumerate()
        .map(|(i, (o, _, _))| (o.as_str(), i))
        .collect();
    let mut seen = std::collections::HashSet::new();
    seen.insert(operation.to_string());
    let mut stack = vec![operation.to_string()];
    let mut cands: Vec<String> = Vec::new();
    while let Some(cur) = stack.pop() {
        let Some((ps, desc)) = opmap.get(cur.as_str()) else {
            continue;
        };
        if desc.to_lowercase().contains("split") {
            cands.push(cur.clone());
        }
        for p in ps.iter() {
            if seen.insert(p.clone()) {
                stack.push(p.clone());
            }
        }
    }
    cands.sort_by_key(|o| order.get(o.as_str()).copied().unwrap_or(usize::MAX));
    for sop in cands {
        let (ps, desc) = opmap.get(sop.as_str()).unwrap();
        if ps.len() != 1 {
            continue;
        }
        let (st, scommit) = change_state_at_op(change_id, &sop, cwd);
        let Some(scommit) = scommit.filter(|_| st == "unique") else {
            continue;
        };
        let (pst, _) = change_state_at_op(change_id, &ps[0], cwd);
        if pst != "absent" {
            continue;
        }
        let parent_change = desc
            .find("split commit ")
            .map(|i| &desc[i + "split commit ".len()..])
            .map(|rest| {
                rest.chars()
                    .take_while(|c| c.is_ascii_hexdigit())
                    .collect::<String>()
            })
            .filter(|h| (40..=64).contains(&h.len()))
            .and_then(|h| rev_template_at_op(&h, &sop, cwd).ok())
            .map(|(ch, _)| ch);
        let Some(parent_change) = parent_change else {
            continue;
        };
        return Some((sop, ps[0].clone(), parent_change, scommit));
    }
    None
}

/// Split a `jj debug tree` Conflicted([...]) body into top-level terms —
/// commas inside File{...}/FileId("...") nesting do not split. Parity
/// with jjinfo._split_conflict_terms.
fn split_conflict_terms(inner: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut depth = 0i32;
    let mut cur = String::new();
    for ch in inner.chars() {
        match ch {
            '(' | '[' | '{' => depth += 1,
            ')' | ']' | '}' => depth -= 1,
            _ => {}
        }
        if ch == ',' && depth == 0 {
            parts.push(cur.trim().to_string());
            cur.clear();
        } else {
            cur.push(ch);
        }
    }
    parts.push(cur.trim().to_string());
    parts.retain(|p| !p.is_empty());
    parts
}

/// Exact repo-relative file path as a jj fileset literal
/// (`root-file:"..."`), so glob metacharacters in `path` cannot widen
/// the match to other entries. Parity with jjinfo._fileset_literal.
fn fileset_literal(path: &str) -> String {
    let esc = path.replace('\\', "\\\\").replace('"', "\\\"");
    format!("root-file:\"{esc}\"")
}

/// Tree state of exactly `path` at `commit_id` via `jj debug tree`
/// with a fileset literal — at most one entry, matched as a whole
/// string so paths containing newlines stay unambiguous (N2-R28).
/// Parity with jjinfo.tree_entry. Payload: File -> FileId hex,
/// Conflict -> term dicts, Other -> raw entry text.
pub enum TreeEntry {
    Absent,
    File(String),
    Conflict(Vec<Value>),
    Other(String),
}

pub fn tree_entry(
    commit_id: &str,
    path: &str,
    cwd: &Path,
) -> Result<TreeEntry, JjError> {
    let out = run(
        &[
            "jj",
            "debug",
            "tree",
            "--ignore-working-copy",
            "-r",
            commit_id,
            &fileset_literal(path),
        ],
        Some(cwd),
    )?;
    let s = out.strip_suffix('\n').unwrap_or(&out);
    if s.is_empty() {
        return Ok(TreeEntry::Absent);
    }
    let prefix = format!("{path}:");
    if !s.starts_with(&prefix) {
        return Err(JjError::new(format!(
            "jj debug tree entry for {path:?} reports {:?}",
            s.split(':').next().unwrap_or("")
        )));
    }
    let rest = s[prefix.len()..].trim();
    if let Some(start) = rest.find("Conflicted([") {
        let inner_start = start + "Conflicted([".len();
        let end = rest.rfind("])").ok_or_else(|| {
            JjError::new(format!("malformed conflict entry for {path:?}: {rest}"))
        })?;
        let inner = &rest[inner_start..end];
        let mut terms = Vec::new();
        for t in split_conflict_terms(inner) {
            if t == "None" {
                terms.push(serde_json::json!({"object": null}));
                continue;
            }
            let pfx = "Some(File { id: FileId(\"";
            let tail_ok = [
                ", executable: false, copy_id: CopyId(\"\") })",
                ", executable: true, copy_id: CopyId(\"\") })",
            ];
            let bad = || {
                JjError::new(format!(
                    "unsupported conflict term for {path:?}: {}",
                    t.chars().take(120).collect::<String>()
                ))
            };
            if !t.starts_with(pfx) {
                return Err(bad());
            }
            let r = &t[pfx.len()..];
            let close = r.find("\")").ok_or_else(bad)?;
            let hex = &r[..close];
            let tail = &r[close + 2..];
            if hex.is_empty()
                || !hex.chars().all(|c| c.is_ascii_hexdigit())
                || !tail_ok.contains(&tail)
            {
                return Err(bad());
            }
            terms.push(serde_json::json!({"object": hex}));
        }
        if terms.is_empty() {
            return Err(JjError::new(format!("empty conflict term list for {path:?}")));
        }
        return Ok(TreeEntry::Conflict(terms));
    }
    if rest.contains("File {") {
        if let Some(i) = rest.find("FileId(\"") {
            let r = &rest[i + "FileId(\"".len()..];
            if let Some(close) = r.find("\")") {
                let hex = &r[..close];
                if !hex.is_empty() && hex.chars().all(|c| c.is_ascii_hexdigit()) {
                    return Ok(TreeEntry::File(hex.to_string()));
                }
            }
        }
    }
    Ok(TreeEntry::Other(rest.chars().take(200).collect()))
}

/// Side terms of the merge conflict at `path` in `commit_id`. Each term
/// is `None` (absent side) -> None, or
/// `Some(File { id: FileId("<git-blob-sha1>"), ... })` -> Some(hex).
/// The term order is jj-internal and carries no side semantics beyond
/// position. Anything else is an observation error. Parity with
/// jjinfo.conflict_terms.
pub fn conflict_terms(
    commit_id: &str,
    path: &str,
    cwd: &Path,
) -> Result<Vec<Value>, JjError> {
    match tree_entry(commit_id, path, cwd)? {
        TreeEntry::Conflict(terms) => Ok(terms),
        other => Err(JjError::new(format!(
            "jj debug tree for {path:?} at {} is not a conflict: {}",
            &commit_id[..commit_id.len().min(12)],
            match other {
                TreeEntry::Absent => "absent".to_string(),
                TreeEntry::File(_) => "file".to_string(),
                TreeEntry::Other(t) => format!("other ({t})"),
                TreeEntry::Conflict(_) => unreachable!(),
            }
        ))),
    }
}
