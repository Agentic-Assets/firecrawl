"""Exact Interra legacy-URL holds for the existing additive transaction."""

import json
import re
from urllib.parse import urlsplit
from uuid import uuid5

SOURCE = "interra-realty"
SCHEMA = "interra-identity-partial-v1"
MARKER = "\nCRE_INTERRA_IDENTITY_PARTIAL_V1:"
MAX_MEMBERS = 1000  # Official Interra inventory page cap.
MAX_URL_BYTES = 2048
MAX_WITNESS_ROWS = 4096
MAX_NOTES_BYTES = 8 * 1024 * 1024
CHILD_TABLES = ("contacts", "documents", "images", "links", "media")


def _job_identity(binding):
    from cre_ingest import _RUN_UUID_NAMESPACE, artifact_run_identity_from_digests

    widths = {
        "artifact_sha256": 64,
        "database_target_sha256": 64,
        "attempt_id": 32,
        "producer_sha": 40,
    }
    if (not isinstance(binding, dict)
            or set(binding) != {"schema", "generation_id", *widths}
            or binding["schema"] != SCHEMA
            or not isinstance(binding["generation_id"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", binding["generation_id"])
            or any(not isinstance(binding[key], str)
                   or not re.fullmatch(rf"[a-f0-9]{{{width}}}", binding[key])
                   for key, width in widths.items())):
        raise ValueError("Interra partial binding is invalid")
    key, _ = artifact_run_identity_from_digests([binding["artifact_sha256"]])
    return key, str(uuid5(_RUN_UUID_NAMESPACE, f"{key}:{SOURCE}"))


def _expected_values(rows):
    from cre_ingest import sql_lit

    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_MEMBERS:
        raise ValueError("Interra partial cohort is outside its inventory bound")
    seen_ids, seen_urls = set(), set()
    values = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Interra partial cohort member is not an object")
        external_id, url = row.get("external_id"), row.get("source_url")
        if (not isinstance(external_id, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", external_id)
                or int(external_id) > 9007199254740991
                or not isinstance(url, str) or len(url.encode()) > MAX_URL_BYTES
                or not url.startswith("https://interrarealty.com/listing/")
                or any(ord(char) < 32 or ord(char) == 127 for char in url)
                or row.get("slug", SOURCE) != SOURCE
                or external_id in seen_ids or url in seen_urls):
            raise ValueError("Interra partial cohort has an invalid or ambiguous member")
        parsed = urlsplit(url)
        if parsed.netloc != "interrarealty.com" or not parsed.path.startswith("/listing/"):
            raise ValueError("Interra partial URL differs from its official source scope")
        seen_ids.add(external_id)
        seen_urls.add(url)
        values.append(f"({sql_lit(external_id)},{sql_lit(url)})")
    return "VALUES " + ",".join(values)


def _collisions_sql(expected):
    return f"""
SELECT t.brokerage_id, e.external_id, e.source_url, t.id AS legacy_id,
       CASE WHEN octet_length(t.external_id) <= {MAX_URL_BYTES} THEN t.external_id END AS legacy_external_id
FROM {expected} e
JOIN credeals.cre_brokerages b ON b.slug='{SOURCE}'
JOIN credeals.cre_listings t ON t.brokerage_id=b.id AND t.source_url=e.source_url
WHERE t.deleted_at IS NULL AND t.external_id IS DISTINCT FROM e.external_id
LIMIT {MAX_MEMBERS + 1}
"""


def _invalid_collisions(relation):
    return f"""
 (SELECT count(*) FROM {relation}) > {MAX_MEMBERS}
 OR EXISTS (SELECT 1 FROM {relation}
       WHERE legacy_external_id IS NULL
          OR legacy_external_id !~ '^listing/[^/?#]+/?$'
          OR legacy_external_id ~ '[[:cntrl:]]')
 OR EXISTS (SELECT 1 FROM {relation} GROUP BY external_id HAVING count(*) <> 1)
"""


def _witness_sql(held):
    """Hash a bounded set of row versions, without reading held text or JSON."""
    children = "\nUNION ALL\n".join(
        f"""SELECT p.ordinal, '{child}', c.id, c.tableoid, c.xmin::text, c.ctid::text
       FROM parents p JOIN credeals.cre_listing_{child} c ON c.listing_id=p.id"""
        for child in CHILD_TABLES
    )
    return f"""
WITH protected_keys AS (
  SELECT h.brokerage_id,h.external_id FROM {held} h
  UNION
  SELECT h.brokerage_id,h.legacy_external_id FROM {held} h
), targets AS MATERIALIZED (
  SELECT brokerage_id,external_id,
         row_number() OVER (ORDER BY brokerage_id, external_id COLLATE "C") AS ordinal
  FROM protected_keys
), parents AS MATERIALIZED (
  SELECT t.ordinal,l.id,l.tableoid,l.xmin::text AS revision,l.ctid::text AS location
  FROM targets t LEFT JOIN credeals.cre_listings l USING (brokerage_id,external_id)
), versions (ordinal,kind,row_id,relation,revision,location) AS MATERIALIZED (
  SELECT *
  FROM (
    SELECT ordinal,'listing',id,tableoid,revision,location FROM parents
    UNION ALL
    SELECT t.ordinal,'source_index',si.id,si.tableoid,si.xmin::text,si.ctid::text
    FROM targets t LEFT JOIN credeals.cre_source_index si USING (brokerage_id,external_id)
    UNION ALL
    {children}
  ) AS versions_unbounded
  LIMIT {MAX_WITNESS_ROWS + 1}
)
SELECT CASE WHEN count(*) <= {MAX_WITNESS_ROWS}
            THEN encode(sha256(convert_to(COALESCE(jsonb_agg(jsonb_build_array(
                   ordinal,kind,row_id,relation,pg_relation_filenode(relation::regclass),
                   revision,location) ORDER BY ordinal,kind COLLATE "C",row_id),'[]'::jsonb)::text,
                   'UTF8')),'hex') END AS digest
FROM versions
"""


def replay_guard_sql(binding=None):
    """Refuse an artifact with a committed partial receipt before any write."""
    from cre_ingest import sql_lit

    marker = sql_lit(MARKER)
    if binding is not None:
        _job_identity(binding)
    prior = "true" if binding is not None else f"position({marker} in COALESCE(j.notes,'')) > 0"
    return f"""
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _jobmeta jm WHERE jm.slug='{SOURCE}'
            AND position({marker} in COALESCE(jm.notes,'')) > 0) THEN
   RAISE EXCEPTION 'Interra job contains a reserved partial marker';
 END IF;
 IF EXISTS (
   SELECT 1 FROM _jobmeta jm
   JOIN credeals.cre_brokerages b ON b.slug=jm.slug
   JOIN credeals.cre_scrape_jobs j
     ON j.id=jm.job_id OR (j.brokerage_id=b.id AND j.artifact_run_key=jm.artifact_run_key)
   WHERE jm.slug='{SOURCE}' AND {prior}
 ) THEN
   RAISE EXCEPTION 'Interra checkpoint artifact already committed; reconcile by exact readback';
 END IF;
END $$;
"""


def build_guard_sql(rows, binding):
    """Filter the proved held subset before the ordinary writer sees its rows."""
    from cre_ingest import sql_lit

    key, job = map(sql_lit, _job_identity(binding))
    generation = sql_lit(binding["generation_id"])
    values = _expected_values(rows)
    return f"""
CREATE TEMP TABLE _interra_partial_expected ON COMMIT DROP AS
SELECT * FROM ({values}) AS members(external_id,source_url);
DO $$ BEGIN
 IF current_setting('transaction_isolation') <> 'read committed' THEN
   RAISE EXCEPTION 'Interra checkpoint requires read committed isolation';
 END IF;
 IF (SELECT count(*) FROM _jobmeta) <> 1 OR NOT EXISTS (
    SELECT 1 FROM _jobmeta m JOIN credeals.cre_brokerages b ON b.slug=m.slug
      JOIN credeals.cre_scrape_jobs j ON j.id=m.job_id AND j.brokerage_id=b.id
    WHERE m.slug='{SOURCE}' AND m.job_id={job}::uuid AND m.artifact_run_key={key}
      AND j.artifact_run_key={key}
      AND j.xmin::text::numeric=mod(pg_current_xact_id()::text::numeric,4294967296)
 ) THEN
   RAISE EXCEPTION 'Interra checkpoint job is not owned by this transaction';
 END IF;
 IF (SELECT count(*) FROM _src) <> {len(rows)}
 OR EXISTS (SELECT 1 FROM _src s JOIN credeals.cre_brokerages b ON b.id=s.brokerage_id
   WHERE s.slug IS DISTINCT FROM '{SOURCE}' OR b.slug IS DISTINCT FROM '{SOURCE}'
      OR s.raw_data->>'sourceKey' IS DISTINCT FROM '{SOURCE}'
      OR s.raw_data->>'id' IS DISTINCT FROM s.external_id
      OR s.raw_data#>>'{{freshnessProvenance,generationId}}' IS DISTINCT FROM {generation}
      OR s.status IS NOT NULL)
 OR EXISTS (SELECT external_id,source_url FROM _interra_partial_expected
            EXCEPT SELECT external_id,source_url FROM _src)
 OR EXISTS (SELECT external_id,source_url FROM _src
            EXCEPT SELECT external_id,source_url FROM _interra_partial_expected) THEN
   RAISE EXCEPTION 'Interra checkpoint staged cohort differs from the sealed inventory';
 END IF;
END $$;
CREATE TEMP VIEW _interra_partial_current AS
{_collisions_sql("_interra_partial_expected")};
CREATE TEMP TABLE _interra_partial_held ON COMMIT DROP AS
SELECT * FROM _interra_partial_current WITH NO DATA;
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _interra_partial_current) THEN
   -- Prevent uncoordinated parent/index changes, including a new URL collision.
   LOCK TABLE credeals.cre_source_index, credeals.cre_listings
     IN SHARE ROW EXCLUSIVE MODE NOWAIT;
   INSERT INTO _interra_partial_held SELECT * FROM _interra_partial_current;
   IF {_invalid_collisions("_interra_partial_held")} THEN
     RAISE EXCEPTION 'Interra partial contains an unknown or ambiguous URL collision';
   END IF;
   IF (SELECT count(*) FROM _interra_partial_held) = {len(rows)} THEN
     RAISE EXCEPTION 'Interra checkpoint has no eligible peers';
   END IF;
   -- A held parent lock also protects its children from new FK references.
   PERFORM l.id FROM credeals.cre_listings l
   WHERE EXISTS (
     SELECT 1 FROM _interra_partial_held h WHERE l.brokerage_id=h.brokerage_id
        AND (l.id=h.legacy_id OR l.external_id=h.external_id)
   ) ORDER BY l.id FOR UPDATE OF l NOWAIT;
 END IF;
END $$;
CREATE TEMP VIEW _interra_partial_witness_now AS
{_witness_sql("_interra_partial_held")};
CREATE TEMP TABLE _interra_partial_witness ON COMMIT DROP AS
SELECT digest FROM _interra_partial_witness_now;
DO $$ BEGIN
 IF (SELECT digest FROM _interra_partial_witness) IS NULL THEN
   RAISE EXCEPTION 'Interra partial held witness exceeded its bound';
 END IF;
END $$;
DELETE FROM _src s USING _interra_partial_held h
WHERE s.brokerage_id=h.brokerage_id AND s.external_id=h.external_id;
"""


def _held_json(relation):
    return f"""COALESCE((SELECT jsonb_agg(jsonb_build_object(
           'external_id',external_id,'source_url',source_url,'legacy_id',legacy_id,
           'legacy_external_id',legacy_external_id) ORDER BY external_id COLLATE "C")
         FROM {relation}),'[]'::jsonb)"""


def build_receipt_sql(binding):
    """Prove protected rows and exact emitted IDs before publishing a receipt."""
    from cre_ingest import sql_lit

    _key, job = map(sql_lit, _job_identity(binding))
    bound = sql_lit(json.dumps(binding, sort_keys=True, separators=(",", ":")))
    marker = sql_lit(MARKER)
    return f"""
DO $$ DECLARE changed_count bigint; BEGIN
 IF NOT EXISTS (SELECT 1 FROM _interra_partial_held) THEN RETURN; END IF;
 IF (SELECT digest FROM _interra_partial_witness)
      IS DISTINCT FROM (SELECT digest FROM _interra_partial_witness_now)
 OR EXISTS (SELECT 1 FROM credeals.cre_listing_events
             WHERE scrape_job_id={job}::uuid AND event_type='disappeared')
 OR EXISTS (SELECT brokerage_id,external_id FROM _src
            EXCEPT SELECT brokerage_id,external_id FROM _up)
 OR EXISTS (SELECT brokerage_id,external_id FROM _up
            EXCEPT SELECT brokerage_id,external_id FROM _src)
 OR (SELECT count(*) FROM _up) <> (SELECT count(*) FROM _src)
 OR EXISTS (
    SELECT 1 FROM _src s JOIN credeals.cre_listings t
      ON t.brokerage_id=s.brokerage_id AND t.source_url=s.source_url
       AND t.external_id IS DISTINCT FROM s.external_id AND t.deleted_at IS NULL
 ) THEN
   RAISE EXCEPTION 'Interra partial write or protected live rows changed';
 END IF;
 UPDATE credeals.cre_scrape_jobs j
 SET status='partial',listings_saved=(SELECT count(*) FROM _src),
     notes=COALESCE(j.notes,'') || {marker} ||
       jsonb_build_object(
         'binding',{bound}::jsonb,
         'held',{_held_json("_interra_partial_held")},
         'held_witness_sha256',(SELECT digest FROM _interra_partial_witness),
         'witness_xid',pg_current_xact_id()::text,
         'emitted',(SELECT jsonb_agg(jsonb_build_object(
             'external_id',s.external_id,'source_url',s.source_url,'listing_id',u.id)
             ORDER BY s.external_id COLLATE "C")
           FROM _src s JOIN _up u USING (brokerage_id,external_id))
       )::text
 WHERE j.id={job}::uuid AND position({marker} in COALESCE(j.notes,'')) = 0;
 GET DIAGNOSTICS changed_count=ROW_COUNT;
 IF changed_count <> 1 THEN
   RAISE EXCEPTION 'Interra partial job receipt did not settle';
 END IF;
END $$;
DROP VIEW _interra_partial_witness_now, _interra_partial_current;
"""


def readback_sql(rows, binding):
    """Produce a single target-local snapshot for independent qualification."""
    from cre_ingest import sql_lit
    from cre_validate import FRESHNESS_PAYLOAD_SQL, PIN_STRING_LITERALS

    key, job = map(sql_lit, _job_identity(binding))
    generation = sql_lit(binding["generation_id"])
    return f"""
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
{PIN_STRING_LITERALS}
SET LOCAL statement_timeout='35s';
WITH expected(external_id,source_url) AS MATERIALIZED ({_expected_values(rows)}),
held AS MATERIALIZED ({_collisions_sql("expected")}),
witness AS ({_witness_sql("held")}),
generation AS MATERIALIZED (
  SELECT CASE WHEN octet_length(l.external_id)<=16 THEN l.external_id END AS external_id,
         CASE WHEN octet_length(l.source_url)<={MAX_URL_BYTES} THEN l.source_url END AS source_url,
         l.id AS listing_id,l.transaction_type,
         CASE WHEN octet_length(p.payload->>'id')<=16 THEN p.payload->>'id' END AS native_id,
         p.payload->>'sourceKey'='{SOURCE}' AS source_matches,
         si.source_key='{SOURCE}' AND si.url=l.source_url AND si.observation_present IS TRUE
           AND si.soft_deleted IS FALSE
           AND si.last_enumerated_at=(p.payload->>'inventoryObservedAt')::timestamptz AS index_matches
  FROM credeals.cre_listings l
  JOIN credeals.cre_brokerages b ON b.id=l.brokerage_id AND b.slug='{SOURCE}'
  CROSS JOIN LATERAL (SELECT l.raw_data #> '{{}}'::text[] AS raw_data OFFSET 0) decoded
  CROSS JOIN LATERAL (SELECT {FRESHNESS_PAYLOAD_SQL} AS payload OFFSET 0) p
  LEFT JOIN credeals.cre_source_index si USING (brokerage_id,external_id)
  WHERE l.deleted_at IS NULL AND p.payload#>>'{{freshnessProvenance,generationId}}'={generation}
  LIMIT {MAX_MEMBERS + 1}
), job AS (
  SELECT j.id AS job_id,j.artifact_run_key,j.status,j.listings_saved,j.listings_scraped,
    CASE WHEN octet_length(COALESCE(j.notes,''))<={MAX_NOTES_BYTES} THEN COALESCE(j.notes,'') END AS notes
  FROM credeals.cre_scrape_jobs j
  JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id AND b.slug='{SOURCE}'
  WHERE j.id={job}::uuid AND j.artifact_run_key={key}
)
SELECT jsonb_build_object(
 'job',(SELECT to_jsonb(job) FROM job),
 'invalid_collisions',({_invalid_collisions("held")}),
 'held',{_held_json("held")},
 'held_witness_sha256',(SELECT digest FROM witness),
 'snapshot_xmax',pg_snapshot_xmax(pg_current_snapshot())::text,
 'emitted',(SELECT COALESCE(jsonb_agg(to_jsonb(generation) ORDER BY external_id COLLATE "C"),
                          '[]'::jsonb) FROM generation),
 'disappeared_events',(SELECT count(*) FROM credeals.cre_listing_events
                        WHERE scrape_job_id={job}::uuid AND event_type='disappeared')
) AS result;
ROLLBACK;
"""
