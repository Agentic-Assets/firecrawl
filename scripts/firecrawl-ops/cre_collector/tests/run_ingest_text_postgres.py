"""Prove optional-text projection and scoped child counts on owned, socket-only PG17."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE / "observation_store")]

import cre_ingest
from avison.admission import check_result
from avison.partition import SCHEMA, encode
from avison.sql import build_sql as avison_sql
from avison.sql import readback_sql
from owned_observation_fixture_cluster import OwnedCluster, tool
from test_ingest_stage_contract import (
    FINISHED_AT,
    SQL_DIR,
    _artifact,
    _listing,
    _write,
    run_dry_ingest,
)

KEEP = r"Escaped \u0000 \ud800 \udfff, supplementary 🦉, replacement �"
STARTED = "2026-11-02T05:00:00Z"


def bootstrap(sql):
    master = (SQL_DIR / "000_run_all.sql").read_text()
    sql(
        re.sub(
            r"^\\i (\S+)\s*$",
            lambda m: (SQL_DIR / m[1]).read_text(),
            master,
            flags=re.MULTILINE,
        )
    )
    sql(
        "\\set CRE_APPROVE_LISTING_LIFECYCLE 1\n"
        "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman\n"
        "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-6912\n"
        "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'\n"
        + (SQL_DIR / "016_cre_listing_lifecycle.sql").read_text()
    )


def prove_unprojected_failure(sql):
    sql("CREATE TABLE input_fixture (payload jsonb)")
    for value, error in (
        ("\\u0000", "cannot be converted to text"),
        ("\\ud800", "surrogate"),
        ("\\udfff", "surrogate"),
    ):
        sql(
            "BEGIN; INSERT INTO input_fixture VALUES ('{\"valid\":1}'); "
            f"""INSERT INTO input_fixture VALUES ('{{"invalid":"{value}"}}'); COMMIT;""",
            error=error,
        )
        assert sql("SELECT count(*) FROM input_fixture") == "0"


def prove_ordinary_writer(sql, root):
    existing = _listing("hanley", 0, "sale")
    existing.update(
        description="Prior description",
        extraFacts={"nested": {"prior": "Original nested fact"}},
        documents=[
            {"url": "https://example.test/prior.pdf", "title": "Prior document"}
        ],
    )
    peer = _listing("hanley", 1, "sale")
    peer.update(description=KEEP, highlights=[KEEP])
    dirty = {
        **existing,
        "description": "broken\x00",
        "markdown": "unpaired\ud800",
        "extraFacts": {
            "nested": {"values": ["\udfff", {"good": KEEP}]},
            "key\x00": "must not collide",
            "key�": KEEP,
        },
    }
    artifact = _write(
        root / "source.json", _artifact([dirty, peer], transactions=("sale",))
    )
    original = artifact.read_bytes()
    key, _ = cre_ingest.artifact_run_identity([artifact])
    proc, _ = run_dry_ingest(root, [artifact])
    assert proc.returncode == 0, proc.stderr

    def generate(observed, run_key):
        rows = [cre_ingest.to_row(item, {}, FINISHED_AT) for item in observed]
        return cre_ingest.build_sql(
            rows,
            [
                {
                    "slug": "hanley",
                    "discovered": len(rows),
                    "saved": len(rows),
                    "errors": 0,
                    "notes": None,
                }
            ],
            STARTED,
            set(),
            artifact_run_key=run_key,
            finished_at=FINISHED_AT,
            skip_post_commit_summary=True,
        )

    sql(generate([existing], "fixture-prior"))
    ingest = generate(json.loads(original)["listings"], key)

    # The listings and children are already staged when this failure happens.
    sql("""
      CREATE FUNCTION reject_fixture_job() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'fixture job refused'; END $$;
      CREATE TRIGGER reject_fixture_job BEFORE INSERT ON credeals.cre_scrape_jobs
      FOR EACH ROW EXECUTE FUNCTION reject_fixture_job();
    """)
    sql(ingest, error="fixture job refused")
    assert sql("SELECT count(*) FROM credeals.cre_listings") == "1"
    assert sql("SELECT count(*) FROM credeals.cre_scrape_jobs") == "1"
    assert (
        sql("SELECT extra_facts->'nested'->>'prior' FROM credeals.cre_listings")
        == "Original nested fact"
    )
    sql("DROP TRIGGER reject_fixture_job ON credeals.cre_scrape_jobs")
    sql(ingest)

    rows = json.loads(
        sql("""
      SELECT jsonb_object_agg(external_id,jsonb_build_object(
        'description',description,'markdown',markdown,'highlights',highlights,
        'facts',extra_facts,'raw',raw_data
      )) FROM credeals.cre_listings
    """)
    )
    affected, good = (rows[item["id"]] for item in (existing, peer))
    assert affected["description"] == "Prior description"
    assert affected["markdown"] is None
    assert affected["facts"]["nested"] == {"prior": "Original nested fact"}
    assert affected["facts"]["key�"] == KEEP
    assert affected["raw"]["extraFacts"]["nested"]["values"] == [
        r'"\udfff"',
        {"good": KEEP},
    ]
    assert affected["raw"]["extraFacts"]["key�"] == KEEP
    assert good["description"] == KEEP and good["highlights"] == [KEEP]
    assert good["raw"]["description"] == KEEP
    assert sql("SELECT title FROM credeals.cre_listing_documents") == "Prior document"
    assert (
        sql(
            "SELECT listings_discovered,listings_scraped,listings_saved FROM credeals.cre_scrape_jobs "
            f"WHERE artifact_run_key={cre_ingest.sql_lit(key)}"
        )
        == "2|2|2"
    )
    assert artifact.read_bytes() == original
    assert cre_ingest.artifact_run_identity([artifact])[0] == key


def prove_folded_child_scope(sql):
    # JLL Investor has a prefixed row and an older row resolved from stored JSON.
    # Including the JLL Main sibling or the retired parent would hide the drop.
    sql("""
      WITH parents AS (
        INSERT INTO credeals.cre_listings
          (brokerage_id, external_id, source_url, raw_data, deleted_at)
        SELECT b.id, fixture.external_id, 'https://example.test/' || fixture.external_id,
               fixture.raw_data::jsonb, CASE WHEN fixture.retired THEN now() END
        FROM credeals.cre_brokerages b
        CROSS JOIN (VALUES
          ('investor:scope-guard', '{"sourceKey":"jll-investor"}', false),
          ('legacy-scope-guard', '{"primary":{"sourceKey":"jll-investor"}}', false),
          ('main-scope-guard', '{"sourceKey":"jll"}', false),
          ('investor:retired-scope-guard', '{"sourceKey":"jll-investor"}', true)
        ) fixture(external_id, raw_data, retired)
        WHERE b.slug='jll'
        RETURNING id, external_id
      )
      INSERT INTO credeals.cre_listing_images (listing_id, url)
      SELECT p.id, 'https://example.test/images/' || n
      FROM parents p CROSS JOIN LATERAL generate_series(
          1, CASE WHEN p.external_id='investor:scope-guard' THEN 6 ELSE 10 END
      ) n;
    """)
    row = cre_ingest.to_row(
        {"sourceKey": "jll-investor", "id": "scope-guard",
         "url": "https://example.test/investor:scope-guard", "transactionMode": "sale"},
        {}, FINISHED_AT,
    )

    def generate(current):
        return cre_ingest.build_sql(
            [current], [{"slug": "jll", "discovered": 1, "saved": 1, "errors": 0,
                         "notes": "folded child guard fixture"}],
            STARTED, set(), artifact_run_key="fixture-child-scope", finished_at=FINISHED_AT,
            skip_post_commit_summary=True,
        )

    def counts():
        return json.loads(sql("""
          SELECT jsonb_object_agg(external_id, image_count)
          FROM (SELECT l.external_id, count(i.id) AS image_count
                FROM credeals.cre_listings l
                LEFT JOIN credeals.cre_listing_images i ON i.listing_id=l.id
                WHERE l.external_id LIKE '%scope-guard' GROUP BY l.external_id) counts;
        """))

    before = counts()
    sql(generate(row), error="jll-investor/images fell more than 30%: 16->10")
    assert counts() == before
    assert sql("SELECT count(*) FROM credeals.cre_scrape_jobs WHERE artifact_run_key='fixture-child-scope'") == "0"

    row["images"] = [{"url": "https://example.test/retained.jpg", "isPrimary": True}]
    sql(generate(row))
    assert counts() == {**before, "investor:scope-guard": 1}
    assert sql("SELECT listings_saved FROM credeals.cre_scrape_jobs WHERE artifact_run_key='fixture-child-scope'") == "1"


def prove_avison_writer(sql, root):
    listings = []
    for index, description in ((0, "bad\x00\ud800"), (1, KEEP), (2, KEEP)):
        url = f"https://www.avisonyoung.us/properties/fixture-{index}"
        native = str(9001 + index)
        listing = _listing("avison-young", index, "sale")
        listing.update(
            id=native,
            url=url,
            canonicalUrl=url,
            description=description,
            avisonPublicFactsRetention={"schema": "avison-public-facts-retention/v2"},
            rawSharpLaunch={
                "id": native,
                "url": url,
                "status": "active",
                "description": description,
                "meta_description": "alternate \udfff" if index == 0 else KEEP,
            },
        )
        listings.append(listing)
    data = {
        **_artifact(listings, transactions=("sale",)),
        "schema": SCHEMA,
        "sourceArtifactSha256": "a" * 64,
    }
    artifact = root / "avison.json"
    original = encode(data)
    artifact.write_bytes(original)
    data = json.loads(artifact.read_bytes())
    binding = {
        "artifact_sha256": hashlib.sha256(original).hexdigest(),
        "generation_id": "ingest-text-fixture",
        "held_count": 1,
    }
    attempt = "3" * 32
    sql("""
      INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,description,raw_data)
      SELECT id,'9001','https://www.avisonyoung.us/properties/fixture-0','active',
        'Existing title','Prior prose','{"sourceKey":"avison-young","historicalFact":"survives"}'
      FROM credeals.cre_brokerages WHERE slug='avison-young';
      INSERT INTO credeals.cre_listing_documents (listing_id,url,title)
      SELECT id,'https://example.test/avison-prior.pdf','Avison prior'
      FROM credeals.cre_listings WHERE external_id='9001';
      INSERT INTO credeals.cre_source_index (brokerage_id,external_id,source_key,url,soft_deleted)
      SELECT id,'historic-other','avison-young','https://www.avisonyoung.us/properties/fixture-2',true
      FROM credeals.cre_brokerages WHERE slug='avison-young';
    """)
    sql(avison_sql(data, binding, attempt))
    receipt = json.loads(sql(readback_sql(data, binding, attempt)).splitlines()[-1])
    result = check_result(data, binding, receipt)
    assert result["database_held_count"] == 1 and result["active_count"] == 2
    assert receipt["receipt"]["held"] == ["9003"]
    assert {row["external_id"] for row in receipt["receipt"]["written"]} == {
        "9001",
        "9002",
    }

    rows = json.loads(
        sql("""
      SELECT jsonb_object_agg(external_id,jsonb_build_object(
        'title',title,'description',description,'raw',raw_data
      )) FROM credeals.cre_listings WHERE external_id IN ('9001','9002','9003')
    """)
    )
    assert set(rows) == {"9001", "9002"}
    affected, good = rows["9001"], rows["9002"]
    assert (
        affected["title"] == "Existing title"
        and affected["description"] == "Prior prose"
    )
    assert affected["raw"]["historicalFact"] == "survives"
    assert good["description"] == KEEP
    for row, expected in ((affected, "bad��"), (good, KEEP)):
        (evidence,) = row["raw"]["avisonPositiveObservations"]
        assert evidence["artifactSha256"] == binding["artifact_sha256"]
        listing = evidence["listings"][0]
        assert listing["description"] == expected
        native = listing["rawSharpLaunch"]
        assert native["description"] == expected
        assert native["meta_description"] == (
            "alternate �" if row is affected else KEEP
        )
        assert (native["id"], native["url"], native["status"]) == (
            listing["id"],
            listing["url"],
            "active",
        )
    assert good["raw"]["rawSharpLaunch"]["description"] == KEEP
    assert good["raw"]["rawSharpLaunch"]["meta_description"] == KEEP
    assert (
        sql(
            "SELECT title FROM credeals.cre_listing_documents WHERE url='https://example.test/avison-prior.pdf'"
        )
        == "Avison prior"
    )
    assert (
        sql(
            f"SELECT listings_discovered,listings_scraped,listings_saved FROM credeals.cre_scrape_jobs WHERE id='{attempt}'"
        )
        == "3|3|2"
    )
    assert artifact.read_bytes() == original == encode(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute-disposable-fixture", required=True, action="store_true"
    )
    parser.parse_args()
    with OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55463) as cluster:

        def sql(statement, *, database="fixture", error=None):
            result = subprocess.run(
                [
                    tool("psql"),
                    "-XqAt",
                    "-h",
                    str(cluster.root),
                    "-p",
                    str(cluster.port),
                    "-d",
                    database,
                    "-v",
                    "ON_ERROR_STOP=1",
                ],
                input=statement,
                text=True,
                encoding="utf-8",
                capture_output=True,
                env=cluster.env,
                check=False,
                timeout=60,
            )
            if error:
                assert result.returncode == 3 and error in result.stderr, result.stderr
            else:
                assert result.returncode == 0, result.stderr
            return result.stdout.strip()

        sql(
            "CREATE DATABASE fixture TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'",
            database="postgres",
        )
        version = sql("SHOW server_version")
        assert version.startswith("17.") and sql("SHOW server_encoding") == "UTF8"
        assert sql("SHOW listen_addresses") == ""
        assert sql("SELECT inet_server_addr() IS NULL") == "t"
        bootstrap(sql)
        prove_unprojected_failure(sql)
        prove_ordinary_writer(sql, cluster.root)
        prove_folded_child_scope(sql)
        prove_avison_writer(sql, cluster.root)
        print(
            f"PostgreSQL {version} UTF8 socket-only proof passed for ordinary and Avison ingest, including folded child counts."
        )


if __name__ == "__main__":
    main()
