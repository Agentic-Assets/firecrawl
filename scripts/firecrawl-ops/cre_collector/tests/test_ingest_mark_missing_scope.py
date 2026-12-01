"""Legacy --mark-missing retirement scope on artifacts that are not full snapshots.

The legacy ``--mark-missing`` path retires every live listing of an eligible
brokerage that the run did not stage. Besides errors, truncation, the
staged-row floor and folded-source coverage, eligibility requires
``strict_full_source_scope()`` (mode ``full``, both transactions, no
per-source cap, count parity) for every source key of the brokerage, the same
contract the newer absence consumers use. Production callers pass
``--transaction=both --max-items=0`` and gate with cre_gate.py; the baseline
case proves that shape is still reconciled.
"""

from __future__ import annotations

import sys

import pytest

import cre_ingest
from test_ingest_stage_contract import _artifact, _listing, _write, run_dry_ingest
from test_collect_ingest_dry_run_e2e import jobmeta, retired_slugs

FLOOR = "5"


def _hanley_rows(transaction: str, count: int = 6) -> list[dict]:
    return [_listing("hanley", index, transaction) for index in range(count)]


def _run(tmp_path, artifact: dict):
    path = _write(tmp_path / "artifact.json", artifact)
    proc, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", FLOOR)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return retired_slugs(sql)


def test_full_unlimited_both_transaction_snapshot_is_reconciled(tmp_path):
    artifact = _artifact(_hanley_rows("sale") + _hanley_rows("lease"))
    assert _run(tmp_path, artifact) == ["hanley"]


def test_colliers_main_unavailable_members_retire_nothing_and_cannot_update_baseline(
    tmp_path, monkeypatch
):
    import json

    import cre_gate

    rows = [
        _listing(source, index, transaction)
        for source in ("colliers", "colliers-main")
        for transaction, offset in (("sale", 0), ("lease", 6))
        for index in range(offset, offset + 6)
    ]
    artifact = _artifact(rows)
    clean = tmp_path / "clean"
    clean.mkdir()
    assert _run(clean, artifact) == ["colliers"]

    for entry in artifact["sources"]:
        if entry["sourceKey"] == "colliers-main":
            entry["retainedObservations"] = [{
                "schema": "colliers-main-unavailable-v1",
                "httpStatus": 404,
                "id": "usa1152859",
            }]
    unavailable = tmp_path / "unavailable"
    unavailable.mkdir()
    assert _run(unavailable, artifact) == []

    updates = []
    baseline = {source: {"median": 12, "last": 12} for source in ("colliers", "colliers-main")}
    monkeypatch.setattr(cre_gate, "read_baseline", lambda *_: (baseline, "unused", "unused"))
    monkeypatch.setattr(cre_gate, "run_baseline_sql", lambda _psql, _url, sql: updates.append(sql))
    report_path = unavailable / "gate.json"
    monkeypatch.setattr(sys, "argv", [
        "cre_gate.py", "--in", str(unavailable / "artifact.json"), "--apply",
        "--floor", FLOOR, "--update-baseline", "--out", str(report_path),
    ])
    cre_gate.main()
    report = json.loads(report_path.read_text())
    assert report["per_source"]["colliers-main"]["verdict"] == "ok"
    assert report["per_source"]["colliers-main"]["mark_missing_safe"] is False
    assert report["per_brokerage"]["colliers"]["mark_missing_safe"] is False
    assert report["summary"]["baseline_update_sources"] == ["colliers"]
    assert len(updates) == 1 and "colliers-main" not in updates[0]


def _capped(artifact: dict) -> dict:
    artifact["runMeta"]["maxItemsPerSource"] = 6
    return artifact


def _undercounted(artifact: dict) -> dict:
    # The source reported more listings than the artifact carries.
    for entry in artifact["sources"]:
        entry["listingsCollected"] += 40
    return artifact


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda: _artifact(_hanley_rows("sale"), transactions=("sale",)), id="sale_only_run"),
        pytest.param(lambda: _capped(_artifact(_hanley_rows("sale") + _hanley_rows("lease"))), id="max_items_capped"),
        pytest.param(lambda: _undercounted(_artifact(_hanley_rows("sale") + _hanley_rows("lease"))), id="collected_exceeds_artifact_listings"),
    ],
)
def test_partial_enumeration_never_authorizes_retirement(tmp_path, build):
    assert "hanley" not in _run(tmp_path, build())


