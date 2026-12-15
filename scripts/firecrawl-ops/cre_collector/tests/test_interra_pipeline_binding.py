"""Exercise the Interra pipeline's exact gate and argv binding without a DB."""

import hashlib
import json
import os
from argparse import Namespace
from pathlib import Path

import cre_checkpoint_refresh as refresh
import cre_refresh_pipeline as pipeline
import cre_tier_dispatch
import pytest
from interra import checkpoint as interra
from test_current_inventory_admission import CODE, SOURCE, TARGET, setup

UNIT_ID = "unit-0001"
ATTEMPT = "d" * 32


@pytest.fixture
def sealed(tmp_path, monkeypatch):
    run_dir, original, _, previous, raw_gate = setup(tmp_path.resolve())
    artifact = run_dir / "sources" / f"{SOURCE}.json"
    artifact.parent.mkdir()
    original.rename(artifact)
    raw_gate["generated_for_artifact"] = str(artifact)

    manifest = refresh.new_manifest(
        run_dir, git_sha=CODE, git_dirty=False, sources=[SOURCE, "svn"],
        page_cap=0, concurrency=1, pipeline=True,
        admit_current_inventory_sources=[SOURCE],
        database_target={"algorithm": "sha256", "value": TARGET},
    )
    manifest["started_at"] = previous["started_at"]
    lock = run_dir / "fixture.lock"
    manifest["preflight"]["shared_lock"] = str(lock)
    checkpoint = manifest["sources"][SOURCE]
    checkpoint.update(
        state="validated", pipeline_stage="validating",
        artifact={**previous["sources"][SOURCE]["artifact"], "path": f"sources/{SOURCE}.json"},
    )
    unit = {"unit_id": UNIT_ID, "candidate_sources": [SOURCE], "sources": [SOURCE], "state": "sealed"}
    manifest["pipeline"] = {"active_unit": UNIT_ID, "units": [unit], "status": "running"}

    def gate_command(argv, _log, **_kwargs):
        assert argv[1] == "cre_gate.py"
        assert argv[argv.index("--in") + 1] == str(artifact)
        assert argv[argv.index("--expected-db-target-sha256") + 1] == TARGET
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(raw_gate))
        return 0

    monkeypatch.setattr(refresh, "run_command", gate_command)
    monkeypatch.setattr(refresh, "git_identity", lambda: (CODE, False))
    monkeypatch.setattr(refresh, "canonical_shared_lock_dir", lambda: lock)
    monkeypatch.setattr(refresh, "_lock_owner", lambda path: os.getpid() if path == lock else None)
    monkeypatch.setattr(refresh, "_lock_lease", lambda path: "fixture-lease" if path == lock else None)
    token = pipeline._OWNER_LEASE.set("fixture-lease")
    try:
        assert pipeline.preseal_source_gate(run_dir, manifest, SOURCE, None)
        gate = checkpoint["gate"]
        assert gate["path"] == f"gates/{SOURCE}.json"
        assert gate["sha256"] == refresh.sha256_file(run_dir / gate["path"])
        checkpoint.update(state="dry_run_passed", pipeline_stage="committing")
        unit["aggregate_gate"] = dict(refresh.run_aggregate_gate(
            run_dir, manifest, None, sources=[SOURCE], evidence_dir=run_dir / "pipeline" / UNIT_ID,
        ))
        aggregate = unit["aggregate_gate"]
        assert aggregate["path"] == f"pipeline/{UNIT_ID}/aggregate-gate.json"
        assert aggregate["sha256"] == refresh.sha256_file(run_dir / aggregate["path"])
        unit["state"] = "committing"
        yield run_dir, artifact, manifest, checkpoint, unit
    finally:
        pipeline._OWNER_LEASE.reset(token)


def test_ingest_authorizes_the_direct_child_of_the_exact_singleton(sealed, monkeypatch):
    run_dir, artifact, manifest, checkpoint, unit = sealed
    owner_checks = []

    def verify_owner(*, allow_recovery_required, require_direct_parent):
        assert allow_recovery_required is require_direct_parent is True
        owner_checks.append(True)

    def owned_command(argv, _log, _manifest):
        assert argv[1] == "cre_ingest.py"
        assert "--checkpoint-interra-identity-holds" in argv
        assert "--require-strict-freshness" in argv
        child_args = Namespace(
            inputs=[argv[argv.index("--in") + 1]],
            require_strict_freshness=True,
            activate_status=None,
            checkpoint_ingest_attempt=argv[argv.index("--checkpoint-ingest-attempt") + 1],
            expected_db_target_sha256=argv[argv.index("--expected-db-target-sha256") + 1],
        )
        assert child_args.checkpoint_ingest_attempt == ATTEMPT
        with pytest.raises(ValueError, match="checkpoint binding"):
            interra.require_active_ingest(Namespace(**{
                **vars(child_args), "checkpoint_ingest_attempt": "e" * 32,
            }))
        binding, descriptors = interra.require_active_ingest(child_args)
        assert descriptors == (31, 32)
        assert binding == checkpoint["ingest"]["interra_identity_binding"]
        assert checkpoint["ingest"]["interra_pipeline_unit_id"] == UNIT_ID
        return 0

    monkeypatch.setenv("CRE_TIER_LOCK_AUTHORITY_FD", "31")
    monkeypatch.setenv("CRE_TIER_LOCK_SYNC_FD", "32")
    monkeypatch.setattr(cre_tier_dispatch, "verify_inherited_lock", verify_owner)
    monkeypatch.setattr(refresh.secrets, "token_hex", lambda _: ATTEMPT)
    monkeypatch.setattr(refresh, "_run_checkpoint_owned_command", owned_command)

    refresh.ingest_source(run_dir, manifest, SOURCE, artifact, None)

    assert owner_checks == [True, True]
    assert checkpoint["state"] == "ingested"
    unit["state"] = "failed"  # The persisted unit remains usable during exact readback.
    manifest["pipeline"]["active_unit"] = None
    manifest["aggregate_gate"] = {"path": "pipeline/unit-0002/aggregate-gate.json"}
    assert interra.ingest_binding(artifact, manifest, ATTEMPT, active=False) == checkpoint["ingest"][
        "interra_identity_binding"
    ]
    with pytest.raises(ValueError, match="unit ID differs"):
        interra.ingest_binding(artifact, manifest, ATTEMPT)


