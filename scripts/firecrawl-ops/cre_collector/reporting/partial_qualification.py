"""Source-bound partial qualification and exact readback comparisons.

These checks do not admit writes or grant whole-source coverage.
"""

import json
import re
from collections.abc import Mapping
from typing import Any

from source_fields.buildout_partition_policy import PILOT_SOURCES

COLLIERS_MAIN_INDEX_CONFIRMATION_LIMIT = 16


def _exact_json_equal(left: Any, right: Any) -> bool:
    """Compare persisted JSON without Python's bool/number equality aliasing."""
    try:
        return json.dumps(
            left, allow_nan=False, separators=(",", ":"), sort_keys=True
        ) == json.dumps(right, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError):
        return False


def colliers_main_held_candidate(checkpoint: Mapping[str, Any], result=None) -> bool:
    readback = checkpoint.get("readback") or {}
    result = result or {}
    return (
        "colliers_main_held" in (checkpoint.get("artifact") or {})
        or "colliers_main_held" in readback
        or readback.get("whole_source_coverage") is False
        or (checkpoint.get("gate") or {}).get("baseline_update_safe") is False
        or result.get("partial") is True
        or result.get("whole_source_coverage") is False
        or any(key in result for key in ("unavailable_count", "identity_conflict_count", "unconfirmed_count"))
    )


def colliers_main_held_artifact(artifact: Mapping[str, Any], run_id: str):
    """Return an exact held proof, or None when absent or malformed."""
    binding = artifact.get("colliers_main_held")
    if not isinstance(run_id, str) or not run_id or not isinstance(binding, Mapping):
        return None
    digest = artifact.get("sha256")
    unavailable = binding.get("unavailable_count")
    conflicts = binding.get("identity_conflict_count")
    unconfirmed = binding.get("unconfirmed_count", 0)
    if (
        not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None
        or type(unavailable) is not int or unavailable < 0
        or type(conflicts) is not int or conflicts < 0
        or type(unconfirmed) is not int or unconfirmed < 0
        or (unconfirmed and (unconfirmed <= COLLIERS_MAIN_INDEX_CONFIRMATION_LIMIT or unavailable))
        or unavailable + conflicts + unconfirmed <= 0
    ):
        return None
    expected = {"artifact_sha256": digest, "generation_id": run_id,
                "unavailable_count": unavailable, "identity_conflict_count": conflicts}
    if unconfirmed:
        expected["unconfirmed_count"] = unconfirmed
    if not _exact_json_equal(binding, expected):
        return None
    return binding


def colliers_main_held_summary(checkpoint: Mapping[str, Any], run_id: str, *, result=None):
    artifact = checkpoint.get("artifact") or {}
    binding = colliers_main_held_artifact(artifact, run_id)
    readback = checkpoint.get("readback") or {}
    gate = checkpoint.get("gate") or {}
    count = artifact.get("staged_unique")
    if (
        binding is None or type(count) is not int or count <= 0
        or gate.get("mark_missing_safe") is not False or gate.get("baseline_update_safe") is not False
        or readback.get("ok") is not True or readback.get("generation_id") != run_id
        or readback.get("whole_source_coverage") is not False
        or not _exact_json_equal(count, readback.get("expected_staged_unique"))
        or not _exact_json_equal(count, readback.get("latest_inventory_batch_active"))
        or not _exact_json_equal(binding, readback.get("colliers_main_held"))
    ):
        return None
    unavailable, conflicts = binding["unavailable_count"], binding["identity_conflict_count"]
    unconfirmed = binding.get("unconfirmed_count", 0)
    fields = {
        "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
        "emitted_count": count, "held_count": unavailable + conflicts + unconfirmed,
        "unavailable_count": unavailable, "identity_conflict_count": conflicts,
    }
    if unconfirmed:
        fields["unconfirmed_count"] = unconfirmed
    if result is not None:
        if ("unconfirmed_count" in result) != bool(unconfirmed):
            return None
        if any(not _exact_json_equal(result.get(key), value) for key, value in fields.items()):
            return None
    return fields


