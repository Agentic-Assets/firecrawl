"""Bind the Avison positive write to the existing guarded checkpoint owner."""

import copy
import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter
from pathlib import Path
from tempfile import mkdtemp

from source_evidence.automatic import _read_private

from avison.partition import (
    PRIVATE_LIMIT,
    SCHEMA,
    SCOPE,
    SOURCE,
    TENURES,
    VERDICT,
    encode,
    project,
    stage,
)
from avison.settled_rate_limit import read_capture

CLAIMS_KEY = "avison_positive_claims"


def _original(run_dir, manifest, attempt):
    if manifest["run_id"] != run_dir.name or manifest["sources"][SOURCE]["attempts"][-1] != attempt:
        raise ValueError("Avison attempt does not own the generation")
    path = run_dir / attempt["rejected_artifact"]
    if (path.parent != run_dir / "rejected" or path.parent.is_symlink()
            or path.resolve().parent != run_dir.resolve() / "rejected"):
        raise ValueError("Avison original path differs")
    return _read_private(path, PRIVATE_LIMIT)


def prepare(run_dir, manifest, attempt, *, producer):
    if producer != (manifest["collector_git_sha"], False):
        raise ValueError("Avison producer differs from run")
    raw = _original(run_dir, manifest, attempt)
    value = project(raw, manifest, attempt, spool=read_capture(run_dir, attempt, maximum=PRIVATE_LIMIT))
    rows = stage(value)
    encoded = encode(value)
    destination = run_dir / "sources" / "avison-young.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    info = destination.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Avison stage parent is unsafe")
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    return destination, {
        "path": str(destination.relative_to(run_dir)), "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded), "avison_positive": True,
        "original_sha256": value["sourceArtifactSha256"], "attempt_started_at": attempt["started_at"],
        **stats(value, rows),
    }


def stats(data, rows=None):
    rows = rows if rows is not None else stage(data)
    meta = data["runMeta"]
    return {
        "started_at": meta["startedAt"], "finished_at": meta["finishedAt"],
        "freshness_generation_id": meta["freshness"]["generationId"], "strict_freshness": False,
        "property_detail_freshness": True, "staged_unique": len(rows), "raw_listings": len(data["listings"]),
        "transactions": list(TENURES), "avison_positive": True, "original_sha256": data["sourceArtifactSha256"],
    }


def verify(artifact, manifest, *, code_sha, dirty):
    if dirty is not False or manifest.get("collector_git_sha") != code_sha:
        raise ValueError("Avison current producer differs")
    checkpoint = manifest["sources"][SOURCE]
    info = checkpoint["artifact"]
    if not info.get("avison_positive") or artifact != artifact.parent.parent / info["path"]:
        raise ValueError("Avison derived path or marker differs")
    run_dir = artifact.parent.parent
    attempt = checkpoint["attempts"][-1]
    raw = _original(run_dir, manifest, attempt)
    data = project(raw, manifest, attempt, spool=read_capture(run_dir, attempt, maximum=PRIVATE_LIMIT))
    stage_raw = _read_private(artifact, PRIVATE_LIMIT)
    if (len(stage_raw) != info["bytes"] or hashlib.sha256(stage_raw).hexdigest() != info["sha256"]
            or stage_raw != encode(data) or info.get("original_sha256") != data["sourceArtifactSha256"]):
        raise ValueError("Avison derived artifact differs from producer")
    rows = stage(data)
    if info["staged_unique"] != len(rows):
        raise ValueError("Avison staged member count differs")
    return data, rows


