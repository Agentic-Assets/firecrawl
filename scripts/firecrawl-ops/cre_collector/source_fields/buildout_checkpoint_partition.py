"""Bind the Buildout partition writer to an admitted pipeline checkpoint."""

import hashlib
import json
import os
import re
from pathlib import Path

from source_fields.buildout_partial_receipt import PILOT_SOURCES


def selected(manifest, source):
    config = manifest["config"]
    return (
        source in PILOT_SOURCES
        and config.get("pipeline") is True
        and source in config.get("sources", ())
        and config.get("additive") is True
        and config.get("mark_missing") is False
        and config.get("status_activation") is False
        and config.get("transactions") == ["sale", "lease"]
    )


def require_active_ingest(args, scope):
    """Verify the live attempt and the coordinator's inherited writer descriptors."""
    from cre_checkpoint_refresh import canonical_shared_lock_dir, git_identity
    from cre_code_handoff_git import read_file
    from cre_tier_dispatch import verify_inherited_lock
    from source_fields.buildout_partial_receipt import partition_job_id, prepare_expected_bindings

    attempt = args.checkpoint_ingest_attempt
    allowed = {
        "inputs", "env_file", "checkpoint_buildout_partition",
        "checkpoint_buildout_observation", "checkpoint_buildout_observation_sha256",
        "checkpoint_ingest_attempt", "expected_db_target_sha256",
        "require_strict_freshness", "mark_missing_floor", "skip_post_commit_summary",
    }
    if (not re.fullmatch(r"[a-f0-9]{32}", attempt or "") or not args.require_strict_freshness
            or any(value for name, value in vars(args).items() if name not in allowed)):
        raise ValueError("Buildout partition attempt is unbound")
    verify_inherited_lock(allow_recovery_required=True, require_direct_parent=True)
    artifact = Path(args.inputs[0])
    run_dir = artifact.parent.parent
    source = scope["source_key"]
    claim = Path(args.checkpoint_buildout_observation)
    if (artifact.resolve(strict=True) != artifact
            or artifact != run_dir / "sources" / f"{source}.json"
            or claim.resolve(strict=True) != claim
            or claim != run_dir / "observations" / f"{source}-binding.json"):
        raise ValueError("Buildout partition checkpoint path differs")
    manifest = json.loads(read_file(run_dir / "manifest.json"))
    checkpoint = manifest["sources"][source]
    ingest = checkpoint["ingest"]
    observation = ingest["buildout_observation"]
    sha, dirty = git_identity()
    raw_artifact = read_file(artifact)
    if (not selected(manifest, source)
            or run_dir.name != manifest["run_id"] or manifest["run_id"] != scope["generation_id"]
            or manifest["preflight"]["shared_lock"] != str(canonical_shared_lock_dir())
            or manifest["preflight"]["database_target"] != {
                "algorithm": "sha256", "value": args.expected_db_target_sha256,
            }
            or scope["database_target_sha256"] != args.expected_db_target_sha256
            or sha != manifest["collector_git_sha"] or sha != scope["collector_git_sha"]
            or dirty is not False or manifest["collector_git_dirty"] is not False
            or checkpoint["state"] != "ingesting" or ingest["rc"] is not None
            or ingest["attempt_id"] != attempt or ingest.get("buildout_partial_attempt") != attempt
            or ingest.get("buildout_partial_job_id") != partition_job_id(scope, attempt)
            or observation["scope"] != scope
            or observation["path"] != str(claim.relative_to(run_dir))
            or observation["sha256"] != args.checkpoint_buildout_observation_sha256
            or observation["sha256"] != hashlib.sha256(read_file(claim)).hexdigest()
            or checkpoint["artifact"]["path"] != str(artifact.relative_to(run_dir))
            or checkpoint["artifact"]["sha256"] != scope["artifact_sha256"]
            or scope["artifact_sha256"] != hashlib.sha256(raw_artifact).hexdigest()):
        raise ValueError("Buildout live partition binding differs")
    verified_scope, _ = prepare_expected_bindings(
        raw_artifact, manifest, source, producer_sha=sha,
        target_sha=scope["database_target_sha256"],
    )
    if verified_scope != scope:
        raise ValueError("Buildout staged identities differ from the observation scope")
    return tuple(int(os.environ[name]) for name in (
        "CRE_TIER_LOCK_AUTHORITY_FD", "CRE_TIER_LOCK_SYNC_FD"
    ))


def write_outcome_unresolved(run_dir, manifest):
    """Hold the writer fence when an attempted partition cannot be reconciled."""
    from recovery.atomic_ingest_rollback import verified_rollback
    from reporting.partial_qualification import buildout_observation_held_count, buildout_partial_child

    for source in PILOT_SOURCES:
        checkpoint = manifest.get("sources", {}).get(source, {})
        ingest = checkpoint.get("ingest") or {}
        if not ingest.get("buildout_partial_attempt"):
            continue
        readback = checkpoint.get("readback") or {}
        if checkpoint.get("state") == "ingested" and readback.get("ok") is True:
            if buildout_observation_held_count(checkpoint, source, manifest["run_id"]) == 0:
                continue
            if buildout_partial_child(manifest, source):
                continue
        if checkpoint.get("state") == "settled_ingest_failed" and verified_rollback(run_dir, manifest, source):
            continue
        return True
    return False
