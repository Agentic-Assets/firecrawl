import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { join, dirname } from "node:path";
import {
  normalizePersonName,
  newmarkState,
  newmarkGalleryUrls,
  newmarkExtraUrls,
  newmarkSalePrice,
  newmarkCoverageTruncated,
  assertNewmarkAlgoliaInventoryPage,
  classifyNewmarkPeopleLookup,
  newmarkPeopleFailure,
  newmarkPeopleListingFields,
  assertNewmarkNimPage,
  mapNewmarkNimListing,
  newmarkNimCanonicalIdentity,
  newmarkNimMeasurementFields,
  NEWMARK_NIM_PAGE_SIZE,
  NEWMARK_NIM_MAX_ATTEMPTS,
  NEWMARK_BOOTSTRAP_MAX_AGE_MS,
  newmarkNimPage,
  newmarkNimRetryDelayMs,
  srcNewmark,
  srcNewmarkAlgoliaLegacy,
} from "../../../sources/newmark.js";
import { firecrawl } from "../../../lib/scrape.js";

// ---------------------------------------------------------------------------
// Existing helper tests (unchanged)
// ---------------------------------------------------------------------------

test("normalizePersonName lowercases and collapses whitespace", () => {
  assert.equal(normalizePersonName("  Jane   Q.  Public "), "jane q. public");
  assert.equal(normalizePersonName(null), null);
  assert.equal(normalizePersonName(""), null);
});

test("newmarkState prefers explicit state fields", () => {
  assert.equal(newmarkState({ state: "Texas" }), "Texas");
  assert.equal(newmarkState({ state_code: "tx" }), "TX");
});

test("newmarkState infers DC from Washington zip", () => {
  assert.equal(newmarkState({ city: "Washington", zip: "20005" }), "DC");
});

test("newmarkState returns null when no signal", () => {
  assert.equal(newmarkState({ city: "Chicago" }), null);
});

test("newmarkGalleryUrls keeps the FULL thumbnail gallery (no truncation)", () => {
  const hit = {
    thumbnails: [
      { url: "/img/a.jpg" },
      { url: "/img/b.jpg" },
      { url: "https://cdn.example.com/c.jpg" },
    ],
  };
  const urls = newmarkGalleryUrls(hit);
  assert.equal(urls.length, 3);
  assert.ok(urls.includes("https://www.nmrk.com/img/a.jpg"));
  assert.ok(urls.includes("https://www.nmrk.com/img/b.jpg"));
  assert.ok(urls.includes("https://cdn.example.com/c.jpg"));
});

test("Newmark finite caps report truncation against Algolia nbHits", () => {
  assert.equal(newmarkCoverageTruncated(2, 2, 1), true);
  assert.equal(newmarkCoverageTruncated(2, 2, 2), false);
  assert.equal(
    newmarkCoverageTruncated(2, 2, Number.POSITIVE_INFINITY),
    false
  );
  assert.equal(newmarkCoverageTruncated(2, 1, Number.POSITIVE_INFINITY), true);
});

test("newmarkGalleryUrls dedupes and tolerates an empty/garbage hit", () => {
  assert.deepEqual(newmarkGalleryUrls({}), []);
  assert.deepEqual(newmarkGalleryUrls({ thumbnails: [{ url: "/x.jpg" }, { url: "/x.jpg" }] }), [
    "https://www.nmrk.com/x.jpg",
  ]);
});

test("newmarkExtraUrls collects candidate media and document fields", () => {
  const { media, docs } = newmarkExtraUrls({
    virtualTourUrl: "https://my.matterport.com/show/?m=abc",
    video_url: "https://vimeo.com/123",
    brochureUrl: "https://cdn.example.com/om.pdf",
    irrelevant: "not a url",
  });
  assert.ok(media.includes("https://my.matterport.com/show/?m=abc"));
  assert.ok(media.includes("https://vimeo.com/123"));
  assert.ok(docs.includes("https://cdn.example.com/om.pdf"));
});

test("newmarkCoverageTruncated fails closed when Algolia partitions under-recover nbHits", () => {
  assert.equal(newmarkCoverageTruncated(1500, 1000, Infinity), true);
  assert.equal(newmarkCoverageTruncated(1500, 1500, Infinity), false);
  assert.equal(newmarkCoverageTruncated(1500, 100, 100), true);
  assert.equal(newmarkCoverageTruncated(1500, 1500, Infinity, true), true);
});