def admit(artifact, manifest, report, *, code_sha, dirty, phase):
    from cre_current_inventory_admission import validate_report_scope
    from cre_gate import count_artifacts

    if phase not in ("source", "aggregate"):
        raise ValueError("Avison gate phase differs")
    data, rows = verify(artifact, manifest, code_sha=code_sha, dirty=dirty)
    checkpoint = manifest["sources"][SOURCE]
    target = manifest["preflight"]["database_target"]
    if target.get("algorithm") != "sha256" or not re.fullmatch(r"[a-f0-9]{64}", target.get("value", "")):
        raise ValueError("Avison database target differs")
    actual, errors, included, _, rejects = count_artifacts([str(artifact)], False)
    if included != {SOURCE} or errors.get(SOURCE) != "source pass truncated" or rejects or actual.get(SOURCE) != len(data["listings"]):
        raise ValueError("Avison gate stage count or truncation differs")
    validate_report_scope(report, manifest, SOURCE, artifact)
    summary, gate = report["summary"], report["per_source"][SOURCE]
    if (summary.get("mode") != "live" or summary.get("torow_errors") != 0
            or summary.get("baseline_updated") is not False or summary.get("baseline_update_sources") != []
            or gate.get("current_active") != len(data["listings"]) or gate.get("mark_missing_safe") is not False):
        raise ValueError("Avison gate scope differs")
    raw_pair = ((gate.get("raw_verdict"), gate.get("raw_reason")) if gate.get("verdict") == VERDICT
                else (gate.get("verdict"), gate.get("reason")))
    if raw_pair not in {
        ("hold", "source pass error: source pass truncated"),
        ("first_seen", "no baseline row; cannot gate (first sight); a source pass also errored this run"),
    }:
        raise ValueError("Avison gate reason differs")
    binding = {
        "schema": SCHEMA, "scope": SCOPE, "source_key": SOURCE,
        "artifact_sha256": checkpoint["artifact"]["sha256"], "producer_sha": code_sha,
        "database_target_sha256": target["value"], "generation_id": manifest["run_id"],
        "generation_started_at": manifest["started_at"], "original_sha256": data["sourceArtifactSha256"],
        "candidate_count": len(rows), "held_count": data["sourceHeldOccurrences"],
        "whole_source_coverage": False,
    }
    if phase == "aggregate" and (checkpoint.get("gate") or {}).get("current_inventory_proof") != binding:
        raise ValueError("Avison source gate changed")
    gate.update(raw_verdict=raw_pair[0], raw_reason=raw_pair[1], verdict=VERDICT,
                reason="Avison current detail peers admitted for active identity recheck",
                mark_missing_safe=False, admission_scope=SCOPE, current_inventory_proof=binding)
    for key in ("hold_sources", "mark_missing_safe_sources", "mark_missing_safe_brokerages"):
        if isinstance(summary.get(key), list):
            summary[key] = [value for value in summary[key] if value != SOURCE]
    if isinstance((report.get("per_brokerage") or {}).get(SOURCE), dict):
        report["per_brokerage"][SOURCE]["mark_missing_safe"] = False
    summary["verdict_counts"] = dict(Counter(item["verdict"] for item in report["per_source"].values()))
    report["scope"] = {"kind": SCOPE, "transactions": list(TENURES), "whole_source_coverage": False}
    manifest["scope"].update(kind="collector_registry_verified_subset", whole_source_coverage=False)
    return binding


def context(artifact, envelope, *, code_sha, dirty, target, attempt_id):
    if (not isinstance(envelope, dict)
            or set(envelope) != {"manifest", "source_report", "aggregate_report", "binding", "attempt_id"}
            or not re.fullmatch(r"[a-f0-9]{32}", attempt_id or "") or envelope["attempt_id"] != attempt_id
            or envelope["binding"].get("database_target_sha256") != target):
        raise ValueError("Avison checkpoint claims differ")
    manifest = copy.deepcopy(envelope["manifest"])
    if manifest["sources"][SOURCE].get("subset_ingest_attempt_id") != attempt_id:
        raise ValueError("Avison checkpoint attempt differs")
    data, _ = verify(artifact, manifest, code_sha=code_sha, dirty=dirty)
    for phase in ("source", "aggregate"):
        report = copy.deepcopy(envelope[f"{phase}_report"])
        if (report["per_source"][SOURCE].get("current_inventory_proof") != envelope["binding"]
                or admit(artifact, manifest, report, code_sha=code_sha, dirty=dirty, phase=phase) != envelope["binding"]):
            raise ValueError("Avison sealed gate claims differ")
    return data


