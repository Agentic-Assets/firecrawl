"""Offline end to end: collect.ts source fixtures through cre_ingest.py --dry-run.

Each test runs the real collector CLI (``node --import tsx collect.ts``) as a
child process with a preload that denies sockets and replaces ``fetch`` with a
recorded route table, so the Hanley direct page, the local Firecrawl
``/v2/scrape`` API and the Foundry sitemap are all fixtures. The artifact it
writes is then fed to the real ingest CLI in ``--dry-run`` mode and the
generated SQL is inspected. Nothing touches the network, a database, or an env
file: the child gets a scrubbed environment and ``--dry-run`` exits before any
credential lookup.

The failure cases pin the fail-closed contract the daily pipeline relies on:
a Firecrawl outage, a full browser pool, a timeout, a changed page layout or
an empty inventory never produce an empty "successful" artifact, and a source
pass that failed inside a multi-source run is never reconciled (its live
listings are never soft-deleted).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import cre_ingest
from test_ingest_stage_contract import parse_copy, parse_temp_table, raw_passes, run_dry_ingest

COLLECTOR = Path(__file__).resolve().parents[1]
GOLDEN = COLLECTOR / "tests" / "fixtures" / "collect_ingest_e2e" / "hanley_stage_golden.json"
FIRECRAWL = "http://firecrawl.fixture.invalid"
HANLEY = "https://hanleyinvestmentgroup.com/listings/"
FOUNDRY = "https://www.foundrycommercial.com"

pytestmark = pytest.mark.usefixtures("collector_node_dependencies")

PRELOAD = r"""
import fs from "node:fs"; import net from "node:net"; import tls from "node:tls";
import http from "node:http"; import https from "node:https";
const deny = () => { throw new Error("NETWORK_DENIED_BY_FIXTURE"); };
net.Socket.prototype.connect = deny; tls.connect = deny; http.request = deny; https.request = deny;
const routes = JSON.parse(fs.readFileSync(process.env.CRE_E2E_ROUTES, "utf8"));
const firecrawl = process.env.FIRECRAWL_API_URL.replace(/\/$/, "") + "/v2/scrape";
const served = {};
globalThis.fetch = async (input, init = {}) => {
  const url = String(input instanceof Request ? input.url : input);
  const key = url === firecrawl ? "SCRAPE " + JSON.parse(init.body).url : "GET " + url;
  fs.appendFileSync(process.env.CRE_E2E_HITS, key + "\n");
  const queue = routes[key];
  if (!queue) throw new Error("UNEXPECTED_FIXTURE_URL " + key);
  const index = Math.min(served[key] ?? 0, queue.length - 1);
  served[key] = (served[key] ?? 0) + 1;
  const step = queue[index];
  if (step.throw === "TypeError") throw new TypeError("fetch failed");
  if (step.throw === "TimeoutError") throw new DOMException("The operation was aborted due to timeout", "TimeoutError");
  return new Response(step.body, { status: step.status, headers: { "content-type": step.type } });
};
"""


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

HANLEY_ROWS = [
    {
        "id": 101,
        "visibility": "Public",
        "name": "Gateway Plaza",
        "address": "2100 Main St",
        "city": "Irvine",
        "state": "CA",
        "zipCode": "92614",
        "latitude": "33.6846",
        "longitude": "-117.8265",
        "salesPrice": "4250000",
        "capRate": "5.5",
        "propertySquareFootage": "14250",
        "propertyType": "Retail",
        "dealRecordType": "Seller Rep",
        "status": "Available",
        "image": "https://images.example.test/101.jpg",
    },
    {
        "id": 102,
        "visibility": "Public - Featured",
        "name": "Harbor Pad",
        "address": "88 Harbor Blvd",
        "city": "Costa Mesa",
        "state": "CA",
        "zipCode": "92626",
        "spaceSquareFootage": "2400",
        "leaseRate": "$39.00 SF/YR NNN",
        "propertyType": "Retail",
        "dealRecordType": "Landlord Rep",
        "status": "Available",
    },
    {
        "id": 103,
        "visibility": "Private",
        "name": "Off-market Center",
        "address": "1 Hidden Way",
        "city": "Irvine",
        "state": "CA",
        "salesPrice": "9900000",
        "dealRecordType": "Seller Rep",
    },
]


def hanley_page(rows=HANLEY_ROWS, *, marker=True) -> str:
    cards = "".join(
        f'<div data-id="{row["id"]}" data-result="true"></div>'
        for row in rows
        if str(row.get("visibility", "")).lower().startswith("public")
    )
    script = f"var rethink_properties = {json.dumps(rows)};" if marker else "var properties = [];"
    return (
        "<html><body><div id=\"rethink-properties-container\">"
        f"{cards}</div><script>{script}</script></body></html>"
    )


def ok(body: str, type_: str = "text/html") -> dict:
    return {"status": 200, "body": body, "type": type_}


def firecrawl_ok(html: str) -> dict:
    return ok(json.dumps({"success": True, "data": {"rawHtml": html}}), "application/json")


def firecrawl_error(status: int, message: str) -> dict:
    return {"status": status, "body": json.dumps({"success": False, "error": message}), "type": "application/json"}


def foundry_routes() -> dict:
    url = f"{FOUNDRY}/property/synthetic-0/"
    page_json = json.dumps(
        {"@type": "RealEstateListing", "url": url, "name": "Synthetic 0",
         "mainEntity": {"additionalType": "Office", "floorSize": {"value": 4000}}}
    )
    page = (
        f'<html><head><link rel="canonical" href="{url}">'
        f'<link rel="shortlink" href="{FOUNDRY}/?p=81000">'
        f'<script type="application/ld+json">{page_json}</script></head>'
        '<body class="postid-81000"><h1>Synthetic 0</h1>'
        '<ul class="property-notes"><li>For Sale</li></ul></body></html>'
    )
    return {
        f"GET {FOUNDRY}/sitemap.xml": [ok(f"<sitemapindex><sitemap><loc>{FOUNDRY}/property-sitemap.xml</loc></sitemap></sitemapindex>", "application/xml")],
        f"GET {FOUNDRY}/property-sitemap.xml": [ok(f"<urlset><url><loc>{url}</loc></url></urlset>", "application/xml")],
        f"GET {url}": [ok(page)],
    }


def run_collect(tmp_path: Path, routes: dict, *args: str, env: dict | None = None):
    """Run collect.ts offline; return (process, artifact or None, route hits)."""
    work = tmp_path / "collect"
    work.mkdir(exist_ok=True)
    preload = work / "preload.mjs"
    preload.write_text(PRELOAD, encoding="utf-8")
    routes_path = work / "routes.json"
    routes_path.write_text(json.dumps(routes), encoding="utf-8")
    hits_path = work / "hits.log"
    hits_path.write_text("", encoding="utf-8")
    out = work / "artifact.json"
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(work),
        "LANG": "C.UTF-8",
        "FIRECRAWL_API_URL": FIRECRAWL,
        "CRE_SCRAPE_MAX_ATTEMPTS": "2",
        "CRE_E2E_ROUTES": str(routes_path),
        "CRE_E2E_HITS": str(hits_path),
        **(env or {}),
    }
    proc = subprocess.run(
        ["node", "--import", "tsx", "--import", preload.as_uri(), "collect.ts", *args, f"--out={out}"],
        cwd=COLLECTOR,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "NETWORK_DENIED_BY_FIXTURE" not in proc.stderr
    assert "UNEXPECTED_FIXTURE_URL" not in proc.stderr, proc.stderr[-2000:]
    artifact = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    hits = hits_path.read_text(encoding="utf-8").splitlines()
    return proc, artifact, hits


def stage_records(sql: str) -> list[dict]:
    columns, rows = parse_copy(sql, "_stage")
    return [dict(zip(columns, row)) for row in rows]


def jobmeta(sql: str) -> dict[str, dict]:
    columns, rows = parse_copy(sql, "_jobmeta")
    return {row[0]: dict(zip(columns, row)) for row in rows}


def retired_slugs(sql: str) -> list[str]:
    match = re.search(
        r"CREATE TEMP TABLE _retired_candidates .*?WHERE b\.slug IN \(([^)]*)\)", sql, re.S
    )
    return re.findall(r"'([^']*)'", match.group(1)) if match else []


_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


def _normalize(value):
    if isinstance(value, dict):
        return {k: _normalize(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    if isinstance(value, str) and _TIMESTAMP.match(value):
        return "<timestamp>"
    return value


def golden_view(sql: str) -> list[dict]:
    """Staged rows as stable JSON: nulls dropped, run timestamps masked."""
    types = dict(parse_temp_table(sql, "_stage"))
    view = []
    for record in stage_records(sql):
        row = {}
        for column, value in record.items():
            if value is None:
                continue
            row[column] = json.loads(value) if types[column] == "jsonb" else value
        view.append(_normalize(row))
    return sorted(view, key=lambda r: (r["slug"], r["external_id"]))


# --------------------------------------------------------------------------
# Happy paths and golden output
# --------------------------------------------------------------------------


def _assert_hanley_inventory(artifact: dict) -> None:
    by_tx = {(s["sourceKey"], s["transaction"]): s for s in artifact["sources"]}
    assert by_tx[("hanley", "sale")]["listingsCollected"] == 1
    assert by_tx[("hanley", "lease")]["listingsCollected"] == 1
    assert all("error" not in s and s["truncated"] is False for s in artifact["sources"])
    ids = sorted((item["id"], item["transactionMode"]) for item in artifact["listings"])
    # The private row (103) is excluded; the lease row is classified by deal type.
    assert ids == [("101", "sale"), ("102", "lease")]


def test_hanley_direct_page_to_dry_run_sql_matches_golden(tmp_path):
    proc, artifact, hits = run_collect(
        tmp_path, {f"GET {HANLEY}": [ok(hanley_page())]}, "--source=hanley"
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    _assert_hanley_inventory(artifact)
    # One direct fetch serves both transaction passes; Firecrawl is never used.
    assert hits == [f"GET {HANLEY}"]

    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    ingest, sql = run_dry_ingest(tmp_path, [artifact_path])
    assert ingest.returncode == 0, ingest.stderr[-2000:]
    meta = jobmeta(sql)["hanley"]
    assert (meta["discovered"], meta["saved"], meta["errors"]) == ("2", "2", "0")
    assert retired_slugs(sql) == []

    view = golden_view(sql)
    if os.environ.get("CRE_UPDATE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(view, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert view == json.loads(GOLDEN.read_text(encoding="utf-8")), (
        "staged Hanley rows changed; review the diff, then rerun with CRE_UPDATE_GOLDEN=1"
    )


def test_blocked_direct_page_falls_back_to_firecrawl_and_retries_a_502(tmp_path):
    routes = {
        f"GET {HANLEY}": [{"status": 403, "body": "Access denied", "type": "text/html"}],
        f"SCRAPE {HANLEY}": [firecrawl_error(502, "Bad gateway"), firecrawl_ok(hanley_page())],
    }
    proc, artifact, hits = run_collect(tmp_path, routes, "--source=hanley")
    assert proc.returncode == 0, proc.stderr[-2000:]
    _assert_hanley_inventory(artifact)
    assert hits == [f"GET {HANLEY}", f"SCRAPE {HANLEY}", f"SCRAPE {HANLEY}"]


# --------------------------------------------------------------------------
# Fail-closed source failures
# --------------------------------------------------------------------------

FAILURES = {
    "firecrawl_api_down": {
        f"GET {HANLEY}": [{"throw": "TypeError"}],
        f"SCRAPE {HANLEY}": [{"throw": "TypeError"}],
    },
    "browser_pool_full_503": {
        f"GET {HANLEY}": [{"status": 503, "body": "busy", "type": "text/html"}],
        f"SCRAPE {HANLEY}": [firecrawl_error(503, "No browser pages available")],
    },
    # The direct page times out and the API reports its own scrape timeout. A
    # client-side request deadline is covered by tests/ts/lib/scrape-cancellation.
    "timeout": {
        f"GET {HANLEY}": [{"throw": "TimeoutError"}],
        f"SCRAPE {HANLEY}": [firecrawl_error(408, "Scrape timed out")],
    },
    "layout_changed": {
        f"GET {HANLEY}": [ok(hanley_page(marker=False))],
        f"SCRAPE {HANLEY}": [firecrawl_ok(hanley_page(marker=False))],
    },
    "empty_day": {f"GET {HANLEY}": [ok(hanley_page([]))]},
}


def _partial_run(tmp_path, hanley_routes: dict):
    # Sale and lease, unlimited: the production full-scope shape, so the clean
    # source beside the failed one is eligible for reconciliation.
    routes = {**foundry_routes(), **hanley_routes}
    proc, artifact, hits = run_collect(
        tmp_path, routes, "--source=hanley,foundry-commercial", "--transaction=both"
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    path = tmp_path / "artifact.json"
    path.write_text(json.dumps(artifact), encoding="utf-8")
    return artifact, path, hits


@pytest.mark.parametrize("scenario", sorted(FAILURES))
def test_source_failure_fails_closed_and_is_never_reconciled(tmp_path, scenario):
    # Alone, the failed source exits nonzero and leaves no artifact to ingest.
    alone = tmp_path / "alone"
    alone.mkdir()
    proc, artifact, hits = run_collect(alone, FAILURES[scenario], "--source=hanley", "--transaction=sale")
    assert proc.returncode != 0
    assert artifact is None, "a failed run must not leave an artifact for ingest to load"
    assert "no listings collected from any source" in proc.stderr
    scrapes = [hit for hit in hits if hit.startswith("SCRAPE ")]
    if scenario in {"firecrawl_api_down", "browser_pool_full_503"}:
        # Transient Firecrawl failures are retried up to CRE_SCRAPE_MAX_ATTEMPTS.
        assert len(scrapes) == 2
    if scenario == "empty_day":
        assert scrapes == [], "an empty embedded inventory is a source answer, not a fetch failure"

    # Beside a healthy source, the failure is recorded as a source error, not
    # as an empty successful pass, and ingest reconciles only the clean source.
    artifact, path, _hits = _partial_run(tmp_path, FAILURES[scenario])
    hanley = [s for s in artifact["sources"] if s["sourceKey"] == "hanley"]
    assert [s["transaction"] for s in hanley] == ["sale", "lease"]
    for entry in hanley:
        assert "error" in entry and "listingsCollected" not in entry, entry
    assert {item["sourceKey"] for item in artifact["listings"]} == {"foundry-commercial"}
    ingest, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", "1")
    assert ingest.returncode == 0, ingest.stderr[-2000:]
    assert retired_slugs(sql) == ["foundry-commercial"]
    meta = jobmeta(sql)
    assert meta["hanley"]["errors"] == "2" and meta["hanley"]["saved"] == "0"
    assert "hanley/sale" in meta["hanley"]["notes"] and "hanley/lease" in meta["hanley"]["notes"]
    assert meta["foundry-commercial"]["errors"] == "0"
    assert {r["slug"] for r in stage_records(sql)} == {"foundry-commercial"}


def test_failed_retry_blocks_reconciliation_even_after_an_earlier_pass_saved_rows(tmp_path):
    """A clean pass plus a failed retry of the same source, ingested together."""
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    proc, clean, _hits = run_collect(clean_dir, {f"GET {HANLEY}": [ok(hanley_page())]}, "--source=hanley")
    assert proc.returncode == 0, proc.stderr[-2000:]
    clean_path = tmp_path / "clean.json"
    clean_path.write_text(json.dumps(clean), encoding="utf-8")
    _retry, retry_path, _hits = _partial_run(tmp_path, FAILURES["browser_pool_full_503"])

    ingest, sql = run_dry_ingest(
        tmp_path, [clean_path, retry_path], "--mark-missing", "--mark-missing-floor", "1"
    )
    assert ingest.returncode == 0, ingest.stderr[-2000:]
    meta = jobmeta(sql)["hanley"]
    assert (meta["saved"], meta["errors"]) == ("2", "2")
    # The saved rows are still upserted, but the brokerage is not reconciled.
    assert sum(r["slug"] == "hanley" for r in stage_records(sql)) == 2
    assert retired_slugs(sql) == ["foundry-commercial"]


# A layout drift that keeps the embedded array but drops the "public" visibility
# marker on every row looks like an empty, successful source pass.
DRIFTED_ROWS = [{k: v for k, v in row.items() if k != "visibility"} for row in HANLEY_ROWS]


def test_visibility_drift_is_an_empty_pass_that_never_retires_listings(tmp_path):
    artifact, path, _hits = _partial_run(tmp_path, {f"GET {HANLEY}": [ok(hanley_page(DRIFTED_ROWS))]})
    hanley = [s for s in artifact["sources"] if s["sourceKey"] == "hanley"]
    assert [(s["transaction"], s["listingsCollected"]) for s in hanley] == [("sale", 0), ("lease", 0)]
    assert all("error" not in s for s in hanley)
    ingest, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", "1")
    assert ingest.returncode == 0, ingest.stderr[-2000:]
    assert "hanley" not in retired_slugs(sql)


def test_strict_refresh_rejects_visibility_drift_as_a_source_error(tmp_path):
    strict_env = {"CRE_REQUIRE_FRESH_DETAILS": "1", "CRE_REFRESH_GENERATION": "e2e-generation-1"}
    proc, artifact, _hits = run_collect(
        tmp_path,
        {**foundry_routes(), f"GET {HANLEY}": [ok(hanley_page(DRIFTED_ROWS))],
         f"SCRAPE {HANLEY}": [firecrawl_ok(hanley_page(DRIFTED_ROWS))]},
        "--source=hanley", "--transaction=sale",
        env=strict_env,
    )
    assert proc.returncode != 0 and artifact is None
    assert "requires visibility" in proc.stderr


def test_zero_row_source_pass_never_authorizes_retirement_at_any_floor(tmp_path):
    artifact, path, _hits = _partial_run(tmp_path, {f"GET {HANLEY}": [ok(hanley_page(DRIFTED_ROWS))]})
    # The empty pass is otherwise a full-scope, error-free enumeration, so only
    # its emptiness keeps it from being reconciled.
    cre_ingest.strict_full_source_scope(artifact, "hanley")
    ingest, sql = run_dry_ingest(tmp_path, [path], "--mark-missing", "--mark-missing-floor", "0")
    assert ingest.returncode == 0, ingest.stderr[-2000:]
    assert retired_slugs(sql) == ["foundry-commercial"]
