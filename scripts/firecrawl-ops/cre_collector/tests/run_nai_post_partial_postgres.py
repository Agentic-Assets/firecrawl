"""Small real-schema proof for the NAI post-identity transaction."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import cre_ingest as ingest  # noqa: E402
import nai_partial.admission as nai_admission  # noqa: E402
from nai_partial.admission import admit, candidate, ingest_subset_context  # noqa: E402
from nai_partial.partial import build_partial_sql, identity_probe_sql, partial_readback_sql, stage_post  # noqa: E402
from tests.test_nai_post_partial import post  # noqa: E402


def run(*args, text=None, check=True):
    return subprocess.run(args, input=text, text=True, capture_output=True, check=check, timeout=90)


def main():
    nai_admission._utc_now = lambda: datetime(2026, 11, 5, 10, 2, tzinfo=timezone.utc)
    name = "nai-post-proof-" + uuid.uuid4().hex[:12]
    tmp = tempfile.TemporaryDirectory(prefix="nai-post-fixture-")

    def sql(query):
        result = run("docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q", "-tA",
                     "-v", "ON_ERROR_STOP=1", text=query, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout.strip()

    try:
        run("docker", "run", "-d", "--rm", "--pull=never", "--name", name, "--network=none", "--cpus=0.5",
            "--volume", f"{tmp.name}:{tmp.name}",
            "--memory=512m", "--pids-limit=128", "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
            "-e", "POSTGRES_PASSWORD=synthetic-only", "postgres:17")
        for _ in range(100):
            logs = run("docker", "logs", name, check=False)
            if (run("docker", "exec", name, "pg_isready", "-U", "postgres", check=False).returncode == 0
                    and (logs.stdout + logs.stderr).count("database system is ready to accept connections") >= 2):
                break
            time.sleep(.2)
        else:
            raise RuntimeError("disposable postgres not ready")
        directory = HERE.parent.parent / "sql"
        master = (directory / "000_run_all.sql").read_text()
        master = re.sub(r"^\\i (\S+)\s*$", lambda m: (directory / m[1]).read_text(), master, flags=re.MULTILINE)
        schema = master + "\n" + "\n".join([
            "\\set CRE_APPROVE_LISTING_LIFECYCLE 1", "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
            "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-4284",
            "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
            (directory / "016_cre_listing_lifecycle.sql").read_text()])
        # The full audit counts this external view; the isolated fixture has
        # no market data. This does not simulate live market validation.
        schema += "\nCREATE VIEW credeals.v_cre_market_summary AS SELECT 1 WHERE false;\n"
        sql(schema)
        if os.environ.get("NAI_MIXED_ONLY") == "1":
            # This synthetic pipeline uses actual current observation clocks;
            # the direct SQL proof below intentionally pins a historical one.
            nai_admission._utc_now = lambda: datetime.now(timezone.utc)
            from tests.nai_mixed_postgres_contract import run_mixed_contract
            run_mixed_contract(sql, name, tmp.name, inventory_only=os.environ.get("NAI_MIXED_INVENTORY") == "1")
            return
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,canonical_url,status,title,lat,scraped_at,raw_data)
SELECT id,'infabode:1','https://infabode.com/services/listings/1',NULL,'active','Existing title',45.123456789012345,
 '2026-11-05T09:00:00Z','{"sourceKey":"nai-global","id":"infabode:1","existing":true}'::jsonb
   || jsonb_build_object('older',repeat('x',11300000),'precision',1.123456789012345678901::numeric)
FROM credeals.cre_brokerages WHERE slug='nai-global';
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,canonical_url,status,title,scraped_at,raw_data)
SELECT id,'infabode:old','https://example.test/old',
 'https://www.naiglobal.com/listings/?propertyId=post-2','active','Conflict','2026-11-05T09:00:00Z','{}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
INSERT INTO credeals.cre_listing_contacts(listing_id,name)
SELECT id,'Preserve $$ exactly' FROM credeals.cre_listings WHERE external_id='infabode:1';
""")
        incomplete = post(3, "https://www.naiglobal.com/listings/?propertyId=post-3&label=$$")
        incomplete.pop("publicPost")
        incomplete.pop("detailObservedAt")
        incomplete["freshnessProvenance"]["detailScope"] = "inventory_only"
        incomplete.pop("transactionMode")
        incomplete["feedRow"].pop("contentType")
        incomplete.update(latitude=45.123456789012345, longitude=-117.98765432109876)
        incomplete["highlights"] = ["BuildingClassA"]
        incomplete["buildingClass"] = "A"
        incomplete["feedRow"]["tags"] = ["BuildingClassA"]
        root = Path(tmp.name) / "gen-1"
        (root / "sources").mkdir(parents=True)
        artifact = root / "sources" / "nai-global.json"
        data = {"runMeta": {"transactions": ["sale", "lease"], "mode": "full",
                            "startedAt": "2026-11-05T09:59:00Z", "finishedAt": "2026-11-05T10:01:00Z",
                            "freshness": {"generationId": "gen-1", "generationStartedAt": "2026-11-05T09:58:00Z"}},
                "sources": [{"sourceKey": "nai-global", "transaction": "sale", "truncated": False}],
                "brokers": [], "listings": [post(1), post(2), incomplete]}
        import hashlib
        raw = json.dumps(data).encode()
        artifact.write_bytes(raw)
        artifact.chmod(0o600)
        manifest = {"run_id": "gen-1", "started_at": "2026-11-05T09:58:00Z", "collector_git_sha": "a" * 40,
                    "collector_git_dirty": False, "scope": {}, "config": {"sources": ["nai-global"],
                    "additive": True, "mark_missing": False, "status_activation": False,
                    "transactions": ["sale", "lease"], "max_items": 0},
                    "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
                    "sources": {"nai-global": {"artifact": {"path": "sources/nai-global.json", "nai_post_partial": True,
                    "attempt_started_at": "2026-11-05T09:58:30Z", "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw), "freshness_generation_id": "gen-1", "freshness_generation_started_at": "2026-11-05T09:58:00Z",
                    "started_at": "2026-11-05T09:59:00Z", "finished_at": "2026-11-05T10:01:00Z"},
                    "attempts": [{"rc": 0, "error": None, "started_at": "2026-11-05T09:58:30Z",
                                  "finished_at": "2026-11-05T10:02:00Z"}]}}}
        binding, partition = candidate(artifact, manifest, code_sha="a" * 40, dirty=False)
        staged = partition["staged"]
        result = sql(identity_probe_sql(staged)).split("|", 3)
        assert result[:2] == ["3", "3"]
        assert len(result[3].encode()) < 32_768, "history leaked into the shared checkpoint"
        held, before = json.loads(result[2]), json.loads(result[3], parse_float=Decimal)
        assert held == ["infabode:2"], held
        manifest["sources"]["nai-global"]["nai_post_identity_probe"] = {
            **binding, "held": held, "preimage": result[3], "preimage_sha256": hashlib.sha256(result[3].encode()).hexdigest()}
        report = {"summary": {"mode": "live", "torow_errors": 0, "baseline_updated": False,
                  "baseline_update_sources": [], "hold_sources": ["nai-global"]},
                  "generated_for_artifact": str(artifact), "per_source": {"nai-global": {
                  "current_active": 3, "verdict": "hold", "mark_missing_safe": False,
                  "reason": "current_active 3 below floor 100"}}}
        import copy
        proof = admit(artifact, manifest, report, code_sha="a" * 40, dirty=False, phase="source")
        manifest["sources"]["nai-global"]["gate"] = {"current_inventory_proof": proof}
        aggregate = copy.deepcopy(report)
        assert admit(artifact, manifest, aggregate, code_sha="a" * 40, dirty=False, phase="aggregate") == proof
        envelope = {"manifest": manifest, "source_report": report, "aggregate_report": aggregate,
                    "binding": proof, "attempt_id": "d" * 32}
        context = ingest_subset_context(artifact, envelope, code_sha="a" * 40, dirty=False,
                                        target_sha256="b" * 64, attempt_id="d" * 32)
        job_id = context["job_id"]
        sql(build_partial_sql(context["staged"], context["held"], context["preimage"], job_id,
                              "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"))
        readback = partial_readback_sql(staged, held, before, job_id,
                                        "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z")
        assert sql(readback) == "1|3|0"
        for field in ("{older}", "{naiPublicPostHistory,entries,0,recordBase64}"):
            assert sql("BEGIN; UPDATE credeals.cre_listings SET raw_data=jsonb_set(raw_data,'"
                       + field + "', 'null') WHERE external_id='infabode:1'; "
                       + readback + "; ROLLBACK;") == "1|3|1"
        assert sql("BEGIN; UPDATE credeals.cre_listing_contacts SET name='Changed'; "
                   + readback + "; ROLLBACK;") == "1|3|1"
        # The previous partial deliberately leaves canonical_url NULL. Its
        # retained alias must still fence a different post on a later run.
        alias_peer = stage_post(post(4, incomplete["canonicalUrl"]), "gen-1")
        later = sql(identity_probe_sql([alias_peer])).split("|", 3)
        assert json.loads(later[2]) == ["infabode:4"]
        result = json.loads(sql("""
SELECT json_build_object(
 'existing_title',(SELECT title FROM credeals.cre_listings WHERE external_id='infabode:1'),
 'existing_history',(SELECT jsonb_array_length(raw_data#>'{naiPublicPostHistory,entries}')
    FROM credeals.cre_listings WHERE external_id='infabode:1'),
 'preserved_contacts',(SELECT count(*) FROM credeals.cre_listing_contacts c
    JOIN credeals.cre_listings l ON l.id=c.listing_id WHERE l.external_id='infabode:1'),
 'held_untouched',(SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:2'),
 'new_rows',(SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:3'
    AND status IS NULL AND transaction_type IS NULL AND canonical_url IS NULL AND scraped_at IS NULL
    AND highlights IS NULL AND building_class IS NULL AND title='Fixture post'
    AND raw_data->>'identityScope'='infabode_public_post'),
 'index_rows',(SELECT count(*) FROM credeals.cre_source_index si
    JOIN credeals.cre_brokerages b ON b.id=si.brokerage_id WHERE b.slug='nai-global'))::text;
"""))
        assert result == {"existing_title": "Existing title", "existing_history": 1,
                          "preserved_contacts": 1, "held_untouched": 0,
                          "new_rows": 1, "index_rows": 0}, result
        assert sql("BEGIN; UPDATE credeals.cre_listings SET status='active' WHERE external_id='infabode:3'; "
                   + readback + "; ROLLBACK;") == "1|3|1"
        # A later pass must append exactly once and keep every earlier entry.
        repeat = post(1)
        repeat.update(inventoryObservedAt="2026-11-05T10:00:10Z", detailObservedAt="2026-11-05T10:00:11Z")
        more = [stage_post(repeat, "gen-1")]
        again = sql(identity_probe_sql(more)).split("|", 3)
        assert json.loads(again[2]) == [] and len(again[3]) < 32_768
        args = (more, [], json.loads(again[3], parse_float=Decimal), str(uuid.uuid4()),
                "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z")
        sql(build_partial_sql(*args))
        check = partial_readback_sql(*args)
        assert sql(check) == "1|1|0"
        assert sql("BEGIN; UPDATE credeals.cre_listings SET raw_data=raw_data #- "
                   "'{naiPublicPostHistory,entries,0}' WHERE external_id='infabode:1'; "
                   + check + "; ROLLBACK;") == "1|1|1"
        # An exact owned identity may fill a NULL title and a NULL coordinate
        # pair, but never overwrite a populated field or incomplete pair.
        sql("""
-- This parent predates the synthetic 10:00 observation; the schema default
-- is now(), which would correctly make an otherwise eligible row stale.
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,scraped_at,raw_data)
SELECT id,'infabode:5','https://infabode.com/services/listings/5','active',NULL,
 '2026-11-05T09:00:00Z',
 '{"sourceKey":"nai-global","id":"infabode:5"}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        gap = post(5)
        gap.update(latitude=45.123456789012345, longitude=-117.98765432109876)
        gap["publicPost"]["locations"] = [{"geometry": {"coordinates": [gap["longitude"], gap["latitude"]]}}]
        gap_staged = [stage_post(gap, "gen-1")]
        gap_probe = sql(identity_probe_sql(gap_staged)).split("|", 3)
        gap_held, gap_before = json.loads(gap_probe[2]), json.loads(gap_probe[3], parse_float=Decimal)
        assert gap_held == []
        gap_job = str(uuid.uuid4())
        sql(build_partial_sql(gap_staged, gap_held, gap_before, gap_job,
                              "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"))
        gap_readback = partial_readback_sql(gap_staged, gap_held, gap_before, gap_job,
                                            "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z")
        assert sql(gap_readback) == "1|1|0"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:5' AND title='Fixture post' AND lat=45.123456789012345 AND lng=-117.98765432109876") == "1"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:1' AND title='Existing title' AND lat=45.123456789012345 AND lng IS NULL") == "1"
        assert sql("BEGIN; UPDATE credeals.cre_listings SET lat=0 WHERE external_id='infabode:5'; " + gap_readback + "; ROLLBACK;") == "1|1|1"
        sql("""
INSERT INTO credeals.cre_listings
 (brokerage_id,external_id,source_url,status,scraped_at,raw_data,county,cbsa_code,cbsa_name,geo_source)
SELECT id,'infabode:20','https://infabode.com/services/listings/20','active','2026-11-05T09:00:00Z',
 '{"sourceKey":"nai-global","id":"infabode:20"}'::jsonb,
 'Miami-Dade County, FL','33100','Miami-Fort Lauderdale-West Palm Beach, FL','source'
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        geo_rows = []
        for number, region, path in (
                (20, "CA", "Los Angeles, CA, United States"),
                (21, "CA", "Los Angeles, CA, United States"),
                (22, "CA", "Los Angeles, CA"),
                (23, "FL", "Miami, FL, United States"),
                (24, "ON", "Toronto, ON, Canada"),
                (25, "CA", "Los Angeles, CA, United States"),
                (26, "ON", "Los Angeles, ON, United States"),
                (27, None, "Los Angeles, United States")):
            source = post(number)
            source.update(state=region, country="US", postalCode="90012")
            location = {"path": path}
            if number != 25:
                source.update(latitude=34.066, longitude=-118.2386)
                location["geometry"] = {"coordinates": [source["longitude"], source["latitude"]]}
            source["publicPost"]["locations"] = [location]
            geo_rows.append(stage_post(source, "gen-1"))
        geo_probe = sql(identity_probe_sql(geo_rows)).split("|", 3)
        geo_held, geo_before = json.loads(geo_probe[2]), json.loads(geo_probe[3], parse_float=Decimal)
        assert geo_held == []
        geo_job = str(uuid.uuid4())
        start, finish = "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"
        sql(build_partial_sql(geo_rows, geo_held, geo_before, geo_job, start, finish))
        geo_readback = partial_readback_sql(geo_rows, geo_held, geo_before, geo_job, start, finish)
        assert sql(geo_readback) == "1|8|0"
        assert sql("""
BEGIN;
UPDATE credeals.cre_listings SET cbsa_code=NULL WHERE external_id='infabode:21';
UPDATE credeals.cre_listings SET county='Los Angeles County, CA' WHERE external_id='infabode:22';
""" + geo_readback + "; ROLLBACK;") == "1|8|2"
        assert json.loads(sql("""
SELECT json_object_agg(external_id,json_build_array(county,cbsa_code,cbsa_name,geo_source))
FROM credeals.cre_listings WHERE external_id IN
 ('infabode:20','infabode:21','infabode:22','infabode:23','infabode:24','infabode:25','infabode:26','infabode:27');
""")) == {
            "infabode:20": ["Miami-Dade County, FL", "33100", "Miami-Fort Lauderdale-West Palm Beach, FL", "source"],
            "infabode:21": ["Los Angeles County, CA", "31080", "Los Angeles-Long Beach-Anaheim, CA", "crosswalk_latlng"],
            "infabode:22": [None, None, None, None],
            "infabode:23": [None, None, None, None],
            "infabode:24": [None, None, None, None],
            "infabode:25": [None, None, None, None],
            "infabode:26": [None, None, None, None],
            "infabode:27": ["Los Angeles County, CA", "31080", "Los Angeles-Long Beach-Anaheim, CA", "crosswalk_latlng"],
        }
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,canonical_url,status,scraped_at,raw_data)
SELECT id,'infabode:88','https://infabode.com/services/listings/88',
 'https://www.naiglobal.com/listings/?propertyId=post-89','active','2026-11-05T09:00:00Z',
 '{"sourceKey":"nai-global","id":"infabode:88"}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        conflict_probe = sql(identity_probe_sql([stage_post(post(88), "gen-1")])).split("|", 3)
        assert json.loads(conflict_probe[2]) == ["infabode:88"]
        retained = json.loads(sql("SELECT raw_data->'naiPublicPostHistory' FROM credeals.cre_listings "
                                  "WHERE external_id='infabode:1'"))
        full = post(1)
        jobs = [{"slug": "nai-global", "discovered": 1, "saved": 1, "errors": 0, "notes": "synthetic"}]
        def full_sql(value):
            return ingest.build_sql([ingest.to_row(value, {}, "2026-11-05T10:05:00Z")],
                                    jobs, "2026-11-05T10:05:00Z", set())
        sql(full_sql(full))
        assert json.loads(sql("SELECT raw_data->'naiPublicPostHistory' FROM credeals.cre_listings "
                              "WHERE external_id='infabode:1'")) == retained
        # A reserved incoming member cannot silently replace the retained history.
        assert run("docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q", "-tA",
                   "-v", "ON_ERROR_STOP=1", text=full_sql({**full, "naiPublicPostHistory": {}}),
                   check=False).returncode != 0
        # A second cooperating writer must serialize and invalidate the exact
        # parent preimage before this partial transaction writes a job or row.
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,scraped_at,raw_data)
SELECT id,'infabode:6','https://infabode.com/services/listings/6','active','Before','2026-11-05T09:00:00Z',
       '{"sourceKey":"nai-global","id":"infabode:6"}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        race_rows = [stage_post(post(6), "gen-1"), stage_post(post(7), "gen-1")]
        race_probe = sql(identity_probe_sql(race_rows)).split("|", 3)
        race_held = json.loads(race_probe[2])
        assert race_held == []
        race_before = json.loads(race_probe[3], parse_float=Decimal)
        race_job = str(uuid.uuid4())
        writer = subprocess.Popen(["docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q",
                                   "-v", "ON_ERROR_STOP=1"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        writer.stdin.write("BEGIN;\n" + ingest.lifecycle_transaction_lock_sql() + "\n"
                           "UPDATE credeals.cre_listings SET title='Concurrent' WHERE external_id='infabode:6';\n"
                           "SELECT pg_sleep(2);\nCOMMIT;\n")
        writer.stdin.close()
        for _ in range(100):
            if sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND granted;") != "0":
                break
            time.sleep(.02)
        else:
            raise RuntimeError("cooperating writer did not acquire lifecycle lock")
        raced = run("docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q", "-tA",
                    "-v", "ON_ERROR_STOP=1", text=build_partial_sql(
                        race_rows, race_held, race_before, race_job, "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"),
                    check=False)
        assert writer.wait(timeout=10) == 0
        assert raced.returncode != 0 and "NAI post identity partition changed" in raced.stderr
        assert sql(f"SELECT count(*) FROM credeals.cre_scrape_jobs WHERE id='{race_job}'::uuid;") == "0"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:7';") == "0"
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,scraped_at,raw_data)
SELECT id,'infabode:8','https://infabode.com/services/listings/8','withdrawn','Terminal original','2026-11-05T09:00:00Z',
       '{"sourceKey":"nai-global","id":"infabode:8"}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        terminal_rows = [stage_post(post(8), "gen-1"), stage_post(post(9), "gen-1")]
        terminal_probe = sql(identity_probe_sql(terminal_rows)).split("|", 3)
        terminal_held = json.loads(terminal_probe[2])
        terminal_before = json.loads(terminal_probe[3], parse_float=Decimal)
        assert terminal_held == ["infabode:8"]
        terminal_job = str(uuid.uuid4())
        sql(build_partial_sql(terminal_rows, terminal_held, terminal_before, terminal_job,
                              "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"))
        terminal_check = partial_readback_sql(terminal_rows, terminal_held, terminal_before, terminal_job,
                                              "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z")
        assert sql(terminal_check) == "1|2|0"
        assert sql("BEGIN; UPDATE credeals.cre_listings SET raw_data='{}' WHERE external_id='infabode:8'; "
                   + terminal_check + "; ROLLBACK;") == "1|2|1"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:8' "
                   "AND status='withdrawn' AND title='Terminal original';") == "1"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:9' AND status IS NULL;") == "1"
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,scraped_at,raw_data)
SELECT id,'infabode:10','https://infabode.com/services/listings/10','active','Wrapped original','2026-11-05T09:00:00Z',
       '{"primary":{"sourceKey":"nai-global","id":"infabode:10"},
         "secondary_pass":{"sourceKey":"nai-global","id":"infabode:10"}}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        wrapped = [stage_post(post(10), "gen-1")]
        wrapped_probe = sql(identity_probe_sql(wrapped)).split("|", 3)
        wrapped_held = json.loads(wrapped_probe[2])
        wrapped_before = json.loads(wrapped_probe[3], parse_float=Decimal)
        assert wrapped_held == []
        wrapped_job = str(uuid.uuid4())
        sql(build_partial_sql(wrapped, wrapped_held, wrapped_before, wrapped_job,
                              "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z"))
        assert sql(partial_readback_sql(wrapped, wrapped_held, wrapped_before, wrapped_job,
                                        "2026-11-05T09:59:00Z", "2026-11-05T10:01:00Z")) == "1|1|0"
        assert sql("SELECT count(*) FROM credeals.cre_listings WHERE external_id='infabode:10' "
                   "AND title='Wrapped original' AND raw_data#>>'{primary,sourceKey}'='nai-global' "
                   "AND raw_data#>>'{secondary_pass,sourceKey}'='nai-global';") == "1"
        sql("""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,scraped_at,raw_data)
SELECT id,'infabode:11','https://infabode.com/services/listings/11','active','2026-11-05T09:00:00Z',
       '{"primary":{"sourceKey":"nai-global","id":"infabode:11"},
         "secondary_pass":{"sourceKey":"foreign","id":"infabode:11"}}'::jsonb
FROM credeals.cre_brokerages WHERE slug='nai-global';
""")
        foreign = sql(identity_probe_sql([stage_post(post(11), "gen-1"), stage_post(post(12), "gen-1")])).split("|", 3)
        assert json.loads(foreign[2]) == ["infabode:11"]
        # Aliases on retired index rows still count. Other brokerages do not.
        sql("""
INSERT INTO credeals.cre_source_index (brokerage_id,external_id,url,soft_deleted)
SELECT id,'other','https://INFABODE.com:443/services/listings/71/',true
FROM credeals.cre_brokerages WHERE slug='nai-global';
INSERT INTO credeals.cre_source_index (brokerage_id,external_id,url)
SELECT id,'infabode:72','https://infabode.com/services/listings/72'
FROM credeals.cre_brokerages WHERE slug='savills';
""")
        cohort = [stage_post(post(i), "gen-1") for i in (71, 72, 73)]
        cohort.append(stage_post(post(74, post(73)["canonicalUrl"]), "gen-1"))
        probe = sql(identity_probe_sql(cohort)).split("|", 3)
        assert json.loads(probe[2]) == ["infabode:71", "infabode:73", "infabode:74"]
        assert all(item["source_index"] is None for item in json.loads(probe[3]))
        print("NAI post partial real-schema proof passed")
    finally:
        run("docker", "rm", "-f", name, check=False)
        tmp.cleanup()


if __name__ == "__main__":
    main()
