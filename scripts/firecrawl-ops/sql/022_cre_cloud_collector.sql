\set ON_ERROR_STOP on
-- AGENTIC-6915. Operator migration for the shared database only, never bootstrap.
-- Run once as the object owner. Provision LOGIN separately after validation.
-- Rollback: disable new starts, drain sessions, then run the companion rollback.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';

CREATE ROLE cre_cloud_collector NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
  NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 6;
ALTER ROLE cre_cloud_collector SET search_path TO pg_catalog, pg_temp;
GRANT CONNECT, TEMPORARY ON DATABASE postgres TO cre_cloud_collector;
GRANT USAGE ON SCHEMA credeals TO cre_cloud_collector;

-- Policies only affect the new role. Views must continue to check caller grants.
DO $access$
DECLARE
  t text;
  children constant text[] := ARRAY['cre_listing_contacts','cre_listing_documents',
    'cre_listing_images','cre_listing_media','cre_listing_links'];
  mutable constant text[] := children || ARRAY['cre_listings','cre_source_index','cre_scrape_jobs'];
  appendable constant text[] := mutable || ARRAY['cre_listing_events','cre_listing_price_history'];
  readable constant text[] := appendable || ARRAY['cre_brokerages','cre_source_baseline',
    'cre_zip_cbsa_crosswalk','cre_enrichment_queue'];
  guard text;
BEGIN
  FOREACH t IN ARRAY readable LOOP
    IF NOT EXISTS (SELECT FROM pg_class WHERE relnamespace='credeals'::regnamespace
       AND relname=t AND relkind='r' AND relrowsecurity)
       OR EXISTS (SELECT FROM pg_policies WHERE schemaname='credeals'
       AND tablename=t AND 'public'=ANY(roles)) THEN
      RAISE EXCEPTION 'Unexpected row security for %', t;
    END IF;
    EXECUTE format('GRANT SELECT ON credeals.%I TO cre_cloud_collector', t);
    EXECUTE format('CREATE POLICY cloud_read ON credeals.%I FOR SELECT TO cre_cloud_collector USING (true)', t);
    guard := CASE t WHEN 'cre_listings' THEN 'deleted_at IS NULL'
                    -- The inventory-only namespace has non-listing, inactive watermarks.
                    WHEN 'cre_source_index' THEN $index$
                      NOT soft_deleted OR (observation_present IS FALSE AND (
                        (source_key='cbre-dealflow' AND brokerage_id IN
                          (SELECT id FROM credeals.cre_brokerages WHERE slug='cbre') AND
                          (external_id LIKE 'dealflow:card:%' OR external_id='dealflow:scope:inventory-only-watermark'))
                        OR (source_key='colliers' AND brokerage_id IN
                          (SELECT id FROM credeals.cre_brokerages WHERE slug='colliers') AND
                          (external_id LIKE 'salestracker:card:%' OR external_id='salestracker:scope:inventory-only-watermark'))
                      ))$index$
                    ELSE 'true' END;
    IF t=ANY(appendable) THEN
      EXECUTE format('GRANT INSERT ON credeals.%I TO cre_cloud_collector', t);
      EXECUTE format('CREATE POLICY cloud_insert ON credeals.%I FOR INSERT TO cre_cloud_collector WITH CHECK (%s)', t, guard);
    END IF;
    IF t=ANY(mutable) THEN
      -- Interra and Buildout acquire SHARE ROW EXCLUSIVE on the index and
      -- parent before verifying aliases. Column-only UPDATE cannot take this lock.
      EXECUTE format('GRANT UPDATE ON credeals.%I TO cre_cloud_collector', t);
      EXECUTE format('CREATE POLICY cloud_update ON credeals.%I FOR UPDATE TO cre_cloud_collector USING (true) WITH CHECK (%s)', t, guard);
    END IF;
    -- The collector builds a verified refresh set before replacing child rows.
    IF t=ANY(children) THEN
      EXECUTE format('GRANT DELETE ON credeals.%I TO cre_cloud_collector', t);
      EXECUTE format('CREATE POLICY cloud_replace ON credeals.%I FOR DELETE TO cre_cloud_collector USING (true)', t);
    END IF;
  END LOOP;
  FOREACH t IN ARRAY ARRAY['v_cre_active_for_sale','v_cre_active_for_lease',
    'v_cre_listings_full'] LOOP
    IF NOT EXISTS (SELECT FROM pg_class WHERE relnamespace='credeals'::regnamespace
       AND relname=t AND relkind='v' AND 'security_invoker=true'=ANY(reloptions)) THEN
      RAISE EXCEPTION 'Unexpected view privileges for %', t;
    END IF;
    EXECUTE format('GRANT SELECT ON credeals.%I TO cre_cloud_collector', t);
  END LOOP;
END
$access$;
DO $check$
BEGIN
  IF NOT has_schema_privilege('cre_cloud_collector','credeals','USAGE')
     OR NOT has_table_privilege('cre_cloud_collector','credeals.cre_source_index','UPDATE')
     OR NOT has_table_privilege('cre_cloud_collector','credeals.cre_listings','UPDATE')
     OR has_table_privilege('cre_cloud_collector','credeals.cre_listings','DELETE,TRUNCATE')
     OR EXISTS (
    SELECT FROM pg_proc WHERE oid='credeals.search_cre_listings(text,text,text,text,text)'::regprocedure
      AND prosecdef
  ) THEN
    RAISE EXCEPTION 'Unexpected schema or function privileges';
  END IF;
END
$check$;
GRANT EXECUTE ON FUNCTION credeals.search_cre_listings(text,text,text,text,text)
  TO cre_cloud_collector;
COMMIT;
