"""Build and verify exact mixed Buildout write receipts for selected feeds."""

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid5

from source_fields.buildout_partition_policy import PILOT_SOURCES
from source_fields.row_version_witness import (
    CHILD_TABLES,
    MAX_WITNESS_ROWS,
    row_version_witness_sql,
)

MARKER = "\nCRE_BUILDOUT_PARTITION_V1:"
SCHEMA = "buildout-partition-v1"
MAX_MEMBERS = 1000
MAX_RELATED = 2000
MAX_KEY_BYTES = 1024
MAX_URL_BYTES = 2048
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_NOTES_BYTES = 4 * 1024 * 1024
MAX_READBACK_BYTES = 24 * 1024 * 1024
TRANSACTION_TYPES = {"sale", "lease", "sale_or_lease"}


class PartitionEnvelopeExceeded(ValueError):
    """A supported ordinary artifact exceeds the stricter partition bounds."""


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(rf"[a-f0-9]{{{length}}}", value) is not None


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _keys(values, limit=MAX_MEMBERS):
    if (not isinstance(values, list) or len(values) > limit
            or any(not isinstance(item, str) or not item or len(item.encode()) > MAX_KEY_BYTES
                   or any(ord(char) < 32 or ord(char) == 127 for char in item) for item in values)
            or len(values) != len(set(values))):
        raise ValueError("Buildout partition identities are invalid")
    return set(values)


def staged_scope_within_bounds(scope, artifact_bytes):
    """Keep ordinary ingestion available outside the partition envelope."""
    if type(artifact_bytes) is not int or not 0 < artifact_bytes <= MAX_ARTIFACT_BYTES:
        return False
    try:
        return bool(_keys(scope["staged_external_ids"]))
    except ValueError:
        return False


def _timestamp(value):
    if (not isinstance(value, str) or re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value) is None):
        raise ValueError("Buildout observation timestamp is invalid")
    return datetime.fromisoformat(value).astimezone(UTC)


def prepare_expected_bindings(raw, manifest, source, *, producer_sha, target_sha):
    """Rederive staged source URLs and native IDs from the sealed artifact.

    Scope validation binds artifact bytes, source, generation, target and code;
    the caller still authenticates the live owner, target and clean checkout.
    """
    from cre_buildout_current_inventory import definitions

    from source_fields.buildout import (
        prepare_inventory_observation_scope,
        validate_inventory,
    )

    if source not in PILOT_SOURCES or not isinstance(raw, bytes) or len(raw) > MAX_ARTIFACT_BYTES:
        raise ValueError("Buildout partition artifact is outside the pilot scope or byte bound")
    scope = prepare_inventory_observation_scope(raw, manifest, source, current_code_sha=producer_sha,
                                                current_git_dirty=False, current_target_sha256=target_sha)
    _keys(scope["staged_external_ids"])
    validated = validate_inventory(json.loads(raw), source, definitions()[source],
                                   manifest["run_id"], manifest["started_at"])
    native = {external: (transaction, ids) for external, transaction, ids in validated["staged_bindings"]}
    result = {}
    for external, members in validated["staged"].items():
        # validate_inventory has already merged the transformed first member
        # in place. The original provider rows remain separate and unmodified.
        row = members[0][1]
        transaction, ids = native[external]
        if (row.get("external_id") != external or transaction not in TRANSACTION_TYPES
                or row.get("transaction_type") != transaction
                or not isinstance(row.get("source_url"), str) or not row["source_url"]
                or not 1 <= len(_keys(ids)) <= 2):
            raise ValueError("Buildout staged binding differs")
        if len(row["source_url"].encode()) > MAX_URL_BYTES:
            raise PartitionEnvelopeExceeded("Buildout staged URL exceeds partition bound")
        native_urls, native_transactions = {}, {}
        for payload, _ in members:
            if not isinstance(payload, Mapping) or payload.get("sourceKey") != source:
                raise ValueError("Buildout staged native source differs")
            native_id, url = str(payload.get("id")), payload.get("url")
            if native_id not in ids or native_id in native_urls or not isinstance(url, str) or not url:
                raise ValueError("Buildout staged native URL differs")
            if len(url.encode()) > MAX_URL_BYTES:
                raise PartitionEnvelopeExceeded("Buildout native URL exceeds partition bound")
            native_urls[native_id] = url
            native_transactions[native_id] = [payload["transactionMode"], payload["transactionType"]]
        if set(native_urls) != set(ids):
            raise ValueError("Buildout staged native URL coverage differs")
        _timestamp(row.get("scraped_at"))
        result[external] = {
            "source_url": row["source_url"], "native_ids": ids, "transaction_type": transaction,
            "native_urls": native_urls, "native_transactions": native_transactions, "scraped_at": row["scraped_at"],
        }
    if set(result) != set(scope["staged_external_ids"]):
        raise ValueError("Buildout staged binding coverage differs")
    return scope, result


