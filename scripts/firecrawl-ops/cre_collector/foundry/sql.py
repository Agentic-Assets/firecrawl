"""Fill observed gaps in existing Foundry parents and read back exact commit scope."""

import uuid

from cre_ingest import lifecycle_transaction_lock_sql, sql_lit
from foundry.partition import SOURCE, encode, stage

HISTORY = "foundryActivePeerObservations"
CHILDREN = ("contacts", "documents", "images", "media", "links")
FILL_FIELDS = ("canonical_url", "property_type", "description", "size_sf", "zip", "updated_date", "source_lastmod")
IDENTITY_FIELDS = ("title", "address", "city", "state")


def _url(value):
    """Recognize historic HTTP spelling, separators and tracking only to hold aliases."""
    return (
        f"(regexp_replace(lower(substring({value} from '^https?://[^/?#]+')), '^http:', 'https:')"
        f" || rtrim(split_part(split_part(substring({value} from '^https?://[^/?#]+(.*)$'), '?', 1), '#', 1), '/'))"
    )


def _children(listing):
    fields = ", ".join(
        f"'{name}',COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) "
        f"FROM credeals.cre_listing_{name} c WHERE c.listing_id={listing}.id),'[]'::jsonb)"
        for name in CHILDREN
    )
    return f"jsonb_build_object({fields})"


def _postimage_digest(listing):
    return (
        "encode(sha256(convert_to(jsonb_build_object("
        f"'listing',to_jsonb({listing}),'children',{_children(listing)},"
        "'sourceIndex',COALESCE((SELECT jsonb_agg(to_jsonb(si) ORDER BY si.id) FROM credeals.cre_source_index si "
        f"WHERE si.brokerage_id={listing}.brokerage_id AND si.external_id={listing}.external_id),"
        "'[]'::jsonb))::text,'UTF8')),'hex')"
    )


def _payload(data, binding, attempt_id):
    columns = (*IDENTITY_FIELDS, *FILL_FIELDS, "external_id", "source_url", "transaction_type")
    result = []
    for row, observations in stage(data):
        evidence = {
            "generationId": binding["generation_id"],
            "ingestAttempt": attempt_id,
            "artifactSha256": binding["artifact_sha256"],
            "sourceArtifactSha256": data["sourceArtifactSha256"],
            "foundryPostId": observations[0]["foundryPostId"],
            "listings": observations,
        }
        normalized = [{
            key: str(observation.get(key) or "").strip().casefold()
            for key in ("name", "street", "city", "state", "postalCode")
        } for observation in observations]
        # Require each current pass to corroborate any populated shared value.
        # A missing optional value contributes neither agreement nor conflict.
        disagreement = any(
            len({item[field] for item in normalized if item[field]}) > 1 for field in normalized[0]
        )
        result.append({
            "row": {key: row.get(key) for key in columns},
            "documents": row["documents"], "images": row["images"], "evidence": evidence,
            "incomingDisagreement": disagreement,
        })
    return result


def _owned_history(listing):
    return (
        f"jsonb_array_elements(jsonb_build_array({listing}.raw_data,"
        f"{listing}.raw_data->'primary',{listing}.raw_data->'secondary_pass') "
        f"|| CASE WHEN jsonb_typeof({listing}.raw_data->'{HISTORY}')='array' "
        f"THEN {listing}.raw_data->'{HISTORY}' ELSE '[]'::jsonb END)"
    )


def _same_identity():
    return " AND ".join(
        f"NULLIF(lower(btrim(own.{name})),'')=NULLIF(lower(btrim(incoming.{name})),'')"
        for name in IDENTITY_FIELDS
    )


