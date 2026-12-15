"""Own Avison positive writes and generation-exact PostgreSQL readback."""

import uuid
from collections import defaultdict

from cre_ingest import lifecycle_transaction_lock_sql, sql_lit
from source_fields.postgres_input import (
    has_invalid_json_text,
    project_raw_display_fields,
    project_stage_display_fields,
)

from avison.partition import _owned_url, _urls, encode, stage

# Columns mapped by the ordinary production normalizer. Identity, lifecycle,
# source clocks and coordinates are guarded separately.
FILL_FIELDS = (
    "transaction_type", "property_type", "title", "address", "city", "state", "zip",
    "county", "cbsa_code", "cbsa_name", "geo_source", "market", "submarket",
    "size_sf", "lot_size_sf", "available_sf", "min_divisible_sf", "max_divisible_sf",
    "floors", "year_built", "units", "parking_spaces", "parking_ratio",
    "sale_price_usd", "sale_price_per_sf", "cap_rate", "noi", "gross_revenue", "occupancy_rate",
    "lease_rate_min", "lease_rate_max", "lease_rate_type", "term_min_months", "term_max_months",
    "description", "highlights", "amenities", "zoning", "markdown", "updated_date",
    "building_class", "property_subtype", "apn", "tenant_name", "guarantor", "lease_years_remaining",
    "price_per_unit", "grm", "price_per_acre", "num_rooms", "revpar", "clear_height_ft", "dock_doors",
    "drive_in_doors", "power_service", "rail_served",
)
CHILDREN = ("contacts", "documents", "images", "media", "links")
HISTORY = "avisonPositiveObservations"


def _payload(data, generation, digest, attempt):
    observed = defaultdict(list)
    for item in data["listings"]:
        observed[item["id"]].append(item)
    result = []
    for row in stage(data):
        row = project_stage_display_fields(row)
        identity = row["external_id"]
        aliases = {key for item in observed[identity] for key in _urls(item["rawSharpLaunch"])}
        aliases.update((_owned_url(row["source_url"]), _owned_url(row["canonical_url"])))
        evidence = {"generationId": generation, "artifactSha256": digest, "ingestAttempt": attempt,
                    "sourceArtifactSha256": data["sourceArtifactSha256"],
                    "listings": [project_raw_display_fields(item) for item in observed[identity]]}
        if not aliases or None in aliases:
            raise ValueError("Avison candidate alias missing")
        result.append({
            "row": {f: row.get(f) for f in (
                *FILL_FIELDS, "external_id", "source_url", "canonical_url", "lat", "lng",
                "source_lastmod", "canonical_key", "scraped_at", "raw_data",
            )},
            "aliases": sorted(aliases), "evidence": evidence,
            **{field: row.get(field) or [] for field in CHILDREN},
        })
    return result


def _url(value):
    """Conservatively detect historic URLs with tracking suffixes or HTTP spelling."""
    return (
        f"(regexp_replace(lower(substring({value} from '^https?://[^/?#]+')), '^http:', 'https:')"
        f" || rtrim(split_part(split_part(substring({value} from '^https?://[^/?#]+(.*)$'), '?', 1), '#', 1), '/'))"
    )


def _table_children(listing):
    fields = ", ".join(
        f"'{name}',COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) "
        f"FROM credeals.cre_listing_{name} c WHERE c.listing_id={listing}.id),'[]'::jsonb)"
        for name in CHILDREN
    )
    return f"jsonb_build_object({fields})"


def _same_geography(stored, incoming, fields=("address", "city", "state", "zip")):
    return " AND ".join(
        f"({stored}.{field} IS NULL OR {incoming}.{field} IS NULL "
        f"OR lower(btrim({stored}.{field}))=lower(btrim({incoming}.{field})))" for field in fields
    )


def _fill(field):
    expr = f"COALESCE(target.{field}, incoming.{field})"
    if field in {"address", "city", "state", "zip", "county", "cbsa_code", "cbsa_name", "geo_source"}:
        compatible = _same_geography("target", "incoming")
        if field in {"cbsa_code", "cbsa_name"}:
            compatible += (" AND target.cbsa_code IS NULL AND target.cbsa_name IS NULL "
                           "AND incoming.cbsa_code IS NOT NULL AND incoming.cbsa_name IS NOT NULL")
        return f"CASE WHEN {compatible} THEN {expr} ELSE target.{field} END"
    return expr


