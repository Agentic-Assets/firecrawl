"""Exercise real CRE SQL on synthetic histories, never on a configured database."""

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(ROOT), str(ROOT.parent), str(HERE)]

import cre_validate as validator
import limits_and_budgets as limits
from avison import admission
from avison import sql as avison
from run_cbre_dealflow_shortfall_postgres import _LANDING_URL, projection
from run_ingest_text_postgres import OwnedCluster, bootstrap, tool
from source_fields import cbre_dealflow_shortfall_sql as flow

# Values are synthetic workload shapes, not limits on production ingestion.
CASES = {
    "small": [(40, 2500, 2500), (100, 5000, 5000)],
    "large": [(607, 2324, 2340), (1342, 26274, 25866)],
}
FLOW_PEER_ROWS = 60_000
ATTEMPT = "1" * 32
PROFILE = """
LOAD 'auto_explain';
SET auto_explain.log_level='notice';
SET auto_explain.log_format='json';
SET auto_explain.log_nested_statements=on;
SET auto_explain.log_analyze=on;
SET auto_explain.log_buffers=on;
SET auto_explain.log_wal=on;
SET auto_explain.log_timing=off;
SET auto_explain.log_min_duration=0;
SET log_lock_waits=on;
SET ROLE cre_cloud_collector;
"""


def seed(source, owners, indexed):
    """Keep primary and secondary IDs skewed, with multiple keys per owner."""
    if source == "avison":
        slug, prefix, url = (
            "avison-young",
            "",
            "https://www.avisonyoung.us/properties/test-",
        )
        key = "i::text"
        extra = f"""
        UPDATE credeals.cre_listings SET external_id=NULL,
          canonical_url='http://WWW.AVISONYOUNG.US/properties/test-3/?ref=old'
          WHERE external_id='{owners}';
        UPDATE credeals.cre_source_index SET url='{url}6#alias',soft_deleted=true
          WHERE external_id='{indexed}';
        UPDATE credeals.cre_source_index SET url=NULL WHERE external_id='2';
        """
    else:
        slug, prefix, url = "cbre", "dealflow:", _LANDING_URL
        key = "lpad(i::text,64,'0')"
        extra = """
        UPDATE credeals.cre_listings SET raw_data=jsonb_build_object(
          'primary',jsonb_build_object('listingPv',lpad('3',64,'0')),
          'secondary_pass',jsonb_build_object('listingPv',lpad('6',64,'0')))
          WHERE external_id='dealflow:'||lpad('2000',64,'0');
        """
    source_key = "avison-young" if source == "avison" else "cbre-dealflow"
    return f"""
    INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,status,raw_data,transaction_type)
    SELECT b.id,'{prefix}'||pv,'{url}'||pv,'{url}'||pv,'active',
           jsonb_build_object('sourceKey','{source_key}','listingPv',pv),'sale'
    FROM credeals.cre_brokerages b,(SELECT {key} pv FROM generate_series(1,{owners}) i) q
    WHERE b.slug='{slug}';
    INSERT INTO credeals.cre_source_index(brokerage_id,external_id,source_key,url,observation_present)
    SELECT b.id,'{prefix}'||pv,'{source_key}','{url}'||pv,true
    FROM credeals.cre_brokerages b,(SELECT {key} pv FROM generate_series(1,{indexed}) i) q
    WHERE b.slug='{slug}';
    {extra}
    ANALYZE;
    """


def avison_case(count):
    data = {
        "runMeta": {
            "startedAt": "2026-12-15T00:00:01Z",
            "finishedAt": "2026-12-15T00:01:00Z",
        }
    }
    binding = {"generation_id": "bench", "artifact_sha256": "a" * 64, "held_count": 0}
    rows = []
    for i in range(1, count + 1):
        url = f"https://www.avisonyoung.us/properties/test-{i}"
        rows.append(
            {
                "row": {
                    "external_id": str(i),
                    "source_url": url,
                    "canonical_url": url,
                    "transaction_type": "sale",
                    "raw_data": {"sourceKey": "avison-young"},
                },
                "aliases": [url, f"https://test.sharplaunch.com/{i}"],
                "evidence": {
                    "wide": hashlib.shake_256(str(i).encode()).hexdigest(11000)
                },
                **{field: [] for field in avison.CHILDREN},
            }
        )
    # Isolate the SQL boundary. Full upstream admission is tested by the E2E fixture.
    with patch.object(avison, "_payload", return_value=rows):
        write = avison.build_sql(data, binding, ATTEMPT)

    def verify(output):
        result = json.loads(output)
        with patch.object(admission, "stage", return_value=[x["row"] for x in rows]):
            admission.check_result(data, binding, result)
        if result["occupied"] != 1 or sorted(result["receipt"]["held"]) != [
            "2",
            "3",
            "6",
        ]:
            raise ValueError("unexpected Avison partition")
        return result["saved"]

    return write, avison.readback_sql(data, binding, ATTEMPT), verify


