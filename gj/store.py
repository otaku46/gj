"""Local append-only ledger store (.gj/ inside the tracked repo).

Layout:
  .gj/objects/<oid>.json   canonical record {record_type, schema_version, payload}
  .gj/HEAD                 current LedgerRevisionId
  .gj/idem/<key>.json      idempotency key -> {input_digest, result}
  .gj/artifacts/<hash>     evidence artifact bytes
"""

import fcntl
import json
import os
import tempfile

from . import canon, records


class LedgerError(Exception):
    pass


class KeyConflict(LedgerError):
    pass


class StaleParent(LedgerError):
    pass


class Ledger:
    def __init__(self, root):
        self.root = root
        self.objects_dir = os.path.join(root, "objects")
        self.idem_dir = os.path.join(root, "idem")
        self.artifacts_dir = os.path.join(root, "artifacts")
        for d in (self.objects_dir, self.idem_dir, self.artifacts_dir):
            os.makedirs(d, exist_ok=True)

    @classmethod
    def find(cls, start=None):
        start = start or os.getcwd()
        d = os.path.abspath(start)
        while True:
            cand = os.path.join(d, ".gj")
            if os.path.isdir(cand):
                return cls(cand)
            parent = os.path.dirname(d)
            if parent == d:
                raise LedgerError("no .gj ledger found (run `gj init`)")
            d = parent

    @classmethod
    def create(cls, repo_root):
        root = os.path.join(repo_root, ".gj")
        if os.path.isdir(root):
            raise LedgerError(f"ledger already exists at {root}")
        return cls(root)

    # --- primitives ---

    def _write_atomic(self, path, data):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    def head(self):
        p = os.path.join(self.root, "HEAD")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return f.read().strip() or None

    def _set_head(self, rid):
        self._write_atomic(os.path.join(self.root, "HEAD"), (rid + "\n").encode())

    def object_path(self, oid):
        return os.path.join(self.objects_dir, oid + ".json")

    def has_object(self, oid):
        return os.path.exists(self.object_path(oid))

    def put_object(self, record_type, payload, schema_version=records.SCHEMA_VERSION):
        payload = records.mk(record_type, **payload) if record_type in records.FIELDS else payload
        oid = canon.object_id(record_type, schema_version, payload)
        path = self.object_path(oid)
        if not os.path.exists(path):
            doc = {"record_type": record_type, "schema_version": schema_version,
                   "payload": canon.canonicalize(payload)}
            self._write_atomic(path, json.dumps(doc, ensure_ascii=False).encode())
        return oid

    def get_object(self, oid):
        with open(self.object_path(oid), "rb") as f:
            doc = json.load(f)
        return doc["record_type"], doc["payload"]

    def all_objects(self):
        out = {}
        for name in os.listdir(self.objects_dir):
            if not name.endswith(".json"):
                continue
            oid = name[:-5]
            rtype, payload = self.get_object(oid)
            out[oid] = (rtype, payload)
        return out

    def put_artifact(self, data: bytes):
        h = canon.artifact_hash(data)
        path = os.path.join(self.artifacts_dir, h)
        if not os.path.exists(path):
            self._write_atomic(path, data)
        return h

    def get_artifact(self, h):
        p = os.path.join(self.artifacts_dir, h)
        if not os.path.exists(p):
            return None
        with open(p, "rb") as f:
            return f.read()

    def get_artifact_verified(self, h):
        """Read an artifact once and verify its content hash. Returns the
        bytes, None when the file is absent, and raises LedgerError on a
        malformed id or content that does not hash to its own name —
        a renamed/corrupted artifact must never be mistaken for the
        recorded input."""
        if not isinstance(h, str) or len(h) != 64 \
                or any(c not in "0123456789abcdef" for c in h):
            raise LedgerError(f"malformed artifact id {h!r}")
        data = self.get_artifact(h)
        if data is None:
            return None
        if canon.artifact_hash(data) != h:
            raise LedgerError(
                f"artifact {h[:12]} content does not match its hash")
        return data

    # --- revisions ---

    def publish(self, new_records, expected_parent=None):
        """Publish records atomically. new_records: [(record_type, payload)].

        The parent check, object writes, and HEAD update run inside an
        exclusive flock so concurrent publishers cannot both succeed and
        then lose each other's records. If expected_parent is given and the
        head moved since the caller's evaluation cut, StaleParent is raised
        and the caller must re-evaluate and retry.

        Returns (revision_id, {label: oid}) where label is caller-chosen.
        """
        lock_path = os.path.join(self.root, "LOCK")
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                return self._publish_locked(new_records, expected_parent)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def publish_idempotent(self, new_records, expected_parent,
                           source, event_id, input_digest, result_ids,
                           proposal_labels=None):
        """Atomic idempotent publish (spec ID-5): the IngestReceipt lookup,
        digest comparison, and publish all happen inside the same flock, so
        two concurrent submissions of one event id cannot both commit.

        Returns (revision_id, labels) on publish, or (None, receipt_payload)
        when an identical request is replayed. Raises KeyConflict when the
        event id was already used with different input, StaleParent when the
        caller's evaluation cut is stale.
        """
        lock_path = os.path.join(self.root, "LOCK")
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                parent = self.head()
                if expected_parent is not None and parent != expected_parent:
                    raise StaleParent(
                        f"expected parent {expected_parent}, head is {parent}")
                if parent is not None:
                    for oid in self.revision_records(parent):
                        rtype, payload = self.get_object(oid)
                        if rtype == "IngestReceipt" \
                                and payload.get("source") == source \
                                and payload.get("event_id") == event_id:
                            if payload.get("input_digest") == input_digest:
                                return None, payload
                            raise KeyConflict(
                                f"event id {event_id!r} already used with "
                                "different input")
                receipt = records.mk(
                    "IngestReceipt", source=source, event_id=event_id,
                    input_digest=input_digest, result_ids=result_ids,
                    proposal_labels=proposal_labels)
                tx = list(new_records) + [("receipt", "IngestReceipt", receipt)]
                return self._publish_locked(tx, expected_parent)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def publish_guarded(self, decide):
        """Guarded publish: `decide(head, objs)` runs inside the flock.

        decide returns ("exists", info) to skip publishing, or
        ("publish", tx, info) to atomically publish tx. This closes the
        check-then-publish race for observation-driven writes (e.g. jj
        sync): two concurrent observers cannot both miss the same
        (change, operation) anchor and publish duplicates.
        """
        lock_path = os.path.join(self.root, "LOCK")
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                head = self.head()
                objs = self.visible_objects(head)
                action = decide(head, objs)
                if action[0] == "exists":
                    return action[1]
                _, tx, info = action
                rid, _oids = self._publish_locked(tx, head)
                out = dict(info)
                out.update({"published": True, "revision": rid})
                return out
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _publish_locked(self, new_records, expected_parent):
        parent = self.head()
        if expected_parent is not None and parent != expected_parent:
            raise StaleParent(f"expected parent {expected_parent}, head is {parent}")

        oids = {}
        tx = []
        for item in new_records:
            if isinstance(item, tuple) and len(item) == 3:
                label, rtype, payload = item
            else:
                label, (rtype, payload) = None, item
            oid = self.put_object(rtype, payload)
            tx.append(oid)
            if label is not None:
                oids[label] = oid

        rev_payload = {"records": sorted(tx)}
        if parent is not None:
            rev_payload["parent"] = parent
        rid = self.put_object("Revision", rev_payload)
        self._set_head(rid)
        return rid, oids

    def revision_records(self, rid):
        """All object ids visible at revision rid (walk parents)."""
        seen = []
        cur = rid
        while cur is not None:
            rtype, payload = self.get_object(cur)
            assert rtype == "Revision"
            seen.extend(payload.get("records", []))
            cur = payload.get("parent")
        return seen

    def visible_objects(self, rid=None):
        rid = rid or self.head()
        out = {}
        for oid in self.revision_records(rid):
            rtype, payload = self.get_object(oid)
            out[oid] = (rtype, payload)
        return out

    # --- idempotency ---

    def _idem_path(self, key):
        return os.path.join(self.idem_dir, canon.artifact_hash(key.encode()) + ".json")

    def idem_lookup(self, source, event_id):
        p = self._idem_path(f"{source}\x00{event_id}")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def idem_store(self, source, event_id, input_digest, result):
        p = self._idem_path(f"{source}\x00{event_id}")
        doc = {"input_digest": input_digest, "result": result}
        self._write_atomic(p, json.dumps(doc, ensure_ascii=False).encode())