def interra_pipeline_unit(manifest, checkpoint, *, active):
    """Bind a live write or a persisted receipt to exactly one Interra unit."""
    source = "interra-realty"
    pipeline = manifest["pipeline"]
    ingest = checkpoint.get("ingest") or {}
    saved_id = ingest.get("interra_pipeline_unit_id")
    unit_id = pipeline.get("active_unit") if active else saved_id
    if not isinstance(unit_id, str) or not re.fullmatch(r"unit-[0-9]{4,6}", unit_id):
        raise ValueError("Interra pipeline unit ID differs")
    units = [unit for unit in pipeline["units"]
             if unit.get("unit_id") == unit_id or source in unit.get("sources", ())]
    if (len(units) != 1 or units[0].get("unit_id") != unit_id
            or units[0].get("sources") != [source]
            or units[0].get("candidate_sources") != [source]):
        raise ValueError("Interra pipeline unit is not an exact singleton")
    unit = units[0]
    if active:
        if (pipeline.get("status") != "running" or unit.get("state") != "committing"
                or checkpoint.get("pipeline_stage") != "committing"
                or checkpoint.get("state") not in {"dry_run_passed", "ingesting"}
                or (checkpoint["state"] == "ingesting" and saved_id != unit_id)
                or unit.get("aggregate_gate") != manifest.get("aggregate_gate")):
            raise ValueError("Interra pipeline unit is not the active sealed write")
    elif unit.get("state") not in {"committing", "validating", "verified", "failed"}:
        raise ValueError("Interra pipeline unit did not reach its write stage")
    return unit


def _interra_admission_matches(child, checkpoint) -> bool:
    config = child["config"]
    if config.get("pipeline") is not True:
        return (config["sources"] == ["interra-realty"]
                and config["current_inventory_admission"]["source_key"] == "interra-realty")

    # Match the recorded policy. Only the writer checks today's on-disk policy.
    source = "interra-realty"
    entries = config["current_inventory_admissions"]
    selected = config["sources"]
    admission = entries[source]
    if (
        config.get("current_inventory_admission") is not None
        or config.get("admit_baseline_hold_additively")
        or config.get("max_items") != 0
        or child.get("collector_git_dirty") is not False
        or not isinstance(selected, list) or len(selected) != len(set(selected))
        or not entries.keys() <= set(selected)
        or set(admission) != {"source_key", "source_policy_sha256"}
        or admission["source_key"] != source
        or not re.fullmatch(r"[a-f0-9]{64}", admission["source_policy_sha256"])
    ):
        return False
    unit = interra_pipeline_unit(child, checkpoint, active=False)
    gate = checkpoint["gate"]
    aggregate = unit["aggregate_gate"]
    inventory = gate["current_inventory_proof"]
    target = child["preflight"]["database_target"]
    return (
        gate.get("path") == "gates/interra-realty.json"
        and aggregate.get("path") == f"pipeline/{unit['unit_id']}/aggregate-gate.json"
        and all(re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) for item in (gate, aggregate))
        and type(aggregate.get("rc")) is int and aggregate["rc"] == 0
        and aggregate["non_ok_sources"] == []
        and gate.get("mark_missing_safe") is False
        and target["algorithm"] == "sha256"
        and all(_exact_json_equal(inventory[key], value) for key, value in {
            "schema": "interra-current-inventory-v1",
            "scope": "additive_current_inventory",
            "artifact_sha256": checkpoint["artifact"]["sha256"],
            "collector_git_sha": child["collector_git_sha"],
            "database_target_sha256": target["value"],
            "source_policy_sha256": admission["source_policy_sha256"],
            "generation_id": child["run_id"],
            "generation_started_at": child["started_at"],
            "emitted_count": checkpoint["artifact"]["staged_unique"],
        }.items())
    )


