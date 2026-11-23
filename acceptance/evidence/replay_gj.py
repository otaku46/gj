"""Replay a Surv evidence trace against gj's EvidenceStanding decision table.

Spec 1.2 projection: checks are AttestationVerification records that bind an
AttestationId directly; attestations carry no reverse reference to their
verification. The replay publishes, in order: capsule -> attestation ->
AttestationAdded event -> AttestationVerification -> VerificationRecorded
event, matching the non-circular publication order.
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path


def replay(trace, gj_path):
    sys.path.insert(0, str(gj_path.resolve()))
    from gj import cli, records
    from gj.store import Ledger

    if trace["version"] != 1:
        raise ValueError("unsupported replay version")

    with tempfile.TemporaryDirectory() as directory:
        ledger = Ledger.create(directory)
        objects = {}
        evidence_ids = {}
        ruleset_id = None
        other_attestation_id = None
        scope = records.scope_declared_empty()
        initial = trace["initial"]

        def put(record_type, **fields):
            payload = records.mk(record_type, **fields)
            oid = records.oid(record_type, payload)
            objects[oid] = (record_type, payload)
            return oid

        def subject(row, prefix, artifact):
            # The projection uses a synthetic subject per statement. Its
            # identity depends only on the statement and the artifact hash.
            statement = {"artifact": artifact}
            for field in ("attestor", "guarantee", "content"):
                statement[field] = row[prefix + field]
            anchor = records.oid("StatementTarget", statement)
            return records.subject("change_anchor", anchor=anchor)

        for symbol, row in initial["capsules"].items():
            artifact = ledger.put_artifact(row["artifact"].encode())
            evidence_ids[symbol] = put(
                "EvidenceCapsule", target=subject(row, "target.", artifact),
                claim=records.claim("Observation", "evidence"), scope=scope,
                premises="m" * 64, acquired_by="recorder", method="command",
                captured_at=1, artifact=artifact, support_strength="Direct",
            )

        rules = [
            records.mk("AttestorRule", principal=row["attestor"],
                       allowed_guarantees=row["guarantee"])
            for row in initial["rules"].values()
        ]
        ruleset_id = put("Ruleset", vocabulary_version="v",
                         derivation_version="d", providers=[],
                         trusted_attestors=rules, reuse_rules=[])
        (Path(ledger.root) / "config.json").write_text(
            json.dumps({"Ruleset": ruleset_id}), encoding="utf-8"
        )

        def check_row(symbol):
            return initial["checks"][symbol]

        def attestation_for(check_symbol, evidence, attestor, guarantee,
                            content, artifact):
            """Return the AttestationId that the named check verifies.

            check.attestation is the symbolic id 'attestation_A' (the
            selected attestation) or 'attestation_B' (a different one).
            """
            nonlocal other_attestation_id
            row = check_row(check_symbol)
            if row["attestation"] == "attestation_A":
                return evidence_attestation[(evidence, content)]
            if other_attestation_id is None:
                # A real, distinct attestation record that is never linked
                # to the evidence — its verification cannot attest ours.
                other = put(
                    "Attestation", attestor=attestor, artifact=artifact,
                    guarantee=guarantee,
                    content=records.claim("Observation", "other"),
                    captured_at=1)
                other_attestation_id = other
            return other_attestation_id

        evidence_attestation = {}

        def select(evidence, check, attestor, guarantee, content, artifact):
            attestation = put(
                "Attestation", attestor=attestor, artifact=artifact,
                guarantee=guarantee,
                content=records.claim("Observation", content),
                captured_at=1)
            evidence_attestation[(evidence, content)] = attestation
            put("EvidenceEvent", evidence=evidence, kind="AttestationAdded",
                recorder="recorder", observed_at=1, attestation=attestation)
            row = check_row(check)
            target = attestation_for(check, evidence, attestor, guarantee,
                                     content, artifact)
            verification = put(
                "AttestationVerification", attestation=target,
                ruleset=ruleset_id, result=row["result"].lower(),
                observed_at=1)
            put("EvidenceEvent", evidence=evidence,
                kind="VerificationRecorded", recorder="recorder",
                observed_at=2, verification=verification)

        for row in initial["attestations"].values():
            # This acceptance model has one capsule and one attestation slot.
            evidence, = evidence_ids.values()
            select(evidence, row["validation_ref"], row["attestor"],
                   row["guarantee"], row["content"],
                   ledger.put_artifact(row["artifact"].encode()))

        observations = []
        for step in trace["steps"]:
            args = step["args"]
            evidence = evidence_ids[args["evidence"]]
            if step["operation"] == "select_attestation":
                capsule = objects[evidence][1]
                select(evidence, args["verification"], args["attestor"],
                       args["guarantee"], args["content"],
                       capsule["artifact"])
                standing = initial["standing"]
            elif step["operation"] == "evaluate_evidence":
                standing = cli._evidence_standing(ledger, objects, evidence)
            else:
                raise ValueError(f"unsupported operation {step['operation']!r}")
            observations.append({"standing": standing})
        return observations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gj", required=True, type=Path, help="gj checkout")
    parser.add_argument("--goal", help="select a named reach witness from a report")
    args = parser.parse_args()
    report = json.load(sys.stdin)
    if args.goal:
        trace = report["reached"][args.goal]
    elif "trace" in report:
        trace = report["trace"]["replay"]
    else:
        trace = report

    observations = replay(trace, args.gj)
    mismatches = []
    for index, (step, actual) in enumerate(zip(trace["steps"], observations), 1):
        expected = step["observations"]
        if expected is not None and any(actual[key] != value for key, value in expected.items()):
            mismatches.append({"step": index, "expected": expected, "actual": actual})
    print(json.dumps({"observations": observations, "mismatches": mismatches}, indent=2))
    return bool(mismatches)


if __name__ == "__main__":
    sys.exit(main())
