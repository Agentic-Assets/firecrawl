"""Positive-only Deal Flow transaction and exact readback primitives."""

from __future__ import annotations

import json
import re
import uuid

from cre_ingest import lifecycle_transaction_lock_sql, partial_postal_geo, sql_lit
from source_fields.cbre_dealflow_shortfall import DETAIL_REQUEST_FAILED, SCOPE, SOURCE

HISTORY = "cbreDealflowShortfallObservations"


def _parameters(projection, attempt_id):
    binding = projection["binding"]
    if not isinstance(attempt_id, str) or not re.fullmatch(r"[a-f0-9]{32}", attempt_id):
        raise ValueError("Deal Flow write attempt identity differs")
    job_id = str(uuid.UUID(hex=attempt_id))
    members = [
        {key: row[key] for key in ("external_id", "source_url", "title", "address", "city", "state", "zip", "property_type", "raw_data", "transaction_type")}
        for row in projection["rows"]
    ]
    if (binding.get("schema") != SCOPE or binding.get("source_key") != SOURCE
            or binding.get("whole_source_coverage") is not False or not members
            or binding.get("canonical_count") != len(members)
            or len({row["external_id"] for row in members}) != len(members)):
        raise ValueError("Deal Flow positive-only transaction projection differs")
    for member in members:
        member.update(partial_postal_geo(member, member["raw_data"]))
    evidence = {"binding": binding, "attempt_id": attempt_id}

    def encode(value):
        return sql_lit(json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True))

    return sql_lit(job_id), encode(evidence), encode(members), sql_lit(binding["generation_id"])


# Match only like identifiers. A row can match the same offer via several
# keys, or several different offers. Count each (owner, offer) pair once.
# Re-evaluate after locking so admission never relies on a pre-lock snapshot.
_INDEX_MATCHES = """
SELECT DISTINCT si.id, k.external_id
FROM credeals.cre_source_index si JOIN _flow_owner b ON b.id=si.brokerage_id
CROSS JOIN LATERAL (VALUES
  ('id',si.external_id), ('url',si.url), ('pv',substring(si.url from '[?&]pv=([^&#]+)'))
) v(kind,value)
JOIN _flow_keys k USING (kind,value)
WHERE si.external_id NOT LIKE 'dealflow:card:%'
"""

_LISTING_MATCHES = """
SELECT DISTINCT l.id, k.external_id
FROM credeals.cre_listings l JOIN _flow_owner b ON b.id=l.brokerage_id
CROSS JOIN LATERAL (VALUES
  ('id',l.external_id), ('url',l.source_url), ('url',l.canonical_url),
  ('pv',substring(l.source_url from '[?&]pv=([^&#]+)')),
  ('pv',substring(l.canonical_url from '[?&]pv=([^&#]+)')),
  ('pv',l.raw_data->>'listingPv'), ('pv',l.raw_data#>>'{primary,listingPv}'),
  ('pv',l.raw_data#>>'{secondary_pass,listingPv}')
) v(kind,value)
JOIN _flow_keys k USING (kind,value)
"""


