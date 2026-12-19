"""Exercise the experimental fill against an isolated, networkless database."""
import argparse
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE / "observation_store")]
from owned_observation_fixture_cluster import OwnedCluster, tool

from cre_ingest import database_target_fingerprint_from_url
from matthews_partial import worker
from matthews_partial.fill import fill_sql, readback_sql, stage_observations
from matthews_partial.worker import settled_readback_sql
from tests.test_matthews_partial_custody import sealed_claims


def run(*args, input_text=None):
    result = subprocess.run(args, input=input_text, text=True, capture_output=True, check=False, timeout=90)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def observation(identity, **fields):
    url = "https://www.matthews.com/properties/" + identity
    return {"schema": "matthews-completed-parse-observation/v1", "sourceKey": "matthews", "observation": {
        "id": identity, "url": url, "canonicalUrl": url,
        "inventoryObservedAt": "2026-11-07T00:00:00Z", "detailObservedAt": "2026-11-07T00:01:00Z",
        "freshnessProvenance": {"generationId": "fixture", "method": "matthews_canonical_detail",
            "identityMethod": "canonical_property_url", "cacheDisposition": "live", "detailScope": "detail_page"}, **fields}}


def schema(sql):
    migration_dir = Path(__file__).resolve().parents[2] / "sql"
    master = (migration_dir / "000_run_all.sql").read_text()
    master = re.sub(r"^\\i (\S+)\s*$", lambda m: (migration_dir / m[1]).read_text(), master, flags=re.MULTILINE)
    sql(master)
    lifecycle = "\n".join(["\\set CRE_APPROVE_LISTING_LIFECYCLE 1", "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
        "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-4308", "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
        (migration_dir / "016_cre_listing_lifecycle.sql").read_text()])
    sql(lifecycle)