def run_ingest(args):
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import (
        _status_activation_enabled,
        assert_expected_database_target,
        find_psql,
        load_db_url,
        psql_connection_args,
        psql_connection_env,
    )
    from nai_partial.admission import _require_active_checkpoint

    from avison.sql import build_sql

    conflicting = (
        "nai_post_claims", "franklin_site_claims", "lyon_partial_claims", "colliers_partial_claims",
        "jll_partial_claims", "cushman_partial_claims", "daum_verified_subset_claims", "pyramid_verified_subset_claims",
        "matthews_targeted_claims", "newmark_page_attempt", "newmark_page_claims", "checkpoint_buildout_partition",
        "checkpoint_interra_identity_holds",
    )
    if (len(args.inputs) != 1 or args.mark_missing or _status_activation_enabled(args.activate_status)
            or not args.expected_db_target_sha256 or not args.checkpoint_ingest_attempt
            or any(getattr(args, key, None) for key in conflicting)):
        raise ValueError("unbound Avison positive write")
    raw = _read_private(Path(args.avison_positive_claims), 64 * 1024 * 1024)
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("Avison claims exceed custody bound")
    envelope = json.loads(raw)
    artifact = Path(args.inputs[0])
    code_sha, dirty = git_identity()
    target, attempt = args.expected_db_target_sha256, args.checkpoint_ingest_attempt
    owned = () if args.dry_run else _require_active_checkpoint(args, raw, envelope, source_key=SOURCE, claims_key=CLAIMS_KEY)
    data = context(artifact, envelope, code_sha=code_sha, dirty=dirty, target=target, attempt_id=attempt)
    sql = build_sql(data, envelope["binding"], attempt)
    if args.dry_run:
        output = Path(args.keep_artifacts or mkdtemp(prefix="cre-avison-dry-"))
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = output.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Avison SQL output is unsafe")
        fd = os.open(output / "ingest.sql", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(sql)
        return
    db_url, _ = load_db_url(args.env_file)
    assert_expected_database_target(db_url, target)
    code_sha, dirty = git_identity()
    if (context(artifact, envelope, code_sha=code_sha, dirty=dirty, target=target, attempt_id=attempt) != data
            or _require_active_checkpoint(args, raw, envelope, source_key=SOURCE, claims_key=CLAIMS_KEY) != owned):
        raise ValueError("Avison staged source or writer authority changed")
    from recovery.settlement_retry import run_psql_with_connect_retry

    result = run_psql_with_connect_retry([find_psql(), *psql_connection_args(db_url), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", "-"],
                            input=sql, text=True, env=psql_connection_env(db_url), stdout=sys.stdout,
                            stderr=sys.stderr, check=False, pass_fds=owned)
    if result.returncode:
        raise RuntimeError("Avison positive write requires exact outcome reconciliation")
    _require_active_checkpoint(args, raw, envelope, source_key=SOURCE, claims_key=CLAIMS_KEY)


def check_result(data, binding, receipt):
    rows = {row["external_id"] for row in stage(data)}
    current = receipt.get("receipt") if isinstance(receipt, dict) else None
    if (not isinstance(current, dict) or current.get("sourceKey") != SOURCE
            or current.get("artifactSha256") != binding["artifact_sha256"]
            or current.get("generationId") != binding["generation_id"]
            or receipt.get("mismatches") != 0
            or not isinstance(current.get("written"), list) or not isinstance(current.get("held"), list)):
        raise ValueError("Avison exact positive receipt differs")
    written = current["written"]
    held = current["held"]
    written_ids = {item["external_id"] for item in written}
    if (len(written_ids) != len(written) or len(set(held)) != len(held) or written_ids & set(held)
            or written_ids | set(held) != rows or receipt.get("saved") != len(written)
            or any(item.get("transaction_type") not in {"sale", "lease", "sale_or_lease"} for item in written)):
        raise ValueError("Avison exact committed partition differs")
    sale = sum(item["transaction_type"] in ("sale", "sale_or_lease") for item in written)
    lease = sum(item["transaction_type"] in ("lease", "sale_or_lease") for item in written)
    both = sale + lease - len(written)
    return {"ok": True, "kind": SCOPE, "whole_source_coverage": False, "generation_id": binding["generation_id"],
            "active_count": len(written), "sale_count": sale, "lease_count": lease, "both_count": both,
            "held_count": binding["held_count"], "database_held_count": len(held),
            "artifact_sha256": binding["artifact_sha256"]}


def run_readback(artifact, envelope, *, target, attempt_id, env_file, allow_exact_rollback=False):
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import (
        assert_expected_database_target,
        find_psql,
        load_db_url,
        psql_connection_args,
        psql_connection_env,
    )

    from avison.sql import readback_sql

    code_sha, dirty = git_identity()
    data = context(artifact, envelope, code_sha=code_sha, dirty=dirty, target=target, attempt_id=attempt_id)
    db_url, _ = load_db_url(env_file)
    assert_expected_database_target(db_url, target)
    binding = envelope["binding"]
    from recovery.settlement_retry import raise_if_unreachable, run_psql_with_connect_retry

    result = run_psql_with_connect_retry([find_psql(), *psql_connection_args(db_url), "-X", "-qAt", "-v", "ON_ERROR_STOP=1"],
                            input=readback_sql(data, binding, attempt_id), text=True, capture_output=True,
                            env=psql_connection_env(db_url), timeout=60, check=False)
    if result.returncode:
        raise_if_unreachable(result, "Avison positive readback could not reach the database")
        raise RuntimeError("Avison positive readback did not settle")
    lines = [line for line in result.stdout.splitlines() if line]
    if len(lines) != 1:
        raise ValueError("Avison positive readback shape differs")
    db_url, _ = load_db_url(env_file)
    assert_expected_database_target(db_url, target)
    code_sha, dirty = git_identity()
    if context(artifact, envelope, code_sha=code_sha, dirty=dirty, target=target, attempt_id=attempt_id) != data:
        raise ValueError("Avison positive readback artifact changed")
    result = json.loads(lines[0])
    return _settlement(data, binding, result, target, attempt_id, allow_exact_rollback)


def _settlement(data, binding, result, target, attempt_id, allow_exact_rollback):
    if (not isinstance(result, dict) or type(result.get("occupied")) is not int
            or type(result.get("mismatches")) is not int):
        raise ValueError("Avison settlement counts missing")
    identity = {"database_target_sha256": target, "attempt_id": attempt_id}
    # The job insert shares the listings transaction. After the process exits
    # and the lifecycle lock is acquired, absence of BOTH unique keys proves
    # rollback. A mismatched/occupied key is never evidence of absence.
    if allow_exact_rollback and result == {"occupied": 0, "receipt": None, "saved": None, "mismatches": 0}:
        return {**identity, "ok": False, "outcome": "exact_rollback", "kind": SCOPE,
                "whole_source_coverage": False, "generation_id": binding["generation_id"],
                "artifact_sha256": binding["artifact_sha256"]}
    if result["occupied"] != 1 or type(result.get("saved")) is not int:
        raise ValueError("Avison attempt identity is ambiguous")
    return {**check_result(data, binding, result), **identity, **({"outcome": "exact_commit"} if allow_exact_rollback else {})}
