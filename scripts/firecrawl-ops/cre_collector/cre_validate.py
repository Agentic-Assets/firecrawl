#!/usr/bin/env python3
"""
Read-only Supabase validation for the CRE collector.

Uses the same credential-loading and psql discovery helpers as cre_ingest.py.
Credential values are never printed. All queries run inside READ ONLY
transactions and only inspect the `credeals` listing tables/views.
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import cre_geo
from checkpoint.artifact_io import atomic_write_json
from cre_document_boilerplate import document_boilerplate_sql
from cre_ingest import (
    FOLDED_SOURCE_PREFIXES,
    INVENTORY_ONLY_SOURCE_DEFINITIONS,
    MAX_NORMALIZED_SALE_PRICE_USD,
    MIN_PLAUSIBLE_CAP_RATE,
    SOURCE_KEYS_BY_SLUG,
    SOURCE_TO_BROKERAGE,
    assert_expected_database_target,
    find_psql,
    lifecycle_transaction_lock_sql,
    load_db_url,
    psql_connection_args,
    psql_connection_env,
    source_key_sql,
)
from cre_source_policy import load_source_policy

FULL_VALIDATION_PROFILE = "full"
CHECKPOINT_PREFLIGHT_PROFILE = "checkpoint-preflight"
# Checks attributable to the brokerage a batch is loading, plus the schema contract.
BROKERAGE_PROFILE = "brokerage"
VALIDATION_AUDIT_SCOPES = {
    FULL_VALIDATION_PROFILE: "full_standalone_post_ingest_or_recovery",
    CHECKPOINT_PREFLIGHT_PROFILE: "checkpoint_before_collection_only",
    BROKERAGE_PROFILE: "one_brokerage_around_one_batch_load_only",
}
CHECKPOINT_PREFLIGHT_QUERY_NAMES = (
    "lifecycle_schema_contract",
    "source_counts",
    "duplicates",
    "bad_child_urls",
    "primary_child_conflicts",
    "orphans",
    "quality_by_source",
    "child_counts",
)

SOURCE_KEY_SQL = source_key_sql()

LISTINGS_WITH_BROKERAGE_SQL = """FROM credeals.cre_listings l
  JOIN credeals.cre_brokerages b ON b.id = l.brokerage_id"""
INDENTED_LISTINGS_WITH_BROKERAGE_SQL = LISTINGS_WITH_BROKERAGE_SQL.replace("\n", "\n  ")
QUALITY_MISSING_RAW_SQL = "raw_data IS NULL OR raw_data = '{}'::jsonb"
CLOSED_PRICE_TEXT_SQL = "lower(btrim(raw_data->>'salePriceText')) = 'closed'"

# Report-only listing-basis diagnostics over active rows: the single source for
# the validator query and the data-quality audit. The legacy rows these flag are
# not repaired here; the listing-structure sidecar owns basis.
LISTING_BASIS_MIN_MF_AVG_UNIT_SF = 300
LISTING_BASIS_MIN_MF_LARGE_COMPLEX_SF = 3000
LISTING_BASIS_MF_LARGE_COMPLEX_UNITS = 10
LISTING_BASIS_PSF_MISMATCH_TOLERANCE = 0.02
LISTING_BASIS_SIZE_LOT_TOLERANCE = 0.01
LISTING_BASIS_TINY_SIZE_SF = 100
LISTING_BASIS_MAX_NON_PORTFOLIO_PRICE_USD = 1_000_000_000

# Ordered (check name, SQL boolean over the active listing row).
LISTING_BASIS_CHECKS: tuple[tuple[str, str], ...] = (
    (
        "mf_avg_unit_size",
        f"""property_type = 'multifamily'
      AND units > 0
      AND size_sf > 0
      AND (
        size_sf::numeric / units < {LISTING_BASIS_MIN_MF_AVG_UNIT_SF}
        OR (
          size_sf < {LISTING_BASIS_MIN_MF_LARGE_COMPLEX_SF}
          AND units > {LISTING_BASIS_MF_LARGE_COMPLEX_UNITS}
        )
      )""",
    ),
    (
        "stored_psf_mismatch",
        f"""sale_price_per_sf IS NOT NULL
      AND sale_price_usd > 0
      AND size_sf > 0
      AND abs(sale_price_per_sf - sale_price_usd::numeric / size_sf)
        > {LISTING_BASIS_PSF_MISMATCH_TOLERANCE} * (sale_price_usd::numeric / size_sf)""",
    ),
    (
        "stored_psf_without_size",
        """sale_price_per_sf IS NOT NULL
      AND (size_sf IS NULL OR size_sf = 0)""",
    ),
    (
        "land_stored_psf_without_size",
        """sale_price_per_sf IS NOT NULL
      AND (size_sf IS NULL OR size_sf = 0)
      AND property_type = 'land'""",
    ),
    (
        "non_land_size_equals_lot",
        f"""property_type IS DISTINCT FROM 'land'
      AND size_sf > 0
      AND lot_size_sf > 0
      AND abs(size_sf - lot_size_sf) <= {LISTING_BASIS_SIZE_LOT_TOLERANCE} * lot_size_sf""",
    ),
    (
        "land_size_without_lot",
        """property_type = 'land'
      AND size_sf IS NOT NULL
      AND lot_size_sf IS NULL""",
    ),
    (
        "tiny_size_with_price",
        f"size_sf > 0 AND size_sf < {LISTING_BASIS_TINY_SIZE_SF} AND sale_price_usd > 0",
    ),
    (
        "cap_rate_under_2pct",
        f"cap_rate > 0 AND cap_rate < {MIN_PLAUSIBLE_CAP_RATE}",
    ),
    (
        "lease_with_sale_price",
        "transaction_type = 'lease' AND sale_price_usd IS NOT NULL",
    ),
    (
        "price_over_1b_non_portfolio",
        f"""sale_price_usd > {LISTING_BASIS_MAX_NON_PORTFOLIO_PRICE_USD}
      AND coalesce(title, '') !~* 'portfolio'""",
    ),
    (
        "closed_price_text_active",
        CLOSED_PRICE_TEXT_SQL,
    ),
)

# closed_price_text_active is a lifecycle finding, so it is informational here
# and never joins the basis warning set.
LISTING_BASIS_INFO_KEY = "closed_price_text_active"
LISTING_BASIS_WARN_KEYS = tuple(
    name for name, _ in LISTING_BASIS_CHECKS if name != LISTING_BASIS_INFO_KEY
)


def render_listing_basis_sql(
    source_key_sql_text: str,
    count_cast: str,
    *,
    include_rows_checked: bool = False,
) -> str:
    """Per-source counts for every listing-basis check over active rows.

    The validator renders text counts; the audit adds rows_checked and bigint
    counts.
    """
    rows_checked = (
        f"  count(*){count_cast} AS rows_checked,\n" if include_rows_checked else ""
    )
    counts = ",\n".join(
        f"  count(*) FILTER (\n    WHERE {condition}\n  ){count_cast} AS {name}"
        for name, condition in LISTING_BASIS_CHECKS
    )
    return f"""
WITH active AS (
  SELECT
    {source_key_sql_text} AS source_key,
    l.*
  {LISTINGS_WITH_BROKERAGE_SQL}
  WHERE l.deleted_at IS NULL AND l.status = 'active'
)
SELECT
  source_key,
{rows_checked}{counts}
FROM active
GROUP BY source_key
ORDER BY source_key;
"""

def render_coordinate_conflict_sql(source_key_sql_text: str, count_cast: str, *, detail: bool = False) -> str:
    """Active rows whose lat/lng the ingest guard would reject (AGENTIC-5133).

    SQL twin of cre_ingest.guard_row_coordinates over credeals.cre_zip_cbsa_crosswalk:
    a provider default pin, or a point whose nearest centroid within
    cre_geo.MAX_LATLNG_KM is in another state while no centroid of the listing's
    state is that close and the row's ZIP does not resolve to the point's
    state. Rows sharing a 0.25-degree cell with a same-state centroid are
    within about 39 km of it and are settled by an equality join; only the
    rest are measured, over 0.5-degree cells (+/-1 latitude, +/-4 longitude
    covers 50 km below about 77 degrees north). detail=True returns the
    rejected rows for a repair instead of per-source counts.
    """
    max_km = cre_geo.MAX_LATLNG_KM
    placeholders = " OR ".join(
        f"(round(l.lat::numeric, 4) = {lat} AND round(l.lng::numeric, 4) = {lng})"
        for lat, lng in sorted(cre_geo.PLACEHOLDER_POINTS)
    ) or "false"
    body = f"""
WITH cw AS (
  SELECT upper(btrim(state::text)) AS state, zip5, centroid_lat AS lat, centroid_lng AS lng,
         floor(centroid_lat * 2)::int AS cy, floor(centroid_lng * 2)::int AS cx,
         floor(centroid_lat * 4)::int AS fy, floor(centroid_lng * 4)::int AS fx
  FROM credeals.cre_zip_cbsa_crosswalk
  WHERE centroid_lat IS NOT NULL AND centroid_lng IS NOT NULL
),
fine_cells AS (SELECT DISTINCT state, fy, fx FROM cw),
states AS (SELECT DISTINCT state FROM cw),
listing AS (
  SELECT
    {source_key_sql_text} AS source_key,
    l.id, l.lat, l.lng,
    upper(btrim(l.state::text)) AS state,
    CASE WHEN length(regexp_replace(coalesce(l.zip, ''), '[^0-9]', '', 'g')) >= 5
         THEN left(regexp_replace(l.zip, '[^0-9]', '', 'g'), 5) END AS zip5,
    ({placeholders}) AS placeholder
  {LISTINGS_WITH_BROKERAGE_SQL}
  WHERE l.deleted_at IS NULL AND l.status = 'active'
    AND l.lat IS NOT NULL AND l.lng IS NOT NULL
),
undecided AS (
  SELECT l.*
  FROM listing l
  JOIN states s ON s.state = l.state
  WHERE NOT l.placeholder
    AND NOT EXISTS (
      SELECT 1 FROM fine_cells f
      WHERE f.state = l.state AND f.fy = floor(l.lat * 4)::int AND f.fx = floor(l.lng * 4)::int
    )
),
near AS (
  SELECT u.id, u.state AS listing_state, cw.state,
         2 * 6371.0 * asin(sqrt(
           power(sin(radians(cw.lat - u.lat) / 2), 2)
           + cos(radians(u.lat)) * cos(radians(cw.lat)) * power(sin(radians(cw.lng - u.lng) / 2), 2)
         )) AS km
  FROM undecided u
  CROSS JOIN LATERAL generate_series(floor(u.lat * 2)::int - 1, floor(u.lat * 2)::int + 1) AS gy(cy)
  CROSS JOIN LATERAL generate_series(floor(u.lng * 2)::int - 4, floor(u.lng * 2)::int + 4) AS gx(cx)
  JOIN cw ON cw.cy = gy.cy AND cw.cx = gx.cx
),
nearest AS (
  SELECT id, bool_or(state = listing_state) AS same_state_near,
         (array_agg(state ORDER BY km))[1] AS coordinates_state
  FROM near
  WHERE km < {max_km}
  GROUP BY id
),
rejected AS (
  SELECT l.source_key, l.id, l.state AS listing_state, l.lat, l.lng,
         'placeholder_point' AS reason, NULL::text AS coordinates_state
  FROM listing l
  WHERE l.placeholder
  UNION ALL
  SELECT u.source_key, u.id, u.state, u.lat, u.lng,
         'outside_listing_state', n.coordinates_state
  FROM undecided u
  JOIN nearest n ON n.id = u.id
  WHERE NOT n.same_state_near
    AND NOT EXISTS (
      SELECT 1 FROM cw z WHERE z.zip5 = u.zip5 AND z.state = n.coordinates_state
    )
)"""
    if detail:
        return body + """
SELECT id, source_key, listing_state, lat, lng, reason, coordinates_state
FROM rejected
ORDER BY source_key, id;
"""
    return body + f"""
