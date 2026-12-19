"""Run Avison positive-only writes against an owned socket-only PostgreSQL."""

import hashlib
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(HERE)]

import cre_checkpoint_refresh as refresh
from avison.admission import check_result
from avison.partition import project, stage
from avison.sql import build_sql, readback_sql
from cre_ingest import database_target_fingerprint_from_url, find_psql, sql_lit
from source_fields.partial_identity_sql import postimage_digest_sql
from run_franklin_partial_e2e_postgres import disposable_cluster
from test_avison_property_mode_contract import collect
from test_avison_settled_rate_limit import bind_capture, spool_from_fixture


def psql(socket, sql, *, port="5432"):
    result = subprocess.run(
        [find_psql(), "-XqAt", "-U", "postgres", "-h", str(socket), "-p", port,
         "-v", "ON_ERROR_STOP=1", "-d", "postgres"],
        input=sql, text=True, capture_output=True, timeout=45, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr)
    return [line for line in result.stdout.splitlines() if line]


def bootstrap(socket):
    migrations = ROOT.parent / "sql"
    master = (migrations / "000_run_all.sql").read_text()
    schema = re.sub(r"^\\i (\S+)\s*$", lambda m: (migrations / m[1]).read_text(), master, flags=re.MULTILINE)
    schema += "\n" + "\n".join([
        "\\set CRE_APPROVE_LISTING_LIFECYCLE 1",
        "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
        "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-4294",
        "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
        (migrations / "016_cre_listing_lifecycle.sql").read_text(),
    ])
    psql(socket, schema)


def produce(run, attempt_number=1):
    run.mkdir(mode=0o700)
    result, original, started, _calls = collect(run, "identity-holds")
    assert result.returncode == 72, result.stderr
    raw = original.read_bytes()
    attempt = {
        "number": attempt_number, "rc": 72, "started_at": started,
        "finished_at": datetime.now(UTC).isoformat(),
        "rejected_artifact": f"rejected/avison-young-attempt-{attempt_number}.json",
        "rejected_artifact_sha256": hashlib.sha256(raw).hexdigest(),
    }
    manifest = {
        "run_id": run.name, "started_at": started, "collector_git_sha": "a" * 40,
        "collector_git_dirty": False, "config": {
            "sources": ["avison-young"], "transactions": ["sale", "lease"], "max_items": 0,
            "additive": True, "status_activation": False, "mark_missing": False,
        },
    }
    data = project(raw, manifest, attempt)
    binding = {"artifact_sha256": hashlib.sha256(json.dumps(data).encode()).hexdigest(), "generation_id": run.name,
               "held_count": data["sourceHeldOccurrences"]}
    return data, binding



