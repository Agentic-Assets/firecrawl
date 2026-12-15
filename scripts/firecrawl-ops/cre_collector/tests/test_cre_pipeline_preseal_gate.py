"""Real pipeline/unit gates with closed collector and database command boundaries."""

import copy
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_notification_summary as notification_tests
from test_cre_checkpoint_refresh import (
    ATTEMPT,
    freshness_generation_row,
    lifecycle_schema_contract_validation,
    strict_artifact,
)
from test_notification_summary import pipeline_evidence, read_pipeline

import cre_checkpoint_refresh as refresh
import cre_refresh_pipeline as pipeline
from cre_validate import BROKERAGE_QUERY_NAMES, FULL_VALIDATION_PROFILE, QUERIES, VALIDATION_AUDIT_SCOPES

evidence = notification_tests.evidence

SHA = "a" * 40
TARGET = "d" * 64
SOURCES = ("cbre", "svn")


@pytest.fixture
def closed_pipeline(tmp_path, monkeypatch, request):
    """Keep real artifact/gate/unit/audit/readback code; replace external commands."""
    root = tmp_path / "2026-07-29T120000Z"
    root.mkdir()
    sources = getattr(request, "param", SOURCES)
    manifest = refresh.new_manifest(
        root,
        git_sha=SHA,
        git_dirty=False,
        sources=sources,
        page_cap=400,
        concurrency=1,
        pipeline=True,
        source_workers=1,
        database_target={"algorithm": "sha256", "value": TARGET},
    )
    manifest["started_at"] = ATTEMPT
    start = root / "pre-validation.json"
    start.write_text(json.dumps(lifecycle_schema_contract_validation()))
    manifest["preflight"].update(
        shared_lock=str(tmp_path / "private.lock"),
        validation_path=start.name,
        validation_sha256=refresh.sha256_file(start),
    )
    events = []
    gates = {key: ["ok"] for key in sources}
    if "cbre" in gates:
        gates["cbre"] = ["hold"]
    gate_calls = {key: 0 for key in sources}
    mutations = {}
    commands = []
    real_command = refresh.run_command
    monkeypatch.setattr(refresh, "git_identity", lambda: (SHA, False))
    monkeypatch.setattr(pipeline, "require_pipeline_owner", lambda *args: None)
    def start(run, owner, source, **kwargs):
        path = run / "sources" / (source + ".json.tmp")
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            json.dumps(
                strict_artifact(
                    source,
                    detail_scope="detail_page" if source == "essex-realty" else "authoritative_inventory_feed",
                    generation=run.name,
                    generation_started_at=ATTEMPT,
                )
            )
        )
        path.chmod(0o600)
        checkpoint = owner["sources"][source]
        attempt = {"number": 1, "started_at": ATTEMPT, "rc": 0}
        checkpoint["attempts"].append(attempt)
        checkpoint["state"] = "collecting"
        events.append(("collect", source))
        return SimpleNamespace(
            source=source,
            process=SimpleNamespace(poll=lambda: 0),
            tmp_artifact=path,
            attempt=attempt,
        )

    def publish(run, owner, item, **kwargs):
        path = run / "sources" / (item.source + ".json")
        os.replace(item.tmp_artifact, path)
        stat = path.stat()
        checkpoint = owner["sources"][item.source]
        checkpoint["candidate"] = {
            "path": str(path.relative_to(run)),
            "bytes": stat.st_size,
            "attempt_started_at": ATTEMPT,
            "file_identity": [
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            ],
        }
        checkpoint["state"] = "candidate"
        checkpoint["attempts"][-1]["finished_at"] = "2026-07-29T12:01:00+00:00"
        return True

    def command(argv, log, **kwargs):
        script = Path(argv[1]).name
        if script == "cre_pipeline_artifact_worker.py":
            return real_command(argv, log, **kwargs)
        commands.append(list(argv))
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("closed command boundary\n")
        if script == "cre_essex_identity.py":
            from cre_essex_identity import projection_digest, stage_essex_identity

            if mutations.get("identity_error"):
                return 1
            rows = stage_essex_identity(json.loads(Path(argv[argv.index("--artifact") + 1]).read_bytes()))
            conflicts = mutations.get("identity_conflicts", 2)
            report = {
                "schema": "cre-essex-preseal-identity-v2", "source": "essex-realty",
                "artifact_sha256": argv[argv.index("--artifact-sha256") + 1],
                "generation_id": argv[argv.index("--generation") + 1],
                "producer_sha": argv[argv.index("--producer") + 1],
                "database_target_sha256": argv[argv.index("--target-sha256") + 1],
                "staged_count": len(rows), "staged_sha256": projection_digest(rows),
                "conflicts": conflicts, "verdict": "hold" if conflicts else "clear",
                "held_external_ids": [rows[0]["external_id"]] if conflicts else [],
            }
            Path(argv[argv.index("--out") + 1]).write_text(json.dumps(report))
            events.append(("identity", "essex-realty"))
            return 0
        if script == "cre_gate.py":
            assert argv[argv.index("--expected-db-target-sha256") + 1] == TARGET
            assert "--update-baseline" not in argv
            inputs = [
                Path(argv[i + 1]) for i, flag in enumerate(argv) if flag == "--in"
            ]
            per_source = {}
            for path in inputs:
                key = path.stem
                offset = gate_calls[key]
                verdict = gates[key][min(offset, len(gates[key]) - 1)]
                gate_calls[key] += 1
                events.append(("gate", key))
                per_source[key] = {
                    "current_active": 2,
                    "baseline_median": None if verdict == "first_seen" else 100,
                    "effective_floor": 100,
                    "floor_policy": None,
                    "verdict": verdict,
                    "reason": None if verdict == "ok" else "synthetic known refusal",
                    "mark_missing_safe": verdict == "ok",
                }
            holds = [
                key for key, info in per_source.items() if info["verdict"] == "hold"
            ]
            report = {
                "generated_for_artifact": str(inputs[0])
                if len(inputs) == 1
                else list(map(str, inputs)),
                "per_source": per_source,
                "per_brokerage": {},
                "summary": {
                    "mode": "live",
                    "torow_errors": 0,
                    "baseline_updated": False,
                    "baseline_update_sources": [],
                    "hold_sources": holds,
                    "mark_missing_safe_brokerages": [],
                },
            }
            if "gate_report" in mutations:
                mutations["gate_report"](report)
            Path(argv[argv.index("--out") + 1]).write_text(json.dumps(report))
            if "artifact_after_gate" in mutations:
                mutations["artifact_after_gate"](inputs[0])
            return mutations.get("gate_rc", 2 if holds else 0)
        if script == "cre_ingest.py":
            source = Path(argv[argv.index("--in") + 1]).stem
            if "--dry-run" not in argv:
                if "write" in mutations:
                    mutations["write"]()
                events.append(("write", source))
                return mutations.get("ingest_rc", 0)
            events.append(("dryrun", source))
            return mutations.get("dryrun_rc", 0)
        assert script == "cre_validate.py", argv
        output = Path(argv[argv.index("--out") + 1])
        profile = argv[argv.index("--profile") + 1] if "--profile" in argv else FULL_VALIDATION_PROFILE
        if profile == refresh.CHECKPOINT_PREFLIGHT_PROFILE:
            report = lifecycle_schema_contract_validation()
        else:
            report = {
                "ok": True,
                "generated_at": refresh.utc_now(),
                "validation_profile": profile,
                "audit_scope": VALIDATION_AUDIT_SCOPES[profile],
                "queries": {
                    **{key: [] for key in QUERIES},
                    "lifecycle_schema_contract": lifecycle_schema_contract_validation()[
                        "queries"
                    ]["lifecycle_schema_contract"],
                },
                "historical_primary_child_conflicts": [],
            }
            brokerage = argv[argv.index("--brokerage") + 1] if "--brokerage" in argv else None
            if brokerage is not None:
                report["audit_brokerage"] = brokerage
                report["queries"] = {key: report["queries"][key] for key in BROKERAGE_QUERY_NAMES}
            written = {source for event, source in events if event == "write"}
            report["queries"]["freshness_generations"] = [
                freshness_generation_row(source, generation_id=root.name)
                for source in written
            ]
            report["queries"]["inventory_generation_fingerprints"] = [
                {
                    "source_key": source,
                    "row_count": "2" if source in written else "0",
                    "active_row_count": str(2 * len(written)),
                    "classified_row_count": str(2 * len(written)),
                    "unclassified_row_count": "0",
                    "max_row_updated_at": "2026-07-29T12:02:00Z",
                    "max_observation_at": "2026-07-29T12:01:00Z",
                }
                for source in refresh.SOURCE_KEYS
            ]
            if written and "validation" in mutations:
                mutations["validation"](report)
            if "audit" in mutations:
                mutations["audit"](report, written)
            events.append(
                ("full_audit", tuple(sorted(written)))
                if brokerage is None
                else ("brokerage_audit", brokerage)
            )
        output.write_text(json.dumps(report))
        return 0

    monkeypatch.setattr(refresh, "_start_cohort_collection", start)
    monkeypatch.setattr(refresh, "_finalize_cohort_collection", publish)
    monkeypatch.setattr(
        refresh,
        "_terminate_cohort_processes",
        lambda items: events.append(("cleanup", len(items))),
    )
    monkeypatch.setattr(refresh, "run_command", command)

    def run(*, attempts=1, workers=1):
        return pipeline.run_bounded_pipeline(
            root,
            manifest,
            sources,
            page_cap=400,
            concurrency=1,
            attempts_this_run=attempts,
            env_file=None,
            source_workers=workers,
        )

    return SimpleNamespace(
        root=root,
        manifest=manifest,
        gates=gates,
        mutations=mutations,
        events=events,
        commands=commands,
        run=run,
        gate_calls=gate_calls,
    )