def _run_in_process(tmp_path, monkeypatch, artifact: dict) -> list[str]:
    """Run the real ``main()`` in dry-run mode so a test can stub one guard."""
    tmp_path.mkdir()
    path = _write(tmp_path / "artifact.json", artifact)
    out_dir = tmp_path / "sql-out"
    monkeypatch.delenv("CRE_ACTIVATE_STATUS", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["cre_ingest.py", "--in", str(path), "--dry-run", "--keep-artifacts", str(out_dir),
         "--mark-missing", "--mark-missing-floor", FLOOR],
    )
    cre_ingest.main()
    return retired_slugs((out_dir / "ingest.sql").read_text(encoding="utf-8"))


_REAL_STRICT_SCOPE = cre_ingest.strict_full_source_scope


def _accept_hanley_scope(data, source_key, **kwargs):
    if source_key != "hanley":
        return _REAL_STRICT_SCOPE(data, source_key, **kwargs)
    return {"observed_at": data["runMeta"]["finishedAt"], "entries": [], "listings": []}


@pytest.mark.parametrize("failure", ["error", "truncated"])
def test_errored_pass_retires_nothing_even_when_strict_scope_accepts_it(
    tmp_path, monkeypatch, capsys, failure
):
    """The errors guard is independent of ``strict_full_source_scope()``.

    Strict scope already refuses an errored or truncated pass, so no artifact
    reaches the errors guard alone. Stubbing strict scope to accept every input
    for that brokerage isolates the guard: removing ``st["errors"]`` from the eligibility check
    makes the errored case retire the brokerage.
    """
    monkeypatch.setattr(cre_ingest, "strict_full_source_scope", _accept_hanley_scope)
    # Control: with strict scope stubbed, a clean snapshot is still reconciled,
    # so the refusal below comes from the errored pass and nothing else.
    clean = _artifact(_hanley_rows("sale") + _hanley_rows("lease"))
    assert _run_in_process(tmp_path / "clean", monkeypatch, clean) == ["hanley"]
    capsys.readouterr()

    errored = _artifact(_hanley_rows("sale") + _hanley_rows("lease"))
    lease = next(e for e in errored["sources"] if e["transaction"] == "lease")
    if failure == "error":
        lease["error"] = "HTTP 503 after retries"
    else:
        lease["truncated"] = True
    assert _run_in_process(tmp_path / failure, monkeypatch, errored) == []
    assert (
        "mark-missing skipped: hanley: 1 errored or truncated source pass(es)"
        in capsys.readouterr().err
    )


def test_zero_staged_brokerage_reports_its_refusal_without_a_job_row(tmp_path):
    """A brokerage that staged, discovered and errored nothing has no _jobmeta
    row, so its refusal is printed to stderr instead of being dropped."""
    artifact = _artifact(_hanley_rows("sale") + _hanley_rows("lease"))
    artifact["sources"] += [
        {"sourceKey": "svn", "transaction": tx, "supported": True,
         "listingsCollected": 0, "truncated": False}
        for tx in ("sale", "lease")
    ]
    path = _write(tmp_path / "artifact.json", artifact)
    proc, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", "0")
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert retired_slugs(sql) == ["hanley"]
    assert "svn" not in jobmeta(sql)
    assert "mark-missing skipped: svn: zero staged rows" in proc.stderr


def test_not_full_scope_refusal_is_reported_on_stderr(tmp_path):
    artifact = _artifact(_hanley_rows("sale"), transactions=("sale",))
    path = _write(tmp_path / "artifact.json", artifact)
    proc, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", FLOOR)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert retired_slugs(sql) == []
    note = "not a full-scope run (hanley: not_unlimited_full_required_transactions)"
    assert f"mark-missing skipped: hanley: {note}" in proc.stderr
    assert jobmeta(sql)["hanley"]["notes"] == f"mark-missing skipped: {note}"


def test_pass_without_a_transaction_fails_closed_with_value_error(tmp_path):
    artifact = _artifact(_hanley_rows("sale") + _hanley_rows("lease"))
    del next(e for e in artifact["sources"] if e["transaction"] == "lease")["transaction"]
    with pytest.raises(ValueError, match="source_pass_coverage_mismatch"):
        cre_ingest.strict_full_source_scope(artifact, "hanley")
    path = _write(tmp_path / "artifact.json", artifact)
    proc, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", FLOOR)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert retired_slugs(sql) == []
    assert "hanley: source_pass_coverage_mismatch" in proc.stderr