def build_sql(data, binding, attempt_id):
    """Partition current identities under lock and write only exact active peers."""
    job_id = str(uuid.UUID(attempt_id))
    generation = binding["generation_id"]
    payload = _payload(data, generation, binding["artifact_sha256"], attempt_id)
    if has_invalid_json_text(payload):
        raise ValueError("unrepresentable PostgreSQL text in Avison staged input")
    serialized = sql_lit(encode(payload).decode("ascii"))
    coordinates = (_same_geography("target", "incoming")
                   + " AND target.lat IS NULL AND target.lng IS NULL AND incoming.lat IS NOT NULL AND incoming.lng IS NOT NULL")
    assignments = ",\n  ".join(f"{field}={_fill(field)}" for field in FILL_FIELDS)
    projected = ", ".join(FILL_FIELDS)
    input_columns = ", ".join("staged." + field for field in FILL_FIELDS)
    return f"""
BEGIN;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL extra_float_digits=3;
SET LOCAL standard_conforming_strings=on;
{lifecycle_transaction_lock_sql()}
CREATE TEMP TABLE _avison_resolved ON COMMIT DROP AS
SELECT b.id AS firm, (jsonb_populate_record(NULL::credeals.cre_listings,p.value->'row')).*,
       p.value AS payload
FROM jsonb_array_elements({serialized}::jsonb) p(value)
JOIN credeals.cre_brokerages b ON b.slug='avison-young';
DO $$ BEGIN
  IF (SELECT count(*) FROM _avison_resolved) <> {len(payload)} THEN
    RAISE EXCEPTION 'Avison brokerage or staged records changed';
  END IF;
  -- Match the ordinary writer's index-before-parent lock order. The current
  -- brokerage's index and parents are bounded by the source, and this also
  -- protects stored historical URL owners that were absent from the feed.
  PERFORM si.id FROM credeals.cre_source_index si
    WHERE si.brokerage_id=(SELECT id FROM credeals.cre_brokerages WHERE slug='avison-young')
    ORDER BY si.id FOR UPDATE;
  PERFORM l.id FROM credeals.cre_listings l
    WHERE l.brokerage_id=(SELECT id FROM credeals.cre_brokerages WHERE slug='avison-young')
    ORDER BY l.id FOR UPDATE;
END $$;
CREATE TEMP TABLE _avison_before ON COMMIT DROP AS
-- Normalize each historical owner once under the same locks and snapshot.
-- Keep inactive, deleted and unidentified owners in the conflict set.
WITH owners AS MATERIALIZED (
  SELECT l.brokerage_id AS firm, l.external_id, {_url('u.url')} AS url
  FROM credeals.cre_listings l
  CROSS JOIN LATERAL (VALUES (l.source_url), (l.canonical_url)) u(url)
  WHERE l.brokerage_id IN (SELECT firm FROM _avison_resolved)
  UNION ALL
  SELECT si.brokerage_id, si.external_id, {_url('si.url')}
  FROM credeals.cre_source_index si
  WHERE si.brokerage_id IN (SELECT firm FROM _avison_resolved)
), aliases AS MATERIALIZED (
  SELECT s.firm, s.external_id, a.url
  FROM _avison_resolved s
  CROSS JOIN LATERAL jsonb_array_elements_text(s.payload->'aliases') a(url)
), conflicts AS (
  SELECT DISTINCT a.firm, a.external_id
  FROM aliases a JOIN owners o ON o.firm=a.firm AND o.url COLLATE "C"=a.url
    AND o.external_id IS DISTINCT FROM a.external_id
)
SELECT s.external_id, own.id AS listing_id, to_jsonb(own) AS prior,
       {_table_children("own")} AS children,
       conflict.firm IS NOT NULL OR EXISTS (
         SELECT 1 FROM credeals.cre_source_index si
         WHERE si.brokerage_id=s.firm AND si.external_id=s.external_id
           AND (si.source_key IS DISTINCT FROM 'avison-young' OR si.soft_deleted IS DISTINCT FROM false
                OR own.id IS NULL OR si.url IS DISTINCT FROM s.source_url)
       ) OR (own.id IS NOT NULL AND (
         own.deleted_at IS NOT NULL OR own.status IS DISTINCT FROM 'active'
         OR own.source_url IS DISTINCT FROM s.source_url
         OR (own.canonical_url IS NOT NULL AND NOT COALESCE(s.payload->'aliases' ? {_url("own.canonical_url")},false))
         OR jsonb_typeof(own.raw_data) IS DISTINCT FROM 'object'
         OR COALESCE(own.raw_data->>'sourceKey',own.raw_data#>>'{{primary,sourceKey}}') IS DISTINCT FROM 'avison-young'
         OR COALESCE(own.raw_data#>>'{{secondary_pass,sourceKey}}','avison-young') <> 'avison-young'
         OR (own.raw_data ? '{HISTORY}' AND jsonb_typeof(own.raw_data->'{HISTORY}') IS DISTINCT FROM 'array')
       )) AS held
FROM _avison_resolved s
LEFT JOIN conflicts conflict USING (firm,external_id)
LEFT JOIN credeals.cre_listings own ON own.brokerage_id=s.firm AND own.external_id=s.external_id;
CREATE TEMP TABLE _avison_safe ON COMMIT DROP AS
SELECT s.* FROM _avison_resolved s JOIN _avison_before b USING (external_id) WHERE NOT b.held;
UPDATE credeals.cre_listings AS target
SET
  {assignments},
  lat=CASE WHEN {coordinates} THEN incoming.lat ELSE target.lat END,
  lng=CASE WHEN {coordinates} THEN incoming.lng ELSE target.lng END,
  canonical_url=COALESCE(target.canonical_url,incoming.canonical_url),
  raw_data=jsonb_set(target.raw_data,'{{{HISTORY}}}',
      CASE WHEN COALESCE(target.raw_data->'{HISTORY}','[]'::jsonb)
                    @> jsonb_build_array(incoming.payload->'evidence')
           THEN target.raw_data->'{HISTORY}'
           ELSE COALESCE(target.raw_data->'{HISTORY}','[]'::jsonb) || jsonb_build_array(incoming.payload->'evidence') END)
FROM _avison_safe incoming
WHERE target.brokerage_id=incoming.firm AND target.external_id=incoming.external_id;
INSERT INTO credeals.cre_listings (
  brokerage_id, external_id, source_url, canonical_url, status, lat, lng, raw_data,
  scraped_at, source_lastmod, canonical_key, {projected})
SELECT staged.firm, staged.external_id, staged.source_url, staged.canonical_url, 'active',
       staged.lat, staged.lng,
       staged.raw_data || jsonb_build_object('{HISTORY}',jsonb_build_array(staged.payload->'evidence')),
       staged.scraped_at, staged.source_lastmod, staged.canonical_key, {input_columns}
FROM _avison_safe staged
JOIN _avison_before b USING (external_id)
WHERE b.listing_id IS NULL;
CREATE TEMP TABLE _avison_written ON COMMIT DROP AS
SELECT l.id, l.external_id, s.payload
FROM _avison_safe s
JOIN credeals.cre_listings l ON l.brokerage_id=s.firm AND l.external_id=s.external_id;
{_append_children()}
DO $$ BEGIN
  IF (SELECT count(*) FROM _avison_safe) <> (SELECT count(*) FROM _avison_written)
     OR EXISTS (
       SELECT 1 FROM _avison_before b
       JOIN credeals.cre_listings l ON l.id=b.listing_id
       WHERE (b.held AND (b.prior IS DISTINCT FROM to_jsonb(l) OR b.children <> {_table_children("l")}))
         OR (NOT b.held AND (l.deleted_at IS NOT NULL OR l.status IS DISTINCT FROM 'active'
            OR (l.raw_data - '{HISTORY}') IS DISTINCT FROM ((b.prior->'raw_data') - '{HISTORY}')
            OR NOT (l.raw_data->'{HISTORY}') @> COALESCE(b.prior#>'{{raw_data,{HISTORY}}}', '[]'::jsonb)
            OR NOT {_table_children("l")} @> b.children
            OR EXISTS (
               SELECT 1 FROM jsonb_each(b.prior) value(key,value)
               WHERE value.key NOT IN ('raw_data','updated_at')
                 AND value.value <> 'null'::jsonb
                 AND (to_jsonb(l)->value.key) IS DISTINCT FROM value.value
            )))
     ) THEN RAISE EXCEPTION 'Avison prior facts or complete written membership changed'; END IF;
END $$;
WITH {_digest_inputs("SELECT id FROM _avison_written")}
INSERT INTO credeals.cre_scrape_jobs (
  id, brokerage_id, status, started_at, completed_at, listings_discovered,
  listings_scraped, listings_saved, errors_count, notes, artifact_run_key
)
SELECT {sql_lit(job_id)}::uuid,b.id,'partial',
       {sql_lit(data["runMeta"]["startedAt"])}::timestamptz,{sql_lit(data["runMeta"]["finishedAt"])}::timestamptz,
       {len(payload)},{len(payload)},(SELECT count(*) FROM _avison_written),1,
       jsonb_build_object(
          'sourceKey','avison-young','generationId',{sql_lit(generation)},
          'artifactSha256',{sql_lit(binding["artifact_sha256"])},
          'held',COALESCE((SELECT jsonb_agg(external_id ORDER BY external_id) FROM _avison_before WHERE held),'[]'::jsonb),
          'written',COALESCE((SELECT jsonb_agg(jsonb_build_object(
             'external_id',l.external_id,'listing_id',l.id,'transaction_type',l.transaction_type,
             'digest',{_postimage_digest("l")}) ORDER BY l.external_id)
             FROM _avison_written a JOIN credeals.cre_listings l ON l.id=a.id),'[]'::jsonb)
       )::text,
       {sql_lit("avison-partial:" + attempt_id)}
FROM credeals.cre_brokerages b WHERE b.slug='avison-young';
COMMIT;
"""