def flow_case(count):
    fixture = projection()
    base = fixture["rows"][0]
    fixture["rows"] = []
    for i in range(1, count + 1):
        pv = str(i).zfill(64)
        fixture["rows"].append(
            {
                **base,
                "external_id": "dealflow:" + pv,
                "source_url": _LANDING_URL + pv,
                "raw_data": {**base["raw_data"], "listingPv": pv},
            }
        )
    fixture["binding"]["canonical_count"] = count
    read = flow.exact_readback_sql(fixture, ATTEMPT)

    def verify(output):
        result = flow.qualify_readback([json.loads(output)], fixture)
        if result["held"] != 2 or result["inserted"]:
            raise ValueError("unexpected Deal Flow partition")
        return result["emitted"]

    return (
        flow.build_positive_sql(fixture, ATTEMPT),
        f"SELECT row_to_json(r) FROM ({read}) r;",
        verify,
    )


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


def profile(log, workload, *, readback=False):
    """Keep costs and plan shapes only. Never print statements or staged payloads."""
    phases = {}
    for match in re.finditer(r"NOTICE: +duration: ([\d.]+) ms +plan:\s*", log):
        entry, _ = json.JSONDecoder().raw_decode(log, match.end())
        plan = entry["Plan"]
        query = entry["Query Text"].strip().lower()
        tree = list(nodes(plan))
        if readback:
            name = "readback"
        elif plan["Node Type"] == "LockRows" or "pg_advisory_xact_lock(" in query:
            name = "lock"
        elif query.startswith(
            ("create temp table _avison_before ", "create temp table _flow_partition ")
        ):
            name = "match"
        else:
            name = "other_write"
        stats = phases.setdefault(
            name,
            {
                "ms": 0,
                "hits": 0,
                "reads": 0,
                "wal_bytes": 0,
                "rows": 0,
                "peak_node_kib": 0,
                "work": 0,
                "indexes": set(),
                "nodes": set(),
            },
        )
        stats["ms"] += float(match[1])
        for field, key in (
            ("hits", "Shared Hit Blocks"),
            ("reads", "Shared Read Blocks"),
            ("wal_bytes", "WAL Bytes"),
            ("rows", "Actual Rows"),
        ):
            stats[field] += plan.get(key, 0)
        for node in tree:
            stats["nodes"].add(node["Node Type"])
            if "Index Name" in node:
                stats["indexes"].add(node["Index Name"])
            stats["peak_node_kib"] = max(
                stats["peak_node_kib"], node.get("Peak Memory Usage", 0)
            )
            stats["work"] += node["Actual Loops"] * sum(
                node.get(k, 0)
                for k in (
                    "Actual Rows",
                    "Rows Removed by Filter",
                    "Rows Removed by Join Filter",
                )
            )
    for stats in phases.values():
        stats["indexes"] = sorted(stats["indexes"])
        stats["nodes"] = sorted(stats["nodes"])
    for name in ["readback"] if readback else ["lock", "match", "other_write"]:
        if name not in phases:
            raise ValueError(f"missing {name} plan")
        if name in ("lock", "match", "readback"):
            work_per_row = phases[name]["work"] / workload
            if work_per_row > limits.CRE_DB_BENCH_MAX_MATCH_WORK_PER_ROW:
                raise ValueError(
                    f"{name} plan work per input: {work_per_row:.1f} exceeds "
                    f"{limits.CRE_DB_BENCH_MAX_MATCH_WORK_PER_ROW} ({workload} inputs)"
                )
            phases[name]["work_per_input"] = round(work_per_row, 2)
    return phases


def validation_timings(cluster, args, *, shared_first):
    queries = validator.queries_for_profile()
    probe = "projection_probe"
    with_probe = {
        **queries,
        probe: f"SELECT (to_regclass('{validator.VALIDATION_PROJECTION}') IS NOT NULL)::text AS staged;",
    }
    env = {**cluster.env, "PGOPTIONS": "-c role=cre_cloud_collector"}
    order = ("shared", "fallback") if shared_first else ("fallback", "shared")
    reports, metrics = {}, {}
    with (
        patch.object(validator, "psql_connection_args", return_value=args),
        patch.object(validator, "psql_connection_env", return_value=env),
    ):
        for arm in order:
            # The live transport gate only admits known direct/session URLs.
            # This psql invocation is unconditionally bound to our owned socket.
            with patch.object(
                validator,
                "_supports_shared_validation_projection",
                return_value=arm == "shared",
            ):
                rows, timings, _ = validator.run_queries_with_timings(
                    tool("psql"), None, with_probe
                )
            expected = [{"staged": "true" if arm == "shared" else "false"}]
            if rows.pop(probe, None) != expected:
                raise ValueError(f"{arm} validation used the wrong projection")
            timings.pop(probe, None)
            if rows.keys() != queries.keys() or timings.keys() != queries.keys():
                raise ValueError(f"{arm} validation omitted a query")
            if any(item.get("elapsed_ms") is None for item in timings.values()):
                raise ValueError(f"{arm} validation timing missing")
            reports[arm] = rows
            metrics[arm] = {
                name: value["elapsed_ms"] for name, value in timings.items()
            }
    if reports["shared"] != reports["fallback"]:
        mismatches = [
            name
            for name in queries
            if reports["shared"][name] != reports["fallback"][name]
        ]
        raise ValueError(f"validation drift: {mismatches}")
    return order, metrics


