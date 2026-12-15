"""One full audit per batch, and no write after a batch that stopped before it."""

import json
import os
import signal

import cre_checkpoint_refresh as refresh
import cre_validate
import pytest
from recovery import batch_audit
from test_cre_pipeline_preseal_gate import TARGET
from test_cre_pipeline_preseal_gate import closed_pipeline as _closed_pipeline
from test_cre_preflight_validation_profile import (
    configure_checkpoint,
    declared_full,
    reduced,
)

closed_pipeline = _closed_pipeline
FEEDS = ("cbre", "cbre-dealflow", "svn")


def bad_urls(count):
    return [{"check_name": "image_bad_url", "count": str(count)}]


def marker(case):
    return case.root.parent / refresh.PENDING_BATCH_AUDIT


@pytest.fixture
def batch(closed_pipeline):
    closed_pipeline.gates.update({source: ["ok"] for source in closed_pipeline.gates})
    return closed_pipeline


@pytest.mark.parametrize("closed_pipeline", [FEEDS], indirect=True)
def test_batch_checks_each_brokerage_then_runs_one_full_audit(batch):
    seen, owed_at_write = [], []
    batch.mutations["write"] = lambda: owed_at_write.append(marker(batch).exists())

    def audit(report, written):
        seen.append(marker(batch).exists())
        report["queries"]["inventory_only_index"] = [
            {"source_key": "cbre-dealflow", "active": "0", "latest_batch_active": "0",
             "scope_watermark_at": "2026-07-29 12:02:00Z"}
        ]

    batch.mutations["audit"] = audit
    assert batch.run() == []
    order = [event for event in batch.events if event[0] in {"write", "brokerage_audit", "full_audit"}]
    assert order == [
        ("brokerage_audit", "cbre"), ("write", "cbre"), ("brokerage_audit", "cbre"),
        # The second CBRE feed shares identities with the first, so both are one scope.
        ("brokerage_audit", "cbre"), ("write", "cbre-dealflow"), ("brokerage_audit", "cbre"),
        ("brokerage_audit", "svn"), ("write", "svn"), ("brokerage_audit", "svn"),
        ("full_audit", tuple(sorted(FEEDS))),
    ]
    # The debt is on disk from before the first write until the full audit is judged.
    assert seen == [False] + [True] * 6 and owed_at_write == [True] * 3
    assert not marker(batch).exists()
    audit = batch.manifest["pipeline"]["batch_audit"]
    assert (audit["status"], audit["failures"], audit["commit_sequence"]) == ("passed", [], 3)
    assert batch.manifest["pipeline"]["status"] == "complete"
    assert batch_audit.passed_audit(batch.root, batch.manifest)["validation_profile"] == "full"


@pytest.mark.parametrize("closed_pipeline", [("svn",)], indirect=True)
def test_single_source_run_keeps_its_full_audit_and_owes_nothing(batch):
    assert batch.run() == []
    audits = [event[0] for event in batch.events if event[0].endswith("_audit")]
    assert audits == ["full_audit"]
    assert "batch_audit" not in batch.manifest["pipeline"]
    assert not marker(batch).exists()


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
@pytest.mark.parametrize("hidden", [False, True])
def test_fault_outside_every_loaded_brokerage_fails_the_batch(batch, hidden):
    """Including one that an improvement in a loaded brokerage would cancel out."""
    start = batch.root / "pre-validation.json"
    report = json.loads(start.read_text())
    report["queries"]["bad_child_urls"] = bad_urls(5 if hidden else 0)
    start.write_text(json.dumps(report))
    batch.manifest["preflight"]["validation_sha256"] = refresh.sha256_file(start)

    def counts(report, written):
        scope = report.get("audit_brokerage")
        if scope is None:
            found = 5 if hidden else 2
        else:
            # SVN's own load repairs two of its five bad URLs in the hidden case.
            found = (3 if "svn" in written else 5) if hidden and scope == "svn" else 0
        report["queries"]["bad_child_urls"] = bad_urls(found)

    batch.mutations["audit"] = counts
    with pytest.raises(refresh.GlobalStageError, match="full batch audit failed"):
        batch.run()
    state = batch.manifest["pipeline"]
    assert [unit["state"] for unit in state["units"]] == ["verified", "verified"]
    assert state["status"] == "reconciliation_required"
    assert state["batch_audit"]["status"] == "failed"
    assert any("bad_child_urls" in failure for failure in state["batch_audit"]["failures"])
    assert batch.manifest["validation"]["quality_no_regression"] is False
    assert not marker(batch).exists()
    with pytest.raises(ValueError, match="no passed full audit"):
        batch_audit.passed_audit(batch.root, batch.manifest)


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
def test_batch_compares_orphans_only_in_database_wide_reports(batch):
    def add_orphan(report, written):
        if report.get("audit_brokerage") is not None:
            assert "orphans" not in report["queries"]
            assert "search_smoke" not in report["queries"]
        elif written:
            report["queries"]["orphans"] = [{"child_type": "images", "orphan_rows": "1"}]

    batch.mutations["audit"] = add_orphan
    with pytest.raises(refresh.GlobalStageError, match="full batch audit failed"):
        batch.run()

    debt = batch.manifest["pipeline"]["batch_audit"]
    assert debt["status"] == "failed"
    assert any("orphans" in failure for failure in debt["failures"])
    assert not marker(batch).exists()