def _digest_inputs(ids):
    """Rebuild normalized keys per statement, retaining original index rows for hashing."""
    return f"""
listing_keys AS MATERIALIZED (
  SELECT l.id, l.brokerage_id, l.external_id,
         {_url('l.source_url')} AS source, {_url('l.canonical_url')} AS canonical
  FROM credeals.cre_listings l WHERE l.id IN ({ids})
), index_keys AS MATERIALIZED (
  SELECT idx.id, idx.brokerage_id, idx.external_id, {_url('idx.url')} AS url, to_jsonb(idx) AS original
  FROM credeals.cre_source_index idx
  WHERE idx.brokerage_id IN (SELECT brokerage_id FROM listing_keys)
), membership AS MATERIALIZED (
  SELECT k.id, jsonb_agg(idx.original ORDER BY idx.id) AS records
  FROM listing_keys k JOIN index_keys idx ON idx.brokerage_id=k.brokerage_id
    AND (idx.external_id=k.external_id OR idx.url IN (k.source,k.canonical))
  GROUP BY k.id
)"""


def _postimage_digest(listing):
    index_rows = f"COALESCE((SELECT records FROM membership WHERE id={listing}.id),'[]'::jsonb)"
    return (f"encode(sha256(convert_to(jsonb_build_object('listing',to_jsonb({listing}),"
            f"'children',{_table_children(listing)},'sourceIndex',{index_rows})::text,'UTF8')),'hex')")


