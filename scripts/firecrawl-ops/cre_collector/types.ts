// types.ts - extracted verbatim from collect.ts (see tasks/tmp backup)


export type Tx = "sale" | "lease";

// Canonical source-key tuple (one source of truth for collect.ts and
// lib/enrich.ts). Exported here so the enrichment registry can type itself as
// Partial<Record<SourceKey, ...>> without importing collect.ts. The tuple is
// byte-identical to the prior collect.ts-local literals; runtime behavior is
// unchanged.
export const SOURCE_KEYS = [
  "cbre",
  "cbre-dealflow",
  "jll",
  "jll-investor",
  "cushman-wakefield",
  "colliers",
  "colliers-main",
  "newmark",
  "marcus-millichap",
  "avison-young",
  "savills",
  "svn",
  "nai-global",
  "lee-associates",
  "transwestern",
  "matthews",
  "franklin-street",
  "srs",
  "hanley",
  "kidder-mathews",
  "interra-realty",
  "essex-realty",
  "pyramid-brokerage",
  "daum-commercial",
  "foundry-commercial",
  "lyon-stahl",
  "faris-lee",
  "fortis-net-lease",
  "unique-properties",
  "kiser-group",
  "pinnacle-rea",
  "cawley-chicago",
  "bradford-allen",
  "hudson-peters",
  "gibson-commercial",
  "leibsohn",
  "nai-hiffman",
  "nai-martens",
  "bull-realty",
  "tri-commercial",
  "berger-commercial",
  "nai-bergman",
  "nai-isaac",
  "trinity-partners",
  "metro-commercial",
  "33-realty",
  "nai-hallmark",
  "nai-plotkin",
  "greysteel",
  "nai-talcor",
  "nai-dominion",
  "mcgraw-commercial",
] as const;
export type SourceKey = (typeof SOURCE_KEYS)[number];

export type ScrapeOpts = {
  waitFor?: number;
  proxy?: "stealth" | "basic" | "auto";
  timeout?: number;
  jsonAttempts?: number;
  jsonBackoffMs?: number;
};
// One result block from the Firecrawl `attributes` format: a flat list of the
// `attribute` values harvested from every element matching `selector`. The local
// self-hosted fork returns exactly this shape (verified against
// http://localhost:3002 POST /v2/scrape: `data.attributes` is
// `[{selector, attribute, values}]`). harvestDetail() consumes it as the
// preferred structured path; when the fork omits the format it degrades to a
// rawHtml regex fallback (so this stays optional everywhere).
export interface AttrBlock {
  selector: string;
  attribute: string;
  values: string[];
}

// One captured video / virtual-tour / matterport / 360 media URL for a listing.
// Routed by harvestDetail() into the cre_listing_media child table. Optional on a
// listing (listings are `any`, so this exists for harvest.ts + cre_ingest.py
// contract parity, not compile-time enforcement).
export interface MediaItem {
  mediaType: "video" | "virtual_tour" | "matterport" | "other";
  provider: string | null;
  url: string;
  embedUrl: string | null;
  title: string | null;
}

// One captured outbound link for a listing (external listing, social, map, or
// other). Routed by harvestDetail() into the cre_listing_links child table.
// Broker-bio links are intentionally NOT carried here: they already live in
// cre_listing_contacts.profile_url.
export interface LinkItem {
  url: string;
  rel: string | null;
  linkType: "external_listing" | "social" | "map" | "broker_bio" | "document" | "video" | "other";
}

// One captured document for a listing (offering memorandum, brochure, flyer,
// floor plan, financials, rent roll, or other). Routed by harvestDetail() into
// the EXISTING cre_listing_documents child table (the doc_type CHECK is widened
// additively in sql/011 to add financials/rent_roll).
export interface DocItem {
  url: string;
  title: string | null;
  docType: "om" | "brochure" | "flyer" | "floor_plan" | "financials" | "rent_roll" | "other";
}

export type ScrapedDoc = {
  rawHtml: string;
  markdown: string;
  links: string[];
  // Full image gallery from the `images` format (verified supported by the
  // local fork). Possibly-undefined when a fork omits the format; harvestDetail()
  // then regex-extracts gallery URLs from rawHtml.
  images?: string[];
  // Per-selector attribute harvest from the `attributes` format. Possibly-
  // undefined when a fork omits the format; harvestDetail() falls back to a
  // rawHtml regex over iframe/video-source/data-video-url.
  attributes?: AttrBlock[];
  metadata?: Record<string, any>;
  // Observation provenance is carried through generation-local caches so a
  // cache hit cannot be mistaken for a detail page fetched when the artifact
  // happened to finish.
  detailObservation?: DetailObservation;
};

