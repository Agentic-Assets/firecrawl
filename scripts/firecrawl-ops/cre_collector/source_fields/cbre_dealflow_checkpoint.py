"""Bind the Deal Flow preservation-only transaction to a guarded checkpoint."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

from source_fields.cbre_dealflow_shortfall import SCOPE, SOURCE, VERDICT, admit
from source_fields.cbre_dealflow_shortfall_sql import build_positive_sql, exact_readback_sql, qualify_readback

CLAIMS = "dealflow_shortfall_claims"
REPORT_KEY = "dealflow_shortfall_readback"


def ingest_context(artifact, envelope, *, code_sha, dirty, target, attempt):
    """Recompute both admissions from the exact source bytes and reports."""
    if (not isinstance(envelope, dict)
            or set(envelope) != {"manifest", "source_report", "aggregate_report", "binding", "attempt_id"}
            or not isinstance(attempt, str) or not re.fullmatch(r"[a-f0-9]{32}", attempt)
            or envelope["attempt_id"] != attempt):
        raise ValueError("Deal Flow partial claims differ")
    manifest = copy.deepcopy(envelope["manifest"])
    checkpoint = manifest["sources"][SOURCE]
    binding = envelope["binding"]
    gate = checkpoint["gate"]
    if (checkpoint["artifact"].get("dealflow_shortfall") is not True
            or checkpoint.get("subset_ingest_attempt_id") != attempt
            or binding.get("database_target_sha256") != target
            or gate.get("current_inventory_proof") != binding or gate.get("raw_verdict") != "hold"
            or gate.get("admission_scope") != SCOPE or gate.get("verdict") != VERDICT):
        raise ValueError("Deal Flow partial checkpoint binding differs")
    for phase in ("source", "aggregate"):
        report = copy.deepcopy(envelope[f"{phase}_report"])
        if report["per_source"][SOURCE].get("current_inventory_proof") != binding:
            raise ValueError("Deal Flow sealed gate claim differs")
        projection = admit(artifact, manifest, report, producer_sha=code_sha, dirty=dirty, phase=phase)
        if projection["binding"] != binding:
            raise ValueError("Deal Flow source proof changed")
    return projection


def run_ingest(args):
    """Dry-run or execute only as the exact coordinator's direct child."""
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import (_status_activation_enabled, assert_expected_database_target,
                            find_psql, load_db_url, psql_connection_args, psql_connection_env)
    from nai_partial.admission import _require_active_checkpoint
    from source_evidence.automatic import _read_private

    allowed = {"inputs", "env_file", "dry_run", "keep_artifacts", CLAIMS, "checkpoint_ingest_attempt",
               "expected_db_target_sha256", "require_strict_freshness", "mark_missing_floor", "skip_post_commit_summary"}
    if (len(args.inputs) != 1 or not args.require_strict_freshness
            or _status_activation_enabled(args.activate_status) or not args.expected_db_target_sha256
            or not args.checkpoint_ingest_attempt or any(value for key, value in vars(args).items() if key not in allowed)
            or bool(args.keep_artifacts) != args.dry_run):
        raise ValueError("unbound Deal Flow partial ingest")
    maximum = 64 * 1024 * 1024
    raw = _read_private(Path(args.dealflow_shortfall_claims), maximum)
    if len(raw) > maximum:
        raise ValueError("Deal Flow claims exceed custody limit")
    envelope = json.loads(raw)

    def context():
        descriptors = _require_active_checkpoint(args, raw, envelope, source_key=SOURCE, claims_key=CLAIMS)
        sha, dirty = git_identity()
        projection = ingest_context(Path(args.inputs[0]), envelope, code_sha=sha, dirty=dirty,
                                    target=args.expected_db_target_sha256, attempt=args.checkpoint_ingest_attempt)
        if _read_private(Path(args.dealflow_shortfall_claims), maximum) != raw:
            raise ValueError("Deal Flow claims bytes changed")
        return descriptors, projection

    descriptors, projection = context()
    sql = build_positive_sql(projection, args.checkpoint_ingest_attempt)
    if args.dry_run:
        output = Path(args.keep_artifacts)
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = output.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("Deal Flow dry-run output directory is not private")
        descriptor = os.open(output / "ingest.sql", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(sql)
            file.flush()
            os.fsync(file.fileno())
        return
    db_url, _ = load_db_url(args.env_file)
    assert_expected_database_target(db_url, args.expected_db_target_sha256)
    if context() != (descriptors, projection):
        raise ValueError("Deal Flow write proof changed before dispatch")
    proc = subprocess.run([find_psql(), *psql_connection_args(db_url), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                          input=sql, text=True, env=psql_connection_env(db_url), stdout=sys.stdout,
                          stderr=sys.stderr, check=False, pass_fds=descriptors)
    if proc.returncode:
        raise RuntimeError("Deal Flow partial ingest outcome requires reconciliation")
    current, _ = load_db_url(args.env_file)
    assert_expected_database_target(current, args.expected_db_target_sha256)
    if context() != (descriptors, projection):
        raise ValueError("Deal Flow write proof changed during dispatch")


def run_readback(run_dir, manifest, env_file, *, allow_exact_rollback=False):
    """Use the exact transaction witness on the same target, under the lifecycle lock."""
    from cre_checkpoint_refresh import git_identity, manifest_database_target_sha256, subset_ingest_arguments
    from cre_ingest import assert_expected_database_target, find_psql, lifecycle_transaction_lock_sql, load_db_url
    from cre_validate import PIN_STRING_LITERALS, _run_psql_script, parse_tsv
    from source_evidence.automatic import _read_private

    arguments = subset_ingest_arguments(run_dir, manifest, SOURCE)
    if len(arguments) < 2:
        raise ValueError("Deal Flow source and aggregate claims are missing")
    maximum = 64 * 1024 * 1024
    path = Path(arguments[1])
    raw = _read_private(path, maximum)
    if len(raw) > maximum:
        raise ValueError("Deal Flow claims exceed custody limit")
    envelope = json.loads(raw)
    checkpoint = manifest["sources"][SOURCE]
    attempt = checkpoint["subset_ingest_attempt_id"]
    target = manifest_database_target_sha256(manifest)
    artifact = run_dir / checkpoint["artifact"]["path"]

    def context():
        sha, dirty = git_identity()
        if (_read_private(path, maximum) != raw or subset_ingest_arguments(run_dir, manifest, SOURCE) != arguments
                or (checkpoint.get("gate") or {}).get("current_inventory_proof") != envelope["binding"]):
            raise ValueError("Deal Flow partial readback claims changed")
        return ingest_context(artifact, envelope, code_sha=sha, dirty=dirty, target=target, attempt=attempt)

    projection = context()
    db_url, _ = load_db_url(env_file)
    assert_expected_database_target(db_url, target)
    lock_statement = lifecycle_transaction_lock_sql().replace("SELECT ", "PERFORM ", 1)
    sql = ("BEGIN TRANSACTION READ ONLY;\n" + PIN_STRING_LITERALS + "\n"
           + "DO $$ BEGIN " + lock_statement + " END $$;\n" + exact_readback_sql(projection, attempt) + ";\nROLLBACK;\n")
    result = _run_psql_script(find_psql(), db_url, sql, timeout=60)
    if result.returncode:
        raise RuntimeError("Deal Flow partial readback query failed")
    current, _ = load_db_url(env_file)
    assert_expected_database_target(current, target)
    if context() != projection:
        raise ValueError("Deal Flow proof changed during readback")
    rows = parse_tsv(result.stdout)
    binding = projection["binding"]
    common = {"kind": SCOPE, "artifact_sha256": binding["artifact_sha256"], "generation_id": binding["generation_id"],
              "database_target_sha256": target, "attempt_id": attempt, "whole_source_coverage": False}
    if allow_exact_rollback and len(rows) == 1 and rows[0].get("attempted_job") == rows[0].get("generation_rows") == "0":
        return {**common, "ok": False, "outcome": "exact_rollback"}
    observed = qualify_readback(rows, projection)
    if int(rows[0]["attempted_job"]) != 1 or int(rows[0]["generation_rows"]) != observed["emitted"]:
        raise ValueError("Deal Flow whole generation footprint differs")
    return {**common, **observed, "ok": True, "outcome": "exact_commit",
            "provisional_held": binding["provisional_count"]}


def matches_observation(checkpoint, generation, observed):
    artifact, gate = checkpoint.get("artifact") or {}, checkpoint.get("gate") or {}
    binding = gate.get("current_inventory_proof") or {}
    if (not isinstance(observed, dict) or observed.get("ok") is not True or observed.get("outcome") != "exact_commit"
            or observed.get("kind") != SCOPE or observed.get("whole_source_coverage") is not False
            or gate.get("raw_verdict") != "hold" or gate.get("admission_scope") != SCOPE or gate.get("verdict") != VERDICT
            or artifact.get("dealflow_shortfall") is not True or binding.get("schema") != SCOPE
            or observed.get("artifact_sha256") != binding.get("artifact_sha256")
            or observed.get("artifact_sha256") != artifact.get("sha256")
            or observed.get("generation_id") != binding.get("generation_id") or observed.get("generation_id") != generation
            or observed.get("database_target_sha256") != binding.get("database_target_sha256")
            or observed.get("attempt_id") != checkpoint.get("subset_ingest_attempt_id")
            or not re.fullmatch(r"[a-f0-9]{32}", observed.get("attempt_id") or "")):
        return False
    keys = ("expected", "emitted", "held", "provisional_held", "sale", "lease", "both", "inserted")
    if any(type(observed.get(key)) is not int for key in keys):
        return False
    expected, emitted, held, provisional, sale, lease, both, inserted = (observed[key] for key in keys)
    return (expected == artifact.get("staged_unique") == binding.get("canonical_count")
            and provisional == binding.get("provisional_count") and provisional >= 0
            and 0 < emitted <= expected and 0 <= inserted <= emitted and held == expected - emitted
            and 0 <= both <= min(sale, lease) and sale + lease - both == emitted)


def qualified_summary(checkpoint, generation, *, result=None):
    readback = checkpoint.get("readback") or {}
    observed = readback.get("observation")
    if readback.get("ok") is not True or not matches_observation(checkpoint, generation, observed):
        return None
    fields = {"qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
              "emitted_count": observed["emitted"], "held_count": observed["held"] + observed["provisional_held"]}
    if result is not None and any(type(result.get(key)) is not type(value) or result[key] != value
                                  for key, value in fields.items()):
        return None
    return fields


def verify_rollback(run_dir, manifest):
    """Requalify the coordinator's sealed zero-write proof after a settled error."""
    from cre_checkpoint_refresh import manifest_database_target_sha256, subset_ingest_arguments
    from source_evidence.automatic import _read_private

    try:
        checkpoint = manifest["sources"][SOURCE]
        recovery, ingest = checkpoint["ingest_recovery"], checkpoint["ingest"]
        relative = f"recovery/{SOURCE}-shortfall-settlement.json"
        if (checkpoint["state"] != "settled_ingest_failed" or recovery.get("validation_path") != relative
                or recovery.get("reason") != "settled_ingest_failure" or recovery.get("outcome") != "exact_rollback"
                or recovery.get("replay_safe") is not True or type(ingest.get("rc")) is not int
                or ingest["rc"] == 0 or ingest["rc"] != recovery.get("subprocess_rc")
                or not ingest.get("finished_at") or ingest.get("attempt_id") != checkpoint.get("subset_ingest_attempt_id")
                or not subset_ingest_arguments(run_dir, manifest, SOURCE)):
            return False
        raw = _read_private(run_dir / relative, 16384)
        if len(raw) > 16384 or hashlib.sha256(raw).hexdigest() != recovery.get("validation_sha256"):
            return False
        report = json.loads(raw)
        return report == {"kind": SCOPE, "artifact_sha256": checkpoint["artifact"]["sha256"],
            "generation_id": manifest["run_id"], "database_target_sha256": manifest_database_target_sha256(manifest),
            "attempt_id": ingest["attempt_id"], "whole_source_coverage": False, "ok": False, "outcome": "exact_rollback"}
    except (KeyError, TypeError, OSError, ValueError, RuntimeError):
        return False