def _append_children():
    # Existing child records and primary/order metadata are immutable here.
    # Unkeyed contacts remain in exact source evidence.
    return """
INSERT INTO credeals.cre_listing_contacts (
  listing_id,name,title,email,phone,brokerage_name,profile_url,avatar_url,vcard_url,is_primary
)
SELECT DISTINCT ON (w.id,lower(c->>'email'),c->>'profileUrl')
  w.id,c->>'name',c->>'title',c->>'email',c->>'phone',c->>'company',
  c->>'profileUrl',c->>'avatarUrl',c->>'vcardUrl',false
FROM _avison_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'contacts') c
WHERE (NULLIF(c->>'email','') IS NOT NULL OR NULLIF(c->>'profileUrl','') IS NOT NULL)
  AND NOT EXISTS (SELECT 1 FROM credeals.cre_listing_contacts old WHERE old.listing_id=w.id
      AND (lower(old.email)=lower(c->>'email') OR old.profile_url=c->>'profileUrl'))
ORDER BY w.id,lower(c->>'email'),c->>'profileUrl',c::text;
INSERT INTO credeals.cre_listing_documents (listing_id,doc_type,title,url)
SELECT DISTINCT ON (w.id,c->>'url')
  w.id,CASE WHEN c->>'docType' IN ('brochure','om','flyer','floor_plan','financials','rent_roll','other')
            THEN c->>'docType' ELSE 'other' END,c->>'title',c->>'url'
FROM _avison_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'documents') c
WHERE NOT EXISTS (SELECT 1 FROM credeals.cre_listing_documents old WHERE old.listing_id=w.id AND old.url=c->>'url')
ORDER BY w.id,c->>'url',c::text;
INSERT INTO credeals.cre_listing_images (listing_id,url,is_primary,display_order)
SELECT DISTINCT ON (w.id,c->>'url') w.id,c->>'url',false,
  COALESCE((SELECT max(old.display_order) FROM credeals.cre_listing_images old WHERE old.listing_id=w.id),-1)
  + 1 + COALESCE((c->>'order')::int,0)
FROM _avison_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'images') c
WHERE NOT EXISTS (SELECT 1 FROM credeals.cre_listing_images old WHERE old.listing_id=w.id AND old.url=c->>'url')
ORDER BY w.id,c->>'url',c::text;
INSERT INTO credeals.cre_listing_media (listing_id,media_type,provider,url,embed_url,title)
SELECT w.id,CASE WHEN c->>'mediaType' IN ('video','virtual_tour','matterport')
                 THEN c->>'mediaType' ELSE 'other' END,c->>'provider',c->>'url',c->>'embedUrl',c->>'title'
FROM _avison_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'media') c
ON CONFLICT (listing_id,media_type,url) DO NOTHING;
INSERT INTO credeals.cre_listing_links (listing_id,link_type,url,rel)
SELECT w.id,CASE WHEN c->>'linkType' IN ('external_listing','social','map','broker_bio','document','video')
                 THEN c->>'linkType' ELSE 'other' END,c->>'url',c->>'rel'
FROM _avison_written w CROSS JOIN LATERAL jsonb_array_elements(w.payload->'links') c
ON CONFLICT (listing_id,link_type,url) DO NOTHING;
"""


