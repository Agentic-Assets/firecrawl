"""AGENTIC-7009. Compare ordinary image refresh on two identical disposable PG17 databases.

This experiment only accepts synthetic inputs. No network, database URL, runtime
switch or change to the collector. Requires --execute-disposable-fixture.
"""

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import time
from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cre_ingest as ingest
from matthews_partial.fill import _historical_url_key
from run_ingest_text_postgres import OwnedCluster, bootstrap, tool
from test_matthews_targeted_refresh import fixture_batch


def generated(
    items,
    at,
    *,
    run_key=None,
    targets=None,
    replace_images=False,
    activate_status=False,
):
    rows = [ingest.to_row(item, {}, at) for item in items]
    ingest.apply_status_activation_gate(rows, activate_status)
    job = {
        "slug": rows[0]["slug"],
        "discovered": len(rows),
        "saved": len(rows),
        "errors": 0,
        "notes": None,
    }
    args = (rows, [job], at, set())
    kwargs = {
        "artifact_run_key": run_key,
        "matthews_targeted_targets": targets,
        "skip_post_commit_summary": True,
    }
    if replace_images:
        with patch.object(ingest, "ordinary_image_refresh_sql", return_value=""):
            return ingest.build_sql(*args, **kwargs)
    return ingest.build_sql(*args, **kwargs)


def prove_first_sightings(sql):
    claims, artifact = fixture_batch()
    sealed = json.dumps(artifact, sort_keys=True).encode()
    key, _ = ingest.artifact_run_identity_from_digests(
        [hashlib.sha256(sealed).hexdigest()]
    )
    items = ingest.validate_matthews_targeted_artifact(json.loads(sealed), claims)
    at = artifact["runMeta"]["startedAt"]
    # A queue claim cannot create its own eligible parent.
    sql(
        generated(
            items, at, targets=ingest.matthews_targeted_sql_context(artifact, claims)
        ),
        error="targeted Matthews identity",
    )
    assert sql("SELECT count(*) FROM credeals.cre_listings") == "0"
    # Simulate separately admitted, insert-only first sightings under the lifecycle lock.
    # No handoff to the actual queue or to an existing-parent fill.
    guard = f"""
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s JOIN credeals.cre_listings l USING (brokerage_id)
   WHERE lower(s.external_id) IN (lower(l.external_id), {_historical_url_key("l.source_url")},
                                  {_historical_url_key("l.canonical_url")}))
 OR EXISTS (SELECT 1 FROM _src s JOIN credeals.cre_source_index si USING (brokerage_id)
   WHERE lower(s.external_id) IN (lower(si.external_id), {_historical_url_key("si.url")}))
 THEN RAISE EXCEPTION 'first sighting conflict'; END IF;
END $$;
"""
    marker = "CREATE TEMP TABLE _up ON COMMIT DROP AS"
    first = generated(items, at, run_key=key)
    assert first.count(marker) == 1
    first = first.replace(marker, guard + marker)
    assert first.index("pg_advisory_xact_lock") < first.index("first sighting conflict")
    sql(
        "INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url) "
        "SELECT id,'alias','https://matthews.com/properties/TEST-SALE/?x' "
        "FROM credeals.cre_brokerages WHERE slug='matthews'"
    )
    sql(first, error="first sighting conflict")
    assert sql("SELECT count(*) FROM credeals.cre_scrape_jobs") == "0"
    sql("DELETE FROM credeals.cre_listings WHERE external_id='alias'")
    sql(first)
    # Ignore the acknowledgement. Recover from the exact receipt and readback only.
    assert (
        sql(
            f"SELECT listings_saved FROM credeals.cre_scrape_jobs WHERE artifact_run_key='{key}'"
        )
        == "2"
    )
    assert (
        sql("""SELECT string_agg(l.external_id||':'||l.transaction_type,',' ORDER BY l.external_id)
      FROM credeals.cre_listings l JOIN credeals.cre_source_index s USING (brokerage_id, external_id)
      WHERE l.source_url=l.canonical_url AND l.source_url=s.url AND s.source_key='matthews'
        AND s.observation_present AND l.raw_data->>'id'=l.external_id
        AND l.scraped_at=(l.raw_data->>'detailObservedAt')::timestamptz
        AND l.source_url='https://www.matthews.com/properties/'||l.external_id""")
        == "leasing-test-lease:lease,test-sale:sale"
    )


