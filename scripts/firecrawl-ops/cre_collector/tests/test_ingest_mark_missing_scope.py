"""Legacy --mark-missing retirement scope on artifacts that are not full snapshots.

The legacy ``--mark-missing`` path retires every live listing of an eligible
brokerage that the run did not stage. Eligibility checks errors, truncation,
the staged-row floor and folded-source coverage, but not whether the artifact
enumerated the whole source: ``strict_full_source_scope()`` (mode ``full``,
both transactions, no per-source cap, count parity) guards the newer absence
consumers only. Production callers pass ``--transaction=both --max-items=0``
and gate with cre_gate.py, so this is defense in depth against a manual or
future caller. The baseline case proves the fixture is otherwise eligible.
"""

from __future__ import annotations

import pytest

from test_ingest_stage_contract import _artifact, _listing, _write, run_dry_ingest
from test_collect_ingest_dry_run_e2e import retired_slugs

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


def _capped(artifact: dict) -> dict:
    artifact["runMeta"]["maxItemsPerSource"] = 6
    return artifact


def _undercounted(artifact: dict) -> dict:
    # The source reported more listings than the artifact carries.
    for entry in artifact["sources"]:
        entry["listingsCollected"] += 40
    return artifact


@pytest.mark.xfail(
    strict=True,
    reason=(
        "KNOWN GAP: legacy --mark-missing does not apply strict_full_source_scope, "
        "so a partial enumeration retires the brokerage's unseen live listings"
    ),
)
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda: _artifact(_hanley_rows("sale"), transactions=("sale",)), id="sale_only_run"),
        pytest.param(lambda: _capped(_artifact(_hanley_rows("sale") + _hanley_rows("lease"))), id="max_items_capped"),
        pytest.param(lambda: _undercounted(_artifact(_hanley_rows("sale") + _hanley_rows("lease"))), id="collected_exceeds_staged"),
    ],
)
def test_partial_enumeration_never_authorizes_retirement(tmp_path, build):
    assert "hanley" not in _run(tmp_path, build())
