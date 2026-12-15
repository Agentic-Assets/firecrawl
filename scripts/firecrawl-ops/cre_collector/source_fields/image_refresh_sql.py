"""Exact image comparison for ordinary detail observations."""


def ordinary_image_refresh_sql(image_primary, image_order):
    """Find replacements by comparing normalized image fields and their multiplicity."""
    # Compare the values in the ordinary INSERT, including the default NULL
    # for alt_text. The signed count identifies any difference in the multiset.
    return f"""-- Fresh ordinary detail has already recorded its parent and inventory
-- observations. Reuse physical image rows only after exact collection equality.
CREATE TEMP TABLE _image_replacements ON COMMIT DROP AS
WITH comparable AS MATERIALIZED (
  SELECT r.id, r.images
  FROM _child_refresh r
  WHERE r.slug <> 'jll'
    AND jsonb_typeof(r.images) = 'array' AND r.images <> '[]'::jsonb
), changed AS (
  SELECT DISTINCT listing_id
  FROM (
    SELECT i.listing_id, i.url COLLATE "C", i.is_primary, i.display_order,
           i.alt_text COLLATE "C", -1 AS delta
    FROM comparable c
    JOIN credeals.cre_listing_images i ON i.listing_id = c.id
    UNION ALL
    SELECT c.id, (x->>'url') COLLATE "C", {image_primary}, {image_order}, NULL, 1
    FROM comparable c
    CROSS JOIN LATERAL jsonb_array_elements(c.images) x
    WHERE x->>'url' IS NOT NULL
  ) AS projected
  GROUP BY listing_id, url, is_primary, display_order, alt_text
  HAVING sum(delta) <> 0
)
SELECT r.id FROM _child_refresh r
LEFT JOIN comparable c ON c.id = r.id
LEFT JOIN changed d ON d.listing_id = r.id
WHERE c.id IS NULL OR d.listing_id IS NOT NULL;

"""