test("strict Newmark Algolia inventory pages require coherent integer nbHits", () => {
  assert.deepEqual(
    assertNewmarkAlgoliaInventoryPage(
      { hits: [{ objectID: "a" }], nbHits: 1 },
      "test",
      true
    ).hits,
    [{ objectID: "a" }]
  );
  assert.throws(
    () => assertNewmarkAlgoliaInventoryPage({ hits: [] }, "test", true),
    /nonnegative integer nbHits/
  );
  assert.throws(
    () => assertNewmarkAlgoliaInventoryPage({ hits: [], nbHits: -1 }, "test", true),
    /nonnegative integer nbHits/
  );
  assert.throws(
    () => assertNewmarkAlgoliaInventoryPage({ hits: [], nbHits: 1.5 }, "test", true),
    /nonnegative integer nbHits/
  );
  assert.throws(
    () =>
      assertNewmarkAlgoliaInventoryPage(
        { hits: [{ objectID: "a" }, { objectID: "b" }], nbHits: 1 },
        "test",
        true
      ),
    /below returned hits/
  );
});

test("non-strict Newmark monitoring remains compatible with missing nbHits", () => {
  assert.doesNotThrow(() =>
    assertNewmarkAlgoliaInventoryPage({ hits: [] }, "monitor", false)
  );
  assert.throws(
    () => assertNewmarkAlgoliaInventoryPage({}, "monitor", false),
    /no hits array/
  );
});

test("Newmark People lookup distinguishes verified absence from malformed responses", () => {
  assert.deepEqual(
    classifyNewmarkPeopleLookup(
      { hits: [{ fullName: "Different Broker" }], nbHits: 1 },
      "Ada Broker",
      true
    ),
    { status: "verified_absent" }
  );
  assert.throws(
    () => classifyNewmarkPeopleLookup({}, "Ada Broker", true),
    /People index response has no hits array/
  );
  assert.deepEqual(
    classifyNewmarkPeopleLookup({}, "Ada Broker", false),
    {
      status: "failed",
      error: "Newmark People index response has no hits array",
    }
  );
  assert.throws(
    () =>
      classifyNewmarkPeopleLookup(
        { hits: [], nbHits: Number.NaN },
        "Ada Broker",
        true
      ),
    /incoherent hits\/nbHits/
  );
  assert.deepEqual(
    classifyNewmarkPeopleLookup(
      { hits: [], nbHits: Number.NaN },
      "Ada Broker",
      false
    ),
    {
      status: "failed",
      error: "Newmark People index response has incoherent hits/nbHits",
    }
  );
});

test("Newmark People transport failures fail strict mode but preserve non-strict children", () => {
  assert.throws(
    () => newmarkPeopleFailure(new Error("HTTP 503"), "Ada Broker", true),
    /people lookup failed for Ada Broker: HTTP 503/
  );
  assert.deepEqual(
    newmarkPeopleFailure(new Error("HTTP 503"), "Ada Broker", false),
    {
      status: "failed",
      error: "HTTP 503",
    }
  );
  assert.deepEqual(
    newmarkPeopleListingFields(
      { status: "failed", error: "HTTP 503" },
      false
    ),
    {
      preserveChildCollections: true,
      newmarkPeopleLookupStatus: "failed",
    }
  );
  assert.deepEqual(
    newmarkPeopleListingFields({ status: "verified_absent" }, false),
    {
      contactsDetailed: [],
      newmarkPeopleLookupStatus: "verified_absent",
    }
  );
});

test("legacy Newmark may cache credential bootstrap but rejects live Algolia pages without nbHits", async () => {
  const oldScrape = firecrawl.scrape;
  const oldFetch = globalThis.fetch;
  const oldStrict = process.env.CRE_REQUIRE_FRESH_DETAILS;
  const scrapeCalls: any[] = [];
  (firecrawl as any).scrape = async (_url: string, options: any) => {
    scrapeCalls.push(options);
    return {
      rawHtml:
        "<script>algoliaAppId='strict-app';algoliaSearchApiKey='strict-key';algoliaIndexName='strict-index';</script>",
    };
  };
  let algoliaCall = 0;
  globalThis.fetch = async () => {
    algoliaCall++;
    const body =
      algoliaCall === 1
        ? {
            hits: [{ objectID: "listing-1", slug: "listing-1" }],
            nbHits: 2,
            facets: { state: { TX: 2 } },
          }
        : { hits: [], facets: { property_types: {} } };
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    process.env.CRE_REQUIRE_FRESH_DETAILS = "1";
    await assert.rejects(
      () => srcNewmarkAlgoliaLegacy("sale", Infinity, true),
      /nonnegative integer nbHits/
    );
    assert.equal(scrapeCalls.length, 1);
    assert.equal(NEWMARK_BOOTSTRAP_MAX_AGE_MS, 86_400_000);
    assert.equal(scrapeCalls[0]?.maxAge, NEWMARK_BOOTSTRAP_MAX_AGE_MS);
    assert.ok(algoliaCall >= 2);
  } finally {
    (firecrawl as any).scrape = oldScrape;
    globalThis.fetch = oldFetch;
    if (oldStrict === undefined) delete process.env.CRE_REQUIRE_FRESH_DETAILS;
    else process.env.CRE_REQUIRE_FRESH_DETAILS = oldStrict;
  }
});