def interra_readback_matches(child: Mapping[str, Any], proof: Any) -> bool:
    """Bind the exact Interra database partition to one admitted write attempt."""
    try:
        config = child["config"]
        checkpoint = child["sources"]["interra-realty"]
        ingest = checkpoint["ingest"]
        binding = ingest["interra_identity_binding"]
        artifact = checkpoint["artifact"]
        held = proof["held_external_ids"]
        emitted, staged = proof["emitted_count"], proof["staged_count"]
        return (
            config["transactions"] == ["sale", "lease"]
            and config.get("additive") is True
            and config.get("mark_missing") is False
            and config.get("status_activation") is False
            and _interra_admission_matches(child, checkpoint)
            and checkpoint["gate"].get("verdict") == "ok_additive_current_inventory"
            and _exact_json_equal(binding, {
                "schema": "interra-identity-partial-v1",
                "generation_id": child["run_id"],
                "producer_sha": child["collector_git_sha"],
                "attempt_id": ingest["attempt_id"],
                "artifact_sha256": artifact["sha256"],
                "database_target_sha256": child["preflight"]["database_target"]["value"],
            })
            and all(
                re.fullmatch(rf"[a-f0-9]{{{size}}}", binding[key])
                for key, size in (("producer_sha", 40), ("attempt_id", 32),
                                  ("artifact_sha256", 64), ("database_target_sha256", 64))
            )
            and _exact_json_equal({key: proof[key] for key in binding}, binding)
            and proof["outcome"] == "exact_commit"
            and isinstance(held, list)
            and all(re.fullmatch(r"[1-9][0-9]{0,15}", key) for key in held)
            and held == sorted(set(held))
            and type(emitted) is int and type(staged) is int
            and 0 < emitted <= staged
            and staged == emitted + len(held) == artifact["staged_unique"]
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def interra_partial_child(child: Mapping[str, Any], *, result=None) -> bool:
    """Recognize only a verified mixed Interra partition as partial."""
    try:
        checkpoint = child["sources"]["interra-realty"]
        readback = checkpoint["readback"]
        proof = readback["interra_identity_proof"]
        return (
            interra_readback_matches(child, proof)
            and bool(proof["held_external_ids"])
            and readback["ok"] is True
            and readback["kind"] == "interra_identity_partial"
            and readback["whole_source_coverage"] is False
            and _exact_json_equal(readback["expected_staged_unique"], proof["emitted_count"])
            and (result is None or (
                result.get("qualification") == "qualified_partial_subset"
                and result.get("partial") is True
                and result.get("whole_source_coverage") is False
                and _exact_json_equal(result.get("emitted_count"), proof["emitted_count"])
                and _exact_json_equal(result.get("held_count"), len(proof["held_external_ids"]))
            ))
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def interra_ingest_settled(checkpoint: Mapping[str, Any]) -> bool:
    """Accept Interra's exit only after normal success or exact commit recovery."""
    ingest = checkpoint.get("ingest")
    if not isinstance(ingest, Mapping) or type(ingest.get("rc")) is not int:
        return False
    rc = ingest["rc"]
    if rc == 0:
        return True
    recovery = checkpoint.get("ingest_recovery")
    return (
        isinstance(recovery, Mapping)
        and ingest.get("recovered_from_exact_readback") is True
        and recovery.get("reason") == "settled_ingest_failure"
        and type(recovery.get("rc")) is int and recovery["rc"] == 0
        and type(recovery.get("subprocess_rc")) is int and recovery["subprocess_rc"] == rc
        and recovery.get("artifact_run_job_match_ok") is True
        and recovery.get("readback_ok") is True
        and recovery.get("outcome") in (None, "exact_commit")
        and recovery.get("replay_safe") is not True
    )


def buildout_observation_held_count(checkpoint, source, run_id):
    """Return the bound held count for an attempted pilot write."""
    try:
        ingest = checkpoint["ingest"]
        attempt = ingest["buildout_partial_attempt"]
        scope = ingest["buildout_observation"]["scope"]
        observation = ingest["buildout_observation_readback"]
        held = observation["held_external_ids"]
        count = observation["identity_held"]
        if (
            source in PILOT_SOURCES
            and re.fullmatch(r"[a-f0-9]{32}", attempt)
            and attempt == ingest["attempt_id"]
            and scope["source_key"] == observation["source"] == source
            and scope["generation_id"] == observation["generation"] == run_id
            and scope["artifact_sha256"] == observation["artifact_sha256"] == checkpoint["artifact"]["sha256"]
            and type(count) is int and count >= 0
            and isinstance(held, list)
            and all(isinstance(identity, str) and identity for identity in held)
            and len(set(held)) == len(held) == count
            and set(held) <= set(scope["staged_external_ids"])
            and type(observation["disappeared"]) is int and observation["disappeared"] >= 0
        ):
            return count
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def buildout_partition_matches(checkpoint, source, run_id, proof):
    """Accept only the complementary staged, emitted and held exact sets."""
    try:
        ingest = checkpoint["ingest"]
        artifact = checkpoint["artifact"]
        scope = ingest["buildout_observation"]["scope"]
        observation = ingest["buildout_observation_readback"]
        held, emitted = proof["held_external_ids"], proof["emitted_external_ids"]
        staged = scope["staged_external_ids"]
        sale, lease, both = (proof[key] for key in ("sale_count", "lease_count", "both_count"))
        return (
            source in PILOT_SOURCES
            and proof["schema"] == "buildout-partition-v1"
            and proof["outcome"] == "exact_commit"
            and proof["whole_source_coverage"] is False
            and proof["source_key"] == scope["source_key"] == observation["source"] == source
            and proof["generation_id"] == scope["generation_id"] == observation["generation"] == run_id
            and proof["artifact_sha256"] == artifact["sha256"] == scope["artifact_sha256"] == observation["artifact_sha256"]
            and proof["database_target_sha256"] == scope["database_target_sha256"]
            and proof["collector_git_sha"] == scope["collector_git_sha"]
            and proof["attempt_id"] == ingest["buildout_partial_attempt"] == ingest["attempt_id"]
            and proof["job_id"] == ingest["buildout_partial_job_id"]
            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", proof["job_id"])
            and all(re.fullmatch(rf"[a-f0-9]{{{width}}}", proof[key])
                    for key, width in (("attempt_id", 32), ("artifact_sha256", 64),
                                       ("database_target_sha256", 64), ("collector_git_sha", 40)))
            and _exact_json_equal(proof, ingest["buildout_partial_readback"])
            and all(isinstance(ids, list) and ids
                    and all(isinstance(identity, str) and identity for identity in ids)
                    and len(set(ids)) == len(ids) for ids in (held, emitted, staged))
            and set(held).isdisjoint(emitted)
            and set(held) | set(emitted) == set(staged)
            and set(held) == set(observation["held_external_ids"])
            and observation["disappeared"] == 0
            and all(type(proof[key]) is int for key in ("held_count", "emitted_count", "staged_count"))
            and len(held) == proof["held_count"] == buildout_observation_held_count(checkpoint, source, run_id)
            and len(emitted) == proof["emitted_count"]
            and len(staged) == proof["staged_count"] == artifact["staged_unique"]
            and all(type(count) is int and 0 <= count <= len(emitted) for count in (sale, lease, both))
            and both <= min(sale, lease) and sale + lease - both == len(emitted)
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def buildout_partial_child(child, source):
    """Keep the held Buildout scope distinct from a complete inventory."""
    try:
        checkpoint = child["sources"][source]
        readback = checkpoint["readback"]
        proof = readback["buildout_partition_proof"]
        config = child["config"]
        return (
            config.get("pipeline") is True
            and config.get("additive") is True
            and config.get("mark_missing") is False
            and config.get("status_activation") is False
            and config.get("transactions") == ["sale", "lease"]
            and source in config.get("sources", ())
            and checkpoint.get("state") == "ingested"
            and readback["ok"] is True
            and readback["kind"] == "buildout_identity_partial"
            and readback["whole_source_coverage"] is False
            and readback["expected_staged_unique"] == proof["emitted_count"]
            and readback["generation_id"] == child["run_id"]
            and child["collector_git_sha"] == proof["collector_git_sha"]
            and child["preflight"]["database_target"]["value"] == proof["database_target_sha256"]
            and buildout_partition_matches(checkpoint, source, child["run_id"], proof)
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _matthews_receipt_warnings_valid(warnings: Any) -> bool:
    if not isinstance(warnings, list) or len(warnings) > 2:
        return False
    seen = set()
    for item in warnings:
        if (not isinstance(item, dict)
                or set(item) != {"transaction", "reason", "reported", "verified"}
                or item.get("transaction") not in ("sale", "lease")
                or item.get("transaction") in seen
                or item.get("reason") != "held_receipt_counts_unverified"):
            return False
        seen.add(item["transaction"])
        for key in ("reported", "verified"):
            value = item.get(key)
            if not isinstance(value, list) or len(value) != 3 or any(type(x) is not int or x < 0 for x in value):
                return False
        if item["reported"] == item["verified"] or not sum(item["verified"]):
            return False
    return True


def matthews_partial_child(child: Mapping[str, Any]) -> bool:
    """Recognize only a bound Matthews existing-parent partial."""
    try:
        source = child["sources"]["matthews"]
        artifact, gate = source["artifact"], source["gate"]
        binding = gate["current_inventory_proof"]
        attempt = source["attempts"][-1]
        candidate = attempt["matthews_partial_candidate"]
        return (artifact.get("matthews_partial") is True
                and isinstance(child.get("run_id"), str) and bool(child["run_id"])
                and isinstance(child.get("collector_git_sha"), str)
                and re.fullmatch(r"[a-f0-9]{40}", child["collector_git_sha"])
                and gate.get("verdict") == "ok_additive_verified_subset" and gate.get("mark_missing_safe") is False
                and gate.get("admission_scope") == "matthews_existing_parent_partial_v1"
                and binding.get("schema") == "matthews-existing-parent-partial-v1"
                and binding.get("scope") == "matthews_existing_parent_partial_v1"
                and binding.get("source_key") == "matthews" and binding.get("whole_source_coverage") is False
                and binding.get("artifact_sha256") == artifact.get("sha256") == candidate.get("gate_sha256")
                and binding.get("candidate_sha256") == candidate.get("sha256")
                and binding.get("source_artifact_sha256") == candidate.get("original_sha256") == attempt.get("rejected_artifact_sha256")
                and all(isinstance(binding.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", binding[key])
                        for key in ("artifact_sha256", "candidate_sha256", "source_artifact_sha256", "database_target_sha256"))
                and binding.get("generation_id") == child["run_id"]
                and binding.get("producer_sha") == child["collector_git_sha"]
                and binding.get("database_target_sha256") == child["preflight"]["database_target"]["value"]
                and type(binding.get("candidate_count")) is int and binding["candidate_count"] > 0
                and binding["candidate_count"] == candidate.get("candidate_count") == artifact.get("staged_unique")
                and type(binding.get("source_held_count")) is int and binding["source_held_count"] >= 0
                and binding["source_held_count"] == candidate.get("held_count")
                and _matthews_receipt_warnings_valid(binding.get("receipt_warnings", []))
                and _exact_json_equal(binding.get("receipt_warnings", []), candidate.get("receipt_warnings", []))
                and isinstance(source.get("subset_ingest_attempt_id"), str)
                and re.fullmatch(r"[a-f0-9]{32}", source["subset_ingest_attempt_id"]) is not None)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return False


def franklin_partial_child(child: Mapping[str, Any]) -> bool:
    """Recognize only a target-bound Franklin partial with unresolved coverage."""
    try:
        source = child["sources"]["franklin-street"]
        artifact, gate = source["artifact"], source["gate"]
        binding = gate["current_inventory_proof"]
        if not isinstance(binding, Mapping) or not isinstance(binding.get("identity_uncertainty"), Mapping):
            return False
        return (isinstance(child.get("collector_git_sha"), str)
                and re.fullmatch(r"[0-9a-f]{40}", child["collector_git_sha"]) is not None
                and isinstance(child.get("run_id"), str) and bool(child["run_id"])
                and all(isinstance(binding.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", binding[key]) is not None
                        for key in ("artifact_sha256", "source_artifact_sha256", "database_target_sha256", "staged_sha256"))
                and artifact.get("franklin_partial") is True
                and gate.get("verdict") == "ok_additive_verified_subset"
                and gate.get("mark_missing_safe") is False
                and gate.get("admission_scope") == "franklin_site_partial_v1"
                and binding.get("schema") == "franklin-site-partial-v1"
                and binding.get("scope") == "franklin_site_partial_v1"
                and binding.get("source_key") == "franklin-street"
                and binding.get("whole_source_coverage") is False
                and binding.get("artifact_sha256") == artifact.get("sha256")
                and binding.get("source_artifact_sha256") == source["franklin_original"]["sha256"]
                and binding.get("generation_id") == child.get("run_id")
                and binding.get("collector_git_sha") == child.get("collector_git_sha")
                and binding.get("producer_sha") == child.get("collector_git_sha")
                and binding.get("database_target_sha256") == child["preflight"]["database_target"]["value"]
                and type(binding.get("held_count")) is int and binding["held_count"] >= 0
                and isinstance(binding.get("held"), list) and len(binding["held"]) == binding["held_count"]
                and type(binding.get("emitted_count")) is int and binding["emitted_count"] >= 0
                and type(binding.get("buildout_pending")) is int and binding["buildout_pending"] >= 0
                and type(binding.get("held_observations")) is int and binding["held_observations"] >= 0
                and binding.get("identity_uncertainty", {}).get("siteToBuildout") == "unresolved"
                and type(artifact.get("staged_unique")) is int
                and artifact["staged_unique"] == binding["emitted_count"] + binding["held_count"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def colliers_partial_child(child: Mapping[str, Any]) -> bool:
    """Recognize a source-bound partial window with settled cursor custody."""
    try:
        checkpoint = child["sources"]["colliers"]
        artifact, gate = checkpoint["artifact"], checkpoint["gate"]
        binding, settlement = gate["current_inventory_proof"], checkpoint["partial_cursor_settlement"]
        held, history = binding["held"], binding["history_holds"]
        attempt = checkpoint["subset_ingest_attempt_id"]
        window_index = (checkpoint.get("colliers_partial_worker") or {}).get("window_index", 1)
        return (type(window_index) is int and window_index >= 1
                and child["config"].get("pipeline") is True
                and isinstance(child.get("run_id"), str) and bool(child["run_id"])
                and isinstance(child.get("started_at"), str) and bool(child["started_at"])
                and isinstance(child.get("collector_git_sha"), str)
                and re.fullmatch(r"[a-f0-9]{40}", child["collector_git_sha"])
                and artifact.get("colliers_partial") is True
                and gate.get("verdict") == "ok_additive_verified_subset"
                and gate.get("mark_missing_safe") is False
                and gate.get("admission_scope") == "colliers_partial_window_v1"
                and binding.get("schema") == "colliers-partial-window-v1"
                and binding.get("scope") == "colliers_partial_window_v1"
                and binding.get("source_key") == "colliers"
                and binding.get("original_source_outcome") == "source_error"
                and binding.get("whole_source_coverage") is False
                and binding.get("artifact_sha256") == artifact.get("sha256")
                and binding.get("generation_id") == child.get("run_id")
                and binding.get("generation_started_at") == child.get("started_at")
                and binding.get("producer_sha") == child.get("collector_git_sha")
                and binding.get("database_target_sha256") == child["preflight"]["database_target"]["value"]
                and all(isinstance(binding.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", binding[key])
                        for key in ("artifact_sha256", "database_target_sha256", "staged_sha256",
                                    "evidence_sha256", "source_sha256", "source_main_sha256", "preimage_sha256"))
                and type(binding.get("attempt")) is int and binding["attempt"] > 0
                and artifact.get("path") == (f"colliers-partial/window-{binding['attempt']}"
                    + ("" if window_index == 1 else f"-{window_index}") + "-artifact.json")
                and isinstance(attempt, str) and re.fullmatch(r"[a-f0-9]{32}", attempt)
                and isinstance(held, list) and all(isinstance(value, str) and value for value in held)
                and len(held) == len(set(held)) and isinstance(history, dict)
                and all(isinstance(key, str) and key and isinstance(value, str) and value for key, value in history.items())
                and not set(held) & set(history)
                and type(binding.get("held_count")) is int and binding["held_count"] == len(held) + len(history)
                and type(binding.get("emitted_count")) is int and binding["emitted_count"] >= 0
                and type(artifact.get("staged_unique")) is int and artifact["staged_unique"] > 0
                and artifact["staged_unique"] == binding["emitted_count"] + binding["held_count"]
                and type(binding.get("cursor")) is int and binding["cursor"] > 0
                and type(binding.get("next_cursor")) is int and binding["next_cursor"] > 0
                and settlement.get("state") == "settled" and settlement.get("attempt_id") == attempt
                and settlement.get("artifact_sha256") == artifact.get("sha256")
                and settlement.get("cursor") == binding["cursor"] and settlement.get("next_cursor") == binding["next_cursor"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def lyon_partial_child(child: Mapping[str, Any]) -> bool:
    """Recognize only the source-bound Lyon search partial and its DB partition."""
    try:
        checkpoint = child["sources"]["lyon-stahl"]
        artifact, gate = checkpoint["artifact"], checkpoint["gate"]
        binding, worker, probe = gate["current_inventory_proof"], checkpoint["lyon_partial_worker"], checkpoint["lyon_identity_probe"]
        held, attempt = binding["held"], checkpoint["subset_ingest_attempt_id"]
        return (child["config"].get("pipeline") is True
                and isinstance(child.get("run_id"), str) and bool(child["run_id"])
                and isinstance(child.get("started_at"), str) and bool(child["started_at"])
                and isinstance(child.get("collector_git_sha"), str)
                and re.fullmatch(r"[a-f0-9]{40}", child["collector_git_sha"])
                and artifact.get("lyon_partial") is True and gate.get("verdict") == "ok_additive_verified_subset"
                and gate.get("mark_missing_safe") is False and gate.get("admission_scope") == "lyon_partial_search_v1"
                and binding.get("schema") == "lyon-search-partial-v1" and binding.get("scope") == "lyon_partial_search_v1"
                and binding.get("source_key") == "lyon-stahl" and binding.get("original_source_outcome") == "source_error"
                and binding.get("whole_source_coverage") is False
                and binding.get("artifact_sha256") == artifact.get("sha256") == worker.get("sha256") == probe.get("artifact_sha256")
                and binding.get("generation_id") == child.get("run_id") == probe.get("generation_id")
                and binding.get("generation_started_at") == child.get("started_at")
                and binding.get("producer_sha") == child.get("collector_git_sha") == probe.get("producer_sha")
                and binding.get("database_target_sha256") == child["preflight"]["database_target"]["value"] == probe.get("database_target_sha256")
                and binding.get("staged_sha256") == probe.get("staged_sha256")
                and binding.get("preimage_sha256") == probe.get("preimage_sha256")
                and all(isinstance(binding.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", binding[key])
                        for key in ("artifact_sha256", "database_target_sha256", "staged_sha256", "source_sha256", "source_main_sha256", "preimage_sha256"))
                and type(binding.get("attempt")) is int and binding["attempt"] > 0
                and artifact.get("path") == f"lyon-stahl-partial/candidate-{binding['attempt']}.json"
                and worker.get("state") == "settled" and worker.get("attempt") == binding["attempt"]
                and isinstance(attempt, str) and re.fullmatch(r"[a-f0-9]{32}", attempt)
                and isinstance(held, list) and all(isinstance(value, str) and value for value in held)
                and held == sorted(set(held)) and _exact_json_equal(held, probe.get("held"))
                and type(binding.get("held_count")) is int and binding["held_count"] >= len(held)
                and type(binding.get("emitted_count")) is int and binding["emitted_count"] >= 0
                and type(artifact.get("staged_unique")) is int and artifact["staged_unique"] > 0
                and artifact["staged_unique"] == binding["emitted_count"] + len(held))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False



def partial_member_report_matches(report: dict, checkpoint: dict, source: str, run_id: str) -> bool | None:
    """Return None when this source-specific partial proof does not apply."""
    artifact = checkpoint["artifact"]
    readback = checkpoint["readback"]
    if source == "matthews" and artifact.get("matthews_partial") is True:
        binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
        observed = report.get("matthews_partial_readback")
        return (isinstance(observed, dict) and _exact_json_equal(observed, readback.get("observation"))
                and readback.get("ok") is True and readback.get("kind") == "matthews_existing_parent_partial"
                and readback.get("whole_source_coverage") is False and observed.get("whole_source_coverage") is False
                and all(type(observed.get(key)) is int and observed[key] == 1 for key in
                        ("occupied_jobs", "matching_jobs", "verified_jobs"))
                and observed.get("generation_id") == binding.get("generation_id") == run_id
                and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                and type(observed.get("candidate_count")) is int and observed["candidate_count"] == binding.get("candidate_count")
                and type(observed.get("source_held_count")) is int and observed["source_held_count"] == binding.get("source_held_count"))
    if source == "franklin-street" and artifact.get("franklin_partial") is True:
        binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
        observed = report.get("franklin_partial_readback")
        return (isinstance(observed, dict) and _exact_json_equal(observed, readback.get("observation"))
                and readback.get("ok") is True and readback.get("kind") == "franklin_site_partial"
                and readback.get("whole_source_coverage") is False
                and observed.get("ok") is True and observed.get("invalid") == []
                and type(observed.get("matching_jobs")) is int and observed["matching_jobs"] == 1
                and observed.get("generation_id") == binding.get("generation_id") == run_id
                and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                and isinstance(checkpoint.get("subset_ingest_attempt_id"), str)
                and re.fullmatch(r"[0-9a-f]{32}", checkpoint["subset_ingest_attempt_id"]) is not None
                and observed.get("attempt_id") == checkpoint["subset_ingest_attempt_id"]
                and observed.get("staged_sha256") == binding.get("staged_sha256")
                and _exact_json_equal(observed.get("held"), binding.get("held"))
                and type(observed.get("expected")) is int and observed["expected"] == binding.get("emitted_count"))
    if source == "lyon-stahl" and artifact.get("lyon_partial") is True:
        binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
        observed = report.get("lyon_partial_readback")
        return (isinstance(observed, dict) and _exact_json_equal(observed, readback.get("observation"))
                and readback.get("ok") is True and readback.get("kind") == "lyon_partial_search"
                and readback.get("whole_source_coverage") is False
                and observed.get("ok") is True and observed.get("outcome") == "exact_commit"
                and observed.get("generation_id") == binding.get("generation_id") == run_id
                and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                and observed.get("staged_sha256") == binding.get("staged_sha256")
                and _exact_json_equal(observed.get("held"), binding.get("held"))
                and type(observed.get("expected")) is int and observed["expected"] == binding.get("emitted_count")
                and observed.get("child_collections_verified") is True)
    if source == "colliers" and artifact.get("colliers_partial") is True:
        binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
        observed = report.get("colliers_partial_readback")
        return (isinstance(observed, dict) and _exact_json_equal(observed, readback.get("observation"))
                and readback.get("ok") is True and readback.get("kind") == "colliers_partial_window"
                and readback.get("whole_source_coverage") is False
                and observed.get("ok") is True and observed.get("outcome") == "exact_commit"
                and observed.get("generation_id") == binding.get("generation_id") == run_id
                and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                and observed.get("staged_sha256") == binding.get("staged_sha256")
                and _exact_json_equal(observed.get("held"), binding.get("held"))
                and _exact_json_equal(observed.get("history_holds"), binding.get("history_holds"))
                and type(observed.get("expected")) is int and observed["expected"] == binding.get("emitted_count")
                and observed.get("child_collections_verified") is False)
    return None