@pytest.mark.parametrize("closed_pipeline", [("essex-realty", "svn")], indirect=True)
def test_essex_history_hold_keeps_healthy_sibling_running(closed_pipeline, monkeypatch):
    case = closed_pipeline
    monkeypatch.setattr(refresh, "database_target_fingerprint", lambda _env: {"value": TARGET})
    assert case.run(attempts=3) == ["essex-realty"]
    assert case.manifest["sources"]["essex-realty"]["state"] == "gate_blocked"
    assert case.events.count(("identity", "essex-realty")) == 1
    assert case.events.count(("collect", "essex-realty")) == 1
    assert ("write", "essex-realty") not in case.events
    assert ("dryrun", "essex-realty") not in case.events
    assert ("write", "svn") in case.events
    assert case.manifest["sources"]["svn"]["readback"]["ok"] is True
    assert case.manifest["pipeline"]["units"][0]["state"] == "verified"


@pytest.mark.parametrize("closed_pipeline", [("essex-realty", "svn")], indirect=True)
def test_essex_clear_runs_one_identity_probe_and_continues(closed_pipeline, monkeypatch):
    case = closed_pipeline
    case.mutations["identity_conflicts"] = 0
    monkeypatch.setattr(refresh, "database_target_fingerprint", lambda _env: {"value": TARGET})
    assert case.run() == []
    assert case.events.count(("identity", "essex-realty")) == 1
    assert ("write", "essex-realty") in case.events
    assert ("write", "svn") in case.events