def exercise_reader(cluster, db, psql):
    """Run the real checkpoint reader against both current and historical evidence."""
    def sql(text):
        return run(*psql, input_text=text)

    uri = f"postgresql://{quote(str(cluster.root), safe='')}:{cluster.port}/{db}"
    target = database_target_fingerprint_from_url(uri)["value"]
    env = cluster.root / "synthetic.env"
    env.write_text("POSTGRES_URL=" + uri + "\n")
    env.chmod(0o600)
    held = ["Z-hold", "alpha.hold", "alpha-hold", "alpha%2fhold", "stale"]
    updated = ["Z-update", "alpha.update", "alpha-update"]
    unchanged = ["same"]
    for group, ids in (("held", held), ("mixed", held + updated + unchanged), ("unchanged", unchanged)):
        if group == "mixed":
            sql("""INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,scraped_at)
                SELECT id,k,'https://www.matthews.com/properties/'||k,'https://www.matthews.com/properties/'||k,'active','{}',NULL
                FROM credeals.cre_brokerages CROSS JOIN unnest(ARRAY['Z-update','alpha.update','alpha-update','same']) k
                WHERE slug='matthews'""")
        root = cluster.root.resolve() / db / group / "fixture"
        path, envelope = sealed_claims(root, ids, target)
        bound = worker.context(path, envelope, code_sha="a"*40, dirty=False, target_sha256=target, attempt_id="d"*32)
        rows, binding = bound["rows"], bound["sql_binding"]

        def read(path=path, envelope=envelope):
            with patch("cre_checkpoint_refresh.git_identity", return_value=("a"*40, False)):
                return worker.run_readback(path, envelope, target_sha256=target, attempt_id="d"*32, env_file=env)

        assert read()["occupied_jobs"] == 0
        sql(fill_sql(rows, binding))
        wrong = {**binding, "attempt_id": "3"*32}
        assert json.loads(sql(readback_sql(rows, wrong)))["matching_jobs"] == 0
        result = read()
        assert result["verified_jobs"] == 1
        assert result["held"] == (sorted(held) if group != "unchanged" else []), (group, result)
        assert result["held_reasons"] == {
            identity: "identity_conflict_or_unknown" if identity == "stale" else "no_existing_parent"
            for identity in result["held"]
        }
        assert result["updated"] == (sorted(updated + unchanged) if group == "mixed" else [])
        assert result["updated_transactions"] == {"sale": len(result["updated"]), "lease": 0}
        where = f"WHERE artifact_run_key='matthews-partial-v1:{binding['artifact_sha256']}'"
        notes = f"SELECT notes FROM credeals.cre_scrape_jobs {where}"
        current = sql(notes)
        assert json.loads(current)["schema"] == "matthews-partial-receipt-v2"
        update = "UPDATE credeals.cre_scrape_jobs SET notes="
        # A valid-format reason change still invalidates the v2 checksum.
        if group == "held":
            sql(update + "jsonb_set(notes::jsonb,'{held_reasons,Z-hold}', '\"record_write_rejected\"')::text " + where)
            assert read()["verified_jobs"] == 0
            sql(update + "$json$" + current + "$json$ " + where)
        # Build the historical v1 fixture using the database's own collation.
        sql(update + """((notes::jsonb - 'partition_sha256') || jsonb_build_object(
            'schema','matthews-partial-receipt-v1',
            'held',COALESCE((SELECT jsonb_agg(k ORDER BY k) FROM jsonb_array_elements_text(notes::jsonb->'held') k),'[]'),
            'held_reasons',COALESCE((SELECT jsonb_object_agg(k,'identity_conflict_or_unknown'::text)
                FROM jsonb_array_elements_text(notes::jsonb->'held') k),'{}'),
            'updated',COALESCE((SELECT jsonb_agg(k ORDER BY k) FROM jsonb_array_elements_text(notes::jsonb->'updated') k),'[]')))::text """ + where)
        legacy = sql(notes)
        old = json.loads(legacy)
        if db == "english" and group != "unchanged":
            assert old["held"] != result["held"], "need a non-C ordering counterexample"
            if group == "mixed":
                assert old["updated"] != result["updated"]
        assert read() == {**result, "held_reasons": old["held_reasons"]} and sql(notes) == legacy
        if group == "mixed":
            for change in (
                {"held": old["held"][::-1]}, {"updated": old["updated"][::-1]},
                # Both replacements preserve the original locale's sort order and cardinality.
                {"updated": ["Z-foreign" if k == "Z-update" else k for k in old["updated"]]},
                {"updated": ["Z-hold" if k == "Z-update" else k for k in old["updated"]]},
                {"updated": ["same"]*len(old["updated"])},
                {"held": ["Z-hold"]*len(old["held"])},
                {"held_reasons": {}}, {"held_reasons": {**old["held_reasons"], "Z-hold": "invalid"}},
                {"held_reasons": {**old["held_reasons"], "Z-hold": "no_existing_parent"}},
                {"postimage_sha256": "1"*64}, {"binding_sha256": "1"*64},
            ):
                sql(update + "$json$" + json.dumps({**old, **change}) + "$json$ " + where)
                try:
                    assert read()["verified_jobs"] == 0, change
                except ValueError as exc:
                    assert "partition invalid" in str(exc), exc
    print(f"{db}: checkpoint reader verified v1/v2 held, mixed, unchanged and rejected altered receipts")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--locales", action="store_true", help="use owned socket-only PostgreSQL 17 with C and ICU")
    if parser.parse_args().locales:
        with OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55478) as cluster:
            psql = [tool("psql"), "-XqAt", "-h", str(cluster.root), "-p", str(cluster.port), "-v", "ON_ERROR_STOP=1"]
            for db, locale in (("byte_order", "LOCALE_PROVIDER=libc LOCALE='C'"),
                               ("english", "LOCALE_PROVIDER=icu ICU_LOCALE='en-US'")):
                run(*psql, "-d", "postgres", input_text=f"CREATE DATABASE {db} ENCODING 'UTF8' TEMPLATE template0 {locale};")
                commands = [*psql, "-d", db]
                exercise_sql(commands)
                exercise_reader(cluster, db, commands)
        return

    name = "matthews-partial-fill-" + uuid.uuid4().hex[:12]
    container_id = None
    try:
        container_id = run("docker", "run", "-d", "--rm", "--pull=never", "--name", name, "--network=none", "--cpus=0.5", "--memory=512m", "--pids-limit=128", "--tmpfs", "/var/lib/postgresql/data:rw,size=256m", "-e", "POSTGRES_PASSWORD=synthetic-only", "postgres:17")
        for _ in range(100):
            probe = subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres"], capture_output=True, check=False)
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)
            if probe.returncode == 0 and (logs.stdout + logs.stderr).count("database system is ready to accept connections") >= 2:
                break
            time.sleep(.2)
        else:
            raise RuntimeError("isolated postgres did not start")
        exercise_sql(["docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q", "-tA", "-v", "ON_ERROR_STOP=1"])
    finally:
        if container_id:
            subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, check=False)


