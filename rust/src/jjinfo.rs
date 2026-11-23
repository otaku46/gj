//! jj/git integration — parity with gj/jjinfo.py. All queries shell out
//! to the same `jj`/`git` binaries so behavior (and error text shape)
//! matches the Python implementation.

use sha2::{Digest, Sha256};
use std::path::Path;
use std::process::Command;

#[derive(Debug)]
pub struct JjError(pub String);

impl std::fmt::Display for JjError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.0)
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
        .map_err(|e| JjError(format!("{}: {e}", args.join(" "))))?;
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        return Err(JjError(format!(
            "{} failed: {}",
            args.join(" "),
            stderr.trim()
        )));
    }
    Ok(String::from_utf8_lossy(&out.stdout).to_string())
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
            "jj", "log", "-r", rev, "--no-graph", "-T",
            "change_id ++ \" \" ++ commit_id ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let line = out.trim().lines().next().unwrap_or("");
    let mut parts = line.split_whitespace();
    let change = parts.next().unwrap_or("").to_string();
    let commit = parts.next().unwrap_or("").to_string();
    if change.is_empty() || commit.is_empty() {
        return Err(JjError(format!("cannot resolve rev {rev:?}: {out:?}")));
    }
    Ok((change, commit))
}

/// Parent commit ids of a commit.
pub fn parent_commits(commit_id: &str, cwd: &Path) -> Result<Vec<String>, JjError> {
    let out = run(
        &[
            "jj", "log", "-r", commit_id, "--no-graph", "-T",
            "parents.map(|c| c.commit_id()).join(\",\") ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let line = out.trim().lines().next().unwrap_or("");
    Ok(line.split(',').filter(|p| !p.is_empty()).map(str::to_string).collect())
}

/// Content hash of the commit's tree (git tree id; fallback = sha256 of
/// sorted path/blob listing — same as jjinfo.tree_hash).
pub fn tree_hash(commit_id: &str, cwd: &Path) -> Result<String, JjError> {
    match run(&["git", "rev-parse", &format!("{commit_id}^{{tree}}")], Some(cwd)) {
        Ok(out) => Ok(out.trim().to_string()),
        Err(_) => {
            let files = run(&["jj", "file", "list", "-r", commit_id], Some(cwd))?;
            let mut h = Sha256::new();
            let mut paths: Vec<&str> = files.lines().collect();
            paths.sort();
            for path in paths {
                let content = run(&["jj", "file", "show", "-r", commit_id, path], Some(cwd))?;
                h.update(path.as_bytes());
                h.update([0u8]);
                h.update(content.as_bytes());
                h.update([0u8]);
            }
            Ok(hex(&h.finalize()))
        }
    }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Latest jj operation id.
pub fn current_operation(cwd: &Path) -> Result<String, JjError> {
    let out = run(
        &[
            "jj", "op", "log", "--limit", "1", "--no-graph", "-T",
            "id ++ \"\\n\"",
        ],
        Some(cwd),
    )?;
    let op = out.trim().lines().next().unwrap_or("").to_string();
    if op.is_empty() {
        return Err(JjError("no jj operation found".into()));
    }
    Ok(op)
}