def rewrite_audit(root, child, *, rebind=True, **changes):
    path = root / "batch-audit.json"
    report = {**json.loads(path.read_text()), **changes}
    path.write_text(json.dumps({key: value for key, value in report.items() if value is not None}))
    if rebind:
        child["pipeline"]["batch_audit"]["sha256"] = refresh.sha256_file(path)


def kill_during_second_write(case):
    """Leave the files a SIGKILL leaves: no exception handler or finally block runs."""
    pid = os.fork()
    if pid == 0:
        try:
            case.mutations["audit"] = lambda _report, written: (
                os.kill(os.getpid(), signal.SIGKILL) if len(written) == 2 else None
            )
            case.run()
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
@pytest.mark.parametrize("fault", [False, True])
def test_killed_batch_forces_a_full_audit_before_the_next_write(
    batch, tmp_path, monkeypatch, fault
):
    kill_during_second_write(batch)
    record = json.loads(marker(batch).read_text())
    assert record["runId"] == batch.root.name and record["targetSha256"] == TARGET
    assert record["beforeSha256"] == batch.manifest["preflight"]["validation_sha256"]
    assert json.loads((batch.root / "manifest.json").read_text())["status"] == "running"

    # Any other listing writer, and any other batch, is refused outright.
    lock = tmp_path / "private.lock"
    with pytest.raises(refresh.LockHeldError, match="still owes its full database audit"):
        refresh.SharedLock(lock).acquire()
    with pytest.raises(refresh.GlobalStageError, match="still owes its full audit"):
        batch_audit.owe(batch.root, {**batch.manifest, "pipeline": {}}, lambda: None)
    elsewhere = {"shared_lock": str(lock), "database_target": {"algorithm": "sha256", "value": "f" * 64}}
    with pytest.raises(refresh.GlobalStageError, match="another database target"):
        batch_audit.settle_stopped_batch(batch.root, {"preflight": elsewhere}, None, lambda: None)

    argv, calls, collected = configure_checkpoint(monkeypatch, tmp_path, reduced())
    monkeypatch.setattr(
        refresh, "database_target_fingerprint",
        lambda _: {"algorithm": "sha256", "value": TARGET},
    )
    write_reduced = refresh.run_command

    def command(argv, log, **kwargs):
        rc = write_reduced(argv, log, **kwargs)
        if "cre_validate.py" in str(argv) and "--profile" not in argv:
            report = declared_full()
            report["queries"].update(
                bad_child_urls=bad_urls(1 if fault else 0),
                inventory_generation_fingerprints=[
                    {
                        "source_key": source,
                        "row_count": "0",
                        "active_row_count": "0",
                        "classified_row_count": "0",
                        "unclassified_row_count": "0",
                    }
                    for source in refresh.SOURCE_KEYS
                ],
            )
            path = argv[argv.index("--out") + 1]
            with open(path, "w") as stream:
                json.dump(report, stream)
        return rc

    monkeypatch.setattr(refresh, "run_command", command)
    if fault:
        with pytest.raises(refresh.GlobalStageError, match="failed its full audit"):
            refresh.main(argv)
        assert collected == []
    else:
        assert refresh.main(argv) == 0
        assert collected == [True]
    audits = [call for call in calls if "cre_validate.py" in str(call)]
    assert "--profile" not in audits[0] and "--brokerage" not in audits[0]
    (path,) = (tmp_path / "runs").glob("*/manifest.json")
    paid = json.loads(path.read_text())["preflight"]["stopped_batch_audit"]
    assert paid["run_id"] == batch.root.name
    assert paid["status"] == ("failed" if fault else "passed")
    assert not marker(batch).exists()


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
@pytest.mark.parametrize(
    "fault", ["missing_baseline", "rebound_baseline", "changed_target", "escaped_unit", "linked_unit"]
)
def test_stopped_batch_incomplete_evidence_keeps_debt(batch, tmp_path, monkeypatch, fault):
    kill_during_second_write(batch)
    record_bytes = marker(batch).read_bytes()
    manifest_path = batch.root / "manifest.json"
    stopped = json.loads(manifest_path.read_bytes())
    baseline = batch.root / stopped["preflight"]["validation_path"]
    first = stopped["pipeline"]["units"][0]
    if fault == "missing_baseline":
        baseline.unlink()
    elif fault == "rebound_baseline":
        baseline.write_bytes(baseline.read_bytes() + b"\n")
        stopped["preflight"]["validation_sha256"] = refresh.sha256_file(baseline)
    elif fault == "changed_target":
        stopped["preflight"]["database_target"]["value"] = "f" * 64
    else:
        original = batch.root / first["before_path"]
        external = tmp_path / "other-before.json"
        original.rename(external)
        if fault == "escaped_unit":
            first["before_path"] = "../other-before.json"
        else:
            original.symlink_to(external)
    manifest_path.write_text(json.dumps(stopped))

    argv, calls, collected = configure_checkpoint(monkeypatch, tmp_path, reduced())
    monkeypatch.setattr(
        refresh, "database_target_fingerprint", lambda _: {"algorithm": "sha256", "value": TARGET}
    )
    with pytest.raises(refresh.GlobalStageError, match="full batch audit incomplete"):
        refresh.main(argv)

    assert collected == []
    assert all("cre_validate.py" not in str(command) for command in calls)
    assert marker(batch).read_bytes() == record_bytes
    (path,) = (tmp_path / "runs").glob("*/manifest.json")
    assert "stopped_batch_audit" not in json.loads(path.read_bytes())["preflight"]


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
def test_batch_requires_its_original_debt_before_every_write(batch):
    record = marker(batch)

    def change_debt():
        pending = json.loads(record.read_bytes())
        pending["beforeSha256"] = "f" * 64
        record.write_text(json.dumps(pending))

    batch.mutations["write"] = change_debt
    with pytest.raises(refresh.GlobalStageError, match="audit debt changed before a write"):
        batch.run()

    assert len([event for event in batch.events if event[0] == "write"]) == 1
    assert json.loads(record.read_bytes())["beforeSha256"] == "f" * 64


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
def test_unfinished_audit_keeps_the_debt(batch):
    command = refresh.run_command

    def fail_full_audit(argv, log, **kwargs):
        rc = command(argv, log, **kwargs)
        return 1 if "batch-audit.json" in str(argv) else rc

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(refresh, "run_command", fail_full_audit)
        with pytest.raises(refresh.GlobalStageError, match="did not complete"):
            batch.run()
    assert marker(batch).exists()
    assert batch.manifest["pipeline"]["batch_audit"] == {"status": "pending"}


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
def test_finding_a_brokerage_check_reported_is_not_charged_to_the_next_run(batch):
    """A failed check fails its own batch; the forced audit still catches the rest."""
    def svn_fault(report, written):
        if report.get("audit_brokerage") == "svn" and "svn" in written:
            report["queries"]["bad_child_urls"] = bad_urls(2)

    batch.mutations["audit"] = svn_fault
    with pytest.raises(refresh.GlobalStageError, match="final validation"):
        batch.run()
    assert marker(batch).exists()
    expected = batch_audit.expected_report(batch.root, batch.manifest)
    (row,) = expected["queries"]["bad_child_urls"]
    assert row["count"] == 2