def readback_sql(data, binding, attempt_id):
    """Lock before snapshot and return exact committed active postimages."""
    job_id = str(uuid.UUID(attempt_id))
    return f"""
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL extra_float_digits=3;
{lifecycle_transaction_lock_sql()}
WITH occupied AS (
  SELECT count(*) AS hits FROM credeals.cre_scrape_jobs
  WHERE id={sql_lit(job_id)}::uuid OR artifact_run_key={sql_lit("avison-partial:" + attempt_id)}
), job AS (
  SELECT j.notes::jsonb AS receipt,j.listings_saved
  FROM credeals.cre_scrape_jobs j
  JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id AND b.slug='avison-young'
  WHERE j.id={sql_lit(job_id)}::uuid AND j.artifact_run_key={sql_lit("avison-partial:" + attempt_id)}
    AND j.status='partial'
), expected AS (
  SELECT e.value AS entry
  FROM job j CROSS JOIN LATERAL jsonb_array_elements(j.receipt->'written') e(value)
), {_digest_inputs("SELECT (entry->>'listing_id')::uuid FROM expected")}, current AS (
  SELECT e.entry,l.id,l.external_id,l.transaction_type,{_postimage_digest("l")} AS digest
  FROM expected e LEFT JOIN credeals.cre_listings l ON l.id=(e.entry->>'listing_id')::uuid
    AND l.external_id=e.entry->>'external_id' AND l.status='active' AND l.deleted_at IS NULL
)
SELECT jsonb_build_object(
  'occupied',(SELECT hits FROM occupied),
  'receipt',(SELECT receipt FROM job),'saved',(SELECT listings_saved FROM job),
  'mismatches',(SELECT count(*) FROM current WHERE id IS NULL
       OR digest IS DISTINCT FROM entry->>'digest'
       OR transaction_type IS DISTINCT FROM entry->>'transaction_type'))::text;
ROLLBACK;
"""