def prove_withholding(sql):
    for key, replace_images in (("baseline", True), ("candidate", False)):
        item = {
            "sourceKey": "jll",
            "id": key,
            "url": f"https://property.jll.com/listings/{key}",
            "transactionMode": "sale",
            "salePriceUsd": 3250000,
            "salePriceText": "$3.25M",
            "photos": ["https://example.invalid/photo.jpg"],
            "documents": [
                {
                    "url": "https://example.invalid/offer.pdf",
                    "title": "$3.25M brochure",
                },
                {"url": "https://example.invalid/plan.pdf", "title": "Floor plan"},
            ],
        }
        sql(generated([item], "2026-11-01T00:00:00Z", replace_images=replace_images))
        inspect = f"""SELECT sale_price_usd IS NULL, raw_data->>'jllPriceWithheld',
           raw_data::text LIKE '%$3.25M%', scraped_at = '2026-11-01T00:00:00Z',
           (SELECT count(*) FROM credeals.cre_listing_images WHERE listing_id=l.id),
           (SELECT count(*) FROM credeals.cre_listing_documents WHERE listing_id=l.id),
           (SELECT count(title) FROM credeals.cre_listing_documents WHERE listing_id=l.id),
           (SELECT count(*) FROM credeals.cre_listing_documents WHERE listing_id=l.id AND title='Floor plan')
           FROM credeals.cre_listings l WHERE l.external_id='{key}'"""
        initial = sql(inspect)
        assert initial == "f||t|t|1|2|2|1", initial
        # A sparse first sighting has no previous parent. Keep only safe child facts,
        # never manufacture a detail time and do not duplicate them on another failure.
        cold = {
            **item,
            "id": f"cold-{key}",
            "url": f"https://property.jll.com/listings/cold-{key}",
            "hidePrice": True,
            "detailError": "hidden $3.25M",
        }
        cold_inspect = inspect.replace(
            f"external_id='{key}'", f"external_id='cold-{key}'"
        )
        cold_inspect = cold_inspect.replace(
            "scraped_at = '2026-11-01T00:00:00Z'", "scraped_at IS NULL"
        )
        for n in (0, 1):
            sql(
                generated(
                    [cold], f"2026-11-01T00:0{n}:00Z", replace_images=replace_images
                )
            )
            first = sql(cold_inspect)
            assert first == "t|true|f|t|1|2|1|1", first

        item.update(
            hidePrice=True, detailError="hidden $3.25M", documents=[], photos=[]
        )
        for n in (1, 2):
            sql(
                generated(
                    [item], f"2026-11-01T00:0{n}:00Z", replace_images=replace_images
                )
            )
            after = sql(inspect)
            assert after == "t|true|f|t|1|2|1|1", after


def batch(round_number, count, churn):
    rows = []
    for i in range(count):
        photos = [f"https://example.invalid/{i}/{j}.jpg" for j in range(12)]
        docs = [
            {
                "url": f"https://example.invalid/{i}.pdf",
                "title": "Sale",
                "docType": "flyer",
            }
            for _ in range(2)
        ]
        record = {
            "sourceKey": "hanley",
            "id": f"test-{i}",
            "name": f"Test {round_number}",
            "url": f"https://example.invalid/{i}",
            "transactionMode": "sale",
            "transactionType": "Sale",
            "photos": photos,
            "documents": docs,
            "contactsDetailed": [{"name": f"Broker {round_number}"}],
            "media": [
                {
                    "url": f"https://example.invalid/video/{i}",
                    "provider": f"source-{round_number}",
                }
            ],
        }
        if churn:
            photos = [photo + f"?revision={round_number}" for photo in photos]
            record.update(photos=photos)
            docs[0]["title"] = f"Offer {round_number}"
        elif round_number % 2:
            if i == 0:
                photos.reverse()
            elif i == 1:
                docs.pop()
            elif i == 2:
                docs[0]["title"] = "New"
            elif i == 3:
                record.update(preserveChildCollections=True, photos=[], documents=[])
            elif i == 5:
                record.update(detailError="retry", photos=[], documents=[])
            elif i == 4:
                photos[0] = "https://example.invalid/other.jpg"
        rows.append(record)
    return rows


def child_counts(sql, db):
    return Counter(
        json.loads(
            sql(
                """SELECT jsonb_object_agg(relname,n_tup_ins+n_tup_del+n_tup_upd)
      FROM pg_stat_user_tables WHERE schemaname='credeals'
      AND relname IN ('cre_listing_images','cre_listing_documents')""",
                db,
            )
        )
    )


