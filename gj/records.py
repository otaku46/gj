"""Record constructors matching surv/*.toml schema fields.

Each persistent record is {record_type, schema_version, payload}.
Payload keys/optionality follow the Surv IR `fields` tables; embedded
nodes (Claim, Reason, Scope, ...) are plain dicts inside the payload.
"""

from . import canon

SCHEMA_VERSION = 1

# record_type -> {field: required?}
# "req" = required, "opt" = optional (omitted when None), "set"/"list" = array
FIELDS = {
    # model.toml
    "CutRef": {"ledger_revision": "req", "operation": "req", "context": "req", "ruleset": "req"},
    "SubjectRef": {"kind": "req", "design_key": "opt", "proposal": "opt", "requirement": "opt",
                   "anchor": "opt", "judgment": "opt", "conflict": "opt",
                   "code_conflict": "opt", "authority": "opt"},
    "Scalar": {"kind": "req", "bool_value": "opt", "int_value": "opt",
               "text_value": "opt", "object_value": "opt"},
    "Condition": {"key": "req", "equals": "req"},
    "InventoryKey": {"inventory_key": "req", "provider": "req", "scope_key": "req"},
    "InventoryBinding": {"key": "req", "baseline_members": "set"},
    "Scope": {"state": "req", "conditions": "set", "inventory": "opt"},
    "Premise": {"key": "req", "expected": "req", "provider": "req",
                "observation_condition": "req", "baseline_revision": "req"},
    "PremiseManifest": {"status": "req", "entries": "set"},
    "Observation": {"key": "req", "provider": "req", "observation_condition": "req",
                    "value": "opt", "unknown_reason": "opt"},
    "InventoryObservation": {"key": "req", "members": "opt", "unknown_reason": "opt"},
    "EvidenceObservation": {"evidence": "req", "available_artifacts": "set",
                            "runner_available": "req", "environment_available": "req",
                            "criterion_available": "req", "trusted_attestations": "set",
                            "unknown_reason": "opt"},
    "ContextSnapshot": {"as_of_revision": "req", "operation": "req", "ruleset": "req",
                        "observations_commit": "opt",
                        "observations": "set", "inventory": "set", "evidence_inputs": "set"},
    "ProviderRule": {"key": "req", "value_kind": "req", "provider": "req"},
    "AttestorRule": {"principal": "req", "allowed_guarantees": "req",
                     "public_key": "opt"},
    "VerifierRule": {"principal": "req", "public_key": "opt"},
    "EvidenceReuseRule": {"criterion": "req", "allows_code_change": "req",
                          "allows_environment_change": "req", "allowed_difference_keys": "set"},
    "Ruleset": {"vocabulary_version": "req", "derivation_version": "req", "providers": "set",
                "trusted_attestors": "set", "trusted_verifiers": "set",
                "reuse_rules": "set", "revision_authority": "opt"},
    "AuthorityRef": {"principal": "req", "grant": "req", "operation": "req"},
    "Claim": {"tag": "req", "text": "req", "references": "set"},
    "Reason": {"summary": "req", "requirements": "set", "premises": "set",
               "evidence": "set", "alternatives": "set", "tradeoffs": "set",
               "protected_reference": "opt"},
    "Diagnostic": {"code": "req", "detail": "req", "related": "set"},
    # ledger.toml
    "Revision": {"parent": "opt", "records": "set"},
    "IngestReceipt": {"source": "req", "event_id": "req", "input_digest": "req",
                      "result_ids": "set", "proposal_labels": "opt"},
    "Authority": {"principal": "req", "operations": "set", "scope": "req",
                  "grantor": "opt", "grant_cut": "opt", "parent_grant": "opt"},
    "AuthorityChange": {"kind": "req", "authority": "req", "judgment": "req", "recorder": "req"},
    # judgment.toml
    "Attempt": {"actor": "req", "start_cut": "req", "purpose": "req", "requirements": "set"},
    "AttemptResult": {"attempt": "req", "recorder": "req", "kind": "req",
                      "proposal": "opt", "anchor": "opt", "evidence": "opt"},
    "Proposal": {"target": "req", "proposer": "req", "content": "req", "reason": "req",
                 "start_cut": "req", "attempt": "opt"},
    "Disposition": {"proposal": "req", "outcome": "req", "reason": "req",
                    "adopted_parts": "list", "adopted_scope": "opt",
                    "revisit_scope": "opt", "milestone": "opt"},
    "Acceptance": {"strength": "req", "maturity": "req", "defeat_tolerance": "req"},
    "Supersession": {"predecessor": "req", "replacement_scope": "req"},
    "Judgment": {"target": "req", "level": "req", "conclusion": "req", "claim": "req",
                 "reason": "req", "scope": "req", "premises": "req", "evidence": "set",
                 "recorder": "req", "confirmation": "opt", "acceptance": "req",
                 "vocabulary_version": "req", "evaluation_cut": "req",
                 "derived_from": "set", "supersedes": "set", "dispositions": "set",
                 "revisit_scope": "opt", "milestone": "opt"},
    "Conflict": {"participants": "set", "kind": "req", "overlap": "req",
                 "detected_at": "req", "detector": "req", "detection_premises": "req",
                 "evidence": "set"},
    "EdgeConfirmation": {"guard": "req", "recorder": "req", "authority": "req",
                         "evaluation_cut": "req", "evidence": "set"},
    # spec §4: edge payload = {from, to} endpoint ids + confirmation +
    # edge-specific fields. from/to are JudgmentId (Supports/Qualifies/
    # Defeats) or ConflictId (Resolves/AcknowledgesTension) per CF-1.
    "Supports": {"from": "req", "to": "req", "confirmation": "req"},
    "Qualifies": {"from": "req", "to": "req", "confirmation": "req", "condition": "req"},
    "Defeats": {"from": "req", "to": "req", "confirmation": "req"},
    "Resolves": {"from": "req", "to": "req", "confirmation": "req", "selected": "set"},
    "AcknowledgesTension": {"from": "req", "to": "req", "confirmation": "req"},
    # jj.toml
    "RealizationSnapshot": {"change": "req", "operation": "req", "commit": "req",
                            "tree": "req", "tree_scheme": "opt",
                            "captured_by": "req", "captured_at": "req"},
    "ChangeAnchor": {"change": "req", "operation": "req", "snapshot": "req"},
    "RealizationLink": {"judgment": "req", "anchor": "req", "role": "req", "recorder": "req"},
    "LinkRetraction": {"link": "req", "reason": "req", "confirmation": "req", "evaluation_cut": "req"},
    "RewriteMapping": {"source": "req", "destination": "req", "source_part": "opt", "destination_part": "opt"},
    "RewriteRecord": {"kind": "req", "before": "req", "after": "req", "sources": "set",
                      "destinations": "set", "mappings": "set", "provenance": "req",
                      "restore_source": "opt", "origin_change": "opt"},
    "CodeConflictSide": {"label": "req", "object": "opt", "missing_reason": "opt"},
    "CodeConflict": {"anchor": "req", "path": "req", "sides": "list", "observed_at": "req"},
    "CodeResolution": {"conflict": "req", "judgment": "req", "result_anchor": "req",
                       "chosen_sides": "list", "combined": "req"},
    # verification.toml
    "Template": {"key": "req", "target": "req", "scope": "req", "criterion": "req",
                 "expected_result": "req", "expected_outcome": "opt",
                 "accepted_evidence": "req", "runner": "opt",
                 "environment": "opt"},
    "Requirement": {"target": "req", "scope": "req", "expected_behavior": "req",
                    "templates": "set", "previous": "opt"},
    "ObligationKey": {"requirement_version": "req", "template_key": "req",
                      "target": "req", "scope": "req"},
    "ReplaySpec": {"runner": "req", "environment": "req", "criterion": "req",
                   "contract": "opt", "closure": "set"},
    "VerificationRecord": {"commit": "req", "runner": "req", "environment": "req",
                           "criterion": "req", "result": "req", "obligation": "req",
                           "replay_binding": "opt"},
    "AttestationVerification": {"attestation": "req", "ruleset": "req",
                                "result": "req", "observed_at": "req",
                                "verifier": "opt", "signature": "opt"},
    "EvidenceCapsule": {"target": "req", "claim": "req", "scope": "req", "premises": "req",
                        "acquired_by": "req", "method": "req", "captured_at": "req",
                        "acquisition_record": "opt", "support_strength": "req",
                        "artifact": "req", "attempt": "opt", "extractor": "opt",
                        "excerpt": "opt", "counterexample": "opt", "replay_spec": "opt",
                        "verification_result": "opt", "protected_reference": "opt"},
    "Attestation": {"attestor": "req", "artifact": "req", "guarantee": "req",
                    "content": "req", "verification": "opt", "captured_at": "req",
                    "validation_ref": "opt", "signature": "opt"},
    "EvidenceEvent": {"evidence": "req", "kind": "req", "recorder": "req",
                      "observed_at": "req", "attestation": "opt",
                      "unavailable_resource": "opt", "verification": "opt",
                      "reason": "opt"},
}

