"""Exercise Deal Flow positive-only SQL against disposable PostgreSQL."""
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from cre_ingest import build_sql, sql_lit, to_row  # noqa: E402
from source_fields.cbre_dealflow_shortfall import SCOPE, SOURCE, _LANDING_URL  # noqa: E402
from source_fields.cbre_dealflow_shortfall_sql import (  # noqa: E402
    HISTORY, build_positive_sql, exact_readback_sql, qualify_readback,
)


def run(*args, text=None, check=True):
    return subprocess.run(args, input=text, text=True, capture_output=True, check=check, timeout=120)


def projection():
    members = []
    for label in "ABCDEFG":
        pv = label * 64
        members.append({"external_id": "dealflow:" + pv, "source_url": _LANDING_URL + pv,
                        "title": "observed " + label, "address": "observed address " + label,
                        "transaction_type": "sale_or_lease" if label == "B" else "sale",
                        "city": "Synthetic City", "state": "FL", "zip": "00000", "property_type": "office",
                        "raw_data": {"listingPv": pv, "name": "observed " + label, "contactsDetailed": [{"name": label}],
                                     "cbreDealflowCard": {"status": "Available"},
                                     "cbreDealflowDetail": {"status": "Available" if label != "F" else "Under Contract"}}})
    members[-1]["raw_data"]["detailUnavailable"] = {"reason": "detail_request_failed", "publicCardObserved": True}
    members[-1]["raw_data"].pop("cbreDealflowDetail")
    return {"binding": {"schema": SCOPE,"source_key": SOURCE,"generation_id": "test-generation",
                        "canonical_count": len(members), "provisional_count": 2, "whole_source_coverage": False,
                        "started_at": "2026-12-07T15:00:00Z", "finished_at": "2026-12-07T15:06:00Z"}, "rows": members}