def build_sql(data, binding, attempt_id):
    job_id = str(uuid.UUID(attempt_id))
    payload = _payload(data, binding, attempt_id)
    encoded = sql_lit(encode(payload).decode("ascii"))
    updates = ",\n    ".join(f"{key}=COALESCE(target.{key}, incoming.{key})" for key in FILL_FIELDS)
    bound_url = _url("incoming.source_url")
    native = "incoming.payload#>>'{evidence,foundryPostId}'"
    generation = sql_lit(binding["generation_id"])
    digest = sql_lit(binding["artifact_sha256"])
    return f"""
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL extra_float_digits=3;
{lifecycle_transaction_lock_sql()}
CREATE TEMP TABLE _foundry_incoming ON COMMIT DROP AS
SELECT (jsonb_populate_record(NULL::credeals.cre_listings, p.value->'row')).*,
       p.value AS payload, b.id AS firm
FROM jsonb_array_elements({encoded}::jsonb) p(value)
JOIN credeals.cre_brokerages b ON b.slug='{SOURCE}';
DO $$ BEGIN
 IF (SELECT count(*) FROM _foundry_incoming) <> {len(payload)} THEN
   RAISE EXCEPTION 'Foundry owner or stage count differs';
 END IF;
 PERFORM si.id FROM credeals.cre_source_index si
   WHERE si.brokerage_id=(SELECT id FROM credeals.cre_brokerages WHERE slug='{SOURCE}')
   ORDER BY si.id FOR UPDATE;
 PERFORM l.id FROM credeals.cre_listings l WHERE l.brokerage_id=
   (SELECT id FROM credeals.cre_brokerages WHERE slug='{SOURCE}') ORDER BY l.id FOR UPDATE;
END $$;
CREATE TEMP TABLE _foundry_partition ON COMMIT DROP AS
SELECT incoming.external_id, own.id AS listing_id, to_jsonb(own) AS prior, {_children("own")} AS children,
 CASE
   WHEN EXISTS (
     SELECT 1 FROM credeals.cre_listings other WHERE other.brokerage_id=incoming.firm
       AND other.external_id IS DISTINCT FROM incoming.external_id
       AND ({_url("other.source_url")}={bound_url} OR {_url("other.canonical_url")}={bound_url}
         OR EXISTS(SELECT 1 FROM {_owned_history("other")} detail
                    WHERE detail->>'foundryPostId'={native}))
   ) OR EXISTS (
     SELECT 1 FROM credeals.cre_source_index si
     WHERE si.brokerage_id=incoming.firm
       AND ((si.external_id IS DISTINCT FROM incoming.external_id AND {_url("si.url")}={bound_url})
         OR (si.external_id=incoming.external_id AND (si.source_key IS DISTINCT FROM '{SOURCE}'
             OR si.soft_deleted IS DISTINCT FROM false OR si.url IS DISTINCT FROM incoming.source_url)))
   ) THEN 'competing_owner'
   WHEN own.id IS NULL THEN 'first_seen'
   WHEN own.status IS DISTINCT FROM 'active' OR own.deleted_at IS NOT NULL THEN 'not_currently_active'
   WHEN own.source_url IS DISTINCT FROM incoming.source_url
     OR (own.canonical_url IS NOT NULL AND own.canonical_url IS DISTINCT FROM incoming.canonical_url)
     OR EXISTS (SELECT 1 FROM {_owned_history("own")} detail WHERE detail ? 'foundryPostId'
                AND detail->>'foundryPostId' IS DISTINCT FROM {native})
     OR (own.raw_data ? '{HISTORY}' AND jsonb_typeof(own.raw_data->'{HISTORY}') IS DISTINCT FROM 'array')
     THEN 'historical_identity_conflict'
   WHEN NOT EXISTS (
     SELECT 1 FROM {_owned_history("own")} detail WHERE detail->>'sourceKey'='{SOURCE}'
       AND detail->>'id'=own.external_id AND detail->>'url'=incoming.source_url
   ) OR (({_same_identity()}) IS NOT TRUE)
     OR own.transaction_type IS DISTINCT FROM incoming.transaction_type
     OR incoming.payload->'incomingDisagreement' IS DISTINCT FROM 'false'::jsonb
     THEN 'insufficient_corroboration'
 END AS hold_reason
FROM _foundry_incoming incoming LEFT JOIN credeals.cre_listings own
  ON own.brokerage_id=incoming.firm AND own.external_id=incoming.external_id;
CREATE TEMP TABLE _foundry_written ON COMMIT DROP AS
WITH written AS (
  UPDATE credeals.cre_listings target SET
    {updates},
    raw_data=jsonb_set(target.raw_data,'{{{HISTORY}}}',
      COALESCE(target.raw_data->'{HISTORY}','[]'::jsonb) || jsonb_build_array(incoming.payload->'evidence'))
  FROM _foundry_partition part JOIN _foundry_incoming incoming USING (external_id)
  WHERE part.hold_reason IS NULL AND target.id=part.listing_id
    AND target.brokerage_id=incoming.firm AND target.external_id=incoming.external_id
    AND target.status='active' AND target.deleted_at IS NULL
  RETURNING target.id, target.external_id, incoming.payload
)
SELECT * FROM written;
INSERT INTO credeals.cre_listing_documents (listing_id,doc_type,title,url)
SELECT DISTINCT ON (w.id,d->>'url') w.id,
  CASE WHEN d->>'docType' IN ('brochure','om','flyer','floor_plan','financials','rent_roll','other')
       THEN d->>'docType' ELSE 'other' END, d->>'title', d->>'url'
FROM _foundry_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'documents') d
WHERE NULLIF(d->>'url','') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM credeals.cre_listing_documents old WHERE old.listing_id=w.id AND old.url=d->>'url')
ORDER BY w.id,d->>'url',d::text;
INSERT INTO credeals.cre_listing_images (listing_id,url,is_primary,display_order)
SELECT DISTINCT ON (w.id,img->>'url') w.id,img->>'url',false,
  COALESCE((SELECT max(old.display_order) FROM credeals.cre_listing_images old WHERE old.listing_id=w.id),-1)
  + 1 + COALESCE((img->>'order')::int,0)
FROM _foundry_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'images') img
WHERE NULLIF(img->>'url','') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM credeals.cre_listing_images old WHERE old.listing_id=w.id AND old.url=img->>'url')
ORDER BY w.id,img->>'url',img::text;
DO $$ BEGIN
 IF (SELECT count(*) FROM _foundry_partition WHERE hold_reason IS NULL) <> (SELECT count(*) FROM _foundry_written)
    OR EXISTS (
      SELECT 1 FROM _foundry_partition part JOIN credeals.cre_listings l ON l.id=part.listing_id
      WHERE (part.hold_reason IS NOT NULL AND (part.prior IS DISTINCT FROM to_jsonb(l)
             OR part.children IS DISTINCT FROM {_children("l")}))
        OR (part.hold_reason IS NULL AND (l.status IS DISTINCT FROM 'active' OR l.deleted_at IS NOT NULL
            OR (l.raw_data - '{HISTORY}') IS DISTINCT FROM ((part.prior->'raw_data') - '{HISTORY}')
            OR NOT (l.raw_data->'{HISTORY}') @> COALESCE(part.prior#>'{{raw_data,{HISTORY}}}', '[]'::jsonb)
            OR NOT {_children("l")} @> part.children
            OR EXISTS (SELECT 1 FROM jsonb_each(part.prior) value(key,value)
                       WHERE value.key NOT IN ('raw_data','updated_at') AND value.value <> 'null'::jsonb
                         AND (to_jsonb(l)->value.key) IS DISTINCT FROM value.value)))
    ) THEN RAISE EXCEPTION 'Foundry existing peer preservation or membership changed'; END IF;
END $$;
INSERT INTO credeals.cre_scrape_jobs (
  id,brokerage_id,status,started_at,completed_at,listings_discovered,listings_scraped,listings_saved,errors_count,notes,artifact_run_key
)
SELECT {sql_lit(job_id)}::uuid,b.id,'partial',
       {sql_lit(data["runMeta"]["startedAt"])}::timestamptz,{sql_lit(data["runMeta"]["finishedAt"])}::timestamptz,
       {len(payload)},{len(payload)},(SELECT count(*) FROM _foundry_written),1,
       jsonb_build_object(
          'sourceKey','{SOURCE}','generationId',{generation},'artifactSha256',{digest},
          'held', COALESCE((SELECT jsonb_agg(jsonb_build_object('external_id',external_id,'reason',hold_reason)
                            ORDER BY external_id) FROM _foundry_partition WHERE hold_reason IS NOT NULL),'[]'::jsonb),
          'written', COALESCE((SELECT jsonb_agg(jsonb_build_object(
             'external_id',l.external_id,'listing_id',l.id,'transaction_type',l.transaction_type,
             'digest',{_postimage_digest("l")}) ORDER BY l.external_id)
             FROM _foundry_written w JOIN credeals.cre_listings l ON l.id=w.id),'[]'::jsonb)
       )::text,{sql_lit("foundry-active-peers:" + attempt_id)}
FROM credeals.cre_brokerages b WHERE b.slug='{SOURCE}';
COMMIT;
"""