ARRAY_KINDS = {"set", "list"}


def mk(record_type, **fields):
    """Build a payload: drop None optionals, default arrays to [], validate required."""
    spec = FIELDS.get(record_type)
    if spec is None:
        raise ValueError(f"unknown record_type: {record_type}")
    payload = {}
    for name, kind in spec.items():
        val = fields.get(name)
        if kind in ARRAY_KINDS:
            if val is None:
                val = []
            if not isinstance(val, list):
                raise ValueError(f"{record_type}.{name}: expected list")
        elif kind == "opt":
            if val is None:
                continue
        else:
            if val is None:
                raise ValueError(f"{record_type}.{name}: required")
        payload[name] = val
    extra = set(fields) - set(spec)
    if extra:
        raise ValueError(f"{record_type}: unknown fields {sorted(extra)}")
    return payload


def oid(record_type, payload, schema_version=SCHEMA_VERSION):
    return canon.object_id(record_type, schema_version, payload)


def rid(payload):
    return oid("Revision", payload)


def subject(kind, **refs):
    return mk("SubjectRef", kind=kind, **refs)


def scalar_text(text):
    return mk("Scalar", kind="Text", text_value=text)


def scope_unknown():
    return mk("Scope", state="Unknown")


def scope_declared_empty():
    return mk("Scope", state="Declared", conditions=[])


def manifest_declared_empty():
    return mk("PremiseManifest", status="Declared", entries=[])


def reason(summary, **refs):
    return mk("Reason", summary=summary, **refs)


def claim(tag, text, references=None):
    return mk("Claim", tag=tag, text=text, references=references or [])