@pytest.mark.parametrize("closed_pipeline", [("essex-realty", "svn")], indirect=True)
def test_essex_identity_query_error_is_global(closed_pipeline, monkeypatch):
    case = closed_pipeline
    monkeypatch.setattr(refresh, "database_target_fingerprint", lambda _env: {"value": TARGET})
    case.mutations["identity_error"] = True
    with pytest.raises(refresh.GlobalStageError, match="identity probe failed"):
        case.run()
    assert ("write", "essex-realty") not in case.events
    assert case.manifest["sources"]["essex-realty"].get("state") != "gate_blocked"


def test_preseal_hold_writes_nothing_while_other_unit_gets_full_audit_and_readback(
    closed_pipeline,
):
    case = closed_pipeline
    assert case.run(attempts=3) == ["cbre"]
    held = case.manifest["sources"]["cbre"]
    assert held["state"] == "gate_blocked"
    assert ("write", "cbre") not in case.events
    assert ("dryrun", "cbre") not in case.events
    assert case.events.count(("collect", "cbre")) == 1
    assert ("write", "svn") in case.events
    assert case.manifest["sources"]["svn"]["readback"]["ok"] is True
    units = case.manifest["pipeline"]["units"]
    assert len(units) == 1 and units[0]["sources"] == ["svn"]
    assert units[0]["state"] == "verified"
    assert units[0]["unit_id"] == "unit-0001"
    report = json.loads((case.root / units[0]["validation_path"]).read_text())
    assert set(report["queries"]) == set(BROKERAGE_QUERY_NAMES)
    assert case.manifest["pipeline"]["status"] == "partial"
    assert (case.root / "sources/cbre.json").is_file()
    gate = held["gate"]
    assert (
        gate["sha256"]
        == hashlib.sha256((case.root / gate["path"]).read_bytes()).hexdigest()
    )
    assert gate["preseal_binding"] == {
        "collector_git_sha": SHA,
        "database_target_sha256": TARGET,
        "generation_id": case.root.name,
        "artifact_sha256": held["artifact"]["sha256"],
    }