def main():
    name = "dealflow-shortfall-test-" + uuid.uuid4().hex[:12]
    owned = False

    def sql(query, *, check=True):
        result = run("docker", "exec", "-i", name, "psql", "-U", "postgres", "-X", "-q", "-tA",
                     "-v", "ON_ERROR_STOP=1", text=query, check=False)
        if check and result.returncode:
            raise RuntimeError(result.stderr)
        return result.stdout.strip() if check else result

    try:
        run("docker", "run", "-d", "--rm", "--name", name, "--network=none", "--pull=never",
            "--cpus=0.5", "--memory=512m", "--pids-limit=128", "--tmpfs", "/var/lib/postgresql/data:rw,size=256m",
            "-e", "POSTGRES_PASSWORD=synthetic-only", "postgres:17")
        owned = True
        for _ in range(100):
            logs = run("docker", "logs", name, check=False)
            if (logs.stdout + logs.stderr).count("database system is ready to accept connections") >= 2:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("disposable PostgreSQL did not start")
        directory = HERE.parent.parent / "sql"
        master = (directory / "000_run_all.sql").read_text()
        master = re.sub(r"^\\i (\S+)\s*$", lambda m: (directory / m[1]).read_text(), master, flags=re.MULTILINE)
        sql(master + "\n" + "\n".join([
            "\\set CRE_APPROVE_LISTING_LIFECYCLE 1", "\\set CRE_LISTING_LIFECYCLE_OPERATOR cayman",
            "\\set CRE_LISTING_LIFECYCLE_APPROVAL_REF AGENTIC-5303",
            "\\set CRE_LISTING_LIFECYCLE_CONFIRM 'APPLY 016_cre_listing_lifecycle'",
            (directory / "016_cre_listing_lifecycle.sql").read_text()]))
        pr = projection()
        a, b, c, d, e, f, g = pr["rows"]
        for prior in (a, b):
            prior["zip"] = "33125"
            prior["raw_data"].update(postalCode="33125", state="FL", country="US")
        native_insert = {
            **e["raw_data"], "sourceKey": SOURCE, "id": e["raw_data"]["listingPv"],
            "url": e["source_url"], "canonicalUrl": e["source_url"], "transactionMode": "sale",
            "transactionType": "Investment Sale", "street": e["address"], "city": "Miami",
            "state": "FL", "postalCode": "33125", "country": "US", "latitude": 25.7838,
            "longitude": -80.2363, "county": "Other provider county",
        }
        stamp = pr["binding"]["finished_at"]
        e.update(to_row(native_insert, {}, stamp), county="Other staged county", cbsa_code="00000",
                 cbsa_name="Other staged CBSA", geo_source="source")
        prior_rows = ((a, "prior title", False), (b, None, False), (c, "retired", True), (d, "alias", False),
                      (g, "detail failed", False))
        for row, title, retired in prior_rows:
            title_sql = "NULL" if title is None else sql_lit(title)
            sql(f"""INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,canonical_url,title,raw_data,deleted_at)
SELECT id,{sql_lit(row['external_id'])},{sql_lit(row['source_url'])},{sql_lit(row['source_url'])},{title_sql},
 '{{"prior":"retained"}}'::jsonb,{"now()" if retired else "NULL"} FROM credeals.cre_brokerages WHERE slug='cbre';""")
        sql(f"""INSERT INTO credeals.cre_listings(brokerage_id,external_id,source_url,raw_data,deleted_at)
SELECT id,'dealflow:historic-alias',{sql_lit(d['source_url'].replace('landing.aspx', 'brochure.aspx'))},'{{}}',now()
FROM credeals.cre_brokerages WHERE slug='cbre';
INSERT INTO credeals.cre_source_index(brokerage_id,external_id,url,source_key,soft_deleted,observation_present)
SELECT id,index_id,url,'{SOURCE}',false,true FROM credeals.cre_brokerages CROSS JOIN
 (VALUES ({sql_lit(a['external_id'])},{sql_lit(a['source_url'])}),
 ('dealflow:card:pv:' || repeat('A',64),{sql_lit(a['source_url'])}),
 ('dealflow:card:absent','https://www.cbredealflow.com/absent'),
 ('dealflow:scope:inventory-only-watermark','https://www.cbredealflow.com/')) AS i(index_id,url) WHERE slug='cbre';
INSERT INTO credeals.cre_listing_documents(listing_id,url) SELECT id,'https://example.test/prior.pdf'
FROM credeals.cre_listings WHERE external_id={sql_lit(a['external_id'])};
INSERT INTO credeals.cre_listing_contacts(listing_id,name) SELECT id,'Prior contact'
FROM credeals.cre_listings WHERE external_id={sql_lit(a['external_id'])};
INSERT INTO credeals.cre_listing_images(listing_id,url) SELECT id,'https://example.test/prior.png'
FROM credeals.cre_listings WHERE external_id={sql_lit(a['external_id'])};
UPDATE credeals.cre_listings SET county='Prior county',cbsa_code='00001',
  cbsa_name='Prior market',geo_source='source' WHERE external_id={sql_lit(a['external_id'])};
""")
        geo_columns = "jsonb_build_array(county,cbsa_code,cbsa_name,geo_source,lat,lng)"
        inserted_geo = f"SELECT {geo_columns} FROM credeals.cre_listings WHERE external_id={sql_lit(e['external_id'])};"
        existing_geo = f"""SELECT jsonb_agg({geo_columns} ORDER BY external_id) FROM credeals.cre_listings
WHERE external_id IN ({sql_lit(a['external_id'])},{sql_lit(b['external_id'])});"""
        prior_geo = sql(existing_geo)
        assert json.loads(prior_geo) == [["Prior county", "00001", "Prior market", "source", None, None], [None] * 6]
        child_snapshot = """SELECT jsonb_build_array(to_jsonb(d),to_jsonb(c),to_jsonb(i))
FROM credeals.cre_listing_documents d JOIN credeals.cre_listing_contacts c USING (listing_id)
JOIN credeals.cre_listing_images i USING (listing_id);"""
        prior_children = sql(child_snapshot)
        index_snapshot = "SELECT jsonb_agg(to_jsonb(s) ORDER BY external_id) FROM credeals.cre_source_index s;"
        untouched = "SELECT jsonb_agg(to_jsonb(l) ORDER BY external_id) FROM credeals.cre_listings l WHERE title IN ('retired','alias','detail failed') OR external_id='dealflow:historic-alias';"
        before_idx, before_held = sql(index_snapshot), sql(untouched)
        attempt = uuid.uuid4().hex
        write = build_positive_sql(pr, attempt)
        # One historical record can conflict with multiple offers through
        # different keys. Also keep retired index URLs in the conflict set.
        probe = """
UPDATE credeals.cre_listings
SET raw_data=jsonb_build_object('primary',jsonb_build_object('listingPv',repeat('B',64)),
                               'secondary_pass',jsonb_build_object('listingPv',repeat('E',64)))
WHERE external_id='dealflow:historic-alias';
"""
        index_probe = f"""
INSERT INTO credeals.cre_source_index(brokerage_id,external_id,url,source_key,soft_deleted)
SELECT id,'historic-index','https://example.test/?other=1&pv=' || repeat('E',64) || '#old','{SOURCE}',true
FROM credeals.cre_brokerages WHERE slug='cbre';
"""
        for seed, expected in ((probe, "A"), (index_probe, "AB")):
            trial = write.replace("COMMIT;", """
SELECT string_agg(right(external_id,1),'' ORDER BY external_id)
FROM _flow_partition WHERE listing_id IS NOT NULL;
ROLLBACK;""")
            assert sql(trial.replace("BEGIN;", "BEGIN;"+seed, 1)) == expected
        for overrides, expected in (
            ({"state": "NY"}, [None] * 6),
            ({"state": "Ontario"}, [None] * 6),
            ({"country": "CA"}, [None] * 6),
            ({"postalCode": None}, [None] * 6),
            ({"postalCode": "33125A"}, [None] * 6),
            ({"postalCode": "32008"}, ["Lafayette County, FL", None, None, "crosswalk_zip", None, None]),
        ):
            variant_row = to_row({**native_insert, **overrides}, {}, stamp)
            variant = {**pr, "rows": [a, b, c, d, variant_row, f, g]}
            trial = build_positive_sql(variant, attempt).replace("COMMIT;", inserted_geo + "\nROLLBACK;")
            assert json.loads(sql(trial)) == expected, overrides
        sql(write)
        result = sql(exact_readback_sql(pr, attempt))
        fields = ("jobs", "expected", "accounted", "emitted", "mismatches", "unknown", "sale", "lease", "both",
                  "inserted", "attempted_job", "generation_rows")
        outcomes = qualify_readback([dict(zip(fields, result.split("|"), strict=True))], pr)
        assert outcomes == {"expected": 7, "emitted": 3, "held": 4, "sale": 3, "lease": 1, "both": 1,
                            "inserted": 1, "whole_source_coverage": False}, outcomes
        assert sql(index_snapshot) == before_idx
        assert sql(untouched) == before_held
        assert sql(existing_geo) == prior_geo
        assert json.loads(sql(inserted_geo)) == [
            "Miami-Dade County, FL", "33100", "Miami-Fort Lauderdale-West Palm Beach, FL", "crosswalk_zip", None, None,
        ]
        damaged_geo = sql(f"BEGIN; UPDATE credeals.cre_listings SET county=NULL "
                          f"WHERE external_id={sql_lit(e['external_id'])}; {exact_readback_sql(pr, attempt)}; ROLLBACK;")
        assert dict(zip(fields, damaged_geo.split("|"), strict=True))["mismatches"] == "1"
        assert prior_children and sql(child_snapshot) == prior_children
        assert sql("SELECT count(*) FROM credeals.cre_listing_events") == "0"
        assert sql("SELECT count(*) FROM credeals.cre_listings") == "7"
        assert sql(f"SELECT status || '|' || transaction_type FROM credeals.cre_listings WHERE external_id={sql_lit(e['external_id'])}") == "active|sale"
        assert sql(f"SELECT count(*) FROM credeals.cre_listings WHERE external_id={sql_lit(f['external_id'])}") == "0"
        assert sql(f"SELECT title||'|'||address||'|'||(raw_data->>'prior') FROM credeals.cre_listings WHERE external_id={sql_lit(a['external_id'])}") == "prior title|observed address A|retained"
        assert sql(f"SELECT title FROM credeals.cre_listings WHERE external_id={sql_lit(b['external_id'])}") == "observed B"
        held_id = sql_lit(g["external_id"])
        generation = sql_lit(pr["binding"]["generation_id"])
        unexpected_write = sql(f"BEGIN; UPDATE credeals.cre_listings SET raw_data=raw_data || jsonb_build_object("
                               f"'{HISTORY}',jsonb_build_object({generation},'{{}}'::jsonb)) "
                               f"WHERE external_id={held_id}; {exact_readback_sql(pr, attempt)}; ROLLBACK;")
        try:
            qualify_readback([dict(zip(fields, unexpected_write.split("|"), strict=True))], pr)
        except ValueError:
            pass
        else:
            raise AssertionError("readback accepted generation evidence on a held detail")
        assert sql(untouched) == before_held
        replay = sql(write, check=False)
        assert replay.returncode and "duplicate key" in replay.stderr
        assert sql(exact_readback_sql(pr, attempt)) == result
        full = {"sourceKey": SOURCE, "transactionMode": "sale", "id": "A" * 64,
                "url": a["source_url"], "canonicalUrl": a["source_url"], "name": "normal full update",
                "transactionType": "Investment Sale", "preserveChildCollections": True}
        full_job = [{"slug": "cbre", "discovered": 1, "saved": 1, "errors": 0, "notes": "synthetic full"}]
        stamp = "2026-12-07T16:05:00Z"
        sql(build_sql([to_row(full, {}, stamp)], full_job, stamp, set()))
        assert sql(exact_readback_sql(pr, attempt)) == result
        fake = {**full, HISTORY: {"foreign": True}}
        reserved = sql(build_sql([to_row(fake, {}, stamp)], full_job, stamp, set()), check=False)
        assert reserved.returncode and "shortfall evidence key collision" in reserved.stderr
        assert sql(exact_readback_sql(pr, attempt)) == result
        sql(f"UPDATE credeals.cre_listings SET raw_data=raw_data-'{HISTORY}' WHERE external_id={sql_lit(a['external_id'])}")
        damaged = sql(exact_readback_sql(pr, attempt))
        try:
            qualify_readback([dict(zip(fields, damaged.split("|"), strict=True))], pr)
        except ValueError:
            pass
        else:
            raise AssertionError("readback accepted missing exact raw evidence")
        empty = {"binding":{**pr["binding"],"canonical_count":1},"rows":[f]}
        empty_attempt = uuid.uuid4().hex
        refusal = sql(build_positive_sql(empty, empty_attempt), check=False)
        assert refusal.returncode and "no safely qualified canonical" in refusal.stderr
        assert sql("SELECT count(*) FROM credeals.cre_scrape_jobs WHERE status='partial'") == "1"
        # Read-only fencing SQL may not create a writable transaction or consume
        # the advisory result as a second TSV relation.
        from cre_ingest import lifecycle_transaction_lock_sql
        zero = sql("BEGIN READ ONLY; DO $$ BEGIN " + lifecycle_transaction_lock_sql().replace("SELECT ", "PERFORM ", 1)
                   + " END $$; " + exact_readback_sql({**empty, "binding": {**empty["binding"], "generation_id": "other-generation"}}, empty_attempt)
                   + "; ROLLBACK;")
        assert zero.split("|")[-2:] == ["0", "0"]
        print(json.dumps({"positive_saved":3,"new_active":1,"held":4,"provisional_unchanged":True,
                          "insert_geo_verified":True,"existing_geo_unchanged":True,
                          "failed_detail_unchanged":True,
                          "retired_unchanged":True,"replay_refused":True,"damaged_readback_refused":True}))
    finally:
        if owned:
            run("docker", "stop", name, check=False)


if __name__ == "__main__":
    main()
