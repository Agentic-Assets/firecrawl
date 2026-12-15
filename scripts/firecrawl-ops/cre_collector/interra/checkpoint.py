"""Bind Interra identity holds to its admitted additive checkpoint."""

import hashlib
import json
import os
import re
from pathlib import Path

from cre_current_inventory_admission import (
    SOURCE,
    VERDICT,
    admission_configuration,
    configuration,
    interra_artifact_binding,
    verify_interra_singleton_gate,
)

SCHEMA = "interra-identity-partial-v1"


def eligible(manifest, source):
    config = manifest["config"]
    pipeline = config.get("pipeline") is True
    # A configured pipeline candidate must prove its unit before it writes.
    # Do not route an explicitly admitted candidate through ordinary ingest if
    # the unit later turns out to be mixed or otherwise invalid.
    selected = (
        source in config.get("sources", ()) and "current_inventory_admissions" in config
        if pipeline else config.get("sources") == [SOURCE]
    )
    return (
        source == SOURCE
        and selected
        and config.get("transactions") == ["sale", "lease"]
        and config.get("additive") is True
        and config.get("mark_missing") is False
        and config.get("status_activation") is False
        and admission_configuration(config, SOURCE) == configuration(SOURCE)
    )


def _pipeline_unit(manifest, checkpoint, *, active):
    pipeline = manifest["pipeline"]
    ingest = checkpoint.get("ingest") or {}
    saved_id = ingest.get("interra_pipeline_unit_id")
    unit_id = pipeline.get("active_unit") if active else saved_id
    if not isinstance(unit_id, str) or not re.fullmatch(r"unit-[0-9]{4,6}", unit_id):
        raise ValueError("Interra pipeline unit ID differs")
    units = [unit for unit in pipeline["units"]
             if unit.get("unit_id") == unit_id or SOURCE in unit.get("sources", ())]
    if (len(units) != 1 or units[0].get("unit_id") != unit_id
            or units[0].get("sources") != [SOURCE]
            or units[0].get("candidate_sources") != [SOURCE]):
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


def _verify_pipeline_gate(artifact, manifest, official, record, relative):
    from cre_code_handoff_git import read_file

    if record.get("path") != relative or type(record.get("rc")) is not int or record["rc"] != 0:
        raise ValueError("Interra pipeline gate receipt differs")
    raw = read_file(artifact.parent.parent / relative)
    if hashlib.sha256(raw).hexdigest() != record.get("sha256"):
        raise ValueError("Interra pipeline gate bytes differ")
    return verify_interra_singleton_gate(artifact, manifest, json.loads(raw), official)


def ingest_binding(artifact, manifest, attempt_id, *, active=True):
    from cre_checkpoint_refresh import git_identity

    if not eligible(manifest, SOURCE) or not re.fullmatch(r"[a-f0-9]{32}", attempt_id or ""):
        raise ValueError("Interra hold scope or attempt differs")
    sha, dirty = git_identity()
    official = interra_artifact_binding(
        artifact, manifest, current_code_sha=sha, current_git_dirty=dirty
    )
    checkpoint = manifest["sources"][SOURCE]
    gate = checkpoint["gate"]
    pipeline = manifest["config"].get("pipeline") is True
    unit = _pipeline_unit(manifest, checkpoint, active=active) if pipeline else None
    aggregate = unit["aggregate_gate"] if pipeline else manifest["aggregate_gate"]
    if (gate.get("verdict") != VERDICT
            or gate.get("current_inventory_proof") != official
            or aggregate.get("rc") != 0
            or aggregate.get("non_ok_sources") != []
            or checkpoint["artifact"].get("staged_unique") != official["emitted_count"]):
        raise ValueError("Interra admitted artifact or gate differs")
    if pipeline:
        source_gate = _verify_pipeline_gate(artifact, manifest, official, gate, f"gates/{SOURCE}.json")
        if any(gate.get(key) != source_gate.get(key) for key in (
            "reason", "raw_verdict", "raw_reason", "admission_scope", "mark_missing_safe",
        )):
            raise ValueError("Interra source gate receipt differs from its report")
        _verify_pipeline_gate(
            artifact, manifest, official, aggregate, f"pipeline/{unit['unit_id']}/aggregate-gate.json",
        )
    return {
        "schema": SCHEMA,
        "generation_id": official["generation_id"],
        "artifact_sha256": official["artifact_sha256"],
        "database_target_sha256": official["database_target_sha256"],
        "attempt_id": attempt_id,
        "producer_sha": sha,
    }


