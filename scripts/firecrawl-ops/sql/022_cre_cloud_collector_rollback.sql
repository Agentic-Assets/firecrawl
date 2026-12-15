\set ON_ERROR_STOP on
-- AGENTIC-6915. Drain the service first. This does not undo committed listings.
-- Keep the login disabled even if the drain check or revocation fails.
ALTER ROLE cre_cloud_collector NOLOGIN;
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';
DO $rollback$
DECLARE
  p record;
BEGIN
  IF EXISTS (SELECT FROM pg_stat_activity WHERE usename='cre_cloud_collector') THEN
    RAISE EXCEPTION 'Drain collector sessions first';
  END IF;
  FOR p IN SELECT tablename, policyname FROM pg_policies
    WHERE schemaname='credeals' AND roles=ARRAY['cre_cloud_collector']::name[]
      AND policyname IN ('cloud_read','cloud_insert','cloud_update','cloud_replace')
  LOOP
    EXECUTE format('DROP POLICY %I ON credeals.%I', p.policyname, p.tablename);
  END LOOP;
END
$rollback$;
REVOKE EXECUTE ON FUNCTION credeals.search_cre_listings(text,text,text,text,text),
  credeals.cre_listing_market_evidence_exclusion_v1(text,text,text,text,text,text,text[],text,text)
  FROM cre_cloud_collector;
REVOKE SELECT, INSERT, UPDATE, DELETE ON
  credeals.cre_brokerages, credeals.cre_source_baseline, credeals.cre_enrichment_queue,
  credeals.cre_zip_cbsa_crosswalk, credeals.cre_listing_structure_classifications,
  credeals.cre_listings, credeals.cre_source_index, credeals.cre_scrape_jobs,
  credeals.cre_listing_contacts, credeals.cre_listing_documents, credeals.cre_listing_images,
  credeals.cre_listing_media, credeals.cre_listing_links, credeals.cre_listing_price_history,
  credeals.cre_listing_events, credeals.v_cre_active_for_sale, credeals.v_cre_active_for_lease,
  credeals.v_cre_listings_full, credeals.v_cre_market_summary, credeals.v_cre_listing_structure_current
  FROM cre_cloud_collector;
REVOKE USAGE ON SCHEMA credeals FROM cre_cloud_collector;
REVOKE CONNECT, TEMPORARY ON DATABASE postgres FROM cre_cloud_collector;
DROP ROLE cre_cloud_collector;
COMMIT;