def exercise_sql(psql):
    def sql(text):
        return run(*psql, input_text=text)

    schema(sql)
    sql("""INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,title,scraped_at)
SELECT id,'known','https://www.matthews.com/properties/known','https://www.matthews.com/properties/known','active','{\"old\":\"retained\"}','Existing title',NULL FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,status,raw_data,title)
SELECT id,'other','https://www.matthews.com/properties/conflict','active','{}','Other' FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,title)
SELECT id,'legacy%2f','https://www.matthews.com/properties/legacy%2f','https://www.matthews.com/properties/legacy%2f','active','{}',NULL FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,status,raw_data,title)
SELECT id,'legacy-owner','http://Matthews.com/properties/legacy%2F/?old=1','active','{}','Legacy owner' FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,scraped_at)
SELECT id,'bad','https://www.matthews.com/properties/bad','https://www.matthews.com/properties/bad','active','{}',NULL FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,scraped_at)
SELECT id,'stale','https://www.matthews.com/properties/stale','https://www.matthews.com/properties/stale','active','{}','2026-11-08T00:00:00Z' FROM credeals.cre_brokerages WHERE slug='matthews';
CREATE FUNCTION credeals.fixture_bad_row() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
 IF NEW.external_id='bad' THEN RAISE check_violation USING MESSAGE='synthetic record-local failure'; END IF;
 RETURN NEW; END $$;
CREATE TRIGGER fixture_bad_row BEFORE UPDATE ON credeals.cre_listings FOR EACH ROW EXECUTE FUNCTION credeals.fixture_bad_row();
INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url,last_seen,last_enumerated_at)
SELECT id,'known','matthews','https://www.matthews.com/properties/known',NULL,NULL FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url,last_seen,last_enumerated_at)
SELECT id,'indexed','matthews','https://www.matthews.com/properties/indexed',NULL,NULL FROM credeals.cre_brokerages WHERE slug='matthews';
INSERT INTO credeals.cre_listing_images(listing_id,url)
SELECT id,'https://example.test/old.jpg' FROM credeals.cre_listings WHERE external_id='known';
INSERT INTO credeals.cre_listing_media(listing_id,media_type,url,title)
SELECT id,'video','https://example.test/old-video','Existing video' FROM credeals.cre_listings WHERE external_id='known';
INSERT INTO credeals.cre_listing_links(listing_id,link_type,url)
SELECT id,'external_listing','https://example.test/old-link' FROM credeals.cre_listings WHERE external_id='known';""")
    staged=stage_observations([observation("known",name="Incoming title",description="New description",buildingSizeSqft=4000,capRatePct=6.5),
                               observation("bad",name="Fails"),observation("conflict",name="Conflicted"),observation("new",name="New"),observation("stale",name="Stale"),
                               observation("legacy%2f",name="Must remain held"), observation("indexed",name="Index only")],
                              "fixture","2026-11-06T23:59:00Z","2026-11-07T00:02:00Z")
    binding = {"artifact_sha256": "a" * 64, "database_target_sha256": "b" * 64,
               "producer_sha": "c" * 40, "generation_id": "fixture", "attempt_id": "d" * 32,
               "started_at": "2026-11-06T23:59:00Z", "finished_at": "2026-11-07T00:02:00Z"}
    before = json.loads(sql(readback_sql(staged, binding)))
    assert before["occupied_jobs"] == 0 and before["matching_jobs"] == 0 and before["verified_jobs"] == 0, before
    sql(fill_sql(staged, binding))
    receipt = json.loads(sql(readback_sql(staged, binding)))
    assert receipt == {"occupied_jobs": 1, "matching_jobs": 1, "verified_jobs": 1,
                       "held": ["bad", "conflict", "indexed", "legacy%2f", "new", "stale"],
                       "held_reasons": {"bad": "record_write_rejected", "conflict": "identity_conflict_or_unknown",
                                        "indexed": "identity_conflict_or_unknown", "legacy%2f": "identity_conflict_or_unknown",
                                        "new": "no_existing_parent", "stale": "identity_conflict_or_unknown"},
                       "updated": ["known"]}, receipt
    reread=sql("""SELECT jsonb_build_object('title',title,'description',description,'status',status,'raw_data',raw_data,
'size_sf',size_sf,'cap_rate',cap_rate,'images',(SELECT jsonb_agg(url) FROM credeals.cre_listing_images WHERE listing_id=l.id)) FROM credeals.cre_listings l WHERE external_id='known';""")
    assert json.loads(reread)=={"title":"Existing title","description":"New description","status":"active","raw_data":{"old":"retained"},"size_sf":4000,"cap_rate":0.065,"images":["https://example.test/old.jpg"]}, reread
    assert sql("SELECT count(*) FROM credeals.cre_listings;")=="6"
    assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='legacy%2f' AND title IS NULL;") == "1"
    assert sql("SELECT count(*) FROM credeals.cre_listing_media WHERE url='https://example.test/old-video';") == "1"
    assert sql("SELECT count(*) FROM credeals.cre_listing_links WHERE url='https://example.test/old-link';") == "1"
    # A single index row owns its native ID and can compete for a different
    # candidate via a historical URL. Its two keys must not be conflated.
    sql("""INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url)
SELECT id,'alias-owner','matthews','http://Matthews.com/properties/KNOWN/?tracking=1'
FROM credeals.cre_brokerages WHERE slug='matthews';""")
    assert json.loads(sql(readback_sql(staged, binding)))["verified_jobs"] == 0
    probe = stage_observations([observation("known"), observation("alias-owner")],
                               "fixture", binding["started_at"], binding["finished_at"])
    probe_binding = {**binding, "artifact_sha256": "b" * 64}
    sql(fill_sql(probe, probe_binding))
    conflicts = json.loads(sql(readback_sql(probe, probe_binding)))
    assert conflicts["verified_jobs"] == 1 and conflicts["held_reasons"] == {
        "known": "identity_conflict_or_unknown", "alias-owner": "identity_conflict_or_unknown",
    }, conflicts
    sql("DELETE FROM credeals.cre_source_index WHERE external_id='alias-owner';")
    assert json.loads(sql(readback_sql(staged, binding))) == receipt
    # A URL-only historical parent with two matching URLs still invalidates
    # the original receipt, even if its native ID is missing.
    sql("""INSERT INTO credeals.cre_listings(brokerage_id,source_url,canonical_url,raw_data)
SELECT id,'https://matthews.com/properties/known','https://matthews.com/properties/KNOWN/','{}'
FROM credeals.cre_brokerages WHERE slug='matthews';""")
    assert json.loads(sql(readback_sql(staged, binding)))["verified_jobs"] == 0
    sql("DELETE FROM credeals.cre_listings WHERE external_id IS NULL;")
    assert json.loads(sql(readback_sql(staged, binding))) == receipt
    # Hold the actual writer in a deferred commit trigger after it has
    # acquired the lifecycle lock. A read before settlement sees no receipt.
    sql("""INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data)
SELECT id,'late','https://www.matthews.com/properties/late','https://www.matthews.com/properties/late','active','{}'
FROM credeals.cre_brokerages WHERE slug='matthews';
CREATE FUNCTION credeals.fixture_delay_commit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN PERFORM pg_sleep(4); RETURN NULL; END $$;
CREATE CONSTRAINT TRIGGER fixture_delay_commit AFTER INSERT ON credeals.cre_scrape_jobs
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION credeals.fixture_delay_commit();""")
    late_binding = {**binding, "artifact_sha256": "9" * 64, "attempt_id": "8" * 32}
    late = stage_observations([observation("late", name="Late")], "fixture",
        "2026-11-06T23:59:00Z", "2026-11-07T00:02:00Z")
    writer = subprocess.Popen(psql,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    writer.stdin.write(fill_sql(late, late_binding))
    writer.stdin.close()
    for _ in range(100):
        if sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep';") != "0":
            break
        time.sleep(.05)
    else:
        raise AssertionError("writer did not reach delayed commit")
    timeout_sql = settled_readback_sql(late, late_binding).replace("lock_timeout = '30s'", "lock_timeout = '100ms'")
    timed_out = subprocess.run(psql, input=timeout_sql, text=True,
        capture_output=True, check=False, timeout=10)
    assert timed_out.returncode != 0 and "lock timeout" in timed_out.stderr, timed_out.stderr
    writer.kill()
    writer.wait(timeout=10)
    assert json.loads(sql(readback_sql(late, late_binding)))["occupied_jobs"] == 0
    settled = json.loads(sql(settled_readback_sql(late, late_binding)))
    assert settled["occupied_jobs"] == 1 and settled["verified_jobs"] == 1, settled
    sql("DROP TRIGGER fixture_delay_commit ON credeals.cre_scrape_jobs;")
    wrong_binding = {**binding, "attempt_id": "1" * 32}
    occupied = json.loads(sql(readback_sql(staged, wrong_binding)))
    assert occupied["occupied_jobs"] == 1 and occupied["matching_jobs"] == 0 and occupied["verified_jobs"] == 0
    duplicate = subprocess.run(psql,
        input=fill_sql(staged, binding), text=True, capture_output=True, check=False, timeout=90)
    assert duplicate.returncode != 0 and "reconcile before replay" in duplicate.stderr
    sql("UPDATE credeals.cre_listing_images SET alt_text='changed' WHERE url='https://example.test/old.jpg';")
    changed = json.loads(sql(readback_sql(staged, binding)))
    assert changed["matching_jobs"] == 1 and changed["verified_jobs"] == 0, changed
    sql("""CREATE FUNCTION credeals.fixture_clobber() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
 IF NEW.external_id='known' THEN NEW.title='corrupted'; END IF; RETURN NEW; END $$;
 CREATE TRIGGER fixture_clobber BEFORE UPDATE ON credeals.cre_listings FOR EACH ROW EXECUTE FUNCTION credeals.fixture_clobber();""")
    second_binding = {**binding, "artifact_sha256": "e" * 64, "attempt_id": "f" * 32}
    second_staged = stage_observations([observation("known",street="New address")], "fixture",
        "2026-11-06T23:59:00Z", "2026-11-07T00:02:00Z")
    rejected = subprocess.run(psql,
        input=fill_sql(second_staged, second_binding), text=True, capture_output=True, check=False, timeout=90)
    assert rejected.returncode != 0 and "preserved parent or children changed" in rejected.stderr, rejected.stderr
    assert json.loads(sql(readback_sql(second_staged, second_binding)))["matching_jobs"] == 0
    assert sql("SELECT title FROM credeals.cre_listings WHERE external_id='known';") == "Existing title"
    print("isolated postgres fill/readback passed")


if __name__ == "__main__":
    main()
