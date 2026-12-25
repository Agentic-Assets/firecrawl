"""Foundry guarded existing-peer admission with a socket-only PostgreSQL target."""

import hashlib
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(HERE)]

import cre_checkpoint_refresh as refresh
import cre_refresh_pipeline as pipeline
from cre_ingest import database_target_fingerprint_from_url, sql_lit
from foundry.partition import (
    PRODUCER_ERROR,
    PRODUCER_METHOD,
    SOURCE,
    SOURCE_URL,
    project,
    stage,
)
from foundry.preview import preview
from foundry.reporting import foundry_active_peers_summary
from run_franklin_partial_e2e_postgres import disposable_cluster


def psql(socket, sql):
    result = subprocess.run(
        ["/usr/lib/postgresql/16/bin/psql", "-XqAt", "-U", "postgres", "-h", str(socket),
         "-v", "ON_ERROR_STOP=1", "-d", "postgres"],
        input=sql, text=True, capture_output=True, timeout=45, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.splitlines()


def bootstrap(socket):
    migrations = ROOT.parent / "sql"
    schema = re.sub(r"^\\i (\S+)\s*$", lambda m: (migrations / m[1]).read_text(),
                    (migrations / "000_run_all.sql").read_text(), flags=re.MULTILINE)
    schema += "\n" + "\n".join([
        "\\set CRE_APPROVE_LISTING_LIFECYCLE 1",
        "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
        "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-5273",
        "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
        (migrations / "016_cre_listing_lifecycle.sql").read_text(),
    ])
    psql(socket, schema)


def capture(run, started):
    inventory = (started + timedelta(seconds=2)).isoformat()
    detail = (started + timedelta(seconds=3)).isoformat()

    def url(key):
        return SOURCE_URL.replace("/properties/", f"/property/{key}/")

    def listing(key, index, tx):
        return {
            "sourceKey": SOURCE, "sourceCompany": "Foundry Commercial",
            "id": "property/" + key, "foundryPostId": str(index), "name": f"{key} office",
            "street": "10 Test Street", "city": "Charlotte", "state": "NC", "country": "US",
            "transactionMode": tx, "transactionType": tx.title(),
            "description": "Current source description", "assetType": "Office",
            "url": url(key), "canonicalUrl": url(key), "inventoryObservedAt": inventory, "detailObservedAt": detail,
            "freshnessProvenance": {"identityMethod": "wordpress_shortlink_id", "method": "foundry_wordpress_detail",
                                    "cacheDisposition": "live", "detailScope": "detail_page", "generationId": run.name},
        }

    sale = [listing(key, i, "sale") for i, key in enumerate(("active", "first-seen", "unsafe", "alias", "inactive"), 1)]
    lease = [listing("active", 1, "lease"), listing("lease", 8, "lease")]
    summaries = []
    for tx, found in (("sale", sale), ("lease", lease)):
        held = {
            "schema": "foundry-held-observation-v1", "event": "foundry_held_observation",
            "observation": {"id": "property/source-hold", "foundryPostId": "900", "url": url("source-hold"),
                            "requestedTransaction": tx, "reason": "Ambiguous status",
                            "inventoryObservedAt": inventory, "detailObservedAt": detail},
            "pageContext": {"sourceUrl": url("source-hold"), "detailObservedAt": detail},
        }
        count = len(found)
        summaries.append({
            "sourceKey": SOURCE, "transaction": tx, "supported": True,
            "sourceUrl": SOURCE_URL, "method": PRODUCER_METHOD, "truncated": True,
            "listingsCollected": count, "totalAvailableOnSource": 7,
            "retainedObservations": [held],
            "note": "1 detail page(s) held for unknown or ambiguous status; "
                    f"{6-count} detail page(s) belong only to the other transaction",
            "freshness": {"listings": count, "inventoryObserved": count, "detailObserved": count,
                          "authoritativeInventoryFeed": 0, "detailErrors": 0, "childPreservationRows": 0,
                          "staleInventoryObservations": 0, "staleDetailObservations": 0},
        })
    return {
        "description": "Local synthetic publisher observation",
        "runMeta": {"transactions": ["sale", "lease"], "maxItemsPerSource": None, "pageCap": 0, "mode": "full",
                    "startedAt": (started + timedelta(seconds=1)).isoformat(),
                    "finishedAt": (started + timedelta(seconds=4)).isoformat(),
                    "freshness": {"generationId": run.name, "generationStartedAt": started.isoformat(),
                                  "requireFreshDetails": True}},
        "sources": summaries, "listings": sale + lease, "brokers": [], "totalListings": len(sale + lease),
    }


def seed(socket, capture_data):
    vals = []
    for row in capture_data["listings"]:
        identity = row["id"]
        if identity in {"property/first-seen", "property/lease"} or row["transactionMode"] == "lease":
            continue
        prior = {"sourceKey": SOURCE, "id": identity, "url": row["url"], "priorFact": "preserved"}
        status = "off_market" if identity == "property/inactive" else "active"
        title = "Old incompatible address identity" if identity == "property/unsafe" else row["name"]
        tenure = "sale_or_lease" if identity == "property/active" else "sale"
        vals.append("(" + ",".join(sql_lit(field) for field in
                    (identity, row["url"], status, title, row["street"], row["city"], row["state"], tenure,
                     json.dumps(prior))) + ")")
    psql(socket, f"""
INSERT INTO credeals.cre_listings (brokerage_id,external_id,source_url,status,title,address,city,state,transaction_type,raw_data)
SELECT b.id,t.external_id,t.url,t.status,t.title,t.address,t.city,t.state,t.tx,t.raw_data::jsonb
FROM credeals.cre_brokerages b CROSS JOIN (VALUES {','.join(vals)})
  t(external_id,url,status,title,address,city,state,tx,raw_data) WHERE b.slug='{SOURCE}';
INSERT INTO credeals.cre_listing_documents (listing_id,url,title)
SELECT id,'https://example.test/prior.pdf','Prior PDF' FROM credeals.cre_listings WHERE external_id='property/active';
INSERT INTO credeals.cre_source_index (brokerage_id,external_id,source_key,url,soft_deleted)
SELECT brokerage_id,'retired-other','{SOURCE}',source_url,true FROM credeals.cre_listings WHERE external_id='property/alias';
-- One retired, unidentified owner claims two offers. Its legacy URLs spell
-- the same alias twice, and a different offer matches only historical native ID.
INSERT INTO credeals.cre_listings (brokerage_id,source_url,canonical_url,status,raw_data)
SELECT brokerage_id,replace(source_url,'https:','http:') || '?ref=old',source_url || '#other','inactive',
       '{{"foundryActivePeerObservations":[{{"foundryPostId":"2"}}]}}'
FROM credeals.cre_listings WHERE external_id='property/alias';
-- Its brokerage must also match. A URL and native ID registered by a
-- different brokerage cannot block the healthy active Foundry peer.
INSERT INTO credeals.cre_listings (brokerage_id,source_url,status,raw_data)
SELECT other.id, l.source_url, 'inactive', '{{"foundryPostId":"1"}}'
FROM credeals.cre_listings l JOIN credeals.cre_brokerages other ON other.slug='hanley'
WHERE l.external_id='property/active';
""")


def run_case(socket, *, pipelined, admit=False):
    uri = f"postgresql://postgres@{quote(str(socket), safe='')}:5432/postgres"
    env_file = socket / "synthetic.env"
    if not env_file.exists():
        env_file.write_text("POSTGRES_URL=" + uri + "\n")
        env_file.chmod(0o600)
    target = database_target_fingerprint_from_url(uri)["value"]
    run = socket / ("foundry-first-seen" if admit else "foundry-pipeline" if pipelined else "foundry-serial")
    run.mkdir(mode=0o700)
    producer, dirty = refresh.git_identity()
    assert dirty is False, "proof needs owned clean checkout"
    manifest = refresh.new_manifest(run, git_sha=producer, git_dirty=False, sources=(SOURCE,), page_cap=0,
                                    concurrency=2, pipeline=pipelined, admit_foundry_first_seen=admit)
    started = datetime.now(UTC) - timedelta(seconds=10)
    manifest["started_at"] = started.isoformat()
    manifest["preflight"] = {"database_target": {"algorithm": "sha256", "value": target},
                             "shared_lock": str(refresh.canonical_shared_lock_dir())}
    checkpoint = manifest["sources"][SOURCE]
    foundry = capture(run, started)
    foundry["listings"][6]["street"] = "77 New Street"
    if admit:
        psql(socket, "UPDATE credeals.cre_listings SET title='active office' WHERE external_id='property/active'")
    elif not pipelined:
        seed(socket, foundry)
    original = json.dumps(foundry).encode()
    attempt = {
        "number": 1, "rc": 0, "started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat(),
        "rejected_artifact": None, "rejected_artifact_sha256": None,
    }
    checkpoint["attempts"].append(attempt)
    if not pipelined:
        for index, conflict in ((5, "10"), (6, "1")):
            altered = json.loads(original)
            altered["listings"][index]["foundryPostId"] = conflict
            payload = json.dumps(altered).encode()
            invalid_attempt = attempt | {"error": PRODUCER_ERROR,
                                         "rejected_artifact_sha256": hashlib.sha256(payload).hexdigest()}
            try:
                project(payload, manifest, invalid_attempt)
            except ValueError as exc:
                assert "competing owners" in str(exc)
            else:
                raise AssertionError("incompatible Foundry source identities were admitted")
    sources = run / "sources"
    sources.mkdir(mode=0o700)
    original_path = sources / f"{SOURCE}.json"
    original_path.write_bytes(original)
    original_path.chmod(0o600)
    with refresh.SharedLock(refresh.canonical_shared_lock_dir()) as owner, refresh._serial_owner_scope(owner._require_authority):
        if pipelined:
            st = original_path.stat()
            checkpoint["candidate"] = {
                "path": str(original_path.relative_to(run)), "attempt_started_at": attempt["started_at"],
                "attempt_number": 1, "file_identity": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns],
                "bytes": st.st_size,
            }
            checkpoint["state"] = "candidate"
            check = pipeline._OWNER_CHECK.set(owner._require_authority)
            lease = pipeline._OWNER_LEASE.set(refresh._lock_lease(refresh.canonical_shared_lock_dir()))
            try:
                assert pipeline.prepare_candidate(run, manifest, SOURCE)
            finally:
                pipeline._OWNER_LEASE.reset(lease)
                pipeline._OWNER_CHECK.reset(check)
            artifact = run / checkpoint["artifact"]["path"]
        else:
            attempt["error"] = PRODUCER_ERROR
            attempt["rejected_artifact"], attempt["rejected_artifact_sha256"] = refresh.archive_rejected_with_evidence(
                original_path, run, manifest, SOURCE, attempt,
            )
            created = refresh.prepare_foundry_active_peers_candidate(run, manifest, attempt, candidate_only=False)
            assert created, "Foundry serial source did not prepare"
            artifact = created[0]
        assert checkpoint["artifact"]["staged_unique"] == 6
        assert attempt["rejected_artifact_sha256"] == hashlib.sha256(original).hexdigest()
        assert (run / attempt["rejected_artifact"]).read_bytes() == original
        assert len(stage(json.loads(artifact.read_bytes()))) == 6
        refresh.gate_source(run, manifest, SOURCE, artifact, str(env_file))
        refresh.run_aggregate_gate(run, manifest, str(env_file))
        if admit or not pipelined:  # an operator previews a run collected with the switch off
            planned = preview(run, str(env_file))
            assert (planned["staged"], planned["would_top_up"]) == (6, 1), planned
            assert [item["external_id"] for item in planned["would_add"]] == ["property/lease"], planned
        unguarded = subprocess.run(
            [sys.executable, "cre_ingest.py", "--in", str(artifact), "--env-file", str(env_file)],
            cwd=ROOT, capture_output=True, text=True, timeout=10, check=False,
        )
        assert unguarded.returncode and "without guarded checkpoint admission" in unguarded.stderr
        try:
            refresh.ingest_source(run, manifest, SOURCE, artifact, str(env_file))
        except Exception:
            for log in (run / "logs").glob(f"{SOURCE}-ingest*.log"):
                print(log.name, log.read_text()[-2000:], file=sys.stderr)
            raise
        assert checkpoint["state"] == "ingested"
        observed = refresh.foundry_active_peers_readback(run, manifest, str(env_file))
        assert (observed["active_count"], observed["sale_count"], observed["lease_count"], observed["both_count"]) == (
            1 + admit, 1, 1 + admit, 1), observed
        holds = {"competing_owner": 2, "not_currently_active": 1, "insufficient_corroboration": 1}
        assert observed["database_hold_reasons"] == holds | ({} if admit else {"first_seen": 1}), observed
        assert (observed.get("added_count"), observed.get("topped_up_count")) == ((1, 1) if admit else (None, None))
        assert observed["whole_source_coverage"] is False
        assert checkpoint["gate"]["mark_missing_safe"] is False
        assert checkpoint["ingest"]["mark_missing"] is False
        assert checkpoint["ingest"]["status_activation"] is False
        report = {"queries": {"freshness_generations": [], "inventory_only_index": []},
                  "foundry_active_peers_readback": observed}
        assert refresh.verify_validation_readback(run, manifest, report, sources=(SOURCE,), persist_manifest=False)["ok"]
        assert foundry_active_peers_summary(checkpoint, run.name)["emitted_count"] == 1 + admit
        assert psql(socket, "SELECT count(*) FROM credeals.cre_listings") == [str(6 + admit)]
        assert psql(socket, "SELECT title FROM credeals.cre_listing_documents WHERE url='https://example.test/prior.pdf'") == ["Prior PDF"]
        assert psql(socket, """
SELECT canonical_url=source_url,description,raw_data->>'priorFact',
       jsonb_array_length(raw_data->'foundryActivePeerObservations')
FROM credeals.cre_listings WHERE external_id='property/active'
""") == [f"t|Current source description|preserved|{1 + pipelined + admit}"]
        if pipelined:
            psql(socket, "UPDATE credeals.cre_listings SET title='separate change' WHERE external_id='property/active'")
            try:
                refresh.foundry_active_peers_readback(run, manifest, str(env_file))
            except ValueError:
                pass
            else:
                raise AssertionError("readback accepted a late exact postimage mismatch")


def main():
    with disposable_cluster() as socket:
        bootstrap(socket)
        run_case(socket, pipelined=False)
        run_case(socket, pipelined=True)
        run_case(socket, pipelined=True, admit=True)
    print("Foundry gates, owner binding, existing-only and first-seen writes, private holds, exact readback and late mismatch passed.")


if __name__ == "__main__":
    main()
