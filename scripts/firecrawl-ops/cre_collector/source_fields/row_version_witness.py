"""Bounded short-lived evidence of held CRE parent, index and child versions."""

MAX_WITNESS_ROWS = 4096
CHILD_TABLES = ("contacts", "documents", "images", "links", "media")


def row_version_witness_sql(protected_keys_sql):
    """Hash a bounded set of row versions, without reading held text or JSON."""
    children = "\nUNION ALL\n".join(
        f"""SELECT p.ordinal, '{child}', c.id, c.tableoid, c.xmin::text, c.ctid::text
       FROM parents p JOIN credeals.cre_listing_{child} c ON c.listing_id=p.id"""
        for child in CHILD_TABLES
    )
    return f"""
WITH protected_keys AS (
  {protected_keys_sql}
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
