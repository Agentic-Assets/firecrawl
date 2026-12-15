"""Compare both validation paths on the same disposable PostgreSQL snapshots."""

import contextlib
import io
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cre_validate as validate
from run_ingest_text_postgres import (
    SQL_DIR,
    OwnedCluster,
    bootstrap,
    tool,
)

FIXTURE = """
INSERT INTO credeals.cre_brokerages (slug, name) VALUES ('fixture-unknown', 'Unclassified fixture');
WITH cases(slug, external_id, raw_data, status, deleted_at) AS (
  VALUES
  ('jll', 'investor:prefix',
   '{"sourceKey":"jll","salePriceText":" CLOSED ","detailObservedAt":"2026-12-01Z",
     "inventoryObservedAt":"2026-12-01Z","freshnessProvenance":{"generationId":"first",
     "detailScope":"strict","cacheDisposition":"miss"},"nested":[{"detailUnavailable":false}]}'::jsonb,
   'active', NULL::timestamptz),
  ('jll', 'nested-source-key',
   '{"latestInventoryObservation":{"primary":{"sourceKey":"jll-investor",
     "freshnessProvenance":{"generationId":"second","detailScope":"fallback"}}}}',
   'active', NULL),
  ('jll', 'legacy', '{}', 'active', NULL),
  ('jll', 'legacy-deleted', '{"freshnessProvenance":[]}', 'inactive', '2026-11-30Z'),
  ('svn', 'json-null', 'null', 'active', NULL),
  ('svn', 'sql-null', NULL, 'active', NULL),
  ('fixture-unknown', 'unclassified', '["scalar-shape"]', 'active', NULL),
  ('cbre', 'active-for-coverage-only', '{"sourceKey":"cbre-dealflow"}', 'withdrawn', NULL)
)
INSERT INTO credeals.cre_listings
   (brokerage_id,external_id,source_url,status,deleted_at,raw_data,transaction_type,
    title,state,lat,lng,property_type,units,size_sf)
SELECT b.id, a.external_id, 'https://fixture.test/' || a.slug, a.status, a.deleted_at,
       a.raw_data,'sale','Fixture','TX',0,0,'multifamily',12,500
FROM cases a JOIN credeals.cre_brokerages b USING (slug);

INSERT INTO credeals.cre_listing_contacts(listing_id, name, profile_url, avatar_url, vcard_url)
SELECT id, 'One', 'bad', 'https://fixture.test/a', NULL
FROM credeals.cre_listings WHERE external_id = 'investor:prefix'
UNION ALL
SELECT id, 'Two', NULL, 'bad', 'bad'
FROM credeals.cre_listings WHERE external_id IN ('investor:prefix', 'legacy-deleted');

INSERT INTO credeals.cre_listing_documents(listing_id, url)
SELECT id, 'https://jll.com/services/site-boilerplate'
FROM credeals.cre_listings WHERE external_id = 'investor:prefix'
UNION ALL
SELECT id, 'https://fixture.test/property.pdf'
FROM credeals.cre_listings WHERE external_id = 'investor:prefix';

UPDATE credeals.cre_listing_contacts SET is_primary = true;
INSERT INTO credeals.cre_listing_images(listing_id, url, is_primary)
SELECT id, 'https://fixture.test/' || n, true FROM credeals.cre_listings
CROSS JOIN generate_series(1, 2) n WHERE external_id = 'legacy-deleted';

-- Broken historical links must count as orphans, never as active or deleted
-- parent conflicts. Only this disposable fixture drops the FK.
ALTER TABLE credeals.cre_listing_images DROP CONSTRAINT cre_listing_images_listing_id_fkey;
INSERT INTO credeals.cre_listing_images(listing_id, url, is_primary)
SELECT '00000000-0000-0000-0000-000000000001', 'https://fixture.test/orphan/' || n, true
FROM generate_series(1, 2) n;

-- Simulate a historical source index with repeated and stale identities.
DROP INDEX credeals.cre_source_index_uq;
INSERT INTO credeals.cre_source_index(brokerage_id, external_id, source_key, last_enumerated_at)
SELECT brokerage_id, external_id, source_key, clock::timestamptz
FROM credeals.cre_listings CROSS JOIN (VALUES
    ('jll-investor', '2040-01-01Z'), ('jll-investor', '2040-02-01Z'),
    ('jll-investor', NULL), ('jll', '2041-01-01Z')
) clocks(source_key, clock) WHERE external_id = 'investor:prefix';
"""


