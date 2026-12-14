"""Essex identity precheck uses exact staging and fails closed."""

import copy
import hashlib
import json
import subprocess

import pytest


def artifact():
    url = "https://essexrealtygroup.com/properties/example/"
    return {"runMeta": {"finishedAt": "2026-11-03T08:15:20Z", "freshness": {"generationId": "generation"}}, "brokers": [],
            "listings": [{"sourceKey": "essex-realty", "id": "properties/example", "url": url,
                          "essexWordpressPage": {"type": "wordpress_properties_post", "id": "123",
                                                 "canonicalUrl": url}}]}


def test_essex_projection_uses_maintained_staging_and_preserves_claim():
    from cre_essex_identity import stage_essex_identity

    rows = stage_essex_identity(artifact())
    assert len(rows) == 1
    assert rows[0]["external_id"] == "properties/example"
    assert rows[0]["source_url"] == artifact()["listings"][0]["url"]
    assert rows[0]["raw_data"]["essexWordpressPage"]["id"] == "123"


@pytest.mark.parametrize("change", ["duplicate", "foreign", "missing"])
def test_essex_projection_refuses_incomplete_or_mixed_artifacts(change):
    from cre_essex_identity import stage_essex_identity

    value = artifact()
    if change == "duplicate":
        value["listings"].append(copy.deepcopy(value["listings"][0]))
    elif change == "foreign":
        value["listings"][0]["sourceKey"] = "other"
    else:
        value["listings"][0].pop("url")
    with pytest.raises(ValueError):
        stage_essex_identity(value)


def test_probe_parser_requires_one_complete_typed_result():
    from cre_essex_identity import classify_probe_result

    staged = {"properties/example", "properties/peer"}
    good = {"brokerages": "1", "staged": "2", "joined": "2", "claims": "2", "invalid": "0",
            "conflicts": "2", "held_external_ids": '["properties/example"]'}
    assert classify_probe_result([good], staged) == (2, ["properties/example"])
    clear = dict(good, conflicts="0", held_external_ids="[]")
    assert classify_probe_result([clear], staged) == (0, [])
    for value in ([], [dict(good, brokerages="0")], [dict(good, staged="0")],
                  [dict(good, invalid="1")], [dict(good, conflicts="unknown")],
                  [dict(good, conflicts="0")], [dict(good, held_external_ids="[]")],
                  [dict(good, held_external_ids='["properties/other"]')],
                  [dict(good, held_external_ids='["properties/example","properties/example"]')],
                  [dict(good, held_external_ids='["properties/peer","properties/example"]')],
                  [dict(good, held_external_ids="null")]):
        with pytest.raises(ValueError):
            classify_probe_result(value, staged)


def _two_member_artifact():
    value = artifact()
    peer = copy.deepcopy(value["listings"][0])
    url = "https://essexrealtygroup.com/properties/peer/"
    peer.update(id="properties/peer", url=url)
    peer["essexWordpressPage"].update(id="201", canonicalUrl=url)
    value["listings"].append(peer)
    return value


@pytest.mark.parametrize("change", [
    "none", "report_bytes", "wrong_member", "stage_order", "stage_fact",
    "artifact", "generation", "producer", "target", "coverage", "schema",
    "duplicate_key", "all_held", "clear",
])
def test_essex_peer_projection_is_reproved_from_the_same_full_cohort(change):
    from cre_essex_identity import (
        bind_preseal_report,
        projection_digest,
        stage_essex_identity,
    )

    value = _two_member_artifact()
    rows = stage_essex_identity(value)
    binding = {
        "artifact_sha256": hashlib.sha256(json.dumps(value).encode()).hexdigest(),
        "generation_id": "generation",
        "producer_sha": "a" * 40,
        "database_target_sha256": "b" * 64,
    }
    coverage = "c" * 64
    report = {
        **binding, "schema": "cre-essex-preseal-identity-v2", "source": "essex-realty",
        "staged_count": 2, "staged_sha256": projection_digest(rows),
        "conflicts": 2, "held_external_ids": ["properties/example"], "verdict": "hold",
    }
    report_raw = json.dumps(report).encode()
    bound, held, partition = bind_preseal_report(rows, report_raw, binding, coverage)
    assert bound == report
    assert held == ["properties/example"]
    assert partition["staged_sha256"] == projection_digest(rows)
    assert partition["held_staged_sha256"] == projection_digest(rows[:1])
    assert partition["peer_staged_sha256"] == projection_digest(rows[1:])
    assert partition["preseal_report_sha256"] == hashlib.sha256(report_raw).hexdigest()
    assert partition["coverage_gate_sha256"] == coverage
    assert partition["held_count"] == 1 and partition["peer_count"] == 1
    assert partition["whole_source_coverage"] is False
    assert partition["write_authorized"] is False
    assert "listings" not in partition and "runMeta" not in partition

    if change == "none":
        assert bind_preseal_report(rows, report_raw, binding, coverage, expected_partition=partition)[2] == partition
        return
    if change == "wrong_member":
        report["held_external_ids"] = ["properties/peer"]
    elif change == "stage_order":
        rows = rows[::-1]
        report["staged_sha256"] = projection_digest(rows)
    elif change == "stage_fact":
        rows[1]["description"] = "changed peer fact"
        report["staged_sha256"] = projection_digest(rows)
    elif change in {"artifact", "generation", "producer", "target"}:
        field = {"artifact": "artifact_sha256", "generation": "generation_id",
                 "producer": "producer_sha", "target": "database_target_sha256"}[change]
        replacement = {"artifact": "d" * 64, "generation": "new", "producer": "e" * 40, "target": "f" * 64}[change]
        binding[field] = report[field] = replacement
    elif change == "coverage":
        coverage = "d" * 64
    elif change == "schema":
        report["schema"] = "cre-essex-preseal-identity-v1"
    elif change == "all_held":
        report["held_external_ids"] = ["properties/example", "properties/peer"]
    elif change == "clear":
        report.update(conflicts=0, held_external_ids=[], verdict="clear")
    report_raw = json.dumps(report).encode()
    if change == "report_bytes":
        report_raw += b" "
    elif change == "duplicate_key":
        report_raw = report_raw[:-1] + b', "staged_count": 2}'
    with pytest.raises(ValueError, match="Essex"):
        bind_preseal_report(rows, report_raw, binding, coverage, expected_partition=partition)


