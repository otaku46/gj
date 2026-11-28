//! Read-only .gj ledger access — parity with gj/store.py read paths.
//!
//! Layout (unchanged, shared with the Python implementation):
//!   .gj/objects/<oid>.json  {record_type, schema_version, payload}
//!   .gj/HEAD                current LedgerRevisionId
//!   .gj/config.json         latest-of pointers (Ruleset, PremiseManifest, ...)
//!   .gj/artifacts/<hash>    evidence artifact bytes

use serde_json::Value;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

pub struct Ledger {
    /// path of the .gj directory
    pub root: PathBuf,
    /// repo root (parent of .gj) — premise paths resolve against this
    pub repo_root: PathBuf,
    /// oid -> (record_type, payload)
    pub objects: HashMap<String, (String, Value)>,
    pub head: Option<String>,
}

#[derive(Debug)]
pub struct LedgerError(pub String);

impl std::fmt::Display for LedgerError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.0)
    }
}
impl std::error::Error for LedgerError {}

fn err<T>(msg: impl Into<String>) -> Result<T, LedgerError> {
    Err(LedgerError(msg.into()))
}

/// Ledger.find: walk upward from `start` looking for a `.gj` directory.
pub fn find(start: &Path) -> Result<Ledger, LedgerError> {
    let mut d = start.canonicalize().unwrap_or_else(|_| start.to_path_buf());
    loop {
        let cand = d.join(".gj");
        if cand.is_dir() {
            return load(cand);
        }
        if !d.pop() {
            return err("no .gj ledger found (run `gj init`)");
        }
    }
}

/// Ledger.create: .gj must not already exist (cmd_init guard).
pub fn create(repo_root: &Path) -> Result<Ledger, LedgerError> {
    let root = repo_root.join(".gj");
    if root.is_dir() {
        return err(format!("ledger already exists at {}", root.display()));
    }
    load(root)
}