def run_report(
    db_url, queries, snapshot=None, *, shared=True, session_affinity=True, brokerage=None
):
    build = validate._build_query_batch_script
    projection = validate._shared_validation_queries

    def bound_script(selected, **kwargs):
        script = build(selected, **kwargs)
        if snapshot:
            pin = validate.PIN_STRING_LITERALS
            script = script.replace(
                pin, f"{pin}\nSET TRANSACTION SNAPSHOT '{snapshot}';", 1
            )
        return script

    selected_projection = projection if shared else lambda _queries: ("", {})
    with (
        patch.object(validate, "_build_query_batch_script", bound_script),
        patch.object(validate, "_shared_validation_queries", selected_projection),
        patch.object(
            validate,
            "_supports_shared_validation_projection",
            return_value=session_affinity,
        ),
    ):
        reports, timings, warning = validate.run_queries_with_timings(
            tool("psql"), db_url, queries, brokerage=brokerage
        )
    assert warning == "", warning
    assert list(reports) == list(timings) == list(queries)
    assert all(timing["status"] == "available" for timing in timings.values()), timings
    return reports


def assert_same_report(
    db_url,
    queries,
    snapshot=None,
    *,
    shared_expected=True,
    session_affinity=True,
    brokerage=None,
):
    probe = f"""
SELECT (to_regclass('{validate.VALIDATION_PROJECTION}') IS NOT NULL)::text AS staged,
       current_setting('transaction_read_only') AS read_only;
"""
    # A brokerage audit refuses a family it has no scope for; carry the probe in one it has.
    queries = {**queries, "artifact_run_jobs" if brokerage else "projection_probe": probe}
    baseline = run_report(db_url, queries, snapshot, shared=False, brokerage=brokerage)
    result = run_report(
        db_url, queries, snapshot, session_affinity=session_affinity, brokerage=brokerage
    )
    for report in (baseline, result):
        report.setdefault("projection_probe", report.pop("artifact_run_jobs", None))
    assert baseline.pop("projection_probe") == [{"staged": "false", "read_only": "on"}]
    assert result.pop("projection_probe") == [
        {"staged": str(shared_expected).lower(), "read_only": "on"}
    ]
    assert result == baseline
    return result