SELECT
  source_key,
  count(*){count_cast} AS coords_rejected,
  count(*) FILTER (WHERE reason = 'placeholder_point'){count_cast} AS placeholder_point,
  count(*) FILTER (WHERE reason = 'outside_listing_state'){count_cast} AS outside_listing_state
FROM rejected
GROUP BY source_key
ORDER BY source_key;
"""


# Raw payloads may be stored flat, as a merged sale/lease pass, or beneath the
# inventory-only preservation wrapper.  Keep this ordered tuple shared by the
# read-only SQL report and its pure fixture coverage.  The first payload with
# persisted freshness evidence wins; no database column is a provenance
# fallback.
FRESHNESS_PAYLOAD_PATHS = (
    ("latestInventoryObservation",),
    ("latestInventoryObservation", "primary"),
    ("latestInventoryObservation", "secondary_pass"),
    (),
    ("primary",),
    ("secondary_pass",),
)
FRESHNESS_PROVENANCE_FIELDS = (
    "inventory_observed_at",
    "detail_observed_at",
    "generation_id",
    "detail_scope",
    "cache_disposition",
)


def _raw_payload_at(raw_data, path):
    payload = raw_data
    for key in path:
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    return payload if isinstance(payload, dict) else None


def _nonempty_string(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def persisted_freshness_provenance(raw_data, *, source_key=None):
    """Return only freshness values explicitly persisted in raw JSON data.

    ``cre_listings.scraped_at`` is deliberately absent from this interface:
    ingestion time is not evidence that the current collector observed a
    provider detail page.  Callers receive ``None`` when a persisted payload
    does not prove a field.
    """
    empty = dict.fromkeys(FRESHNESS_PROVENANCE_FIELDS)
    if not isinstance(raw_data, dict):
        return empty
    paths = FRESHNESS_PAYLOAD_PATHS
    fallback = _raw_payload_at(raw_data, ("latestDaumTitleFallbackObservation",))
    if (source_key == "daum-commercial" and raw_data.get("daumFreshnessOwner") == "title_fallback"
            and fallback is not None and fallback.get("sourceKey") == "daum-commercial"):
        paths = (("latestDaumTitleFallbackObservation",), *paths)
    daum = _raw_payload_at(raw_data, ("latestDaumUnknownTenureObservation",))
    if (source_key == "daum-commercial" and raw_data.get("daumFreshnessOwner") != "title_fallback"
            and daum is not None and daum.get("sourceKey") == "daum-commercial"
            and daum.get("daumUnknownTenure") is True):
        paths = (("latestDaumUnknownTenureObservation",), *paths)
    for path in paths:
        payload = _raw_payload_at(raw_data, path)
        if payload is None:
            continue
        provenance = payload.get("freshnessProvenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        result = {
            "inventory_observed_at": _nonempty_string(
                payload.get("inventoryObservedAt")
            ),
            "detail_observed_at": _nonempty_string(payload.get("detailObservedAt")),
            "generation_id": _nonempty_string(provenance.get("generationId")),
            "detail_scope": _nonempty_string(provenance.get("detailScope")),
            "cache_disposition": _nonempty_string(
                provenance.get("cacheDisposition")
            ),
        }
        if any(result.values()):
            return result
    return empty


def _sql_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def artifact_run_jobs_query(artifact_run_key):
    """Build the exact read-only job-footprint probe used by recovery."""
    if not re.fullmatch(r"ingest:v1:[0-9a-f]{64}", artifact_run_key or ""):
        raise ValueError("expected artifact run key is malformed")
    return f"""
SELECT count(*)::text AS matching_jobs
FROM credeals.cre_scrape_jobs
WHERE artifact_run_key = {_sql_literal(artifact_run_key)};
"""


def atomic_settlement_query(artifact_run_key, source, generation):
    """Count a job and the existence of its source generation under the lock."""
    artifact_run_jobs_query(artifact_run_key)  # Apply the shared exact-key validator.
    if (source not in SOURCE_TO_BROKERAGE or source not in load_source_policy()
            or not isinstance(generation, str) or not generation or len(generation) > 256):
        raise ValueError("invalid atomic settlement source or generation")
    # source_key_sql may return the brokerage slug itself or a folded source
    # under its mapped brokerage. Include both possible slugs; never infer a
    # narrower external-id prefix from the source.
    slugs = {source, SOURCE_TO_BROKERAGE[source][0]}
    slugs.update(slug for slug, _prefix, key in FOLDED_SOURCE_PREFIXES if key == source)
    slug_sql = ", ".join(_sql_literal(slug) for slug in sorted(slugs))
    source_sql = source_key_sql("decoded", raw_data_decoded=True)
    return f"""
SELECT (SELECT count(*) FROM credeals.cre_scrape_jobs
        WHERE artifact_run_key = {_sql_literal(artifact_run_key)})::text AS matching_jobs,
       (EXISTS (
         SELECT 1 FROM credeals.cre_listings l
         JOIN credeals.cre_brokerages b ON b.id = l.brokerage_id
         CROSS JOIN LATERAL (
           SELECT l.external_id, l.raw_data #> '{{}}'::text[] AS raw_data OFFSET 0
         ) AS decoded
         CROSS JOIN LATERAL (
           SELECT {FRESHNESS_PAYLOAD_SQL} AS payload OFFSET 0
         ) AS persisted
         CROSS JOIN LATERAL jsonb_to_record(coalesce(persisted.payload, '{{}}'::jsonb))
           AS observed("inventoryObservedAt" text, "detailObservedAt" text, "freshnessProvenance" jsonb)
         CROSS JOIN LATERAL jsonb_to_record(coalesce(observed."freshnessProvenance", '{{}}'::jsonb))
           AS provenance("generationId" text, "detailScope" text, "cacheDisposition" text)
         WHERE l.deleted_at IS NULL
           AND b.slug IN ({slug_sql})
           AND ({source_sql}) = {_sql_literal(source)}
           AND NULLIF(provenance."generationId", '') = {_sql_literal(generation)}
       ))::int::text AS matching_generations;
"""


def _raw_json_object(alias, path):
    return f"{alias}.raw_data #> '{{{','.join(path)}}}'"


def _freshness_payload_sql(alias, *, source_key_expr=None):
    branches = []
    if source_key_expr is not None:
        fallback = _raw_json_object(alias, ("latestDaumTitleFallbackObservation",))
        branches.append(
            f"WHEN {source_key_expr} = 'daum-commercial' "
            f"AND {alias}.raw_data->>'daumFreshnessOwner' = 'title_fallback' "
            f"AND jsonb_typeof({fallback}) = 'object' "
            f"AND {fallback}->>'sourceKey' = 'daum-commercial' THEN {fallback}"
        )
        payload = _raw_json_object(alias, ("latestDaumUnknownTenureObservation",))
        values = [
            f"{payload}->'inventoryObservedAt'",
            f"{payload}->'detailObservedAt'",
            *(f"{payload}->'freshnessProvenance'->'{field}'"
              for field in ("generationId", "detailScope", "cacheDisposition")),
        ]
        has_freshness = " OR ".join(
            f"(jsonb_typeof({value}) = 'string' AND NULLIF(btrim({value} #>> '{{}}'), '') IS NOT NULL)"
            for value in values
        )
        branches.append(
            f"WHEN {source_key_expr} = 'daum-commercial' "
            f"AND jsonb_typeof({payload}) = 'object' "
            f"AND {payload}->>'sourceKey' = 'daum-commercial' "
            f"AND {payload}->'daumUnknownTenure' = 'true'::jsonb "
            f"AND ({has_freshness}) THEN {payload}"
        )
    for path in FRESHNESS_PAYLOAD_PATHS:
        payload = _raw_json_object(alias, path)
        branches.append(
            f"WHEN jsonb_typeof({payload}) = 'object' AND (\n"
            f"          {payload} ? 'inventoryObservedAt' OR\n"
            f"          {payload} ? 'detailObservedAt' OR\n"
            f"          jsonb_typeof({payload}->'freshnessProvenance') = 'object'\n"
            f"        ) THEN {payload}"
        )
    return "CASE\n      " + "\n      ".join(branches) + "\n      ELSE NULL::jsonb\n    END"


FRESHNESS_PAYLOAD_SQL = _freshness_payload_sql("decoded", source_key_expr="b.slug")


DECODED_SOURCE_KEY_SQL = source_key_sql("decoded", raw_data_decoded=True)
DECODED_LISTING_SQL = """CROSS JOIN LATERAL (
    SELECT l.external_id, l.raw_data #> '{}'::text[] AS raw_data
    OFFSET 0
  ) AS decoded"""
SOURCE_COUNTS_FIELDS_SQL = f"""    {DECODED_SOURCE_KEY_SQL} AS source_key,
    b.slug AS brokerage_slug,
    l.transaction_type,
    l.scraped_at,
    NULLIF(decoded.raw_data->>'inventoryObservedAt', '')::timestamptz
      AS inventory_observed_at,
    jsonb_path_exists(decoded.raw_data, '$.**.detailUnavailable') AS detail_unavailable,
    l.deleted_at"""
SOURCE_COUNTS_BASE_SQL = f"""  SELECT
{SOURCE_COUNTS_FIELDS_SQL}
  {LISTINGS_WITH_BROKERAGE_SQL}
  {DECODED_LISTING_SQL}"""
OBSERVED_FRESHNESS_SQL = """CROSS JOIN LATERAL jsonb_to_record(
    coalesce(persisted.payload, '{}'::jsonb)
  ) AS observed(
    "inventoryObservedAt" text,
    "detailObservedAt" text,
    "freshnessProvenance" jsonb
  )"""
FRESHNESS_GENERATION_FIELDS_SQL = """    NULLIF(provenance."generationId", '') AS generation_id,
    NULLIF(provenance."detailScope", '') AS detail_scope,
    NULLIF(provenance."cacheDisposition", '') AS cache_disposition,
    NULLIF(observed."inventoryObservedAt", '')::timestamptz
      AS inventory_observed_at,
    NULLIF(observed."detailObservedAt", '')::timestamptz
      AS detail_observed_at"""
PROVENANCE_FRESHNESS_SQL = """CROSS JOIN LATERAL jsonb_to_record(
    coalesce(observed."freshnessProvenance", '{}'::jsonb)
  ) AS provenance(
    "generationId" text,
    "detailScope" text,
    "cacheDisposition" text
  )"""
FRESHNESS_GENERATIONS_RAW_SQL = f"""  SELECT
    {DECODED_SOURCE_KEY_SQL} AS source_key,
{FRESHNESS_GENERATION_FIELDS_SQL}
  {LISTINGS_WITH_BROKERAGE_SQL}
  -- Empty-path extraction preserves every JSON type while detoasting the root
  -- once. Keep this per-row fence: repeated CASE path/presence checks otherwise
  -- decompress a wide raw_data value independently. Do not materialize the full
  -- raw JSON relation; only the small final provenance projection is retained.
  {DECODED_LISTING_SQL}
  CROSS JOIN LATERAL (
    SELECT {FRESHNESS_PAYLOAD_SQL} AS payload
    OFFSET 0
  ) AS persisted
  {OBSERVED_FRESHNESS_SQL}
  {PROVENANCE_FRESHNESS_SQL}
  WHERE l.deleted_at IS NULL"""


SOURCE_POLICY = load_source_policy()
SOURCE_POLICY_SQL = ",\n".join(
    "    ({source_key}, {evidence_class}, {detail_claim})".format(
        source_key=_sql_literal(source_key),
        evidence_class=_sql_literal(entry["evidence_class"]),
        detail_claim=_sql_literal(entry["detail_claim"]),
    )
    for source_key, entry in SOURCE_POLICY.items()
)

REQUIRED_SOURCE_IDS_SQL = ",\n".join(
    f"    ({_sql_literal(source_key)})" for source_key in SOURCE_POLICY
)


INVENTORY_ONLY_DEFINITIONS_SQL = ",\n".join(
    "    ({source_key}, {slug}, {external_id_like}, {watermark_external_id})".format(
        source_key=_sql_literal(source_key),
        slug=_sql_literal(definition["slug"]),
        external_id_like=_sql_literal(definition["external_id_like"]),
        watermark_external_id=_sql_literal(
            definition["watermark_external_id"]
        ),
    )
    for source_key, definition in INVENTORY_ONLY_SOURCE_DEFINITIONS.items()
)


LIFECYCLE_SCHEMA_CONTRACT_ITEMS = (
    "cre_source_index_presence_columns",
    "cre_scrape_jobs_artifact_run_key",
    "cre_scrape_jobs_artifact_run_key_uidx",
    "cre_listing_events_lifecycle_columns",
    "cre_listing_events_lifecycle_identity_constraint",
    "cre_listing_events_non_lifecycle_uidx",
    "cre_listing_events_presence_transition_uidx",
    "cre_listing_events_scrape_job_fk_on_delete_set_null",
    "cre_listing_price_history_reconciliation_columns",
    "cre_listing_price_history_reconciliation_job_fk",
    "cre_listing_price_history_reconciliation_job_uidx",
)


# The cloud role has no access to downstream market classification data.
# Probe the effective role in the same snapshot, outside the timed frame.
_MARKET_COUNT = "SELECT 'v_cre_market_summary', count(*)::text FROM credeals.v_cre_market_summary"
_RESTRICTED_MARKET = "SELECT 'v_cre_market_summary', 'not granted'::text"
# The market summary view has no brokerage column.
_UNSCOPED_MARKET = "SELECT 'v_cre_market_summary', 'not scoped'::text"

# Group before fetching parents. Only conflicting listing IDs need a lookup.
PRIMARY_CONFLICTS_SQL = """
SELECT c.child_type, l.deleted_at IS NULL AS active, count(*)::text AS listings
FROM (
  SELECT 'contacts' AS child_type, listing_id
  FROM credeals.cre_listing_contacts
  WHERE is_primary GROUP BY listing_id HAVING count(*) > 1
  UNION ALL
  SELECT 'images', listing_id
  FROM credeals.cre_listing_images
  WHERE is_primary GROUP BY listing_id HAVING count(*) > 1
) c
JOIN credeals.cre_listings l ON l.id = c.listing_id
GROUP BY c.child_type, l.deleted_at IS NULL
"""


def _primary_conflicts(*, active, rows=PRIMARY_CONFLICTS_SQL):
    predicate = "active" if active else "NOT active"
    return f"WITH conflicts AS ({rows}) SELECT child_type, listings FROM conflicts WHERE {predicate} ORDER BY child_type;"


ENRICHMENT_QUEUE_COUNT_FIELDS = (
    "backlog_count",
    "retry_count",
    "dead_letter_count",
    "deterministic_failure_count",
    "transient_failure_count",
    "unclassified_failure_count",
)


def _enrichment_queue_health_sql(brokerage=None):
    """Count work by claimed feed; surface conflicting ownership separately."""
    backlog = "count(*)"
    matching = ""
    conflicts = ""
    queue = "FROM credeals.cre_enrichment_queue\nWHERE done_at IS NULL"
    if brokerage is not None:
        slug = _sql_literal(brokerage)
        keys = ", ".join(map(_sql_literal, sorted(SOURCE_KEYS_BY_SLUG[brokerage])))
        owns = "q.brokerage_id = b.id"
        claims = f"q.source_key IN ({keys})"
        queue = f"""FROM (
  SELECT q.source_key, q.attempts, q.last_error,
         ({owns} AND {claims}) IS TRUE AS ownership_matches
  FROM credeals.cre_enrichment_queue q
  LEFT JOIN credeals.cre_brokerages b ON b.slug = {slug}
  WHERE q.done_at IS NULL AND ({owns} OR {claims})
) relevant_queue"""
        backlog = "count(*) FILTER (WHERE ownership_matches)"
        matching = "ownership_matches AND "
        conflicts = ",\n  count(*) FILTER (WHERE NOT ownership_matches)::text AS ownership_conflict_count"
    return f"""
