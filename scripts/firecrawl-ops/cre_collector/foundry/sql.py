"""Fill Foundry parents, add admitted first sightings and read back exact commit scope."""

import uuid

from avison.sql import FILL_FIELDS as LISTING_FIELDS
from cre_ingest import lifecycle_transaction_lock_sql, sql_lit, stage_json_row
from source_fields.partial_identity_sql import (
    child_snapshot_sql,
    competing_owners_sql,
    lock_ownership_sql,
    postimage_digest_sql,
    url_key_sql,
)

from foundry.partition import SOURCE, encode, stage

HISTORY = "foundryActivePeerObservations"
FILL_FIELDS = ("canonical_url", "property_type", "description", "size_sf", "zip", "updated_date", "source_lastmod")
IDENTITY_FIELDS = ("title", "address", "city", "state")
# A new parent stores every column the ordinary normalizer maps, not just the
# gaps an existing parent may have filled.
INSERT_FIELDS = (
    *LISTING_FIELDS, "external_id", "source_url", "canonical_url", "lat", "lng",
    "canonical_key", "scraped_at", "source_lastmod",
)


def admits_first_seen(binding):
    """Adding first sightings is off unless the sealed gate binding says otherwise."""
    return binding.get("admit_first_seen") is True


def _postimage_digest(listing):
    return postimage_digest_sql(
        listing,
        "(SELECT jsonb_agg(to_jsonb(si) ORDER BY si.id) FROM credeals.cre_source_index si "
        f"WHERE si.brokerage_id={listing}.brokerage_id AND si.external_id={listing}.external_id)",
    )


def _payload(data, binding, attempt_id):
    columns = (*IDENTITY_FIELDS, *FILL_FIELDS, "external_id", "source_url", "transaction_type")
    if admits_first_seen(binding):
        columns = (*INSERT_FIELDS, "extra_facts", "raw_data")
    result = []
    for row, observations in stage(data):
        if admits_first_seen(binding):
            row = stage_json_row(row)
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


def _incoming_sql(payload):
    encoded = sql_lit(encode(payload).decode("ascii"))
    return f"""\
SELECT (jsonb_populate_record(NULL::credeals.cre_listings, p.value->'row')).*,
       p.value AS payload, b.id AS firm
FROM jsonb_array_elements({encoded}::jsonb) p(value)
JOIN credeals.cre_brokerages b ON b.slug='{SOURCE}'"""


def _same_place_sql(old, incoming):
    """Match street address, city and state without case or punctuation.

    A stored row with no city or state still matches on its address: a missing
    field must hold the new listing for a person, never let it through.
    """
    def key(listing, name):
        return f"NULLIF(btrim(regexp_replace(lower({listing}.{name}),'[^a-z0-9]+',' ','g')),'')"

    return " AND ".join(
        [f"{key(old, 'address')}={key(incoming, 'address')}"]
        + [f"COALESCE({key(old, name)}={key(incoming, name)}, true)" for name in ("city", "state")]
    )


def _first_seen_sql():
    """Hold a new listing that cannot be told apart from an existing Foundry row.

    An older row without a WordPress post ID may be this same offer under a
    former path, so a shared address holds it whatever that row's status. A row
    with its own post ID is another offer, such as a second suite.
    """
    identified = " AND ".join(f"NULLIF(btrim(incoming.{name}),'') IS NOT NULL" for name in IDENTITY_FIELDS)
    return f"""WHEN own.id IS NULL AND (incoming.payload->'incomingDisagreement' IS DISTINCT FROM 'false'::jsonb
     OR ({identified}) IS NOT TRUE) THEN 'insufficient_corroboration'
   WHEN own.id IS NULL AND EXISTS (
     SELECT 1 FROM credeals.cre_listings old
     WHERE old.brokerage_id=incoming.firm AND {_same_place_sql("old", "incoming")}
       AND NOT EXISTS (SELECT 1 FROM {_owned_history("old")} detail
                       WHERE NULLIF(detail->>'foundryPostId','') IS NOT NULL)
   ) THEN 'possible_duplicate'
   WHEN own.id IS NULL THEN NULL"""


