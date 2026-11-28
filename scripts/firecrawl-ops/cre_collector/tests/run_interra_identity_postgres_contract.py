"""Interra identity contracts for generated ingestion, network-none PG17 only.

Owns a unique bounded container from the already-cached postgres:17 image.
Never accepts application credentials, publishes ports, or mounts host data.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import cre_ingest as ingest


def table_snapshot(sql, db, tables):
    parts = [
        "SELECT "
        + ingest.sql_lit(name)
        + " name,md5(coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text)::text,'[]')) hash FROM credeals."
        + name
        + " t"
        for name in tables
    ]
    return sql(
        "SELECT jsonb_object_agg(name,hash)::text FROM ("
        + " UNION ALL ".join(parts)
        + ") s;",
        db,
    ).stdout.strip()


def partial_identity_contract(sql, schema, owner, container):
    from interra.checkpoint import qualify_readback
    from interra.identity_sql import MARKER, readback_sql

    db = "cre4267_" + owner[:10] + "_partial"
    sql("CREATE DATABASE " + db + ";")
    sql(schema, db, timeout=50)
    generation = "2026-10-15T000000Z-0123456789ab"
    started = "2026-10-15T00:00:00Z"
    observed = "2026-10-15T00:01:00Z"
    source = "interra-realty"
    held_id = "24001"
    existing_peer_id = "24002"
    new_peer_id = "24003"
    legacy_id = "listing/identity-hold"
    contested_url = "https://interrarealty.com/listing/identity-hold/"
    peer_url = "https://interrarealty.com/listing/safe-existing/"
    new_url = "https://interrarealty.com/listing/safe-new/"

    def row(external, url, title, source_key=source):
        return ingest.to_row(
            {
                "sourceKey": source_key,
                "id": external,
                "url": url,
                "canonicalUrl": url,
                "name": title,
                "transactionMode": "sale",
                "transactionType": "Sale",
                "inventoryObservedAt": observed,
                "detailObservedAt": observed,
                "preserveChildCollections": True,
                "freshnessProvenance": {"generationId": generation},
            },
            {},
            observed,
        )

    def job(rows):
        return [
            {
                "slug": source,
                "discovered": len(rows),
                "saved": len(rows),
                "errors": 0,
                "notes": "synthetic",
            }
        ]

    seed = [
        row(legacy_id, contested_url, "Legacy parent"),
        row(
            held_id,
            "https://interrarealty.com/listing/prior-native-location/",
            "Native parent",
        ),
        row(existing_peer_id, peer_url, "Existing peer before"),
    ]
    for item in seed:
        for key in ("inventoryObservedAt", "detailObservedAt", "freshnessProvenance"):
            item["raw_data"].pop(key)
    sql(ingest.build_sql(seed, job(seed), started, set()), db)
    scope = "external_id IN ('listing/identity-hold','24001')"
    sql(
        f"""
INSERT INTO credeals.cre_listing_contacts (listing_id,name,email)
SELECT id,'Original contact','original@example.test' FROM credeals.cre_listings WHERE {scope};
INSERT INTO credeals.cre_listing_images (listing_id,url)
SELECT id,'https://example.test/original.png' FROM credeals.cre_listings WHERE {scope};
INSERT INTO credeals.cre_listing_documents (listing_id,url,title)
SELECT id,'https://example.test/original.pdf','Original doc' FROM credeals.cre_listings WHERE {scope};
INSERT INTO credeals.cre_listing_links (listing_id,url)
SELECT id,'https://example.test/original-link' FROM credeals.cre_listings WHERE {scope};
INSERT INTO credeals.cre_listing_media (listing_id,url)
SELECT id,'https://example.test/original-tour' FROM credeals.cre_listings WHERE {scope};
INSERT INTO credeals.cre_source_index AS si (brokerage_id,external_id,source_key,url)
SELECT brokerage_id, external_id,'interra-realty',source_url FROM credeals.cre_listings WHERE {scope}
ON CONFLICT (brokerage_id,external_id) DO UPDATE SET source_key=EXCLUDED.source_key,url=EXCLUDED.url;
CREATE FUNCTION credeals.interra_fixture_mutate_held() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.external_id='24003' AND current_setting('cre_interra_fixture.mutate_held', true)='on' THEN
        UPDATE credeals.cre_listing_documents
        SET title='Concurrent drift'
        WHERE listing_id IN (SELECT id FROM credeals.cre_listings WHERE {scope});
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER interra_fixture_mutate_held AFTER INSERT ON credeals.cre_listings
FOR EACH ROW EXECUTE FUNCTION credeals.interra_fixture_mutate_held();
""",
        db,
    )

    def protected_snapshot():
        return json.loads(
            sql(
                f"""