fn load(root: PathBuf) -> Result<Ledger, LedgerError> {
    let repo_root = root.parent().map(|p| p.to_path_buf())
        .unwrap_or_else(|| root.clone());
    // store.Ledger.__init__ ensures the three subdirs exist
    for d in ["objects", "idem", "artifacts"] {
        fs::create_dir_all(root.join(d))
            .map_err(|e| LedgerError(format!("cannot create {}: {e}", root.join(d).display())))?;
    }
    let objects_dir = root.join("objects");
    let mut objects = HashMap::new();
    let entries = fs::read_dir(&objects_dir)
        .map_err(|e| LedgerError(format!("cannot read {}: {e}", objects_dir.display())))?;
    for ent in entries {
        let ent = ent.map_err(|e| LedgerError(e.to_string()))?;
        let name = ent.file_name();
        let name = name.to_string_lossy();
        if !name.ends_with(".json") {
            continue;
        }
        let oid = name[..name.len() - 5].to_string();
        let text = fs::read_to_string(ent.path())
            .map_err(|e| LedgerError(format!("cannot read {}: {e}", ent.path().display())))?;
        let doc: Value = serde_json::from_str(&text)
            .map_err(|e| LedgerError(format!("bad object {oid}: {e}")))?;
        let rtype = doc.get("record_type").and_then(Value::as_str)
            .ok_or_else(|| LedgerError(format!("object {oid}: missing record_type")))?
            .to_string();
        let payload = doc.get("payload").cloned().unwrap_or(Value::Null);
        objects.insert(oid, (rtype, payload));
    }
    // HEAD is read fresh on every access (current_head); this cached copy
    // is only a hint. Read errors still propagate here so a corrupt HEAD
    // fails at load, not silently later.
    let head = match fs::read_to_string(root.join("HEAD")) {
        Ok(s) => {
            let t = s.trim().to_string();
            if t.is_empty() { None } else { Some(t) }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(e) => {
            return Err(LedgerError(format!(
                "cannot read {}: {e}",
                root.join("HEAD").display()
            )))
        }
    };
    Ok(Ledger { root, repo_root, objects, head })
}

impl Ledger {
    /// All object ids visible at revision rid (walk parents), mirroring
    /// store.revision_records: records of the head revision first, then
    /// each ancestor. Duplicates are kept. Revision objects are read from
    /// disk (like store.get_object) so concurrent publishers are seen.
    pub fn revision_records(&self, rid: &str) -> Result<Vec<String>, LedgerError> {
    let mut seen = Vec::new();
    let mut cur = Some(rid.to_string());
    while let Some(cid) = cur {
        let (rtype, payload) = self.get_object(&cid)?;
        if rtype != "Revision" {
            return err(format!("object {cid} is {rtype}, expected Revision"));
        }
        if let Some(recs) = payload.get("records").and_then(Value::as_array) {
            for r in recs {
                if let Some(s) = r.as_str() {
                    seen.push(s.to_string());
                }
            }
        }
        cur = payload.get("parent").and_then(Value::as_str).map(str::to_string);
    }
    Ok(seen)
    }

    /// (revision_id, record-id set) pairs of every Revision from
    /// genesis up to `rid`, oldest first — parity with cli.py
    /// `_revision_chain`: the ledger-side publish ancestry a
    /// fixed-cut query can still consult (records only, no jj).
    pub fn revision_chain(
        &self,
        rid: &str,
    ) -> Result<Vec<(String, Vec<String>)>, LedgerError> {
        let mut revs = Vec::new();
        let mut cur = Some(rid.to_string());
        while let Some(cid) = cur {
            let (rtype, payload) = self.get_object(&cid)?;
            if rtype != "Revision" {
                break;
            }
            let recs: Vec<String> = payload
                .get("records")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|r| r.as_str().map(str::to_string))
                        .collect()
                })
                .unwrap_or_default();
            let parent = payload.get("parent").and_then(Value::as_str).map(str::to_string);
            revs.push((cid, recs));
            cur = parent;
        }
        revs.reverse();
        Ok(revs)
    }

    /// visible_objects(rid or head): oid -> (record_type, payload).
    /// Insertion order follows revision_records order; duplicates collapse
    /// to the last write like the Python dict. Payloads are read from
    /// disk per object (store.get_object) so objects published after this
    /// Ledger was loaded are still visible. An unresolvable revision
    /// (empty ledger, no HEAD) yields the empty set like Python.
    pub fn visible_objects(&self, rid: Option<&str>) -> Result<VisibleObjects, LedgerError> {
        let rid = match rid {
            Some(r) => Some(r.to_string()),
            None => self.current_head()?,
        };
        let mut out = VisibleObjects::default();
        let rid = match rid {
            Some(r) => r,
            None => return Ok(out),
        };
        for oid in self.revision_records(&rid)? {
            let (rt, p) = self.get_object(&oid)?;
            out.map.insert(oid.clone(), (rt, p));
            if !out.order.contains(&oid) {
                out.order.push(oid);
            }
        }
        Ok(out)
    }

    /// ledger.get_artifact_verified + existence: content-hash verified
    /// availability under .gj/artifacts/<hash>. A corrupted artifact is
    /// NOT available.
    pub fn artifact_available(&self, hash: &str) -> bool {
        self.get_artifact_verified(hash)
            .map(|o| o.is_some())
            .unwrap_or(false)
    }

    /// _latest_of: .gj/config.json holds the latest published id per type.
    pub fn latest_of(&self, record_type: &str) -> Option<String> {
        let cfg_path = self.root.join("config.json");
        let text = fs::read_to_string(cfg_path).ok()?;
        let cfg: Value = serde_json::from_str(&text).ok()?;
        cfg.get(record_type).and_then(Value::as_str).map(str::to_string)
    }

    /// cli._save_cfg: merge keys into .gj/config.json atomically.
    pub fn save_cfg(&self, kv: &[(&str, &str)]) -> Result<(), LedgerError> {
        let cfg_path = self.root.join("config.json");
        let mut cfg: Value = fs::read_to_string(&cfg_path)
            .ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .unwrap_or(Value::Object(serde_json::Map::new()));
        if !cfg.is_object() {
            cfg = Value::Object(serde_json::Map::new());
        }
        for (k, v) in kv {
            cfg.as_object_mut()
                .unwrap()
                .insert((*k).to_string(), Value::String((*v).to_string()));
        }
        let text = serde_json::to_string_pretty(&cfg)
            .map_err(|e| LedgerError(e.to_string()))?;
        atomic_write(&cfg_path, format!("{text}\n").as_bytes())
    }

    /// ObjectId recomputation for parity checks.
    #[allow(dead_code)]
    pub fn expected_oid(&self, record_type: &str, schema_version: i64, payload: &Value) -> String {
        crate::canon::object_id(record_type, schema_version, payload)
    }
}