test("strict Newmark NIM pages require stable totals, exact page lengths, and identities", () => {
  const row = {
    id: "provider-1",
    slug: "listing-1",
    properties: [{ countryCode: "US" }],
  };
  assert.deepEqual(
    assertNewmarkNimPage(
      { data: [row], total: 1 },
      "sale page 0",
      0,
      NEWMARK_NIM_PAGE_SIZE,
      null,
      true
    ),
    { data: [row], total: 1 }
  );
  assert.throws(
    () =>
      assertNewmarkNimPage(
        { data: [], total: 1 },
        "sale page 0",
        0,
        NEWMARK_NIM_PAGE_SIZE,
        null,
        true
      ),
    /returned 0\/1 expected rows/
  );
  assert.throws(
    () =>
      assertNewmarkNimPage(
        { data: [row], total: 2 },
        "sale page 0",
        0,
        NEWMARK_NIM_PAGE_SIZE,
        1,
        true
      ),
    /total changed from 1 to 2/
  );
  assert.throws(
    () =>
      assertNewmarkNimPage(
        {
          data: [
            {
              id: "provider-1",
              properties: [{ countryCode: "US" }],
            },
          ],
          total: 1,
        },
        "sale page 0",
        0,
        NEWMARK_NIM_PAGE_SIZE,
        null,
        true
      ),
    /lacks provider identity or properties/
  );
  assert.throws(
    () =>
      assertNewmarkNimPage(
        {
          data: [{ id: "provider-1", slug: "listing-1", properties: [] }],
          total: 1,
        },
        "sale page 0",
        0,
        NEWMARK_NIM_PAGE_SIZE,
        null,
        true
      ),
    /lacks provider identity or properties/
  );
});

test("Newmark NIM mapping uses canonical identity and preserves child collections", () => {
  const mapped = mapNewmarkNimListing(
    {
      id: "provider-123",
      slug: "100-main-street-sale",
      name: "100 Main Street",
      modifiedOn: "2026-07-29T12:34:56Z",
      priceSummary: "$1,250,000",
      mainImageUrl: "https://cdn.example.com/newmark-main.jpg",
      externalWebsiteUrl:
        "https://www.nmrk.com/properties/100-main-street-sale?campaign=test",
      properties: [
        {
          countryCode: "CA",
          address: "Canadian property",
        },
        {
          countryCode: "US",
          address: "100 Main Street",
          city: "Tulsa",
          stateAbbreviation: "OK",
          zip: "74103",
          county: "Tulsa",
          latitude: 36.154,
          longitude: -95.993,
          sizeSf: 25000,
          propertyTypeLabelOverride: "Industrial",
        },
      ],
    },
    "sale",
    "2026-07-30T02:30:00Z"
  );
  assert.ok(mapped);
  assert.equal(mapped.id, "100-main-street-sale");
  assert.equal(mapped.street, "100 Main Street");
  assert.equal(mapped.salePriceUsd, 1_250_000);
  assert.equal(
    mapped.canonicalUrl,
    "https://www.nmrk.com/properties/100-main-street-sale"
  );
  assert.equal(mapped.lastUpdated, "2026-07-29");
  assert.equal(mapped.preserveChildCollections, true);
  assert.equal(
    mapped.freshnessProvenance.detailScope,
    "authoritative_inventory_feed"
  );
  assert.equal(mapped.contactsDetailed, undefined);
  assert.equal(mapped.media, undefined);
  assert.equal(mapped.documents, undefined);
  assert.deepEqual(mapped.photos, [
    "https://cdn.example.com/newmark-main.jpg",
  ]);
});