def main():
    with OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55387) as cluster:
        psql = [
            tool("psql"),
            "-XqAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            str(cluster.root),
            "-p",
            str(cluster.port),
        ]

        def sql(stmt, db="fixture"):
            return subprocess.run(
                [*psql, "-d", db],
                input=stmt,
                text=True,
                check=True,
                capture_output=True,
                env=cluster.env,
                timeout=30,
            ).stdout.strip()

        sql("CREATE DATABASE fixture TEMPLATE template0 ENCODING 'UTF8'", db="postgres")
        bootstrap(sql)
        migration = (SQL_DIR / "022_cre_cloud_collector.sql").read_text()
        sql(migration.replace("ON DATABASE postgres", "ON DATABASE fixture"))
        sql("ALTER ROLE cre_cloud_collector LOGIN")
        db_url = (
            f"postgresql://cre_cloud_collector@{quote(str(cluster.root), safe='')}:"
            f"{cluster.port}/fixture"
        )
        full = validate.queries_for_profile()
        preflight = validate.queries_for_profile(validate.CHECKPOINT_PREFLIGHT_PROFILE)
        empty = assert_same_report(db_url, full)
        assert empty["source_counts"] == []
        assert empty["child_counts"] == [
            {"source_key": "transwestern", "child_type": "images", "count": "0"}
        ]

        sql(FIXTURE)
        with subprocess.Popen(
            [*psql, "-d", "fixture"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=cluster.env,
        ) as exporter:
            try:
                exporter.stdin.write(
                    "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                    "SELECT pg_export_snapshot();\n"
                )
                exporter.stdin.flush()
                snapshot = exporter.stdout.readline().strip()
                assert re.fullmatch(r"[0-9A-F]+-[0-9A-F]+-[0-9]+", snapshot), snapshot
                # Both validators must see the original data across all query frames.
                sql(
                    "UPDATE credeals.cre_listings SET raw_data = '{}' WHERE external_id = 'investor:prefix'"
                )
                seeded = assert_same_report(db_url, full, snapshot)
                reduced = assert_same_report(db_url, preflight, snapshot)
                brokerage = validate.queries_for_profile(validate.BROKERAGE_PROFILE)
                for slug in ("jll", "cbre", "svn"):
                    scoped = assert_same_report(db_url, brokerage, snapshot, brokerage=slug)
                    assert {row["brokerage_slug"] for row in scoped["source_counts"]} == {slug}
                assert all(seeded[name] == reduced[name] for name in preflight)
                assert seeded["freshness_generations"]
                investor = next(row for row in seeded["inventory_generation_fingerprints"]
                                if row["source_key"] == "jll-investor")
                assert investor["row_count"] == "2"
                assert investor["max_observation_at"] == "2040-02-01 00:00:00Z"
                assert seeded["primary_child_conflicts"] == [
                    {"child_type": "contacts", "listings": "1"}
                ]
                assert seeded["historical_primary_child_conflicts"] == [
                    {"child_type": "images", "listings": "1"}
                ]
                assert [row for row in seeded["orphans"] if row["orphan_rows"] != "0"] == [
                    {"child_type": "images", "orphan_rows": "2"}
                ]
                assert any(
                    row["source_key"] == "jll" and row["soft_deleted"] == "1"
                    for row in seeded["source_counts"]
                )
                assert {
                    row["child_type"]: row["count"]
                    for row in seeded["child_counts"]
                    if row["source_key"] == "jll-investor"
                } == {
                    "contacts": "2",
                    "documents": "1",
                    "images": "0",
                    "links": "0",
                    "media": "0",
                }
                assert any(
                    row["source_key"] == "jll-investor"
                    and row["closed_price_text_active"] == "1"
                    for row in seeded["listing_basis_quality"]
                )
                assert {
                    row["check_name"]: row["count"]
                    for row in seeded["bad_child_urls"]
                    if row["check_name"].startswith("contact_")
                } == {
                    f"contact_bad_{part}_url": "1"
                    for part in ("avatar", "profile", "vcard")
                }
            finally:
                exporter.stdin.close()
                if exporter.wait(timeout=10):
                    raise RuntimeError("snapshot fixture could not settle")

        assert_same_report(
            db_url, preflight, shared_expected=False, session_affinity=False
        )
        sql("REVOKE TEMP ON DATABASE fixture FROM PUBLIC, cre_cloud_collector")
        assert_same_report(db_url, preflight, shared_expected=False)
        sql("GRANT TEMP ON DATABASE fixture TO cre_cloud_collector")
        assert_same_report(
            db_url + "?options=-c%20default_transaction_read_only%3Don",
            preflight,
            shared_expected=False,
        )

        sql("""UPDATE credeals.cre_listings
               SET raw_data = '{"inventoryObservedAt":"2026-12-01Z","freshnessProvenance":[]}'
               WHERE external_id = 'investor:prefix'""")
        for shared in (False, True):
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                try:
                    run_report(db_url, full, shared=shared)
                except SystemExit as exc:
                    assert str(exc) == "psql exited 3", exc
                else:
                    raise AssertionError("malformed provenance was accepted")
            assert "cannot call populate_composite on an array" in stderr.getvalue(), (
                stderr.getvalue()
            )
        # A reduced validation profile must never parse full-only provenance.
        assert_same_report(db_url, preflight)
        print(
            "Complete and preflight report parity, timing, restricted role, fallback and failure checks passed"
        )


if __name__ == "__main__":
    main()