def guarded_path(root, *, pipeline, rate_limited=False, reject_write=False, lost_ack=False):
    uri = f"postgresql://postgres@{quote(str(root), safe='')}:5432/postgres"
    env_file = root / "synthetic.env"
    if not env_file.exists():
        env_file.write_text("POSTGRES_URL=" + uri + "\n")
        env_file.chmod(0o600)
    target = database_target_fingerprint_from_url(uri)["value"]
    name = "guarded-pipeline" if pipeline else "guarded-serial"
    if reject_write:
        name += "-reject-write"
    if lost_ack:
        name += "-lost-ack"
    run = root / (name + "-after-429" if rate_limited else name)
    run.mkdir(mode=0o700)
    result, original, started, _calls = collect(run, "identity-holds")
    assert result.returncode == 72, result.stderr
    raw = original.read_bytes()
    producer, dirty = refresh.git_identity()
    assert dirty is False
    manifest = refresh.new_manifest(
        run, git_sha=producer, git_dirty=False, sources=("avison-young",), page_cap=0,
        concurrency=2, pipeline=pipeline,
    )
    manifest["started_at"] = started
    manifest["preflight"] = {"database_target": {"algorithm": "sha256", "value": target},
                             "shared_lock": str(refresh.canonical_shared_lock_dir())}
    checkpoint = manifest["sources"]["avison-young"]
    checkpoint["state"] = "collecting"
    attempt = {
        "number": 1, "rc": 72, "started_at": started, "finished_at": datetime.now(UTC).isoformat(),
        "rejected_artifact": "rejected/avison-young-attempt-1.json",
        "rejected_artifact_sha256": hashlib.sha256(raw).hexdigest(),
    }
    if rate_limited:
        attempt["rc"] = 100 if pipeline else 74
        rejected, records = spool_from_fixture(json.loads(raw), run.name, attempt)
        raw, spool = bind_capture(rejected, records, attempt)
        capture = run / attempt["avison-young_partial"]["path"]
        capture.parent.mkdir(mode=0o700)
        capture.write_bytes(spool)
        capture.chmod(0o600)
        original.write_bytes(raw)
    replaced = run / attempt["rejected_artifact"]
    replaced.parent.mkdir(mode=0o700)
    original.rename(replaced)
    checkpoint["attempts"].append(attempt)
    created = refresh.prepare_avison_positive_candidate(run, manifest, attempt, candidate_only=False)
    assert created, "settled source did not prepare"
    artifact, _stats = created
    with refresh.SharedLock(refresh.canonical_shared_lock_dir()) as owner, refresh._serial_owner_scope(owner._require_authority):
        refresh.gate_source(run, manifest, "avison-young", artifact, str(env_file))
        refresh.run_aggregate_gate(run, manifest, str(env_file))
        assert checkpoint["dry_run"]["rc"] == 0
        assert checkpoint["dry_run"]["sql"]["bytes"] > 0
        unguarded = subprocess.run(
            ["python3", "cre_ingest.py", "--in", str(artifact), "--env-file", str(env_file)],
            cwd=ROOT, capture_output=True, text=True, timeout=10, check=False,
        )
        assert unguarded.returncode and "without guarded checkpoint admission" in unguarded.stderr
        if reject_write:
            from recovery.atomic_ingest_rollback import verified_rollback

            # Inject a database rejection AFTER listing DML, before COMMIT.
            before = psql(root, "SELECT md5(string_agg(to_jsonb(l)::text, ',' ORDER BY id)) FROM credeals.cre_listings l")
            psql(root, """CREATE FUNCTION reject_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN RAISE EXCEPTION 'test receipt refused'; END $$;
              CREATE TRIGGER reject_job BEFORE INSERT ON credeals.cre_scrape_jobs
              FOR EACH ROW EXECUTE FUNCTION reject_receipt();""")
            try:
                refresh.ingest_source(run, manifest, "avison-young", artifact, str(env_file))
            except refresh.SettledIngestFailure:
                assert verified_rollback(run, manifest, "avison-young")
                assert "test receipt refused" in (run / checkpoint["ingest"]["log"]).read_text()
                assert psql(root, "SELECT md5(string_agg(to_jsonb(l)::text, ',' ORDER BY id)) FROM credeals.cre_listings l") == before
                proof = run / checkpoint["ingest_recovery"]["validation_path"]
                proof.write_text("{}")
                assert not verified_rollback(run, manifest, "avison-young")
                return
            finally:
                psql(root, "DROP TRIGGER reject_job ON credeals.cre_scrape_jobs; DROP FUNCTION reject_receipt();")
            raise AssertionError("database rejection did not become a verified source hold")
        original_command = refresh._run_checkpoint_owned_command

        def write_then_fail(*args, **kwargs):
            assert original_command(*args, **kwargs) == 0
            return 1

        try:
            command = write_then_fail if lost_ack else original_command
            with patch.object(refresh, "_run_checkpoint_owned_command", command):
                refresh.ingest_source(run, manifest, "avison-young", artifact, str(env_file))
        except Exception:
            for log in (run / "logs").glob("avison-young-ingest*.log"):
                print(log.name, log.read_text()[-2000:], file=sys.stderr)
            raise
        assert checkpoint["state"] == "ingested", checkpoint["state"]
        observed = refresh.avison_positive_readback(run, manifest, str(env_file))
        assert observed["active_count"] == observed["sale_count"] == observed["database_held_count"] == 1, observed
        assert observed["lease_count"] == observed["both_count"] == 0 and observed["whole_source_coverage"] is False
        assert replaced.read_bytes() == raw
        if rate_limited:
            assert checkpoint["terminal_collection_failure"]["code"] == "AVISON_YOUNG_ACCESS_DENIED"
            assert capture.read_bytes() == spool
        assert checkpoint["gate"]["mark_missing_safe"] is False
        assert checkpoint["ingest"]["mark_missing"] is False
        assert checkpoint["ingest"]["status_activation"] is False
        assert checkpoint["ingest"].get("rc") == int(lost_ack)
        if lost_ack:
            assert checkpoint["ingest"]["recovered_from_exact_readback"] is True
            assert checkpoint["ingest_recovery"]["outcome"] == "exact_commit"
        report = {"queries": {"freshness_generations": [], "inventory_only_index": []},
                  "avison_positive_readback": observed}
        readback = refresh.verify_validation_readback(
            run, manifest, report, sources=("avison-young",), persist_manifest=False,
        )
        assert readback["ok"] is True, readback
        from avison.reporting import avison_positive_summary
        from cre_checkpoint_series import _pipeline_member_report_matches

        assert _pipeline_member_report_matches(report, checkpoint, "avison-young", run.name)
        summary = avison_positive_summary(checkpoint, run.name)
        if lost_ack:
            checkpoint["ingest_recovery"]["validation_sha256"] = "0" * 64
            assert avison_positive_summary(checkpoint, run.name) is None
            tampered = refresh.verify_validation_readback(
                run, manifest, report, sources=("avison-young",), persist_manifest=False,
            )
            assert tampered == {"ok": False, "failed_sources": ["avison-young"]}
            assert checkpoint["readback"]["ok"] is False
        assert summary["emitted_count"] == 1
        assert summary["held_count"] == observed["held_count"] == checkpoint["gate"]["current_inventory_proof"]["held_count"]
        assert summary["database_held_count"] == 1
        assert summary["transaction_counts"] == {"sale": 1, "lease": 0, "both": 0}
    return observed


