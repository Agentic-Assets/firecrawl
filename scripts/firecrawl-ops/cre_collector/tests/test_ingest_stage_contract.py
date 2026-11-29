"""Hermetic contract between cre_ingest.py staging output and the EQUIRE schema.

The ingest writes listings through one PostgreSQL transaction: COPY into the
``_stage`` temp table, then an upsert into ``credeals.cre_listings``. A single
staged value that the database rejects (a field shifted by an unescaped tab, a
non-integer in an integer column, a value outside a CHECK constraint, or a
duplicate upsert key) aborts the whole transaction and loses every source's
rows for that run. These tests run the real ``cre_ingest.py --dry-run`` CLI on
synthetic collector artifacts that cover all 43 cloud-eligible sources, then
parse the generated SQL and check every staged row against the checked-in
DDL under ``scripts/firecrawl-ops/sql``. No database, network, or env file is
used: ``--dry-run`` returns before any credential lookup.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest

import cre_ingest

COLLECTOR = Path(__file__).resolve().parents[1]
SQL_DIR = COLLECTOR.parent / "sql"

# Mirrors CLOUD_BLOCKED_SOURCE_KEYS in linux/cre_series_launcher.py on the
# unmerged Linux server kit (PR #579). Keep the two in sync when it lands.
CLOUD_BLOCKED_SOURCE_KEYS = frozenset(
    {
        "cbre",
        "colliers",
        "colliers-main",
        "daum-commercial",
        "jll",
        "jll-investor",
        "kidder-mathews",
        "newmark",
    }
)
CLOUD_ELIGIBLE_SOURCE_KEYS = tuple(
    sorted(set(cre_ingest.SOURCE_TO_BROKERAGE) - CLOUD_BLOCKED_SOURCE_KEYS)
)

INT32 = (-(2**31), 2**31 - 1)
FINISHED_AT = "2026-11-02T06:00:00Z"
# Text that would shift or split a COPY row if any encoder step were skipped.
HOSTILE = "Suite\t200\nBuilding \\N back\\slash\r end"


# --------------------------------------------------------------------------
# Synthetic collector artifacts
# --------------------------------------------------------------------------


def _listing_url(source_key: str, index: int, transaction: str) -> str:
    if source_key in cre_ingest.BUILDOUT_SOURCE_KEYS:
        return (
            f"https://buildout.example.test/{source_key}/listing"
            f"?propertyId={5000 + index}-{transaction}"
        )
    if source_key == cre_ingest.CUSHMAN_SOURCE_KEY:
        return (
            f"https://{cre_ingest.CUSHMAN_CANONICAL_HOST}/en/united-states/"
            f"properties/for-sale/commercial-properties/synthetic-{index}"
        )
    return f"https://{source_key}.example.test/listings/{index}"


# Per-source variations exercise the normalizers that guard CHECK domains.
VARIANTS = [
    {"capRatePct": 6.25, "occupancyRate": 95, "state": "Texas", "assetType": "Office"},
    {"capRatePct": 0.0575, "occupancyRate": 0.9, "state": "tx", "assetType": "Flex/R&D"},
    {"capRatePct": 55, "occupancyRate": 140, "state": "Ontario", "assetType": "Retail Strip"},
    {"capRatePct": 0.75, "occupancyRate": 0, "state": "NV", "assetType": "Multifamily"},
    {"capRatePct": 0, "state": "", "assetType": "Hotel", "buildingClass": "Class A+"},
    {"leaseRateType": "Full Service Gross", "assetType": "Industrial", "buildingClass": "Z"},
    {"leaseRateType": "Absolute NNN", "assetType": "Land", "buildingClass": "b"},
    {"leaseRateType": "mystery", "assetType": "Medical Office", "postalCode": 78701},
]


def _listing(source_key: str, index: int, transaction: str) -> dict:
    listing = {
        "sourceKey": source_key,
        "sourceCompany": f"Company {source_key}",
        "transactionMode": transaction,
        "id": f"synthetic-{index}",
        "url": _listing_url(source_key, index, transaction),
        "name": f"{HOSTILE} #{index}",
        "street": f"{100 + index} Main St",
        "city": "Austin",
        "state": "TX",
        "postalCode": "78701",
        "latitude": 30.2672,
        "longitude": -97.7431,
        "buildingSizeSqft": 12000 + index,
        "yearBuilt": 1998,
        "floors": 3,
        "units": 24,
        "description": f"{HOSTILE} description",
        "highlights": [HOSTILE, "Corner lot"],
    }
    if transaction == "sale":
        listing.update(salePriceUsd=2_500_000 + index, salePriceText="$2,500,000")
    else:
        listing.update(leaseRateText="$24.50/SF/YR")
    listing.update(VARIANTS[index % len(VARIANTS)])
    return listing


def _artifact(listings: list[dict], *, transactions=("sale", "lease")) -> dict:
    counts: dict[tuple[str, str], int] = {}
    for item in listings:
        key = (item["sourceKey"], item["transactionMode"])
        counts[key] = counts.get(key, 0) + 1
    sources = [
        {
            "sourceKey": key,
            "transaction": tx,
            "supported": True,
            "listingsCollected": counts.get((key, tx), 0),
            "truncated": False,
        }
        for key in sorted({item["sourceKey"] for item in listings})
        for tx in transactions
    ]
    return {
        "runMeta": {
            "mode": "full",
            "transactions": list(transactions),
            "maxItemsPerSource": None,
            "startedAt": "2026-11-02T05:00:00Z",
            "finishedAt": FINISHED_AT,
        },
        "sources": sources,
        "listings": listings,
        "brokers": [],
        "totalListings": len(listings),
    }


def _write(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def run_dry_ingest(tmp_path: Path, inputs: list[Path], *extra: str) -> tuple[subprocess.CompletedProcess, str]:
    """Run the real CLI in dry-run mode with a scrubbed environment."""
    out_dir = tmp_path / "sql-out"
    command = [sys.executable, "-B", str(COLLECTOR / "cre_ingest.py")]
    for path in inputs:
        command += ["--in", str(path)]
    command += ["--dry-run", "--keep-artifacts", str(out_dir), *extra]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        command, cwd=COLLECTOR, env=env, capture_output=True, text=True, timeout=120
    )
    sql_path = out_dir / "ingest.sql"
    sql = sql_path.read_text(encoding="utf-8") if sql_path.exists() else ""
    return proc, sql


# --------------------------------------------------------------------------
# Generated-SQL parsing
# --------------------------------------------------------------------------

_COPY_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def decode_copy_field(field: str):
    """Decode one PostgreSQL COPY text-format field (None for \\N)."""
    if field == "\\N":
        return None
    out = []
    i = 0
    while i < len(field):
        char = field[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        nxt = field[i + 1]
        if nxt in _COPY_ESCAPES:
            out.append(_COPY_ESCAPES[nxt])
            i += 2
        elif nxt.isdigit() or nxt == "x":
            raise AssertionError(f"unexpected numeric COPY escape in {field!r}")
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def parse_copy(sql: str, table: str) -> tuple[list[str], list[list]]:
    match = re.search(rf"^COPY {re.escape(table)} \((.*?)\) FROM stdin;\n", sql, re.M)
    assert match, f"no COPY block for {table}"
    columns = [c.strip() for c in match.group(1).split(",")]
    body_start = match.end()
    body_end = sql.index("\n\\.\n", body_start - 1)
    body = sql[body_start:body_end]
    rows = []
    for line in body.split("\n") if body else []:
        fields = line.split("\t")
        assert len(fields) == len(columns), (
            f"{table}: COPY row has {len(fields)} fields, expected {len(columns)}: {line[:200]!r}"
        )
        rows.append([decode_copy_field(f) for f in fields])
    return columns, rows


def parse_temp_table(sql: str, table: str) -> list[tuple[str, str]]:
    match = re.search(rf"CREATE TEMP TABLE {re.escape(table)} \((.*?)\) ON COMMIT DROP;", sql, re.S)
    assert match, f"no CREATE TEMP TABLE {table}"
    columns = []
    for part in match.group(1).split(","):
        name, _, sql_type = part.strip().partition(" ")
        columns.append((name, sql_type.strip()))
    return columns


def listings_insert_columns(sql: str) -> list[str]:
    match = re.search(r"INSERT INTO credeals\.cre_listings AS t \((.*?)\)", sql, re.S)
    assert match, "no cre_listings upsert"
    return [c.strip() for c in match.group(1).split(",")]


def ddl_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(SQL_DIR.glob("0*.sql")))


def ddl_listing_columns() -> set[str]:
    text = ddl_text()
    create = re.search(
        r"CREATE TABLE IF NOT EXISTS credeals\.cre_listings \((.*?)\n\);", text, re.S
    )
    assert create
    columns = set()
    for line in create.group(1).splitlines():
        line = line.split("--", 1)[0].strip()
        match = re.match(r"([a-z_]+)\s+[a-z]", line)
        if match:
            columns.add(match.group(1))
    columns |= set(
        re.findall(
            r"ALTER TABLE credeals\.cre_listings\s+ADD COLUMN (?:IF NOT EXISTS )?([a-z_]+)",
            text,
        )
    )
    return columns


# --------------------------------------------------------------------------
# Value checks
# --------------------------------------------------------------------------


def _is_finite_numeric(value: str) -> bool:
    try:
        number = Decimal(value)
    except InvalidOperation:
        return False
    return number.is_finite()


def assert_value_fits_type(column: str, sql_type: str, value) -> None:
    if value is None:
        return
    where = f"{column} ({sql_type}) = {value!r}"
    if sql_type == "integer":
        assert re.fullmatch(r"-?\d+", value), f"non-integer literal in {where}"
        assert INT32[0] <= int(value) <= INT32[1], f"int32 overflow in {where}"
    elif sql_type == "numeric":
        assert _is_finite_numeric(value), f"non-finite numeric in {where}"
    elif sql_type == "double precision":
        assert math.isfinite(float(value)), f"non-finite float in {where}"
    elif sql_type == "boolean":
        assert value in {"t", "f"}, f"bad boolean in {where}"
    elif sql_type == "jsonb":
        json.loads(value)
    elif sql_type == "timestamptz":
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None, f"naive timestamp in {where}"
    elif sql_type == "uuid":
        assert re.fullmatch(r"[0-9a-f-]{36}", value), where
    else:
        assert sql_type == "text", f"unhandled staged type {where}"


# Each entry pins a CHECK constraint to the DDL text that declares it, so a
# DDL change that widens or narrows a domain fails here until the predicate
# below is updated to match.
CHECKS = [
    (
        "status",
        "CHECK (status IN ('active', 'inactive', 'under_contract', 'pending',\n"
        "                              'sold', 'leased', 'off_market', 'expired', 'withdrawn'))",
        lambda v: v in {"active", "inactive", "under_contract", "pending", "sold", "leased", "off_market", "expired", "withdrawn"},
    ),
    (
        "transaction_type",
        "CHECK (transaction_type IN ('sale', 'lease', 'sale_or_lease'))",
        lambda v: v in {"sale", "lease", "sale_or_lease"},
    ),
    (
        "property_type",
        "CHECK (property_type IN ('office', 'retail', 'industrial', 'multifamily',\n"
        "                                                         'land', 'mixed_use', 'hospitality', 'special_purpose', 'other'))",
        lambda v: v in {"office", "retail", "industrial", "multifamily", "land", "mixed_use", "hospitality", "special_purpose", "other"},
    ),
    (
        "lease_rate_type",
        "CHECK (lease_rate_type IN ('nnn', 'modified_gross', 'gross', 'full_service'))",
        lambda v: v in {"nnn", "modified_gross", "gross", "full_service"},
    ),
    ("state", "state           char(2)", lambda v: len(v) == 2 and v.isupper()),
    ("cap_rate", "CHECK (cap_rate IS NULL OR (cap_rate > 0 AND cap_rate < 0.5))", lambda v: 0 < Decimal(v) < Decimal("0.5")),
    ("occupancy_rate", "CHECK (occupancy_rate IS NULL OR (occupancy_rate >= 0 AND occupancy_rate <= 1))", lambda v: 0 <= Decimal(v) <= 1),
    ("building_class", "CHECK (building_class IS NULL OR building_class IN ('A','B','C','D'))", lambda v: v in {"A", "B", "C", "D"}),
    ("lease_years_remaining", "CHECK (lease_years_remaining IS NULL OR (lease_years_remaining >= 0 AND lease_years_remaining <= 99))", lambda v: 0 <= Decimal(v) <= 99),
    ("price_per_unit", "CHECK (price_per_unit IS NULL OR price_per_unit > 0)", lambda v: Decimal(v) > 0),
    ("grm", "CHECK (grm IS NULL OR (grm > 0 AND grm < 100))", lambda v: 0 < Decimal(v) < 100),
    ("price_per_acre", "CHECK (price_per_acre IS NULL OR price_per_acre > 0)", lambda v: Decimal(v) > 0),
    ("num_rooms", "CHECK (num_rooms IS NULL OR num_rooms > 0)", lambda v: int(v) > 0),
    ("revpar", "CHECK (revpar IS NULL OR revpar > 0)", lambda v: Decimal(v) > 0),
    ("clear_height_ft", "CHECK (clear_height_ft IS NULL OR (clear_height_ft > 0 AND clear_height_ft < 200))", lambda v: 0 < Decimal(v) < 200),
    ("dock_doors", "CHECK (dock_doors IS NULL OR dock_doors >= 0)", lambda v: int(v) >= 0),
    ("drive_in_doors", "CHECK (drive_in_doors IS NULL OR drive_in_doors >= 0)", lambda v: int(v) >= 0),
    ("geo_source", "CHECK (geo_source IS NULL OR geo_source IN ('source','crosswalk_zip','crosswalk_latlng'))", lambda v: v in {"source", "crosswalk_zip", "crosswalk_latlng"}),
]


def raw_passes(raw_data: str) -> list[dict]:
    """Collector listings carried in raw_data; merge_rows nests both passes."""
    def walk(node):
        if "primary" in node:
            return walk(node["primary"]) + walk(node["secondary_pass"])
        return [node]

    return walk(json.loads(raw_data))


def assert_rows_satisfy_checks(columns: list[str], rows: list[list]) -> None:
    index = {c: i for i, c in enumerate(columns)}
    for column, _snippet, predicate in CHECKS:
        for row in rows:
            value = row[index[column]]
            if value is not None:
                assert predicate(value), f"{row[0]}/{row[1]}: {column}={value!r} violates DDL CHECK"


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------


def test_cloud_eligible_partition_is_the_documented_43_sources():
    assert CLOUD_BLOCKED_SOURCE_KEYS <= set(cre_ingest.SOURCE_TO_BROKERAGE)
    assert len(CLOUD_ELIGIBLE_SOURCE_KEYS) == 43


def test_check_registry_matches_checked_in_ddl():
    text = ddl_text()
    for column, snippet, _predicate in CHECKS:
        assert snippet in text, f"DDL no longer declares the {column} constraint this test enforces"


@pytest.fixture(scope="module")
def all_sources_ingest(tmp_path_factory):
    """Sale and lease artifacts written as separate --in files, as split runs do."""
    tmp_path = tmp_path_factory.mktemp("stage-contract")
    sale, lease, originals = [], [], {}
    for index, key in enumerate(CLOUD_ELIGIBLE_SOURCE_KEYS):
        sale.append(_listing(key, index, "sale"))
        lease.append(_listing(key, index, "lease"))
    # The second file repeats every listing for its lease pass; within a file the
    # first sale row is also retried once (a duplicate from a page retry).
    sale.append(dict(sale[0]))
    for item in sale + lease:
        originals[(item["sourceKey"], item["transactionMode"])] = item
    paths = [
        _write(tmp_path / "sale.json", _artifact(sale, transactions=("sale",))),
        _write(tmp_path / "lease.json", _artifact(lease, transactions=("lease",))),
    ]
    proc, sql = run_dry_ingest(tmp_path, paths)
    return proc, sql, originals


def test_stage_copy_matches_stage_ddl_and_every_value_parses(all_sources_ingest):
    proc, sql, _originals = all_sources_ingest
    assert proc.returncode == 0, proc.stderr[-2000:]
    ddl = parse_temp_table(sql, "_stage")
    columns, rows = parse_copy(sql, "_stage")
    assert columns == cre_ingest.STAGE_COLS == [name for name, _ in ddl]
    types = dict(ddl)
    for row in rows:
        for column, value in zip(columns, row):
            assert_value_fits_type(column, types[column], value)
    # Required (NOT NULL in cre_listings or needed for brokerage resolution).
    for row in rows:
        record = dict(zip(columns, row))
        assert record["slug"] and record["external_id"] and record["source_url"].startswith("https://")
        assert record["scraped_at"] == FINISHED_AT


def test_every_cloud_source_stages_one_merged_row_with_its_brokerage_key(all_sources_ingest):
    proc, sql, _originals = all_sources_ingest
    assert proc.returncode == 0, proc.stderr[-2000:]
    columns, rows = parse_copy(sql, "_stage")
    records = [dict(zip(columns, row)) for row in rows]
    keys = [(r["slug"], r["external_id"]) for r in records]
    # The upsert key must be unique within one statement or PostgreSQL aborts
    # the whole transaction ("cannot affect row a second time").
    assert len(keys) == len(set(keys))
    by_source = {}
    for record in records:
        source_key = raw_passes(record["raw_data"])[0]["sourceKey"]
        by_source.setdefault(source_key, []).append(record)
    assert sorted(by_source) == list(CLOUD_ELIGIBLE_SOURCE_KEYS)
    for source_key, staged in by_source.items():
        slug, prefix = cre_ingest.SOURCE_TO_BROKERAGE[source_key]
        # sale + lease + a retried duplicate collapse to one row per property.
        assert len(staged) == 1, f"{source_key} staged {len(staged)} rows"
        record = staged[0]
        assert record["slug"] == slug
        assert record["external_id"].startswith(prefix)
        assert record["transaction_type"] == "sale_or_lease", source_key
        assert record["sale_price_usd"] is not None, source_key
        # Avison Young lease text is deliberately not parsed (to_row DQ guard 3).
        expected_lease = None if source_key == "avison-young" else "24.5"
        assert record["lease_rate_min"] == expected_lease, source_key
        modes = {p["transactionMode"] for p in raw_passes(record["raw_data"])}
        assert modes == {"sale", "lease"}, source_key


def test_staged_rows_satisfy_every_cre_listings_check(all_sources_ingest):
    proc, sql, _originals = all_sources_ingest
    assert proc.returncode == 0, proc.stderr[-2000:]
    columns, rows = parse_copy(sql, "_stage")
    assert_rows_satisfy_checks(columns, rows)
    index = {c: i for i, c in enumerate(columns)}
    staged_caps = {row[index["cap_rate"]] for row in rows}
    # Percent and fraction inputs both normalize to the fraction convention;
    # Values outside (0, 0.5) after normalization (55 percent, a 0.75 fraction,
    # zero) are dropped, not clamped into range.
    assert {"0.0625", "0.0575"} <= staged_caps
    assert staged_caps <= {"0.0625", "0.0575", None}


def test_hostile_text_round_trips_through_copy_without_shifting_columns(all_sources_ingest):
    proc, sql, originals = all_sources_ingest
    assert proc.returncode == 0, proc.stderr[-2000:]
    columns, rows = parse_copy(sql, "_stage")
    for row in rows:
        record = dict(zip(columns, row))
        for raw in raw_passes(record["raw_data"]):
            original = originals[(raw["sourceKey"], raw["transactionMode"])]
            assert raw["name"] == original["name"]
        if record["description"] is not None:
            assert record["description"] == original["description"]
        assert json.loads(record["highlights"])[0] == HOSTILE


def test_upsert_writes_only_columns_the_checked_in_ddl_declares(all_sources_ingest):
    proc, sql, _originals = all_sources_ingest
    assert proc.returncode == 0, proc.stderr[-2000:]
    missing = set(listings_insert_columns(sql)) - ddl_listing_columns()
    assert not missing, f"cre_listings upsert writes columns no sql/ migration declares: {sorted(missing)}"


# Fractional values that the collector can emit (a "2.5 story" building, a
# unit count from text) and boundary values equal to an exclusive CHECK bound.
# PostgreSQL would reject each one and abort the entire ingest transaction for
# every source in the run, so staging clears that one field to NULL, keeps the
# row and every other field, and logs a per-source warning count.
DB_REJECTED_VALUES = [
    ("floors", 2.5, "floors"),
    ("units", 12.5, "units"),
    ("parkingSpaces", 40.5, "parking_spaces"),
    ("termMinMonths", 1.5, "term_min_months"),
    ("grm", 100, "grm"),
    ("clearHeightFt", 200, "clear_height_ft"),
    ("numRooms", 0.5, "num_rooms"),
]


def _single_listing_stage(tmp_path, listing):
    tmp_path.mkdir(exist_ok=True)
    artifact = _write(tmp_path / "a.json", _artifact([listing], transactions=("sale",)))
    proc, sql = run_dry_ingest(tmp_path, [artifact])
    assert proc.returncode == 0, proc.stderr[-2000:]
    columns, rows = parse_copy(sql, "_stage")
    (row,) = rows
    return proc, dict(parse_temp_table(sql, "_stage")), columns, rows, dict(zip(columns, row))


@pytest.mark.parametrize("field,value,column", DB_REJECTED_VALUES, ids=[c for _f, _v, c in DB_REJECTED_VALUES])
def test_out_of_domain_numeric_inputs_never_reach_copy(tmp_path, field, value, column):
    listing = _listing("hanley", 0, "sale")
    _proc, _types, _columns, _rows, control = _single_listing_stage(tmp_path / "control", dict(listing))
    listing[field] = value
    proc, types, columns, rows, record = _single_listing_stage(tmp_path / "bad", listing)
    assert_value_fits_type(column, types[column], record[column])
    assert_rows_satisfy_checks(columns, rows)
    # Only the bad field is cleared: the row and every other column are kept,
    # and the source value stays in raw_data.
    assert record[column] is None
    assert {k: v for k, v in record.items() if k not in {column, "raw_data"}} == {
        k: v for k, v in control.items() if k not in {column, "raw_data"}
    }
    assert raw_passes(record["raw_data"])[0][field] == value
    assert (
        f"warning: hanley: cleared 1 staged value(s) outside their database domain "
        f"to NULL ({column}=1)"
    ) in proc.stderr


def _ddl_listing_column_types() -> dict[str, str]:
    text = ddl_text()
    create = re.search(
        r"CREATE TABLE IF NOT EXISTS credeals\.cre_listings \((.*?)\n\);", text, re.S
    )
    assert create
    types = {}
    for line in create.group(1).splitlines():
        match = re.match(r"\s*([a-z_]+)\s+([a-z]+)", line.split("--", 1)[0])
        if match:
            types[match.group(1)] = match.group(2)
    for name, sql_type in re.findall(
        r"ALTER TABLE credeals\.cre_listings\s+ADD COLUMN (?:IF NOT EXISTS )?([a-z_]+)\s+([a-z]+)",
        text,
    ):
        types[name] = sql_type
    return types


def _ddl_check_bounds() -> dict[str, dict]:
    """Numeric CHECK bounds per column, parsed from the sql/ DDL text."""
    bounds: dict[str, dict] = {}
    for column, predicate in re.findall(r"CHECK \(([a-z_]+) IS NULL OR \(?(.*?)\)?\)", ddl_text()):
        for name, op, number in re.findall(r"([a-z_]+) (>=|<=|>|<) ([0-9.]+)", predicate):
            assert name == column, predicate
            side = "low" if op.startswith(">") else "high"
            bounds.setdefault(column, {})[side] = (Decimal(number), op.endswith("="))
    return bounds


def test_stage_value_domains_match_the_checked_in_ddl(tmp_path):
    domains = cre_ingest.STAGE_VALUE_DOMAINS
    ddl_types = _ddl_listing_column_types()
    integer_columns = {c for c in cre_ingest.STAGE_COLS if ddl_types.get(c) == "integer"}
    assert {c for c, d in domains.items() if d.get("integer")} == integer_columns
    # The _stage temp table declares the same integer columns.
    listing = _listing("hanley", 0, "sale")
    _proc, stage_types, _columns, _rows, _record = _single_listing_stage(tmp_path, listing)
    assert {c for c, t in stage_types.items() if t == "integer"} == integer_columns
    ddl_bounds = {
        column: sides
        for column, sides in _ddl_check_bounds().items()
        if column in cre_ingest.STAGE_COLS
    }
    table_bounds = {
        column: {
            side: (Decimal(str(domain[side][0])), domain[side][1])
            for side in ("low", "high")
            if side in domain
        }
        for column, domain in domains.items()
        if "low" in domain or "high" in domain
    }
    assert table_bounds == ddl_bounds