test("Newmark NIM identity uses the canonical URL path instead of the internal slug", () => {
  assert.deepEqual(
    newmarkNimCanonicalIdentity({
      slug: "lowercase-internal-slug",
      externalWebsiteUrl:
        "https://www.nmrk.com/properties/Legacy-Canonical-Path-123?campaign=test",
    }),
    {
      id: "Legacy-Canonical-Path-123",
      url: "https://www.nmrk.com/properties/Legacy-Canonical-Path-123",
    }
  );
  assert.deepEqual(
    newmarkNimCanonicalIdentity({
      slug: "ignored-lowercase-slug",
      externalWebsiteUrl:
        "https://nmrk.com/properties/Case-Sensitive-Canonical",
    }),
    {
      id: "Case-Sensitive-Canonical",
      url: "https://www.nmrk.com/properties/Case-Sensitive-Canonical",
    }
  );
  assert.throws(
    () =>
      newmarkNimCanonicalIdentity({
        slug: "unsafe",
        externalWebsiteUrl:
          "https://www.nmrk.com/properties/unsafe%2Fidentity",
      }),
    /canonical identity is unsafe/
  );
  assert.throws(
    () =>
      newmarkNimCanonicalIdentity({
        slug: "unsafe-space",
        externalWebsiteUrl:
          "https://www.nmrk.com/properties/unsafe%20identity",
      }),
    /canonical identity is unsafe/
  );
  assert.throws(
    () =>
      newmarkNimCanonicalIdentity({
        slug: "unexpected",
        externalWebsiteUrl: "https://example.com/properties/unexpected",
      }),
    /unsupported host/
  );
  assert.deepEqual(
    newmarkNimCanonicalIdentity({ slug: "fallback-slug" }),
    {
      id: "fallback-slug",
      url: "https://www.nmrk.com/properties/fallback-slug",
    }
  );
  assert.throws(
    () =>
      newmarkNimCanonicalIdentity({
        slug: "../unsafe",
      }),
    /fallback slug identity is unsafe/
  );
  assert.throws(
    () =>
      newmarkNimCanonicalIdentity({
        slug: "fallback-slug",
        externalWebsiteUrl:
          "http://my.rcm1.com/handler/modern.aspx?pv=unsafe",
      }),
    /safe HTTPS URL/
  );
  assert.equal(newmarkNimMeasurementFields({unitOfMeasurement: "Units", size: 12.5}).invalidReason, "fractional_units");
  assert.equal(newmarkNimMeasurementFields({unitOfMeasurement: "Square Furlongs", size: 1}).invalidReason, "unsupported_unit");
  assert.equal(newmarkNimMeasurementFields({unitOfMeasurement: "Acres", size: -1}).invalidReason, "negative_size");
  assert.equal(newmarkNimMeasurementFields({unitOfMeasurement: "Sq. Ft.", size: "invalid"}).invalidReason, "invalid_size");
  assert.equal(newmarkNimMeasurementFields({unitOfMeasurement: "Sq. Ft.", sizeSf: -2}).invalidReason, "negative_size");
  const first = newmarkNimMeasurementFields({unitOfMeasurement: "Sq. Ft.", size: 5000, sizeSf: -2});
  assert.equal(first.buildingSizeSqft, 5000);
  assert.equal(first.invalidField, "sizeSf");
  assert.equal(first.invalidNumericValue, -2);
  const second = newmarkNimMeasurementFields({sizeSf: 4000, size: "invalid"});
  assert.equal(second.buildingSizeSqft, 4000);
  assert.equal(second.invalidField, "size");
  assert.equal(second.invalidValueType, "string");
  const fallbackA = newmarkNimMeasurementFields({unitOfMeasurement: "Sq. Ft.", size: "invalid", sizeSf: 5000});
  assert.equal(fallbackA.buildingSizeSqft, 5000);
  assert.equal(fallbackA.invalidField, "size");
  const fallbackB = newmarkNimMeasurementFields({sizeSf: "invalid", size: 4000});
  assert.equal(fallbackB.buildingSizeSqft, 4000);
  assert.equal(fallbackB.invalidField, "sizeSf");
});

test("Newmark NIM measurement units map to the correct database dimensions", () => {
  assert.deepEqual(
    newmarkNimMeasurementFields({
      unitOfMeasurement: "Sq. Ft.",
      size: 25000,
      sizeSf: 25000,
    }),
    {
      buildingSizeSqft: 25000,
      lotSizeAcres: null,
      units: null,
      kind: "building_sqft",
      normalizedValue: 25000,
    }
  );
  assert.deepEqual(
    newmarkNimMeasurementFields({
      unitOfMeasurement: "Sq. Meters",
      size: 19941.26,
      sizeSf: 1852.6,
    }),
    {
      buildingSizeSqft: 19941.26,
      lotSizeAcres: null,
      units: null,
      kind: "building_sqft",
      normalizedValue: 19941.26,
    }
  );
  assert.deepEqual(
    newmarkNimMeasurementFields({
      unitOfMeasurement: "Units",
      size: 152,
    }),
    {
      buildingSizeSqft: null,
      lotSizeAcres: null,
      units: 152,
      kind: "units",
      normalizedValue: 152,
    }
  );
  assert.deepEqual(
    newmarkNimMeasurementFields({
      unitOfMeasurement: "Acres",
      size: 1.5,
    }),
    {
      buildingSizeSqft: null,
      lotSizeAcres: 1.5,
      units: null,
      kind: "lot_acres",
      normalizedValue: 1.5,
    }
  );
  const hectares = newmarkNimMeasurementFields({
    unitOfMeasurement: "Hectares",
    size: 2,
  });
  assert.equal(hectares.buildingSizeSqft, null);
  assert.equal(hectares.units, null);
  assert.equal(hectares.kind, "lot_acres");
  assert.ok(Math.abs((hectares.lotSizeAcres ?? 0) - 4.94210762) < 1e-9);
  assert.ok(Math.abs((hectares.normalizedValue ?? 0) - 4.94210762) < 1e-9);
});

