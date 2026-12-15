"""Batch ownership checks shared by source-qualified partial writers."""

from cre_ingest import sql_lit

CHILDREN = ("contacts", "documents", "images", "media", "links")


def child_snapshot_sql(listing):
    fields = ", ".join(
        f"'{name}',COALESCE((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) "
        f"FROM credeals.cre_listing_{name} c WHERE c.listing_id={listing}.id),'[]'::jsonb)"
        for name in CHILDREN
    )
    return f"jsonb_build_object({fields})"


def postimage_digest_sql(listing, source_index_rows):
    """Hash the exact parent, child rows and source-specific index membership."""
    return (
        "encode(sha256(convert_to(jsonb_build_object("
        f"'listing',to_jsonb({listing}),'children',{child_snapshot_sql(listing)},"
        f"'sourceIndex',COALESCE({source_index_rows},'[]'::jsonb))::text,'UTF8')),'hex')"
    )


def url_key_sql(value):
    """Recognize historical HTTP, tracking and trailing slash aliases for holds."""
    return (
        f"(regexp_replace(lower(substring({value} from '^https?://[^/?#]+')), '^http:', 'https:')"
        f" || rtrim(split_part(split_part(substring({value} from '^https?://[^/?#]+(.*)$'), '?', 1), '#', 1), '/'))"
    )


def lock_ownership_sql(source):
    """Use the ordinary writer's index-before-parent lock order."""
    firm = f"(SELECT id FROM credeals.cre_brokerages WHERE slug={sql_lit(source)})"
    return f"""
 PERFORM si.id FROM credeals.cre_source_index si WHERE si.brokerage_id={firm}
   ORDER BY si.id FOR UPDATE;
 PERFORM l.id FROM credeals.cre_listings l WHERE l.brokerage_id={firm}
   ORDER BY l.id FOR UPDATE;"""


def competing_owners_sql(incoming, offer_keys, *, listing_native_keys=None):
    """Match staged (firm, external_id, kind, value) keys to all historical owners.

    Call after locking. Retain owners with another or missing external ID,
    even if inactive, and count each owner/offer pair once across all keys.
    A caller's optional native query emits (kind, value) for listing alias l.
    """
    native = f"UNION ALL {listing_native_keys}" if listing_native_keys else ""
    return f"""
offer_keys AS MATERIALIZED ({offer_keys}),
owner_keys AS MATERIALIZED (
  SELECT l.brokerage_id AS firm, 'listing' AS owner_type, l.id AS owner_id,
         l.external_id, k.kind, k.value
  FROM credeals.cre_listings l
  CROSS JOIN LATERAL (
    SELECT 'url' AS kind, v.value
    FROM (VALUES ({url_key_sql('l.source_url')}), ({url_key_sql('l.canonical_url')})) v(value)
    {native}
  ) k
  WHERE l.brokerage_id IN (SELECT firm FROM {incoming})
  UNION ALL
  SELECT si.brokerage_id, 'index', si.id, si.external_id, 'url', {url_key_sql('si.url')}
  FROM credeals.cre_source_index si
  WHERE si.brokerage_id IN (SELECT firm FROM {incoming})
), competing_pairs AS (
  SELECT DISTINCT k.firm, k.external_id, o.owner_type, o.owner_id
  FROM offer_keys k JOIN owner_keys o ON o.firm=k.firm AND o.kind=k.kind
    AND o.value COLLATE "C"=k.value AND o.external_id IS DISTINCT FROM k.external_id
), conflicts AS (
  SELECT firm, external_id FROM competing_pairs GROUP BY firm, external_id
)"""
