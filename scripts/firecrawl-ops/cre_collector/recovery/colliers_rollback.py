"""Verify an archived, operator-settled SalesTracker rollback without replay."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from cre_checkpoint_refresh import git_identity, parse_iso8601
from cre_colliers_partial import identity_probe_sql
from cre_colliers_partial_checkpoint import _read_private_file, ingest_subset_context
from cre_ingest import database_target_fingerprint_from_url, find_psql, load_db_url, sql_lit
from cre_recover_settled_owner import ARCHIVE_ROOT, _canonical, _file
from cre_validate import PIN_STRING_LITERALS, _run_psql_script, parse_tsv


def _private_json(path, maximum=65536):
    raw = _read_private_file(path, maximum)
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def archived_settlement(lock_path, binding):
    """Find one completed dead-owner archive bound to this interrupted write."""
    root = lock_path.parent / ARCHIVE_ROOT
    if root.is_symlink():
        raise ValueError("Colliers owner recovery archive root differs")
    paths = sorted(root.iterdir())
    if len(paths) > 256:
        raise ValueError("Colliers owner recovery archive search exceeds limit")
    matches = []
    for directory in paths:
        if not re.fullmatch(r"[a-f0-9]{64}", directory.name) or directory.is_symlink():
            continue
        try:
            prepared, _ = _private_json(directory / "prepared.json")
            state = prepared["expected"]
            if state.get("owner_pid") != binding["owner_pid"]:
                continue
            known, known_sha = _private_json(directory / "known_outcome.evidence")
            if known.get("run") != binding["generation"] or known.get("attempt_id") != binding["attempt_id"]:
                continue
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            # Generic or incomplete recovery archives do not identify this write.
            continue
        finished, finished_sha = _private_json(directory / "completed.json")
        remote, remote_sha = _private_json(directory / "remote_settlement.evidence")
        descendants, descendants_sha = _private_json(directory / "descendant_settlement.evidence")
        hashes = {"known_outcome": known_sha, "remote_settlement": remote_sha,
                  "descendant_settlement": descendants_sha}
        state_body = {key: value for key, value in state.items() if key != "fingerprint"}
        if (prepared["status"] != "PREPARED_EXACT_KNOWN_SETTLED_RECOVERY"
                or state["schema"] != "cre-known-settled-owner-v1"
                or state["lock_path"] != str(lock_path)
                or state["fingerprint"] != directory.name
                or hashlib.sha256(_canonical(state_body)).hexdigest() != directory.name
                or finished["status"] != "KNOWN_SETTLED_OWNER_RECOVERED"
                or finished["executed"] is not True
                or finished["expected_fingerprint"] != directory.name
                or finished["archive"] != str(directory)
                or finished["authority_identity"] != state["authority"]["identity"]
                or finished["evidence"] != prepared["evidence"]
                or any(finished["evidence"][role]["sha256"] != digest for role, digest in hashes.items())):
            raise ValueError("Colliers completed owner recovery does not match its evidence")
        archived_lock = directory / "lock"
        if archived_lock.is_symlink() or set(x.name for x in archived_lock.iterdir()) != {"pid", "lease"}:
            raise ValueError("Colliers archived lock custody differs")
        for role, path in (("authority", directory / "authority-before"),
                           ("pid", archived_lock / "pid"), ("lease", archived_lock / "lease")):
            info, _ = _file(path, record=True)
            if any(info[key] != state[role][key] for key in ("sha256", "size")):
                raise ValueError("Colliers archived lock bytes changed")
        shared = {"owner_fingerprint": directory.name, "run": binding["generation"],
                  "attempt_id": binding["attempt_id"]}
        for evidence in (known, remote, descendants):
            if any(evidence.get(key) != value for key, value in shared.items()):
                raise ValueError("Colliers owner recovery evidence identifies a different write")
        known_at, remote_at, descendant_at = (
            parse_iso8601(record["observed_at"], field="operator observation").timestamp() * 1000
            for record in (known, remote, descendants)
        )
        if (type(binding["series_finished_unix_ms"]) is not int
                or not binding["series_finished_unix_ms"] <= known_at <= min(remote_at, descendant_at)):
            raise ValueError("Colliers operator observation predates terminal settlement")
        fields = {"schema": "cre-colliers-exact-outcome/v1", "outcome": "exact_rollback",
                  "preimage_equal": True, "exact_job_id_count": 0, "read_only_repeatable_read": True,
                  "target_sha256": binding["target"], "parent_sha256": binding["parent_sha256"],
                  "child_sha256": binding["child_sha256"], "artifact_sha256": binding["artifact_sha256"]}
        remote_counts = ("prior_live_transactions", "matching_backend", "prepared_transactions", "obscured_backends")
        if (any(known.get(key) != value for key, value in fields.items())
                or type(known.get("exact_job_id_count")) is not int
                or remote.get("schema") != "cre-colliers-remote-settlement/v1"
                or remote.get("database_outcome") != "exact_rollback"
                or remote.get("known_outcome_sha256") != known_sha
                or any(type(remote.get(key)) is not int or remote[key] != 0 for key in remote_counts)
                or remote.get("separate_provider_work_at_interruption") is not False
                or descendants.get("schema") != "cre-owned-descendant-settlement/v1"
                or descendants.get("known_outcome_sha256") != known_sha
                or descendants.get("series_local_settlement") != "confirmed"
                or descendants.get("series_control_status") != "deadline_interrupted"
                or descendants.get("owner_absent") is not True
                or descendants.get("fresh_group_absence") is not True
                or descendants.get("nested_cleanup_confirmed") is not True
                or any(descendants.get(key) != binding[key] for key in (
                    "series_control_receipt_sha256", "child_control_receipt_sha256"))):
            raise ValueError("Colliers owner evidence does not establish an exact rollback")
        matches.append({"owner_recovery_fingerprint": directory.name,
                        "owner_recovery_sha256": finished_sha, "claims_sha256": known["claims_sha256"]})
    if len(matches) != 1:
        raise ValueError("Colliers settled owner recovery is absent or ambiguous")
    return matches[0]


def reprove_rollback(binding, settlement, *, env_file, verifier_sha):
    """Check zero exact job IDs and the complete original identity preimage."""
    run = Path(binding["run_dir"])
    raw = (run / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != binding["child_sha256"]:
        raise ValueError("Colliers rollback child changed")
    manifest = json.loads(raw)
    checkpoint = manifest["sources"]["colliers"]
    claims = checkpoint["colliers_partial_claims"]
    claims_path = Path(claims["path"])
    if (claims_path.parent != run / "pipeline" / "compute"
            or claims["attempt_id"] != binding["attempt_id"]):
        raise ValueError("Colliers rollback claims path or attempt differs")
    envelope, digest = _private_json(claims_path, 32 * 1024 * 1024)
    if digest != claims["sha256"] or digest != settlement["claims_sha256"]:
        raise ValueError("Colliers rollback claims changed")
    artifact = run / checkpoint["artifact"]["path"]
    context = ingest_subset_context(artifact, envelope, current_code_sha=binding["producer_sha"],
        current_git_dirty=False, expected_database_target_sha256=binding["target"],
        attempt_id=binding["attempt_id"])
    if context["binding"]["artifact_sha256"] != binding["artifact_sha256"]:
        raise ValueError("Colliers rollback artifact differs")
    db_url, _ = load_db_url(env_file)
    if database_target_fingerprint_from_url(db_url)["value"] != binding["target"]:
        raise ValueError("Colliers rollback database target differs")
    job = sql_lit(context["job_id"])
    sql = f"""BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
{PIN_STRING_LITERALS}
WITH identities AS ({identity_probe_sql(context['staged'])})
SELECT staged, joined, held, preimage,
       (SELECT count(*) FROM credeals.cre_scrape_jobs WHERE id={job}::uuid) AS matching_jobs
FROM identities;
ROLLBACK;
"""
    result = _run_psql_script(find_psql(), db_url, sql, timeout=60)
    if result.returncode:
        raise ValueError("Colliers exact rollback readback failed")
    expected = str(len(context["staged"]))
    rows = parse_tsv(result.stdout)
    if len(rows) != 1:
        raise ValueError("Colliers rollback readback shape differs")
    row = rows[0]
    if (row["matching_jobs"] != "0" or row["staged"] != expected or row["joined"] != expected
            or json.loads(row["preimage"]) != context["preimage"]
            or json.loads(row["held"]) != context["held"]):
        raise ValueError("Colliers exact rollback preimage or job count differs")
    if (git_identity() != (verifier_sha, False)
            or database_target_fingerprint_from_url(load_db_url(env_file)[0])["value"] != binding["target"]
            or _private_json(claims_path, 32 * 1024 * 1024) != (envelope, digest)
            or ingest_subset_context(artifact, envelope, current_code_sha=binding["producer_sha"],
                current_git_dirty=False, expected_database_target_sha256=binding["target"],
                attempt_id=binding["attempt_id"]) != context):
        raise ValueError("Colliers exact rollback inputs changed during readback")
    return int(expected)