def test_all_preseal_holds_leave_no_database_units_or_writes(closed_pipeline):
    case = closed_pipeline
    case.gates["svn"] = ["first_seen"]
    assert case.run() == ["cbre", "svn"]
    assert case.manifest["sources"]["svn"]["state"] == "baseline_seed_required"
    assert case.manifest["pipeline"]["units"] == []
    assert case.manifest["pipeline"]["active_unit"] is None
    assert case.manifest["pipeline"]["status"] == "partial"
    assert not list((case.root / "pipeline").glob("*/before.json"))
    assert not list((case.root / "pipeline").glob("*/validation.json"))
    assert not list((case.root / "pipeline").glob("unit-*"))
    assert not any(
        event[0] in {"write", "dryrun", "full_audit"} for event in case.events
    )


@pytest.mark.parametrize("outcome", ["mixed", "all_held", "later_global"])
def test_real_coordinator_membership_remains_readable_as_partial_summary(
    closed_pipeline, evidence, outcome
):
    """Real coordinator layout plus the reader's independently bound private proof."""
    case = closed_pipeline
    primary = "svn"
    if outcome == "all_held":
        case.gates["svn"] = ["first_seen"]
    elif outcome == "later_global":
        primary = "cbre"
        case.gates.update(cbre=["ok"], svn=["unknown"])
    if outcome == "later_global":
        with pytest.raises(refresh.GlobalStageError):
            case.run()
    else:
        case.run()
    produced = case.manifest["pipeline"]
    assert all(unit["sources"] for unit in produced["units"])
    assert not list((case.root / "pipeline").glob("unit-0002"))
    setup = pipeline_evidence(
        evidence,
        primary_source=primary,
        second_source="cbre" if primary == "svn" else "svn",
    )
    child, parent = setup["child"], setup["parent"]
    # Keep the strict reader fixture's separately hash-bound audit/readback.
    # Only coordinator membership/state is transported between test generations.
    audit = child["pipeline"]["units"][0]
    child["pipeline"]["units"] = [
        {
            **unit,
            "validation_path": audit["validation_path"],
            "validation_sha256": audit["validation_sha256"],
        }
        for unit in produced["units"]
    ]
    child["pipeline"]["status"] = produced["status"]
    child["pipeline"]["commit_outcome_unknown"] = produced.get(
        "commit_outcome_unknown", False
    )
    child["pipeline"]["active_unit"] = produced["active_unit"]
    for source, checkpoint in case.manifest["sources"].items():
        if produced["source_results"][source]["state"] != "verified":
            child["sources"][source]["state"] = checkpoint["state"]
            child["pipeline"]["source_results"][source] = produced["source_results"][
                source
            ]
            parent["sources"][source]["state"] = "failed_source"
            parent["sources"][source].pop("pipeline_result", None)
    evidence["save"]()
    result = read_pipeline(evidence, [primary, setup["source2"]])
    assert result["verified"] is True and result["complete"] is False
    expected = [] if outcome == "all_held" else [primary]
    assert [row["source_key"] for row in result["per_source_summaries"]] == expected
    assert set(result["failed_source_keys"]) == set(SOURCES) - set(expected)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda report: report.update(generated_for_artifact="/foreign.json"),
        lambda report: report["per_source"].update(
            foreign=copy.deepcopy(report["per_source"]["cbre"])
        ),
        lambda report: report["per_source"]["cbre"].update(verdict="unknown"),
        lambda report: report["summary"].update(mode="dry_run"),
        lambda report: report["summary"].update(torow_errors=1),
        lambda report: report["summary"].update(baseline_updated=True),
        lambda report: report["summary"].update(baseline_update_sources=["cbre"]),
    ],
)
def test_uncertain_preseal_gate_report_stops_every_lane(closed_pipeline, mutate):
    case = closed_pipeline
    case.mutations["gate_report"] = mutate
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)
    assert case.manifest["pipeline"]["status"] == "reconciliation_required"