export type CacheDisposition = "live" | "generation_cache" | "source_revision_cache";

export type DetailObservation = {
  observedAt: string;
  generationId: string | null;
  method: string;
  cacheDisposition: CacheDisposition;
  sourceRevision?: string | null;
  validatedAt?: string | null;
};

// ---------- source adapters ----------
// Each adapter returns { company, sourceUrl, method, totalAvailable, listings, note? }.
// Listings share one field vocabulary (prune() drops what a source lacks):
// id, name, headline, transactionType, assetType, description, street, city, state,
// postalCode, country, latitude, longitude, salePriceUsd, salePriceText, capRatePct,
// leaseRateText, sizeText, buildingSizeSqft, lotSizeAcres, brokerIds, brochures,
// photos, url, lastUpdated, markdown,
//   media?: MediaItem[]   (video / virtual-tour / matterport / 360 -> cre_listing_media),
//   links?: LinkItem[]    (external / social / map / other          -> cre_listing_links).
// brochures/documents items may now carry a `docType` (DocItem.docType); harvest
// emits classified DocItem[] on the existing documents channel.
//
// Phase-2 Data-Lift field vocabulary (WS1/WS2/WS3/WS4 additions; additive only).
// cre_ingest.py to_row() reads these camelCase keys; all nullable / optional.
// Existing fields newly populated by WS1 (no rename; already in to_row):
//   submarket, market, county, units, yearBuilt, occupancyRate, availableSf,
//   minDivisibleSf, maxDivisibleSf, capRatePct, salePricePerSf, noi, floors,
//   zoning, highlights, amenities, description, canonicalUrl.
//
// New institutional fields (WS3):
//   buildingClass?:        "A"|"B"|"C"|"D"  -> building_class (A/B/C/D or NULL)
//   propertySubtype?:      string            -> property_subtype (free text, max 96 chars)
//   apn?:                  string            -> apn (assessor parcel number, max 64 chars)
//   tenantName?:           string            -> tenant_name (NNN tenant, max 256 chars)
//   guarantor?:            string            -> guarantor (lease guarantor, max 256 chars)
//   leaseYearsRemaining?:  number            -> lease_years_remaining (0-99)
//   pricePerUnit?:         number            -> price_per_unit (USD, > 0)
//   grm?:                  number            -> grm (gross rent multiplier, 0-100)
//   pricePerAcre?:         number            -> price_per_acre (USD/acre, > 0)
//   numRooms?:             number            -> num_rooms (hotel rooms, integer > 0)
//   revpar?:               number            -> revpar (hotel revenue/available room, USD > 0)
//   clearHeightFt?:        number            -> clear_height_ft (industrial, 0-200 ft)
//   dockDoors?:            number            -> dock_doors (integer >= 0)
//   driveInDoors?:         number            -> drive_in_doors (integer >= 0)
//   powerService?:         string            -> power_service (e.g. "2000A 480V", max 128 chars)
//   railServed?:           boolean           -> rail_served (true/false/null)
//   statusBadge?:          string            -> routes to existing OPT-IN status gate ONLY;
//                                              NEVER a direct column write; never auto-activates
//   extraFacts?:           Record<string,any> -> extra_facts jsonb (long-tail, snake_case keys)
//   leaseRateType?:        string            -> lease_rate_type (norm_lease_rate_type)
//   leaseRateMin?:         number            -> lease_rate_min ($/SF/yr)
//   leaseRateMax?:         number            -> lease_rate_max ($/SF/yr)
//   omFacts?:              OmFactRow[]       -> cre_listing_om_facts rows (WS2 only)
//
// Geo fields (WS4, derived by ingest/backfill from postalCode/latitude/longitude):
//   (ingest-derived: cbsa_code, cbsa_name, geo_source; adapters do NOT compute these)
//
// Contact license field (rides existing contactsDetailed[] channel):
//   contactsDetailed?: Array<{ ..., license?: string }>  (license -> cre_listing_contacts.license)

/** One OM-parse fact row; carries parse provenance (WS2). */
export interface OmFactRow {
  fact_group: "scalar" | "unit_mix" | "rent_roll";
  fact_key: string;
  fact_value_text?: string | null;
  fact_value_num?: number | null;
  unit_count?: number | null;
  source_doc_url: string;
  parser_version: string;
  confidence?: number | null;
}

export type InterraCurrentInventoryProof = {
  schema: "interra-current-inventory-v1";
  sourceKey: "interra-realty";
  generationId: string;
} & (
  | {
      kind: "terminal_feed";
      transaction: "sale";
      endpoint: string;
      observedAt: string;
      hasNextPage: false;
      // SHA256 of the exact decoded response text encoded as UTF8, not raw bytes.
      responseTextSha256: string;
      nativeIdsByLifecycle: Record<"available" | "under_contract" | "closed", string[]>;
      // SHA256 of compact JSON for the ASCII-sorted emitted native ID strings.
      emittedNativeIdsSha256: string;
    }
  | {
      kind: "known_empty_transaction";
      transaction: "lease";
      reason: "sale_only_source";
      count: 0;
    }
);