impl Ledger {
    /// Recompute every stored object's ObjectId from its
    /// (record_type, schema_version, payload) and compare with the
    /// filename. Returns (checked, mismatched filenames).
    pub fn verify_objects(&self) -> Result<(usize, Vec<String>), LedgerError> {
    let objects_dir = self.root.join("objects");
    let mut checked = 0;
    let mut bad = Vec::new();
    for ent in fs::read_dir(&objects_dir)
        .map_err(|e| LedgerError(format!("cannot read {}: {e}", objects_dir.display())))?
    {
        let ent = ent.map_err(|e| LedgerError(e.to_string()))?;
        let name = ent.file_name().to_string_lossy().to_string();
        if !name.ends_with(".json") {
            continue;
        }
        let oid = name[..name.len() - 5].to_string();
        let text = fs::read_to_string(ent.path())
            .map_err(|e| LedgerError(format!("cannot read {}: {e}", ent.path().display())))?;
        let doc: Value = serde_json::from_str(&text)
            .map_err(|e| LedgerError(format!("bad object {oid}: {e}")))?;
        let rt = doc.get("record_type").and_then(Value::as_str)
            .ok_or_else(|| LedgerError(format!("object {oid}: missing record_type")))?;
        let sv = doc.get("schema_version").and_then(Value::as_i64).unwrap_or(1);
        let payload = doc.get("payload").cloned().unwrap_or(Value::Null);
        let expect = crate::canon::object_id(rt, sv, &payload);
        checked += 1;
        if expect != oid {
            bad.push(oid);
        }
    }
    Ok((checked, bad))
    }
}

// --- write path (parity with store.py publish/put_object/idem) ---

use fs2::FileExt;
use std::io::Write;

/// One publish transaction item: (label, record_type, payload).
/// Payloads are expected to be records.mk output (already validated).
pub type TxItem = (Option<String>, String, Value);

/// Result of publish_idempotent.
pub enum PublishOutcome {
    Published { rid: String, labels: HashMap<String, String> },
    Replayed { receipt: Value },
}

fn atomic_write(path: &Path, data: &[u8]) -> Result<(), LedgerError> {
    let dir = path.parent().unwrap_or_else(|| Path::new("."));
    let tmp = tempfile_path(dir);
    {
        let mut f = fs::File::create(&tmp)
            .map_err(|e| LedgerError(format!("cannot create {}: {e}", tmp.display())))?;
        f.write_all(data)
            .map_err(|e| LedgerError(format!("cannot write {}: {e}", tmp.display())))?;
    }
    fs::rename(&tmp, path)
        .map_err(|e| LedgerError(format!("cannot rename {} -> {}: {e}", tmp.display(), path.display())))?;
    Ok(())
}

fn tempfile_path(dir: &Path) -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    dir.join(format!(".gj-tmp-{}-{nanos}", std::process::id()))
}