def main():
    with disposable_cluster() as root:
        bootstrap(root)
        data, binding = produce(root / "source-1")
        assert {row["external_id"] for row in stage(data)} == {"9003", "9006"}
        rows = {row["external_id"]: row for row in stage(data)}
        sale = sql_lit(rows["9003"]["source_url"])
        lease = sql_lit(rows["9006"]["source_url"])
        psql(root, f"""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,description,raw_data)
SELECT id,'9003',{sale},'active','Existing sale title',NULL,'{{"sourceKey":"avison-young","historicalFact":"survives"}}'
FROM credeals.cre_brokerages WHERE slug='avison-young';
INSERT INTO credeals.cre_listing_documents (listing_id,url,title)
SELECT id,'https://example.test/prior.pdf','Historic PDF' FROM credeals.cre_listings WHERE external_id='9003';
INSERT INTO credeals.cre_source_index (brokerage_id,external_id,source_key,url)
SELECT id,'9003','avison-young',{sale} FROM credeals.cre_brokerages WHERE slug='avison-young';
""")
        first = "1" * 32
        psql(root, build_sql(data, binding, first))
        receipt = json.loads(psql(root, readback_sql(data, binding, first))[-1])
        result = check_result(data, binding, receipt)
        assert result["active_count"] == 2, result
        # ID and both URL columns lead to the same index row. The digest uses
        # that row once, with the original JSON and stable UUID ordering.
        expected_digest = psql(root, f"""
SET TIME ZONE 'UTC'; SET extra_float_digits=3;
SELECT {postimage_digest_sql('l', 'jsonb_build_array(to_jsonb(si))')}
FROM credeals.cre_listings l
JOIN credeals.cre_source_index si USING (brokerage_id,external_id) WHERE l.external_id='9003';
""")
        assert [row["digest"] for row in receipt["receipt"]["written"] if row["external_id"] == "9003"] == expected_digest
        # The normalized historical owner can have no external ID. Duplicate
        # matches across listing columns must still hold exactly one candidate.
        foreign_owner = f"""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,canonical_url,status)
SELECT id,NULL,replace({lease},'https:', 'http:') || '?ref=old',{lease} || '#other','inactive'
FROM credeals.cre_brokerages WHERE slug='avison-young';
"""
        held_attempt = "9" * 32
        probe = build_sql(data, binding, held_attempt).removesuffix("COMMIT;\n")
        partition = "CREATE TEMP TABLE _avison_before"
        assert psql(root, probe.replace(partition, foreign_owner + partition, 1) + """
SELECT external_id FROM _avison_before WHERE held ORDER BY external_id;
ROLLBACK;
""") == ["9006"]
        # Either occupied key alone means ambiguous ownership, never rollback.
        from avison.admission import _settlement

        for field, replacement in (("artifact_run_key", "'other'"), ("id", "gen_random_uuid()")):
            psql(root, f"UPDATE credeals.cre_scrape_jobs SET {field}={replacement} RETURNING id;")
            receipt = json.loads(psql(root, readback_sql(data, binding, first))[-1])
            assert receipt["occupied"] == 1 and receipt["receipt"] is None
            try:
                _settlement(data, binding, receipt, "test", first, True)
            except ValueError:
                pass
            else:
                raise AssertionError("conflicting receipt accepted as rollback")
            psql(root, f"UPDATE credeals.cre_scrape_jobs SET id='{first}',artifact_run_key='avison-partial:{first}';")
        assert result["sale_count"] == 1 and result["lease_count"] == 1 and result["both_count"] == 0
        kept = psql(root, "SELECT title,raw_data->>'historicalFact' FROM credeals.cre_listings WHERE external_id='9003';")
        assert kept == ["Existing sale title|survives"], kept
        psql(root, f"""
INSERT INTO credeals.cre_source_index (brokerage_id,external_id,source_key,url,soft_deleted)
SELECT id,'historic-other','avison-young',replace({lease},'https:', 'http:') || '?ref=old',true FROM credeals.cre_brokerages WHERE slug='avison-young';
""")
        # A foreign index alias added after the write must change the saved
        # digest even when the original listing itself was untouched.
        drift = json.loads(psql(root, readback_sql(data, binding, first))[-1])
        assert drift["mismatches"] == 1
        next_data, next_binding = produce(root / "source-2")
        second = "2" * 32
        psql(root, build_sql(next_data, next_binding, second))
        result = check_result(next_data, next_binding, json.loads(psql(root, readback_sql(next_data, next_binding, second))[-1]))
        assert result["active_count"] == result["sale_count"] == result["database_held_count"] == 1, result
        assert result["lease_count"] == result["both_count"] == 0
        assert psql(root, "SELECT external_id,jsonb_array_length(raw_data->'avisonPositiveObservations') FROM credeals.cre_listings WHERE external_id IN ('9003','9006') ORDER BY 1") == [
            "9003|2", "9006|1",
        ]
        assert psql(root, "SELECT title FROM credeals.cre_listing_documents WHERE url='https://example.test/prior.pdf';") == ["Historic PDF"]
        psql(root, "UPDATE credeals.cre_listings SET title='Synthetic later write' WHERE external_id='9003';")
        changed = json.loads(psql(root, readback_sql(next_data, next_binding, second))[-1])
        assert changed["mismatches"] == 1, changed
        print("Avison live-table proof: two writes, then one positive and one identity hold; append-only evidence, prior canonical/child data and late drift verified.")
        for pipeline in (False, True):
            guarded_path(root, pipeline=pipeline)
        guarded_path(root, pipeline=True, rate_limited=True)
        guarded_path(root, pipeline=True, reject_write=True)
        guarded_path(root, pipeline=True, lost_ack=True)
        print("Avison real source/aggregate gates, direct inherited authority, partial SQL and exact readback verified.")
        full_data = dict(data)
        for key in ("schema", "sourceArtifactSha256", "sourceHeldOccurrences", "heldProviderIds"):
            full_data.pop(key)
        full_data["listings"] = [row for row in data["listings"] if row["id"] == "9003"]
        full_data["totalListings"] = 1
        full_data["sources"] = [
            dict(source, truncated=False, totalAvailableOnSource=int(source["transaction"] == "sale"),
                 listingsCollected=int(source["transaction"] == "sale"))
            for source in data["sources"]
        ]
        normal = root / "ordinary-source.json"
        normal.write_text(json.dumps(full_data))
        run = subprocess.run(
            ["python3", "cre_ingest.py", "--in", str(normal), "--env-file", str(root / "synthetic.env")],
            cwd=ROOT, capture_output=True, text=True, timeout=45, check=False,
        )
        assert run.returncode == 0, run.stderr
        assert psql(root, "SELECT jsonb_array_length(raw_data->'avisonPositiveObservations') FROM credeals.cre_listings WHERE external_id='9003'") == ["6"]
        print("The ordinary full writer preserves every prior Avison partial observation.")


if __name__ == "__main__":
    main()