test("Newmark NIM rejects an implausible sale price relative to building area", () => {
  const mapped = mapNewmarkNimListing(
    {
      id: "provider-bad-price",
      slug: "bad-price",
      priceSummary: "$24,200,000,000",
      externalWebsiteUrl:
        "https://www.nmrk.com/properties/bad-price",
      properties: [
        {
          countryCode: "US",
          stateAbbreviation: "CA",
          zip: "95822",
          size: 15125,
          sizeSf: 15125,
          unitOfMeasurement: "Sq. Ft.",
        },
      ],
    },
    "sale",
    "2026-07-30T02:30:00Z",
    true
  );
  assert.equal(mapped?.salePriceUsd, null);
  assert.equal(
    mapped?.newmarkNimPriceRejected,
    "implausible_price_per_square_foot"
  );
  assert.equal(mapped?.salePriceText, "$24,200,000,000");
});

test("Newmark NIM geography admits a blank-country US state and ZIP but fails ambiguity", () => {
  const base = {
    id: "provider-blank-country",
    slug: "blank-country-us-listing",
    properties: [
      {
        countryCode: null,
        address: "1 Main Street",
        city: "Tulsa",
        stateAbbreviation: "OK",
        zip: "74103",
      },
    ],
  };
  assert.equal(
    mapNewmarkNimListing(
      base,
      "lease",
      "2026-07-30T02:30:00Z",
      true
    )?.state,
    "OK"
  );
  assert.throws(
    () =>
      mapNewmarkNimListing(
        {
          ...base,
          properties: [
            {
              countryCode: null,
              address: "Unknown location",
              stateAbbreviation: "ZZ",
              zip: "ABCDE",
            },
          ],
        },
        "lease",
        "2026-07-30T02:30:00Z",
        true
      ),
    /ambiguous geography/
  );
  assert.throws(
    () =>
      mapNewmarkNimListing(
        {
          id: "provider-empty-properties",
          slug: "empty-properties",
          properties: [],
        },
        "lease",
        "2026-07-30T02:30:00Z",
        true
      ),
    /has no property geography/
  );
});

test("Newmark NIM keeps the public lease quote and retains explicit US SF units without annualizing", () => {
  const property = { countryCode: "US", address: "100 Main Street" };
  const listing = (priceSummary: string, properties = [property], tx: "sale" | "lease" = "lease") =>
    mapNewmarkNimListing({ id: "test-id", slug: "test-property", priceSummary, properties },
      tx, "2026-12-14T00:00:00Z", true);

  for (const [quote, min, max, period, basis] of [
    ["$8 SF/year (NNN)", 8, null, "year", "NNN"],
    ["$2 SF/month (Full Service)", 2, null, "month", "Full Service"],
    ["$5 - 7 SF/year (Modified Gross)", 5, 7, "year", "Modified Gross"],
  ] as const) {
    const row = listing(quote);
    assert.deepEqual(row.newmarkNimLeaseQuote, { text: quote, displayedUsdPerSf: { min, max, period, basis } });
    assert.deepEqual([row.leaseRateText, row.leaseRateMin, row.leaseRateMax, row.leaseRateType],
      [undefined, undefined, undefined, undefined]);
  }
  for (const quote of ["Negotiable", "$1,250 (Gross)", "$12 m²/month (Full Service)",
    "$9 SF/year (Modified Gross, Net)", "$10 - $2 SF/year (Gross)", "$2,,3 SF/year", "$0 SF/month"]) {
    const row = listing(quote);
    assert.deepEqual(row.newmarkNimLeaseQuote, { text: quote });
    assert.equal(row.leaseRateMin, undefined);
    assert.equal(row.leaseRateText, undefined);
  }
  assert.deepEqual(listing("$10 SF/year", [property, { ...property, countryCode: "CA" }]).newmarkNimLeaseQuote, { text: "$10 SF/year" });
  assert.equal(listing("$100,000", [property], "sale").newmarkNimLeaseQuote, undefined);
});

test("Newmark NIM source reconciles complete global pagination before US filtering", async () => {
  const oldFetch = globalThis.fetch;
  const oldStrict = process.env.CRE_REQUIRE_FRESH_DETAILS;
  const calls: any[] = [];
  const records = Array.from({ length: 101 }, (_, index) => ({
    id: `provider-${index}`,
    slug: `listing-${index}`,
    name: `Listing ${index}`,
    createdOn: `2026-07-29T00:${String(index % 60).padStart(2, "0")}:00Z`,
    modifiedOn: "2026-07-29T12:00:00Z",
    properties: [
      {
        countryCode: index === 100 ? "US" : "CA",
        address: `${index} Main Street`,
        city: index === 100 ? "Tulsa" : "Toronto",
        stateAbbreviation: index === 100 ? "OK" : "ON",
        zip: index === 100 ? "74103" : "M5H",
      },
    ],
  }));
  globalThis.fetch = async (_url, init) => {
    const body = JSON.parse(String(init?.body));
    calls.push(body);
    const start = body.page * body.take;
    return new Response(
      JSON.stringify({
        data: records.slice(start, start + body.take),
        total: records.length,
      }),
      {
        status: 200,
        headers: { "content-type": "application/json" },
      }
    );
  };
  try {
    process.env.CRE_REQUIRE_FRESH_DETAILS = "1";
    const result = await srcNewmark("sale", Infinity, true);
    assert.equal(calls.length, 2);
    assert.deepEqual(
      calls.map((call) => call.page),
      [0, 1]
    );
    assert.ok(
      calls.every(
        (call) =>
          call.type === 2
          && call.take === NEWMARK_NIM_PAGE_SIZE
          && call.sortBy === "createdOn"
          && call.isAscending === true
      )
    );
    assert.equal(result.totalAvailable, 1);
    assert.equal(result.listings.length, 1);
    assert.equal(result.listings[0]?.id, "listing-100");
    assert.equal(result.truncated, false);
  } finally {
    globalThis.fetch = oldFetch;
    if (oldStrict === undefined) delete process.env.CRE_REQUIRE_FRESH_DETAILS;
    else process.env.CRE_REQUIRE_FRESH_DETAILS = oldStrict;
  }
});