WITH protected AS (SELECT * FROM credeals.cre_listings WHERE {scope})
SELECT jsonb_build_object(
  'parents',(SELECT jsonb_agg(to_jsonb(p) ORDER BY p.id) FROM protected p),
  'index',(SELECT jsonb_agg(to_jsonb(i) ORDER BY i.id) FROM credeals.cre_source_index i
           JOIN protected p USING (brokerage_id,external_id)),
  'contacts',(SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) FROM credeals.cre_listing_contacts c
              JOIN protected p ON p.id=c.listing_id),
  'images',(SELECT jsonb_agg(to_jsonb(i) ORDER BY i.id) FROM credeals.cre_listing_images i
            JOIN protected p ON p.id=i.listing_id),
  'documents',(SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id) FROM credeals.cre_listing_documents d
               JOIN protected p ON p.id=d.listing_id),
  'links',(SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id) FROM credeals.cre_listing_links l
           JOIN protected p ON p.id=l.listing_id),
  'media',(SELECT jsonb_agg(to_jsonb(m) ORDER BY m.id) FROM credeals.cre_listing_media m
           JOIN protected p ON p.id=m.listing_id)
)::text;
""",
                db,
            ).stdout
        )

    rows = [
        row(held_id, contested_url, "Held should never change"),
        row(existing_peer_id, peer_url, "Existing peer after"),
        row(new_peer_id, new_url, "New peer"),
    ]
    binding = {
        "schema": "interra-identity-partial-v1",
        "generation_id": generation,
        "attempt_id": "a" * 32,
        "artifact_sha256": "b" * 64,
        "database_target_sha256": "c" * 64,
        "producer_sha": "d" * 40,
    }
    run_key, _ = ingest.artifact_run_identity_from_digests([binding["artifact_sha256"]])

    def guarded(values):
        return ingest.build_sql(
            values,
            job(values),
            started,
            set(),
            finished_at=observed,
            artifact_run_key=run_key,
            interra_identity_binding=binding,
        )

    protected_before = protected_snapshot()
    assert all(len(value) == 2 for value in protected_before.values())
    tables = sql(
        "SELECT tablename FROM pg_tables WHERE schemaname='credeals' ORDER BY tablename;",
        db,
    ).stdout.splitlines()
    before = table_snapshot(sql, db, tables)
    baseline = sql(ingest.build_sql(rows, job(rows), started, set()), db, check=False)
    assert (
        baseline.returncode != 0
        and "Interra identity repair required" in baseline.stderr
    )
    assert table_snapshot(sql, db, tables) == before

    def refuses(values, reason):
        try:
            statement = guarded(values)
        except ValueError as exc:
            assert reason in str(exc)
        else:
            result = sql(statement, db, check=False)
            assert result.returncode != 0, result.stdout
            assert reason in result.stderr
        assert table_snapshot(sql, db, tables) == before

    # A staged duplicate must be refused even if filtering the held member would hide it.
    refuses(
        [*rows, row("24004", contested_url, "Duplicate incoming URL")],
        "invalid or ambiguous member",
    )
    refuses(
        [
            *rows,
            row(
                "24004",
                "https://interrarealty.com/listing/foreign-source/",
                "Other brokerage",
                source_key="hanley",
            ),
        ],
        "invalid or ambiguous member",
    )
    refuses(
        [rows[0], row("24005", peer_url, "Unreviewed native ID collision"), rows[2]],
        "unknown or ambiguous URL collision",
    )
    refuses([rows[0]], "no eligible peers")
    statement = guarded(rows)

    holder = subprocess.Popen(
        [
            "docker",
            "exec",
            "-i",
            "-e",
            "PGAPPNAME=interra-fixture-locker",
            container,
            "psql",
            "-X",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            db,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        holder.stdin.write(
            "BEGIN;\nSET LOCAL idle_in_transaction_session_timeout='15s';\n"
            "LOCK TABLE credeals.cre_listings IN ROW EXCLUSIVE MODE;\n"
        )
        holder.stdin.flush()
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            if (
                sql(
                    """
