"""Staged inputs that would otherwise abort the whole ingest transaction.

One listing value that PostgreSQL rejects during COPY or the upsert aborts the
single ingest transaction and loses every source's rows for the run. These
tests cover three such inputs on the main staged path:

* a value outside its database domain in one pass shadowing a valid value for
  the same property in the other pass (the merged row stages NULL);
* U+0000 in any staged text, jsonb value or jsonb key (psql cuts the line at a
  NUL, and jsonb rejects the escape ``\\u0000``);
* a date or timestamp of the right shape that PostgreSQL rejects
  (``0000-00-00``, ``2024-02-30``, a fractional or out-of-range UTC offset).

Hermetic: the real ``cre_ingest.py --dry-run`` CLI, no database or network.
The matching disposable PostgreSQL proof is recorded with the change.
"""

from __future__ import annotations

import json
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


# --------------------------------------------------------------------------
# U+0000 in staged text and jsonb
# --------------------------------------------------------------------------


def test_copy_field_replaces_nul_in_text_and_jsonb_and_keeps_clean_values():
    replacement = cre_ingest.NUL_REPLACEMENT
    assert cre_ingest.copy_field("a\x00b") == f"a{replacement}b"
    encoded = cre_ingest.copy_field({"k\x00": ["v\x00", ("t\x00",)], "n": 1})
    assert "\x00" not in encoded and "\\u0000" not in encoded
    assert json.loads(encoded) == {f"k{replacement}": [f"v{replacement}", [f"t{replacement}"]], "n": 1}
    # Clean values encode exactly as before, including a literal backslash-u
    # sequence that only looks like the escape.
    clean = {"text": "path \\u0000 literal", "tab": "a\tb", "list": [1, 2.5, None]}
    assert cre_ingest.copy_field(clean) == (
        json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        .replace("\\", "\\\\")
        .replace("\t", "\\t")
    )
    assert cre_ingest.copy_field("Suite\t200") == "Suite\\t200"


def test_nul_in_text_jsonb_values_and_keys_never_reaches_copy(tmp_path):
    replacement = cre_ingest.NUL_REPLACEMENT
    clean = [_listing("hanley", index, "sale") for index in range(3)]
    _proc, control_sql, control = _stage(tmp_path / "control", clean, transactions=("sale",))
    dirty = [dict(item) for item in clean]
    dirty[0]["description"] = "bad\x00byte"
    dirty[0]["note"] = "raw\x00only"
    dirty[0]["k\x00ey"] = {"nested": ["x\x00y"]}
    proc, sql, records = _stage(tmp_path / "dirty", dirty, transactions=("sale",))
    assert "\x00" not in sql and "\\u0000" not in sql
    assert len(records) == 3
    record = records[0]
    assert record["description"] == f"bad{replacement}byte"
    raw = raw_passes(record["raw_data"])[0]
    assert raw["description"] == f"bad{replacement}byte"
    assert raw["note"] == f"raw{replacement}only"
    assert raw[f"k{replacement}ey"] == {"nested": [f"x{replacement}y"]}
    # The other rows are staged exactly as without the dirty listing.
    assert records[1:] == control[1:]
    assert {k: v for k, v in record.items() if k not in {"description", "raw_data"}} == {
        k: v for k, v in control[0].items() if k not in {"description", "raw_data"}
    }


# --------------------------------------------------------------------------
# Dates and timestamps PostgreSQL rejects
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0000-00-00 00:00:00", None),
        ("0000-01-01", None),
        ("2024-02-30", None),
        ("2023-02-29", None),
        ("2026-13-01T00:00:00Z", None),
        ("2024-02-29", "2024-02-29"),
        ("2026-10-31T12:00:00Z", "2026-10-31"),
        (" 0001-01-01 ", "0001-01-01"),
        ("9999-12-31", "9999-12-31"),
        ("10/31/2026", None),
        (None, None),
    ],
)
def test_iso_date_or_none_returns_only_real_calendar_dates(value, expected):
    assert cre_ingest.iso_date_or_none(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-11-01T10:00:00+05:30:15.5", None),
        ("2026-11-01T10:00:00+20:00", None),
        ("2026-11-01T10:00:00-16:00", None),
        ("2026-11-01T10:00:00+15:59:59", "2026-11-01T10:00:00+15:59:59"),
        ("2026-11-01T10:00:00-05:00", "2026-11-01T10:00:00-05:00"),
        ("2026-11-01T10:00:00Z", "2026-11-01T10:00:00+00:00"),
        ("2026-11-01T10:00:00", "2026-11-01T10:00:00"),
    ],
)
def test_parse_source_lastmod_rejects_utc_offsets_postgres_rejects(value, expected):
    assert cre_ingest.parse_source_lastmod(value) == expected


def test_invalid_dates_and_offsets_stage_null_and_keep_the_row(tmp_path):
    clean = [_listing("hanley", index, "sale") for index in range(4)]
    for item in clean:
        item.update(lastUpdated="2026-10-31T12:00:00Z", detailObservedAt="2026-11-01T10:00:00Z")
    _proc, _sql, control = _stage(tmp_path / "control", clean, transactions=("sale",))
    dirty = [dict(item) for item in clean]
    dirty[0]["lastUpdated"] = "0000-00-00 00:00:00"
    dirty[1]["lastUpdated"] = "2024-02-30"
    dirty[2]["detailObservedAt"] = "2026-11-01T10:00:00+05:30:15.5"
    dirty[3]["dateModified"], dirty[3]["lastUpdated"] = "2026-11-01T10:00:00+20:00", None
    _proc, _sql, records = _stage(tmp_path / "dirty", dirty, transactions=("sale",))
    assert len(records) == 4
    assert [r["updated_date"] for r in records] == [None, None, "2026-10-31", None]
    assert [r["source_lastmod"] for r in records] == [None, None, control[2]["source_lastmod"], None]
    # An unusable observation clock falls back to the artifact finish time.
    assert records[2]["scraped_at"] == "2026-11-02T06:00:00Z"
    assert control[2]["scraped_at"] == "2026-11-01T10:00:00+00:00"
