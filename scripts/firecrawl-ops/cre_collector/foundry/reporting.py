"""Exact active Foundry scope for saved checkpoint and notification summaries."""

import re

from reporting.partial_qualification import _exact_json_equal


def foundry_active_peers_candidate(checkpoint):
    artifact, readback = checkpoint.get("artifact") or {}, checkpoint.get("readback") or {}
    binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
    return (artifact.get("foundry_active_peers") is True or readback.get("kind") == "foundry_existing_active_verified_subset"
            or binding.get("schema") == "foundry-existing-active-peers/v1")


def foundry_active_peers_summary(checkpoint, generation, *, result=None):
    """Only report exact active rows from the locked Foundry postimage."""
    try:
        artifact, gate, ingest = (checkpoint[key] for key in ("artifact", "gate", "ingest"))
        binding = gate["current_inventory_proof"]
        readback = checkpoint["readback"]
        proof = readback["observation"]
        if (checkpoint.get("state") != "ingested" or artifact.get("foundry_active_peers") is not True
                or type(ingest.get("rc")) is not int or ingest["rc"] != 0
                or ingest.get("additive") is not True or ingest.get("mark_missing") is not False
                or ingest.get("status_activation") is not False or not ingest.get("finished_at")
                or gate.get("verdict") != "ok_additive_verified_subset" or gate.get("mark_missing_safe") is not False
                or binding.get("source_key") != "foundry-commercial" or binding.get("schema") != "foundry-existing-active-peers/v1"
                or binding.get("scope") != "foundry_existing_active_verified_subset" or binding.get("whole_source_coverage") is not False
                or readback.get("ok") is not True or readback.get("kind") != "foundry_existing_active_verified_subset"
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
        if (type(binding.get("candidate_count")) is not int or type(binding.get("held_count")) is not int
                or active + database_held != binding["candidate_count"] or held != database_held + binding["held_count"]
                or both > min(sale, lease) or active != sale + lease - both):
            return None
        result_fields = {
            "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
            "emitted_count": active, "held_count": held, "database_held_count": database_held,
            "transaction_counts": {"sale": sale, "lease": lease, "both": both},
        }
        if binding.get("admit_first_seen") is True:
            added, topped_up = proof.get("added_count"), proof.get("topped_up_count")
            if any(type(count) is not int or count < 0 for count in (added, topped_up)) or added + topped_up != active:
                return None
            result_fields.update(added_count=added, topped_up_count=topped_up)
        if result is not None and any(not _exact_json_equal(result.get(k), v) for k, v in result_fields.items()):
            return None
        return {"measurement": "generation_exact_verified_subset", **result_fields}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