def test_readonly_psql_runner_kills_stalled_process_at_wall_timeout(tmp_path, monkeypatch):
    import cre_validate

    executable = tmp_path / "stalled-psql"
    executable.write_text("#!/bin/sh\nexec sleep 10\n")
    executable.chmod(0o700)
    monkeypatch.setattr(cre_validate, "psql_connection_args", lambda _url: [])
    monkeypatch.setattr(cre_validate, "psql_connection_env", lambda _url: {})
    with pytest.raises(subprocess.TimeoutExpired):
        cre_validate._run_psql_script(str(executable), "unused", "SELECT 1;", timeout=0.1)


@pytest.mark.parametrize("conflicts,expected,peer", [(0, True, False), (2, False, False),
                                                           (2, False, True), (3, None, False)])
def test_preseal_accepts_only_bound_clear_or_holds_proven_conflict(tmp_path, monkeypatch, conflicts, expected, peer):
    import cre_checkpoint_refresh as refresh
    import cre_refresh_pipeline as pipeline
    from cre_essex_identity import projection_digest, stage_essex_identity

    value = _two_member_artifact() if peer else artifact()
    raw = json.dumps(value).encode()
    source = tmp_path / "essex.json"
    source.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    coverage = tmp_path / "coverage.json"
    coverage.write_text("reviewed coverage")
    coverage_digest = hashlib.sha256(coverage.read_bytes()).hexdigest()
    manifest = {"run_id": "generation", "collector_git_sha": "a" * 40, "collector_git_dirty": False,
                "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
                "sources": {"essex-realty": {"artifact": {"path": "essex.json", "sha256": digest, "bytes": len(raw)}, "gate": {"verdict": "ok"}}}}
    monkeypatch.setattr(refresh, "git_identity", lambda: ("a" * 40, False))
    monkeypatch.setattr(refresh, "database_target_fingerprint", lambda _env: {"value": "b" * 64})
    monkeypatch.setattr(refresh, "save_manifest", lambda *_: None)
    monkeypatch.setattr(pipeline, "require_pipeline_owner", lambda *_: None)
    def command(argv, log, **_kwargs):
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("closed synthetic probe\n")
        report = {"schema": "cre-essex-preseal-identity-v2", "source": "essex-realty",
                  "artifact_sha256": digest, "generation_id": "generation", "producer_sha": "a" * 40,
                  "database_target_sha256": "b" * 64, "staged_count": len(value["listings"]),
                  "staged_sha256": projection_digest(stage_essex_identity(value)),
                  "conflicts": conflicts, "verdict": "hold" if conflicts else "clear",
                  "held_external_ids": ["properties/example"] if conflicts else []}
        (tmp_path / "gates" / "essex-realty-identity-preseal.json").write_text(json.dumps(report))
        if expected is None:
            coverage.write_text("changed coverage")
        return 0
    monkeypatch.setattr(refresh, "run_command", command)
    if expected is None:
        with pytest.raises(refresh.GlobalStageError):
            pipeline.preseal_essex_identity(tmp_path, manifest, source, None, coverage, coverage_digest, {"verdict": "ok"})
        assert manifest["sources"]["essex-realty"].get("state") != "gate_blocked"
    else:
        assert pipeline.preseal_essex_identity(tmp_path, manifest, source, None, coverage, coverage_digest, {"verdict": "ok"}) is expected
    if expected is False:
        assert manifest["sources"]["essex-realty"]["state"] == "gate_blocked"
        assert manifest["sources"]["essex-realty"]["identity_preseal"]["verdict"] == "hold"
        assert manifest["sources"]["essex-realty"]["identity_preseal"]["conflicts"] == conflicts
        assert manifest["sources"]["essex-realty"]["identity_preseal"]["held_count"] == 1
        diagnostic = manifest["sources"]["essex-realty"]["identity_preseal"]
        assert diagnostic["identity_clear_count"] == int(peer)
        assert manifest["sources"]["essex-realty"]["gate"] == {"verdict": "ok"}
        if peer:
            partition = diagnostic["peer_partition"]
            assert partition["peer_count"] == partition["held_count"] == 1
            assert partition["write_authorized"] is False
            assert partition["preseal_report_sha256"] == diagnostic["sha256"]
            assert partition["coverage_gate_sha256"] == coverage_digest
            assert source.read_bytes() == raw
        else:
            assert "peer_partition" not in diagnostic