@pytest.mark.parametrize("verdict", ["hold", "first_seen"])
@pytest.mark.parametrize(
    "field",
    [
        "current_active",
        "baseline_median",
        "effective_floor",
        "floor_policy",
        "verdict",
        "reason",
        "mark_missing_safe",
    ],
)
def test_incomplete_standard_refusal_stops_globally(closed_pipeline, verdict, field):
    case = closed_pipeline
    case.gates["cbre"] = [verdict]
    case.mutations["gate_report"] = lambda report: (
        report["per_source"].get("cbre", {}).pop(field, None)
    )
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize(
    "field,value",
    [
        ("current_active", True),
        ("current_active", -1),
        ("baseline_median", False),
        ("effective_floor", True),
        ("floor_policy", []),
        ("reason", None),
    ],
)
def test_malformed_standard_refusal_stops_globally(closed_pipeline, field, value):
    case = closed_pipeline
    case.mutations["gate_report"] = lambda report: (
        report["per_source"].get("cbre", {}).update({field: value})
    )
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize(
    "verdict,rc", [("hold", 0), ("hold", 1), ("hold", True), ("first_seen", 2)]
)
def test_refusal_requires_exact_expected_command_result(closed_pipeline, verdict, rc):
    case = closed_pipeline
    case.gates["cbre"] = [verdict]
    case.mutations["gate_rc"] = rc
    with pytest.raises(refresh.GlobalStageError):
        case.run()


def test_artifact_change_during_preseal_gate_stops_every_lane(closed_pipeline):
    case = closed_pipeline
    case.mutations["artifact_after_gate"] = lambda path: path.write_text(
        path.read_text() + " "
    )
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