SELECT
  source_key,
  {backlog}::text AS backlog_count,
  count(*) FILTER (WHERE {matching}attempts < 5)::text AS retry_count,
  count(*) FILTER (WHERE {matching}attempts >= 5)::text AS dead_letter_count,
  count(*) FILTER (
    WHERE {matching}attempts >= 5
      AND last_error = 'claimed but absent from enriched artifact'
  )::text AS deterministic_failure_count,
  count(*) FILTER (
    WHERE {matching}attempts BETWEEN 1 AND 4
      AND last_error = 'claimed but absent from enriched artifact'
  )::text AS transient_failure_count,
  count(*) FILTER (
    WHERE {matching}attempts > 0
      AND last_error IS DISTINCT FROM 'claimed but absent from enriched artifact'
  )::text AS unclassified_failure_count{conflicts}
{queue}
GROUP BY source_key
ORDER BY source_key;
"""


def _bad_child_urls_sql(owned=None):
    # A plain join can regex-scan every child before filtering parents. In a
    # brokerage audit, collect active IDs once and probe the listing_id indexes.
    ids = "" if owned is None else f"""active_ids AS MATERIALIZED (
  SELECT id FROM credeals.cre_listings WHERE deleted_at IS NULL AND {owned}
), """

    def active(alias):
        if owned is not None:
            return f"WHERE {alias}.listing_id = ANY(ARRAY(SELECT id FROM active_ids))"
        return f"JOIN credeals.cre_listings l ON l.id = {alias}.listing_id\nWHERE l.deleted_at IS NULL"

    return f"""
WITH {ids}contact_urls AS (
  SELECT count(*) FILTER (WHERE c.profile_url !~* '^https?://') AS profile,
         count(*) FILTER (WHERE c.avatar_url !~* '^https?://') AS avatar,
         count(*) FILTER (WHERE c.vcard_url !~* '^https?://') AS vcard
  FROM credeals.cre_listing_contacts c
  {active('c')}
)
SELECT 'document_bad_url' AS check_name, count(*)::text AS count
FROM credeals.cre_listing_documents d
{active('d')} AND d.url !~* '^https?://'
UNION ALL
SELECT 'image_bad_url', count(*)::text
FROM credeals.cre_listing_images i
{active('i')} AND i.url !~* '^https?://'
UNION ALL
SELECT 'media_bad_url', count(*)::text
FROM credeals.cre_listing_media m
{active('m')}
  AND (m.url !~* '^https?://' OR (m.embed_url IS NOT NULL AND m.embed_url !~* '^https?://'))
UNION ALL
SELECT 'link_bad_url', count(*)::text
FROM credeals.cre_listing_links k
{active('k')} AND k.url !~* '^https?://'
UNION ALL
SELECT 'contact_bad_profile_url', profile::text FROM contact_urls
UNION ALL
SELECT 'contact_bad_avatar_url', avatar::text FROM contact_urls
UNION ALL
SELECT 'contact_bad_vcard_url', vcard::text FROM contact_urls
ORDER BY check_name;
"""


QUERIES = {
    "lifecycle_schema_contract": """
WITH contract (contract_item, ok) AS (
  VALUES
    (
      'cre_source_index_presence_columns',
      EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_source_index'
          AND column_name = 'observation_present' AND data_type = 'boolean'
          AND is_nullable = 'NO'
          AND column_default IN ('true', 'true::boolean')
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_source_index'
          AND column_name = 'presence_generation' AND data_type = 'bigint'
          AND is_nullable = 'NO'
          AND column_default IN ('0', '0::bigint')
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_source_index'
          AND column_name = 'presence_changed_at'
          AND data_type = 'timestamp with time zone'
      ) AND EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('credeals.cre_source_index')
          AND conname = 'cre_source_index_presence_generation_nonnegative'
          AND pg_get_constraintdef(oid) LIKE '%presence_generation >= 0%'
      )
    ),
    (
      'cre_scrape_jobs_artifact_run_key',
      EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_scrape_jobs'
          AND column_name = 'artifact_run_key' AND data_type = 'text'
      )
    ),
    (
      'cre_scrape_jobs_artifact_run_key_uidx',
      EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        WHERE i.indrelid = to_regclass('credeals.cre_scrape_jobs')
          AND idx.relname = 'cre_scrape_jobs_artifact_run_key_uidx'
          AND i.indisunique
          AND pg_get_indexdef(i.indexrelid) LIKE '%(brokerage_id, artifact_run_key)%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%artifact_run_key IS NOT NULL%'
      )
    ),
    (
      'cre_listing_events_lifecycle_columns',
      EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_listing_events'
          AND column_name = 'presence_generation' AND data_type = 'bigint'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_listing_events'
          AND column_name = 'reconciliation_provenance' AND data_type = 'text'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_listing_events'
          AND column_name = 'evidence_observed_at'
          AND data_type = 'timestamp with time zone'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_listing_events'
          AND column_name = 'evidence_time_semantics' AND data_type = 'text'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals' AND table_name = 'cre_listing_events'
          AND column_name = 'reconciliation_evidence_sha256' AND data_type = 'text'
      )
    ),
    (
      'cre_listing_events_lifecycle_identity_constraint',
      EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('credeals.cre_listing_events')
          AND conname = 'cre_listing_events_lifecycle_identity_required'
          AND pg_get_constraintdef(oid) LIKE '%presence_generation IS NOT NULL%'
          AND pg_get_constraintdef(oid) NOT LIKE '%scrape_job_id IS NOT NULL%'
      )
    ),
    (
      'cre_listing_events_non_lifecycle_uidx',
      EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        WHERE i.indrelid = to_regclass('credeals.cre_listing_events')
          AND idx.relname = 'cre_listing_events_idem_uq'
          AND i.indisunique
          AND pg_get_indexdef(i.indexrelid) LIKE '%scrape_job_id%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%disappeared%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%reappeared%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%scrape_job_id IS NOT NULL%'
      )
    ),
    (
      'cre_listing_events_presence_transition_uidx',
      EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        WHERE i.indrelid = to_regclass('credeals.cre_listing_events')
          AND idx.relname = 'cre_listing_events_presence_transition_uidx'
          AND i.indisunique
          AND pg_get_indexdef(i.indexrelid) LIKE '%(listing_id, event_type, presence_generation)%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%disappeared%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%reappeared%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%presence_generation IS NOT NULL%'
      )
    ),
    (
      'cre_listing_events_scrape_job_fk_on_delete_set_null',
      EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('credeals.cre_listing_events')
          AND confrelid = to_regclass('credeals.cre_scrape_jobs')
          AND contype = 'f' AND confdeltype = 'n'
          AND pg_get_constraintdef(oid) LIKE '%FOREIGN KEY (scrape_job_id)%'
      )
    ),
    (
      'cre_listing_price_history_reconciliation_columns',
      EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals'
          AND table_name = 'cre_listing_price_history'
          AND column_name = 'reconciliation_job_id' AND data_type = 'uuid'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals'
          AND table_name = 'cre_listing_price_history'
          AND column_name = 'reconciliation_provenance' AND data_type = 'text'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals'
          AND table_name = 'cre_listing_price_history'
          AND column_name = 'observed_at_semantics' AND data_type = 'text'
      ) AND EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'credeals'
          AND table_name = 'cre_listing_price_history'
          AND column_name = 'reconciliation_evidence_sha256' AND data_type = 'text'
      )
    ),
    (
      'cre_listing_price_history_reconciliation_job_fk',
      EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('credeals.cre_listing_price_history')
          AND confrelid = to_regclass('credeals.cre_scrape_jobs')
          AND contype = 'f' AND confdeltype = 'n'
          AND pg_get_constraintdef(oid) LIKE '%FOREIGN KEY (reconciliation_job_id)%'
      )
    ),
    (
      'cre_listing_price_history_reconciliation_job_uidx',
      EXISTS (
        SELECT 1
        FROM pg_index i
        JOIN pg_class idx ON idx.oid = i.indexrelid
        WHERE i.indrelid = to_regclass('credeals.cre_listing_price_history')
          AND idx.relname = 'cre_listing_price_history_reconciliation_job_uidx'
          AND i.indisunique
          AND pg_get_indexdef(i.indexrelid) LIKE '%(listing_id, reconciliation_job_id)%'
          AND pg_get_expr(i.indpred, i.indrelid) LIKE '%reconciliation_job_id IS NOT NULL%'
      )
    )
)
SELECT contract_item, CASE WHEN ok THEN 'ok' ELSE 'missing' END AS status
FROM contract
ORDER BY contract_item;
""",
    "totals": f"""