def snapshot(sql, db):
    # New rows get distinct surrogate UUIDs. Compare child value multisets
    # keyed by the same brokerage and external identity on both databases.
    tables = {
        "images": [],
        "documents": ["scraped_at"],
        "contacts": ["created_at"],
        "media": ["created_at", "scraped_at"],
        "links": ["created_at", "scraped_at"],
    }
    checks = {}
    for table, omitted in tables.items():
        fields = ",".join(f"'{field}'" for field in ("id", "listing_id", *omitted))
        checks[table] = sql(
            f"""SELECT count(*),md5(jsonb_agg(value ORDER BY value)::text)
           FROM (SELECT jsonb_build_array(l.brokerage_id,l.external_id,to_jsonb(c)-ARRAY[{fields}]) AS value
                 FROM credeals.cre_listing_{table} c JOIN credeals.cre_listings l ON l.id=c.listing_id) rows""",
            db,
        )
    for table, fields in (
        ("listings", "'id','created_at','updated_at'"),
        ("source_index", "'id','updated_at'"),
        ("scrape_jobs", "'created_at'"),
        ("listing_events", "'id'"),
        ("listing_price_history", "'id','observed_at'"),
    ):
        checks[table] = sql(
            f"""SELECT md5(jsonb_agg(value ORDER BY value)::text)
          FROM (SELECT to_jsonb(c)-ARRAY[{fields}] AS value FROM credeals.cre_{table} c) rows""",
            db,
        )
    return checks