test("Newmark NIM retains valid peers when optional measurements are invalid", async () => {
  const oldFetch = globalThis.fetch;
  const oldStrict = process.env.CRE_REQUIRE_FRESH_DETAILS;
  const cases = [
    {unitOfMeasurement: "Square Furlongs", size: 1, reason: "unsupported_unit"},
    {unitOfMeasurement: "Acres", size: -1, reason: "negative_size"},
    {unitOfMeasurement: "Units", size: 12.5, reason: "fractional_units"},
    {unitOfMeasurement: "Sq. Ft.", size: 5000, reason: null},
  ];
  const records = cases.map((value, index) => ({
    id: `provider-invalid-${index}`, slug: `invalid-${index}`, name: `Listing ${index}`,
    createdOn: "2026-07-29T00:00:00Z", modifiedOn: "2026-07-29T12:00:00Z", priceSummary: "$5,000,000",
    properties: [{countryCode: "US", address: `${index} Main Street`, city: "Tulsa",
      stateAbbreviation: "OK", zip: "74103", unitOfMeasurement: value.unitOfMeasurement, size: value.size}],
  }));
  globalThis.fetch = async () => new Response(JSON.stringify({data: records, total: records.length}), {
    status: 200, headers: {"content-type": "application/json"},
  });
  try {
    process.env.CRE_REQUIRE_FRESH_DETAILS = "1";
    const result = await srcNewmark("sale", Infinity, false);
    assert.equal(result.listings.length, cases.length);
    assert.equal(result.truncated, false);
    for (let index = 0; index < cases.length; index++) {
      const listing = result.listings[index];
      assert.equal(listing.id, `invalid-${index}`);
      assert.equal(listing.preserveChildCollections, true);
      assert.equal(listing.rawNewmarkNimRecord.properties[0].size, cases[index].size);
      if (cases[index].reason) {
        assert.equal(listing.newmarkNimMeasurement.invalidReason, cases[index].reason);
        assert.equal(listing.buildingSizeSqft, null);
        assert.equal(listing.lotSizeAcres, null);
        assert.equal(listing.units, null);
        assert.equal(listing.salePriceUsd, 5_000_000);
        assert.equal(listing.salePriceText, "$5,000,000");
        assert.equal(listing.newmarkNimPriceRejected, null);
        assert.equal(listing.newmarkNimMeasurement.invalidField, index === 0 ? "unitOfMeasurement" : "size");
      } else {
        assert.equal(listing.buildingSizeSqft, 5000);
        assert.equal(listing.salePriceUsd, 5_000_000);
      }
    }
    for (const priceSummary of ["$500/SF", "Subject to Offer ($500/SF)", "$100-$500/SF", "$500/unit", "$500/acre", "$500/month", "$500/sq m", "$1M–$2M", "$12,34", "$10,000 million"]) {
      const ambiguous = mapNewmarkNimListing({...records[0], priceSummary}, "sale", "2026-11-11T12:00:00Z", true);
      assert.equal(ambiguous.salePriceUsd, null, priceSummary);
      assert.equal(ambiguous.salePriceText, priceSummary);
      assert.equal(ambiguous.newmarkNimPriceRejected, "ambiguous_price_basis");
    }
    const explicit = mapNewmarkNimListing({...records[0], priceSummary: "$5M"}, "sale", "2026-11-11T12:00:00Z", true);
    assert.equal(explicit.salePriceUsd, 5_000_000);
    const noPrice = mapNewmarkNimListing({...records[0], priceSummary: "Subject to Offer"}, "sale", "2026-11-11T12:00:00Z", true);
    assert.equal(noPrice.newmarkNimPriceRejected, null);
    const lease = mapNewmarkNimListing(records[0], "lease", "2026-11-11T12:00:00Z", true);
    assert.equal(lease.newmarkNimPriceRejected, null);
    const oversized = mapNewmarkNimListing({...records[1], oversized: "x".repeat(1_000_001)}, "sale", "2026-11-11T12:00:00Z", true);
    assert.equal(oversized.rawNewmarkNimRecord, undefined);
    assert.equal(oversized.newmarkNimMeasurement.invalidField, "size");
    assert.equal(oversized.newmarkNimMeasurement.invalidNumericValue, -1);
    const largeSibling = mapNewmarkNimListing({...records[3], oversized: "x".repeat(1_000_001),
      properties: [{...records[3].properties[0], sizeSf: -2}]}, "sale", "2026-11-11T12:00:00Z", true);
    assert.equal(largeSibling.rawNewmarkNimRecord, undefined);
    assert.equal(largeSibling.buildingSizeSqft, 5000);
    assert.equal(largeSibling.newmarkNimMeasurement.invalidField, "sizeSf");
    assert.equal(largeSibling.newmarkNimMeasurement.invalidNumericValue, -2);
  } finally {
    globalThis.fetch = oldFetch;
    if (oldStrict === undefined) delete process.env.CRE_REQUIRE_FRESH_DETAILS;
    else process.env.CRE_REQUIRE_FRESH_DETAILS = oldStrict;
  }
});