SELECT EXISTS (
  SELECT 1 FROM pg_stat_activity a JOIN pg_locks l USING (pid)
  WHERE a.application_name='interra-fixture-locker' AND a.state='idle in transaction'
    AND l.relation='credeals.cre_listings'::regclass AND l.mode='RowExclusiveLock' AND l.granted
);
""",
                    db,
                ).stdout.strip()
                == "t"
            ):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("disposable Interra overlap lock did not settle")
        overlap = sql(statement, db, check=False)
        assert overlap.returncode != 0 and "could not obtain lock" in overlap.stderr
    finally:
        try:
            _, error = holder.communicate("ROLLBACK;\n", timeout=10)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.communicate(timeout=5)
            raise
        assert holder.returncode == 0, error
    assert table_snapshot(sql, db, tables) == before

    # A post-hold write within the transaction would change protected evidence.
    # The generated receipt must detect it and roll back the whole transaction.
    drift = sql(
        "SET cre_interra_fixture.mutate_held='on';\n" + statement, db, check=False
    )
    assert drift.returncode != 0, drift.stdout
    assert "Interra partial write or protected live rows changed" in drift.stderr
    assert table_snapshot(sql, db, tables) == before

    sql(statement, db)
    assert protected_snapshot() == protected_before
    peers = json.loads(
        sql(
            "SELECT jsonb_object_agg(external_id,title) FROM credeals.cre_listings "
            "WHERE external_id IN ('24002','24003');",
            db,
        ).stdout
    )
    assert peers == {"24002": "Existing peer after", "24003": "New peer"}
    assert (
        sql(
            "SELECT count(*) FROM credeals.cre_listings "
            "WHERE external_id IN ('24002','24003') AND scraped_at IS NULL;",
            db,
        ).stdout.strip()
        == "2"
    )
    proof_query = readback_sql(rows, binding)
    proof = json.loads(sql(proof_query, db).stdout)
    receipt = json.loads(proof["job"]["notes"].split(MARKER)[1])
    assert proof["job"]["artifact_run_key"] == run_key
    assert proof["job"]["status"] == "partial" and proof["job"]["listings_saved"] == 2
    assert proof["job"]["listings_scraped"] == len(rows)
    assert receipt["binding"] == binding and proof["invalid_collisions"] is False
    assert (
        receipt["held"]
        == proof["held"]
        == [
            {
                "external_id": held_id,
                "source_url": contested_url,
                "legacy_id": next(
                    p["id"]
                    for p in protected_before["parents"]
                    if p["external_id"] == legacy_id
                ),
                "legacy_external_id": legacy_id,
            }
        ]
    )
    assert proof["held_witness_sha256"] == receipt["held_witness_sha256"]
    assert proof["disappeared_events"] == 0
    assert {member["external_id"] for member in proof["emitted"]} == {
        existing_peer_id,
        new_peer_id,
    }
    for member, stored in zip(proof["emitted"], receipt["emitted"], strict=True):
        assert {key: member[key] for key in stored} == stored
        assert member["external_id"] == member["native_id"]
        assert member["source_matches"] is True and member["index_matches"] is True
    assert qualify_readback(proof, rows, binding) == {
        **binding,
        "outcome": "exact_commit",
        "staged_count": 3,
        "emitted_count": 2,
        "held_external_ids": [held_id],
    }

    committed = table_snapshot(sql, db, tables)
    plain_replay = ingest.build_sql(
        rows, job(rows), started, set(), artifact_run_key=run_key
    )
    for replay_sql in (statement, plain_replay):
        replay = sql(replay_sql, db, check=False)
        assert replay.returncode != 0, replay.stdout
        assert "already committed" in replay.stderr
        assert table_snapshot(sql, db, tables) == committed
    assert protected_snapshot() == protected_before
    sql(
        "UPDATE credeals.cre_listing_documents SET title='Post-commit drift' "
        f"WHERE listing_id IN (SELECT id FROM credeals.cre_listings WHERE {scope});",
        db,
    )
    changed = json.loads(sql(proof_query, db).stdout)
    assert changed["held"] == proof["held"] and changed["emitted"] == proof["emitted"]
    assert changed["held_witness_sha256"] != receipt["held_witness_sha256"]
    try:
        qualify_readback(changed, rows, binding)
    except ValueError as exc:
        assert "held rows or exact commit binding changed" in str(exc)
    else:
        raise AssertionError("Interra readback accepted drift of a protected child")
    sql("DROP DATABASE " + db + ";")
    return {
        "case": "mixed_identity_hold",
        "emitted": 2,
        "protected_parents": 2,
        "replay_no_write": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proof-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    args.proof_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    owner = uuid.uuid4().hex
    label = "cre4267.owner=" + owner
    logs, checks = [], []
    container = None

    def command(argv, **kwargs):
        return subprocess.run(
            argv,
            capture_output=True,
            check=kwargs.pop("check", False),
            text=True,
            timeout=kwargs.pop("timeout", 30),
            **kwargs,
        )

    image = json.loads(
        command(["docker", "image", "inspect", "postgres:17"], check=True).stdout
    )[0]["Id"]
    try:
        result = command(
            [
                "docker",
                "create",
                "--pull",
                "never",
                "--name",
                "cre4267-pg-" + owner,
                "--label",
                label,
                "--network",
                "none",
                "--cpus",
                "1",
                "--memory",
                "512m",
                "--memory-swap",
                "512m",
                "--pids-limit",
                "128",
                "--tmpfs",
                "/var/lib/postgresql/data:rw,size=256m",
                "--tmpfs",
                "/var/run/postgresql:rw,size=16m",
                "--env",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                image,
            ],
            check=True,
        )
        container = result.stdout.strip()
        assert re.fullmatch(r"[0-9a-f]{64}", container)
        command(["docker", "start", container], check=True)
        obj = json.loads(command(["docker", "inspect", container], check=True).stdout)[
            0
        ]
        assert obj["Id"] == container and obj["Image"] == image
        assert obj["Config"]["Labels"]["cre4267.owner"] == owner
        assert (
            obj["HostConfig"]["NetworkMode"] == "none"
            and not obj["NetworkSettings"]["Ports"]
        )
        assert not obj["Mounts"] and obj["HostConfig"]["Memory"] == 512 * 1024**2
        assert (
            obj["HostConfig"]["NanoCpus"] == 1_000_000_000
            and obj["HostConfig"]["PidsLimit"] == 128
        )
        (args.proof_dir / "fixture.json").write_text(json.dumps(obj))
        for _ in range(30):
            if (
                command(
                    ["docker", "exec", container, "pg_isready", "-U", "postgres"]
                ).returncode
                == 0
            ):
                break
            time.sleep(1)
        else:
            raise AssertionError(
                "private PostgreSQL startup did not settle within 30 seconds"
            )

        def sql(text, db="postgres", check=True, timeout=35):
            result = command(
                [
                    "docker",
                    "exec",
                    "-i",
                    container,
                    "psql",
                    "-X",
                    "-qAt",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "postgres",
                    "-d",
                    db,
                    "-f",
                    "-",
                ],
                input="SET statement_timeout='25s'; SET lock_timeout='2s';\n" + text,
                timeout=timeout,
            )
            logs.append(
                {
                    "database": db,
                    "sql_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "rc": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                }
            )
            if check and result.returncode:
                raise AssertionError(result.stderr)
            return result

        directory = HERE.parent.parent / "sql"
        schema = re.sub(
            r"^\\i (\S+)\s*$",
            lambda m: (directory / m[1]).read_text(),
            (directory / "000_run_all.sql").read_text(),
            flags=re.MULTILINE,
        )
        schema += "\n" + "\n".join(
            [
                "\\set CRE_APPROVE_LISTING_LIFECYCLE 1",
                "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
                "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-4267",
                "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
                (directory / "016_cre_listing_lifecycle.sql").read_text(),
            ]
        )

        def generated(source, external, url, title, additional_external=None):
            row = ingest.to_row(
                {
                    "sourceKey": source,
                    "id": external,
                    "url": url,
                    "canonicalUrl": url,
                    "name": title,
                    "transactionType": "Sale",
                    "contactsDetailed": [{"name": "Synthetic Contact"}],
                    "brochures": [{"url": "https://example.com/synthetic.pdf"}],
                },
                {},
                "2026-10-15T00:00:00Z",
            )
            rows = [row]
            if additional_external is not None:
                rows.append(
                    {
                        **row,
                        "external_id": additional_external,
                        "raw_data": {**row["raw_data"], "id": additional_external},
                    }
                )
            job = [
                {
                    "slug": row["slug"],
                    "discovered": len(rows),
                    "saved": len(rows),
                    "errors": 0,
                    "notes": "synthetic",
                }
            ]
            return ingest.build_sql(rows, job, "2026-10-15T00:00:00Z", set())

        for index, case in enumerate(
            [
                "legacy_collision",
                "null_legacy_id",
                "same_id",
                "new_url",
                "other_source",
                "other_brokerage",
                "deleted_legacy",
                "same_batch_collision",
                "same_batch_other_source",
            ]
        ):
            db = "cre4267_" + owner[:10] + "_" + str(index)
            sql("CREATE DATABASE " + db + ";")
            sql(schema, db, timeout=50)
            source = (
                "hanley"
                if case in {"other_source", "same_batch_other_source"}
                else "interra-realty"
            )
            seed_source = "hanley" if case == "other_brokerage" else source
            url = "https://interrarealty.com/listing/synthetic/"
            seed_id = "12345" if case == "same_id" else "listing/synthetic"
            if not case.startswith("same_batch_"):
                sql(generated(seed_source, seed_id, url, "Before"), db)
            if case == "null_legacy_id":
                sql("UPDATE credeals.cre_listings SET external_id=NULL;", db)
            if case == "deleted_legacy":
                sql("UPDATE credeals.cre_listings SET deleted_at=now();", db)
            tables = sql(
                "SELECT tablename FROM pg_tables WHERE schemaname='credeals' ORDER BY tablename;",
                db,
            ).stdout.splitlines()

            before = table_snapshot(sql, db, tables)
            incoming_url = url + "new/" if case == "new_url" else url
            incoming = generated(
                source,
                "12345",
                incoming_url,
                "After",
                "67890" if case.startswith("same_batch_") else None,
            )
            result = sql(incoming, db, check=False)
            if case in {"legacy_collision", "null_legacy_id", "same_batch_collision"}:
                assert (
                    result.returncode != 0
                    and (
                        "Interra incoming inventory contains conflicting identities"
                        if case == "same_batch_collision"
                        else "Interra identity repair required"
                    )
                    in result.stderr
                ), case
                assert table_snapshot(sql, db, tables) == before, (
                    "partial table mutation: " + case
                )
                checks.append(
                    {"case": case, "all_tables_unchanged": len(tables), "refused": True}
                )
            else:
                assert result.returncode == 0, result.stderr
                observed = json.loads(
                    sql(
                        "SELECT jsonb_build_object('count',count(*),'after',count(*) FILTER(WHERE title='After')) FROM credeals.cre_listings;",
                        db,
                    ).stdout
                )
                assert observed == {
                    "count": 1 if case == "same_id" else 2,
                    "after": 2 if case == "same_batch_other_source" else 1,
                }, (case, observed)
                checks.append({"case": case, "accepted": True, **observed})
            sql("DROP DATABASE " + db + ";")
        checks.append(partial_identity_contract(sql, schema, owner, container))
    finally:
        (args.proof_dir / "transcript.json").write_text(json.dumps(logs, indent=2))
        (args.proof_dir / "checks.json").write_text(json.dumps(checks, indent=2))
        if container:
            obj = json.loads(
                command(["docker", "inspect", container], check=True).stdout
            )[0]
            assert (
                obj["Config"]["Labels"]["cre4267.owner"] == owner
                and obj["Image"] == image
            )
            command(
                ["docker", "stop", "--timeout", "10", container], check=True, timeout=20
            )
            command(["docker", "rm", container], check=True)
            remaining = command(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    "label=" + label,
                    "--format",
                    "{{.ID}}",
                ],
                check=True,
            ).stdout.strip()
            assert not remaining
            (args.proof_dir / "cleanup.json").write_text(
                json.dumps(
                    {"id": container, "owner": owner, "removed_and_absent": True}
                )
            )
    print(json.dumps({"checks": checks, "container_removed_and_absent": True}))


if __name__ == "__main__":
    main()
