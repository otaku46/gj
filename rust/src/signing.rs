//! Authenticated attestation statements — parity with gj/signing.py.
//! OpenSSH `ssh-keygen -Y sign|verify`; public keys live in the Ruleset,
//! private keys never enter the ledger. Signatures are base64 in the
//! record's `signature` field.

use base64::{engine::general_purpose::STANDARD as B64, Engine};
use serde_json::Value;
use std::io::Write;
use std::process::{Command, Stdio};

use crate::canon;
use crate::cmds::CmdError;

pub const NS_ATTESTATION: &str = "gj-attestation";
pub const NS_VERIFICATION: &str = "gj-attestation-verification";

fn tmpdir(tag: &str) -> std::path::PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "gj{tag}-{}-{nanos}",
        std::process::id()
    ))
}

fn ssh(args: &[String]) -> Result<Vec<u8>, CmdError> {
    let out = Command::new("ssh-keygen")
        .args(args)
        .output()
        .map_err(|e| CmdError::Msg(format!("cannot run ssh-keygen: {e}")))?;
    if !out.status.success() {
        return Err(CmdError::Msg(format!(
            "ssh-keygen failed: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        )));
    }
    Ok(out.stdout)
}

/// Single-line OpenSSH public key -> canonical "type base64", or None.
/// Rejects multiline input (which would inject extra allowed_signers
/// entries), unknown key types and malformed blobs.
fn canonical_pubkey(line: &str) -> Option<String> {
    let line = line.trim();
    if line.is_empty() || line.contains('\n') || line.contains('\r') {
        return None;
    }
    let mut parts = line.split_whitespace();
    let ktype = parts.next()?;
    let blob = parts.next()?;
    if !(ktype.starts_with("ssh-")
        || ktype.starts_with("sk-")
        || ktype.starts_with("ecdsa-"))
    {
        return None;
    }
    B64.decode(blob).ok()?;
    Some(format!("{ktype} {blob}"))
}

/// OpenSSH allowed_signers principals are single tokens; anything with
/// whitespace or metacharacters could inject extra entries.
fn valid_principal(principal: &str) -> bool {
    let b = principal.as_bytes();
    !b.is_empty()
        && b.len() <= 256
        && b[0].is_ascii_alphanumeric()
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'@' | b'-'))
}

/// Canonical public key line for a key file. `.pub` files are read
/// directly; anything else is a private key exported via `ssh-keygen -y`.
pub fn public_key_of(key_path: &str) -> Result<String, CmdError> {
    if key_path.ends_with(".pub") {
        let content = std::fs::read_to_string(key_path).map_err(|e| {
            CmdError::Msg(format!("cannot read {key_path}: {e}"))
        })?;
        let lines: Vec<&str> = content
            .lines()
            .filter(|l| !l.trim().is_empty())
            .collect();
        if lines.len() != 1 {
            return Err(CmdError::Msg(format!(
                "{key_path}: .pub file must contain exactly one key"
            )));
        }
        return canonical_pubkey(lines[0]).ok_or_else(|| {
            CmdError::Msg(format!("{key_path}: invalid public key line"))
        });
    }
    let out = ssh(&["-y".into(), "-f".into(), key_path.to_string()])?;
    canonical_pubkey(&String::from_utf8_lossy(&out)).ok_or_else(|| {
        CmdError::Msg(format!(
            "ssh-keygen -y produced an invalid public key for {key_path}"
        ))
    })
}

/// KEYSPEC: literal single-line `ssh-...`/`sk-...`/`ecdsa-...` key,
/// `@path` or a bare path (`.pub` read directly, private key exported via
/// ssh-keygen -y). Multiline specs are rejected outright.
pub fn key_spec_to_pubkey(spec: &str) -> Result<String, CmdError> {
    let spec = spec.trim();
    if spec.contains('\n') || spec.contains('\r') {
        return Err(CmdError::Msg("key spec must be a single line".into()));
    }
    let spec = spec.strip_prefix('@').unwrap_or(spec);
    if let Some(k) = canonical_pubkey(spec) {
        return Ok(k);
    }
    public_key_of(spec)
}

fn canonical_statement(kind: &str, fields: &[(&str, Value)]) -> Vec<u8> {
    let mut m = serde_json::Map::new();
    m.insert("kind".into(), Value::String(kind.into()));
    for (k, v) in fields {
        m.insert((*k).to_string(), v.clone());
    }
    canon::encode(&Value::Object(m))
}

fn field<'a>(v: &'a Value, k: &str) -> Value {
    v.get(k).cloned().unwrap_or(Value::Null)
}

/// Canonical bytes the attestor signs (parity with
/// signing.attestation_statement).
pub fn attestation_statement(att: &Value) -> Vec<u8> {
    canonical_statement(
        "gj-attestation-statement",
        &[
            ("attestor", field(att, "attestor")),
            ("artifact", field(att, "artifact")),
            ("guarantee", field(att, "guarantee")),
            ("verification", field(att, "verification")),
            ("content", field(att, "content")),
        ],
    )
}

/// Canonical bytes the verifier signs (parity with
/// signing.verification_statement).
pub fn verification_statement(vp: &Value) -> Vec<u8> {
    canonical_statement(
        "gj-attestation-verification-statement",
        &[
            ("attestation", field(vp, "attestation")),
            ("ruleset", field(vp, "ruleset")),
            ("result", field(vp, "result")),
            ("verifier", field(vp, "verifier")),
        ],
    )
}

