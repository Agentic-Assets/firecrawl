"""Prove the one-brokerage audit against the full audit on disposable PostgreSQL.

CBRE is the loaded brokerage and holds two feeds. Every fault is planted in the
second feed, so a check scoped to the feed being loaded would miss it.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cre_checkpoint_refresh as refresh
import cre_refresh_pipeline as pipeline
import cre_validate as validate
from recovery import batch_audit
from run_ingest_text_postgres import SQL_DIR, OwnedCluster, bootstrap, tool

LOADED, OUTSIDE = "cbre", "colliers"
SECOND_FEED = {"cbre": "dealflow:", "colliers": "main:"}
FIXTURE = """
INSERT INTO credeals.cre_zip_cbsa_crosswalk (zip5, state, centroid_lat, centroid_lng)
VALUES ('75201', 'TX', 32.78, -96.80), ('10001', 'NY', 40.75, -74.00);

CREATE TEMP TABLE feeds (slug text, prefix text, source_key text);
INSERT INTO feeds VALUES ('cbre', '', 'cbre'), ('cbre', 'dealflow:', 'cbre-dealflow'),
  ('colliers', '', 'colliers'), ('colliers', 'main:', 'colliers-main'), ('svn', '', 'svn');
INSERT INTO credeals.cre_listings
  (brokerage_id, external_id, source_url, canonical_url, status, transaction_type, property_type,
   title, state, zip, lat, lng, scraped_at, updated_at, last_seen_at, deleted_at, raw_data)
SELECT b.id, f.prefix || n, u.url, u.url, 'active', 'sale',
       t.kind, 'Lee National Avenue ' || t.kind || ' ' || n, 'TX', '75201', 32.78, -96.80,
       '2026-12-01Z', '2026-12-01Z', '2026-12-01Z', CASE WHEN n = 6 THEN '2026-12-02Z'::timestamptz END,
       jsonb_build_object('sourceKey', f.source_key, 'inventoryObservedAt', '2026-12-01Z',
         'freshnessProvenance', jsonb_build_object('generationId', 'first'))
FROM feeds f JOIN credeals.cre_brokerages b USING (slug) CROSS JOIN generate_series(1, 6) n
CROSS JOIN LATERAL (SELECT CASE WHEN n % 2 = 0 THEN 'office' ELSE 'industrial' END AS kind) t
CROSS JOIN LATERAL (SELECT 'https://fixture.test/' || f.source_key || '/' || n AS url) u;

INSERT INTO credeals.cre_listing_contacts (listing_id, name, profile_url, is_primary)
SELECT id, 'Broker ' || n, 'https://fixture.test/broker/' || n, n = 1
FROM credeals.cre_listings CROSS JOIN generate_series(1, 2) n;
INSERT INTO credeals.cre_listing_images (listing_id, url, is_primary)
SELECT id, 'https://fixture.test/image/' || n, n = 1
FROM credeals.cre_listings CROSS JOIN generate_series(1, 4) n;

INSERT INTO credeals.cre_source_index (brokerage_id, external_id, source_key, last_enumerated_at)
SELECT l.brokerage_id, l.external_id, l.raw_data->>'sourceKey', '2026-12-01Z'::timestamptz
FROM credeals.cre_listings l
UNION ALL
SELECT b.id, s.prefix || s.item, s.source_key, '2026-12-01Z'
FROM (VALUES ('cbre', 'dealflow:', 'cbre-dealflow'), ('colliers', 'salestracker:', 'colliers'))
  d(slug, prefix, source_key) JOIN credeals.cre_brokerages b USING (slug)
CROSS JOIN LATERAL (SELECT d.prefix, d.source_key, item FROM
  unnest(ARRAY['card:1', 'card:2', 'scope:inventory-only-watermark']) item) s;