impl Ledger {
    /// Read HEAD fresh from disk (never trust a cached value across a lock).
    /// Missing file -> Ok(None) (genesis only); read/UTF-8 errors propagate
    /// so a corrupt HEAD can never be mistaken for an empty ledger.
    fn read_head(&self) -> Result<Option<String>, LedgerError> {
        let p = self.root.join("HEAD");
        match fs::read_to_string(&p) {
            Ok(s) => Ok({
                let t = s.trim().to_string();
                if t.is_empty() { None } else { Some(t) }
            }),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(LedgerError(format!("cannot read {}: {e}", p.display()))),
        }
    }

    /// store.head(): fresh HEAD read (the `head` field may be stale after
    /// an external publish).
    pub fn current_head(&self) -> Result<Option<String>, LedgerError> {
        self.read_head()
    }

    /// True when the objects store is empty — the only state in which a
    /// missing HEAD is legitimate (pre-init / genesis publish).
    fn is_genesis(&self) -> bool {
        fs::read_dir(self.root.join("objects"))
            .map(|d| {
                !d.filter_map(|e| e.ok())
                    .any(|e| e.path().extension().map(|x| x == "json").unwrap_or(false))
            })
            .unwrap_or(true)
    }
}

impl Ledger {
    /// store.put_object: content-addressed write; payload stored in
    /// canonical form. Returns the ObjectId. Also updates the in-memory
    /// object map so later reads in this process see it.
    pub fn put_object(
        &mut self,
        record_type: &str,
        payload: &Value,
        schema_version: i64,
    ) -> Result<String, LedgerError> {
        let oid = crate::canon::object_id(record_type, schema_version, payload);
        let path = self.object_path(&oid);
        if !path.exists() {
            let doc = serde_json::json!({
                "record_type": record_type,
                "schema_version": schema_version,
                "payload": crate::canon::canonicalize(payload),
            });
            let text = serde_json::to_string(&doc)
                .map_err(|e| LedgerError(e.to_string()))?;
            atomic_write(&path, text.as_bytes())?;
        }
        self.objects
            .entry(oid.clone())
            .or_insert_with(|| (record_type.to_string(), crate::canon::canonicalize(payload)));
        Ok(oid)
    }

    pub fn object_path(&self, oid: &str) -> PathBuf {
        self.root.join("objects").join(format!("{oid}.json"))
    }

    pub fn has_object(&self, oid: &str) -> bool {
        self.object_path(oid).exists()
    }

    /// store.get_object: read a single object file fresh from disk.
    pub fn get_object(&self, oid: &str) -> Result<(String, Value), LedgerError> {
        let text = fs::read_to_string(self.object_path(oid))
            .map_err(|e| LedgerError(format!("cannot read object {oid}: {e}")))?;
        let doc: Value = serde_json::from_str(&text)
            .map_err(|e| LedgerError(format!("bad object {oid}: {e}")))?;
        let rt = doc
            .get("record_type")
            .and_then(Value::as_str)
            .ok_or_else(|| LedgerError(format!("object {oid}: missing record_type")))?
            .to_string();
        let payload = doc.get("payload").cloned().unwrap_or(Value::Null);
        Ok((rt, payload))
    }

    /// store.put_artifact: blake3-addressed raw bytes.
    pub fn put_artifact(&self, data: &[u8]) -> Result<String, LedgerError> {
        let h = crate::canon::artifact_hash(data);
        let path = self.root.join("artifacts").join(&h);
        if !path.exists() {
            atomic_write(&path, data)?;
        }
        Ok(h)
    }

    /// store.get_artifact: raw bytes or None.
    pub fn get_artifact(&self, h: &str) -> Option<Vec<u8>> {
        fs::read(self.root.join("artifacts").join(h)).ok()
    }