def require_active_ingest(args):
    """Authorize only the direct live checkpoint child with inherited lock FDs."""
    from cre_checkpoint_refresh import canonical_shared_lock_dir
    from cre_code_handoff_git import read_file
    from cre_ingest import _status_activation_enabled
    from cre_tier_dispatch import verify_inherited_lock

    allowed = {
        "inputs", "env_file", "checkpoint_interra_identity_holds",
        "checkpoint_ingest_attempt", "expected_db_target_sha256",
        "require_strict_freshness", "mark_missing_floor", "skip_post_commit_summary",
    }
    if (len(args.inputs) != 1 or not args.require_strict_freshness
            or _status_activation_enabled(args.activate_status)
            or any(value for name, value in vars(args).items() if name not in allowed)):
        raise ValueError("Interra hold cannot change ingest scope")
    verify_inherited_lock(allow_recovery_required=True, require_direct_parent=True)
    artifact = Path(args.inputs[0])
    run_dir = artifact.parent.parent
    if (not artifact.is_absolute() or artifact.resolve(strict=True) != artifact
            or artifact != run_dir / "sources" / f"{SOURCE}.json"):
        raise ValueError("Interra checkpoint artifact path differs")
    manifest = json.loads(read_file(run_dir / "manifest.json"))
    checkpoint = manifest["sources"][SOURCE]
    ingest = checkpoint["ingest"]
    binding = ingest_binding(artifact, manifest, args.checkpoint_ingest_attempt)
    if (manifest["run_id"] != run_dir.name
            or manifest["preflight"]["shared_lock"] != str(canonical_shared_lock_dir())
            or checkpoint["artifact"]["path"] != str(artifact.relative_to(run_dir))
            or checkpoint["state"] != "ingesting"
            or ingest["rc"] is not None
            or ingest["attempt_id"] != args.checkpoint_ingest_attempt
            or binding != ingest["interra_identity_binding"]
            or binding["database_target_sha256"] != args.expected_db_target_sha256):
        raise ValueError("Interra active checkpoint binding differs")
    descriptors = tuple(int(os.environ[name]) for name in (
        "CRE_TIER_LOCK_AUTHORITY_FD", "CRE_TIER_LOCK_SYNC_FD"
    ))
    return binding, descriptors


def qualify_readback(observed, rows, binding):
    """Compare one read-only snapshot to the staged cohort and committed receipt."""
    from interra.identity_sql import MARKER, _job_identity

    expected = {row["external_id"]: row["source_url"] for row in rows}
    job = observed["job"]
    key, job_id = _job_identity(binding)
    held = observed["held"]
    emitted = observed["emitted"]
    held_ids = {row["external_id"] for row in held}
    emitted_ids = {row["external_id"] for row in emitted}
    if (job["job_id"] != job_id or job["artifact_run_key"] != key
            or observed["invalid_collisions"] is not False
            or observed["disappeared_events"] != 0
            or not emitted_ids or held_ids & emitted_ids
            or held_ids | emitted_ids != set(expected)
            or len(held_ids) != len(held) or len(emitted_ids) != len(emitted)
            or job["listings_scraped"] != len(expected)
            or job["listings_saved"] != len(emitted_ids)
            or any(expected[row["external_id"]] != row["source_url"] for row in [*held, *emitted])
            or any(row["native_id"] != row["external_id"] or row["transaction_type"] != "sale"
                   or row["source_matches"] is not True or row["index_matches"] is not True
                   for row in emitted)):
        raise ValueError("Interra commit does not match its exact listing and index partition")
    if held:
        if job["status"] != "partial" or job["notes"].count(MARKER) != 1:
            raise ValueError("Interra partial job receipt is missing or ambiguous")
        receipt = json.loads(job["notes"].split(MARKER, 1)[1])
        verified = [{name: row[name] for name in ("external_id", "source_url", "listing_id")}
                    for row in emitted]
        if (receipt["binding"] != binding or receipt["held"] != held
                or receipt["emitted"] != verified
                or not re.fullmatch(r"[a-f0-9]{64}", receipt["held_witness_sha256"])
                or receipt["held_witness_sha256"] != observed["held_witness_sha256"]
                or not 0 <= int(observed["snapshot_xmax"]) - int(receipt["witness_xid"]) < 2**31):
            raise ValueError("Interra held rows or exact commit binding changed")
    elif job["status"] != "completed" or MARKER in job["notes"]:
        raise ValueError("Interra clean job receipt differs")
    return {
        **binding,
        "outcome": "exact_commit",
        "staged_count": len(expected),
        "emitted_count": len(emitted),
        "held_external_ids": sorted(held_ids),
    }