def readback_sql(binding, attempt_id):
    job_id = str(uuid.UUID(attempt_id))
    return f"""
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL extra_float_digits=3;
{lifecycle_transaction_lock_sql()}
WITH job AS (
  SELECT j.notes::jsonb AS receipt,j.listings_saved,b.id AS brokerage_id
  FROM credeals.cre_scrape_jobs j JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id AND b.slug='{SOURCE}'
  WHERE j.id={sql_lit(job_id)}::uuid AND j.artifact_run_key={sql_lit("foundry-active-peers:" + attempt_id)}
    AND j.status='partial' AND j.notes::jsonb->>'generationId'={sql_lit(binding["generation_id"])}
    AND j.notes::jsonb->>'artifactSha256'={sql_lit(binding["artifact_sha256"])}
), expected AS (
  SELECT job.brokerage_id,e.value AS entry FROM job CROSS JOIN LATERAL jsonb_array_elements(job.receipt->'written') e(value)
), current AS (
  SELECT e.entry,l.id,l.external_id,l.transaction_type,{_postimage_digest("l")} AS digest
  FROM expected e LEFT JOIN credeals.cre_listings l ON l.id=(e.entry->>'listing_id')::uuid
    AND l.brokerage_id=e.brokerage_id AND l.external_id=e.entry->>'external_id' AND l.status='active' AND l.deleted_at IS NULL
)
SELECT jsonb_build_object(
  'receipt',(SELECT receipt FROM job),'saved',(SELECT listings_saved FROM job),
  'mismatches',(SELECT count(*) FROM current WHERE id IS NULL OR digest IS DISTINCT FROM entry->>'digest'
    OR transaction_type IS DISTINCT FROM entry->>'transaction_type'))::text;
ROLLBACK;
"""
