"""AGENTIC-6961. Compare full generated transactions on two identical disposable PG17 databases.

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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from run_ingest_text_postgres import OwnedCluster, bootstrap, tool
from test_matthews_targeted_refresh import fixture_batch

import cre_ingest as ingest
from matthews_partial.fill import _historical_url_key


def generated(items, at, *, run_key=None, targets=None):
    rows = [ingest.to_row(item, {}, at) for item in items]
    ingest.apply_status_activation_gate(rows, False)
    job = {
        "slug": rows[0]["slug"],
        "discovered": len(rows),
        "saved": len(rows),
        "errors": 0,
        "notes": None,
    }
    return ingest.build_sql(
        rows,
        [job],
        at,
        set(),
        artifact_run_key=run_key,
        matthews_targeted_targets=targets,
        skip_post_commit_summary=True,
    )


def compare_sql(original):
    """Use the writer's own projected columns. Refuse any drift in the fixture seam."""
    for table, columns in (
        ("images", "listing_id, url, is_primary, display_order"),
        ("documents", "listing_id, doc_type, title, url"),
    ):
        name = f"credeals.cre_listing_{table}"
        start = original.index(f"INSERT INTO {name} ({columns})\n")
        insert = original[start : original.index(";", start) + 1]
        delete = next(
            line for line in original.splitlines() if line.startswith(f"DELETE FROM {name} ")
        )
        assert original.count(delete) == original.count(insert) == 1
        assert "_child_refresh" in delete and "_child_refresh" in insert
        select = insert.split("\n", 1)[1]
        extra = "alt_text" if table == "images" else "file_size_bytes"
        # A document observation must advance its timestamp even when the payload is identical.
        refresh = (
            ""
            if table == "images"
            else f"""
UPDATE {name} SET scraped_at=now()
WHERE listing_id IN (SELECT id FROM _child_refresh)
AND listing_id NOT IN (SELECT listing_id FROM _different_{table});"""
        )
        diff = f"""
CREATE TEMP TABLE _wanted_{table} ({columns}) ON COMMIT DROP AS {select}
CREATE TEMP TABLE _different_{table} ON COMMIT DROP AS
WITH prior AS (
  SELECT {columns}, {extra} AS metadata FROM {name}
  WHERE listing_id IN (SELECT id FROM _child_refresh)
), wanted AS (
  SELECT *, NULL::{("text" if table == "images" else "bigint")} AS metadata FROM _wanted_{table}
)
SELECT DISTINCT listing_id FROM (
  (TABLE prior EXCEPT ALL TABLE wanted)
  UNION ALL
  (TABLE wanted EXCEPT ALL TABLE prior)
) differences;
DELETE FROM {name} WHERE listing_id IN (SELECT listing_id FROM _different_{table});
{refresh}
"""
        original = original.replace(delete, diff, 1).replace(
            insert,
            f"""INSERT INTO {name} ({columns})
SELECT * FROM _wanted_{table} WHERE listing_id IN (SELECT listing_id FROM _different_{table});""",
            1,
        )
    return original