def build_positive_sql(projection, attempt_id):
    """Save only uniquely matched or independently proved new canonical rows.

    The caller must separately prove both gates, exact input and target, and
    inherited checkpoint ownership before executing these statements.
    """
    job, binding, members, generation = _parameters(projection, attempt_id)
    context = projection["binding"]
    start, finish = sql_lit(context["started_at"]), sql_lit(context["finished_at"])
    return f"""
BEGIN;
SET LOCAL standard_conforming_strings=on;
{lifecycle_transaction_lock_sql()}
CREATE TEMP TABLE _flow_offer ON COMMIT DROP AS
SELECT x.*, substring(x.external_id from 10) AS pv,
    (x.raw_data#>>'{{detailUnavailable,reason}}'='{DETAIL_REQUEST_FAILED}') IS TRUE AS detail_held,
    (NOT (x.raw_data ? 'detailUnavailable')
      AND x.raw_data#>>'{{cbreDealflowCard,status}}'='Available'
      AND x.raw_data#>>'{{cbreDealflowDetail,status}}'='Available') IS TRUE AS available
FROM jsonb_to_recordset({members}::jsonb)
  AS x(external_id text, source_url text, title text, address text, city text, state text, zip text,
       property_type text, raw_data jsonb, transaction_type text, county text, cbsa_code text, cbsa_name text, geo_source text);
CREATE TEMP TABLE _flow_owner ON COMMIT DROP AS
SELECT id FROM credeals.cre_brokerages WHERE slug='cbre';
CREATE TEMP TABLE _flow_keys ON COMMIT DROP AS
SELECT p.external_id, v.kind, v.value
FROM _flow_offer p CROSS JOIN LATERAL (VALUES
    ('id',p.external_id), ('url',p.source_url), ('pv',p.pv)
) v(kind,value)
WHERE NOT p.detail_held;
-- Without the actual owner count the planner can expand every brokerage's
-- URLs and raw JSON before restricting the lock and match passes to CBRE.
ANALYZE _flow_owner;
ANALYZE _flow_keys;
DO $$ BEGIN
  IF (SELECT count(*) FROM _flow_owner) <> 1 THEN
    RAISE EXCEPTION 'Deal Flow canonical brokerage differs';
  END IF;
  PERFORM si.id FROM credeals.cre_source_index si
  WHERE si.id IN (SELECT id FROM ({_INDEX_MATCHES}) m)
  ORDER BY si.id FOR UPDATE OF si;
  PERFORM l.id FROM credeals.cre_listings l
  WHERE l.id IN (SELECT id FROM ({_LISTING_MATCHES}) m)
  ORDER BY l.id FOR UPDATE OF l;
END $$;
CREATE TEMP TABLE _flow_partition ON COMMIT DROP AS
WITH listings AS (
  SELECT p.external_id, l.id, l.external_id=p.external_id AND l.source_url=p.source_url
      AND l.deleted_at IS NULL AND l.canonical_url=p.source_url
      AND jsonb_typeof(l.raw_data)='object'
      AND (NOT (l.raw_data ? '{HISTORY}') OR (
         jsonb_typeof(l.raw_data->'{HISTORY}')='object'
         AND (NOT ((l.raw_data->'{HISTORY}') ? {generation})
            OR l.raw_data->'{HISTORY}'->{generation}=p.raw_data))) AS eligible
  FROM ({_LISTING_MATCHES}) m
  JOIN credeals.cre_listings l ON l.id=m.id
  JOIN _flow_offer p ON p.external_id=m.external_id
), targets AS (
  SELECT external_id, CASE WHEN count(*)=1 AND bool_and(eligible) THEN min(id::text)::uuid END AS listing_id
  FROM listings GROUP BY external_id
), indexed AS (
  SELECT p.external_id, bool_or((si.external_id=p.external_id AND si.url=p.source_url
    AND si.source_key='{SOURCE}' AND si.soft_deleted IS FALSE
    AND si.observation_present IS NOT FALSE) IS NOT TRUE) AS conflict
  FROM ({_INDEX_MATCHES}) m
  JOIN credeals.cre_source_index si ON si.id=m.id
  JOIN _flow_offer p ON p.external_id=m.external_id
  GROUP BY p.external_id
)
SELECT p.*,
    CASE WHEN NOT p.detail_held AND ix.conflict IS NOT TRUE THEN
      CASE WHEN t.external_id IS NULL AND ix.external_id IS NULL AND p.available
           THEN gen_random_uuid() ELSE t.listing_id END END AS listing_id,
    (NOT p.detail_held AND t.external_id IS NULL AND ix.external_id IS NULL AND p.available) AS inserted
FROM _flow_offer p
LEFT JOIN targets t USING (external_id)
LEFT JOIN indexed ix USING (external_id);
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM _flow_partition WHERE listing_id IS NOT NULL) THEN
    RAISE EXCEPTION 'Deal Flow shortfall found no safely qualified canonical row';
  END IF;
END $$;
INSERT INTO credeals.cre_scrape_jobs
    (id,brokerage_id,status,started_at,completed_at,listings_discovered,listings_scraped,listings_saved,errors_count,notes)
SELECT {job}::uuid,b.id,'partial',{start}::timestamptz,{finish}::timestamptz,
  {context['canonical_count'] + context['provisional_count']},{context['canonical_count']},
  count(p.listing_id),1,({binding}::jsonb || jsonb_build_object('members',jsonb_agg(
      jsonb_build_object('external_id',p.external_id,'listing_id',p.listing_id,'inserted',p.inserted) ORDER BY p.external_id)))::text
FROM _flow_owner b CROSS JOIN _flow_partition p GROUP BY b.id;
UPDATE credeals.cre_listings l SET title=COALESCE(l.title,p.title),
  address=CASE WHEN (l.city IS NULL OR p.city IS NULL OR lower(btrim(l.city))=lower(btrim(p.city)))
    AND (l.state IS NULL OR p.state IS NULL OR upper(btrim(l.state))=upper(btrim(p.state)))
    AND (l.zip IS NULL OR p.zip IS NULL OR btrim(l.zip)=btrim(p.zip))
    THEN COALESCE(l.address,p.address) ELSE l.address END,
  raw_data=jsonb_set(l.raw_data, '{{{HISTORY}}}',
    COALESCE(l.raw_data->'{HISTORY}','{{}}'::jsonb) || jsonb_build_object({generation},p.raw_data))
FROM _flow_partition p WHERE p.listing_id=l.id AND NOT p.inserted;
INSERT INTO credeals.cre_listings (id,brokerage_id,external_id,source_url,canonical_url,status,transaction_type,
                                 property_type,title,address,city,state,zip,county,cbsa_code,cbsa_name,geo_source,raw_data)
SELECT p.listing_id,b.id,p.external_id,p.source_url,p.source_url,'active',p.transaction_type,
       p.property_type,p.title,p.address,p.city,p.state,p.zip,p.county,p.cbsa_code,p.cbsa_name,p.geo_source,
       jsonb_build_object('sourceKey','{SOURCE}','listingPv',p.pv,'{HISTORY}',
                          jsonb_build_object({generation},p.raw_data))
FROM _flow_partition p CROSS JOIN _flow_owner b WHERE p.inserted;
COMMIT;
"""