@pytest.mark.parametrize("closed_pipeline", [("cbre", "svn")], indirect=True)
@pytest.mark.parametrize(
    "spoil",
    [
        lambda root, child: child["pipeline"].pop("batch_audit"),
        lambda root, child: child["pipeline"]["batch_audit"].update(status="pending"),
        lambda root, child: child["pipeline"]["batch_audit"].update(failures=["x"]),
        lambda root, child: child["pipeline"].update(commit_sequence=9),
        lambda root, child: child["pipeline"]["units"][-1].update(finished_at="2999-01-01T00:00:00+00:00"),
        lambda root, child: rewrite_audit(root, child, rebind=False, edited=True),
        lambda root, child: rewrite_audit(
            root, child, validation_profile="brokerage", audit_brokerage="svn",
            audit_scope=cre_validate.VALIDATION_AUDIT_SCOPES["brokerage"]),
        lambda root, child: rewrite_audit(root, child, validation_profile=None, audit_scope=None),
    ],
    ids=["absent", "pending", "findings", "later_write", "before_last_load", "changed",
         "brokerage_report", "undeclared_report"],
)
def test_only_the_passed_full_audit_of_every_load_is_accepted(batch, spoil):
    assert batch.run() == []
    batch_audit.passed_audit(batch.root, batch.manifest)
    spoil(batch.root, batch.manifest)
    with pytest.raises(ValueError):
        batch_audit.passed_audit(batch.root, batch.manifest)