def _partition_sql(admit_first_seen):
    """Decide each staged identity: a hold reason, or NULL to write it."""
    native = "incoming.payload#>>'{evidence,foundryPostId}'"
    offer_keys = f"""
      SELECT incoming.firm, incoming.external_id, k.kind, k.value
      FROM _foundry_incoming incoming CROSS JOIN LATERAL (VALUES
        ('url',{url_key_sql('incoming.source_url')}), ('native',{native})
      ) k(kind,value)"""
    listing_native_keys = f"SELECT 'native', detail->>'foundryPostId' FROM {_owned_history('l')} detail"
    conflicts = competing_owners_sql("_foundry_incoming", offer_keys, listing_native_keys=listing_native_keys)
    first_seen = _first_seen_sql() if admit_first_seen else "WHEN own.id IS NULL THEN 'first_seen'"
    return f"""\
{conflicts}
SELECT incoming.external_id, own.id AS listing_id, to_jsonb(own) AS prior, {child_snapshot_sql("own")} AS children,
 CASE
   WHEN conflict.firm IS NOT NULL OR EXISTS (
     SELECT 1 FROM credeals.cre_source_index si
     WHERE si.brokerage_id=incoming.firm
       AND si.external_id=incoming.external_id AND (si.source_key IS DISTINCT FROM '{SOURCE}'
           OR si.soft_deleted IS DISTINCT FROM false OR si.url IS DISTINCT FROM incoming.source_url)
   ) THEN 'competing_owner'
   {first_seen}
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
FROM _foundry_incoming incoming
LEFT JOIN conflicts conflict USING (firm,external_id)
LEFT JOIN credeals.cre_listings own
  ON own.brokerage_id=incoming.firm AND own.external_id=incoming.external_id"""


def _write_sql(admit_first_seen):
    updates = ",\n    ".join(f"{key}=COALESCE(target.{key}, incoming.{key})" for key in FILL_FIELDS)
    top_up = f"""\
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
)"""
    if not admit_first_seen:
        return top_up + "\nSELECT * FROM written"
    projected = ", ".join(INSERT_FIELDS)
    values = ", ".join("incoming." + name for name in INSERT_FIELDS)
    # No conflict clause: an identity that appeared after the locked partition
    # must fail the whole transaction, not become an unreviewed update.
    return top_up + f""", added AS (
  INSERT INTO credeals.cre_listings (brokerage_id, status, extra_facts, raw_data, {projected})
  SELECT incoming.firm, 'active', COALESCE(incoming.extra_facts,'{{}}'::jsonb),
         incoming.raw_data || jsonb_build_object('{HISTORY}',jsonb_build_array(incoming.payload->'evidence')),
         {values}
  FROM _foundry_partition part JOIN _foundry_incoming incoming USING (external_id)
  WHERE part.hold_reason IS NULL AND part.listing_id IS NULL
  RETURNING id, external_id
)
SELECT written.*, 'topped_up' AS action FROM written
UNION ALL
SELECT added.id, added.external_id, incoming.payload, 'added'
FROM added JOIN _foundry_incoming incoming USING (external_id)"""