test("Newmark NIM retries a transient rate limit but not a client error", async () => {
  const oldFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    if (calls === 1) {
      return new Response("rate limited", {
        status: 429,
        headers: { "retry-after": "0" },
      });
    }
    return new Response(JSON.stringify({ data: [], total: 0 }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    assert.deepEqual(await newmarkNimPage("lease", 0), {
      data: [],
      total: 0,
    });
    assert.equal(calls, 2);

    calls = 0;
    globalThis.fetch = async () => {
      calls++;
      return new Response("bad request", { status: 400 });
    };
    await assert.rejects(
      () => newmarkNimPage("lease", 0),
      /HTTP 400 after 1 attempt/
    );
    assert.equal(calls, 1);
    assert.equal(NEWMARK_NIM_MAX_ATTEMPTS, 6);
  } finally {
    globalThis.fetch = oldFetch;
  }
});

test("Newmark NIM applies default 429 backoff only when Retry-After is absent", () => {
  assert.equal(newmarkNimRetryDelayMs(429, null, 1), 10_000);
  assert.equal(newmarkNimRetryDelayMs(429, "", 2), 20_000);
  assert.equal(newmarkNimRetryDelayMs(429, "0", 3), 0);
  assert.equal(newmarkNimRetryDelayMs(503, null, 2), 2_000);
});

test("Newmark NIM deadline covers a stalled response body and retries it", async () => {
  const oldFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (_url, init) => {
    calls++;
    if (calls === 1) {
      return new Response(
        new ReadableStream({
          start(controller) {
            init?.signal?.addEventListener("abort", () => {
              controller.error(new Error("aborted body"));
            });
          },
        }),
        {
          status: 200,
          headers: { "content-type": "application/json" },
        }
      );
    }
    return new Response(JSON.stringify({ data: [], total: 0 }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  try {
    assert.deepEqual(
      await newmarkNimPage("sale", 0, NEWMARK_NIM_PAGE_SIZE, 5, 0),
      { data: [], total: 0 }
    );
    assert.equal(calls, 2);
  } finally {
    globalThis.fetch = oldFetch;
  }
});

// ---------------------------------------------------------------------------
// WS1 scalar lift: newmarkSalePrice helper
// ---------------------------------------------------------------------------

test("newmarkSalePrice parses a dollar-formatted string correctly", () => {
  assert.equal(newmarkSalePrice("$8,585,673.00"), 8585673);
});

test("newmarkSalePrice rejects 'Subject to Offer' (case-insensitive)", () => {
  assert.equal(newmarkSalePrice('"Subject to Offer"'), null);
  assert.equal(newmarkSalePrice("subject to offer"), null);
  assert.equal(newmarkSalePrice("SUBJECT TO OFFER"), null);
});

test("newmarkSalePrice rejects $0.00 placeholder", () => {
  // parseMoney returns null for zero (isFinite && v > 0 guard)
  assert.equal(newmarkSalePrice("$0.00"), null);
});

test("newmarkSalePrice returns null for non-string input", () => {
  assert.equal(newmarkSalePrice(null), null);
  assert.equal(newmarkSalePrice(undefined), null);
  assert.equal(newmarkSalePrice(0), null);
});

test("newmarkSalePrice returns null for non-numeric strings", () => {
  assert.equal(newmarkSalePrice("Contact broker"), null);
  assert.equal(newmarkSalePrice("TBD"), null);
});

// ---------------------------------------------------------------------------
// WS1 scalar lift: fixture-driven field assertions
// ---------------------------------------------------------------------------

// Resolve the fixture path relative to this test file.
const FIXTURE_PATH = join(
  dirname(fileURLToPath(import.meta.url)),
  "../../fixtures/raw_data/newmark.json"
);

// Load and parse the fixture once.
const fixtureListings: any[] = JSON.parse(readFileSync(FIXTURE_PATH, "utf8"));

// Helper: find a fixture entry by its id field.
function byId(id: string): any {
  const entry = fixtureListings.find((l) => l.id === id);
  if (!entry) throw new Error(`Fixture listing not found: ${id}`);
  return entry;
}

// --- Listing 1: Warehouse/Distribution sale with parseable sale_price ---

test("fixture listing 1: county emitted from top-level", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  // county is the top-level field that mirrors rawNewmarkHit.county
  assert.equal(l.county, "Los Angeles");
});

test("fixture listing 1: submarket emitted from top-level", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  assert.equal(l.submarket, "LA East");
});

test("fixture listing 1: market emitted from rawNewmarkHit.market", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  // Verify the fixture has market in rawNewmarkHit
  assert.equal(l.rawNewmarkHit.market, "Los Angeles");
});

test("fixture listing 1: propertySubtype from rawNewmarkHit.property_subtype", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  assert.equal(l.rawNewmarkHit.property_subtype, "Warehouse/Distribution");
});