def run_readback(run_dir, manifest, env_file):
    """Recheck artifact, target and exact stored generation without writing."""
    from cre_code_handoff_git import read_file
    from cre_ingest import (
        assert_expected_database_target,
        find_psql,
        load_db_url,
        strict_full_source_scope,
        to_row,
    )
    from interra.identity_sql import readback_sql
    from cre_validate import _run_psql_script, parse_tsv

    checkpoint = manifest["sources"][SOURCE]
    artifact = run_dir / "sources" / f"{SOURCE}.json"
    if checkpoint["artifact"]["path"] != str(artifact.relative_to(run_dir)):
        raise ValueError("Interra readback artifact path differs")
    ingest = checkpoint["ingest"]
    binding = ingest_binding(artifact, manifest, ingest["attempt_id"], active=False)
    if binding != ingest["interra_identity_binding"]:
        raise ValueError("Interra stored ingest binding differs")
    original = read_file(artifact)
    if hashlib.sha256(original).hexdigest() != binding["artifact_sha256"]:
        raise ValueError("Interra readback artifact digest differs")
    scope = strict_full_source_scope(json.loads(original), SOURCE)
    rows = [to_row(listing, {}, checkpoint["artifact"]["finished_at"])
            for listing in scope["listings"]]
    if not all(rows):
        raise ValueError("Interra artifact contains an unusable identity")
    target = binding["database_target_sha256"]
    db_url, _ = load_db_url(env_file)
    assert_expected_database_target(db_url, target)
    result = _run_psql_script(find_psql(), db_url, readback_sql(rows, binding), timeout=45)
    if result.returncode:
        raise ValueError("Interra readback query failed")
    payload = parse_tsv(result.stdout)
    if len(payload) != 1 or set(payload[0]) != {"result"}:
        raise ValueError("Interra readback returned unexpected rows")
    current_url, _ = load_db_url(env_file)
    assert_expected_database_target(current_url, target)
    if (read_file(artifact) != original
            or ingest_binding(artifact, manifest, ingest["attempt_id"], active=False) != binding):
        raise ValueError("Interra readback inputs changed")
    return qualify_readback(json.loads(payload[0]["result"]), rows, binding)


def write_outcome_unresolved(run_dir, manifest):
    """Retain the coordinator fence until an attempted write has exact evidence."""
    from recovery.atomic_ingest_rollback import verified_rollback
    from reporting.partial_qualification import interra_readback_matches

    checkpoint = manifest.get("sources", {}).get(SOURCE, {})
    if not (checkpoint.get("ingest") or {}).get("interra_identity_binding"):
        return False
    readback = checkpoint.get("readback") or {}
    if (checkpoint.get("state") == "ingested" and readback.get("ok") is True
            and interra_readback_matches(manifest, readback.get("interra_identity_proof"))):
        return False
    return not (
        checkpoint.get("state") == "settled_ingest_failed"
        and verified_rollback(run_dir, manifest, SOURCE)
    )