def build_sql(data, binding, attempt_id):
    job_id = str(uuid.UUID(attempt_id))
    payload = _payload(data, binding, attempt_id)
    generation = sql_lit(binding["generation_id"])
    digest = sql_lit(binding["artifact_sha256"])
    # Receipts without a version predate first-seen admission and stay unchanged.
    version, action = ("'receiptVersion',2,", ",'action',w.action") if admits_first_seen(binding) else ("", "")
    # Only a listing with no earlier images may choose its main image.
    primary = "w.action='added' AND COALESCE((img->>'isPrimary')::boolean,false)" if admits_first_seen(binding) else "false"
    return f"""
BEGIN;
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL extra_float_digits=3;
{lifecycle_transaction_lock_sql()}
CREATE TEMP TABLE _foundry_incoming ON COMMIT DROP AS
{_incoming_sql(payload)};
DO $$ BEGIN
 IF (SELECT count(*) FROM _foundry_incoming) <> {len(payload)} THEN
   RAISE EXCEPTION 'Foundry owner or stage count differs';
 END IF;
{lock_ownership_sql(SOURCE)}
END $$;
CREATE TEMP TABLE _foundry_partition ON COMMIT DROP AS
WITH {_partition_sql(admits_first_seen(binding))};
CREATE TEMP TABLE _foundry_written ON COMMIT DROP AS
{_write_sql(admits_first_seen(binding))};
INSERT INTO credeals.cre_listing_documents (listing_id,doc_type,title,url)
SELECT DISTINCT ON (w.id,d->>'url') w.id,
  CASE WHEN d->>'docType' IN ('brochure','om','flyer','floor_plan','financials','rent_roll','other')
       THEN d->>'docType' ELSE 'other' END, d->>'title', d->>'url'
FROM _foundry_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'documents') d
WHERE NULLIF(d->>'url','') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM credeals.cre_listing_documents old WHERE old.listing_id=w.id AND old.url=d->>'url')
ORDER BY w.id,d->>'url',d::text;
INSERT INTO credeals.cre_listing_images (listing_id,url,is_primary,display_order)
SELECT DISTINCT ON (w.id,img->>'url') w.id,img->>'url',{primary},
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
             OR part.children IS DISTINCT FROM {child_snapshot_sql("l")}))
        OR (part.hold_reason IS NULL AND (l.status IS DISTINCT FROM 'active' OR l.deleted_at IS NOT NULL
            OR (l.raw_data - '{HISTORY}') IS DISTINCT FROM ((part.prior->'raw_data') - '{HISTORY}')
            OR NOT (l.raw_data->'{HISTORY}') @> COALESCE(part.prior#>'{{raw_data,{HISTORY}}}', '[]'::jsonb)
            OR NOT {child_snapshot_sql("l")} @> part.children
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
          'sourceKey','{SOURCE}','generationId',{generation},'artifactSha256',{digest},{version}
          'held', COALESCE((SELECT jsonb_agg(jsonb_build_object('external_id',external_id,'reason',hold_reason)
                            ORDER BY external_id) FROM _foundry_partition WHERE hold_reason IS NOT NULL),'[]'::jsonb),
          'written', COALESCE((SELECT jsonb_agg(jsonb_build_object(
             'external_id',l.external_id,'listing_id',l.id,'transaction_type',l.transaction_type,
             'digest',{_postimage_digest("l")}{action}) ORDER BY l.external_id)
             FROM _foundry_written w JOIN credeals.cre_listings l ON l.id=w.id),'[]'::jsonb)
       )::text,{sql_lit("foundry-active-peers:" + attempt_id)}
FROM credeals.cre_brokerages b WHERE b.slug='{SOURCE}';
COMMIT;
"""


def preview_sql(data, binding, attempt_id):
    """List what the first-seen policy would do, inside a read-only transaction."""
    payload = _payload(data, binding, attempt_id)
    return f"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
WITH _foundry_incoming AS MATERIALIZED (
{_incoming_sql(payload)}
), part AS (
WITH {_partition_sql(admits_first_seen(binding))}
)
SELECT jsonb_build_object(
  'staged',(SELECT count(*) FROM part),
  'would_top_up',(SELECT count(*) FROM part WHERE hold_reason IS NULL AND listing_id IS NOT NULL),
  'would_add',COALESCE((SELECT jsonb_agg(jsonb_build_object(
      'external_id',i.external_id,'source_url',i.source_url,'title',i.title,'address',i.address,
      'city',i.city,'state',i.state,'transaction_type',i.transaction_type) ORDER BY i.external_id)
    FROM part JOIN _foundry_incoming i USING (external_id)
    WHERE part.hold_reason IS NULL AND part.listing_id IS NULL),'[]'::jsonb),
  'held',COALESCE((SELECT jsonb_agg(jsonb_build_object('external_id',external_id,'reason',hold_reason)
    ORDER BY external_id) FROM part WHERE hold_reason IS NOT NULL),'[]'::jsonb))::text;
ROLLBACK;
"""


def readback_sql(binding, attempt_id):
    job_id = str(uuid.UUID(attempt_id))
    return f"""
BEGIN ISOLATION LEVEL READ COMMITTED;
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
