"""Exact active Avison scope for saved checkpoint and notification summaries."""

import hashlib
import json
import re

from reporting.partial_qualification import _exact_json_equal


def avison_positive_candidate(checkpoint):
    artifact, readback = checkpoint.get("artifact") or {}, checkpoint.get("readback") or {}
    binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
    return (artifact.get("avison_positive") is True or readback.get("kind") == "avison_positive_only_v1"
            or binding.get("schema") == "avison-young-verified-peers-v1")


def confirmed_ingest(checkpoint, proof):
    """Require the independent readback to agree with any recovered commit."""
    ingest = checkpoint.get("ingest") or {}
    if type(ingest.get("rc")) is not int:
        return False
    if ingest["rc"] == 0:
        return True
    # The final independent readback must reproduce the saved settlement.
    recovery = checkpoint.get("ingest_recovery") or {}
    receipt = {**proof, "outcome": "exact_commit"}
    encoded = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
    return (ingest.get("recovered_from_exact_readback") is True
            and recovery.get("reason") == "settled_ingest_failure"
            and recovery.get("outcome") == "exact_commit"
            and recovery.get("readback_ok") is True and recovery.get("replay_safe") is False
            and type(recovery.get("subprocess_rc")) is int and recovery["subprocess_rc"] == ingest["rc"]
            and recovery.get("validation_path") == "recovery/avison-young-positive-settlement.json"
            and recovery.get("validation_sha256") == hashlib.sha256(encoded).hexdigest())


def avison_positive_summary(checkpoint, generation, *, result=None):
    """Only report exact active rows from the locked Avison postimage."""
    try:
        artifact, gate, ingest = (checkpoint[key] for key in ("artifact", "gate", "ingest"))
        binding = gate["current_inventory_proof"]
        readback = checkpoint["readback"]
        proof = readback["observation"]
        if (checkpoint.get("state") != "ingested" or artifact.get("avison_positive") is not True
                or not confirmed_ingest(checkpoint, proof)
                or ingest.get("additive") is not True or ingest.get("mark_missing") is not False
                or ingest.get("status_activation") is not False or not ingest.get("finished_at")
                or gate.get("verdict") != "ok_additive_verified_subset" or gate.get("mark_missing_safe") is not False
                or binding.get("source_key") != "avison-young" or binding.get("schema") != "avison-young-verified-peers-v1"
                or binding.get("scope") != "avison_positive_only_v1" or binding.get("whole_source_coverage") is not False
                or readback.get("ok") is not True or readback.get("kind") != "avison_positive_only_v1"
                or proof.get("ok") is not True or proof.get("whole_source_coverage") is not False
                or proof.get("kind") != readback["kind"]
                or not re.fullmatch(r"[a-f0-9]{64}", artifact.get("sha256", ""))
                or not re.fullmatch(r"[a-f0-9]{64}", binding.get("database_target_sha256", ""))
                or proof.get("artifact_sha256") != artifact["sha256"] or binding.get("artifact_sha256") != artifact["sha256"]
                or proof.get("generation_id") != generation or binding.get("generation_id") != generation
                or proof.get("database_target_sha256") != binding["database_target_sha256"]
                or not re.fullmatch(r"[a-f0-9]{32}", checkpoint.get("subset_ingest_attempt_id", ""))
                or proof.get("attempt_id") != checkpoint["subset_ingest_attempt_id"]
                or ingest.get("attempt_id") != checkpoint["subset_ingest_attempt_id"]):
            return None
        fields = ("active_count", "sale_count", "lease_count", "both_count", "held_count", "database_held_count")
        if any(type(proof.get(name)) is not int or proof[name] < 0 for name in fields):
            return None
        active, sale, lease, both, held, database_held = (proof[name] for name in fields)
        if (type(binding.get("candidate_count")) is not int or binding["candidate_count"] <= 0
                or artifact.get("staged_unique") != binding["candidate_count"]
                or type(binding.get("held_count")) is not int or held <= 0
                or active + database_held != binding["candidate_count"] or held != binding["held_count"]
                or both > min(sale, lease) or active != sale + lease - both):
            return None
        result_fields = {
            "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
            "emitted_count": active, "held_count": held, "database_held_count": database_held,
            "transaction_counts": {"sale": sale, "lease": lease, "both": both},
        }
        if result is not None and any(not _exact_json_equal(result.get(k), v) for k, v in result_fields.items()):
            return None
        return {"measurement": "generation_exact_verified_subset", **result_fields}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