def prove_observation_writes(sql):
    at = "2026-11-01T00:01:00Z"
    prior = batch(0, 8, False)
    current = deepcopy(prior)
    current[0].update(salePriceUsd=1250000, statusBadge="Under Contract")
    current[1]["photos"].reverse()
    current[2]["photos"].append(current[2]["photos"][0])
    current[3].update(detailError="fixture failed detail", photos=[])
    current[4]["documents"][0]["title"] = "Revised terms"
    current[7]["photos"] = []
    current.append(
        dict(
            prior[7], id="first-sighting", url="https://example.invalid/first-sighting"
        )
    )
    sql("CREATE DATABASE observations TEMPLATE postgres", "template1")
    sql(generated(prior, "2026-11-01T00:00:00Z"), "observations")
    sql(
        """
        UPDATE credeals.cre_source_index SET observation_present=false WHERE external_id='test-5';
        UPDATE credeals.cre_listing_images i SET alt_text='prior metadata'
        FROM credeals.cre_listings l WHERE l.id=i.listing_id AND l.external_id='test-6';
    """,
        "observations",
    )
    image_ids = """SELECT array_agg(i.id ORDER BY i.id) FROM credeals.cre_listing_images i
                   JOIN credeals.cre_listings l ON l.id=i.listing_id WHERE l.external_id='test-0'"""
    existing_parent_ids = """SELECT jsonb_agg(jsonb_build_array(id,created_at) ORDER BY external_id)
                             FROM credeals.cre_listings
                             WHERE external_id LIKE 'test-%'"""
    old_images = sql(image_ids, "observations")
    old_parents = sql(existing_parent_ids, "observations")
    for db in ("full_writer", "optimized"):
        sql(f"CREATE DATABASE {db} TEMPLATE observations", "template1")
        query = generated(
            current, at, replace_images=(db == "full_writer"), activate_status=True
        )
        before = snapshot(sql, db)
        # Fail after all writes are staged, before COMMIT. A retry starts from
        # exactly the same content and observation state, including job IDs.
        failed = query.replace("COMMIT;", "SELECT 1 / 0;\nCOMMIT;")
        assert failed != query
        sql(failed, db, error="division by zero")
        assert snapshot(sql, db) == before
        assert sql(image_ids, db) == old_images
        sql(query, db)
        assert (sql(image_ids, db) == old_images) == (db == "optimized")
        assert sql(existing_parent_ids, db) == old_parents
        assert (
            sql(
                """SELECT status, sale_price_usd::int, scraped_at =
          '2026-11-01T00:01:00Z'::timestamptz FROM credeals.cre_listings WHERE external_id='test-0'""",
                db,
            )
            == "under_contract|1250000|t"
        )
        assert (
            sql(
                """
          SELECT l.scraped_at = '2026-11-01T00:00:00Z', i.last_enumerated_at = '2026-11-01T00:01:00Z'
          FROM credeals.cre_listings l JOIN credeals.cre_source_index i USING (brokerage_id,external_id)
          WHERE l.external_id='test-3'""",
                db,
            )
            == "t|t"
        )
        assert (
            sql(
                "SELECT count(*) FROM credeals.cre_listing_events WHERE event_type='reappeared'",
                db,
            )
            == "1"
        )
        assert (
            sql(
                """SELECT h.status, h.sale_price_usd::int, h.observed_at = l.updated_at
               FROM credeals.cre_listing_price_history h
               JOIN credeals.cre_listings l ON l.id=h.listing_id WHERE l.external_id='test-0'""",
                db,
            )
            == "under_contract|1250000|t"
        )
        assert sql(
            "SELECT max(listings_saved) FROM credeals.cre_scrape_jobs", db
        ) == str(len(current))
    left, right = (snapshot(sql, db) for db in ("full_writer", "optimized"))
    assert left == right, {
        key: (left[key], right[key]) for key in left if left[key] != right[key]
    }
    for db in ("full_writer", "optimized", "observations"):
        sql(f"DROP DATABASE {db}", "template1")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute-disposable-fixture", required=True, action="store_true"
    )
    parser.parse_args()
    with OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55494) as cluster:

        def sql(statement, db="postgres", *, error=None):
            result = subprocess.run(
                [
                    tool("psql"),
                    "-XqAt",
                    "-h",
                    str(cluster.root),
                    "-p",
                    str(cluster.port),
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-d",
                    db,
                ],
                input=statement,
                text=True,
                env=cluster.env,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if error:
                assert result.returncode == 3 and error in result.stderr, result.stderr
            else:
                assert result.returncode == 0, result.stderr
            return result.stdout.strip()

        assert sql("SELECT inet_server_addr() IS NULL") == "t"
        assert sql("SHOW listen_addresses") == "" and sql(
            "SHOW server_version"
        ).startswith("17.")
        bootstrap(sql)
        prove_first_sightings(sql)
        prove_withholding(sql)
        prove_observation_writes(sql)
        count = 256
        sql(generated(batch(0, count, False), "2026-11-01T00:00:00Z"))
        sql("""UPDATE credeals.cre_listing_images SET alt_text='prior' WHERE listing_id IN
               (SELECT id FROM credeals.cre_listings WHERE external_id='test-6');
               UPDATE credeals.cre_listing_documents SET file_size_bytes=123 WHERE listing_id IN
               (SELECT id FROM credeals.cre_listings WHERE external_id='test-7')""")
        databases = ["baseline", "candidate"]
        for db in databases:
            sql(f"CREATE DATABASE {db} TEMPLATE postgres", "template1")
        results = {}
        for workload in ("stable", "changed"):
            results[workload] = benchmark(sql, databases, count, workload == "changed")
        print(json.dumps(results, indent=2))


def benchmark(sql, databases, count, churn):
    before = {db: child_counts(sql, db) for db in databases}
    measurements = {db: [] for db in databases}
    for n in range(1, 7):
        items = batch(n, count, churn)
        at = f"2026-11-01T0{int(churn)}:0{n}:00Z"
        for db in databases[:: 1 if n % 2 else -1]:
            statement = generated(items, at, replace_images=(db == "baseline"))
            lsn = sql("SELECT pg_current_wal_insert_lsn()")
            start = time.monotonic()
            sql(statement, db)
            elapsed = time.monotonic() - start
            wal = int(
                sql(f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{lsn}')")
            )
            measurements[db].append((round(elapsed, 4), wal))
            assert (
                sql(
                    """SELECT count(*) FROM credeals.cre_listing_documents d
                    JOIN credeals.cre_listings l ON l.id=d.listing_id
                    WHERE l.external_id LIKE 'test-%' AND l.external_id NOT IN ('test-3','test-5') AND d.scraped_at IS DISTINCT FROM l.updated_at""",
                    db,
                )
                == "0"
            )
        left, right = (snapshot(sql, db) for db in databases)
        assert left == right, {
            k: (left[k], right[k]) for k in left if left[k] != right[k]
        }
    summary = {
        db: {
            "times_wal": results,
            "median_s": statistics.median(r[0] for r in results),
            "child_mutations": dict(child_counts(sql, db) - before[db]),
            "median_wal": statistics.median(r[1] for r in results),
        }
        for db, results in measurements.items()
    }
    a, b = (summary[db] for db in databases)
    assert (
        b["child_mutations"]["cre_listing_documents"]
        == a["child_mutations"]["cre_listing_documents"]
    )
    baseline_images = a["child_mutations"]["cre_listing_images"]
    candidate_images = b["child_mutations"]["cre_listing_images"]
    if churn:
        assert candidate_images == baseline_images
    else:
        assert 0 < candidate_images < baseline_images
    return summary


if __name__ == "__main__":
    main()
