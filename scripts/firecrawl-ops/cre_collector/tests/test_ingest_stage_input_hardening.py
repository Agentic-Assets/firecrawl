"""Staged inputs that would otherwise abort the whole ingest transaction.

One listing value that PostgreSQL rejects during COPY or the upsert aborts the
single ingest transaction and loses every source's rows for the run. These
tests cover three such inputs on the main staged path:

* a value outside its database domain in one pass shadowing a valid value for
  the same property in the other pass (the merged row stages NULL);
* U+0000 or lone surrogates in optional staged text and JSONB evidence;
* a date or timestamp of the right shape that PostgreSQL rejects
  (``0000-00-00``, ``2024-02-30``, a fractional or out-of-range UTC offset).

Hermetic: the real ``cre_ingest.py --dry-run`` CLI, no database or network.
The matching disposable PostgreSQL proof is recorded with the change.
"""

from __future__ import annotations

import json
import math

import cre_ingest
import pytest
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


@pytest.mark.parametrize("invalid", ["\x00", chr(0xD800), chr(0xDFFF)])
def test_copy_field_refuses_unprojected_text(invalid):
    for value in (f"a{invalid}b", {"key": [invalid]}, {invalid: 1}):
        with pytest.raises(ValueError, match="unrepresentable PostgreSQL"):
            cre_ingest.copy_field(value)


def test_copy_field_keeps_literal_escapes_and_supported_unicode():
    clean = {"text": r"path \u0000 \ud800 \udfff", "unicode": "🦉�", "tab": "a\tb"}
    assert cre_ingest.copy_field(clean) == (
        json.dumps(clean, ensure_ascii=False, separators=(",", ":")).replace("\\", "\\\\")
    )
    assert cre_ingest.copy_field("Suite\t200") == "Suite\\t200"


@pytest.mark.parametrize("invalid", ["\x00", chr(0xD800), chr(0xDFFF)])
@pytest.mark.parametrize("reverse", [False, True])
def test_optional_text_is_projected_without_renaming_keys_or_changing_peers(
    tmp_path, invalid, reverse,
):
    clean = [_listing("hanley", index, "sale") for index in range(3)]
    _proc, _sql, control = _stage(tmp_path / "control", clean, transactions=("sale",))
    dirty = [dict(item) for item in clean]
    collision = [(f"k{invalid}ey", "bad key"), ("k�ey", "valid key")]
    dirty[0].update(
        description=f"bad{invalid}byte",
        note=f"raw{invalid}note",
        propertySubtype=f"business{invalid}park",
        highlights=[r"literal \u0000", invalid, "🦉"],
        extraFacts={
            **dict(reversed(collision) if reverse else collision),
            "nested": {"values": [1, invalid, r"literal \ud800", "🦉", {"ok": "�"}]},
            "good": [r"literal \udfff", {"valid": True}],
        },
    )
    proc, _sql, records = _stage(tmp_path / "dirty", dirty, transactions=("sale",))
    assert "projected optional PostgreSQL text" in proc.stderr
    record = records[0]
    assert record["description"] is None
    assert record["property_subtype"] is None
    assert record["highlights"] is None
    assert json.loads(record["extra_facts"]) == {
        "k�ey": "valid key", "good": [r"literal \udfff", {"valid": True}],
    }
    raw = raw_passes(record["raw_data"])[0]
    assert raw["description"] == "bad�byte" and raw["note"] == "raw�note"
    assert raw["propertySubtype"] == "business�park"
    assert raw["highlights"] == [r"literal \u0000", "�", "🦉"]
    assert raw["extraFacts"] == {
        "k�ey": "valid key",
        "nested": {"values": [1, json.dumps(invalid), r"literal \ud800", "🦉", {"ok": "�"}]},
        "good": [r"literal \udfff", {"valid": True}],
    }
    assert records[1:] == control[1:]


@pytest.mark.parametrize("invalid", ["\x00", chr(0xD800), chr(0xDFFF)])
def test_savills_projects_native_prose_and_scalar_highlights_in_ingest(tmp_path, invalid):
    item = _listing("savills", 0, "sale")
    headline = f"Top{invalid}floor"
    item.update(
        description=headline + "\nNative body",
        highlights=f"Parking\nNear{invalid}transit",
        canonicalUrl=item["url"],
        rawSavillsProperty={
            "ExternalPropertyID": item["id"],
            "MetaInformation": {"CanonicalUrl": "property-detail/synthetic-0"},
            "LongDescription": [
                {"Head": headline, "Body": "Native body"},
                {"Head": "Details", "Body": f"Second{invalid}section"},
                {"Body": r"Literal \u0000"},
            ],
            "WebFeatureList": ["Parking", f"Near{invalid}transit", "", "Parking"],
        },
    )
    peer = _listing("savills", 1, "sale")
    _proc, _sql, (expected_peer,) = _stage(
        tmp_path / "control", [peer], transactions=("sale",)
    )

    proc, _sql, (record, staged_peer) = _stage(
        tmp_path / "dirty", [item, peer], transactions=("sale",)
    )
    raw = raw_passes(record["raw_data"])[0]
    native = raw["rawSavillsProperty"]
    assert staged_peer == expected_peer
    assert record["description"] is None
    assert record["highlights"] is None
    assert raw["description"] == "Top�floor\nNative body"
    assert raw["highlights"] == "Parking\nNear�transit"
    assert native["LongDescription"] == [
        {"Head": "Top�floor", "Body": "Native body"},
        {"Head": "Details", "Body": "Second�section"},
        {"Body": r"Literal \u0000"},
    ]
    assert native["WebFeatureList"] == ["Parking", "Near�transit", "", "Parking"]
    assert record["external_id"] == native["ExternalPropertyID"] == item["id"]
    assert record["canonical_url"] == record["source_url"] == item["url"]
    assert native["MetaInformation"] == item["rawSavillsProperty"]["MetaInformation"]
    assert "projected optional PostgreSQL text" in proc.stderr
    retained = json.loads((tmp_path / "dirty" / "a.json").read_bytes())
    assert retained["listings"] == [item, peer]