def test_preseal_query_failure_is_global_not_a_hold(tmp_path, monkeypatch):
    import cre_checkpoint_refresh as refresh
    import cre_refresh_pipeline as pipeline

    source = tmp_path / "essex.json"
    source.write_text(json.dumps(artifact()))
    manifest = {"run_id": "generation", "collector_git_sha": "a" * 40, "collector_git_dirty": False,
                "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
                "sources": {"essex-realty": {"artifact": {"path": "essex.json", "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                                                             "bytes": len(source.read_bytes())}}}}
    monkeypatch.setattr(refresh, "git_identity", lambda: ("a" * 40, False))
    monkeypatch.setattr(refresh, "database_target_fingerprint", lambda _env: {"value": "b" * 64})
    monkeypatch.setattr(pipeline, "require_pipeline_owner", lambda *_: None)
    monkeypatch.setattr(refresh, "run_command", lambda *_args, **_kwargs: 1)
    with pytest.raises(refresh.GlobalStageError):
        pipeline.preseal_essex_identity(tmp_path, manifest, source, None, tmp_path / "coverage", "unused", {})
    assert manifest["sources"]["essex-realty"].get("state") != "gate_blocked"


def test_admitted_essex_gate_routes_to_identity_before_sealing(tmp_path, monkeypatch):
    import cre_checkpoint_refresh as refresh
    import cre_refresh_pipeline as pipeline

    source = tmp_path / "essex.json"
    source.write_text("artifact")
    report = tmp_path / "coverage.json"
    report.write_text(json.dumps({
        "per_source": {"essex-realty": {"verdict": "ok"}},
        "summary": {"mode": "live", "torow_errors": 0, "baseline_updated": False,
                    "baseline_update_sources": []},
    }))
    gate = {"path": "coverage.json", "verdict": "ok", "rc": 0}
    manifest = {"run_id": "generation", "collector_git_sha": "a" * 40,
                "collector_git_dirty": False,
                "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
                "sources": {"essex-realty": {"artifact": {"path": "essex.json",
                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}, "gate": gate}}}
    monkeypatch.setattr(refresh, "git_identity", lambda: ("a" * 40, False))
    monkeypatch.setattr(pipeline, "require_pipeline_owner", lambda *_: None)
    monkeypatch.setattr(refresh, "gate_source", lambda *_: None)
    monkeypatch.setattr(refresh.current_inventory, "validate_report_scope", lambda *_: None)
    monkeypatch.setattr(refresh, "gate_verdict_is_admitted", lambda *_args, **_kwargs: True)
    seen = []

    def identity(*args):
        seen.append(args)
        return False

    monkeypatch.setattr(pipeline, "preseal_essex_identity", identity)
    assert pipeline.preseal_source_gate(tmp_path, manifest, "essex-realty", None) is False
    assert seen == [(tmp_path, manifest, source, None, report,
                     hashlib.sha256(report.read_bytes()).hexdigest(), gate)]


def test_essex_guard_is_recomputed_after_lifecycle_locks():
    import cre_ingest

    sql = cre_ingest.build_sql([], [], "2026-01-01T00:00:00Z", [])
    source_lock = sql.index("FOR UPDATE OF si;")
    listing_lock = sql.index("FOR UPDATE OF t;", source_lock)
    essex = sql.index("CREATE TEMP TABLE _essex_identity_claims", listing_lock)
    historical = sql.index("CREATE TEMP TABLE _essex_historical_identity_claims", essex)
    assert source_lock < listing_lock < essex < historical < sql.index("ON CONFLICT (brokerage_id, external_id) WHERE external_id IS NOT NULL", historical)


def test_essex_probe_binds_identity_evidence_to_staging():
    from cre_essex_identity import projection_digest, stage_essex_identity

    value = artifact()
    row = value["listings"][0]
    row.update(name="Example", street="1 Main St", city="Chicago", state="IL",
               transactionType="sale", description="A building")
    staged = stage_essex_identity(value)
    assert staged[0]["title"] == "Example"
    assert staged[0]["address"] == "1 Main St"
    before = projection_digest(staged)
    row["description"] = "Different building"
    assert projection_digest(stage_essex_identity(value)) != before
