"""Disposable, local-only PostgreSQL proof of a WIP SQL fragment.

Requires --execute-disposable-fixture; never accepts an external database URL.
Run from a standalone no-hardlinks clone. This tests the ingest SQL builder, not
the full collector CLI.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_buildout_current_inventory import CODE, SOURCE, TARGET, setup

import cre_ingest as ingest
from cre_ingest import artifact_run_identity_from_digests
from source_fields.buildout import (
    prepare_inventory_observation_scope,
    qualify_prior_inventory_binding,
)
from source_fields.buildout_observation_sql import sql_fragment
from source_fields.buildout_partial import identity_preseal_sql, identity_probe_sql, prepare_partition, validate_probe, verify_probe
from source_fields.buildout_preseal import classify as classify_preseal


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute-disposable-fixture", action="store_true")
    from source_fields.buildout import observation_sources
    parser.add_argument("--source", choices=sorted(observation_sources()), default=SOURCE)
    args = parser.parse_args()
    if not args.execute_disposable_fixture:
        parser.error("explicit fixture opt-in required")
    migrations = ROOT.parent / "sql"
    name = "cre-absence-5337-" + uuid.uuid4().hex
    created = False
    try:
        subprocess.run(["docker", "create", "--pull=never", "--name", name,
                        "--network", "none", "--memory", "512m", "--cpus", "0.25",
                        "--pids-limit", "80", "--tmpfs", "/var/lib/postgresql/data",
                        "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "sha256:2d2b8998d31037bf721cfdf764d76ba74171b4fab3431b7f72c27c56ddbdf9e3"],
                       check=True, stdout=subprocess.DEVNULL, timeout=30)
        created = True
        subprocess.run(["docker", "start", name], check=True, stdout=subprocess.DEVNULL, timeout=30)
        for _ in range(60):
            ready = subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
            if ready.returncode == 0:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("fixture database failed to start")
        base = ["docker", "exec", "-i", name, "psql", "-h", "127.0.0.1", "-X", "-qAt", "-U", "postgres", "-v", "ON_ERROR_STOP=1"]
        def run(sql, *, check=True):
            result = subprocess.run(base, input=sql, cwd=migrations, text=True, capture_output=True, timeout=60, check=False)
            if check and result.returncode:
                raise RuntimeError(result.stderr[-4000:])
            return result
        try:
            schema = re.sub(r"^\\i (\S+)\s*$", lambda match: (migrations / match[1]).read_text(), (migrations / "000_run_all.sql").read_text(), flags=re.MULTILINE)
            run(schema)
            run("\\set CRE_APPROVE_LISTING_LIFECYCLE 1\n\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman\n"
                "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-5337\n"
                "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'\n"
                + (migrations / "016_cre_listing_lifecycle.sql").read_text())
            run("\\set CRE_APPROVE_AVAILABLE_SPACE_COUNT 1\n\\set CRE_AVAILABLE_SPACE_COUNT_OPERATOR cayman\n\\set CRE_AVAILABLE_SPACE_COUNT_APPROVAL_REF AGENTIC-5337\n\\set CRE_AVAILABLE_SPACE_COUNT_CONFIRM 'APPLY 017_cre_available_space_count'\n" + (migrations / "017_cre_available_space_count.sql").read_text())
            run("\\set CRE_APPROVE_BUILDING_SOURCE_FACTS 1\n\\set CRE_BUILDING_SOURCE_FACTS_OPERATOR cayman\n\\set CRE_BUILDING_SOURCE_FACTS_APPROVAL_REF AGENTIC-5337\n\\set CRE_BUILDING_SOURCE_FACTS_CONFIRM 'APPLY 018_cre_building_source_facts'\n" + (migrations / "018_cre_building_source_facts.sql").read_text())
            source = args.source
            bid = run(f"SELECT id FROM credeals.cre_brokerages WHERE slug='{source}';").stdout.strip()
            # Competing noncooperating DML must wait on the same relation lock
            # used by the guarded writer, including a new phantom claimant.
            with ThreadPoolExecutor(max_workers=1) as pool:
                holder = pool.submit(run, "BEGIN; LOCK TABLE credeals.cre_brokerages, credeals.cre_listings "
                                     "IN SHARE ROW EXCLUSIVE MODE; SELECT pg_sleep(3); ROLLBACK;")
                for _ in range(40):
                    locks = run("SELECT count(*) FROM pg_locks WHERE relation='credeals.cre_listings'::regclass "
                                "AND mode='ShareRowExclusiveLock' AND granted;").stdout.strip()
                    if locks == "1":
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("fixture relation lock did not appear")
                blocked = run("BEGIN; SET LOCAL lock_timeout='400ms'; "
                              f"INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url) "
                              f"VALUES ('{bid}','concurrent-phantom','https://example.test/phantom'); COMMIT;", check=False)
                assert blocked.returncode != 0 and "lock timeout" in blocked.stderr
                holder.result()
            assert run("SELECT count(*) FROM credeals.cre_listings WHERE external_id='concurrent-phantom';").stdout.strip() == "0"
            proof_tmp = tempfile.TemporaryDirectory(prefix="cre-buildout-proof-")
            _, artifact_path, artifact, manifest, _ = setup(Path(proof_tmp.name), source=source)
            scope = prepare_inventory_observation_scope(artifact_path.read_bytes(), manifest, source,
                                                        current_code_sha=CODE, current_git_dirty=False,
                                                        current_target_sha256=TARGET)
            jobkey = artifact_run_identity_from_digests([scope["artifact_sha256"]])[0]
            job = str(uuid.uuid5(ingest._RUN_UUID_NAMESPACE, f"{jobkey}:{source}"))
            observed = datetime.fromisoformat(scope["observed_at"])
            def at(days):
                return (observed + timedelta(days=days)).isoformat()
            old_time = at(-2)
            def create(label, native):
                listing_id = str(uuid.uuid4())
                url = "https://example.test/" + label
                data = {"sourceKey": source, "id": native, "url": url}
                raw = json.dumps(data).replace("'", "''")
                run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,status,raw_data) VALUES ('{listing_id}','{bid}','{label}','{url}','active','{raw}'::jsonb);"
                    f"INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url,observation_present,presence_generation,last_enumerated_at) VALUES ('{bid}','{label}','{source}','{url}',true,0,'{old_time}');")
                listing = {"id": listing_id, "brokerage_id": bid, "external_id": label, "source_url": url, "raw_data": data}
                index = {"brokerage_id": bid, "external_id": label, "source_key": source, "url": url, "observation_present": True, "presence_generation": 0, "last_enumerated_at": old_time}
                return qualify_prior_inventory_binding(source, listing, index)
            absent = create("99", "99")
            run(f"INSERT INTO credeals.cre_listing_images(listing_id,url) VALUES ('{absent['listing_id']}','https://example.test/prior-image');")
            create("closed-visible", "40")
            stale = create("changed-preimage", "88")
            create("duplicate-a", "77")
            create("duplicate-b", "77")
            malformed = create("missing-member-source", "85")
            malformed_raw = json.dumps({"primary": {"sourceKey": source, "id": "85", "url": malformed["source_url"]},
                                        "secondary_pass": {"id": "86", "url": malformed["source_url"]}}).replace("'", "''")
            run(f"UPDATE credeals.cre_listings SET raw_data='{malformed_raw}'::jsonb WHERE id='{malformed['listing_id']}';")
            stale_invalid = create("invalid-latest", "84")
            run(f"UPDATE credeals.cre_listings SET raw_data=raw_data || '{{\"latestInventoryObservation\":null}}'::jsonb WHERE id='{stale_invalid['listing_id']}';")
            # A historical claim on a different parent cannot establish a
            # current identity, but it prevents a false disappearance.
            create("candidate-ambiguous", "91")
            old_ambiguous = create("old-ambiguous", "91")
            run(f"UPDATE credeals.cre_listings SET raw_data=raw_data || '{{\"latestInventoryObservation\":null}}'::jsonb WHERE id='{old_ambiguous['listing_id']}';")
            run(f"UPDATE credeals.cre_listings SET title='user update',raw_data=raw_data || '{{\"url\":\"https://example.test/changed\"}}'::jsonb WHERE id='{stale['listing_id']}';")
            staged = {}
            for listing in artifact["listings"]:
                current = ingest.to_row(listing, {}, scope["observed_at"])
                key = current["external_id"]
                staged[key] = ingest.merge_rows(staged[key], current) if key in staged else current
            rows = list(staged.values())
            # A reused external key with a different native ID must not become
            # a false reappearance or overwrite the prior listing.
            conflict = next(row for row in rows if row["external_id"] == "other")
            conflict_id = str(uuid.uuid4())
            prior_raw = json.dumps({"sourceKey": source, "id": "98", "url": conflict["source_url"]}).replace("'", "''")
            run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,status,raw_data) VALUES ('{conflict_id}','{bid}','other','{conflict['source_url']}','active','{prior_raw}'::jsonb);"
                f"INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url,observation_present,presence_generation,last_enumerated_at) VALUES ('{bid}','other','{source}','{conflict['source_url']}',false,1,'{old_time}');")
            # One provider-native ID under a different historical external key
            # reproduces the Greysteel URL-key transition without rekeying it.
            legacy = create("legacy-dual", "10")
            for table, column, value in (("cre_listing_contacts", "name", "Fixture Á"),
                                         ("cre_listing_documents", "url", "https://example.test/doc"),
                                         ("cre_listing_images", "url", "https://example.test/image"),
                                         ("cre_listing_media", "url", "https://example.test/video"),
                                         ("cre_listing_links", "url", "https://example.test/link")):
                run(f"INSERT INTO credeals.{table}(listing_id,{column}) VALUES ('{legacy['listing_id']}','{value}');")
            partition = prepare_partition(artifact_path.read_bytes(), manifest, source,
                                          code_sha=CODE, dirty=False, target_sha=TARGET, attempt_id="a" * 32)
            tables = ("cre_listings", "cre_source_index", "cre_listing_contacts", "cre_listing_documents",
                      "cre_listing_images", "cre_listing_media", "cre_listing_links", "cre_listing_events", "cre_scrape_jobs")
            snapshot_sql = "SELECT md5(concat_ws('|', " + ", ".join(
                f"(SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text)::text, '[]') FROM credeals.{table} t)"
                for table in tables) + "));"
            before_probe = run(snapshot_sql).stdout
            preseal_sql = identity_preseal_sql(partition).strip().removesuffix(";")
            preseal = json.loads(run("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                                     "SET LOCAL standard_conforming_strings=on; "
                                     f"SELECT row_to_json(q)::text FROM ({preseal_sql}) q; ROLLBACK;").stdout)
            assert set(classify_preseal([preseal], partition)) == {"dual", "other"}
            probe_sql = identity_probe_sql(partition).strip().removesuffix(";")
            probe_row = json.loads(run("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                                       "SET LOCAL standard_conforming_strings=on; "
                                       f"SELECT row_to_json(q)::text FROM ({probe_sql}) q; ROLLBACK;").stdout)
            probe = validate_probe(partition, probe_row)
            assert verify_probe(partition, probe) == probe
            assert probe["brokerage_id"] == bid and set(probe["held"]) == {"dual", "other"}, probe
            assert {"held_external_id": "dual", "related_external_id": "legacy-dual"} in probe["conflicts"]
            captured = next(row for row in json.loads(probe["preimage"]) if row["external_id"] == "legacy-dual")
            assert captured["listing"] == json.loads(run(f"SELECT to_jsonb(l)::text FROM credeals.cre_listings l WHERE id='{legacy['listing_id']}';").stdout)
            assert captured["source_index"] == json.loads(run(f"SELECT to_jsonb(s)::text FROM credeals.cre_source_index s WHERE brokerage_id='{bid}' AND external_id='legacy-dual';").stdout)
            for key in ("contacts", "documents", "images", "media", "links"):
                expected_children = json.loads(run(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.id),'[]')::text FROM credeals.cre_listing_{key} t WHERE listing_id='{legacy['listing_id']}';").stdout)
                assert captured["children"][key] == expected_children and len(expected_children) == 1
            assert run(snapshot_sql).stdout == before_probe
            jobs = [{"slug": source, "discovered": len(artifact["listings"]), "saved": len(rows), "errors": 0, "notes": "synthetic", "finished_at": scope["observed_at"]}]
            tx = ingest.build_sql(rows, jobs, scope["observed_at"], set(), artifact_run_key=jobkey,
                                  finished_at=scope["observed_at"],
                                  buildout_observation_context={"scope": scope, "prior": None})
            with ThreadPoolExecutor(max_workers=2) as pool:
                attempts = [pool.submit(run, tx) for _ in range(2)]
                for attempt in attempts:
                    attempt.result()
            state = run("SELECT external_id || ':' || observation_present::text || ':' || presence_generation::text FROM credeals.cre_source_index ORDER BY external_id;").stdout.splitlines()
            assert state == ["99:true:0", "candidate-ambiguous:true:0", "changed-preimage:true:0", "closed-visible:true:0", "duplicate-a:true:0", "duplicate-b:true:0", "invalid-latest:true:0", "legacy-dual:true:0", "missing-member-source:true:0", "old-ambiguous:true:0", "other:false:1"], state
            events = run("SELECT event_type || ':' || source_value FROM credeals.cre_listing_events;").stdout.splitlines()
            assert events == [], events
            assert run(f"SELECT raw_data->>'id' FROM credeals.cre_listings WHERE id='{conflict_id}';").stdout.strip() == "98"
            receipt = run(f"SELECT split_part(notes, E'\\nCRE_BUILDOUT_OBSERVATION_V1:', 2) FROM credeals.cre_scrape_jobs WHERE id='{job}';").stdout.strip()
            receipt = json.loads(receipt)
            assert set(receipt["held_external_ids"]) == set(probe["held"])
            assert receipt == {"source": source, "generation": scope["generation_id"],
                               "artifact_sha256": scope["artifact_sha256"],
                               "disappeared": 0, "identity_held": 2,
                               "held_external_ids": ["dual", "other"],
                               "applied": []}, receipt
            from source_fields.buildout_observation_sql import readback
            def fixture_query(_psql, _url, sql, **_kwargs):
                result = run(sql)
                result.stdout = "result\n" + result.stdout
                return result
            with patch("cre_ingest.load_db_url", return_value=("fixture", "fixture")), \
                 patch("cre_ingest.database_target_fingerprint_from_url", return_value={"value": TARGET}), \
                 patch("cre_ingest.find_psql", return_value="fixture"), \
                 patch("cre_validate._run_psql_script", side_effect=fixture_query):
                assert readback(scope, None) == receipt
                run(f"UPDATE credeals.cre_scrape_jobs SET notes='missing receipt' WHERE id='{job}';")
                try:
                    readback(scope, None)
                    raise AssertionError("missing receipt was accepted")
                except ValueError:
                    pass
                receipt_json = json.dumps(receipt).replace("'", "''")
                run(f"UPDATE credeals.cre_scrape_jobs SET notes=E'\\nCRE_BUILDOUT_OBSERVATION_V1:' || '{receipt_json}' WHERE id='{job}';")
            state_rows = run("SELECT external_id || ':' || status || ':' || (deleted_at IS NULL)::text FROM credeals.cre_listings ORDER BY external_id;").stdout.splitlines()
            assert {"99:active:true", "changed-preimage:active:true", "closed-visible:active:true"} <= set(state_rows), state_rows
            assert run(f"SELECT count(*) FROM credeals.cre_listing_images WHERE listing_id='{absent['listing_id']}' AND url='https://example.test/prior-image';").stdout.strip() == "1"
            run(tx)
            assert run("SELECT count(*) FROM credeals.cre_listing_events;").stdout.strip() == "0"
            # Simulate resolving the two conflicting fixture parents. Replaying
            # the old artifact must not create events outside its first receipt.
            run(f"DELETE FROM credeals.cre_source_index WHERE brokerage_id='{bid}' AND external_id IN ('legacy-dual','other');"
                f"DELETE FROM credeals.cre_listings WHERE brokerage_id='{bid}' AND external_id IN ('legacy-dual','other');")
            clear = json.loads(run("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; "
                                   "SET LOCAL standard_conforming_strings=on; "
                                   f"SELECT row_to_json(q)::text FROM ({preseal_sql}) q; ROLLBACK;").stdout)
            assert classify_preseal([clear], partition) == []
            # A new conflicting parent after a clear snapshot must abort the
            # whole writer transaction; no job, listing, index or child change
            # is permitted just because the earlier read-only probe was clear.
            create("legacy-dual", "10")
            before_race = run(snapshot_sql).stdout
            guarded = ingest.build_sql(rows, jobs, scope["observed_at"], set(), artifact_run_key=jobkey,
                                       finished_at=scope["observed_at"],
                                       buildout_observation_context={"scope": scope, "prior": None},
                                       reject_buildout_identity_holds=True)
            failed = run(guarded, check=False)
            assert failed.returncode != 0 and "Buildout identity ambiguity requires source hold" in failed.stderr
            assert run(snapshot_sql).stdout == before_race
            run(f"DELETE FROM credeals.cre_source_index WHERE brokerage_id='{bid}' AND external_id='legacy-dual';"
                f"DELETE FROM credeals.cre_listings WHERE brokerage_id='{bid}' AND external_id='legacy-dual';")
            run(tx)
            assert run("SELECT count(*) FROM credeals.cre_listing_events;").stdout.strip() == "0"
            assert run("SELECT observation_present::text FROM credeals.cre_source_index WHERE external_id='99';").stdout.strip() == "true"
            # A new, unambiguous source generation can establish absence.
            clean_scope = {**scope, "generation_id": "clean-complete", "observed_at": at(1),
                           "artifact_sha256": "e" * 64}
            clean_key = artifact_run_identity_from_digests([clean_scope["artifact_sha256"]])[0]
            clean_rows = [dict(row, scraped_at=clean_scope["observed_at"]) for row in rows]
            clean_jobs = [{**jobs[0], "finished_at": clean_scope["observed_at"]}]
            run(ingest.build_sql(clean_rows, clean_jobs, clean_scope["observed_at"], set(),
                                 artifact_run_key=clean_key, finished_at=clean_scope["observed_at"],
                                 buildout_observation_context={"scope": clean_scope, "prior": None}))
            assert run("SELECT observation_present::text FROM credeals.cre_source_index WHERE external_id='99';").stdout.strip() == "false"
            assert run("SELECT count(*) FROM credeals.cre_listing_events WHERE event_type='disappeared';").stdout.strip() == "1"
            # Legacy v1 receipts could contain both holds and an absence. Keep
            # their existing events and make them readable without replay writes.
            clean_job = str(uuid.uuid5(ingest._RUN_UUID_NAMESPACE, f"{clean_key}:{source}"))
            clean_receipt = json.loads(run(f"SELECT split_part(notes, E'\\nCRE_BUILDOUT_OBSERVATION_V1:', 2) FROM credeals.cre_scrape_jobs WHERE id='{clean_job}';").stdout.strip())
            clean_receipt.update(identity_held=1, held_external_ids=["legacy-held"])
            legacy_json = json.dumps(clean_receipt).replace("'", "''")
            run(f"UPDATE credeals.cre_scrape_jobs SET notes=E'\\nCRE_BUILDOUT_OBSERVATION_V1:' || '{legacy_json}' WHERE id='{clean_job}';")
            with patch("cre_ingest.load_db_url", return_value=("fixture", "fixture")), \
                 patch("cre_ingest.database_target_fingerprint_from_url", return_value={"value": TARGET}), \
                 patch("cre_ingest.find_psql", return_value="fixture"), \
                 patch("cre_validate._run_psql_script", side_effect=fixture_query):
                assert readback(clean_scope, None) == clean_receipt
            run(ingest.build_sql(clean_rows, clean_jobs, clean_scope["observed_at"], set(),
                                 artifact_run_key=clean_key, finished_at=clean_scope["observed_at"],
                                 buildout_observation_context={"scope": clean_scope, "prior": None}))
            assert run("SELECT count(*) FROM credeals.cre_listing_events WHERE event_type='disappeared';").stdout.strip() == "1"
            wrong_job = sql_fragment(scope, [absent], str(uuid.uuid4()), jobkey)
            assert run("BEGIN; SET LOCAL standard_conforming_strings=on;\n" + wrong_job + "\nCOMMIT;", check=False).returncode != 0
            newer_job = str(uuid.uuid4())
            run(f"INSERT INTO credeals.cre_scrape_jobs(id,brokerage_id,status,artifact_run_key,completed_at) VALUES ('{newer_job}','{bid}','completed','newer-synthetic-job','{at(2)}');")
            assert run(tx, check=False).returncode != 0
            older = dict(scope, generation_id="older", observed_at=at(-3))
            assert run("BEGIN; SET LOCAL standard_conforming_strings=on;\n" + sql_fragment(older, [absent], job, jobkey) + "\nCOMMIT;", check=False).returncode != 0
            assert run("SELECT count(*) FROM credeals.cre_listing_events;").stdout.strip() == "1"
            later = at(3)
            row = ingest.to_row({"sourceKey": source, "id": "99", "url": "https://example.test/99"}, {}, later)
            script = ingest.build_sql([row], [{"slug": source, "discovered": 1, "saved": 1, "errors": 0, "notes": "synthetic"}], later, set())
            run(script)
            assert run("SELECT observation_present::text || ':' || presence_generation::text FROM credeals.cre_source_index WHERE external_id='99';").stdout.strip() == "true:2"
            assert run("SELECT count(*) FROM credeals.cre_listing_events WHERE event_type='reappeared';").stdout.strip() == "1"
            # New canonical keys must not bypass the cross-parent native-ID
            # guard, whether the other claimant is old or also newly staged.
            existing = create("legacy-native", "66")
            incoming = []
            for native, key in [("66", "new-conflict"), ("67", "new-a"),
                                ("67", "new-b"), ("84", "new-historical-conflict"),
                                ("68", "healthy-peer")]:
                incoming.append(ingest.to_row({"sourceKey": source, "id": native,
                    "url": f"https://example.test/listings/?propertyId={key}"}, {}, later))
            collision_sql = ingest.build_sql(incoming, [{"slug": source, "discovered": 5,
                "saved": 5, "errors": 0, "notes": "synthetic"}], later, set())
            run(collision_sql)
            assert run("SELECT external_id FROM credeals.cre_listings WHERE external_id IN "
                       "('new-conflict','new-a','new-b','new-historical-conflict','healthy-peer') ORDER BY external_id;").stdout.strip() == "healthy-peer"
            assert run(f"SELECT raw_data->>'id' FROM credeals.cre_listings WHERE id='{existing['listing_id']}';").stdout.strip() == "66"
            # Equal native IDs belonging to different singleton brokerages do
            # not conflict, including in a multi-source ingest transaction.
            peer_source = "fortis-net-lease" if source != "fortis-net-lease" else "faris-lee"
            mixed = [ingest.to_row({"sourceKey": sk, "id": "77777",
                       "url": f"https://example.test/listings/?propertyId=source-{sk}"}, {}, later)
                     for sk in (source, peer_source)]
            mixed_jobs = [{"slug": sk, "discovered": 1, "saved": 1, "errors": 0,
                           "notes": "synthetic"} for sk in (source, peer_source)]
            run(ingest.build_sql(mixed, mixed_jobs, later, set()))
            keys = ",".join("'" + row["external_id"] + "'" for row in mixed)
            assert run(f"SELECT count(*) FROM credeals.cre_listings WHERE external_id IN ({keys});").stdout.strip() == "2"
            assert run("SELECT count(*) FROM credeals.cre_listing_events WHERE event_type='disappeared';").stdout.strip() == "1"
            # Real ingest of a merged sale/lease property must allow later
            # updates and reappearance while still holding unrelated IDs.
            def dual_row(ids, title, observed):
                result = None
                for index, native in enumerate(ids):
                    mode = "sale" if index == 0 else "lease"
                    listing = {"sourceKey": source, "id": native, "name": title,
                               "transactionMode": mode, "transactionType": mode.title(),
                               "preserveChildCollections": True,
                               "url": f"https://example.test/listings/?propertyId=dual-live-{mode}"}
                    row = ingest.to_row(listing, {}, observed)
                    result = row if result is None else ingest.merge_rows(result, row)
                return result
            def ingest_rows(rows, observed):
                jobs = [{"slug": source, "discovered": len(rows), "saved": len(rows),
                         "errors": 0, "notes": "synthetic"}]
                run(ingest.build_sql(rows, jobs, observed, set()))
            first, second, third, fourth, fifth = (at(day) for day in range(4, 9))
            ingest_rows([dual_row(["101", "102"], "first", first)], first)
            ingest_rows([dual_row(["101", "102"], "updated", second)], second)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "updated"
            run(f"UPDATE credeals.cre_source_index SET observation_present=false, presence_generation=presence_generation+1 WHERE brokerage_id='{bid}' AND external_id='dual-live';")
            ingest_rows([dual_row(["101", "102"], "returned", third)], third)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "returned"
            assert run("SELECT count(*) FROM credeals.cre_listing_events e JOIN credeals.cre_listings l ON l.id=e.listing_id WHERE l.external_id='dual-live' AND e.event_type='reappeared';").stdout.strip() == "1"
            # A previously merged property may later have one observed tenure,
            # and a flat property may later gain a second supported tenure.
            ingest_rows([dual_row(["101"], "flat", fourth)], fourth)
            ingest_rows([dual_row(["101", "102"], "merged-again", fifth)], fifth)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "merged-again"
            healthy = ingest.to_row({"sourceKey": source, "id": "104", "name": "peer",
                      "url": "https://example.test/listings/?propertyId=other-peer"}, {}, fifth)
            ingest_rows([dual_row(["201", "202"], "wrong identity", fifth), healthy], fifth)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "merged-again"
            assert run("SELECT count(*) FROM credeals.cre_listings WHERE external_id='other-peer';").stdout.strip() == "1"
            ingest_rows([dual_row(["101", "202"], "changed member", fifth)], fifth)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "merged-again"
            malformed_incoming = dual_row(["101", "102"], "missing source", fifth)
            del malformed_incoming["raw_data"]["secondary_pass"]["sourceKey"]
            ingest_rows([malformed_incoming], fifth)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='dual-live';").stdout.strip() == "merged-again"
            flat_input = {"sourceKey": source, "id": "301", "name": "flat first",
                          "preserveChildCollections": True,
                          "url": "https://example.test/listings/?propertyId=flat-inventory-sale"}
            ingest_rows([ingest.to_row(flat_input, {}, fifth)], fifth)
            ingest_rows([ingest.to_row({**flat_input, "name": "flat updated"}, {}, fifth)], fifth)
            assert run("SELECT title FROM credeals.cre_listings WHERE external_id='flat-inventory';").stdout.strip() == "flat updated"
            # Retained older top-level context is not the current identity.
            run("UPDATE credeals.cre_listings SET raw_data=raw_data || "
                "jsonb_build_object('id', CASE WHEN external_id='dual-live' THEN '999998' ELSE '999999' END, "
                "'url','https://example.test/stale') WHERE external_id IN ('dual-live','flat-inventory');")
            scope2 = {**scope, "generation_id": "later-complete", "observed_at": at(10),
                      "artifact_sha256": "f" * 64}
            key2 = artifact_run_identity_from_digests([scope2["artifact_sha256"]])[0]
            rows2 = [dict(row, scraped_at=scope2["observed_at"]) for row in rows]
            jobs2 = [{"slug": source, "discovered": len(artifact["listings"]), "saved": len(rows),
                      "errors": 0, "notes": "synthetic", "finished_at": scope2["observed_at"]}]
            run(ingest.build_sql(rows2, jobs2, scope2["observed_at"], set(), artifact_run_key=key2,
                                 finished_at=scope2["observed_at"],
                                 buildout_observation_context={"scope": scope2, "prior": None}))
            states = run("SELECT external_id || ':' || observation_present::text FROM credeals.cre_source_index "
                         "WHERE external_id IN ('dual-live','flat-inventory') ORDER BY external_id;").stdout.splitlines()
            assert states == ["dual-live:false", "flat-inventory:false"], states
            with patch("cre_ingest.load_db_url", return_value=("fixture", "fixture")), \
                 patch("cre_ingest.database_target_fingerprint_from_url", return_value={"value": TARGET}), \
                 patch("cre_ingest.find_psql", return_value="fixture"), \
                 patch("cre_validate._run_psql_script", side_effect=fixture_query):
                assessed = readback(scope2, None)
                assert {"dual-live", "flat-inventory"} <= {row["external_id"] for row in assessed["applied"]}
            returned = at(11)
            ingest_rows([dual_row(["101", "102"], "dual returned again", returned),
                         ingest.to_row({**flat_input, "name": "flat returned"}, {}, returned)], returned)
            states = run("SELECT external_id || ':' || observation_present::text FROM credeals.cre_source_index "
                         "WHERE external_id IN ('dual-live','flat-inventory') ORDER BY external_id;").stdout.splitlines()
            assert states == ["dual-live:true", "flat-inventory:true"], states
            # Exercise a Newmark field-local failure through the real mapper
            # and additive SQL with a previously saved size and child contact.
            newmark_bid = run("SELECT id FROM credeals.cre_brokerages WHERE slug='newmark';").stdout.strip()
            parent = str(uuid.uuid4())
            run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,size_sf,sale_price_usd) "
                f"VALUES ('{parent}','{newmark_bid}','measurement-proof','https://www.nmrk.com/properties/measurement-proof',1000,1000000);"
                f"INSERT INTO credeals.cre_listing_contacts(listing_id,name) VALUES ('{parent}','Prior Broker');")
            ambiguous_parent = str(uuid.uuid4())
            run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,size_sf,sale_price_usd) "
                f"VALUES ('{ambiguous_parent}','{newmark_bid}','ambiguous-price','https://www.nmrk.com/properties/ambiguous-price',900,1250000);")
            range_parent = str(uuid.uuid4())
            run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,size_sf,sale_price_per_sf) "
                f"VALUES ('{range_parent}','{newmark_bid}','range-price','https://www.nmrk.com/properties/range-price',800,55);")
            offer_parent = str(uuid.uuid4())
            run(f"INSERT INTO credeals.cre_listings(id,brokerage_id,external_id,source_url,size_sf,sale_price_per_sf) "
                f"VALUES ('{offer_parent}','{newmark_bid}','offer-price','https://www.nmrk.com/properties/offer-price',700,44);")
            script = r'''
import { mapNewmarkNimListing } from './sources/newmark.js';
const cases = [['measurement-proof','Square Furlongs',1,'$5,000,000'], ['measurement-peer','Sq. Ft.',5000,'$5,000,000'],
 ['ambiguous-price','Square Furlongs',1,'$500/unit'], ['range-price','Square Furlongs',1,'$100-$500/SF'],
 ['offer-price','Square Furlongs',1,'Subject to Offer ($500/SF)']];
const listings = cases.map(([slug,unitOfMeasurement,size,priceSummary]) => ({sourceKey:'newmark',transactionMode:'sale',
  ...mapNewmarkNimListing({id:`provider-${slug}`,slug,priceSummary,properties:[{
    countryCode:'US',stateAbbreviation:'OK',zip:'74103',unitOfMeasurement,size}]},
    'sale','2026-11-11T12:00:00Z',true)}));
process.stdout.write(JSON.stringify(listings));
'''
            mapped = subprocess.run(["node", "--import", "tsx", "--input-type=module", "-e", script],
                                    cwd=ROOT, capture_output=True, text=True, check=True, timeout=15)
            mapped = json.loads(mapped.stdout)
            mapped_rows = [ingest.to_row(listing, {}, at(12), allow_newmark_nim=True) for listing in mapped]
            assert all(mapped_rows)
            newmark_jobs = [{"slug": "newmark", "discovered": 5, "saved": 5, "errors": 0, "notes": "synthetic"}]
            run(ingest.build_sql(mapped_rows, newmark_jobs, at(12), set()))
            persisted = run(f"SELECT size_sf || ':' || sale_price_usd FROM credeals.cre_listings WHERE id='{parent}';").stdout.strip()
            assert persisted == "1000:5000000", persisted
            unchanged = run(f"SELECT size_sf || ':' || sale_price_usd FROM credeals.cre_listings WHERE id='{ambiguous_parent}';").stdout.strip()
            assert unchanged == "900:1250000", unchanged
            unchanged_range = run(f"SELECT size_sf || ':' || sale_price_per_sf FROM credeals.cre_listings WHERE id='{range_parent}';").stdout.strip()
            assert unchanged_range == "800:55", unchanged_range
            unchanged_offer = run(f"SELECT size_sf || ':' || sale_price_per_sf FROM credeals.cre_listings WHERE id='{offer_parent}';").stdout.strip()
            assert unchanged_offer == "700:44", unchanged_offer
            assert run(f"SELECT count(*) FROM credeals.cre_listing_contacts WHERE listing_id='{parent}' AND name='Prior Broker';").stdout.strip() == "1"
            assert run(f"SELECT size_sf FROM credeals.cre_listings WHERE brokerage_id='{newmark_bid}' AND external_id='measurement-peer';").stdout.strip() == "5000"
            # Map a malformed optional contact through the actual Buildout
            # adapter, then prove additive ingest retains the previous child.
            contact_url = "https://example.test/listings/?propertyId=contact-proof"
            prior = ingest.to_row({"sourceKey": source, "id": "88111", "url": contact_url,
                                   "name": "Contact proof"}, {}, at(12))
            ingest_rows([prior], at(12))
            parent = run(f"SELECT id FROM credeals.cre_listings WHERE brokerage_id='{bid}' "
                         "AND external_id='contact-proof';").stdout.strip()
            assert parent
            run(f"INSERT INTO credeals.cre_listing_contacts(listing_id,name) VALUES ('{parent}','Prior Broker');")
            script = r'''
import { allBuildoutFeeds } from './sources/buildout-feeds/index.js';
import { buildoutCache, buildoutQueryFingerprint, srcBuildout } from './sources/buildout.js';
import { brokers } from './lib/broker.js';
const feed = allBuildoutFeeds.find(f => f.sourceKey === process.env.CONTACT_FIXTURE_SOURCE);
const opts = {cacheSlug:feed.feedKey};
const raw = {id:88111,sale:true,show_link:'https://example.test/listings/?propertyId=contact-proof',
 broker_contacts:[null,{name:'Current Broker',email:'current@example.test'}]};
globalThis.fetch = async () => { throw Error('unexpected network request'); };
buildoutCache.set(`${feed.pluginKey}\u0000${buildoutQueryFingerprint(opts)}`, {items:[raw],total:1});
const result = await srcBuildout(feed.company,feed.pluginKey,feed.listingsPage,'sale',10,false,opts);
process.stdout.write(JSON.stringify({listing:{sourceKey:feed.sourceKey,transactionMode:'sale',...result.listings[0]},brokers}));
'''
            mapped = subprocess.run(["node", "--import", "tsx", "--input-type=module", "-e", script],
                                    cwd=ROOT, env={**os.environ, "CONTACT_FIXTURE_SOURCE": source},
                                    capture_output=True, text=True, check=False, timeout=15)
            assert mapped.returncode == 0, mapped.stderr
            mapped = json.loads(mapped.stdout)
            current = ingest.to_row(mapped["listing"], dict(enumerate(mapped["brokers"])), at(13))
            assert current["raw_data"]["buildoutContactMapping"] == {"invalidEntryCount": 1}
            ingest_rows([current], at(13))
            contacts = run(f"SELECT name FROM credeals.cre_listing_contacts WHERE listing_id='{parent}' ORDER BY name;").stdout.splitlines()
            assert contacts == ["Current Broker", "Prior Broker"], contacts
            proof_tmp.cleanup()
            print("PASS: actual schema and ingest builder, absent and held peers, concurrent replay, wrong job and stale source job refused, preserved status, actual ingest reappearance")
        finally:
            pass
    finally:
        if created:
            subprocess.run(["docker", "rm", "-f", name], check=True, stdout=subprocess.DEVNULL, timeout=30)


if __name__ == "__main__":
    main()