def prove_first_sightings(sql):
    claims, artifact = fixture_batch()
    sealed = json.dumps(artifact, sort_keys=True).encode()
    key, _ = ingest.artifact_run_identity_from_digests([hashlib.sha256(sealed).hexdigest()])
    items = ingest.validate_matthews_targeted_artifact(json.loads(sealed), claims)
    at = artifact["runMeta"]["startedAt"]
    # A queue claim cannot create its own eligible parent.
    sql(
        generated(items, at, targets=ingest.matthews_targeted_sql_context(artifact, claims)),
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
        sql(f"SELECT listings_saved FROM credeals.cre_scrape_jobs WHERE artifact_run_key='{key}'")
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
    for key, transform in (("baseline", lambda query: query), ("candidate", compare_sql)):
        item = {
            "sourceKey": "jll",
            "id": key,
            "url": f"https://property.jll.com/listings/{key}",
            "transactionMode": "sale",
            "salePriceUsd": 3250000,
            "salePriceText": "$3.25M",
            "photos": ["https://example.invalid/photo.jpg"],
            "documents": [
                {"url": "https://example.invalid/offer.pdf", "title": "$3.25M brochure"},
                {"url": "https://example.invalid/plan.pdf", "title": "Floor plan"},
            ],
        }
        sql(transform(generated([item], "2026-11-01T00:00:00Z")))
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
        cold_inspect = inspect.replace(f"external_id='{key}'", f"external_id='cold-{key}'")
        cold_inspect = cold_inspect.replace(
            "scraped_at = '2026-11-01T00:00:00Z'", "scraped_at IS NULL"
        )
        for n in (0, 1):
            sql(transform(generated([cold], f"2026-11-01T00:0{n}:00Z")))
            first = sql(cold_inspect)
            assert first == "t|true|f|t|1|2|1|1", first

        item.update(hidePrice=True, detailError="hidden $3.25M", documents=[], photos=[])
        for n in (1, 2):
            sql(transform(generated([item], f"2026-11-01T00:0{n}:00Z")))
            after = sql(inspect)
            assert after == "t|true|f|t|1|2|1|1", after


def batch(round_number, count, churn):
    rows = []
    for i in range(count):
        photos = [f"https://example.invalid/{i}/{j}.jpg" for j in range(12)]
        docs = [
            {"url": f"https://example.invalid/{i}.pdf", "title": "Sale", "docType": "flyer"}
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
                {"url": f"https://example.invalid/video/{i}", "provider": f"source-{round_number}"}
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
    # Child UUIDs and trigger clocks differ across databases. Compare complete value multisets.
    tables = {
        "images": [],
        "documents": ["scraped_at"],
        "contacts": ["created_at"],
        "media": ["created_at", "scraped_at"],
        "links": ["created_at", "scraped_at"],
    }
    checks = {}
    for table, omitted in tables.items():
        fields = ",".join(f"'{field}'" for field in ("id", *omitted))
        checks[table] = sql(
            f"""SELECT count(*),md5(jsonb_agg(value ORDER BY value)::text)
           FROM (SELECT to_jsonb(c)-ARRAY[{fields}] AS value FROM credeals.cre_listing_{table} c) rows""",
            db,
        )
    for table, fields in (
        ("listings", "'updated_at'"),
        ("source_index", "'updated_at'"),
        ("scrape_jobs", "'created_at'"),
    ):
        checks[table] = sql(
            f"""SELECT md5(jsonb_agg(value ORDER BY value)::text)
          FROM (SELECT to_jsonb(c)-ARRAY[{fields}] AS value FROM credeals.cre_{table} c) rows""",
            db,
        )
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-disposable-fixture", required=True, action="store_true")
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
        assert sql("SHOW listen_addresses") == "" and sql("SHOW server_version").startswith("17.")
        bootstrap(sql)
        prove_first_sightings(sql)
        prove_withholding(sql)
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
        original = generated(batch(n, count, churn), f"2026-11-01T0{int(churn)}:0{n}:00Z")
        candidate = compare_sql(original)
        for db in databases[:: 1 if n % 2 else -1]:
            lsn = sql("SELECT pg_current_wal_insert_lsn()")
            start = time.monotonic()
            sql(candidate if db == "candidate" else original, db)
            elapsed = time.monotonic() - start
            wal = int(sql(f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{lsn}')"))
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
        assert left == right, {k: (left[k], right[k]) for k in left if left[k] != right[k]}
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
    for table in ["cre_listing_images", "cre_listing_documents"]:
        assert a["child_mutations"][table] > 0
        if churn:
            assert b["child_mutations"][table] == a["child_mutations"][table]
        else:
            assert 0 < b["child_mutations"][table] < a["child_mutations"][table]
    summary["decision"] = (
        "study further"
        if b["median_s"] < a["median_s"] and b["median_wal"] < a["median_wal"] and not churn
        else "full"
    )
    return summary


if __name__ == "__main__":
    main()
