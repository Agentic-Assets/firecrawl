"""Staged inputs that would otherwise abort the whole ingest transaction.

One listing value that PostgreSQL rejects during COPY or the upsert aborts the
single ingest transaction and loses every source's rows for the run. These
tests cover a value outside its database domain in one pass shadowing a valid
value for the same property in the other pass (the merged row stages NULL).

Hermetic: the real ``cre_ingest.py --dry-run`` CLI, no database or network.
The matching disposable PostgreSQL proof is recorded with the change.
"""

from __future__ import annotations

import math

import pytest

import cre_ingest
from test_ingest_stage_contract import (
    DB_REJECTED_VALUES,
    _artifact,
    _listing,
    _write,
    parse_copy,
    raw_passes,
    run_dry_ingest,
)


def _stage(tmp_path, listings, *, transactions=("sale", "lease")):
    tmp_path.mkdir(parents=True, exist_ok=True)
    artifact = _write(tmp_path / "a.json", _artifact(listings, transactions=transactions))
    proc, sql = run_dry_ingest(tmp_path, [artifact])
    assert proc.returncode == 0, proc.stderr[-2000:]
    columns, rows = parse_copy(sql, "_stage")
    return proc, sql, [dict(zip(columns, row)) for row in rows]


# --------------------------------------------------------------------------
# Merge: an out-of-domain value never shadows a valid one
# --------------------------------------------------------------------------

# A valid value for each DB_REJECTED_VALUES field, as the other pass reports it.
VALID_VALUES = {
    "floors": 3,
    "units": 12,
    "parkingSpaces": 40,
    "termMinMonths": 12,
    "grm": 12.5,
    "clearHeightFt": 32,
    "numRooms": 80,
}


@pytest.mark.parametrize("bad_pass", ["sale", "lease"])
@pytest.mark.parametrize(
    "field,bad,column", DB_REJECTED_VALUES, ids=[c for _f, _v, c in DB_REJECTED_VALUES]
)
def test_valid_value_wins_over_an_out_of_domain_value_in_either_pass_order(
    tmp_path, field, bad, column, bad_pass
):
    good = VALID_VALUES[field]
    sale, lease = _listing("hanley", 0, "sale"), _listing("hanley", 0, "lease")
    (sale if bad_pass == "sale" else lease)[field] = bad
    (lease if bad_pass == "sale" else sale)[field] = good
    for order in ("sale_first", "lease_first"):
        passes = [sale, lease] if order == "sale_first" else [lease, sale]
        proc, _sql, (record,) = _stage(tmp_path / order, passes)
        assert record["transaction_type"] == "sale_or_lease"
        assert record[column] == str(good), (order, record[column])
        # Nothing staged was cleared, so nothing is reported as cleared.
        assert "outside their database domain" not in proc.stderr
        assert {p["transactionMode"]: p[field] for p in raw_passes(record["raw_data"])} == {
            bad_pass: bad,
            "lease" if bad_pass == "sale" else "sale": good,
        }


def test_out_of_domain_in_both_passes_clears_once_and_keeps_the_row(tmp_path):
    sale, lease = _listing("hanley", 0, "sale"), _listing("hanley", 0, "lease")
    sale["floors"], lease["floors"] = 2.5, 3.5
    _proc, _sql, (record,) = _stage(tmp_path, [sale, lease])
    assert record["floors"] is None and record["transaction_type"] == "sale_or_lease"
    assert (
        "warning: hanley: cleared 1 staged value(s) outside their database domain "
        "to NULL (floors=1)"
    ) in _proc.stderr


def test_first_valid_value_still_wins_when_both_passes_are_valid(tmp_path):
    sale, lease = _listing("hanley", 0, "sale"), _listing("hanley", 0, "lease")
    sale["floors"], lease["floors"] = 3, 4
    _proc, _sql, (record,) = _stage(tmp_path, [sale, lease])
    assert record["floors"] == "3"


def _in_domain(domain, candidates):
    return next(v for v in candidates if cre_ingest.stage_value_in_domain(v, domain))


def _out_of_domain(domain, candidates):
    return next(v for v in candidates if not cre_ingest.stage_value_in_domain(v, domain))


@pytest.mark.parametrize("column", sorted(cre_ingest.STAGE_VALUE_DOMAINS))
def test_merge_rows_never_lets_an_out_of_domain_value_shadow_a_valid_one(column):
    """Every STAGE_VALUE_DOMAINS column, both orders, straight through merge_rows."""
    domain = cre_ingest.STAGE_VALUE_DOMAINS[column]
    good = _in_domain(domain, [5, 0.25, 1, 50])
    bad = _out_of_domain(domain, [2.5, -1, 1000, 2**31, math.nan])
    for first, second in ((bad, good), (good, bad)):
        rows = [
            cre_ingest.to_row(_listing("hanley", 0, mode), {}, "2026-11-02T06:00:00Z")
            for mode in ("sale", "lease")
        ]
        rows[0][column], rows[1][column] = first, second
        assert cre_ingest.merge_rows(rows[0], rows[1])[column] == good, (column, first, second)
