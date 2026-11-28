"""ID-3 canonical encoding for gj records.

Hash input = canonical bytes of [record_type, schema_version, payload].
Value tags: null=0, false=1, true=2, int=3, string=4, list=5, map=6.
Integers are signed i64 BE; lengths/counts are u64 BE.
Strings keep original UTF-8 bytes (no normalization).
Map keys sorted by UTF-8 byte order; absent optional fields are omitted.

Set-like fields (per surv/ledger.toml canonicalize_record) are sorted by
element canonical bytes and deduplicated. Canonicalization is applied
recursively so embedded nodes (Claim, Reason, Scope, ...) are covered.
Fields that must keep order (CodeConflict.sides, CodeResolution.chosen_sides,
WriteCommand.prepared_records, ImpactStep.path) are never in SET_NAMES.
"""

import blake3

TAG_NULL = 0
TAG_FALSE = 1
TAG_TRUE = 2
TAG_INT = 3
TAG_STR = 4
TAG_LIST = 5
TAG_MAP = 6

# Union of all set-like field names declared in canonicalize_record.
# Applied to any dict key holding a list, at any nesting depth.
SET_NAMES = {
    "records", "result_ids", "requirements", "evidence", "derived_from",
    "supersedes", "dispositions", "participants", "selected", "references",
    "premises", "alternatives", "tradeoffs", "conditions", "entries",
    "observations", "inventory", "evidence_inputs", "members",
    "available_artifacts", "trusted_attestations", "providers",
    "trusted_attestors", "reuse_rules", "allowed_difference_keys",
    "operations", "templates", "closure", "sources", "destinations",
    "mappings", "baseline_members",
}


def _tag(v):
    if v is None:
        return TAG_NULL
    if v is False:
        return TAG_FALSE
    if v is True:
        return TAG_TRUE
    if isinstance(v, int):
        return TAG_INT
    if isinstance(v, str):
        return TAG_STR
    if isinstance(v, (list, tuple)):
        return TAG_LIST
    if isinstance(v, dict):
        return TAG_MAP
    raise TypeError(f"unsupported value type: {type(v)!r}")


def encode(v):
    """Encode an already-canonicalized value."""
    t = _tag(v)
    head = bytes([t])
    if t in (TAG_NULL, TAG_FALSE, TAG_TRUE):
        return head
    if t == TAG_INT:
        return head + int(v).to_bytes(8, "big", signed=True)
    if t == TAG_STR:
        b = v.encode("utf-8")
        return head + len(b).to_bytes(8, "big") + b
    if t == TAG_LIST:
        return head + len(v).to_bytes(8, "big") + b"".join(encode(e) for e in v)
    if t == TAG_MAP:
        items = sorted(v.items(), key=lambda kv: kv[0].encode("utf-8"))
        body = b"".join(encode(k) + encode(val) for k, val in items)
        return head + len(items).to_bytes(8, "big") + body
    raise AssertionError(t)


def canonicalize(v):
    """Recursively canonicalize: sort+dedupe set fields, keep list order elsewhere."""
    if isinstance(v, dict):
        out = {}
        for k, val in v.items():
            cval = canonicalize(val)
            if k in SET_NAMES and isinstance(cval, list):
                keyed = sorted(((encode(e), e) for e in cval), key=lambda p: p[0])
                deduped = []
                seen = set()
                for enc, e in keyed:
                    if enc not in seen:
                        seen.add(enc)
                        deduped.append(e)
                cval = deduped
            out[k] = cval
        return out
    if isinstance(v, (list, tuple)):
        return [canonicalize(e) for e in v]
    return v


def record_bytes(record_type, schema_version, payload):
    return encode([record_type, schema_version, canonicalize(payload)])


def object_id(record_type, schema_version, payload):
    return blake3.blake3(record_bytes(record_type, schema_version, payload)).hexdigest()


def artifact_hash(data: bytes):
    return blake3.blake3(data).hexdigest()


def value_hash(v):
    """Content id of an arbitrary canonical value (env profiles etc.)."""
    return blake3.blake3(encode(canonicalize(v))).hexdigest()


def now_ms():
    import time

    return int(time.time() * 1000)