export type BuildoutInventoryProofRow = {
  id: string;
  showLink: string;
  sale: boolean;
  closed: boolean;
  underContract: boolean;
  alsoForSaleOrLease: boolean;
};

export type BuildoutInventoryProofPage = {
  index: number;
  endpoint: string;
  observedAt: string;
  generationId: string;
  cacheDisposition: "live" | "generation_cache";
  transport: "direct_json" | "firecrawl_json";
  // SHA256 of UTF8(JSON.stringify(parsed provider response)), not HTTP bytes.
  parsedJsonSha256: string;
  total: number;
  limit: number;
  rows: BuildoutInventoryProofRow[];
};

export type BuildoutCurrentInventoryProof = {
  schema: "buildout-current-inventory-v1";
  kind: "complete_paginated_feed";
  sourceKey: string;
  transaction: Tx;
  generationId: string;
  pluginKey: string;
  listingsPage: string;
  sort: string;
  // Counts the entire feed: closed rows and both transaction partitions.
  total: number;
  limit: number;
  pages: BuildoutInventoryProofPage[];
};

// Compact tuples keep complete strict-detail proof out of worker metadata.
export type PyramidInventoryPass = {
  fingerprint: string;
  pages: Array<[number, string, string, string, number, number, number[]]>;
};
export type PyramidCurrentInventoryProof = {
  schema: "pyramid-strict-detail-v1" | "pyramid-verified-subset-v1" | "pyramid-incomplete-v2";
  sourceKey: "pyramid-brokerage";
  transaction: Tx;
  generationId: string;
  generationStartedAt: string;
  total: number;
  totalPages: number;
  observedAt: string;
  passes: PyramidInventoryPass[];
  // native post, literal owned URL, canonical path key, transaction
  cohort: Array<[number, string, string, Tx]>;
  // post, validated canonical URL, detail observation, decoded body SHA256
  details: Array<[number, string, string, string]>;
  held?: Array<{ postId: number; reason: "missing_city"; listing: any }>;
  incomplete?: Array<{ postId: number; missingFields: Array<"state" | "city" | "assetType"> }>;
};

export type EssexArchiveProof = {
  endpoint: string;
  observedAt: string;
  responseTextSha256: string;
  declaredTotal: number;
  // Literal URL, lifecycle, provider name/location/units; closed native IDs are unknown.
  rows: Array<[string, "on_market" | "under_contract" | "closed", string, string | null, number | null]>;
};
export type EssexInventoryPass = {
  fingerprint: string;
  current: EssexArchiveProof;
  closed: EssexArchiveProof;
  sitemap: { endpoint: string; observedAt: string; responseTextSha256: string; urls: string[] };
};
export type EssexCurrentInventoryProof = {
  schema: "essex-strict-detail-v2";
  sourceKey: "essex-realty";
  transaction: Tx;
  kind: "complete_current_inventory" | "known_empty_transaction";
  reason?: "sale_only_source";
  generationId: string;
  generationStartedAt: string;
  observedAt: string;
  total: number;
  passes: EssexInventoryPass[];
  // WordPress page ID, literal URL/path, lifecycle and raw currentPropertyId observation.
  cohort: Array<[string, string, string, "on_market" | "under_contract", string]>;
  details: Array<[string, string, string, string]>;
};

export type DaumTenureProof = "sale" | "lease" | "sale_or_lease" | "unknown";
export type DaumInventoryRow = {
  url: string;
  title: string;
  tenure: DaumTenureProof;
  tenureText: string | null;
  city: string | null;
  state: string | null;
  postalCode: string | null;
  sizeText: string | null;
  spaceCount: number | null;
  assetType: string | null;
  salePriceText: string | null;
  leaseRateText: string | null;
  brokerNames: string[];
  imageUrl: string | null;
  latitude: number | null;
  longitude: number | null;
};
export type DaumDetail = {
  postId: number;
  observedCanonicalUrl?: string | null;
  facts: Record<string, string>;
  title: string;
  titleFallback?: { cardTitle: string; documentTitle: string };
  tenure: DaumTenureProof;
  tenureText: string | null;
  city: string | null;
  state: string | null;
  postalCode: string | null;
  salePriceText: string | null;
  leaseRateText: string | null;
  sizeText: string | null;
  description: string | null;
  highlights: string[];
  availableSpaceObservations?: Array<{ html: string; text: string }>;
  brochures: Array<{ name: string | null; url: string }>;
  photos: string[];
  contacts: Array<{
    name: string | null;
    email: string | null;
    phone: string | null;
    office: string | null;
    profileUrl: string | null;
    avatarUrl: string | null;
    license: string | null;
  }>;
};