def test_report_change_after_preseal_digest_stops_every_lane(
    closed_pipeline, monkeypatch
):
    case = closed_pipeline
    original = refresh._load_json
    reads = 0

    def load(path):
        nonlocal reads
        value = original(path)
        if path.parent.name == "gates" and path.name == "cbre.json":
            reads += 1
            if reads == 2:
                path.write_text(path.read_text() + " ")
        return value

    monkeypatch.setattr(refresh, "_load_json", load)
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert reads == 2
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize(("verdict", "expected"), [("hold", "gate_blocked"), ("first_seen", "baseline_seed_required")])
def test_hold_after_source_preparation_skips_source_before_sealing(closed_pipeline, monkeypatch, verdict, expected):
    case = closed_pipeline
    case.gates["cbre"] = ["ok"]
    real_prepare = pipeline.prepare_candidate

    def prepare(run_dir, manifest, source):
        result = real_prepare(run_dir, manifest, source)
        case.events.append(("prepared", source))
        if source == "cbre":
            case.gates["cbre"] = [verdict]
        return result

    monkeypatch.setattr(pipeline, "prepare_candidate", prepare)
    assert case.run(workers=2) == ["cbre"]
    assert case.events.index(("prepared", "cbre")) < case.events.index(("gate", "cbre"))
    assert case.manifest["sources"]["cbre"]["state"] == expected
    assert ("write", "cbre") not in case.events
    assert ("write", "svn") in case.events
    assert case.manifest["sources"]["svn"]["readback"]["ok"] is True
    units = case.manifest["pipeline"]["units"]
    assert len(units) == 1 and units[0]["sources"] == ["svn"]
    assert case.events.count(("gate", "cbre")) == 1


def test_later_aggregate_hold_still_stops_before_any_write(closed_pipeline):
    case = closed_pipeline
    case.gates["cbre"] = ["ok", "hold"]
    with pytest.raises(refresh.RefreshError, match="aggregate coverage gate"):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


def test_malformed_final_gate_refusal_remains_global_before_any_write(closed_pipeline):
    case = closed_pipeline
    case.gates["cbre"] = ["hold"]

    def corrupt(report):
        report["per_source"]["cbre"]["reason"] = None

    case.mutations["gate_report"] = corrupt
    with pytest.raises(refresh.GlobalStageError, match="unrecognized pre-seal source gate refusal"):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn", "srs")], indirect=True)
@pytest.mark.parametrize("exact", [True, False])
def test_rollback_between_ready_writes_requires_exact_evidence(closed_pipeline, monkeypatch, exact):
    case = closed_pipeline
    case.gates["cbre"] = ["ok"]
    command = refresh.run_command

    def fail_middle_write(argv, log, **kwargs):
        if "cre_ingest.py" in argv and "--dry-run" not in argv:
            source = Path(argv[argv.index("--in") + 1]).stem
            if source == "svn":
                case.events.append(("rollback", source))
                return 1
        rc = command(argv, log, **kwargs)
        if "--expected-settlement-source" in argv:
            assert argv[argv.index("--expected-settlement-source") + 1] == "svn"
            path = Path(argv[argv.index("--out") + 1])
            report = json.loads(path.read_bytes())
            key = argv[argv.index("--expected-artifact-run-key") + 1]
            probe = {
                "database_target_sha256": TARGET,
                "artifact_run_key_sha256": hashlib.sha256(key.encode()).hexdigest(),
                "attempt_id": argv[argv.index("--expected-ingest-attempt") + 1],
            }
            report["generated_at"] = refresh.utc_now()
            report["artifact_run_probe"] = probe
            report["queries"]["artifact_run_jobs"] = [{"matching_jobs": "0"}]
            report["atomic_settlement_probe"] = {
                **probe, "source": "svn", "generation_id": case.root.name,
            }
            if exact:
                report["queries"]["atomic_settlement"] = [
                    {"matching_jobs": "0", "matching_generations": "0"}
                ]
            path.write_text(json.dumps(report))
        return rc

    monkeypatch.setattr(refresh, "run_command", fail_middle_write)
    if exact:
        assert case.run(workers=4) == ["svn"]
    else:
        with pytest.raises(refresh.GlobalStageError):
            case.run(workers=4)
    state = case.manifest["pipeline"]
    assert state["source_results"]["cbre"]["state"] == "verified"
    assert case.events.count(("rollback", "svn")) == 1
    assert [s for event, s in case.events if event == "write"] == (
        ["cbre", "srs"] if exact else ["cbre"]
    )
    if exact:
        prior, refused, later = state["units"]
        assert [u["state"] for u in (prior, refused, later)] == ["verified", "source_held", "verified"]
        # Each load is compared with its own brokerage, never with a neighbour's report.
        before = json.loads((case.root / later["before_path"]).read_text())
        assert before["audit_brokerage"] == "srs" and later["before_path"] != prior["validation_path"]
        assert case.manifest["sources"]["srs"]["readback"]["ok"] is True
        assert state["status"] == "partial"
    else:
        assert state["status"] == "reconciliation_required"