INSERT INTO credeals.cre_enrichment_queue (brokerage_id, source_key, external_id, reason)
SELECT brokerage_id, raw_data->>'sourceKey', external_id, 'new' FROM credeals.cre_listings;
"""
OWNED = "brokerage_id = (SELECT id FROM credeals.cre_brokerages WHERE slug = '{slug}')"
LISTING = f"{OWNED} AND external_id = '{{feed}}1'"
CHILD = f"listing_id = (SELECT id FROM credeals.cre_listings WHERE {LISTING})"
RETIRED = CHILD.replace("{feed}1", "{feed}6")
# One fault per audit family, planted in the named brokerage.
FAULTS = {
    "lifecycle_schema_contract": """ALTER TABLE credeals.cre_source_index
        DROP CONSTRAINT cre_source_index_presence_generation_nonnegative""",
    "totals": f"UPDATE credeals.cre_listings SET deleted_at = '2026-12-03Z' WHERE {LISTING}",
    "source_counts": f"UPDATE credeals.cre_listings SET transaction_type = 'lease' WHERE {LISTING}",
    "inventory_generation_fingerprints": f"""UPDATE credeals.cre_source_index
        SET last_enumerated_at = '2026-12-09Z' WHERE {LISTING}""",
    "freshness_generations": f"""UPDATE credeals.cre_listings SET raw_data =
        jsonb_set(raw_data, '{{{{freshnessProvenance,generationId}}}}', '"foreign"') WHERE {LISTING}""",
    "inventory_only_index": f"""UPDATE credeals.cre_source_index SET soft_deleted = true
        WHERE {OWNED} AND external_id LIKE '%:card:1'""",
    "enrichment_queue_health": f"UPDATE credeals.cre_enrichment_queue SET attempts = 9 WHERE {LISTING}",
    "quality_by_source": f"UPDATE credeals.cre_listings SET canonical_url = 'bad' WHERE {LISTING}",
    "listing_basis_quality": f"""UPDATE credeals.cre_listings
        SET raw_data = raw_data || '{{{{"salePriceText": "Closed"}}}}' WHERE {LISTING}""",
    "coordinate_conflicts": f"UPDATE credeals.cre_listings SET lat = 40.75, lng = -74.00 WHERE {LISTING}",
    "duplicates": f"""UPDATE credeals.cre_listings SET source_url = (
        SELECT source_url FROM credeals.cre_listings WHERE {LISTING.replace("}1", "}2")}) WHERE {LISTING}""",
    "child_counts": f"""DELETE FROM credeals.cre_listing_images WHERE listing_id IN (
        SELECT id FROM credeals.cre_listings WHERE {OWNED} AND external_id IN ('{{feed}}3', '{{feed}}4'))""",
    "bad_child_urls": f"""
        UPDATE credeals.cre_listing_images SET url = 'bad' WHERE is_primary AND {CHILD};
        UPDATE credeals.cre_listing_contacts SET profile_url = 'bad', avatar_url = 'bad', vcard_url = 'bad'
          WHERE is_primary AND {CHILD};
        INSERT INTO credeals.cre_listing_documents (listing_id, url)
          SELECT id, 'bad' FROM credeals.cre_listings WHERE {LISTING};
        INSERT INTO credeals.cre_listing_media (listing_id, url, embed_url)
          SELECT id, 'https://fixture.test/media', 'bad' FROM credeals.cre_listings WHERE {LISTING};
        INSERT INTO credeals.cre_listing_links (listing_id, url)
          SELECT id, 'bad' FROM credeals.cre_listings WHERE {LISTING}""",
    "primary_child_conflicts": f"UPDATE credeals.cre_listing_contacts SET is_primary = true WHERE {CHILD}",
    "orphans": """ALTER TABLE credeals.cre_listing_images DROP CONSTRAINT cre_listing_images_listing_id_fkey;
        INSERT INTO credeals.cre_listing_images (listing_id, url)
        VALUES ('00000000-0000-0000-0000-000000000001', 'https://fixture.test/orphan')""",
    "search_smoke": "UPDATE credeals.cre_listings SET title = replace(title, 'National Avenue', '')",
    "historical_primary_child_conflicts":
        f"UPDATE credeals.cre_listing_images SET is_primary = true WHERE {RETIRED}",
}
# A full audit only reports these; it has never failed a load over them.
REPORT_ONLY = {
    "totals", "source_counts", "inventory_generation_fingerprints", "freshness_generations",
    "inventory_only_index", "enrichment_queue_health", "listing_basis_quality", "coordinate_conflicts",
    "historical_primary_child_conflicts",
}
UNKNOWN_BROKERAGE = """
INSERT INTO credeals.cre_brokerages (slug, name) VALUES ('fixture-unknown', 'Unknown');
INSERT INTO credeals.cre_listings (brokerage_id, external_id, source_url, canonical_url, raw_data)
SELECT id, '1', 'https://fixture.test/u', 'https://fixture.test/u', '{"sourceKey": "unknown"}'
FROM credeals.cre_brokerages WHERE slug = 'fixture-unknown'"""
IDENTITY = {
    "source_key", "check_name", "child_type", "smoke", "contract_item", "metric", "generation_id",
    "evidence_class", "detail_claim",
}


def fault(family, slug):
    return FAULTS[family].format(slug=slug, feed=SECOND_FEED[slug])


def rows(report, family):
    return report["queries"][family] if family in report["queries"] else report[family]


def changes(before, after, family):
    """Every changed cell: a numeric difference, or the old and new text."""
    def cells(report):
        return {
            (tuple(row.get(name) for name in sorted(IDENTITY)), name): value
            for row in rows(report, family) for name, value in row.items() if name not in IDENTITY
        }

    old, new, found = cells(before), cells(after), {}
    for cell in old.keys() | new.keys():
        pair = old.get(cell), new.get(cell)
        if all(value is None or re.fullmatch(r"-?\d+", value) for value in pair):
            change = int(pair[1] or 0) - int(pair[0] or 0)
        else:
            change = pair if pair[0] != pair[1] else 0
        if change:
            found[cell] = change
    return found


class Fixture:
    """One template database; every case works on its own copy."""

    def __init__(self, cluster, root):
        self.cluster, self.root, self.number = cluster, root, 0

    def sql(self, statement, db="fixture"):
        result = subprocess.run(
            [tool("psql"), "-XqAt", "-v", "ON_ERROR_STOP=1", "-h", str(self.cluster.root),
             "-p", str(self.cluster.port), "-d", db],
            input=statement, text=True, capture_output=True, env=self.cluster.env, timeout=60, check=False,
        )
        assert result.returncode == 0, result.stderr

    def copy(self, *statements):
        self.number += 1
        name = f"case_{self.number}"
        self.sql(f"CREATE DATABASE {name} TEMPLATE fixture", db="postgres")
        for statement in statements:
            self.sql(statement, db=name)
        return Case(self, name)


class Case:
    def __init__(self, fixture, name):
        self.fixture, self.name = fixture, name
        self.run = fixture.root / name / "2026-12-01T00{:02}{:02}Z".format(*divmod(fixture.number, 60))
        (self.run / "logs").mkdir(parents=True)
        self.connection = str(self.run / "connection")
        Path(self.connection).write_text(
            f"POSTGRES_URL=postgresql://cre_cloud_collector@{quote(str(fixture.cluster.root), safe='')}"
            f":{fixture.cluster.port}/{name}\n")
        self.target = refresh.database_target_fingerprint(self.connection)

    def sql(self, statement):
        return self.fixture.sql(statement, db=self.name)

    def audit(self, output, *, profile="full", brokerage=None):
        """Run the production command line."""
        path = self.run / output
        path.parent.mkdir(parents=True, exist_ok=True)
        argv = refresh.build_validate_argv(
            path, self.connection, expected_db_target_sha256=self.target["value"],
            profile="brokerage" if brokerage else profile, brokerage=brokerage)
        log = self.run / "logs" / (output.replace("/", "-") + ".log")
        rc = refresh.run_command(argv, log, env=refresh.safe_process_env())
        assert rc == 0, log.read_text()
        return json.loads(path.read_text())

    def drop(self):
        self.fixture.sql(f"DROP DATABASE {self.name}", db="postgres")


def prove_scope_is_exactly_one_brokerage(fixture):
    """With every fault in every brokerage, scoped equals a database of only that one."""
    planted = [
        fault(family, slug) for slug in SECOND_FEED for family in FAULTS
        if family not in validate._FAMILIES_WITHOUT_BROKERAGE | validate.GLOBAL_ONLY_QUERY_NAMES
        and family != "totals"
    ]
    case = fixture.copy(*planted, FAULTS["orphans"])
    scoped, mixed = case.audit("scoped.json", brokerage=LOADED), case.audit("mixed.json")
    foreign = "brokerage_id <> (SELECT id FROM credeals.cre_brokerages WHERE slug = 'cbre')"
    case.sql(f"""SET cre.allow_history_delete = 'on';
        DELETE FROM credeals.cre_source_index WHERE {foreign};
        DELETE FROM credeals.cre_enrichment_queue WHERE {foreign};
        DELETE FROM credeals.cre_listing_images
        WHERE listing_id IN (SELECT id FROM credeals.cre_listings WHERE {foreign});
        DELETE FROM credeals.cre_listings WHERE {foreign};""")
    alone = case.audit("alone.json")
    for family in FAULTS:
        if family in validate.GLOBAL_ONLY_QUERY_NAMES:
            assert family not in scoped["queries"]
            continue
        expected = rows(alone, family)
        if family in validate._FAMILIES_WITHOUT_BROKERAGE:
            expected = rows(mixed, family)
        elif family == "totals":
            expected = [{**row, "value": "not scoped"} if row["metric"] == "v_cre_market_summary" else row
                        for row in expected]
        elif family == "inventory_only_index":
            expected = [row for row in expected if row["source_key"] == "cbre-dealflow"] + [
                row for row in rows(scoped, family) if row["source_key"] != "cbre-dealflow"]
        elif family == "enrichment_queue_health":
            expected = [{**row, "ownership_conflict_count": "0"} for row in expected]
        elif family == "child_counts":
            expected = [row for row in expected if row["source_key"] != "transwestern"]
        assert sorted(rows(scoped, family), key=lambda row: sorted(row.items())) == sorted(
            expected, key=lambda row: sorted(row.items())
        ), family
        if family not in validate._FAMILIES_WITHOUT_BROKERAGE:
            assert rows(scoped, family) != rows(mixed, family), family
    case.drop()


def prove_planted_faults(fixture):
    clean = fixture.copy()
    scoped, full = clean.audit("scoped.json", brokerage=LOADED), clean.audit("full.json")
    clean.drop()
    for family in FAULTS:
        if family in validate.GLOBAL_ONLY_QUERY_NAMES:
            assert family not in scoped["queries"]
            continue  # The terminal audit fault cases exercise these global families.
        inside = fixture.copy(fault(family, LOADED))
        seen, expected = inside.audit("scoped.json", brokerage=LOADED), inside.audit("full.json")
        found = changes(scoped, seen, family)
        assert found and found == changes(full, expected, family), (family, found)
        if family == "bad_child_urls":
            assert len(found) == 7 and set(found.values()) == {1}, found
        verdicts = [
            refresh.compare_validation_quality(scoped, seen, brokerage=LOADED)["failures"],
            refresh.compare_validation_quality(full, expected)["failures"],
        ]
        assert verdicts[0] == verdicts[1], (family, verdicts)
        if family == "lifecycle_schema_contract":
            for report in (seen, expected):
                try:
                    refresh.require_lifecycle_schema_contract(report)
                except refresh.GlobalStageError:
                    continue
                raise AssertionError("a broken lifecycle contract was accepted")
        else:
            assert bool(verdicts[0]) is (family not in REPORT_ONLY), (family, verdicts)
        inside.drop()
        if family in validate._FAMILIES_WITHOUT_BROKERAGE:
            continue
        outside = fixture.copy(fault(family, OUTSIDE))
        unseen, expected = outside.audit("scoped.json", brokerage=LOADED), outside.audit("full.json")
        for other in FAULTS:
            if other not in validate._FAMILIES_WITHOUT_BROKERAGE | validate.GLOBAL_ONLY_QUERY_NAMES:
                assert not changes(scoped, unseen, other), (family, other)
        assert changes(full, expected, family), family
        outside.drop()
    return scoped


def prove_queue_ownership_conflicts_remain_visible(fixture):
    case = fixture.copy("""