SELECT 'cre_listings_active' AS metric, count(*)::text AS value
FROM credeals.cre_listings WHERE deleted_at IS NULL
UNION ALL
SELECT 'v_cre_listings_full', count(*)::text FROM credeals.v_cre_listings_full
UNION ALL
SELECT 'v_cre_active_for_sale', count(*)::text FROM credeals.v_cre_active_for_sale
UNION ALL
SELECT 'v_cre_active_for_lease', count(*)::text FROM credeals.v_cre_active_for_lease
UNION ALL
{_MARKET_COUNT}
ORDER BY metric;
""",
    # Share the decoded root across observation/recursive-flag reads without
    # retaining the full raw payload in the materialized aggregate relation.
    "source_counts": f"""
WITH base AS (
{SOURCE_COUNTS_BASE_SQL}
),
active AS (
  SELECT * FROM base WHERE deleted_at IS NULL
),
latest AS (
  SELECT source_key,
         max(scraped_at) AS latest_scraped_at,
         max(inventory_observed_at) AS latest_inventory_observed_at
  FROM active
  GROUP BY source_key
),
soft_deleted AS (
  SELECT source_key, count(*) AS soft_deleted
  FROM base
  WHERE deleted_at IS NOT NULL
  GROUP BY source_key
)
SELECT
  a.source_key,
  min(a.brokerage_slug) AS brokerage_slug,
  count(*)::text AS active,
  count(*) FILTER (WHERE a.transaction_type = 'sale')::text AS sale,
  count(*) FILTER (WHERE a.transaction_type = 'lease')::text AS lease,
  count(*) FILTER (WHERE a.transaction_type = 'sale_or_lease')::text AS sale_or_lease,
  count(*) FILTER (WHERE a.scraped_at = latest.latest_scraped_at)::text AS latest_batch_active,
  to_char(latest.latest_scraped_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS"Z"') AS latest_scraped_at,
  count(*) FILTER (
    WHERE a.inventory_observed_at = latest.latest_inventory_observed_at
  )::text AS latest_inventory_batch_active,
  to_char(
    latest.latest_inventory_observed_at AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS latest_inventory_observed_at,
  count(*) FILTER (WHERE a.detail_unavailable)::text AS detail_unavailable,
  coalesce(max(soft_deleted.soft_deleted), 0)::text AS soft_deleted
FROM active a
JOIN latest ON latest.source_key = a.source_key
LEFT JOIN soft_deleted ON soft_deleted.source_key = a.source_key
GROUP BY a.source_key, latest.latest_scraped_at, latest.latest_inventory_observed_at
ORDER BY a.source_key;
""",
    # This is deliberately the same coverage and freshness-watermark tuple
    # recomputed by GetCREdata's producer-freshness-v2 gate. It detects changes
    # to the bound counts or maximum clocks; it is not a per-field content digest.
    "inventory_generation_fingerprints": f"""
WITH required_sources(source_id) AS (
  VALUES
{REQUIRED_SOURCE_IDS_SQL}
),
live_inventory AS (
  SELECT
    canonical.source_id,
    canonical.row_updated_at,
    coalesce(si.last_enumerated_at, canonical.last_seen_at)
      AS observation_at
  FROM (
    SELECT
      l.brokerage_id,
      l.external_id,
      l.updated_at AS row_updated_at,
      l.last_seen_at,
      {SOURCE_KEY_SQL} AS source_id
    {INDENTED_LISTINGS_WITH_BROKERAGE_SQL}
    WHERE l.deleted_at IS NULL
    -- Resolve each source once before matching the enumeration clocks.
    OFFSET 0
  ) canonical
  -- Only the latest non-null clock matters. Preserve one match even on
  -- older databases with duplicate identities or stale source assignments.
  LEFT JOIN (
    SELECT brokerage_id, external_id, source_key,
           max(last_enumerated_at) AS last_enumerated_at
    FROM credeals.cre_source_index
    GROUP BY brokerage_id, external_id, source_key
  ) si ON si.brokerage_id = canonical.brokerage_id
      AND si.external_id = canonical.external_id
      AND si.source_key = canonical.source_id
),
-- Roll up once before checking registry membership. Include unclassified
-- listings in coverage even though they have no per-source output row.
by_source AS (
  SELECT source_id, count(*) AS row_count,
         max(row_updated_at) AS updated_at, max(observation_at) AS observed_at
  FROM live_inventory
  GROUP BY source_id
),
inventory_coverage AS (
  SELECT
    coalesce(sum(row_count), 0) AS active_row_count,
    coalesce(sum(row_count) FILTER (WHERE r.source_id IS NOT NULL), 0) AS classified_row_count,
    coalesce(sum(row_count) FILTER (WHERE r.source_id IS NULL), 0) AS unclassified_row_count
  FROM by_source LEFT JOIN required_sources r USING (source_id)
)
SELECT
  required_sources.source_id AS source_key,
  coalesce(by_source.row_count, 0)::text AS row_count,
  inventory_coverage.active_row_count::text AS active_row_count,
  inventory_coverage.classified_row_count::text AS classified_row_count,
  inventory_coverage.unclassified_row_count::text AS unclassified_row_count,
  to_char(by_source.updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS"Z"') AS max_row_updated_at,
  to_char(by_source.observed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS"Z"') AS max_observation_at
FROM required_sources
LEFT JOIN by_source USING (source_id)
CROSS JOIN inventory_coverage
ORDER BY required_sources.source_id;
""",
    "freshness_generations": f"""
WITH source_policy (source_key, evidence_class, detail_claim) AS (
  VALUES
{SOURCE_POLICY_SQL}
),
-- Materialize the expensive JSON provenance projection once per active row.
-- Without this fence, PostgreSQL inlines it into every aggregate and the final
-- presentation sort, multiplying JSON extraction work enough to hit the
-- production statement timeout.
raw AS MATERIALIZED (
{FRESHNESS_GENERATIONS_RAW_SQL}
),
active AS (
  SELECT * FROM raw
  WHERE source_key IS NOT NULL
    AND generation_id IS NOT NULL
)
SELECT
  active.source_key,
  source_policy.evidence_class,
  source_policy.detail_claim,
  active.generation_id,
  coalesce(
    jsonb_agg(DISTINCT active.detail_scope)
      FILTER (WHERE active.detail_scope IS NOT NULL),
    '[]'::jsonb
  )::text AS detail_scopes,
  coalesce(
    jsonb_agg(DISTINCT active.cache_disposition)
      FILTER (WHERE active.cache_disposition IS NOT NULL),
    '[]'::jsonb
  )::text AS cache_dispositions,
  count(*)::text AS active,
  count(*) FILTER (WHERE active.inventory_observed_at IS NOT NULL)::text
    AS persisted_inventory_observed,
  count(*) FILTER (WHERE active.detail_observed_at IS NOT NULL)::text
    AS persisted_detail_observed,
  count(*) FILTER (
    WHERE source_policy.detail_claim IN (
      'current_strict_detail', 'current_property_detail'
    ) AND active.detail_observed_at IS NULL
  )::text AS missing_persisted_detail_proof,
  to_char(
    min(active.inventory_observed_at) AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS earliest_inventory_observed_at,
  to_char(
    max(active.inventory_observed_at) AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS latest_inventory_observed_at,
  to_char(
    min(active.detail_observed_at) AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS earliest_detail_observed_at,
  to_char(
    max(active.detail_observed_at) AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS latest_detail_observed_at
FROM active
LEFT JOIN source_policy USING (source_key)
GROUP BY
  active.source_key,
  source_policy.evidence_class,
  source_policy.detail_claim,
  active.generation_id;
""",
    "inventory_only_index": f"""
WITH definitions (
  source_key, brokerage_slug, external_id_like, watermark_external_id
) AS (
  VALUES
{INVENTORY_ONLY_DEFINITIONS_SQL}
),
scoped AS (
  SELECT
    definitions.source_key,
    si.soft_deleted,
    si.last_enumerated_at
  FROM definitions
  JOIN credeals.cre_brokerages b
    ON b.slug = definitions.brokerage_slug
  JOIN credeals.cre_source_index si
    ON si.brokerage_id = b.id
   AND si.source_key = definitions.source_key
   AND si.external_id LIKE definitions.external_id_like
),
watermark AS (
  SELECT
    definitions.source_key,
    max(si.last_enumerated_at) AS scope_watermark_at
  FROM definitions
  JOIN credeals.cre_brokerages b
    ON b.slug = definitions.brokerage_slug
  LEFT JOIN credeals.cre_source_index si
    ON si.brokerage_id = b.id
   AND si.source_key = definitions.source_key
   AND si.external_id = definitions.watermark_external_id
  GROUP BY definitions.source_key
),
latest AS (
  SELECT source_key, max(last_enumerated_at) AS latest_enumerated_at
  FROM scoped
  GROUP BY source_key
),
summary AS (
  SELECT
    scoped.source_key,
    count(*) FILTER (WHERE NOT scoped.soft_deleted) AS active,
    count(*) FILTER (WHERE scoped.soft_deleted) AS soft_deleted,
    count(*) FILTER (
      WHERE NOT scoped.soft_deleted
        AND scoped.last_enumerated_at = latest.latest_enumerated_at
    ) AS latest_batch_active,
    max(latest.latest_enumerated_at) AS latest_enumerated_at
  FROM scoped
  JOIN latest ON latest.source_key = scoped.source_key
  GROUP BY scoped.source_key
)
SELECT
  definitions.source_key,
  coalesce(summary.active, 0)::text AS active,
  coalesce(summary.soft_deleted, 0)::text AS soft_deleted,
  coalesce(summary.latest_batch_active, 0)::text AS latest_batch_active,
  to_char(
    summary.latest_enumerated_at AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS latest_enumerated_at,
  to_char(
    watermark.scope_watermark_at AT TIME ZONE 'UTC',
    'YYYY-MM-DD HH24:MI:SS"Z"'
  ) AS scope_watermark_at
FROM definitions
LEFT JOIN summary ON summary.source_key = definitions.source_key
LEFT JOIN watermark ON watermark.source_key = definitions.source_key
ORDER BY definitions.source_key;
""",
    "enrichment_queue_health": _enrichment_queue_health_sql(),
    "quality_by_source": f"""
WITH active AS (
  SELECT
    {SOURCE_KEY_SQL} AS source_key,
    l.*
  {LISTINGS_WITH_BROKERAGE_SQL}
  WHERE l.deleted_at IS NULL
)
SELECT
  source_key,
  count(*) FILTER (WHERE source_url IS NULL OR source_url !~* '^https?://')::text AS bad_source_url,
  count(*) FILTER (
    WHERE canonical_url IS NULL OR btrim(canonical_url) = ''
  )::text AS missing_canonical_url,
  count(*) FILTER (
    WHERE canonical_url IS NOT NULL
      AND btrim(canonical_url) <> ''
      AND canonical_url !~* '^https?://'
  )::text AS bad_canonical_url,
  count(*) FILTER (WHERE title IS NULL OR btrim(title) = '')::text AS missing_title,
  count(*) FILTER (WHERE {QUALITY_MISSING_RAW_SQL})::text AS missing_raw_data,
  count(*) FILTER (WHERE state IS NULL OR btrim(state::text) = '')::text AS missing_state,
  count(*) FILTER (WHERE state IS NOT NULL AND state::text !~ '^[A-Z]{{2}}$')::text AS invalid_state,
  count(*) FILTER (WHERE lat IS NULL OR lng IS NULL)::text AS missing_coords,
  -- AGENTIC-5133 geo coverage (report-only, not a refresh gate). The first
  -- counts rows with a ZIP or lat/lng but no CBSA, including non-metro ZIPs the
  -- crosswalk resolves without a CBSA. The second counts the same inputs where
  -- derivation never ran or found no match (geo_source NULL); it should stay
  -- near zero once the forward ingest and backfill have run.
  count(*) FILTER (
    WHERE cbsa_code IS NULL
      AND (NULLIF(btrim(zip), '') IS NOT NULL OR (lat IS NOT NULL AND lng IS NOT NULL))
  )::text AS geo_inputs_without_cbsa,
  count(*) FILTER (
    WHERE geo_source IS NULL
      AND (NULLIF(btrim(zip), '') IS NOT NULL OR (lat IS NOT NULL AND lng IS NOT NULL))
  )::text AS geo_inputs_underived,
  count(*) FILTER (WHERE lat IS NOT NULL AND (lat < -90 OR lat > 90))::text AS impossible_lat,
  count(*) FILTER (WHERE lng IS NOT NULL AND (lng < -180 OR lng > 180))::text AS impossible_lng,
  count(*) FILTER (WHERE sale_price_usd IS NOT NULL AND (sale_price_usd <= 0 OR sale_price_usd > {MAX_NORMALIZED_SALE_PRICE_USD}))::text AS sale_price_flags,
  count(*) FILTER (WHERE sale_price_per_sf IS NOT NULL AND (sale_price_per_sf <= 0 OR sale_price_per_sf > 10000))::text AS sale_psf_flags,
  count(*) FILTER (WHERE lease_rate_min IS NOT NULL AND (lease_rate_min <= 0 OR lease_rate_min > 500))::text AS lease_rate_min_flags,
  count(*) FILTER (WHERE lease_rate_max IS NOT NULL AND (lease_rate_max <= 0 OR lease_rate_max > 500))::text AS lease_rate_max_flags,
  count(*) FILTER (WHERE cap_rate IS NOT NULL AND (cap_rate <= 0 OR cap_rate >= 0.5))::text AS cap_rate_flags
FROM active
GROUP BY source_key
ORDER BY source_key;
""",
    # Report-only; closed_price_text_active is a lifecycle finding routed to the
    # lifecycle owner.
    "listing_basis_quality": render_listing_basis_sql(SOURCE_KEY_SQL, "::text"),
    # Report-only (AGENTIC-5133): rows the forward ingest would no longer stage
    # coordinates for. Should fall to zero once the legacy rows are repaired.
    "coordinate_conflicts": render_coordinate_conflict_sql(SOURCE_KEY_SQL, "::text"),
    "duplicates": f"""
WITH active AS (
  SELECT
    {SOURCE_KEY_SQL} AS source_key,
    l.brokerage_id, l.external_id, l.source_url
  {LISTINGS_WITH_BROKERAGE_SQL}
  WHERE l.deleted_at IS NULL
),
dup_external AS (
  SELECT count(*) AS groups, coalesce(sum(row_count), 0) AS rows
  FROM (
    SELECT brokerage_id, external_id, count(*) AS row_count
    FROM active
    WHERE external_id IS NOT NULL
    GROUP BY brokerage_id, external_id
    HAVING count(*) > 1
  ) s
),
dup_source AS (
  SELECT source_key, count(*) AS groups, coalesce(sum(row_count), 0) AS rows
  FROM (
    SELECT source_key, source_url, count(*) AS row_count
    FROM active
    GROUP BY source_key, source_url
    HAVING count(*) > 1
  ) s
  GROUP BY source_key
)
SELECT 'duplicate_external_id_groups' AS check_name, groups::text, rows::text, NULL::text AS source_key
FROM dup_external
UNION ALL
SELECT 'duplicate_source_url_groups', groups::text, rows::text, source_key
FROM dup_source
ORDER BY check_name, source_key NULLS FIRST;
""",
    "child_counts": f"""
WITH active AS (
  SELECT
    l.id,
    {SOURCE_KEY_SQL} AS source_key
  {LISTINGS_WITH_BROKERAGE_SQL}
  WHERE l.deleted_at IS NULL
),
child_rows AS (
  -- Count the matched join key so the existing listing_id indexes cover
  -- these totals. Documents also need the boilerplate URL predicate.
  SELECT a.source_key, 'contacts' AS child_type, count(c.listing_id) AS count
  FROM active a LEFT JOIN credeals.cre_listing_contacts c ON c.listing_id = a.id
  GROUP BY a.source_key
  UNION ALL
  SELECT a.source_key, 'documents', count(d.listing_id)
  FROM active a LEFT JOIN credeals.cre_listing_documents d ON d.listing_id = a.id
    AND NOT {document_boilerplate_sql("d.url")}
  GROUP BY a.source_key
  UNION ALL
  SELECT a.source_key, 'images', count(i.listing_id)
  FROM active a LEFT JOIN credeals.cre_listing_images i ON i.listing_id = a.id
  GROUP BY a.source_key
  UNION ALL
  SELECT a.source_key, 'media', count(m.listing_id)
  FROM active a LEFT JOIN credeals.cre_listing_media m ON m.listing_id = a.id
  GROUP BY a.source_key
  UNION ALL
  SELECT a.source_key, 'links', count(k.listing_id)
  FROM active a LEFT JOIN credeals.cre_listing_links k ON k.listing_id = a.id
  GROUP BY a.source_key
)
SELECT source_key, child_type, count::text
FROM child_rows
UNION ALL
-- Without an active parent the grouped count has no row for the first-load receipt.
SELECT 'transwestern', 'images', '0'
WHERE NOT EXISTS (SELECT 1 FROM active WHERE source_key = 'transwestern')
ORDER BY source_key, child_type;
""",
    "bad_child_urls": _bad_child_urls_sql(),
    "primary_child_conflicts": _primary_conflicts(active=True),
    "orphans": """
SELECT 'contacts' AS child_type, count(*)::text AS orphan_rows
FROM credeals.cre_listing_contacts c
LEFT JOIN credeals.cre_listings l ON l.id = c.listing_id
WHERE l.id IS NULL
UNION ALL
SELECT 'documents', count(*)::text
FROM credeals.cre_listing_documents d
LEFT JOIN credeals.cre_listings l ON l.id = d.listing_id
WHERE l.id IS NULL
UNION ALL
SELECT 'images', count(*)::text
FROM credeals.cre_listing_images i
LEFT JOIN credeals.cre_listings l ON l.id = i.listing_id
WHERE l.id IS NULL
UNION ALL
SELECT 'media', count(*)::text
FROM credeals.cre_listing_media m
LEFT JOIN credeals.cre_listings l ON l.id = m.listing_id
WHERE l.id IS NULL
UNION ALL
SELECT 'links', count(*)::text
FROM credeals.cre_listing_links k
LEFT JOIN credeals.cre_listings l ON l.id = k.listing_id
WHERE l.id IS NULL
ORDER BY child_type;
""",
    "search_smoke": """
SELECT 'industrial_tx_sale' AS smoke, count(*)::text AS rows
FROM credeals.search_cre_listings('industrial', NULL, 'TX', NULL, 'sale')
UNION ALL
SELECT 'office_sale', count(*)::text
FROM credeals.search_cre_listings('office', NULL, NULL, NULL, 'sale')
UNION ALL
SELECT 'lee', count(*)::text
FROM credeals.search_cre_listings('Lee', NULL, NULL, NULL, NULL)
UNION ALL
SELECT 'national_avenue', count(*)::text
FROM credeals.search_cre_listings('National Avenue', NULL, NULL, NULL, NULL)
ORDER BY smoke;
""",
}


# Historical child conflicts remain visible but do not describe active inventory.
# Keep this diagnostic outside QUERIES, whose rows feed operational quality gates.
HISTORICAL_PRIMARY_CHILD_CONFLICTS_QUERY = _primary_conflicts(active=False)


# Orphans have no surviving parent to attribute, and search smoke measures the
# global search surface. Neither belongs in a brokerage report.
GLOBAL_ONLY_QUERY_NAMES = frozenset(("orphans", "search_smoke"))
BROKERAGE_QUERY_NAMES = tuple(name for name in QUERIES if name not in GLOBAL_ONLY_QUERY_NAMES)

# The catalog is a cheap shared precondition. The optional probes already
# carry their own exact artifact or source binding.
_FAMILIES_WITHOUT_BROKERAGE = frozenset((
    "lifecycle_schema_contract",
    "artifact_run_jobs",
    "transwestern_image_state",
))


def _scope_to_brokerage(name, sql, brokerage, *, projected=False):
    """Add one brokerage's predicates to a family's own SQL.

    Check each anchor's count, including the repeated joins in UNION branches.
    A projected variant can omit a listings predicate only at a verified read of
    the scoped temporary relation.
    """
    if name in _FAMILIES_WITHOUT_BROKERAGE:
        return sql
    failure = f"validation family cannot be limited to one brokerage: {name}"
    if name in GLOBAL_ONLY_QUERY_NAMES:
        raise ValueError(failure)
    if name == "enrichment_queue_health":
        if sql != QUERIES[name]:
            raise ValueError(failure)
        return _enrichment_queue_health_sql(brokerage)

    slug = _sql_literal(brokerage)
    owned = f"brokerage_id = (SELECT id FROM credeals.cre_brokerages WHERE slug = {slug})"
    if name == "bad_child_urls":
        if sql != QUERIES[name]:
            raise ValueError(failure)
        return _bad_child_urls_sql(owned)
    listings = (("ON b.id = l.brokerage_id", 1, f" AND b.slug = {slug}"),)
    primary = (("WHERE is_primary", 2,
                f" AND listing_id IN (SELECT id FROM credeals.cre_listings WHERE {owned})"),)
    if projected and name in (*_SHARED_ATTRIBUTION_QUERIES, "freshness_generations"):
        projection_anchor = {
            "child_counts": f"FROM {VALIDATION_PROJECTION} l",
            "freshness_generations": f"FROM {VALIDATION_PROJECTION} observed",
        }.get(name, f"JOIN {VALIDATION_PROJECTION} p ON p.id = l.id")
        listings = ((listings[0][0], 0, ""), (projection_anchor, 1, ""))
    if projected and name == "historical_primary_child_conflicts":
        primary = (("WHERE is_primary", 0, ""), (f"TABLE {PRIMARY_SUMMARY}", 1, ""))

    predicates = {
        "totals": (
            ("FROM credeals.cre_listings WHERE deleted_at IS NULL", 1, f" AND {owned}"),
            *((f"FROM credeals.{view}", 1, f" WHERE {owned}") for view in (
                "v_cre_listings_full", "v_cre_active_for_sale", "v_cre_active_for_lease")),
        ),
        "source_counts": listings,
        "inventory_generation_fingerprints": (
            *listings, ("FROM credeals.cre_source_index", 1, f" WHERE {owned}")),
        "freshness_generations": listings,
        "inventory_only_index": (
            ("ON b.slug = definitions.brokerage_slug", 2, f" AND b.slug = {slug}"),),
        "quality_by_source": listings,
        "listing_basis_quality": listings,
        "coordinate_conflicts": listings,
        "duplicates": listings,
        "child_counts": (*listings, (
            "WHERE NOT EXISTS (SELECT 1 FROM active WHERE source_key = 'transwestern')",
            1, f" AND {slug} = 'transwestern'",
        )),
        "primary_child_conflicts": primary,
        "historical_primary_child_conflicts": primary,
    }[name]
    if name == "totals" and sql.count(_MARKET_COUNT) != 1:
        raise ValueError(failure)
    for anchor, count, predicate in predicates:
        if sql.count(anchor) != count:
            raise ValueError(failure)
        sql = sql.replace(anchor, anchor + predicate)
    return sql.replace(_MARKET_COUNT, _UNSCOPED_MARKET)


def parse_tsv(output):
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        return []
    headers = lines[0].split("\t")
    if any(not header for header in headers) or len(set(headers)) != len(headers):
        raise SystemExit("validation query output has invalid TSV headers")
    rows = []
    for line in lines[1:]:
        values = line.split("\t")
        if len(values) != len(headers):
            raise SystemExit("validation query output has malformed TSV row")
        rows.append(dict(zip(headers, values)))
    return rows


def queries_for_profile(
    profile=FULL_VALIDATION_PROFILE, *, expected_artifact_run_key=None
):
    """Select unchanged SQL; reduced preflight never substitutes for readback.

    A brokerage audit omits global-only families. The runner adds its predicates.
    """
    if not isinstance(profile, str) or profile not in VALIDATION_AUDIT_SCOPES:
        raise ValueError("unknown validation profile")
    if profile == CHECKPOINT_PREFLIGHT_PROFILE:
        if expected_artifact_run_key is not None:
            raise ValueError("artifact recovery requires the full validation profile")
        if not set(CHECKPOINT_PREFLIGHT_QUERY_NAMES).issubset(QUERIES):
            raise ValueError("checkpoint preflight query definitions are incomplete")
        return {
            name: sql
            for name, sql in QUERIES.items()
            if name in CHECKPOINT_PREFLIGHT_QUERY_NAMES
        }
    names = BROKERAGE_QUERY_NAMES if profile == BROKERAGE_PROFILE else QUERIES
    queries = {name: QUERIES[name] for name in names}
    queries["historical_primary_child_conflicts"] = (
        HISTORICAL_PRIMARY_CHILD_CONFLICTS_QUERY
    )
    if expected_artifact_run_key:
        queries["artifact_run_jobs"] = artifact_run_jobs_query(
            expected_artifact_run_key
        )
    return queries


def _require_query_families(rows, expected):
    if (
        not isinstance(rows, dict)
        or set(rows) != set(expected)
        or any(
            not isinstance(value, list)
            or any(not isinstance(row, dict) for row in value)
            for value in rows.values()
        )
    ):
        raise ValueError("validation query families are incomplete or malformed")


def _report_profile(report):
    # Existing full reports predate profile metadata and remain readable.
    if not isinstance(report, dict):
        raise TypeError("validation report must be an object")
    profile = report.get("validation_profile", FULL_VALIDATION_PROFILE)
    if not isinstance(profile, str) or profile not in VALIDATION_AUDIT_SCOPES:
        raise ValueError("unknown validation report profile")
    if ("validation_profile" in report or "audit_scope" in report) and report.get(
        "audit_scope"
    ) != VALIDATION_AUDIT_SCOPES[profile]:
        raise ValueError("validation report audit scope does not match its profile")
    if ("audit_brokerage" in report) != (profile == BROKERAGE_PROFILE):
        raise ValueError("validation report brokerage does not match its profile")
    return profile


def require_checkpoint_preflight_report(report, *, expected_profile=None, brokerage=None):
    """Fail closed on every before-report family consumed by checkpoints."""
    profile = _report_profile(report)
    if expected_profile is not None and profile != expected_profile:
        raise ValueError("validation report does not match the requested profile")
    if brokerage is not None or profile == BROKERAGE_PROFILE:
        require_brokerage_validation_report(report, brokerage)
        return profile
    queries = report.get("queries")
    if report.get("ok") is not True or not isinstance(queries, dict):
        raise ValueError("checkpoint preflight report is unavailable")
    required = set(CHECKPOINT_PREFLIGHT_QUERY_NAMES)
    if not required.issubset(queries):
        raise ValueError(
            "checkpoint preflight report is missing required query families"
        )
    _require_query_families({name: queries[name] for name in required}, required)
    if profile == CHECKPOINT_PREFLIGHT_PROFILE and set(queries) != required:
        raise ValueError("checkpoint preflight report has an unexpected query scope")
    if profile == FULL_VALIDATION_PROFILE:
        require_full_validation_report(report)
    return profile


def require_full_validation_report(report):
    """A declared reduced report cannot serve as full or recovery evidence."""
    if _report_profile(report) != FULL_VALIDATION_PROFILE:
        raise ValueError("a full validation report is required")
    if "validation_profile" in report or "audit_scope" in report:
        _require_audit_families(report, QUERIES, ("artifact_run_jobs", "atomic_settlement"))


def require_brokerage_validation_report(report, brokerage):
    """Accept the complete scoped audit for exactly the brokerage named."""
    if (
        _report_profile(report) != BROKERAGE_PROFILE
        or brokerage not in SOURCE_KEYS_BY_SLUG
        or report["audit_brokerage"] != brokerage
        or report.get("ok") is not True
    ):
        raise ValueError("a validation report for the loaded brokerage is required")
    optional = ("artifact_run_jobs",) if brokerage == "transwestern" else ()
    _require_audit_families(report, BROKERAGE_QUERY_NAMES, optional)
    fields = (*ENRICHMENT_QUEUE_COUNT_FIELDS, "ownership_conflict_count")
    for row in report["queries"]["enrichment_queue_health"]:
        counts = (row.get(field) for field in fields)
        if any(
            not isinstance(count, str) or not re.fullmatch(r"[0-9]+", count)
            for count in counts
        ):
            raise ValueError("brokerage enrichment queue counts are incomplete or malformed")


def require_audit_report(report, brokerage=None):
    """Require a full audit unless the caller names the brokerage it expects."""
    if brokerage is None:
        require_full_validation_report(report)
    else:
        require_brokerage_validation_report(report, brokerage)


def _require_audit_families(report, required, optional):
    queries = report.get("queries")
    expected = set(required)
    if isinstance(queries, dict):
        expected.update(name for name in optional if name in queries)
    _require_query_families(queries, expected)
    historical = report.get("historical_primary_child_conflicts")
    if not isinstance(historical, list) or any(
        not isinstance(row, dict) for row in historical
    ):
        raise ValueError("validation historical diagnostic is incomplete")


def _run_psql_script(psql, db_url, script, *, variables=None, timeout=None):
    """Run a closed SQL script without a parent-to-psql stdin pipe."""
    script_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix="cre-validate-",
            suffix=".sql",
            delete=False,
        ) as script_file:
            script_file.write(script)
            script_path = Path(script_file.name)
        argv = [
            psql,
            *psql_connection_args(db_url),
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
        ]
        for name, value in (variables or {}).items():
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
                raise ValueError("invalid psql variable name")
            argv.extend(("-v", f"{name}={value}"))
        argv.extend(
            (
                "-P",
                "pager=off",
                "-P",
                "footer=off",
                "-F",
                "\t",
                "-A",
                "-f",
                str(script_path),
            )
        )
        child_env = dict(psql_connection_env(db_url))
        child_env.update(
            {
                "LC_ALL": "C",
                "LC_MESSAGES": "C",
                "LC_NUMERIC": "C",
            }
        )
        from recovery.settlement_retry import run_psql_with_connect_retry

        return run_psql_with_connect_retry(
            argv,
            env=child_env,
            text=True,
            capture_output=True,
            check=False,
            **({"timeout": timeout} if timeout is not None else {}),
        )
    finally:
        if script_path is not None:
            script_path.unlink(missing_ok=True)


# Backslashes in string literals (the document boilerplate regexes in child_counts) are literal
# only with standard_conforming_strings on, so every read-only validation transaction pins it.
PIN_STRING_LITERALS = "SET LOCAL standard_conforming_strings = on;"

# Report profiles start with source_counts before these consumers. Keep
# standalone and caller-supplied SQL runnable without a session relation.
VALIDATION_PROJECTION = "pg_temp.cre_validate_listings"
PRIMARY_SUMMARY = "pg_temp.cre_validate_primary"
_SHARED_ATTRIBUTION_QUERIES = (
    "inventory_generation_fingerprints",
    "quality_by_source",
    "listing_basis_quality",
    "coordinate_conflicts",
    "duplicates",
    "child_counts",
)


def _shared_validation_queries(queries):
    """Return the narrow once-per-snapshot projection and its query variants."""
    canonical_batch = {"source_counts", "duplicates", "quality_by_source", "child_counts"}
    if any(queries.get(name) != QUERIES[name] for name in canonical_batch):
        return "", {}
    ordered_names = tuple(queries)
    shareable = set(ordered_names[ordered_names.index("source_counts") + 1 :])
    if "atomic_settlement" in queries:
        # The settlement lock requires a new snapshot so it cannot share.
        shareable.difference_update(ordered_names[ordered_names.index("atomic_settlement") :])
        if "source_counts" not in ordered_names[: ordered_names.index("atomic_settlement")]:
            return "", {}
    if canonical_batch - {"source_counts"} - shareable:
        return "", {}

    def uses_projection(name):
        return name in shareable and queries[name] == QUERIES[name]

    fields = [
        "l.id",
        SOURCE_COUNTS_FIELDS_SQL,
        f"({QUALITY_MISSING_RAW_SQL.replace('raw_data', 'decoded.raw_data')}) AS missing_raw_data",
    ]
    if uses_projection("listing_basis_quality"):
        fields.append(
            f"({CLOSED_PRICE_TEXT_SQL.replace('raw_data', 'decoded.raw_data')}) AS closed_price_text"
        )
    joins = f"  {LISTINGS_WITH_BROKERAGE_SQL}\n  {DECODED_LISTING_SQL}"
    if uses_projection("freshness_generations"):
        # Keep freshness casts and nested provenance validation in their own
        # query frame. Retain only the selected fields of the admitted payload.
        fields.extend(
            (
                'observed."inventoryObservedAt"',
                'observed."detailObservedAt"',
                'observed."freshnessProvenance"',
            )
        )
        joins += f"""
  CROSS JOIN LATERAL (
    SELECT CASE WHEN l.deleted_at IS NULL THEN {FRESHNESS_PAYLOAD_SQL} END AS payload
    OFFSET 0
  ) AS persisted
  {OBSERVED_FRESHNESS_SQL}"""
    columns = ",\n    ".join(fields)
    projection = f"SELECT\n    {columns}\n{joins}"

    variants = {
        "source_counts": QUERIES["source_counts"].replace(
            SOURCE_COUNTS_BASE_SQL,
            f"  INSERT INTO {VALIDATION_PROJECTION}\n  {projection}\n  RETURNING *",
        )
    }
    projection_join = f"""FROM credeals.cre_listings l
  JOIN {VALIDATION_PROJECTION} p ON p.id = l.id"""
    for name in _SHARED_ATTRIBUTION_QUERIES:
        if not uses_projection(name):
            continue
        if name == "child_counts":
            variants[name] = QUERIES[name].replace(SOURCE_KEY_SQL, "l.source_key").replace(
                LISTINGS_WITH_BROKERAGE_SQL, f"FROM {VALIDATION_PROJECTION} l"
            )
            continue
        sql = QUERIES[name].replace(SOURCE_KEY_SQL, "p.source_key")
        sql = sql.replace(LISTINGS_WITH_BROKERAGE_SQL, projection_join).replace(
            INDENTED_LISTINGS_WITH_BROKERAGE_SQL,
            projection_join.replace("\n", "\n  "),
        )
        if name == "quality_by_source":
            sql = sql.replace("l.*", "l.*, p.missing_raw_data").replace(
                QUALITY_MISSING_RAW_SQL, "missing_raw_data"
            )
        if name == "listing_basis_quality":
            sql = sql.replace("l.*", "l.*, p.closed_price_text").replace(
                CLOSED_PRICE_TEXT_SQL, "closed_price_text"
            )
        variants[name] = sql

    if uses_projection("freshness_generations"):
        # The same provenance expansion, casts and grouping as the direct query.
        raw = f"""  SELECT
    observed.source_key,
{FRESHNESS_GENERATION_FIELDS_SQL}
  FROM {VALIDATION_PROJECTION} observed
  {PROVENANCE_FRESHNESS_SQL}
  WHERE observed.deleted_at IS NULL"""
        variants["freshness_generations"] = QUERIES["freshness_generations"].replace(
            FRESHNESS_GENERATIONS_RAW_SQL, raw
        )
    # Keep historical conflicts out of the active gate. Reuse only when both
    # canonical frames see the same snapshot and the producer precedes its reader.
    active, historical = "primary_child_conflicts", "historical_primary_child_conflicts"
    if (uses_projection(active) and historical in shareable
            and queries[historical] == HISTORICAL_PRIMARY_CHILD_CONFLICTS_QUERY
            and ordered_names.index(active) < ordered_names.index(historical)):
        variants[active] = _primary_conflicts(
            active=True, rows=f"INSERT INTO {PRIMARY_SUMMARY} {PRIMARY_CONFLICTS_SQL} RETURNING *"
        )
        variants[historical] = _primary_conflicts(active=False, rows=f"TABLE {PRIMARY_SUMMARY}")
    return projection, variants


def _exit_psql_failure(proc):
    """A distinct exit lets a checkpoint owner wait out an unreachable database."""
    from recovery.settlement_retry import (
        EXIT_DATABASE_UNREACHABLE,
        psql_initial_connection_failed,
    )

    sys.stderr.write(proc.stderr)
    if psql_initial_connection_failed(proc.returncode, proc.stderr):
        print("database unreachable: psql never connected", file=sys.stderr)
        raise SystemExit(EXIT_DATABASE_UNREACHABLE)
    raise SystemExit(f"psql exited {proc.returncode}")


def run_query(psql, db_url, sql):
    wrapped = (
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        f"{PIN_STRING_LITERALS}\n"
        f"{sql}\n"
        "ROLLBACK;\n"
    )
    proc = _run_psql_script(psql, db_url, wrapped)
    if proc.returncode != 0:
        _exit_psql_failure(proc)
    return parse_tsv(proc.stdout), proc.stderr.strip()


QUERY_RESULT_BEGIN_PREFIX = "__CRE_VALIDATION_QUERY_BEGIN__:"
QUERY_RESULT_END_PREFIX = "__CRE_VALIDATION_QUERY_END__:"
QUERY_TIMING_BEGIN_PREFIX = "__CRE_VALIDATION_TIMING_BEGIN__:"
QUERY_TIMING_END_PREFIX = "__CRE_VALIDATION_TIMING_END__:"
QUERY_NAME_PATTERN = re.compile(r"[a-z0-9_]+")
NATIVE_TIMING_PATTERN = re.compile(
    r"Time: (?P<elapsed>[0-9]{1,20}\.[0-9]{3}) ms"
    r"(?: \((?P<display>[^\r\n()]{1,40})\))?"
)
MINUTE_TIMING_SUFFIX_PATTERN = re.compile(
    r"(?P<minutes>[0-5][0-9]):"
    r"(?P<seconds>(?:[0-5][0-9]\.[0-9]{3}|60\.000))"
)
HOUR_TIMING_SUFFIX_PATTERN = re.compile(
    r"(?P<hours>(?:[01][0-9]|2[0-3])):"
    r"(?P<minutes>[0-5][0-9]):"
    r"(?P<seconds>(?:[0-5][0-9]\.[0-9]{3}|60\.000))"
)
DAY_TIMING_SUFFIX_PATTERN = re.compile(
    r"(?P<days>[0-9]{1,10}) d "
    r"(?P<hours>(?:[01][0-9]|2[0-3])):"
    r"(?P<minutes>[0-5][0-9]):"
    r"(?P<seconds>(?:[0-5][0-9]\.[0-9]{3}|60\.000))"
)


def _query_frame_id(ordinal, name):
    if ordinal < 0 or ordinal > 999 or QUERY_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("validation query name cannot be framed safely")
    return f"{ordinal:03d}:{name}"


def _parse_frame_id(line, prefix):
    if not line.startswith(prefix):
        return None
    payload = line.removeprefix(prefix)
    match = re.fullmatch(r"([0-9]{3}):([a-z0-9_]+)", payload)
    if match is None:
        raise ValueError("malformed frame marker")
    return int(match.group(1)), match.group(2)


def parse_query_batch(output, query_names):
    """Split one psql session's marked result sets without mixing snapshots."""
    expected = list(query_names)
    chunks = {}
    current_name = None
    current_lines = []
    next_ordinal = 0
    for line in output.splitlines():
        try:
            begin = _parse_frame_id(line, QUERY_RESULT_BEGIN_PREFIX)
            end = _parse_frame_id(line, QUERY_RESULT_END_PREFIX)
        except ValueError as exc:
            raise SystemExit("validation query result framing is malformed") from exc
        if begin is not None:
            if current_name is not None or next_ordinal >= len(expected):
                raise SystemExit("validation query result framing is out of order")
            ordinal, name = begin
            if ordinal != next_ordinal or name != expected[next_ordinal]:
                raise SystemExit("validation query result framing is out of order")
            current_name = name
            current_lines = []
            continue
        if end is not None:
            if current_name is None:
                raise SystemExit("validation query result framing is out of order")
            ordinal, name = end
            if ordinal != next_ordinal or name != current_name:
                raise SystemExit("validation query result framing is out of order")
            if not any(item.strip() for item in current_lines):
                raise SystemExit("validation query result frame is empty")
            chunks[current_name] = parse_tsv("\n".join(current_lines))
            current_name = None
            current_lines = []
            next_ordinal += 1
            continue
        if current_name is None:
            if line.strip():
                raise SystemExit("unexpected psql query-result output outside frame")
            continue
        current_lines.append(line)
    if current_name is not None or next_ordinal != len(expected):
        raise SystemExit("validation query result framing is incomplete")
    return {name: chunks[name] for name in expected}


def _timing_unavailable(query_names, code):
    return {
        name: {
            "ordinal": ordinal,
            "scope": "psql_client_elapsed",
            "status": "unavailable",
            "unavailable_code": code,
        }
        for ordinal, name in enumerate(query_names)
    }


def _timing_suffix_milliseconds(display):
    for pattern, multipliers in (
        (MINUTE_TIMING_SUFFIX_PATTERN, (60_000.0, 1_000.0)),
        (HOUR_TIMING_SUFFIX_PATTERN, (3_600_000.0, 60_000.0, 1_000.0)),
        (
            DAY_TIMING_SUFFIX_PATTERN,
            (86_400_000.0, 3_600_000.0, 60_000.0, 1_000.0),
        ),
    ):
        match = pattern.fullmatch(display)
        if match is None:
            continue
        values = [float(value) for value in match.groups()]
        return sum(
            value * multiplier for value, multiplier in zip(values, multipliers)
        )
    return None


def parse_native_timing(line):
    """Parse PostgreSQL 18 PrintTiming output into finite client milliseconds."""
    match = NATIVE_TIMING_PATTERN.fullmatch(line)
    if match is None:
        return None
    elapsed_ms = float(match.group("elapsed"))
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0:
        return None
    display = match.group("display")
    if elapsed_ms < 1000.0:
        return elapsed_ms if display is None else None
    if display is None:
        return None
    display_ms = _timing_suffix_milliseconds(display)
    if display_ms is None or abs(display_ms - elapsed_ms) > 0.501:
        return None
    return elapsed_ms


def parse_query_timings(output, query_names):
    """Parse optional, separately framed psql client timing telemetry.

    Timing corruption never changes whether query results are valid. Structural
    defects degrade the complete timing map to a bounded unavailable code; a
    safely framed bad duration degrades only that query.
    """
    expected = list(query_names)
    frames = {}
    current_name = None
    current_lines = []
    next_ordinal = 0
    for line in output.splitlines():
        try:
            begin = _parse_frame_id(line, QUERY_TIMING_BEGIN_PREFIX)
            end = _parse_frame_id(line, QUERY_TIMING_END_PREFIX)
        except ValueError:
            return _timing_unavailable(expected, "timing_marker_malformed")
        if begin is not None:
            if current_name is not None or next_ordinal >= len(expected):
                return _timing_unavailable(expected, "timing_marker_out_of_order")
            ordinal, name = begin
            if ordinal != next_ordinal or name != expected[next_ordinal]:
                return _timing_unavailable(expected, "timing_marker_unknown")
            current_name = name
            current_lines = []
            continue
        if end is not None:
            if current_name is None:
                return _timing_unavailable(expected, "timing_marker_out_of_order")
            ordinal, name = end
            if ordinal != next_ordinal or name != current_name:
                return _timing_unavailable(expected, "timing_marker_out_of_order")
            frames[current_name] = [item for item in current_lines if item.strip()]
            current_name = None
            current_lines = []
            next_ordinal += 1
            continue
        if current_name is None:
            if line.strip():
                return _timing_unavailable(expected, "timing_output_unexpected")
            continue
        current_lines.append(line)
    if current_name is not None or next_ordinal != len(expected):
        return _timing_unavailable(expected, "timing_frames_incomplete")

    timings = {}
    for ordinal, name in enumerate(expected):
        lines = frames[name]
        base = {"ordinal": ordinal, "scope": "psql_client_elapsed"}
        if not lines:
            timings[name] = {
                **base,
                "status": "unavailable",
                "unavailable_code": "timing_missing",
            }
            continue
        if len(lines) != 1:
            timings[name] = {
                **base,
                "status": "unavailable",
                "unavailable_code": "timing_duplicate",
            }
            continue
        elapsed_ms = parse_native_timing(lines[0])
        if elapsed_ms is None:
            lowered = lines[0].lower()
            code = (
                "timing_nonfinite"
                if lowered.startswith("time:")
                and any(token in lowered for token in ("nan", "inf"))
                else "timing_malformed"
            )
            timings[name] = {
                **base,
                "status": "unavailable",
                "unavailable_code": code,
            }
            continue
        timings[name] = {
            **base,
            "status": "available",
            "elapsed_ms": elapsed_ms,
        }
    return timings


def _supports_shared_validation_projection(db_url):
    """Use session state only on supported direct or session-pooler URLs."""
    if not db_url:
        return False
    try:
        target = urlsplit(db_url)
        host = target.hostname or ""
        return target.port in (None, 5432) and (
            re.fullmatch(r"db\.[a-z0-9]{20}\.supabase\.co", host) is not None
            or host.endswith(".pooler.supabase.com")
        )
    except ValueError:
        return False


def _build_query_batch_script(queries, *, share_projection=False, brokerage=None):
    projection, variants = _shared_validation_queries(queries) if share_projection else ("", {})
    if brokerage is not None:
        queries = {name: _scope_to_brokerage(name, sql, brokerage) for name, sql in queries.items()}
        # source_counts fills the projection the other variants read.
        variants = {name: _scope_to_brokerage(name, sql, brokerage, projected=name != "source_counts")
                    for name, sql in variants.items()}
    shared_primary = "historical_primary_child_conflicts" in variants
    statements = [r"\o :CRE_VALIDATION_RESULTS"]
    if variants:
        # CREATE is outside the read-only snapshot; the empty relation contains
        # no data until source_counts fills it inside the snapshot. PostgreSQL
        # allows INSERT on an existing temporary relation in READ ONLY mode.
        statements.extend((
            (
                "SELECT NOT pg_is_in_recovery() "
                "AND NOT current_setting('default_transaction_read_only')::boolean "
                "AND has_database_privilege(current_database(), 'TEMP') "
                r"AS share_validation_projection \gset"
            ),
            r"\if :share_validation_projection",
            f"CREATE TEMP TABLE {VALIDATION_PROJECTION} AS\n{projection}\nWITH NO DATA;",
        ))
        if shared_primary:
            statements.append(f"CREATE TEMP TABLE {PRIMARY_SUMMARY} (child_type text, active boolean, listings text);")
        statements.append(r"\endif")
    statements.extend((
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;",
        PIN_STRING_LITERALS,
    ))
    for ordinal, (name, sql) in enumerate(queries.items()):
        if name == "totals" and sql == QUERIES["totals"]:
            statements.append(r"SELECT current_user='cre_cloud_collector' AS cloud_role \gset")
            restricted = sql.replace(_MARKET_COUNT, _RESTRICTED_MARKET)
            sql = f"\\if :cloud_role\n{restricted}\n\\else\n{sql}\n\\endif"
        if name == "atomic_settlement":
            # Finish the ordinary consistent snapshot. A new READ COMMITTED
            # transaction takes a fresh statement snapshot *after* the lock.
            statements.extend(("ROLLBACK;", "BEGIN TRANSACTION ISOLATION LEVEL READ COMMITTED READ ONLY;",
                               PIN_STRING_LITERALS, "SET LOCAL lock_timeout = '30s';",
                               lifecycle_transaction_lock_sql().removesuffix(";")
                               + rf" \g {os.devnull}"))
        if name in variants:
            sql = "\n".join((
                r"\if :share_validation_projection", variants[name], r"\else", sql, r"\endif"
            ))
        frame_id = _query_frame_id(ordinal, name)
        statements.extend(
            (
                f"\\echo {QUERY_TIMING_BEGIN_PREFIX}{frame_id}",
                f"\\qecho {QUERY_RESULT_BEGIN_PREFIX}{frame_id}",
                r"\timing on",
                sql,
                r"\timing off",
                f"\\qecho {QUERY_RESULT_END_PREFIX}{frame_id}",
                f"\\echo {QUERY_TIMING_END_PREFIX}{frame_id}",
            )
        )
        if name == "source_counts" and variants:
            # Autovacuum cannot see session-local tables. Without statistics
            # the planner estimates very few active rows and probes each
            # child index once per listing. Keep setup outside result frames.
            statements.extend((
                r"\if :share_validation_projection",
                f"ANALYZE {VALIDATION_PROJECTION} (id, deleted_at, source_key);",
                r"\endif",
            ))
    statements.append("ROLLBACK;")
    if variants:
        statements.append(r"\if :share_validation_projection")
        if shared_primary:
            statements.append(f"DROP TABLE {PRIMARY_SUMMARY};")
        statements.extend((f"DROP TABLE {VALIDATION_PROJECTION};", r"\endif"))
    statements.append(r"\o")
    return "\n".join(statements) + "\n"


def run_queries_with_timings(psql, db_url, queries, *, brokerage=None):
    """Run one read-only snapshot with isolated result and timing channels."""
    script = _build_query_batch_script(
        queries,
        share_projection=_supports_shared_validation_projection(db_url),
        brokerage=brokerage,
    )
    with tempfile.TemporaryDirectory(prefix="cre-validate-results-") as temp_dir:
        result_path = Path(temp_dir) / "query-results.tsv"
        result_path.touch(mode=0o600)
        proc = _run_psql_script(
            psql,
            db_url,
            script,
            variables={"CRE_VALIDATION_RESULTS": str(result_path)},
        )
        if proc.returncode != 0:
            _exit_psql_failure(proc)
        result_output = result_path.read_text(encoding="utf-8")
    rows = parse_query_batch(result_output, queries)
    timings = parse_query_timings(proc.stdout, queries)
    return rows, timings, proc.stderr.strip()


def run_queries(psql, db_url, queries):
    """Run all validation queries in one repeatable-read, read-only snapshot.

    The complete validation program is intentionally fed from a seekable file,
    rather than ``subprocess.run(input=...)``.  The latter can deadlock when a
    large multi-query script is still being written while psql fills its stdout
    pipe with an early result set.  A file lets psql read independently while
    Python drains stdout through ``communicate``.
    """
    rows, _timings, stderr = run_queries_with_timings(psql, db_url, queries)
    return rows, stderr


def normalize_warning(stderr):
    if not stderr:
        return None
    if "collation version mismatch" in stderr:
        return (
            "database collation version mismatch warning "
            "(known project-level warning; validation queries still completed)"
        )
    return " ".join(line.strip() for line in stderr.splitlines() if line.strip())


def markdown_table(rows):
    if not rows:
        return "_No rows._\n"
    headers = list(rows[0].keys())
    out = ["| " + " | ".join(headers) + " |"]
    out.append("|" + "|".join("---" for _ in headers) + "|")
    for row in rows:
        values = (
            "" if row.get(header) is None else str(row.get(header))
            for header in headers
        )
        out.append("| " + " | ".join(values) + " |")
    return "\n".join(out) + "\n"


def render_markdown(report):
    generated = report["generated_at"]
    env_path = report["env_file"]
    parts = [
        "# CRE Collector Read-Only Validation",
        "",
        f"Generated: `{generated}`.",
        f"Credentials source file: `{env_path}`. Values were not printed.",
        "",
    ]
    if report.get("validation_profile") == CHECKPOINT_PREFLIGHT_PROFILE:
        parts.extend(
            [
                "Reduced checkpoint before-collection audit only. This is not full validation or freshness proof.",
                "",
            ]
        )
    if report.get("validation_profile") == BROKERAGE_PROFILE:
        parts.extend(
            [
                f"Audit of brokerage `{report['audit_brokerage']}` only. This is not a full audit.",
                "",
            ]
        )
    if report.get("psql_warnings"):
        parts.extend(["## psql Warnings", ""])
        for warning in report["psql_warnings"]:
            parts.append(f"- {warning}")
        parts.append("")

    if report.get("query_timings"):
        timing_rows = []
        for query_name, timing in report["query_timings"].items():
            timing_rows.append(
                {
                    "query": query_name,
                    "ordinal": timing["ordinal"],
                    "scope": timing["scope"],
                    "status": timing["status"],
                    "elapsed_ms": timing.get("elapsed_ms"),
                    "unavailable_code": timing.get("unavailable_code"),
                }
            )
        parts.extend(
            [
                "## Query Timings",
                "",
                "Elapsed values are psql client timings, not pure server execution times.",
                "",
                markdown_table(timing_rows),
                "",
            ]
        )

    labels = {
        "lifecycle_schema_contract": "Lifecycle Schema Contract",
        "totals": "Totals",
        "source_counts": "Source Counts",
        "inventory_generation_fingerprints": "Inventory Generation Fingerprints",
        "freshness_generations": "Freshness Generations",
        "inventory_only_index": "Inventory-Only Source Index",
        "enrichment_queue_health": "Enrichment Queue Health",
        "quality_by_source": "Quality By Source",
        "listing_basis_quality": "Listing Basis Quality",
        "coordinate_conflicts": "Coordinate Conflicts",
        "duplicates": "Duplicate Checks",
        "child_counts": "Child Counts",
        "bad_child_urls": "Bad Child URLs",
        "primary_child_conflicts": "Primary Child Conflicts",
        "orphans": "Child Orphans",
        "search_smoke": "Search Smoke",
        "artifact_run_jobs": "Artifact Run Jobs",
        "atomic_settlement": "Atomic Settlement Fence",
    }
    for key in report["queries"]:
        parts.extend(
            [f"## {labels[key]}", "", markdown_table(report["queries"][key]), ""]
        )
    if "historical_primary_child_conflicts" in report:
        parts.extend(
            [
                "## Historical Primary Child Conflicts (Soft-Deleted Listings)",
                "",
                "Diagnostic only; historical child rows are preserved.",
                "",
                markdown_table(report["historical_primary_child_conflicts"]),
                "",
            ]
        )
    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file", default=None, help="env file holding POSTGRES_URL*"
    )
    parser.add_argument(
        "--expected-db-target-sha256",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--expected-artifact-run-key",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--expected-ingest-attempt", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--expected-settlement-source", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--expected-settlement-generation", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--out", default=None, help="optional output path")
    parser.add_argument("--transwestern-image-state", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--profile",
        choices=tuple(VALIDATION_AUDIT_SCOPES),
        default=FULL_VALIDATION_PROFILE,
        help="full by default; checkpoint-preflight is a reduced before-collection audit only; "
             "brokerage checks one brokerage around one batch load",
    )
    parser.add_argument("--brokerage", choices=tuple(sorted(SOURCE_KEYS_BY_SLUG)), default=None,
                        help="the one brokerage slug a brokerage profile audits")
    args = parser.parse_args()
    if (args.brokerage is not None) != (args.profile == BROKERAGE_PROFILE):
        parser.error("the brokerage profile and --brokerage must be supplied together")
    if args.expected_ingest_attempt is not None and (
        not re.fullmatch(r"[a-f0-9]{32}", args.expected_ingest_attempt)
        or not args.expected_artifact_run_key or not args.expected_db_target_sha256
        or args.profile != FULL_VALIDATION_PROFILE
    ):
        parser.error("ingest attempt requires bound full validation")
    if (args.expected_settlement_source is None) != (args.expected_settlement_generation is None):
        parser.error("settlement source and generation must be supplied together")
    if args.expected_settlement_source is not None and args.expected_ingest_attempt is None:
        parser.error("atomic settlement requires a bound ingest attempt")
    if args.transwestern_image_state and (
        args.profile == CHECKPOINT_PREFLIGHT_PROFILE or args.brokerage not in (None, "transwestern")
        or not args.expected_artifact_run_key or not args.expected_db_target_sha256
    ):
        parser.error("Transwestern image state requires bound full or Transwestern validation")
    if args.brokerage and args.expected_artifact_run_key and not args.transwestern_image_state:
        parser.error("a brokerage audit accepts an artifact probe only for Transwestern image state")
    try:
        queries = queries_for_profile(
            args.profile, expected_artifact_run_key=args.expected_artifact_run_key
        )
        if args.expected_settlement_source is not None:
            queries["atomic_settlement"] = atomic_settlement_query(
                args.expected_artifact_run_key, args.expected_settlement_source,
                args.expected_settlement_generation)
        if args.transwestern_image_state:
            from cre_transwestern_image_sql import image_state_query
            queries["transwestern_image_state"] = image_state_query() + ";"
    except ValueError as exc:
        parser.error(str(exc))

    db_url, env_path = load_db_url(args.env_file)
    assert_expected_database_target(db_url, args.expected_db_target_sha256)
    psql = find_psql()
    report = {
        "ok": True,
        "validation_profile": args.profile,
        "audit_scope": VALIDATION_AUDIT_SCOPES[args.profile],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "env_file": env_path,
        "queries": {},
        "query_timings": {},
        "psql_warnings": [],
    }
    if args.brokerage is not None:
        report["audit_brokerage"] = args.brokerage
    if args.expected_ingest_attempt is not None:
        report["artifact_run_probe"] = {
            "database_target_sha256": args.expected_db_target_sha256,
            "artifact_run_key_sha256": hashlib.sha256(args.expected_artifact_run_key.encode("utf-8")).hexdigest(),
            "attempt_id": args.expected_ingest_attempt,
        }
    if args.expected_settlement_source is not None:
        report["atomic_settlement_probe"] = {
            **report["artifact_run_probe"], "source": args.expected_settlement_source,
            "generation_id": args.expected_settlement_generation,
        }
    report["queries"], report["query_timings"], stderr = run_queries_with_timings(
        psql, db_url, queries, brokerage=args.brokerage
    )
    _require_query_families(report["queries"], queries)
    if args.transwestern_image_state:
        report["transwestern_image_state"] = report["queries"].pop("transwestern_image_state")
    if args.profile != CHECKPOINT_PREFLIGHT_PROFILE:
        report["historical_primary_child_conflicts"] = report["queries"].pop(
            "historical_primary_child_conflicts"
        )
    warning = normalize_warning(stderr)
    if warning:
        report["psql_warnings"].append(warning)

    if args.out:
        path = Path(args.out)
        if args.format == "json":
            # Persist the evidence before the checkpoint owner can clear audit debt.
            atomic_write_json(path, report)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render_markdown(report))
        print(f"wrote validation report: {path}", file=sys.stderr)
    elif args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        print(render_markdown(report))


if __name__ == "__main__":
    main()