@pytest.mark.parametrize("fault", ["mixed", "duplicate", "unsealed", "source_bytes", "aggregate_scope"])
def test_pipeline_binding_refuses_drifted_unit_or_gate(sealed, fault):
    run_dir, artifact, manifest, checkpoint, unit = sealed
    assert interra.ingest_binding(artifact, manifest, ATTEMPT)["attempt_id"] == ATTEMPT
    if fault == "mixed":
        unit["sources"].append("svn")
    elif fault == "duplicate":
        manifest["pipeline"]["units"].append({**unit, "unit_id": "unit-0002"})
    elif fault == "unsealed":
        unit["state"] = "preparing"
    elif fault == "source_bytes":
        gate_path = run_dir / checkpoint["gate"]["path"]
        gate_path.write_bytes(gate_path.read_bytes() + b"\n")
    else:
        gate = unit["aggregate_gate"]
        path = run_dir / gate["path"]
        report = json.loads(path.read_bytes())
        report["scope"]["whole_source_coverage"] = True
        raw = json.dumps(report).encode()
        path.write_bytes(raw)
        gate["sha256"] = manifest["aggregate_gate"]["sha256"] = hashlib.sha256(raw).hexdigest()

    with pytest.raises(ValueError, match="Interra pipeline|Current-inventory admission"):
        interra.ingest_binding(artifact, manifest, ATTEMPT)


@pytest.mark.parametrize("held", [[], ["10"]])
def test_pipeline_validation_counts_only_committed_rows(sealed, held, monkeypatch):
    from reporting.partial_qualification import interra_partial_child
    from test_cre_checkpoint_refresh import freshness_generation_row

    run_dir, artifact, manifest, checkpoint, unit = sealed
    binding = interra.ingest_binding(artifact, manifest, ATTEMPT)
    checkpoint.update(state="ingested", ingest={
        "attempt_id": ATTEMPT, "interra_identity_binding": binding, "interra_pipeline_unit_id": UNIT_ID,
    })
    unit["state"] = "validating"
    emitted = 2 - len(held)
    observed = checkpoint["gate"]["current_inventory_proof"]["observed_at"]
    generation = freshness_generation_row(
        SOURCE, active=emitted, generation_id=manifest["run_id"],
        earliest_inventory_observed_at=observed, latest_inventory_observed_at=observed,
    )
    validation = {
        "interra_identity_readback": {
            **binding, "outcome": "exact_commit", "held_external_ids": held,
            "emitted_count": emitted, "staged_count": 2,
        },
        "queries": {
            "freshness_generations": [generation], "inventory_only_index": [],
            "inventory_generation_fingerprints": [
                {"source_key": key, "row_count": "2" if key == SOURCE else "0",
                 "active_row_count": "2", "classified_row_count": "2", "unclassified_row_count": "0",
                 "max_row_updated_at": observed, "max_observation_at": observed}
                for key in refresh.SOURCE_KEYS
            ],
        },
    }
    result = refresh.verify_validation_readback(
        run_dir, manifest, validation, sources=(SOURCE,), persist_manifest=False,
    )
    readback = checkpoint["readback"]
    assert result["ok"], readback["reason"]
    assert readback["expected_staged_unique"] == emitted
    assert readback["inventory_fingerprint"]["publicationStatus"] == ("partial" if held else "complete")
    assert interra_partial_child(manifest) is bool(held)
    assert not interra.write_outcome_unresolved(run_dir, manifest)

    # Simulate exit after commit but before saving the validation. Only the
    # interrupted attempt should need a read-only probe, even with pending peers.
    checkpoint.pop("readback")
    unit["state"] = "failed"
    manifest["pipeline"]["active_unit"] = None
    proof = validation.pop("interra_identity_readback")
    validation["queries"]["artifact_run_jobs"] = [{"matching_jobs": "1"}]
    probes = []

    def probe(argv, _log, **_kwargs):
        assert argv[1] == "cre_validate.py" and "--expected-artifact-run-key" in argv
        probes.append(argv)
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(validation))
        return 0

    monkeypatch.setattr(refresh, "run_command", probe)
    monkeypatch.setattr(interra, "run_readback", lambda *_: proof)
    assert not pipeline.reconcile_pipeline_ingests(run_dir, manifest, None, probe_allowed=False)
    assert not probes
    assert pipeline.reconcile_pipeline_ingests(run_dir, manifest, None, probe_allowed=True)
    assert checkpoint["ingest"]["recovered_from_exact_readback"]
    assert not interra.write_outcome_unresolved(run_dir, manifest)
    assert pipeline.reconcile_pipeline_ingests(run_dir, manifest, None, probe_allowed=True)
    assert len(probes) == 1 and manifest["sources"]["svn"]["readback"] is None