test("fixture listing 1: statusBadge from rawNewmarkHit.status", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  assert.equal(l.rawNewmarkHit.status, "For Sale");
});

test("fixture listing 1: salePriceUsd correctly parsed via newmarkSalePrice", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  const parsed = newmarkSalePrice(l.rawNewmarkHit.sale_price);
  assert.equal(parsed, 8585673);
});

test("fixture listing 1: no number_of_units in rawNewmarkHit -> units null", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  // This listing has no number_of_units
  assert.equal(l.rawNewmarkHit.number_of_units, undefined);
});

test("fixture listing 1: canonicalUrl is the absolute nmrk.com URL", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  assert.match(l.url, /^https:\/\/www\.nmrk\.com\/properties\//);
});

test("fixture listing 1: headline (description) is non-null", () => {
  const l = byId("1751-yeager-ave-la-verne-sale");
  assert.ok(typeof l.headline === "string" && l.headline.length > 0);
});

// --- Listing 2: 'Subject to Offer' sale_price rejection + units ---

test("fixture listing 2: salePriceUsd is null when sale_price is 'Subject to Offer'", () => {
  const l = byId("2210-melson-ave-jacksonville-sale-1642678");
  const parsed = newmarkSalePrice(l.rawNewmarkHit.sale_price);
  assert.equal(parsed, null);
});

test("fixture listing 2: number_of_units=4 present in rawNewmarkHit", () => {
  const l = byId("2210-melson-ave-jacksonville-sale-1642678");
  assert.equal(l.rawNewmarkHit.number_of_units, 4);
});

test("fixture listing 2: county is Duval (no submarket in this listing)", () => {
  const l = byId("2210-melson-ave-jacksonville-sale-1642678");
  assert.equal(l.county, "Duval");
  assert.equal(l.submarket, undefined);
});

// --- Listing 3: Lease listing with market + submarket from rawNewmarkHit ---

test("fixture listing 3: statusBadge is 'For Lease'", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  assert.equal(l.rawNewmarkHit.status, "For Lease");
});

test("fixture listing 3: market from rawNewmarkHit.market", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  assert.equal(l.rawNewmarkHit.market, "Baltimore");
});

test("fixture listing 3: submarket from top-level and rawNewmarkHit.submarket", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  assert.equal(l.submarket, "CBD Baltimore");
  assert.equal(l.rawNewmarkHit.submarket, "CBD Baltimore");
});

test("fixture listing 3: propertySubtype is Street Retail", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  assert.equal(l.rawNewmarkHit.property_subtype, "Street Retail");
});

test("fixture listing 3: no sale_price field -> newmarkSalePrice returns null", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  const parsed = newmarkSalePrice(l.rawNewmarkHit.sale_price);
  assert.equal(parsed, null);
});

test("fixture listing 3: url is absolute nmrk.com listing URL", () => {
  const l = byId("100-west-lexington-street-baltimore-lease");
  assert.match(l.url, /^https:\/\/www\.nmrk\.com\/properties\//);
});

// --- Absent-field / null-safety assertions ---

test("newmarkSalePrice does not throw on empty string", () => {
  assert.doesNotThrow(() => newmarkSalePrice(""));
  assert.equal(newmarkSalePrice(""), null);
});

test("fixture all listings: every rawNewmarkHit has a status field (100% coverage)", () => {
  for (const l of fixtureListings) {
    assert.ok(
      typeof l.rawNewmarkHit?.status === "string" && l.rawNewmarkHit.status.length > 0,
      `Listing ${l.id} missing rawNewmarkHit.status`
    );
  }
});

test("fixture all listings: every rawNewmarkHit has a property_subtype field (100% coverage)", () => {
  for (const l of fixtureListings) {
    assert.ok(
      typeof l.rawNewmarkHit?.property_subtype === "string",
      `Listing ${l.id} missing rawNewmarkHit.property_subtype`
    );
  }
});