@pytest.mark.parametrize("name", sorted(cre_validate.queries_for_profile()))
def test_every_family_is_scoped_or_declared_database_wide(name):
    sql = cre_validate.queries_for_profile()[name]
    scoped = cre_validate.queries_for_profile(cre_validate.BROKERAGE_PROFILE)
    if name in cre_validate.GLOBAL_ONLY_QUERY_NAMES:
        assert name not in scoped
        with pytest.raises(ValueError, match="cannot be limited to one brokerage"):
            cre_validate._scope_to_brokerage(name, sql, "jll")
        return
    assert name in scoped
    if name in cre_validate._FAMILIES_WITHOUT_BROKERAGE:
        assert cre_validate._scope_to_brokerage(name, sql, "jll") == sql
        return
    assert cre_validate._scope_to_brokerage(name, sql, "jll") != sql
    with pytest.raises(ValueError, match="cannot be limited to one brokerage"):
        cre_validate._scope_to_brokerage(name, "SELECT 1", "jll")


def test_shared_projection_is_filled_only_for_the_audited_brokerage(monkeypatch):
    queries = cre_validate.queries_for_profile(cre_validate.BROKERAGE_PROFILE)
    cre_validate._build_query_batch_script(queries, share_projection=True, brokerage="jll")
    shared = cre_validate._shared_validation_queries

    def unanchored(selected):
        projection, variants = shared(selected)
        fill = variants["source_counts"].replace("ON b.id = l.brokerage_id", "ON l.brokerage_id = b.id")
        return projection, {**variants, "source_counts": fill}

    monkeypatch.setattr(cre_validate, "_shared_validation_queries", unanchored)
    with pytest.raises(ValueError, match="cannot be limited to one brokerage: source_counts"):
        cre_validate._build_query_batch_script(queries, share_projection=True, brokerage="jll")


def test_brokerage_scope_never_spans_two_brokerages():
    assert {batch_audit.brokerage_for((source,)) for source in ("jll", "jll-investor")} == {"jll"}
    with pytest.raises(ValueError, match="exactly one brokerage"):
        batch_audit.brokerage_for(("jll", "svn"))


def test_unreadable_debt_refuses_every_run(tmp_path):
    path = tmp_path / refresh.PENDING_BATCH_AUDIT
    path.write_text('{"schema": "other"}')
    path.chmod(0o600)
    with pytest.raises(refresh.GlobalStageError, match="record is invalid"):
        batch_audit.read_pending(tmp_path / "private.lock")
