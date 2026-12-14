import hashlib
import json
from types import SimpleNamespace

import pytest

from recovery import colliers_rollback as rollback


def write(path, data):
    raw = rollback._canonical(data) + b"\n"
    path.write_bytes(raw)
    path.chmod(0o600)
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("damage", [
    None, "tampered", "wrong_run", "wrong_child", "missing_completion", "active_backend",
    "wrong_terminal_receipt", "missing_lock", "unrelated_legacy", "pre_terminal_probe",
])
def test_archive_requires_unique_completed_owner_recovery(tmp_path, damage):
    lock = tmp_path / ".cre.lock"
    root = tmp_path / rollback.ARCHIVE_ROOT
    root.mkdir(mode=0o700)
    state = {"schema": "cre-known-settled-owner-v1", "owner_pid": 200, "lock_path": str(lock)}
    control_bytes = {"authority": b"original authority\n", "pid": b"200 300\n", "lease": b"original lease\n"}
    for idx, (role, raw) in enumerate(control_bytes.items()):
        state[role] = {"identity": [1, 11 + idx], "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    fingerprint = hashlib.sha256(rollback._canonical(state)).hexdigest()
    state["fingerprint"] = fingerprint
    p = root / fingerprint
    p.mkdir(mode=0o700)
    (p / "lock").mkdir(mode=0o700)
    for role, raw in control_bytes.items():
        if damage == "missing_lock" and role == "pid":
            continue
        path = p / "authority-before" if role == "authority" else p / "lock" / role
        path.write_bytes(raw)
        path.chmod(0o600)
    if damage == "unrelated_legacy":
        legacy = root / ("0" * 64)
        legacy.mkdir(mode=0o700)
        write(legacy / "prepared.json", {"expected": {"owner_pid": 200}})
        (legacy / "known_outcome.evidence").write_text("older generic operator evidence")
        (legacy / "known_outcome.evidence").chmod(0o600)
    binding = {"owner_pid": 200, "generation": "saved-run", "attempt_id": "a" * 32, "target": "b" * 64,
               "parent_sha256": "c" * 64, "child_sha256": "d" * 64, "artifact_sha256": "e" * 64,
               "series_control_receipt_sha256": "1" * 64, "child_control_receipt_sha256": "2" * 64,
               "series_finished_unix_ms": 1796205600000}
    shared = {"owner_fingerprint": fingerprint, "run": binding["generation"], "attempt_id": binding["attempt_id"],
              "observed_at": "2026-12-02T10:02:00Z"}
    known = {**shared, "schema": "cre-colliers-exact-outcome/v1", "outcome": "exact_rollback",
             "preimage_equal": True, "exact_job_id_count": 0, "read_only_repeatable_read": True,
             "target_sha256": binding["target"], "parent_sha256": binding["parent_sha256"],
             "child_sha256": binding["child_sha256"], "artifact_sha256": binding["artifact_sha256"],
             "claims_sha256": "f" * 64}
    if damage == "wrong_run":
        known["run"] = "another-run"
    elif damage == "wrong_child":
        known["child_sha256"] = "0" * 64
    elif damage == "pre_terminal_probe":
        known["observed_at"] = "2026-12-02T09:59:59Z"
    known_sha = write(p / "known_outcome.evidence", known)
    remote = {**shared, "schema": "cre-colliers-remote-settlement/v1", "database_outcome": "exact_rollback",
              "known_outcome_sha256": known_sha, "prior_live_transactions": 0,
              "matching_backend": 1 if damage == "active_backend" else 0,
              "prepared_transactions": 0, "obscured_backends": 0, "separate_provider_work_at_interruption": False}
    descendants = {**shared, "schema": "cre-owned-descendant-settlement/v1", "known_outcome_sha256": known_sha,
                   "series_local_settlement": "confirmed", "fresh_group_absence": True, "nested_cleanup_confirmed": True,
                   "owner_absent": True, "series_control_status": "deadline_interrupted",
                   "series_control_receipt_sha256": binding["series_control_receipt_sha256"],
                   "child_control_receipt_sha256": "3" * 64 if damage == "wrong_terminal_receipt" else binding["child_control_receipt_sha256"]}
    evidence = {"known_outcome": {"sha256": known_sha},
                "remote_settlement": {"sha256": write(p / "remote_settlement.evidence", remote)},
                "descendant_settlement": {"sha256": write(p / "descendant_settlement.evidence", descendants)}}
    write(p / "prepared.json", {"expected": state, "status": "PREPARED_EXACT_KNOWN_SETTLED_RECOVERY", "evidence": evidence})
    if damage != "missing_completion":
        completed_sha = write(p / "completed.json", {"status": "KNOWN_SETTLED_OWNER_RECOVERED", "executed": True,
            "expected_fingerprint": fingerprint, "archive": str(p), "evidence": evidence,
            "authority_identity": state["authority"]["identity"]})
    if damage == "tampered":
        write(p / "remote_settlement.evidence", {**remote, "unbound": True})
    if damage in {None, "unrelated_legacy"}:
        assert rollback.archived_settlement(lock, binding) == {"owner_recovery_fingerprint": fingerprint,
            "owner_recovery_sha256": completed_sha, "claims_sha256": "f" * 64}
    else:
        with pytest.raises((ValueError, FileNotFoundError)):
            rollback.archived_settlement(lock, binding)


@pytest.mark.parametrize("damage", [None, "job", "preimage", "held", "count", "claims"])
def test_readonly_rollback_requires_zero_jobs_and_exact_full_preimage(tmp_path, monkeypatch, damage):
    compute = tmp_path / "pipeline" / "compute"
    compute.mkdir(parents=True, mode=0o700)
    claims_path = compute / "bound.json"
    digest = write(claims_path, {"envelope": True})
    binding = {"run_dir": str(tmp_path), "producer_sha": "a" * 40, "target": "b" * 64,
               "attempt_id": "c" * 32, "artifact_sha256": "d" * 64}
    binding["child_sha256"] = write(tmp_path / "manifest.json", {"sources": {"colliers": {"artifact": {"path": "bound-artifact.json"},
        "colliers_partial_claims": {"path": str(claims_path), "sha256": digest, "attempt_id": binding["attempt_id"]}}}})
    archived = {"claims_sha256": "f" * 64 if damage == "claims" else digest}
    context = {"job_id": "12345678-1234-1234-1234-123456789abc", "binding": {"artifact_sha256": "d" * 64},
               "staged": [{"external_id": "one"}], "preimage": [{"external_id": "one", "listing": {"id": "kept"}}],
               "held": []}
    checked = []
    def execute(psql, db_url, sql, *, timeout):
        checked.append(sql)
        assert sql.startswith("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;")
        assert "WHERE id='12345678-1234-1234-1234-123456789abc'::uuid" in sql
        assert sql.rstrip().endswith("ROLLBACK;") and timeout == 60
        return SimpleNamespace(returncode=0, stdout="stub")

    row = {"matching_jobs": "1" if damage == "job" else "0", "staged": "1", "joined": "0" if damage == "count" else "1",
           "preimage": "[]" if damage == "preimage" else json.dumps(context["preimage"]),
           "held": '["one"]' if damage == "held" else "[]"}
    monkeypatch.setattr(rollback, "ingest_subset_context", lambda *args, **kwargs: context)
    monkeypatch.setattr(rollback, "load_db_url", lambda *args: ("fixture", None))
    monkeypatch.setattr(rollback, "database_target_fingerprint_from_url", lambda *args: {"value": binding["target"]})
    monkeypatch.setattr(rollback, "find_psql", lambda: "psql-fixture")
    monkeypatch.setattr(rollback, "identity_probe_sql", lambda *args: "SELECT 1")
    monkeypatch.setattr(rollback, "_run_psql_script", execute)
    monkeypatch.setattr(rollback, "parse_tsv", lambda *args: [row])
    monkeypatch.setattr(rollback, "git_identity", lambda: (binding["producer_sha"], False))
    if damage is None:
        assert rollback.reprove_rollback(binding, archived, env_file=None, verifier_sha=binding["producer_sha"]) == 1
    else:
        with pytest.raises(ValueError, match="rollback"):
            rollback.reprove_rollback(binding, archived, env_file=None, verifier_sha=binding["producer_sha"])
    assert bool(checked) is (damage != "claims")