@pytest.mark.parametrize("guarded", [
    {"ExternalPropertyID": "identity\x00"},
    {"MetaInformation": {"CanonicalUrl": "path\x00"}},
    {"LongDescription": [{"Head": "Top\x00floor", "unknown": "unmapped\x00"}]},
    {"WebFeatureList": ["Top\x00floor", {"id": "identity\x00"}]},
])
def test_savills_native_identity_and_unknown_fields_remain_guarded(guarded):
    item = _listing("savills", 0, "sale")
    item["rawSavillsProperty"] = {"LongDescription": [{"Body": "Top\x00floor"}], **guarded}
    rows = [
        cre_ingest.to_row(row, {}, "2026-11-02T06:00:00Z")
        for row in (_listing("savills", 1, "sale"), item)
    ]
    with pytest.raises(ValueError, match="unrepresentable PostgreSQL"):
        cre_ingest.build_sql(rows, [], "2026-11-02T06:00:00Z", set())


@pytest.mark.parametrize("dirty_first", [True, False])
def test_representable_optional_fields_win_across_passes(tmp_path, dirty_first):
    first = _listing("hanley", 0, "sale")
    second = _listing("hanley", 0, "lease")
    dirty, clean = (first, second) if dirty_first else (second, first)
    dirty.update(
        description="bad\x00",
        markdown="long malformed prose " + "\ud800" * 20,
        highlights=["bad\udfff"],
        amenities=["bad\x00"],
        propertySubtype="bad\x00",
        extraFacts={"shared": {"bad": "\x00"}, "first_valid": "first"},
    )
    clean.update(
        description=r"valid literal \u0000",
        markdown="short clean prose",
        highlights=["🦉"],
        amenities=["Loading Bay"],
        propertySubtype="Business Park",
        extraFacts={"shared": {"valid": 1}, "second_valid": "second"},
    )
    expected_passes = {item["transactionMode"]: item for item in (first, second)}
    staged = [cre_ingest.to_row(item, {}, "2026-11-02T06:00:00Z") for item in (first, second)]
    merged = cre_ingest.merge_rows(*staged)
    for item in raw_passes(json.dumps(merged["raw_data"])):
        expected = expected_passes[item["transactionMode"]]
        for field in ("description", "highlights", "amenities", "markdown", "extraFacts"):
            assert item[field] == expected[field]

    _proc, _sql, (record,) = _stage(tmp_path, [first, second])
    assert record["description"] == clean["description"]
    assert record["markdown"] == clean["markdown"]
    assert json.loads(record["highlights"]) == clean["highlights"]
    assert json.loads(record["amenities"]) == clean["amenities"]
    assert record["property_subtype"] == clean["propertySubtype"]
    assert json.loads(record["extra_facts"]) == {
        "shared": {"valid": 1}, "first_valid": "first", "second_valid": "second",
    }


@pytest.mark.parametrize("field", [
    "id", "url", "canonicalUrl", "freshnessProvenance", "documents", "extraFacts",
])
def test_unrepresentable_identity_or_control_refuses_before_serializing_sql(tmp_path, field):
    broken = _listing("hanley", 0, "sale")
    broken[field] = {
        "id": "synthetic-0\x00",
        "url": broken["url"] + "\x00",
        "canonicalUrl": broken["url"] + "\ud800",
        "freshnessProvenance": {"generationId": "generation\ud800"},
        "documents": [{"url": "https://example.test/invalid\udfff"}],
        "extraFacts": {"nested": [{"sourceKey": "hanley\ud800"}]},
    }[field]
    artifact = _write(tmp_path / "broken.json", _artifact([broken, _listing("hanley", 1, "sale")]))
    proc, sql = run_dry_ingest(tmp_path, [artifact])
    assert proc.returncode != 0
    assert "unrepresentable PostgreSQL" in proc.stderr
    assert not sql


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