    /// store.get_artifact_verified: read once and verify the content
    /// hash. Ok(Some(bytes)) / Ok(None) when absent; Err on a malformed
    /// id or content that does not hash to its own name.
    pub fn get_artifact_verified(
        &self,
        h: &str,
    ) -> Result<Option<Vec<u8>>, LedgerError> {
        let hex = |b: u8| b.is_ascii_digit() || (b'a'..=b'f').contains(&b);
        if h.len() != 64 || !h.bytes().all(hex) {
            return Err(LedgerError(format!("malformed artifact id {h:?}")));
        }
        let data = match self.get_artifact(h) {
            Some(d) => d,
            None => return Ok(None),
        };
        if crate::canon::artifact_hash(&data) != h {
            return Err(LedgerError(format!(
                "artifact {} content does not match its hash",
                &h[..12]
            )));
        }
        Ok(Some(data))
    }

    fn set_head(&self, rid: &str) -> Result<(), LedgerError> {
        atomic_write(&self.root.join("HEAD"), format!("{rid}\n").as_bytes())
    }

    /// store.publish: atomic publish under .gj/LOCK flock.
    /// `tx` items are (label, record_type, payload); labels map to oids
    /// in the returned dict. expected_parent=None means no check.
    /// Returns (revision_id, labels).
    pub fn publish(
        &mut self,
        tx: &[TxItem],
        expected_parent: Option<&str>,
    ) -> Result<(String, HashMap<String, String>), LedgerError> {
        let lock_path = self.root.join("LOCK");
        let lock = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&lock_path)
            .map_err(|e| LedgerError(format!("cannot open {}: {e}", lock_path.display())))?;
        lock.lock_exclusive()
            .map_err(|e| LedgerError(format!("cannot lock {}: {e}", lock_path.display())))?;
        let result = self.publish_locked(tx, expected_parent);
        let _ = lock.unlock();
        result
    }

    fn publish_locked(
        &mut self,
        tx: &[TxItem],
        expected_parent: Option<&str>,
    ) -> Result<(String, HashMap<String, String>), LedgerError> {
        let parent = self.read_head()?;
        if parent.is_none() && !self.is_genesis() {
            return Err(LedgerError(
                "HEAD is missing but ledger objects exist; refusing to publish an orphan revision".into(),
            ));
        }
        if let Some(exp) = expected_parent {
            if parent.as_deref() != Some(exp) {
                return Err(LedgerError(format!(
                    "StaleParent: expected parent {exp}, head is {}",
                    parent.as_deref().unwrap_or("<none>")
                )));
            }
        }
        let mut oids = HashMap::new();
        let mut tx_oids = Vec::new();
        for (label, rtype, payload) in tx {
            let oid = self.put_object(rtype, payload, crate::records::SCHEMA_VERSION)?;
            tx_oids.push(oid.clone());
            if let Some(l) = label {
                oids.insert(l.clone(), oid);
            }
        }
        tx_oids.sort();
        tx_oids.dedup();
        let records_val = Value::Array(
            tx_oids.iter().map(|o| Value::String(o.clone())).collect(),
        );
        let rev_payload = crate::records::mk_map(
            "Revision",
            &[
                ("records", records_val),
                ("parent", parent.as_ref().map(|p| Value::String(p.clone())).unwrap_or(Value::Null)),
            ],
        )
        .map_err(LedgerError)?;
        let rid = self.put_object("Revision", &rev_payload, crate::records::SCHEMA_VERSION)?;
        self.set_head(&rid)?;
        self.head = Some(rid.clone());
        Ok((rid, oids))
    }

    /// store.publish_idempotent (spec ID-5): receipt lookup, digest
    /// comparison and publish inside one flock.
    /// Published -> PublishOutcome::Published { rid, labels };
    /// identical resend -> PublishOutcome::Replayed { receipt }.
    /// Err(KeyConflict) on digest mismatch; Err(StaleParent) on moved head.
    pub fn publish_idempotent(
        &mut self,
        tx: &[TxItem],
        expected_parent: Option<&str>,
        source: &str,
        event_id: &str,
        input_digest: &str,
        result_ids: &[String],
        proposal_labels: Option<&[String]>,
    ) -> Result<PublishOutcome, LedgerError> {
        let lock_path = self.root.join("LOCK");
        let lock = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&lock_path)
            .map_err(|e| LedgerError(format!("cannot open {}: {e}", lock_path.display())))?;
        lock.lock_exclusive()
            .map_err(|e| LedgerError(format!("cannot lock {}: {e}", lock_path.display())))?;
        let result = (|| -> Result<PublishOutcome, LedgerError> {
            let parent = self.read_head()?;
            if parent.is_none() && !self.is_genesis() {
                return Err(LedgerError(
                    "HEAD is missing but ledger objects exist; refusing to publish an orphan revision".into(),
                ));
            }
            if let Some(exp) = expected_parent {
                if parent.as_deref() != Some(exp) {
                    return Err(LedgerError(format!(
                        "StaleParent: expected parent {exp}, head is {}",
                        parent.as_deref().unwrap_or("<none>")
                    )));
                }
            }
            if let Some(p) = &parent {
                for oid in self.revision_records(p)? {
                    let (rt, payload) = self.get_object(&oid)?;
                    if rt == "IngestReceipt"
                        && payload.get("source").and_then(Value::as_str) == Some(source)
                        && payload.get("event_id").and_then(Value::as_str) == Some(event_id)
                    {
                        if payload.get("input_digest").and_then(Value::as_str) == Some(input_digest) {
                            return Ok(PublishOutcome::Replayed { receipt: payload });
                        }
                        return Err(LedgerError(format!(
                            "KeyConflict: event id {event_id:?} already used with different input"
                        )));
                    }
                }
            }
            let mut receipt_fields = vec![
                ("source", Value::String(source.to_string())),
                ("event_id", Value::String(event_id.to_string())),
                ("input_digest", Value::String(input_digest.to_string())),
                ("result_ids", Value::Array(result_ids.iter().map(|r| Value::String(r.clone())).collect())),
            ];
            if let Some(labels) = proposal_labels {
                receipt_fields.push((
                    "proposal_labels",
                    Value::Array(labels.iter().map(|l| Value::String(l.clone())).collect()),
                ));
            }
            let receipt = crate::records::mk_map("IngestReceipt", &receipt_fields)
                .map_err(LedgerError)?;
            let mut full: Vec<TxItem> = tx.to_vec();
            full.push((Some("receipt".to_string()), "IngestReceipt".to_string(), receipt));
            let (rid, labels) = self.publish_locked(&full, expected_parent)?;
            Ok(PublishOutcome::Published { rid, labels })
        })();
        let _ = lock.unlock();
        result
    }

    /// Guarded publish (parity with store.publish_guarded): `decide`
    /// inspects the fresh head's visible objects INSIDE the flock and
    /// either skips or supplies the tx to publish — the
    /// check-and-publish is atomic against concurrent writers, so two
    /// observers cannot both miss the same (change, operation) anchor
    /// and publish duplicates.
    pub fn publish_guarded<F, E>(&mut self, decide: F) -> Result<Value, E>
    where
        F: FnOnce(&Self, &VisibleObjects) -> Result<GuardedValue, E>,
        E: From<LedgerError>,
    {
        let lock_path = self.root.join("LOCK");
        let lock = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&lock_path)
            .map_err(|e| {
                E::from(LedgerError(format!(
                    "cannot open {}: {e}",
                    lock_path.display()
                )))
            })?;
        lock.lock_exclusive().map_err(|e| {
            E::from(LedgerError(format!(
                "cannot lock {}: {e}",
                lock_path.display()
            )))
        })?;
        let result = (|| -> Result<Value, E> {
            let head = self.read_head().map_err(E::from)?;
            let objs = self
                .visible_objects(head.as_deref())
                .map_err(E::from)?;
            match decide(self, &objs)? {
                GuardedValue::Skip(info) => Ok(info),
                GuardedValue::Publish(tx, mut info) => {
                    let (rid, _oids) = self
                        .publish_locked(&tx, head.as_deref())
                        .map_err(E::from)?;
                    if let Value::Object(ref mut m) = info {
                        m.insert("published".into(), Value::Bool(true));
                        m.insert("revision".into(), Value::String(rid));
                    }
                    Ok(info)
                }
            }
        })();
        let _ = lock.unlock();
        result
    }

    /// store._revision_containing: walk HEAD chain for the revision whose
    /// record set contains `oid`.
    pub fn revision_containing(&self, oid: &str) -> Result<Option<String>, LedgerError> {
        let mut cur = self.read_head()?;
        while let Some(cid) = cur {
            if let Ok((rt, payload)) = self.get_object(&cid) {
                if rt == "Revision" {
                    let has = payload
                        .get("records")
                        .and_then(Value::as_array)
                        .map(|a| a.iter().any(|r| r.as_str() == Some(oid)))
                        .unwrap_or(false);
                    if has {
                        return Ok(Some(cid));
                    }
                }
                cur = payload.get("parent").and_then(Value::as_str).map(str::to_string);
            } else {
                return Ok(None);
            }
        }
        Ok(None)
    }

    /// cli._receipt_lookup: find a published IngestReceipt for
    /// (source, event_id) in the visible set at HEAD.
    pub fn receipt_lookup(&self, source: &str, event_id: &str) -> Result<Option<(String, Value)>, LedgerError> {
        let head = match self.read_head()? {
            Some(h) => h,
            None => return Ok(None),
        };
        let objs = self.visible_objects(Some(&head))?;
        for (oid, (rt, p)) in objs.iter_ordered() {
            if rt == "IngestReceipt"
                && p.get("source").and_then(Value::as_str) == Some(source)
                && p.get("event_id").and_then(Value::as_str) == Some(event_id)
            {
                return Ok(Some((oid.clone(), p.clone())));
            }
        }
        Ok(None)
    }

    // --- idempotency file cache (.gj/idem/) ---

    fn idem_path(&self, key: &str) -> PathBuf {
        self.root
            .join("idem")
            .join(format!("{}.json", crate::canon::artifact_hash(key.as_bytes())))
    }

    pub fn idem_lookup(&self, source: &str, event_id: &str) -> Option<Value> {
        let key = format!("{source}\u{0}{event_id}");
        let text = fs::read_to_string(self.idem_path(&key)).ok()?;
        serde_json::from_str(&text).ok()
    }

    pub fn idem_store(&self, source: &str, event_id: &str, input_digest: &str, result: &Value) -> Result<(), LedgerError> {
        let key = format!("{source}\u{0}{event_id}");
        let doc = serde_json::json!({
            "input_digest": input_digest,
            "result": result,
        });
        let text = serde_json::to_string(&doc).map_err(|e| LedgerError(e.to_string()))?;
        atomic_write(&self.idem_path(&key), text.as_bytes())
    }
}

/// Outcome of a guarded-publish decision (see Ledger::publish_guarded).
pub enum GuardedValue {
    /// The check found the record already present; return this info.
    Skip(Value),
    /// Publish these tx items, then merge this info with the result.
    Publish(Vec<TxItem>, Value),
}

/// Ordered view of visible objects (order = first-seen in revision walk).
#[derive(Default)]
pub struct VisibleObjects {
    pub map: HashMap<String, (String, Value)>,
    pub order: Vec<String>,
}

impl VisibleObjects {
    pub fn get(&self, oid: &str) -> Option<&(String, Value)> {
        self.map.get(oid)
    }
    pub fn iter_ordered(&self) -> impl Iterator<Item = (&String, &(String, Value))> {
        self.order.iter().filter_map(|o| self.map.get_key_value(o))
    }
}