def _binding(scope, attempt):
    """Bind the deterministic job and exact attempted cohort."""
    from cre_ingest import _RUN_UUID_NAMESPACE, artifact_run_identity_from_digests

    if not isinstance(scope, Mapping) or not _hex(attempt, 32):
        raise ValueError("Buildout partition binding is invalid")
    source, generation = scope.get("source_key"), scope.get("generation_id")
    digest, target, producer = (scope.get("artifact_sha256"), scope.get("database_target_sha256"),
                                scope.get("collector_git_sha"))
    if (source not in PILOT_SOURCES or not isinstance(generation, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", generation)
            or not _hex(digest, 64) or not _hex(target, 64) or not _hex(producer, 40)):
        raise ValueError("Buildout partition scope is invalid")
    staged = _keys(scope.get("staged_external_ids"))
    if not staged:
        raise ValueError("Buildout partition has no staged identities")
    artifact_key, _ = artifact_run_identity_from_digests([digest])
    return source, generation, digest, target, producer, staged, artifact_key, str(
        uuid5(_RUN_UUID_NAMESPACE, f"{artifact_key}:{source}")
    )


def partition_job_id(scope, attempt):
    """Rederive the exact job owned by this artifact and brokerage."""
    return _binding(scope, attempt)[-1]


def replay_fence_sql(sources):
    """Refuse legacy writes of an artifact with a partition receipt."""
    from source_fields.buildout_observation_sql import _literal

    sources = frozenset(sources)
    if not sources or not sources <= PILOT_SOURCES:
        raise ValueError("invalid Buildout partition sources")
    source_sql = ",".join(_literal(source) for source in sorted(sources))
    return f"""
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _jobmeta jm
   WHERE jm.slug IN ({source_sql}) AND
    (position(E'\\nCRE_BUILDOUT_PARTITION_V1:' in COALESCE(jm.notes,''))>0 OR
     position(E'\\nCRE_BUILDOUT_OBSERVATION_V1:' in COALESCE(jm.notes,''))>0)) THEN
  RAISE EXCEPTION 'Buildout job input contains reserved receipt marker';
 END IF;
 IF EXISTS (SELECT 1 FROM _jobmeta jm JOIN credeals.cre_brokerages b ON b.slug=jm.slug
   JOIN credeals.cre_scrape_jobs j ON j.id=jm.job_id OR
     (j.brokerage_id=b.id AND j.artifact_run_key=jm.artifact_run_key)
   WHERE jm.slug IN ({source_sql})
     AND position(E'\\nCRE_BUILDOUT_PARTITION_V1:' in COALESCE(j.notes,''))>0) THEN
  RAISE EXCEPTION 'Buildout partition receipt requires reconciliation before replay';
 END IF;
END $$;
"""


def partition_sql(scope, attempt):
    """Build additive transaction fragments for the exact admitted artifact."""
    from source_fields.buildout_observation_sql import _literal

    source, generation, digest, target, producer, staged, artifact_key, job = _binding(scope, attempt)
    source_sql, job_sql, key_sql = _literal(source), _literal(job), _literal(artifact_key)
    values = ",".join(f"({_literal(key)})" for key in sorted(staged))
    before_job = f"""
DO $$ BEGIN
 IF current_setting('transaction_isolation') <> 'read committed' THEN
   RAISE EXCEPTION 'Buildout partial requires read committed isolation';
 END IF;
 IF EXISTS (SELECT 1 FROM _jobmeta jm WHERE
   position(E'\\nCRE_BUILDOUT_OBSERVATION_V1:' in COALESCE(jm.notes,''))>0 OR
   position(E'\\nCRE_BUILDOUT_PARTITION_V1:' in COALESCE(jm.notes,''))>0) THEN
   RAISE EXCEPTION 'Buildout partial input contains reserved receipt marker';
 END IF;
 IF EXISTS (SELECT 1 FROM credeals.cre_scrape_jobs j
   JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id
   WHERE j.id={job_sql}::uuid OR (b.slug={source_sql} AND j.artifact_run_key={key_sql})) THEN
   RAISE EXCEPTION 'Buildout partial artifact already has a job; reconcile before replay';
 END IF;
END $$;
"""
    before_guard = f"""
CREATE TEMP TABLE _buildout_partition_expected(external_id text PRIMARY KEY) ON COMMIT DROP;
INSERT INTO _buildout_partition_expected VALUES {values};
CREATE TEMP TABLE _buildout_partition_staged ON COMMIT DROP AS
 SELECT brokerage_id, external_id FROM _src WHERE slug={source_sql};
DO $$ BEGIN
 IF NOT EXISTS (
     SELECT 1 FROM _jobmeta jm JOIN credeals.cre_brokerages b ON b.slug=jm.slug
       JOIN credeals.cre_scrape_jobs j ON j.id=jm.job_id AND j.brokerage_id=b.id
     WHERE b.slug={source_sql} AND j.id={job_sql}::uuid AND j.artifact_run_key={key_sql}
       AND j.xmin::text::numeric=mod(pg_current_xact_id()::text::numeric,4294967296)
 ) THEN RAISE EXCEPTION 'Buildout partial artifact job is not owned by this transaction'; END IF;
 IF EXISTS (SELECT external_id FROM _buildout_partition_expected EXCEPT SELECT external_id FROM _buildout_partition_staged)
 OR EXISTS (SELECT external_id FROM _buildout_partition_staged EXCEPT SELECT external_id FROM _buildout_partition_expected)
 OR (SELECT count(*) FROM _src) <> (SELECT count(*) FROM _buildout_partition_expected)
 OR (SELECT count(*) FROM _buildout_partition_staged) <> (SELECT count(*) FROM _buildout_partition_expected) THEN
  RAISE EXCEPTION 'Buildout partial staged partition differs';
 END IF;
 -- Recheck the current identity claims under a parent/index fence. NOWAIT
 -- gives other writers priority and lets this unit settle through rollback.
 LOCK TABLE credeals.cre_source_index, credeals.cre_listings IN SHARE ROW EXCLUSIVE MODE NOWAIT;
END $$;
"""
    related_sql = """
 SELECT h.brokerage_id,h.external_id FROM _buildout_identity_held h
 UNION ALL
 SELECT l.brokerage_id,l.external_id FROM credeals.cre_listings l
 WHERE NOT EXISTS (
   SELECT 1 FROM _buildout_identity_held h
   WHERE h.brokerage_id=l.brokerage_id AND h.external_id=l.external_id
 ) AND EXISTS (
   SELECT 1 FROM _buildout_identity_held h
   JOIN _buildout_identity_claims own USING (brokerage_id,external_id)
   JOIN _buildout_identity_claims other USING (brokerage_id,native_id)
   WHERE other.brokerage_id=l.brokerage_id AND other.external_id=l.external_id
 )
"""
    child_locks = "\n".join(
        f"""PERFORM c.id FROM credeals.cre_listing_{child} c
 JOIN credeals.cre_listings l ON l.id=c.listing_id
 JOIN _buildout_held_related r USING (brokerage_id,external_id)
 LIMIT {MAX_WITNESS_ROWS + 1} FOR SHARE OF c NOWAIT;"""
        for child in CHILD_TABLES
    )
    witness = row_version_witness_sql("SELECT brokerage_id,external_id FROM _buildout_held_related")
    held_snapshot = f"""
CREATE TEMP TABLE _buildout_held_related ON COMMIT DROP AS
SELECT * FROM ({related_sql}) AS related LIMIT {MAX_RELATED + 1};
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _buildout_identity_held) AND NOT EXISTS (SELECT 1 FROM _src) THEN
   RAISE EXCEPTION 'Buildout partial has no eligible peers';
 END IF;
 IF (SELECT count(*) FROM _buildout_held_related) > {MAX_RELATED}
 OR EXISTS (SELECT 1 FROM _buildout_held_related WHERE external_id IS NULL OR external_id=''
       OR octet_length(external_id)>{MAX_KEY_BYTES} OR external_id ~ '[[:cntrl:]]') THEN
   RAISE EXCEPTION 'Buildout partial related identities exceed their evidence bound';
 END IF;
 IF EXISTS (SELECT 1 FROM _buildout_held_related) THEN
  -- Parent row locks prevent new child references; existing child row locks
  -- protect updates and deletions through commit. Oversize sets fail below.
  PERFORM l.id FROM credeals.cre_listings l
   JOIN _buildout_held_related r USING (brokerage_id,external_id)
   ORDER BY l.id FOR UPDATE OF l NOWAIT;
  {child_locks}
 END IF;
END $$;
CREATE TEMP VIEW _buildout_held_snapshot_current AS {witness};
CREATE TEMP TABLE _buildout_held_preimage ON COMMIT DROP AS
SELECT digest FROM _buildout_held_snapshot_current;
DO $$ BEGIN
 IF (SELECT digest FROM _buildout_held_preimage) IS NULL THEN
   RAISE EXCEPTION 'Buildout partial held witness exceeded its bound';
 END IF;
END $$;
"""
    receipt = f"""
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM _buildout_identity_held) THEN RETURN; END IF;
 IF EXISTS (SELECT brokerage_id,external_id FROM _buildout_partition_staged
            EXCEPT (SELECT brokerage_id,external_id FROM _src
                    UNION SELECT brokerage_id,external_id FROM _buildout_identity_held))
 OR EXISTS ((SELECT brokerage_id,external_id FROM _src
             UNION SELECT brokerage_id,external_id FROM _buildout_identity_held)
            EXCEPT SELECT brokerage_id,external_id FROM _buildout_partition_staged)
 OR EXISTS (SELECT brokerage_id,external_id FROM _src INTERSECT
            SELECT brokerage_id,external_id FROM _buildout_identity_held)
 OR EXISTS (SELECT brokerage_id,external_id FROM _src EXCEPT SELECT brokerage_id,external_id FROM _up)
 OR EXISTS (SELECT brokerage_id,external_id FROM _up EXCEPT SELECT brokerage_id,external_id FROM _src)
 OR (SELECT count(*) FROM _src) <> (SELECT count(*) FROM _up)
 OR EXISTS (SELECT 1 FROM _src s JOIN _up u USING (brokerage_id,external_id)
   LEFT JOIN credeals.cre_source_index si USING (brokerage_id,external_id)
   WHERE si.source_key IS DISTINCT FROM {source_sql} OR si.url IS DISTINCT FROM s.source_url
      OR si.last_enumerated_at IS DISTINCT FROM s.scraped_at OR si.observation_present IS NOT TRUE
      OR si.soft_deleted IS NOT FALSE)
 OR (SELECT digest FROM _buildout_held_preimage)
      IS DISTINCT FROM (SELECT digest FROM _buildout_held_snapshot_current) THEN
  RAISE EXCEPTION 'Buildout partial emitted partition differs';
 END IF;
END $$;
DO $$ DECLARE updated_rows bigint; marker text := E'\\nCRE_BUILDOUT_OBSERVATION_V1:';
 evidence jsonb; BEGIN
 IF NOT EXISTS (SELECT 1 FROM _buildout_identity_held) THEN RETURN; END IF;
 SELECT split_part(j.notes,marker,2)::jsonb INTO STRICT evidence
 FROM credeals.cre_scrape_jobs j JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id
 WHERE j.id={job_sql}::uuid AND j.artifact_run_key={key_sql} AND b.slug={source_sql}
   AND (length(j.notes)-length(replace(j.notes,marker,'')))=length(marker);
 IF evidence->>'source' IS DISTINCT FROM {source_sql}
    OR evidence->>'generation' IS DISTINCT FROM {_literal(generation)}
    OR evidence->>'artifact_sha256' IS DISTINCT FROM {_literal(digest)}
    OR (evidence->>'identity_held')::integer IS DISTINCT FROM (SELECT count(*) FROM _buildout_identity_held)
    OR jsonb_array_length(evidence->'held_external_ids') IS DISTINCT FROM (SELECT count(*) FROM _buildout_identity_held)
    OR (evidence->>'disappeared')::integer IS DISTINCT FROM 0
    OR EXISTS (
        SELECT 1 FROM credeals.cre_listing_events e WHERE e.scrape_job_id={job_sql}::uuid
          AND e.event_type='disappeared')
    OR EXISTS (SELECT jsonb_array_elements_text(evidence->'held_external_ids')
               EXCEPT SELECT external_id FROM _buildout_identity_held)
    OR EXISTS (SELECT external_id FROM _buildout_identity_held
               EXCEPT SELECT jsonb_array_elements_text(evidence->'held_external_ids')) THEN
   RAISE EXCEPTION 'Buildout partial observation receipt differs';
 END IF;
 UPDATE credeals.cre_scrape_jobs j
 SET status='partial',
     listings_saved=(SELECT count(*) FROM _src),
     notes=split_part(j.notes,marker,1) ||
       E'\\nCRE_BUILDOUT_PARTITION_V1:' || jsonb_build_object(
        'schema','buildout-partition-v1','source_key',{source_sql},
        'generation_id',{_literal(generation)},'artifact_sha256',{_literal(digest)},
        'database_target_sha256',{_literal(target)},'collector_git_sha',{_literal(producer)},
        'attempt_id',{_literal(attempt)},'job_id',{job_sql},
        'held',COALESCE((SELECT jsonb_agg(external_id ORDER BY external_id) FROM _buildout_identity_held),'[]'::jsonb),
        'held_related_ids',COALESCE((SELECT jsonb_agg(external_id ORDER BY convert_to(external_id,'UTF8'))
                                   FROM _buildout_held_related),'[]'::jsonb),
        'held_preimage_sha256',(SELECT digest FROM _buildout_held_preimage),
        'witness_xid',pg_current_xact_id()::text,
        'emitted',COALESCE((SELECT jsonb_agg(jsonb_build_object('external_id',s.external_id,'listing_id',u.id::text)
                    ORDER BY s.external_id) FROM _src s JOIN _up u USING (brokerage_id,external_id)),'[]'::jsonb))::text
       || marker || split_part(j.notes,marker,2)
 WHERE j.id={job_sql}::uuid AND j.artifact_run_key={key_sql}
   AND position(E'\\nCRE_BUILDOUT_OBSERVATION_V1:' in COALESCE(j.notes,''))>0
   AND position(E'\\nCRE_BUILDOUT_PARTITION_V1:' in COALESCE(j.notes,''))=0;
 GET DIAGNOSTICS updated_rows = ROW_COUNT;
 IF updated_rows <> 1 THEN
  RAISE EXCEPTION 'Buildout partial receipt was not recorded';
 END IF;
 IF EXISTS (SELECT 1 FROM credeals.cre_scrape_jobs j WHERE j.id={job_sql}::uuid
            AND octet_length(j.notes)>{MAX_NOTES_BYTES}) THEN
  RAISE EXCEPTION 'Buildout partial job notes exceeded their bound';
 END IF;
END $$;
DROP VIEW _buildout_held_snapshot_current;
"""
    return before_job, before_guard, held_snapshot, receipt


def readback_sql(scope, attempt):
    """Build one bounded, target-scoped read-only snapshot of a mixed job."""
    from cre_ingest import source_key_sql
    from cre_validate import FRESHNESS_PAYLOAD_SQL, PIN_STRING_LITERALS

    from source_fields.buildout_observation_sql import _current_raw_sql, _literal

    source, generation, _digest, _target, _producer, _staged, artifact_key, job = _binding(scope, attempt)
    source_sql, generation_sql = _literal(source), _literal(generation)
    raw = _current_raw_sql("l.raw_data")
    witness = row_version_witness_sql("SELECT brokerage_id,external_id FROM related")
    bounded = {
        value: f"CASE WHEN octet_length({value})<={limit} THEN {value} END"
        for value, limit in (
            ("l.external_id", MAX_KEY_BYTES), ("l.source_url", MAX_URL_BYTES),
            ("member.value->>'id'", MAX_KEY_BYTES), ("member.value->>'url'", MAX_URL_BYTES),
            ("member.value->>'sourceKey'", MAX_KEY_BYTES),
            ("member.value->'freshnessProvenance'->>'generationId'", MAX_KEY_BYTES),
            ("si.source_key", MAX_KEY_BYTES), ("si.url", MAX_URL_BYTES),
        )
    }
    return f"""
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
{PIN_STRING_LITERALS}
SET LOCAL TIME ZONE 'UTC'; SET LOCAL datestyle='ISO, YMD';
SET LOCAL extra_float_digits=3; SET LOCAL bytea_output='hex'; SET LOCAL statement_timeout='30s';
WITH job AS MATERIALIZED (
 SELECT j.id,j.brokerage_id,j.status,j.listings_saved,
  split_part(split_part(j.notes,E'\\nCRE_BUILDOUT_PARTITION_V1:',2),
            E'\\nCRE_BUILDOUT_OBSERVATION_V1:',1)::jsonb AS receipt,
  (length(j.notes)-length(replace(j.notes,E'\\nCRE_BUILDOUT_PARTITION_V1:','')))
    /length(E'\\nCRE_BUILDOUT_PARTITION_V1:') AS partition_markers,
  (length(j.notes)-length(replace(j.notes,E'\\nCRE_BUILDOUT_OBSERVATION_V1:','')))
    /length(E'\\nCRE_BUILDOUT_OBSERVATION_V1:') AS observation_markers
 FROM credeals.cre_scrape_jobs j JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id
 WHERE j.id={_literal(job)}::uuid AND j.artifact_run_key={_literal(artifact_key)} AND b.slug={source_sql}
   AND octet_length(j.notes)<={MAX_NOTES_BYTES}
   AND position(E'\\nCRE_BUILDOUT_PARTITION_V1:' in j.notes)>0
), related AS MATERIALIZED (
 SELECT j.brokerage_id,item.value AS external_id FROM job j
 CROSS JOIN LATERAL jsonb_array_elements_text(j.receipt->'held_related_ids') item(value)
 WHERE octet_length(item.value)<={MAX_KEY_BYTES}
 LIMIT {MAX_RELATED + 1}
), held_preimage AS (
 {witness}
), generation_rows AS (
 SELECT {bounded["l.external_id"]} AS external_id, l.id::text AS listing_id,
  {bounded["l.source_url"]} AS source_url, l.transaction_type,
  COALESCE((SELECT jsonb_agg({bounded["member.value->>'id'"]} ORDER BY member.value->>'id')
    FROM jsonb_array_elements(CASE WHEN {raw} ? 'primary' AND {raw} ? 'secondary_pass'
      THEN jsonb_build_array({raw}->'primary',{raw}->'secondary_pass')
      ELSE jsonb_build_array({raw}) END) member(value)),'[]'::jsonb) AS native_ids,
  COALESCE((SELECT jsonb_agg(jsonb_build_object('id',{bounded["member.value->>'id'"]},
      'url',{bounded["member.value->>'url'"]},'source',{bounded["member.value->>'sourceKey'"]},
      'generation',{bounded["member.value->'freshnessProvenance'->>'generationId'"]},
      'transaction_mode',CASE WHEN member.value->>'transactionMode' IN ('sale','lease') THEN member.value->>'transactionMode' END,
      'transaction_type',CASE WHEN member.value->>'transactionType' IN ('Sale','Lease','Sale/Lease') THEN member.value->>'transactionType' END)
      ORDER BY member.value->>'id')
    FROM jsonb_array_elements(CASE WHEN {raw} ? 'primary' AND {raw} ? 'secondary_pass'
      THEN jsonb_build_array({raw}->'primary',{raw}->'secondary_pass')
      ELSE jsonb_build_array({raw}) END) member(value)),'[]'::jsonb) AS native_members,
  COALESCE(jsonb_typeof({raw})='object' AND (
    ({raw} ? 'primary' AND {raw} ? 'secondary_pass' AND ({raw}-'primary'-'secondary_pass')='{{}}'::jsonb)
    OR (NOT ({raw} ? 'primary') AND NOT ({raw} ? 'secondary_pass'))),false) AS raw_shape_valid,
  persisted.payload->'freshnessProvenance'->>'generationId' AS generation_id,
  {source_key_sql('decoded')} AS row_source,{bounded["si.source_key"]} AS index_source,
  {bounded["si.url"]} AS index_url,
  si.observation_present AND NOT si.soft_deleted AS index_present,
  to_char(si.last_enumerated_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS index_at
 FROM credeals.cre_listings l JOIN credeals.cre_brokerages b ON b.id=l.brokerage_id
 CROSS JOIN LATERAL (SELECT l.external_id,l.raw_data #> '{{}}'::text[] AS raw_data OFFSET 0) decoded
 CROSS JOIN LATERAL (SELECT {FRESHNESS_PAYLOAD_SQL} AS payload OFFSET 0) persisted
 LEFT JOIN credeals.cre_source_index si ON si.brokerage_id=l.brokerage_id AND si.external_id=l.external_id
 WHERE b.slug={source_sql} AND l.deleted_at IS NULL
   AND persisted.payload->'freshnessProvenance'->>'generationId'={generation_sql}
 LIMIT {MAX_MEMBERS + 1}
)
SELECT jsonb_build_object('receipt',j.receipt,'snapshot',jsonb_build_object(
 'job_status',j.status,'job_saved',j.listings_saved,
 'snapshot_xmax',pg_snapshot_xmax(pg_current_snapshot())::text,
 'partition_markers',j.partition_markers,'observation_markers',j.observation_markers,
 'disappeared_events',(SELECT count(*) FROM credeals.cre_listing_events e
                       WHERE e.scrape_job_id=j.id AND e.event_type='disappeared'),
 'held_preimage_sha256',(SELECT digest FROM held_preimage),
 'rows',COALESCE((SELECT jsonb_agg(to_jsonb(g) ORDER BY g.external_id) FROM generation_rows g),'[]'::jsonb)
)) AS result FROM job j;
ROLLBACK;
"""


def validate_partition_consistency(scope, attempt, receipt, generation_rows):
    """Compare the staged, held, emitted and committed generation memberships."""
    source, generation, digest, target, producer, staged, _artifact_key, expected_job = _binding(scope, attempt)
    fields = {"schema", "source_key", "generation_id", "artifact_sha256", "database_target_sha256",
              "collector_git_sha", "attempt_id", "job_id", "held", "held_related_ids",
              "held_preimage_sha256", "witness_xid", "emitted"}
    if (not isinstance(receipt, Mapping) or set(receipt) != fields
            or receipt["schema"] != SCHEMA or receipt["source_key"] != source
            or receipt["generation_id"] != generation or receipt["artifact_sha256"] != digest
            or receipt["database_target_sha256"] != target or receipt["collector_git_sha"] != producer
            or receipt["attempt_id"] != attempt or receipt["job_id"] != expected_job):
        raise ValueError("Buildout partition receipt binding differs")
    held = _keys(receipt["held"])
    if not held:
        raise ValueError("Buildout partition is not a held partial")
    related = _keys(receipt["held_related_ids"], MAX_RELATED)
    if (not held <= related or not _hex(receipt["held_preimage_sha256"], 64)
            or not isinstance(receipt["witness_xid"], str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", receipt["witness_xid"])):
        raise ValueError("Buildout held preimage binding differs")
    emitted_rows = receipt["emitted"]
    if (not isinstance(emitted_rows, list) or not 1 <= len(emitted_rows) <= MAX_MEMBERS
            or not isinstance(generation_rows, list) or not 1 <= len(generation_rows) <= MAX_MEMBERS):
        raise TypeError("Buildout partition readback is invalid")

    def index(rows):
        result, parent_ids = {}, set()
        for row in rows:
            if (not isinstance(row, Mapping) or set(row) != {"external_id", "listing_id"}
                    or not isinstance(row["external_id"], str) or row["external_id"] not in staged
                    or not _uuid(row["listing_id"]) or row["external_id"] in result
                    or row["listing_id"] in parent_ids):
                raise ValueError("Buildout partition row identity is invalid")
            result[row["external_id"]] = row["listing_id"]
            parent_ids.add(row["listing_id"])
        return result

    emitted, observed = index(emitted_rows), index(generation_rows)
    if held & emitted.keys() or held | emitted.keys() != staged or emitted != observed:
        raise ValueError("Buildout partition or generation identities differ")
    return {
        "schema": SCHEMA, "source_key": source, "generation_id": generation, "artifact_sha256": digest,
        "database_target_sha256": target, "collector_git_sha": producer, "attempt_id": attempt,
        "job_id": expected_job, "staged_count": len(staged), "emitted_count": len(emitted),
        "held_count": len(held), "held_external_ids": sorted(held), "emitted_external_ids": sorted(emitted),
        "whole_source_coverage": False,
    }


def validate_partial_readback(scope, attempt, expected_bindings, receipt, snapshot):
    """Validate a caller-authenticated, single-snapshot partial readback.

    Expected bindings must be independently rederived from the sealed artifact;
    the caller must authenticate the database target, owner and snapshot. A
    mismatch may be concurrent postcommit drift and is not proof of rollback.
    """
    if not isinstance(expected_bindings, Mapping) or not isinstance(snapshot, Mapping):
        raise TypeError("Buildout partial readback input is invalid")
    staged = _keys(scope.get("staged_external_ids"))
    if set(expected_bindings) != staged:
        raise ValueError("Buildout expected bindings differ from staging")
    for key, value in expected_bindings.items():
        if (not isinstance(value, Mapping)
                or set(value) != {"source_url", "native_ids", "native_urls", "native_transactions",
                                  "scraped_at", "transaction_type"}
                or not isinstance(value["source_url"], str) or not value["source_url"]
                or value["transaction_type"] not in TRANSACTION_TYPES):
            raise ValueError(f"Buildout expected binding invalid: {key}")
        _timestamp(value["scraped_at"])
        native_ids = _keys(value["native_ids"])
        if (not native_ids or not isinstance(value["native_urls"], Mapping)
                or set(value["native_urls"]) != native_ids
                or any(not isinstance(url, str) or not url for url in value["native_urls"].values())
                or not isinstance(value["native_transactions"], Mapping)
                or set(value["native_transactions"]) != native_ids
                or any(mode not in (["sale", "Sale"], ["lease", "Lease"],
                                    ["sale", "Sale/Lease"], ["lease", "Sale/Lease"])
                       for mode in value["native_transactions"].values())):
            raise ValueError("Buildout expected native IDs missing")
    fields = {"job_status", "job_saved", "disappeared_events", "held_preimage_sha256", "rows",
              "snapshot_xmax", "partition_markers", "observation_markers"}
    if (set(snapshot) != fields or not isinstance(snapshot["rows"], list)
            or not 1 <= len(snapshot["rows"]) <= MAX_MEMBERS):
        raise ValueError("Buildout partial snapshot shape differs")
    simplified, transactions = [], []
    for row in snapshot["rows"]:
        expected_fields = {"external_id", "listing_id", "source_url", "native_ids", "native_members",
                           "raw_shape_valid", "generation_id", "row_source", "transaction_type",
                           "index_source", "index_url", "index_present", "index_at"}
        if not isinstance(row, Mapping) or set(row) != expected_fields:
            raise ValueError("Buildout partial snapshot row is invalid")
        expected = expected_bindings.get(row["external_id"])
        members = row["native_members"]
        if (not isinstance(expected, Mapping) or row["source_url"] != expected["source_url"]
                or row["transaction_type"] not in (expected["transaction_type"], "sale_or_lease")
                or _keys(row["native_ids"]) != _keys(expected["native_ids"])
                or row["raw_shape_valid"] is not True or not isinstance(members, list)
                or len(members) != len(expected["native_ids"])
                or row["generation_id"] != scope["generation_id"]
                or row["row_source"] != scope["source_key"]
                or row["index_source"] != scope["source_key"] or row["index_url"] != expected["source_url"]
                or row["index_present"] is not True
                or _timestamp(row["index_at"]) != _timestamp(expected["scraped_at"])):
            raise ValueError("Buildout partial source, identity or index differs")
        actual_native, actual_transactions = {}, {}
        for member in members:
            if (not isinstance(member, Mapping)
                    or set(member) != {"id", "url", "source", "generation", "transaction_mode", "transaction_type"}
                    or member["source"] != scope["source_key"] or member["generation"] != scope["generation_id"]
                    or not isinstance(member["id"], str) or member["id"] in actual_native):
                raise ValueError("Buildout partial native member differs")
            actual_native[member["id"]] = member["url"]
            actual_transactions[member["id"]] = [member["transaction_mode"], member["transaction_type"]]
        if actual_native != expected["native_urls"] or actual_transactions != expected["native_transactions"]:
            raise ValueError("Buildout partial native URL or transaction differs")
        simplified.append({"external_id": row["external_id"], "listing_id": row["listing_id"]})
        # The current raw feed is authoritative for this attempt's counts.
        # The canonical parent can retain prior exposures under merge policy.
        transactions.append(expected["transaction_type"])
    result = validate_partition_consistency(scope, attempt, receipt, simplified)
    if (snapshot["job_status"] != "partial" or type(snapshot["job_saved"]) is not int
            or snapshot["job_saved"] != result["emitted_count"]
            or type(snapshot["disappeared_events"]) is not int or snapshot["disappeared_events"] != 0
            or type(snapshot["partition_markers"]) is not int or snapshot["partition_markers"] != 1
            or type(snapshot["observation_markers"]) is not int or snapshot["observation_markers"] != 1
            or snapshot["held_preimage_sha256"] != receipt["held_preimage_sha256"]
            or not isinstance(snapshot["snapshot_xmax"], str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", snapshot["snapshot_xmax"])
            or not 0 < int(snapshot["snapshot_xmax"]) - int(receipt["witness_xid"]) < 2**31):
        raise ValueError("Buildout partial job, events or held preimage differs")
    both = transactions.count("sale_or_lease")
    result.update(outcome="exact_commit", sale_count=transactions.count("sale") + both,
                  lease_count=transactions.count("lease") + both, both_count=both)
    return result


def run_readback(artifact_path, manifest, source, attempt, env_file):
    """Verify a mixed commit against the sealed artifact and one DB snapshot."""
    from buildout_observation_io import read_consistent
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import (
        database_target_fingerprint_from_url,
        find_psql,
        load_db_url,
        psql_connection_args,
        psql_connection_env,
    )
    from source_evidence.psql_process import run

    producer = manifest["collector_git_sha"]
    target = manifest["preflight"]["database_target"]["value"]
    checkpoint = manifest["sources"][source]
    target_identity = {"algorithm": "sha256", "value": target}
    if (not _hex(producer, 40) or not _hex(target, 64) or not _hex(attempt, 32)
            or manifest["preflight"]["database_target"] != target_identity
            or checkpoint["ingest"]["attempt_id"] != attempt
            or checkpoint["ingest"].get("buildout_partial_attempt") != attempt):
        raise ValueError("Buildout readback binding is invalid")
    artifact = Path(artifact_path)
    if artifact.resolve(strict=True) != artifact or git_identity() != (producer, False):
        raise ValueError("Buildout readback inputs changed")
    artifact_raw = read_consistent(artifact, MAX_ARTIFACT_BYTES)
    scope, expected = prepare_expected_bindings(artifact_raw, manifest, source,
                                                producer_sha=producer, target_sha=target)
    if checkpoint["ingest"]["buildout_observation"]["scope"] != scope:
        raise ValueError("Buildout readback observation binding differs")

    def target_url():
        try:
            db_url, _ = load_db_url(env_file)
        except SystemExit as exc:
            raise ValueError("Buildout readback target is unavailable") from exc
        if database_target_fingerprint_from_url(db_url) != target_identity:
            raise ValueError("Buildout readback target changed")
        return db_url

    db_url = target_url()
    try:
        cmd = [find_psql(), "-X", "-qAt", "-v", "ON_ERROR_STOP=1", *psql_connection_args(db_url)]
        output = run(cmd, readback_sql(scope, attempt).encode(), psql_connection_env(db_url),
                     max_results_bytes=MAX_READBACK_BYTES)
    except (RuntimeError, SystemExit) as exc:
        raise ValueError("Buildout partial readback query failed") from exc
    data = json.loads(output)
    if not isinstance(data, dict) or set(data) != {"receipt", "snapshot"}:
        raise ValueError("Buildout partial readback shape differs")
    result = validate_partial_readback(scope, attempt, expected, data["receipt"], data["snapshot"])
    target_url()
    if (git_identity() != (producer, False) or artifact.resolve(strict=True) != artifact
            or read_consistent(artifact, MAX_ARTIFACT_BYTES) != artifact_raw):
        raise ValueError("Buildout readback inputs or target changed")
    return result