def measure(source, shape, *, shared_first):
    count, owners, indexed = shape
    write, read, verify = (avison_case if source == "avison" else flow_case)(count)
    with OwnedCluster(tool("initdb"), tool("pg_ctl"), port=55394) as cluster:
        args = ["-h", str(cluster.root), "-p", str(cluster.port), "-d", "fixture"]

        def run(query, db="fixture"):
            start = time.monotonic()
            result = subprocess.run(
                [tool("psql"), "-XqAt", *args[:-1], db, "-v", "ON_ERROR_STOP=1"],
                input=query,
                text=True,
                capture_output=True,
                check=False,
                env=cluster.env,
                timeout=limits.CRE_DB_BENCH_TIMEOUT_SECONDS,
            )
            if result.returncode:
                raise RuntimeError(result.stderr[-700:])
            return (
                result.stdout.strip(),
                result.stderr,
                round(1000 * (time.monotonic() - start), 2),
            )

        run(
            "CREATE DATABASE fixture TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'",
            "postgres",
        )
        bootstrap(run)
        migration = (ROOT.parent / "sql/022_cre_cloud_collector.sql").read_text()
        run(migration.replace("ON DATABASE postgres", "ON DATABASE fixture"))
        run("REVOKE TEMPORARY ON DATABASE fixture FROM PUBLIC;")
        # Unrelated keys are not inputs to the match budget. A single-broker
        # fixture cannot expose plans that expand the entire database first.
        peers = FLOW_PEER_ROWS if source == "flow" and shape == CASES["small"][1] else 0
        if peers:
            run(seed("avison", peers, peers))
        run(seed(source, owners, indexed))
        _, log, write_ms = run(PROFILE + write)
        output, second, read_ms = run(PROFILE + read)
        saved = verify(output)
        stats = profile(log, sum(shape)) | profile(second, sum(shape), readback=True)
        if source == "flow":
            held = run("""SELECT json_agg(m->>'external_id' ORDER BY m->>'external_id')
                FROM credeals.cre_scrape_jobs j CROSS JOIN LATERAL jsonb_array_elements(j.notes::jsonb->'members') m
                WHERE m->>'listing_id' IS NULL;""")[0]
            if json.loads(held) != ["dealflow:" + str(i).zfill(64) for i in (3, 6)]:
                raise ValueError("wrong held IDs in Deal Flow receipt")
        validation_order, validation_ms = validation_timings(
            cluster, args, shared_first=shared_first
        )
        return {
            "source": source,
            "offers": count,
            "owners": owners,
            "index": indexed,
            "unrelated_rows_per_table": peers,
            "saved": saved,
            "held": count - saved,
            "write_client_ms": write_ms,
            "read_client_ms": read_ms,
            "server": stats,
            "logged_lock_waits": len(
                re.findall(
                    r"still waiting for .*lock",
                    (cluster.root / "log").read_text(),
                    re.IGNORECASE,
                )
            ),
            "validation_order": validation_order,
            "fallback_validation_client_ms": validation_ms["fallback"],
            "validation_client_ms": validation_ms["shared"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute-disposable-fixture", action="store_true", required=True
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=limits.CRE_DB_BENCH_REPEATS,
        choices=range(1, 1 + limits.CRE_DB_BENCH_MAX_REPEATS),
    )
    args = parser.parse_args()
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        revision += "-dirty"
    version = subprocess.check_output([tool("pg_ctl"), "--version"], text=True).strip()
    for trial in range(args.repeats):
        for size, shapes in CASES.items():
            for offset, (source, shape) in enumerate(
                zip(("avison", "flow"), shapes, strict=True)
            ):
                result = measure(source, shape, shared_first=(trial + offset) % 2 == 0)
                print(
                    json.dumps(
                        {
                            "trial": trial + 1,
                            "revision": revision,
                            "pg": version,
                            "size": size,
                            "host": platform.system() + "-" + platform.machine(),
                            **result,
                        }
                    ),
                    flush=True,
                )


if __name__ == "__main__":
    main()