export type DaumEmptyTitleObservation = Pick<DaumDetail, "postId" | "observedCanonicalUrl" | "tenure" | "tenureText" | "availableSpaceObservations"> & { emptyRequiredTitle: true };

export type DaumInventoryPass = {
  index: number;
  total: number;
  pages: Array<{
    endpoint: string; method: "POST"; observedAt: string; responseTextSha256: string;
    reportedTotal: number; reportedPages: number;
    members: Array<[string, DaumTenureProof, string | null]>;
  }>;
};
export type DaumStableInventoryPass = Omit<DaumInventoryPass, "pages"> & {
  pages: Array<DaumInventoryPass["pages"][number] & { page: number; inventory: DaumInventoryRow[] }>;
};
export type DaumStableInventory = {
  schema: "daum-stable-cards-v1";
  wholeSourceCoverage: false;
  excludedUrls: string[];
};
export type DaumCurrentInventoryProof = {
  schema: "daum-strict-detail-v1"; sourceKey: "daum-commercial"; transaction: Tx;
  kind: "complete_current_inventory"; generationId: string; generationStartedAt: string;
  observedAt: string; total: number; passes: DaumInventoryPass[];
  cohort: Array<[string, string, string, DaumTenureProof, string | null, DaumTenureProof, string | null, Exclude<DaumTenureProof, "unknown">]>;
  details: Array<[string, string, string, string]>;
};

// A separate opt-in scope never establishes whole-source completeness.
export type DaumVerifiedSubsetInventoryProof = Omit<DaumCurrentInventoryProof, "schema" | "kind" | "cohort"> & {
  schema: "daum-verified-subset-v1";
  kind: "verified_subset_with_holds";
  cohort: Array<[string, string, string, DaumTenureProof, string | null, DaumTenureProof, string | null, DaumTenureProof]>;
  retainedUnknownTenure?: string[];
  // Complete URL-sorted cohort partition: only unknown/unknown may be held.
  held: Array<[string, "unknown_inventory_and_detail_tenure"]>;
  // Audit-only parsed cards from new producers, never listing authority.
  heldInventoryObservations: Array<{ postId: string; inventory: DaumInventoryRow }>;
  // Audit-only parsed details/empty-title markers; never emitted as listings.
  heldDetailObservations: Array<{ postId: string; detail: DaumDetail | DaumEmptyTitleObservation }>;
};

export type DaumEmptyTitleSubsetProof = Omit<DaumVerifiedSubsetInventoryProof, "schema" | "held"> & {
  schema: "daum-verified-subset-v2";
  subsetPolicy: "tenure-and-empty-title-v2";
  stableInventory?: DaumStableInventory;
  titleObservations: Array<[string, 1, "empty"]>;
  titleFallbackObservations?: Array<{ postId: string; cardTitle: string; documentTitle: string }>;
  held: Array<[string, "unknown_inventory_and_detail_tenure" | "empty_required_property_title"]>;
};

export type SourceResult = {
  company: string;
  sourceUrl: string;
  method: string;
  totalAvailable: number | null;
  listings: any[];
  // Unqualified source observations, never canonical listing rows or coverage proof.
  retainedObservations?: readonly unknown[];
  // Embedded provider error observations, not HTTP status, listing rows, or lifecycle decisions.
  jllInvestorHeldObservations?: readonly unknown[];
  jllInvestorNotFoundObservations?: readonly {
    searchId: string | null;
    searchAlias: string | null;
    sourceUrl: string | null;
    inventoryObservedAt: string | null;
    embeddedProviderErrorStatusCode: 404;
    confirmation: "live_current_build_json_and_public_page";
  }[];
  currentInventoryProof?: InterraCurrentInventoryProof | BuildoutCurrentInventoryProof | PyramidCurrentInventoryProof | EssexCurrentInventoryProof | DaumCurrentInventoryProof | DaumVerifiedSubsetInventoryProof | DaumEmptyTitleSubsetProof;
  note?: string;
  // Set true when this pass KNOWINGLY returned a partial enumeration (hit a
  // provider cap, PAGE_CAP, or a short/partial read) WITHOUT throwing. Monitor
  // mode treats a truncated pass like an errored one: the downstream coverage
  // gate refuses disappearance for the source (not overridable by
  // --force-disappear), so a silent under-count can never fire false disappeared
  // events. Metadata only; it never changes collected listings or the ingest path.
  truncated?: boolean;
};
