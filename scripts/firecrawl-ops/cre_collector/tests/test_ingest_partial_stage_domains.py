"""Stage value domains on the guarded partial and subset ingest paths.

The main ingest clears values outside ``STAGE_VALUE_DOMAINS`` before COPY
(tests/test_ingest_stage_contract.py). Seven sources can instead write through
their own guarded transaction, where rows travel as a jsonb payload into
``jsonb_to_recordset``, ``(r->>'col')::type`` or ``CAST(... AS type)`` casts. A typed domain column
there aborts the whole transaction on a fractional, non-finite, out-of-int4 or
out-of-CHECK value, and also on a jsonb ``5.0`` for an ``integer`` column.
These tests pin which partial payloads carry such a column and prove each one
goes through the shared ``cre_ingest.stage_json_value`` check instead of its
own copy of the bounds. Hermetic: no database, network or env file.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import cre_ingest

COLLECTOR = Path(__file__).resolve().parents[1]

# The modules that hold each partial or subset path's guarded SQL. JLL, DAUM
# and Pyramid also write their listing values through the main COPY path.
PARTIAL_SQL_MODULES = {
    "colliers": ("cre_colliers_partial.py",),
    "lyon": ("cre_lyon_partial.py",),
    "jll": ("cre_jll_partial.py",),
    "franklin": ("cre_franklin_site_sql.py",),
    "nai": ("nai_partial/partial.py", "nai_partial/admission.py"),
    "daum": ("cre_daum_subset_sql.py", "cre_daum_fallback_partition.py", "daum/identity_sql.py"),
    "pyramid": ("cre_pyramid_subset_sql.py", "cre_pyramid_identity_probe.py"),
}
# Domain columns each path's jsonb payload casts to a database type. A new
# entry here must route through stage_json_value (checked below).
EXPECTED_TYPED_DOMAIN_COLUMNS = {"colliers": {"units"}, "nai": {"year_built"}}
SQL_TYPES = r"(?:integer|int2|int4|int8|int|bigint|smallint|numeric|decimal|double precision|real|float4|float8)"


# jsonb_populate_record(set) and json_populate_record(set) cast every payload
# key to the target row type, so the scan cannot see which domain columns they
# carry. A partial module that adopts one must route its payload through
# stage_json_value and extend this scan first.
POPULATE_RECORD = re.compile(r"\bjsonb?_populate_record(?:set)?\b", re.I)


def _typed_domain_columns(text: str) -> set[str]:
    columns = "|".join(cre_ingest.STAGE_VALUE_DOMAINS)
    pattern = re.compile(
        rf"\b({columns})\s+{SQL_TYPES}\b"
        rf"|->>?\s*'({columns})'\s*\)?\s*::\s*{SQL_TYPES}\b"
        rf"|\bCAST\s*\(\s*\(?[^()]*?->>?\s*'({columns})'\s*\)?\s+AS\s+{SQL_TYPES}\b",
        re.I,
    )
    return {next(group for group in match.groups() if group) for match in pattern.finditer(text)}


@pytest.mark.parametrize(
    "text,typed",
    [
        ("x(units integer, name text)", {"units"}),
        ("(r->>'units')::int", {"units"}),
        ("(r -> 'floors') :: integer", {"floors"}),
        ("CAST(r->>'year_built' AS integer)", {"year_built"}),
        ("cast((p ->> 'cap_rate') as numeric)", {"cap_rate"}),
        ("CAST(r->>'title' AS text), (r->>'units')::text", set()),
    ],
)
def test_typed_domain_scan_sees_each_cast_form(text, typed):
    assert _typed_domain_columns(text) == typed


@pytest.mark.parametrize("source", sorted(PARTIAL_SQL_MODULES))
def test_partial_payload_domain_columns_use_the_shared_check(source):
    texts = [(COLLECTOR / name).read_text() for name in PARTIAL_SQL_MODULES[source]]
    assert not any(POPULATE_RECORD.search(text) for text in texts), (
        f"{source}: populate_record casts every payload column; route domain "
        "columns through stage_json_value and extend this scan"
    )
    typed = set().union(*(_typed_domain_columns(text) for text in texts))
    assert typed == EXPECTED_TYPED_DOMAIN_COLUMNS.get(source, set())
    joined = "\n".join(texts)
    for column in typed:
        assert f'stage_json_value("{column}"' in joined
    # The int4 range and CHECK bounds live only in STAGE_VALUE_DOMAINS.
    assert not re.search(r"2147483647|2\s*\*\*\s*31", joined)


def test_foundry_populate_record_payload_preserves_evidence_without_domain_columns(tmp_path):
    from run_foundry_active_peers_e2e_postgres import capture

    from foundry.partition import PRODUCER_ERROR, project, stage
    from foundry.sql import _payload

    started = datetime(2026, 12, 14, tzinfo=UTC)
    observed = capture(tmp_path, started)
    sale = observed["listings"][0]
    sale.update(units=9.0, buildingSizeSqft=4000.25)
    raw = json.dumps(observed).encode()
    digest = hashlib.sha256(raw).hexdigest()
    manifest = {
        "run_id": tmp_path.name,
        "started_at": started.isoformat(),
        "config": {"transactions": ["sale", "lease"], "max_items": 0},
    }
    attempt = {
        "rc": 0,
        "error": PRODUCER_ERROR,
        "started_at": started.isoformat(),
        "finished_at": (started + timedelta(seconds=5)).isoformat(),
        "rejected_artifact_sha256": digest,
    }
    derived = project(raw, manifest, attempt)
    binding = {"generation_id": tmp_path.name, "artifact_sha256": digest}

    rows = {row["external_id"]: row for row, _ in stage(derived)}
    payload = _payload(derived, binding, "1" * 32)

    assert type(rows[sale["id"]]["units"]) is float
    assert all(cre_ingest.STAGE_VALUE_DOMAINS.keys().isdisjoint(item["row"]) for item in payload)
    active = next(item for item in payload if item["row"]["external_id"] == sale["id"])
    assert active["row"]["size_sf"] == 4000.25
    assert active["evidence"]["listings"][0]["units"] == 9.0
    assert type(active["evidence"]["listings"][0]["units"]) is float


@pytest.mark.parametrize(
    ("column", "value", "expected"),
    [
        ("units", 10, 10),
        ("units", 10.0, 10),  # jsonb 10.0 fails an integer cast; 10 does not
        ("units", 12.5, None),  # cleared, never rounded
        ("units", math.nan, None),
        ("units", math.inf, None),
        ("units", 2**31, None),  # int4 overflow
        ("units", True, None),
        ("year_built", 1999.0, 1999),
        ("year_built", "1999", None),
        ("cap_rate", 0.05, 0.05),
        ("cap_rate", 0.7, None),  # CHECK (cap_rate < 0.5)
        ("dock_doors", -1, None),  # CHECK (dock_doors >= 0)
        ("units", None, None),
    ],
)
def test_stage_json_value(column, value, expected):
    result = cre_ingest.stage_json_value(column, value)
    assert result == expected and type(result) is type(expected)


def _colliers_item(project_id: str, units):
    raw = json.dumps({"ProjectSummary": {"ProjectId": project_id}})
    digest = hashlib.sha256(raw.encode()).hexdigest()
    token = f"fixture{project_id}"
    source = {"generation": "gen", "attempt": 1, "start": 1, "page": 1, "pageSize": 1, "offset": 0,
              "inventoryObservedAt": "2026-11-04T15:30:00Z", "detailObservedAt": "2026-11-04T16:01:00Z",
              "mapProjectId": project_id, "detailTokenSha256": hashlib.sha256(token.encode()).hexdigest(),
              "listSha256": "a" * 64, "mapSha256": "b" * 64,
              "decodedDetailSha256": digest, "nativeSha256": digest}
    listing = {"sourceKey": "colliers", "transactionMode": "sale", "transactionType": "Investment Sale",
               "id": project_id, "brokerIds": [], "units": units,
               "url": f"https://my.rcm1.com/handler/landing.aspx?pv={token}",
               "preserveChildCollections": True, "inventoryObservedAt": source["inventoryObservedAt"],
               "detailObservedAt": source["detailObservedAt"],
               "freshnessProvenance": {"generationId": "gen", "method": "colliers_salestracker_slp_detail"},
               "colliersPartialEvidence": {"schema": "colliers-partial-detail-v1", **source},
               "colliersSalesTrackerDetail": {"projectId": project_id}}
    return {"listing": listing, "source": source, "decodedDetail": raw,
            "nativeBase64": base64.b64encode(raw.encode()).decode()}


@pytest.mark.parametrize("dirty", [12.5, math.nan])
def test_colliers_partial_clears_units_and_keeps_every_row(dirty):
    from cre_colliers_partial import build_partial_sql, stage_detail_record

    clock = ("gen", 1, "2026-11-04T15:00:00Z", "2026-11-04T16:00:00Z", "2026-11-04T16:02:00Z")
    items = [_colliers_item("41", dirty), _colliers_item("42", 10.0)]
    staged = [stage_detail_record(item, *clock) for item in items]
    preimage = [{"external_id": row["external_id"], "listing": None, "source_index": None} for row in staged]
    sql, holds = build_partial_sql(items, staged, [], preimage, *clock,
                                   "00000000-0000-4000-8000-000000000000")
    assert holds == {}
    payload = json.loads(re.search(r"jsonb_to_recordset\('(.*?)'::jsonb\)", sql, re.S).group(1))
    units = {row["external_id"]: row["units"] for row in payload}
    assert units == {"41": None, "42": 10} and type(units["42"]) is int
    # main() maps the same artifact listings and reports the cleared value
    # under this source before dispatching to the partial transaction.
    rows = [cre_ingest.to_row(item["listing"], {}, clock[-1]) for item in items]
    assert cre_ingest.clear_out_of_domain_stage_values(rows) == {"colliers": {"units": 1}}