/// Detached ssh-keygen signature over `statement`, base64-encoded.
pub fn sign(key_path: &str, namespace: &str, statement: &[u8]) -> Result<String, CmdError> {
    let td = tmpdir("sign");
    std::fs::create_dir_all(&td)
        .map_err(|e| CmdError::Msg(format!("cannot create {}: {e}", td.display())))?;
    let data = td.join("statement");
    std::fs::write(&data, statement)
        .map_err(|e| CmdError::Msg(format!("cannot write {}: {e}", data.display())))?;
    let data_s = data.to_string_lossy().to_string();
    let result = ssh(&[
        "-Y".into(), "sign".into(), "-f".into(), key_path.to_string(),
        "-n".into(), namespace.to_string(), data_s,
    ]);
    let sig_path = td.join("statement.sig");
    let sig = std::fs::read(&sig_path);
    let _ = std::fs::remove_dir_all(&td);
    result?;
    let sig = sig.map_err(|e| {
        CmdError::Msg(format!("ssh-keygen produced no signature: {e}"))
    })?;
    Ok(B64.encode(sig))
}

/// True when `signature_b64` verifies under `public_key` for `principal`
/// in `namespace` over `statement`. Any failure is false — unsigned or
/// forged statements never reach Attested.
pub fn verify(
    public_key: &str,
    principal: &str,
    namespace: &str,
    statement: &[u8],
    signature_b64: &str,
) -> bool {
    if !valid_principal(principal) {
        return false;
    }
    let canon_key = match canonical_pubkey(public_key) {
        Some(k) => k,
        None => return false,
    };
    let sig = match B64.decode(signature_b64) {
        Ok(s) => s,
        Err(_) => return false,
    };
    let td = tmpdir("verify");
    let _ = std::fs::create_dir_all(&td);
    let allowed = td.join("allowed_signers");
    let data = td.join("statement");
    let sigf = td.join("statement.sig");
    let ok = (|| -> bool {
        if std::fs::write(&allowed, format!("{principal} {canon_key}\n")).is_err() {
            return false;
        }
        if std::fs::write(&data, statement).is_err() {
            return false;
        }
        if std::fs::write(&sigf, &sig).is_err() {
            return false;
        }
        let mut child = match Command::new("ssh-keygen")
            .arg("-Y")
            .arg("verify")
            .arg("-f")
            .arg(&allowed)
            .arg("-I")
            .arg(principal)
            .arg("-n")
            .arg(namespace)
            .arg("-s")
            .arg(&sigf)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            Ok(c) => c,
            Err(_) => return false,
        };
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(statement);
        }
        child.wait().map(|s| s.success()).unwrap_or(false)
    })();
    let _ = std::fs::remove_dir_all(&td);
    ok
}

#[cfg(test)]
mod tests {
    use super::*;

    const PUB: &str = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGdXtd1zaK58VFd6v07k3+lJfzV6z0W57PYEOEq64ur/";

    #[test]
    fn canonical_pubkey_accepts_single_line() {
        assert_eq!(
            canonical_pubkey(&format!("{PUB} a comment")),
            Some(PUB.to_string())
        );
    }

    #[test]
    fn canonical_pubkey_rejects_multiline() {
        assert!(canonical_pubkey(&format!("{PUB}\nother key")).is_none());
        assert!(canonical_pubkey(&format!("{PUB}\n{PUB}")).is_none());
    }

    #[test]
    fn canonical_pubkey_rejects_malformed() {
        assert!(canonical_pubkey("ssh-ed25519 !!!").is_none());
        assert!(canonical_pubkey("not-a-key AAAA").is_none());
        assert!(canonical_pubkey("ssh-ed25519").is_none());
        assert!(canonical_pubkey("").is_none());
    }

    #[test]
    fn key_spec_rejects_multiline() {
        assert!(key_spec_to_pubkey(&format!("{PUB}\n{PUB}")).is_err());
    }

    #[test]
    fn key_spec_literal_and_pub_path() {
        assert_eq!(
            key_spec_to_pubkey(&format!("{PUB} comment")).unwrap(),
            PUB
        );
        let dir = std::env::temp_dir().join(format!("gj-keytest-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let pub_path = dir.join("k.pub");
        std::fs::write(&pub_path, format!("{PUB} comment\n")).unwrap();
        assert_eq!(
            key_spec_to_pubkey(&format!("@{}", pub_path.display())).unwrap(),
            PUB
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn principal_syntax() {
        for p in ["verifier", "attestor-1", "team.alpha", "a@b.c"] {
            assert!(valid_principal(p), "{p}");
        }
        for p in ["", "has space", "line\nbreak", "semi;colon", "-lead",
                  ".dot", "@at", " white"] {
            assert!(!valid_principal(p), "{p:?}");
        }
        assert!(!valid_principal(&"x".repeat(300)));
    }

    #[test]
    fn verify_rejects_bad_principal_and_key() {
        // no signature needed: syntax gates fire before any crypto
        assert!(!verify(PUB, "bad principal", NS_ATTESTATION, b"x", "eA=="));
        assert!(!verify(
            &format!("{PUB}\n{PUB}"),
            "verifier",
            NS_ATTESTATION,
            b"x",
            "eA=="
        ));
    }
}