@pytest.mark.parametrize("fault", ["dryrun_rc", "ingest_rc"])
def test_database_or_dryrun_failure_is_never_demoted(closed_pipeline, fault):
    case = closed_pipeline
    case.gates["cbre"] = ["ok"]
    case.mutations[fault] = 1
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert case.manifest["pipeline"]["status"] == "reconciliation_required"


@pytest.mark.parametrize("fault", ["missing_query", "wrong_generation"])
def test_eligible_unit_still_rejects_incomplete_audit_or_foreign_readback(
    closed_pipeline, fault
):
    case = closed_pipeline
    if fault == "missing_query":
        case.mutations["validation"] = lambda report: report["queries"].pop(
            "duplicates"
        )
    else:
        case.mutations["validation"] = lambda report: report["queries"][
            "freshness_generations"
        ][0].update(generation_id="foreign")
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert ("write", "cbre") not in case.events
    assert (
        case.manifest["pipeline"]["source_results"].get("svn", {}).get("state")
        != "verified"
    )


def test_retained_terminal_hold_releases_pending_budget_without_deleting_evidence(
    closed_pipeline, monkeypatch
):
    case = closed_pipeline
    budget = replace(pipeline.PipelineBudget(), soft_bytes=1, output_reservation=1)
    monkeypatch.setattr(pipeline, "PipelineBudget", lambda: budget)
    assert case.run() == ["cbre"]
    assert ("write", "svn") in case.events
    assert (case.root / "sources/cbre.json").stat().st_size > budget.soft_bytes
    assert (case.root / "gates/cbre.json").is_file()


def test_retained_terminal_hold_does_not_bypass_actual_free_disk_guard(
    closed_pipeline, monkeypatch
):
    case = closed_pipeline
    budget = replace(pipeline.PipelineBudget(), soft_bytes=1, output_reservation=1)
    monkeypatch.setattr(pipeline, "PipelineBudget", lambda: budget)

    def disk(_path):
        held = case.manifest["sources"]["cbre"].get("state") == "gate_blocked"
        return SimpleNamespace(free=budget.min_free_bytes if held else 10 * 1024**3)

    monkeypatch.setattr(pipeline.shutil, "disk_usage", disk)
    with pytest.raises(refresh.GlobalStageError, match="disk/output admission"):
        case.run()
    assert (case.root / "sources/cbre.json").is_file()
    assert ("write", "svn") not in case.events


@pytest.mark.parametrize("forged_raw_hold", [False, True])
def test_standard_ok_with_hold_exit_code_is_uncertain(closed_pipeline, forged_raw_hold):
    case = closed_pipeline
    case.gates["cbre"] = ["ok"]
    case.mutations["gate_rc"] = 2
    if forged_raw_hold:
        case.mutations["gate_report"] = lambda report: report["per_source"][
            "cbre"
        ].update(raw_verdict="hold")
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize("field", ["run_id", "collector_git_sha", "database_target"])
def test_manifest_identity_change_during_gate_stops_every_lane(closed_pipeline, field):
    case = closed_pipeline
    target = case.manifest["preflight"] if field == "database_target" else case.manifest
    case.mutations["artifact_after_gate"] = lambda _path: target.update(
        {
            field: {"algorithm": "sha256", "value": "e" * 64}
            if field == "database_target"
            else "foreign"
        }
    )
    with pytest.raises(refresh.GlobalStageError):
        case.run()
    assert not any(event[0] == "write" for event in case.events)