INSERT INTO credeals.cre_enrichment_queue (brokerage_id, source_key, external_id, reason, attempts)
SELECT b.id, q.source_key, q.external_id, 'changed', 9
FROM (VALUES ('cbre', 'colliers-main', 'mislabeled-owned'),
             ('cbre', NULL, 'missing-source'),
             ('colliers', 'cbre-dealflow', 'mislabeled-foreign'),
             ('colliers', 'colliers-main', 'consistent-foreign'),
             (NULL, 'cbre-dealflow', 'missing-owner')) q(slug, source_key, external_id)
LEFT JOIN credeals.cre_brokerages b USING (slug);
""")
    report = case.audit("scoped-queue.json", brokerage=LOADED)
    validate.require_brokerage_validation_report(report, LOADED)
    queue = {row["source_key"]: row for row in rows(report, "enrichment_queue_health")}
    assert set(queue) == {"cbre", "cbre-dealflow", "colliers-main", ""}
    for source, backlog, conflicts in (
        ("cbre", "6", "0"), ("cbre-dealflow", "6", "2"),
        ("colliers-main", "0", "1"), ("", "0", "1"),
    ):
        row = queue[source]
        assert (row["backlog_count"], row["retry_count"], row["dead_letter_count"],
                row["ownership_conflict_count"]) == (backlog, backlog, "0", conflicts)
    case.drop()


def run_batch(case, statement):
    """Two loaded brokerages, three feeds, then a fault after the last scoped check."""
    sources = ["cbre", "cbre-dealflow", "svn"]
    manifest = refresh.new_manifest(
        case.run, git_sha="a" * 40, git_dirty=False, sources=sources, page_cap=0, concurrency=1,
        pipeline=True, database_target=case.target)
    case.audit("pre-validation.json", profile="checkpoint-preflight")
    manifest["preflight"].update(
        shared_lock=str(case.run / "owner.lock"), validation_path="pre-validation.json",
        validation_sha256=refresh.sha256_file(case.run / "pre-validation.json"))
    state = manifest["pipeline"] = {"commit_sequence": 0, "units": [], "source_results": {}}
    for number, source in enumerate(sources):
        unit = {"unit_id": f"unit-{number}", "sources": [source], "state": "preparing"}
        state["units"].append(unit)
        brokerage = batch_audit.brokerage_for([source])
        (case.run / "pipeline" / unit["unit_id"]).mkdir(parents=True)
        before = pipeline.unit_before_report(
            case.run, manifest, unit, case.connection, None, brokerage=brokerage)
        batch_audit.owe(case.run, manifest, lambda: None)
        state["commit_sequence"] += 1
        relative = f"pipeline/{unit['unit_id']}/validation.json"
        after = case.audit(relative, brokerage=brokerage)
        quality = refresh.compare_validation_quality(
            json.loads(before.read_text()), after, brokerage=brokerage)
        assert quality["ok"], quality
        unit.update(state="verified", validation_path=relative, finished_at=refresh.utc_now(),
                    validation_sha256=refresh.sha256_file(case.run / relative))
    assert (case.run / refresh.PENDING_BATCH_AUDIT).exists()
    if statement:
        case.sql(statement)
    try:
        batch_audit.settle(case.run, manifest, case.connection, lambda: None)
    except refresh.GlobalStageError as exc:
        assert str(exc) == "full batch audit failed", exc
    assert not (case.run / refresh.PENDING_BATCH_AUDIT).exists()
    return state["batch_audit"], json.loads((case.run / "batch-audit.json").read_text())


def prove_batch_audit_catches_what_no_load_check_could(fixture):
    case = fixture.copy()
    verdict, clean = run_batch(case, None)
    assert (verdict["status"], verdict["failures"]) == ("passed", []), verdict
    case.drop()
    faults = {(family, slug): fault(family, slug) for family in FAULTS for slug in (OUTSIDE, LOADED)}
    faults["inventory_generation_fingerprints", "unknown"] = UNKNOWN_BROKERAGE
    caught = {}
    for (family, slug), statement in faults.items():
        case = fixture.copy()
        verdict, report = run_batch(case, statement)
        assert changes(clean, report, family), (family, slug)
        must_fail = family not in REPORT_ONLY or slug == "unknown"
        assert verdict["status"] == ("failed" if must_fail else "passed"), (family, slug, verdict)
        assert bool(verdict["failures"]) is must_fail
        caught[family, slug] = verdict["failures"]
        case.drop()
    return caught


def main():
    with (
        OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55391) as cluster,
        tempfile.TemporaryDirectory(prefix="cre-brokerage-audit-") as root,
    ):
        fixture = Fixture(cluster, Path(root).resolve())
        fixture.sql("CREATE DATABASE fixture TEMPLATE template0 ENCODING 'UTF8'", db="postgres")
        bootstrap(fixture.sql)
        migration = (SQL_DIR / "022_cre_cloud_collector.sql").read_text()
        fixture.sql(migration.replace("ON DATABASE postgres", "ON DATABASE fixture"))
        fixture.sql("ALTER ROLE cre_cloud_collector LOGIN")
        fixture.sql(FIXTURE)
        assert set(FAULTS) == set(validate.queries_for_profile())
        prove_scope_is_exactly_one_brokerage(fixture)
        prove_queue_ownership_conflicts_remain_visible(fixture)
        scoped = prove_planted_faults(fixture)
        assert refresh.inventory_coverage_error(rows(scoped, "inventory_generation_fingerprints")) is None
        for (family, slug), failures in prove_batch_audit_catches_what_no_load_check_could(fixture).items():
            print(f"{family} in {slug}: {'; '.join(failures) or 'reported, not a gate'}")
        print(f"One-brokerage audit and batch audit checks passed for {len(FAULTS)} families")


if __name__ == "__main__":
    main()