def exact_readback_sql(projection, attempt_id):
    """Reconcile one partial job, the retained offers and newly inserted geography."""
    job, binding, members, generation = _parameters(projection, attempt_id)
    context = projection["binding"]
    return f"""
WITH job AS (
  SELECT j.notes::jsonb receipt,j.brokerage_id,j.listings_saved
  FROM credeals.cre_scrape_jobs j JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id
  WHERE j.id={job}::uuid AND b.slug='cbre' AND j.status='partial'
    AND j.started_at={sql_lit(context['started_at'])}::timestamptz
    AND j.completed_at={sql_lit(context['finished_at'])}::timestamptz
    AND j.listings_discovered={context['canonical_count'] + context['provisional_count']}
    AND j.listings_scraped={context['canonical_count']}
), offered AS (
  SELECT p.* FROM jsonb_to_recordset({members}::jsonb)
    AS p(external_id text, source_url text, raw_data jsonb, transaction_type text,
         county text, cbsa_code text, cbsa_name text, geo_source text)
), offer_counts AS (
  SELECT count(*) expected, count(DISTINCT offered.external_id) accounted,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL) emitted,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL AND (
       l.id IS NULL OR l.external_id IS DISTINCT FROM offered.external_id
       OR l.source_url IS DISTINCT FROM offered.source_url OR l.canonical_url IS DISTINCT FROM offered.source_url
       OR offered.raw_data#>>'{{detailUnavailable,reason}}'='{DETAIL_REQUEST_FAILED}'
       OR l.deleted_at IS NOT NULL OR p.inserted IS NULL
       OR (p.inserted AND (l.status IS DISTINCT FROM 'active' OR l.transaction_type IS DISTINCT FROM offered.transaction_type
          OR ROW(l.county,l.cbsa_code,l.cbsa_name,l.geo_source)
             IS DISTINCT FROM ROW(offered.county,offered.cbsa_code,offered.cbsa_name,offered.geo_source)))
       OR (l.raw_data->'{HISTORY}'->{generation}) IS DISTINCT FROM offered.raw_data)) mismatches,
    count(*) FILTER (WHERE offered.external_id IS NULL) unknown,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL AND offered.transaction_type IN ('sale','sale_or_lease')) sale,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL AND offered.transaction_type IN ('lease','sale_or_lease')) lease,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL AND offered.transaction_type = 'sale_or_lease') both,
    count(*) FILTER (WHERE p.listing_id IS NOT NULL AND p.inserted) inserted
  FROM job CROSS JOIN LATERAL jsonb_to_recordset(job.receipt->'members') AS p(external_id text,listing_id uuid,inserted bool)
  LEFT JOIN offered ON offered.external_id=p.external_id
  LEFT JOIN credeals.cre_listings l ON l.brokerage_id=job.brokerage_id AND l.id=p.listing_id
)
SELECT (SELECT count(*) FROM job WHERE receipt-'members'={binding}::jsonb
        AND listings_saved=offer_counts.emitted) AS jobs,
       offer_counts.*,
       (SELECT count(*) FROM credeals.cre_scrape_jobs WHERE id={job}::uuid) AS attempted_job,
       (SELECT count(*) FROM credeals.cre_listings l JOIN credeals.cre_brokerages b ON b.id=l.brokerage_id
         WHERE b.slug='cbre' AND (l.raw_data->'{HISTORY}') ? {generation}) AS generation_rows
FROM offer_counts
"""


def qualify_readback(observed, projection):
    """Require one exact commit and an exhaustive, disjoint target outcome."""
    expected = projection["binding"]["canonical_count"]
    [row] = observed
    if (int(row["jobs"]) != 1 or int(row["expected"]) != expected or int(row["accounted"]) != expected
            or int(row["unknown"]) != 0 or int(row["mismatches"]) != 0
            or not 0 < int(row["emitted"]) <= expected):
        raise ValueError("Deal Flow exact positive readback differs")
    emitted, sale, lease, both = (int(row[key]) for key in ("emitted", "sale", "lease", "both"))
    if int(row["attempted_job"]) != 1 or int(row["generation_rows"]) != emitted:
        raise ValueError("Deal Flow whole generation footprint differs")
    inserted = int(row["inserted"])
    if not (0 <= both <= min(sale, lease) and sale + lease - both == emitted and 0 <= inserted <= emitted):
        raise ValueError("Deal Flow readback transaction partition differs")
    return {"expected": expected, "emitted": emitted, "held": expected - emitted,
            "sale": sale, "lease": lease, "both": both, "inserted": inserted, "whole_source_coverage": False}