@pytest.mark.parametrize(
    "source,subset", [("interra-realty", False), ("daum-commercial", True)]
)
@pytest.mark.parametrize("proof_refused", [False, True])
def test_preseal_accepts_maintained_admission_rewrite_of_raw_hold(
    tmp_path, monkeypatch, source, subset, proof_refused
):
    root = tmp_path / "run"
    (root / "sources").mkdir(parents=True)
    manifest = refresh.new_manifest(
        root,
        git_sha=SHA,
        git_dirty=False,
        sources=(source,),
        page_cap=400,
        concurrency=1,
        pipeline=True,
        database_target={"algorithm": "sha256", "value": TARGET},
        admit_current_inventory_sources=[] if subset else [source],
        admit_daum_verified_subset=subset,
        daum_subset_policy="tenure-and-empty-title-v2" if subset else "tenure-only-v1",
    )
    artifact = root / "sources" / (source + ".json")
    # DAUM's source gate inspects the already-validated artifact for fallback
    # witnesses, so the closed fixture must remain valid JSON.
    artifact.write_text(json.dumps({"sources": []}) if subset else "closed already-validated artifact")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    manifest["sources"][source]["artifact"] = {
        "path": str(artifact.relative_to(root)),
        "sha256": digest,
    }
    report = {
        "generated_for_artifact": str(artifact),
        "per_source": {source: {"verdict": "hold", "mark_missing_safe": False}},
        "summary": {
            "mode": "live",
            "torow_errors": 0,
            "baseline_updated": False,
            "baseline_update_sources": [],
        },
    }
    monkeypatch.setattr(refresh, "git_identity", lambda: (SHA, False))
    monkeypatch.setattr(pipeline, "require_pipeline_owner", lambda *args: None)

    def gate_command(argv, _log, **kwargs):
        assert "--expected-db-target-sha256" in argv and TARGET in argv
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(report))
        return 2

    def admission_worker(_root, action, arguments):
        assert action == "admit"
        if proof_refused:
            raise refresh.GlobalStageError("current-inventory admission refused")
        rewritten = copy.deepcopy(arguments["report"])
        rewritten["per_source"][source].update(
            verdict=refresh.current_inventory.DAUM_SUBSET_VERDICT
            if subset
            else refresh.current_inventory.VERDICT,
            raw_verdict="hold",
            reason="closed admitted proof",
        )
        path = root / "rewritten-gate.json"
        path.write_text(json.dumps(rewritten))
        return {
            "report_path": str(path),
            "sha256": refresh.sha256_file(path),
            "scope": {
                "kind": "collector_registry_verified_subset"
                if subset
                else "collector_registry_additive_current_inventory",
                "whole_source_coverage": False,
                "source_keys": manifest["scope"]["source_keys"],
            },
        }

    monkeypatch.setattr(refresh, "run_command", gate_command)
    monkeypatch.setattr(refresh, "run_artifact_compute", admission_worker)
    monkeypatch.setattr(refresh, "artifact_compute_enabled", lambda: True)
    if subset:
        import daum.identity_sql as daum_identity

        def identity_probe(path, artifact_sha, generation, producer, target, env_file):
            assert (path, artifact_sha, generation, producer, target, env_file) == (
                artifact, digest, manifest["run_id"], SHA, TARGET, None
            )
            return {"synthetic": "identity-probe"}

        monkeypatch.setattr(daum_identity, "run_cohort_probe", identity_probe)
    if proof_refused:
        with pytest.raises(
            refresh.GlobalStageError, match="current-inventory admission refused"
        ):
            pipeline.preseal_source_gate(root, manifest, source, None)
        if subset:
            assert manifest["sources"][source]["daum_identity_probe"] == {"synthetic": "identity-probe"}
        return
    assert pipeline.preseal_source_gate(root, manifest, source, None) is True
    if subset:
        assert manifest["sources"][source]["daum_identity_probe"] == {"synthetic": "identity-probe"}
    gate = manifest["sources"][source]["gate"]
    assert gate["rc"] == 2 and gate["raw_verdict"] == "hold"
    assert gate["verdict"] != "hold"
    assert manifest["sources"][source]["state"] == "gated"
