import test, { type TestContext } from "node:test";
import assert from "node:assert/strict";
import * as cheerio from "cheerio";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import {
  canonicalTranswesternUrl,
  transwesternDetailUrl,
  transwesternTransactionType,
  transwesternSizeText,
  transwesternPriceText,
  parseTranswesternFacts,
  parseTranswesternAvailability,
  transwesternStructured,
  liftTranswesternScalars,
  transwesternCapTruncated,
  transwesternDetailPageIsUsable,
  transwesternRun,
  srcTranswestern,
} from "../../../sources/transwestern.js";
import { firecrawl } from "../../../lib/scrape.js";
import { TRANSWESTERN_DETAIL_REUSE_MAX_BYTES } from "../../../lib/config.js";

// ---------------------------------------------------------------------------
// Fixture loader (tests/fixtures/raw_data/transwestern.json)
// ---------------------------------------------------------------------------
const __dir = dirname(fileURLToPath(import.meta.url));
const FIXTURE_PATH = join(__dir, "../../fixtures/raw_data/transwestern.json");
const fixtures = JSON.parse(readFileSync(FIXTURE_PATH, "utf-8")) as Array<{
  external_id: string;
  transaction_type: string;
  raw_data: Record<string, unknown>;
}>;

// Helper: get a fixture by external_id
function fx(id: string) {
  const f = fixtures.find((r) => r.external_id === id);
  if (!f) throw new Error(`fixture not found: ${id}`);
  return f.raw_data;
}

test("Transwestern finite caps report truncation after bucket de-duplication", () => {
  assert.equal(transwesternCapTruncated(1, 1, 2), true);
  assert.equal(transwesternCapTruncated(2, 2, 2), false);
  assert.equal(
    transwesternCapTruncated(Number.POSITIVE_INFINITY, 2, 3),
    false
  );
});

test("Transwestern full refresh bypasses Firecrawl cache while monitor keeps defaults", async () => {
  const original = firecrawl.scrape;
  const calls: Array<{ url: string; options: any }> = [];
  const feedRow = {
    PageUrl: "sample-property",
    BuildingName: "Sample Property",
    PropertyTypeName: "Office",
    FullAddress: "100 Main Street",
    City: "Dallas",
    State: "TX",
    ZipCode: "75201",
    PropertySize: 10000,
  };
  (firecrawl as any).scrape = async (url: string, options: any) => {
    calls.push({ url, options });
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([feedRow]) };
    return {
      rawHtml: "<html><h1>Sample Property</h1><div class='property-description'>Current detail</div></html>",
      markdown: "Sample Property\nCurrent detail",
      links: [],
    };
  };
  try {
    await srcTranswestern("sale", 1, false);
    assert.ok(calls.length >= 3);
    assert.ok(calls.every((call) => call.options.maxAge === 0));

    calls.length = 0;
    await srcTranswestern("sale", 1, true);
    assert.equal(calls.length, 2);
    assert.ok(calls.every((call) => !("maxAge" in call.options)));
  } finally {
    (firecrawl as any).scrape = original;
  }
});

const sharedProperty = {
  PageUrl: "shared-property", BuildingName: "Shared Property", PropertyTypeName: "Office",
  FullAddress: "100 Main Street", City: "Dallas", State: "TX", ZipCode: "75201",
  PropertySize: 10000, Price: 2500000, PropertyImage: "https://transwestern.com/sale.jpg",
};
const sharedDetail = {
  rawHtml: `<h1>Shared Property</h1><div class="property-description">Current property overview</div>
    <ul class="property-facts"><li><b>Year Built:</b> 1987</li></ul>
    <table id="tblAvailability"><tr><td>101</td><td>2000 SF</td><td>$17/SF</td><td>Lease</td></tr></table>
    <div class="PropertyVcard"><div class="v-card"><h3>Shared Broker</h3>
    <a href="/people/shared-broker">Shared Broker</a><a href="mailto:shared@example.test">Email</a></div></div>`,
  markdown: "# Shared Property\n\nCurrent property overview",
  links: ["https://transwestern.com/shared-flyer.pdf"],
  images: ["https://transwestern.com/shared-gallery.jpg"],
  attributes: [{ selector: "iframe", values: ["https://player.vimeo.com/video/824804225"] }],
};

function strictTranswesternEnv(t: TestContext) {
  const environment = {
    CRE_TRANSWESTERN_DETAIL_REUSE: "1",
    CRE_REFRESH_GENERATION: "tw-generation-a",
    CRE_REFRESH_STARTED_AT: "2026-01-01T00:00:00Z",
    CRE_REQUIRE_FRESH_DETAILS: "1",
  };
  const previous = Object.fromEntries(Object.keys(environment).map(key => [key, process.env[key]]));
  Object.assign(process.env, environment);
  t.after(() => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
}

test("Transwestern reuses only the detail response for an exact shared property and retains both live feeds", async t => {
  strictTranswesternEnv(t);
  const leaseFeed = { ...sharedProperty, Price: 17, PropertyImage: "https://transwestern.com/lease.jpg" };
  const calls: Array<{ bucket: string | null; maxAge: number; waitFor?: number }> = [];
  let sharedFeedCalls = 0;
  t.mock.method(firecrawl, "scrape", async (url: string, options: { maxAge: number; waitFor?: number }) => {
    const bucket = new URL(url).searchParams.get("DealsType");
    calls.push({ bucket, maxAge: options.maxAge, waitFor: options.waitFor });
    if (bucket === "Sale or Lease") {
      const row = sharedFeedCalls++ % 2 === 0 ? sharedProperty : leaseFeed;
      return { rawHtml: JSON.stringify([row]) };
    }
    return bucket ? { rawHtml: "[]" } : sharedDetail;
  });
  const run = transwesternRun(Infinity, false, true);
  const sale = (await run("sale")).listings[0]!;
  const lease = (await run("lease")).listings[0]!;
  assert.deepEqual(calls.map(call => call.bucket), ["Sale", "Sale or Lease", null, "Lease", "Sublease", "Sale or Lease"]);
  assert.ok(calls.every(call => call.maxAge === 0));
  assert.equal(sale.freshnessProvenance.cacheDisposition, "live");
  assert.equal(lease.freshnessProvenance.cacheDisposition, "generation_cache");
  assert.equal(sale.detailObservedAt, lease.detailObservedAt);
  assert.ok(lease.inventoryObservedAt >= lease.detailObservedAt);
  assert.deepEqual(sale.rawTranswesternFeed, sharedProperty);
  assert.deepEqual(lease.rawTranswesternFeed, leaseFeed);
  assert.equal(sale.salePriceUsd, 2500000);
  assert.equal(lease.salePriceUsd, undefined);
  assert.equal(lease.leaseRateText, "$17/SF");
  assert.equal(lease.photos[0], leaseFeed.PropertyImage);
  assert.deepEqual(lease.transwesternBuildingFacts, sale.transwesternBuildingFacts);
  assert.deepEqual(lease.transwesternDocumentMediaObservations, sale.transwesternDocumentMediaObservations);

  const capture = (row: any) => ({
    ...row, inventoryObservedAt: undefined, detailObservedAt: undefined,
    freshnessProvenance: undefined,
    transwesternBuildingFacts: { ...row.transwesternBuildingFacts, observedAt: undefined },
    transwesternDocumentMediaObservations: { ...row.transwesternDocumentMediaObservations, observedAt: undefined },
  });
  const other = transwesternRun(Infinity, false, false);
  assert.deepEqual(capture((await other("sale")).listings[0]), capture(sale));
  assert.deepEqual(capture((await other("lease")).listings[0]), capture(lease));
  assert.equal(calls.length, 13);
  const waits = calls.filter(call => call.bucket === null).map(call => call.waitFor);
  assert.ok(waits[0]);
  assert.deepEqual(waits, [waits[0], waits[0], waits[0]]);
});

test("Transwestern fetches live after a changed identity, a failed observation, a full cache or a new attempt", async t => {
  for (const scenario of ["default", "changed address", "different slug", "lease-only bucket", "failed sale", "budget", "new attempt", "changed generation", "changed start", "capped", "non-strict", "monitor"]) {
    await t.test(scenario, async t => {
      strictTranswesternEnv(t);
      if (scenario === "default") delete process.env.CRE_TRANSWESTERN_DETAIL_REUSE;
      if (scenario === "non-strict") delete process.env.CRE_REQUIRE_FRESH_DETAILS;
      const leaseFeed = { ...sharedProperty };
      if (scenario === "changed address") leaseFeed.FullAddress = "200 Main Street";
      if (scenario === "different slug") leaseFeed.PageUrl = "another-shared-property";
      if (scenario === "budget") {
        const byteLength = Buffer.byteLength;
        t.mock.method(Buffer, "byteLength", (value: string, encoding?: BufferEncoding) =>
          value === sharedDetail.markdown ? TRANSWESTERN_DETAIL_REUSE_MAX_BYTES + 1 : byteLength(value, encoding));
      }
      let sharedFeedCalls = 0;
      const detailUrls: string[] = [];
      t.mock.method(firecrawl, "scrape", async (url: string) => {
        const bucket = new URL(url).searchParams.get("DealsType");
        if (bucket === "Sale or Lease") {
          const rows = sharedFeedCalls++ === 0 ? [sharedProperty] : scenario === "lease-only bucket" ? [] : [leaseFeed];
          return { rawHtml: JSON.stringify(rows) };
        }
        if (bucket === "Lease" && scenario === "lease-only bucket") return { rawHtml: JSON.stringify([leaseFeed]) };
        if (bucket) return { rawHtml: "[]" };
        detailUrls.push(url);
        if (scenario === "failed sale" && detailUrls.length === 1) return { ...sharedDetail, rawHtml: "<h1>Page not found</h1>" };
        return sharedDetail;
      });
      const max = scenario === "capped" ? 1 : Infinity;
      const monitor = scenario === "monitor";
      const run = transwesternRun(max, monitor, true);
      const sale = (await run("sale")).listings[0]!;
      if (scenario === "changed generation") process.env.CRE_REFRESH_GENERATION = "tw-generation-b";
      if (scenario === "changed start") process.env.CRE_REFRESH_STARTED_AT = "2026-01-02T00:00:00Z";
      const leaseRun = scenario === "new attempt" ? transwesternRun(max, monitor, true) : run;
      const lease = (await leaseRun("lease")).listings[0]!;
      assert.equal(Boolean(sale.detailError), scenario === "failed sale");
      assert.equal(lease.detailError, undefined);
      assert.equal(lease.freshnessProvenance.cacheDisposition, "live");
      assert.equal(detailUrls.length, monitor ? 0 : 2);
      assert.equal(lease.id, leaseFeed.PageUrl);
      assert.equal(lease.street, leaseFeed.FullAddress);
    });
  }
});

test("Transwestern rechecks a disappeared lease detail once and enriches only new or changed feed rows", async t => {
  strictTranswesternEnv(t);
  delete process.env.CRE_TRANSWESTERN_DETAIL_REUSE;
  const gone = { ...sharedProperty, PageUrl: "disappeared-property", BuildingName: "Disappeared Property" };
  const changed = { ...sharedProperty, PageUrl: "changed-property", BuildingName: "Changed Property" };
  const updated = { ...changed, Price: 19 };
  const fresh = { ...sharedProperty, PageUrl: "new-property", BuildingName: "New Property" };
  const added = { ...sharedProperty, PageUrl: "added-property", BuildingName: "Added Property" };
  const initial = [gone, sharedProperty, changed];
  const current = [sharedProperty, updated, fresh, added];
  const calls: Array<{ bucket: string | null; maxAge?: number }> = [];
  const details: string[] = [];
  let leasePass = 0;
  t.mock.method(firecrawl, "scrape", async (url: string, options: { maxAge?: number }) => {
    const bucket = new URL(url).searchParams.get("DealsType");
    calls.push({ bucket, maxAge: options.maxAge });
    if (bucket) return {
      rawHtml: JSON.stringify(bucket === "Lease" ? (leasePass++ === 0 ? initial : current) : []),
      metadata: { statusCode: 200, url, sourceURL: url },
    };
    const slug = new URL(url).pathname.split("/").pop()!;
    details.push(slug);
    if (slug === gone.PageUrl) return {
      rawHtml: "<html><title>Page Not Found</title><h1>Page Not Found</h1></html>",
      markdown: "Page Not Found", links: [],
      metadata: { statusCode: 404, url: "https://transwestern.com/404", sourceURL: url, title: "Page Not Found" },
    };
    const row = [...current, changed].find(row => row.PageUrl === slug)!;
    assert.ok(row, `unexpected detail request: ${url}`);
    return {
      ...sharedDetail,
      rawHtml: sharedDetail.rawHtml.replaceAll("Shared Property", row.BuildingName),
      markdown: sharedDetail.markdown.replaceAll("Shared Property", row.BuildingName),
    };
  });
  const result = await transwesternRun(Infinity, false, true)("lease");
  assert.deepEqual(result.listings.map(row => row.id), current.map(row => row.PageUrl));
  assert.equal(result.totalAvailable, current.length);
  assert.equal(result.truncated, false);
  assert.deepEqual(calls.filter(call => call.bucket).map(call => call.bucket),
    ["Lease", "Sublease", "Sale or Lease", "Lease", "Sublease", "Sale or Lease"]);
  assert.ok(calls.every(call => call.maxAge === 0));
  assert.equal(details.filter(slug => slug === sharedProperty.PageUrl).length, 1);
  assert.equal(details.filter(slug => slug === changed.PageUrl).length, 2);
  assert.equal(details.filter(slug => slug === gone.PageUrl).length, 1);
  for (const row of current) {
    const listing = result.listings.find(listing => listing.id === row.PageUrl)!;
    assert.equal(listing.detailError, undefined);
    assert.equal(listing.freshnessProvenance.cacheDisposition, "live");
    assert.equal(listing.freshnessProvenance.generationId, process.env.CRE_REFRESH_GENERATION);
    assert.equal(listing.yearBuilt, 1987);
    assert.deepEqual(listing.rawTranswesternFeed, row);
    assert.ok(listing.detailObservedAt);
  }
  const retained = JSON.stringify(result.retainedObservations ?? []);
  const evidence = JSON.parse(retained)[0];
  const healthy = result.listings.find(row => row.id === sharedProperty.PageUrl);
  assert.equal(healthy.inventoryObservedAt, evidence.sourceObservation.inventoryObservedAt);
  assert.ok(Date.parse(healthy.detailObservedAt) <= Date.parse(evidence.recheckedAt));
  assert.ok(Date.parse(evidence.sourceObservation.transwesternNotFound.observedAt) <= Date.parse(evidence.recheckedAt));
  assert.ok(retained.includes(gone.PageUrl));
  assert.ok(retained.includes(transwesternDetailUrl(gone.PageUrl)!));
  assert.ok(retained.includes("Page Not Found"));
  assert.ok(retained.includes("404"));
});

test("Transwestern never clears failed detail proof with contradictory inventory or an unsupported cap", async t => {
  for (const scenario of ["healthy peer disappears", "404 still listed", "generic mismatch", "capped",
    "bad metadata", "broken JSON", "conflicting slug", "new peer fails"]) {
    await t.test(scenario, async t => {
      strictTranswesternEnv(t);
      delete process.env.CRE_TRANSWESTERN_DETAIL_REUSE;
      const gone = { ...sharedProperty, PageUrl: "disappeared-property", BuildingName: "Disappeared Property" };
      const initial = [gone, sharedProperty];
      const buckets: string[] = [];
      const details: string[] = [];
      let leasePass = 0;
      t.mock.method(firecrawl, "scrape", async (url: string, options: { maxAge?: number }) => {
        assert.equal(options.maxAge, 0);
        const bucket = new URL(url).searchParams.get("DealsType");
        if (bucket) {
          buckets.push(bucket);
          const current = scenario === "healthy peer disappears" ? [] : scenario === "404 still listed" ? initial : [sharedProperty];
          if (scenario === "new peer fails") current.push({ ...sharedProperty, PageUrl: "new-property" });
          if (scenario === "conflicting slug") current.push({ ...sharedProperty, FullAddress: "200 Elsewhere" });
          if (buckets.length > 3 && scenario === "broken JSON") {
            return { rawHtml: '{"incomplete":' + JSON.stringify(current), metadata: { statusCode: 200, url, sourceURL: url } };
          }
          return {
            rawHtml: JSON.stringify(bucket === "Lease" ? (leasePass++ === 0 ? initial : current) : []),
            metadata: { statusCode: buckets.length > 3 && scenario === "bad metadata" ? 503 : 200, url, sourceURL: url },
          };
        }
        details.push(url);
        if (url === transwesternDetailUrl(gone.PageUrl)) return scenario === "generic mismatch"
          ? { ...sharedDetail, rawHtml: sharedDetail.rawHtml.replaceAll("Shared Property", "Wrong Property"), markdown: "Wrong Property" }
          : {
            rawHtml: "<html><title>Page Not Found</title><h1>Page Not Found</h1></html>",
            markdown: "Page Not Found", links: [],
            metadata: { statusCode: 404, url: "https://transwestern.com/404", sourceURL: url, title: "Page Not Found" },
          };
        if (url.endsWith("/new-property")) return { rawHtml: "<h1>Wrong Property</h1>" };
        assert.equal(url, transwesternDetailUrl(sharedProperty.PageUrl));
        return sharedDetail;
      });
      const result = await transwesternRun(scenario === "capped" ? 1 : Infinity, false, true)("lease");
      const failed = scenario === "new peer fails" ? "new-property" : gone.PageUrl;
      assert.ok(result.listings.some(row => row.id === failed && row.detailError), "the rejected detail must remain unqualified");
      const originalBuckets = ["Lease", "Sublease", "Sale or Lease"];
      if (scenario === "broken JSON" || scenario === "bad metadata") assert.equal(buckets.length, 4);
      else assert.deepEqual(buckets, scenario === "generic mismatch" || scenario === "capped"
        ? originalBuckets : [...originalBuckets, ...originalBuckets]);
      assert.equal(details.filter(url => url === transwesternDetailUrl(gone.PageUrl)).length, 1);
    });
  }
});

test("canonicalTranswesternUrl resolves relative paths and rejects junk", () => {
  assert.equal(
    canonicalTranswesternUrl("/property/dallas-office"),
    "https://transwestern.com/property/dallas-office"
  );
  assert.equal(canonicalTranswesternUrl("javascript:void(0)"), null);
  assert.equal(canonicalTranswesternUrl("-"), null);
  assert.equal(canonicalTranswesternUrl(null), null);
});

test("transwesternDetailUrl builds property slug URLs", () => {
  assert.equal(
    transwesternDetailUrl("dallas-midtown-tower"),
    "https://transwestern.com/property/dallas-midtown-tower"
  );
  assert.equal(transwesternDetailUrl("-"), null);
  assert.equal(transwesternDetailUrl(null), null);
});

// Minimized public property template observed at
// https://transwestern.com/property/hollowell-english on 2026-10-11.
// This template has no availability table; feed identity text is HTML encoded.
const currentPropertyHtml = `
  <main class="property-dtl">
    <h1>Hollowell &amp; English</h1>
    <section class="property-dscptn">Property overview</section>
    <table id="tblAttachments"><tr><td>Property documents</td></tr></table>
  </main>
`;
const currentPropertyRow = { BuildingName: "Hollowell &amp; English" };

test("Transwestern recognizes the public property template without availability", () => {
  const variants = [
    currentPropertyHtml,
    currentPropertyHtml.replace(/<table[\s\S]*?<\/table>/, ""),
    currentPropertyHtml.replace(/<section[\s\S]*?<\/section>/, ""),
  ];
  for (const rawHtml of variants) {
    assert.equal(transwesternDetailPageIsUsable({
      rawHtml: rawHtml.replace(/Hollowell &amp; English/g, "Sample Property"),
      markdown: "Sample Property",
      links: [],
    }, { BuildingName: "Sample Property" }), true);
  }
});

test("Transwestern compares HTML encoded feed identities with decoded headings", () => {
  assert.equal(transwesternDetailPageIsUsable({
    rawHtml: currentPropertyHtml,
    markdown: "Hollowell & English",
    links: [],
  }, currentPropertyRow), true);
});

test("Transwestern rejects wrong identity, challenges, and incomplete property pages", () => {
  const rejected = [
    ["wrong identity", currentPropertyHtml.replace(/Hollowell &amp; English/g, "Other Property")],
    ["challenge", `${currentPropertyHtml}<p>Verify you are human</p>`],
    ["not found", `${currentPropertyHtml}<p>Page not found</p>`],
    ["empty", ""],
    ["heading only", "<h1>Hollowell &amp; English</h1>"],
    ["property shell only", '<main class="property-dtl"><h1>Hollowell &amp; English</h1></main>'],
    ["attachment table outside property template", '<h1>Hollowell &amp; English</h1><table id="tblAttachments"></table>'],
    ["body outside property shell", '<main class="property-dtl"><h1>Hollowell &amp; English</h1></main><section class="property-dscptn">Overview</section><table id="tblAttachments"></table>'],
    ["missing identity", '<main class="property-dtl"><section class="property-dscptn">Overview</section></main>'],
  ];
  for (const [reason, rawHtml] of rejected) {
    assert.equal(transwesternDetailPageIsUsable({
      rawHtml,
      markdown: "",
      links: [],
    }, currentPropertyRow), false, reason);
  }
});

test("Transwestern lease feed remains fail-closed when a row has no provider identity", async () => {
  const original = firecrawl.scrape;
  (firecrawl as any).scrape = async () => ({
    rawHtml: JSON.stringify([
      { PageUrl: "sample-property", BuildingName: "Sample Property" },
      { PageUrl: "-", BuildingName: "Unlinked Property" },
    ]),
  });
  try {
    await assert.rejects(
      srcTranswestern("lease", 1, false),
      /Transwestern lease\/Lease feed row lacks a valid PageUrl identity/
    );
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("transwesternTransactionType maps bucket labels", () => {
  assert.equal(transwesternTransactionType("Sale"), "Sale");
  assert.equal(transwesternTransactionType("Lease"), "Lease");
  assert.equal(transwesternTransactionType("Sublease"), "Sublease");
  assert.equal(transwesternTransactionType("Sale or Lease"), "Sale/Lease");
});

test("transwesternSizeText formats square footage", () => {
  assert.equal(transwesternSizeText({ PropertySize: 12500 }), "12,500 SF");
  assert.equal(transwesternSizeText({ PropertySize: 0 }), null);
  assert.equal(transwesternSizeText({}), null);
});

test("transwesternPriceText formats sale price or lease fallback", () => {
  assert.equal(transwesternPriceText({ Price: 2500000 }, "sale"), "$2,500,000");
  assert.equal(transwesternPriceText({ Price: 0 }, "sale"), "Contact broker for pricing");
  assert.equal(transwesternPriceText({ Price: 0 }, "lease"), null);
});

test("parseTranswesternFacts extracts label/value pairs", () => {
  const html = `
    <ul class="property-facts">
      <li><b>Year Built:</b> 1987</li>
      <li><strong>Class:</strong> A</li>
    </ul>
  `;
  const $ = cheerio.load(html);
  assert.deepEqual(parseTranswesternFacts($), {
    "Year Built": "1987",
    Class: "A",
  });
});

test("transwesternStructured lifts year_built/units/floors/parking/zoning from facts", () => {
  const out = transwesternStructured({
    "Year Built": "1987",
    "No. of Units": "120",
    Floors: "8 stories",
    "Parking Spaces": "350",
    Zoning: "C-2 Commercial",
    Class: "A", // unmapped -> ignored
  });
  assert.equal(out.yearBuilt, 1987);
  assert.equal(out.units, 120);
  assert.equal(out.floors, 8);
  assert.equal(out.parkingSpaces, 350);
  assert.equal(out.zoning, "C-2 Commercial");
});

test("transwesternStructured emits nothing for a sparse/empty facts block", () => {
  assert.deepEqual(transwesternStructured({}), {});
  // An out-of-range year is rejected (guards a misparsed token).
  assert.deepEqual(transwesternStructured({ "Year Built": "12" }), {});
});

test("parseTranswesternAvailability parses suite rows", () => {
  const html = `
    <table id="tblAvailability">
      <tr><th>Suite</th><th>Size</th><th>Rate</th><th>Type</th></tr>
      <tr><td>1200</td><td>4,500 SF</td><td>$32/SF</td><td>Office</td></tr>
      <tr><td>1400</td><td>2,100 SF</td><td>$28/SF</td><td>Office</td></tr>
    </table>
  `;
  const $ = cheerio.load(html);
  const rows = parseTranswesternAvailability($);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].suite, "1200");
  assert.equal(rows[0].size, "4,500 SF");
  assert.equal(rows[0].rate, "$32/SF");
  assert.equal(rows[0].type, "Office");
});

// ---------------------------------------------------------------------------
// liftTranswesternScalars — Phase-2 data-lift tests using real fixture blobs
// ---------------------------------------------------------------------------

test("liftTranswesternScalars: industrial sale (1025-w-national-avenue) lifts class/clearHeight/docks/doors/power/rail", () => {
  const raw = fx("1025-w-national-avenue");
  const facts = raw.transwesternFacts as Record<string, string>;
  const avail = raw.availability as Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>;
  const url = raw.url as string;

  const out = liftTranswesternScalars(facts, avail, url);

  // buildingClass: facts['Class'] = 'B' -> normBuildingClass -> 'B'
  assert.equal(out.buildingClass, "B");

  // clearHeightFt: facts['Clear Height(max)'] = '16' -> 16
  assert.equal(out.clearHeightFt, 16);

  // dockDoors: facts['Docks'] = '1'
  assert.equal(out.dockDoors, 1);

  // driveInDoors: facts['Grade Level Doors'] = '1'
  assert.equal(out.driveInDoors, 1);

  // powerService: facts['Power'] = '1200a'
  assert.equal(out.powerService, "1200a");

  // railServed: facts['Rail'] = 'No' -> false
  assert.equal(out.railServed, false);

  // canonicalUrl from url
  assert.equal(out.canonicalUrl, "https://transwestern.com/property/1025-w-national-avenue");

  // Availability row is type='Sale' -> not counted toward availableSf or lease rates
  assert.equal(out.availableSf, undefined);
  assert.equal(out.leaseRateMin, undefined);
  assert.equal(out.leaseRateMax, undefined);
  assert.equal(out.leaseRateType, undefined);

  // minDivisibleSf/maxDivisibleSf from size '24,990'
  assert.equal(out.minDivisibleSf, 24990);
  assert.equal(out.maxDivisibleSf, 24990);

  // extraFacts: Typical Floor Size is long-tail (no Yard/Crane in this fixture)
  assert.ok(out.extraFacts && "typical_floor_size" in out.extraFacts, "extraFacts should contain typical_floor_size");
  assert.equal(out.extraFacts?.["typical_floor_size"], "24,990");
});

test("liftTranswesternScalars: lease listing (455-kehoe-boulevard) lifts lease rates, Absolute Net -> nnn, availableSf, extraFacts", () => {
  const raw = fx("455-kehoe-boulevard");
  const facts = raw.transwesternFacts as Record<string, string>;
  const avail = raw.availability as Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>;
  const url = raw.url as string;

  const out = liftTranswesternScalars(facts, avail, url);

  // buildingClass: facts['Class'] = 'C'
  assert.equal(out.buildingClass, "C");

  // No clear height or docks/doors/power/rail in this fixture
  assert.equal(out.clearHeightFt, undefined);
  assert.equal(out.dockDoors, undefined);
  assert.equal(out.driveInDoors, undefined);
  assert.equal(out.powerService, undefined);
  assert.equal(out.railServed, undefined);

  // availableSf: sum of non-sale sizes: 3036 + 3122 = 6158
  assert.equal(out.availableSf, 6158);

  // minDivisibleSf / maxDivisibleSf
  assert.equal(out.minDivisibleSf, 3036);
  assert.equal(out.maxDivisibleSf, 3122);

  // leaseRateMin / leaseRateMax: both rows have $11.75/SF -> min=11.75, max=null (single rate)
  // Note: parseLeaseRate on '$11.75' returns {min:11.75,...} (bare amount, trusted as-is).
  assert.equal(out.leaseRateMin, 11.75);
  assert.equal(out.leaseRateMax, null);

  // leaseRateType: 'Absolute Net' in raw[] -> maps to 'nnn'
  assert.equal(out.leaseRateType, "nnn");

  // extraFacts: Year Renovated, Typical Floor Size, Elevators
  assert.ok(out.extraFacts, "extraFacts should be present");
  assert.equal(out.extraFacts?.["year_renovated"], "1998");
  assert.equal(out.extraFacts?.["typical_floor_size"], "34,567");
  assert.equal(out.extraFacts?.["elevators"], "0");
});

test("liftTranswesternScalars: office sale (reserve-1) emits extraFacts for Year Renovated/Elevators/Typical Floor Size", () => {
  const raw = fx("reserve-1");
  const facts = raw.transwesternFacts as Record<string, string>;
  const avail = raw.availability as Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>;
  const url = raw.url as string;

  const out = liftTranswesternScalars(facts, avail, url);

  // buildingClass: 'B'
  assert.equal(out.buildingClass, "B");

  // No availableSf (only sale rows)
  assert.equal(out.availableSf, undefined);

  // extraFacts
  assert.ok(out.extraFacts, "extraFacts should be present");
  assert.equal(out.extraFacts?.["year_renovated"], "2021");
  assert.equal(out.extraFacts?.["elevators"], "1");
  assert.equal(out.extraFacts?.["typical_floor_size"], "5,374");

  // canonicalUrl
  assert.equal(out.canonicalUrl, "https://transwestern.com/property/reserve-1");
});

test("liftTranswesternScalars: land sale with real acreage (seq-us-67-fm-2280) converts Land Area (ac) to lotSf", () => {
  const raw = fx("seq-us-67-fm-2280");
  const facts = raw.transwesternFacts as Record<string, string>;
  const avail = raw.availability as Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>;
  const url = raw.url as string;

  const out = liftTranswesternScalars(facts, avail, url);

  // Land Area (ac) = '29.2' -> 29.2 * 43560 = 1,271,952 SF
  assert.ok(out.lotSf !== undefined && out.lotSf !== null, "lotSf should be set");
  assert.ok(Math.abs((out.lotSf as number) - 29.2 * 43560) < 1, `lotSf should be ~${29.2 * 43560}, got ${out.lotSf}`);

  // apn: Parcel = '1'
  assert.equal(out.apn, "1");

  // No building class (no Class fact)
  assert.equal(out.buildingClass, undefined);
});

test("liftTranswesternScalars: DQ guard suppresses lotSf when Land Area (ac) is suspiciously large (29,185 looks like SF)", () => {
  const raw = fx("2390-n-druid-hills-rd-ne");
  const facts = raw.transwesternFacts as Record<string, string>;
  const avail = raw.availability as Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>;
  const url = raw.url as string;

  const out = liftTranswesternScalars(facts, avail, url);

  // Land Area (ac) = '29,185' -> 29185 >= 10000 threshold -> do NOT convert -> lotSf undefined
  assert.equal(out.lotSf, undefined);

  // No Class, no industrial fields
  assert.equal(out.buildingClass, undefined);
  assert.equal(out.dockDoors, undefined);
});

test("liftTranswesternScalars: empty facts / empty availability never throws and emits no fields", () => {
  const out = liftTranswesternScalars({}, [], null);
  assert.equal(out.buildingClass, undefined);
  assert.equal(out.clearHeightFt, undefined);
  assert.equal(out.dockDoors, undefined);
  assert.equal(out.driveInDoors, undefined);
  assert.equal(out.powerService, undefined);
  assert.equal(out.railServed, undefined);
  assert.equal(out.apn, undefined);
  assert.equal(out.lotSf, undefined);
  assert.equal(out.minDivisibleSf, undefined);
  assert.equal(out.maxDivisibleSf, undefined);
  assert.equal(out.availableSf, undefined);
  assert.equal(out.leaseRateMin, undefined);
  assert.equal(out.leaseRateMax, undefined);
  assert.equal(out.leaseRateType, undefined);
  assert.equal(out.canonicalUrl, undefined);
  assert.equal(out.extraFacts, undefined);
});

test("liftTranswesternScalars: lease type vocabulary matches NNN, FSG, MG without hardcoded index", () => {
  // NNN token in a raw[] cell at various positions
  const availNnn = [
    { raw: ["109", "1,500", "$10.00", "Direct-New", "1,500", "NNN"], rate: "$10.00", size: "1,500", type: "Direct-New" },
  ];
  const outNnn = liftTranswesternScalars({}, availNnn, null);
  assert.equal(outNnn.leaseRateType, "nnn");

  // FSG token
  const availFsg = [
    { raw: ["Suite A", "5,000", "$24.00/SF/YR", "Direct-New", "5,000", "FSG"], rate: "$24.00/SF/YR", size: "5,000", type: "Direct-New" },
  ];
  const outFsg = liftTranswesternScalars({}, availFsg, null);
  assert.equal(outFsg.leaseRateType, "full_service");

  // Modified Gross in the middle
  const availMg = [
    { raw: ["100", "Modified Gross", "2,000", "$18.50/SF", "2,000"], rate: "$18.50/SF", size: "2,000", type: "Direct-New" },
  ];
  const outMg = liftTranswesternScalars({}, availMg, null);
  assert.equal(outMg.leaseRateType, "modified_gross");

  // No matching type -> undefined
  const availNoType = [
    { raw: ["200", "1,000", "$15.00/SF", "Direct-New"], rate: "$15.00/SF", size: "1,000", type: "Direct-New" },
  ];
  const outNoType = liftTranswesternScalars({}, availNoType, null);
  assert.equal(outNoType.leaseRateType, undefined);
});

test("liftTranswesternScalars: lease rates > 1000 psf are excluded (implausible guard)", () => {
  const avail = [
    { raw: ["A1", "2,000", "$5000/SF/YR", "Direct-New"], rate: "$5000/SF/YR", size: "2,000", type: "Direct-New" },
  ];
  const out = liftTranswesternScalars({}, avail, null);
  // parseLeaseRate caps at 500 -> returns min=null; leaseRateMin should be absent
  assert.equal(out.leaseRateMin, undefined);
});

test("liftTranswesternScalars: railServed parses Yes/No/absent correctly", () => {
  assert.equal(liftTranswesternScalars({ Rail: "Yes" }, [], null).railServed, true);
  assert.equal(liftTranswesternScalars({ Rail: "No" }, [], null).railServed, false);
  // 'no' lowercase
  assert.equal(liftTranswesternScalars({ Rail: "no" }, [], null).railServed, false);
  // Absent key -> undefined
  assert.equal(liftTranswesternScalars({}, [], null).railServed, undefined);
});


test("Transwestern real source mapper excludes basemap tiles while preserving property richness and freshness", async () => {
  const original = firecrawl.scrape;
  const tile = "https://mapsresources-pa.googleapis.com/v1/tiles?layer=basemap";
  const gallery = "https://images.transwestern.com/property/gallery.jpg";
  const feedImage = "https://images.transwestern.com/property/feed.jpg";
  const flyer = "https://transwestern.com/property/flyer.pdf";
  const feedRow = {
    PageUrl: "sample-property", BuildingName: "Sample Property", PropertyTypeName: "Office",
    FullAddress: "100 Main Street", City: "Dallas", State: "TX", ZipCode: "75201",
    PropertySize: 10000, Price: 2500000, PropertyImage: feedImage,
  };
  const rawHtml = `<main class="property-dtl"><h1>Sample Property</h1>
    <section class="property-dscptn">Current property overview</section>
    <ul class="property-facts"><li><b>Year Built:</b> 1987</li></ul>
    <div class="photos-list"><a class="chocolat-image" href="${gallery}">Gallery</a></div>
    <table id="tblAttachments"><tr><td><a href="${flyer}">Property flyer</a></td></tr></table>
    <div class="PropertyVcard"><div class="v-card"><h3>Sample Broker</h3>
      <a href="/people/sample-broker">Sample Broker</a><a href="mailto:sample@example.test">Email</a>
      <a href="tel:2145550100">214-555-0100</a></div></div>
    <iframe src="https://player.vimeo.com/video/824804225"></iframe></main>`;
  const markdown = "Sample Property\nCurrent property overview";
  const calls: string[] = [];
  (firecrawl as any).scrape = async (url: string) => {
    calls.push(url);
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([feedRow]) };
    return { rawHtml, markdown, links: [flyer], images: [tile, gallery] };
  };
  try {
    const result = await srcTranswestern("sale", 1, false);
    assert.equal(calls.filter((url) => url === "https://transwestern.com/property/sample-property").length, 1);
    assert.equal(result.listings.length, 1);
    const listing = result.listings[0]!;
    assert.equal(listing.detailError, undefined);
    assert.deepEqual([...listing.photos].sort(), [gallery, feedImage].sort());
    assert.deepEqual(listing.transwesternPrimaryPhotoEvidence, { url: feedImage, basis: "provider_feed" });
    assert.equal(listing.id, "sample-property");
    assert.equal(listing.canonicalUrl, "https://transwestern.com/property/sample-property");
    assert.equal(listing.transactionType, "Sale");
    assert.equal(listing.buildingSizeSqft, 10000);
    assert.equal(listing.salePriceUsd, 2500000);
    assert.equal(listing.yearBuilt, 1987);
    assert.deepEqual(listing.rawTranswesternFeed, feedRow);
    assert.equal(listing.markdown, markdown);
    assert.ok(listing.documents.some((item: { url: string }) => item.url === flyer));
    assert.ok(listing.media.some((item: { provider: string }) => item.provider === "vimeo"));
    assert.equal(listing.contactsDetailed.length, 1);
    assert.equal(listing.contactsDetailed[0].name, "Sample Broker");
    assert.equal(listing.contactsDetailed[0].email, "sample@example.test");
    assert.equal(listing.brokerIds.length, 1);
    assert.equal(listing.freshnessProvenance.method, "transwestern_detail_page");
    assert.equal(listing.freshnessProvenance.cacheDisposition, "live");
    assert.ok(Number.isFinite(Date.parse(listing.inventoryObservedAt)));
    assert.ok(Date.parse(listing.detailObservedAt) >= Date.parse(listing.inventoryObservedAt));
    assert.deepEqual(listing.detailScrape, {
      url: listing.url, markdownLength: markdown.length, rawHtmlLength: rawHtml.length, linkCount: 1,
    });
  } finally {
    (firecrawl as any).scrape = original;
  }
});


// AGENTIC-5143 (W8): every Transwestern listing page links the same footer notices. They
// must not become listing documents (they were 8,027 rows on 2,003 listings), whether the
// page reaches them as an attachment-table anchor or as a plain page link. The page's own
// "Download flyer" button is a same-page `#property-downloads` anchor: the native extractor
// skips it rather than resolve it against the site host. A property microsite root linked
// from the attachment table is real collateral and stays.
test("Transwestern attaches no TREC notice, service page, privacy policy, benefits link or same-page anchor as a document", async () => {
  const original = firecrawl.scrape;
  const flyer = "https://transwestern.com/property/flyer.pdf";
  const guidOm = "https://i.transwestern.com/00000000-0000-4000-8000-000000000000/offering-memorandum.pdf";
  const micrositeRoot = "https://www.2000westloop.com/";
  const noticesAndPages = [
    "https://transwestern.com/Upload/TREC/TREC-H-A-SA.pdf",
    "https://transwestern.com/Upload/TREC/CN%201-2.pdf",
    "https://transwestern.com/Upload/TREC/TREC-FW-D.pdf",
    "https://transwestern.com/service/structured-finance",
  ];
  const attachmentTableBoilerplate = [
    "https://transwestern.com/privacy-policy",
    "https://health1.aetna.com/app/public/#/one/machine-readable-transparency-in-coverage",
  ];
  const feedRow = {
    PageUrl: "sample-property", BuildingName: "Sample Property", PropertyTypeName: "Office",
    FullAddress: "100 Main Street", City: "Dallas", State: "TX", ZipCode: "75201", PropertySize: 10000,
  };
  const rawHtml = `<main class="property-dtl"><h1>Sample Property</h1>
    <section class="property-dscptn">Current property overview</section>
    <a class="download-flyer-btn" href="#property-downloads">Download flyer</a>
    <table id="tblAttachments"><tr><td><a href="${flyer}">Property flyer</a></td>
      <td><a href="${guidOm}">Offering memorandum</a></td>
      <td><a href="${micrositeRoot}">Property website</a></td>
      ${attachmentTableBoilerplate.map((url) => `<td><a href="${url}">Footer</a></td>`).join("")}</tr></table>
    <footer>${noticesAndPages.map((url) => `<a href="${url}">Notice</a>`).join("")}</footer></main>`;
  (firecrawl as any).scrape = async (url: string) => {
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([feedRow]) };
    return {
      rawHtml, markdown: "Sample Property\nCurrent property overview",
      links: [flyer, guidOm, micrositeRoot, ...noticesAndPages, ...attachmentTableBoilerplate], images: [],
    };
  };
  try {
    const result = await srcTranswestern("sale", 1, false);
    assert.equal(result.listings.length, 1);
    const listing = result.listings[0]!;
    assert.equal(listing.detailError, undefined);
    assert.deepEqual(
      listing.documents.map((item: { url: string }) => item.url).sort(),
      [flyer, guidOm, micrositeRoot].sort(),
    );
    // Dropped, not demoted: the notices and service page do not reappear as links.
    const linkUrls = (listing.links ?? []).map((item: { url: string }) => item.url);
    for (const url of noticesAndPages) assert.ok(!linkUrls.includes(url), url);
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("Transwestern tile-only native gallery and feed image cannot bypass the shared image filter", async () => {
  const original = firecrawl.scrape;
  const tile = "https://mapsresources-pa.googleapis.com/v1/tiles?layer=basemap";
  const flyer = "https://transwestern.com/property/flyer.pdf";
  const feedRow = {
    PageUrl: "sample-property", BuildingName: "Sample Property", PropertyTypeName: "Office",
    PropertyImage: tile, PropertySize: 10000,
  };
  (firecrawl as any).scrape = async (url: string) => {
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([feedRow]) };
    return {
      rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
        <section class="property-dscptn">Current detail without property photos</section>
        <div class="photos-list"><a class="chocolat-image" href="${tile}">Map</a></div>
        <table id="tblAttachments"><tr><td><a href="${flyer}">Flyer</a></td></tr></table></main>`,
      markdown: "Current detail without property photos", links: [flyer], images: [],
    };
  };
  try {
    const result = await srcTranswestern("sale", 1, false);
    assert.equal(result.listings.length, 1);
    const listing = result.listings[0]!;
    assert.equal(listing.photos, undefined, "prune omits an empty photos array; no native tile may reappear");
    assert.equal(listing.detailError, undefined);
    assert.equal(listing.id, "sample-property");
    assert.equal(listing.name, "Sample Property");
    assert.equal(listing.buildingSizeSqft, 10000);
    assert.deepEqual(listing.rawTranswesternFeed, feedRow);
    assert.equal(listing.markdown, "Current detail without property photos");
    assert.ok(listing.documents.some((item: { url: string }) => item.url === flyer));
    assert.equal(listing.freshnessProvenance.cacheDisposition, "live");
    assert.ok(Number.isFinite(Date.parse(listing.detailObservedAt)));
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("Transwestern real mapper prioritizes retained provider feed photo without changing remaining harvest order", async () => {
  const original = firecrawl.scrape;
  const feedImage = "https://images.transwestern.com/property/feed-primary.jpg";
  const otherImages = [
    "https://images.transwestern.com/property/first-harvested.jpg",
    "https://images.transwestern.com/property/second-harvested.jpg",
    "https://images.transwestern.com/property/third-harvested.jpg",
  ];
  const feedRow = {
    PageUrl: "sample-property", BuildingName: "Sample Property",
    PropertyTypeName: "Office", PropertyImage: feedImage, PropertySize: 10000,
  };
  (firecrawl as any).scrape = async (url: string) => {
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([feedRow]) };
    return {
      rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
        <section class="property-dscptn">Current property overview</section></main>`,
      markdown: "Sample Property\nCurrent property overview",
      images: otherImages,
      links: [],
    };
  };
  try {
    const result = await srcTranswestern("sale", 1, false);
    assert.equal(result.listings.length, 1);
    const listing = result.listings[0]!;
    assert.equal(listing.detailError, undefined);
    assert.deepEqual(listing.photos, [feedImage, ...otherImages]);
    assert.deepEqual(listing.transwesternPrimaryPhotoEvidence, { url: feedImage, basis: "provider_feed" });
    assert.deepEqual(listing.rawTranswesternFeed, feedRow);
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("Transwestern promotes the published detail rendition of the same feed cover", async (t) => {
  const asset = "1345771b-0d0d-f111-8406-00224805f490";
  const source = "https://s3.amazonaws.com/transwestern-property/Images/";
  const cdn = "https://images.transwestern.com/f00000000081388/s3.amazonaws.com/transwestern-property/Images/";
  const feed = `${source}${asset}_s.jpg`;
  const medium = `${source}${asset}_m.jpg`;
  const full = `${cdn}${asset}_t.jpg`;
  const alternateFull = `${source}${asset}_t.jpg`;
  const other = `${cdn}1245771b-0d0d-f111-8406-00224805f490_t.jpg`;
  const otherMedium = `${source}1145771b-0d0d-f111-8406-00224805f490_m.jpg`;
  const icon = "https://images.transwestern.com/f00000000081388/transwestern.com/assets/images/comment-icon-green.png";
  const banner = (url: string) => `<section class="cmn-banner bnr-inner property-dtl-bnr" style="background-image: url(${url})"></section>`;
  const gallery = (url: string) => `<div class="photos-list"><a class="chocolat-image" href="${url}">Gallery</a></div>`;
  const basis = "property_detail_rendition";
  const cases = [
    { name: "accepts the actual banner and removes its smaller and mirrored copies", detail: banner(full) + gallery(other),
      images: [feed, medium, alternateFull, otherMedium, icon], photos: [full, otherMedium, other], primary: { url: full, basis } },
    { name: "retains an observed medium cover when it is the sole rendition", detail: "", feed: medium, images: [medium, icon],
      photos: [medium], primary: { url: medium, basis: "provider_feed" } },
    { name: "accepts the same asset from the scoped gallery when the banner is absent", detail: gallery(other) + gallery(full), images: [feed, icon], photos: [full, other], primary: { url: full, basis } },
    { name: "retains the feed when the render only exposes a different gallery photo", detail: banner(other) + gallery(other), images: [feed, icon], photos: [feed, other], primary: { url: feed, basis: "provider_feed" } },
    { name: "ignores ambiguous banners", detail: banner(full) + banner(other), images: [feed, icon], photos: [feed], primary: { url: feed, basis: "provider_feed" } },
    { name: "ignores a matching-looking banner on another host", detail: banner(full.replace("images.transwestern.com", "images.transwestern.com.example.test")), images: [feed, icon], photos: [feed], primary: { url: feed, basis: "provider_feed" } },
    { name: "a generic harvested URL alone does not prove the cover", detail: "", images: [feed, full, icon], photos: [feed, full], primary: { url: feed, basis: "provider_feed" } },
  ];
  for (const scenario of cases) {
    await t.test(scenario.name, async () => {
      const row = { PageUrl: "sample-property", BuildingName: "Sample Property", PropertyImage: scenario.feed ?? feed };
      const original = firecrawl.scrape;
      (firecrawl as any).scrape = async (url: string) => {
        if (url.includes("/properties?")) return { rawHtml: JSON.stringify([row]) };
        assert.equal(url, "https://transwestern.com/property/sample-property");
        return {
          rawHtml: `<main class="property-dtl"><h1>Sample Property</h1><section class="property-dscptn">Overview</section>${scenario.detail}</main>`,
          markdown: "Current overview", images: scenario.images, links: [],
        };
      };
      try {
        const result = await srcTranswestern("sale", 1, false);
        const listing = result.listings[0]!;
        assert.equal(listing.detailError, undefined);
        assert.deepEqual(listing.photos, scenario.photos);
        assert.deepEqual(listing.transwesternPrimaryPhotoEvidence, scenario.primary);
        assert.deepEqual(listing.rawTranswesternFeed, row);
        assert.deepEqual(listing.transwesternExcludedPhotoEvidence, {
          schema: "transwestern-photo-role-v1",
          entries: [{ url: icon, role: "template_resource", basis: "existing_source_template_policy" }],
        });
      } finally {
        (firecrawl as any).scrape = original;
      }
    });
  }
});

test("Transwestern real mapper requires retained source-role primary photo witnesses", async (t) => {
  const first = "https://images.transwestern.com/property/first.jpg";
  const gallery = "https://images.transwestern.com/property/gallery.jpg";
  const second = "https://images.transwestern.com/property/second.jpg";
  const feed = "https://images.transwestern.com/property/feed.jpg";
  const tile = "https://mapsresources-pa.googleapis.com/v1/tiles?layer=basemap";
  const cases = [
    { name: "feed outranks exact gallery", feed, images: [first, gallery, second],
      html: `<div class="photos-list"><a class="chocolat-image" href="${gallery}">Gallery</a></div>`,
      photos: [feed, first, gallery, second], evidence: { url: feed, basis: "provider_feed" } },
    { name: "feedless exact gallery promotes only one retained URL", feed: undefined, images: [first, second],
      html: `<div class="photos-list"><a class="chocolat-image" href="${gallery}">Gallery</a></div>`,
      photos: [gallery, first, second], evidence: { url: gallery, basis: "property_gallery" } },
    { name: "generic chocolat anchor is not primary authority", feed: undefined, images: [first, second],
      html: `<a class="chocolat-image" href="${gallery}">Unscoped image</a>`,
      photos: [first, second, gallery], evidence: undefined },
    { name: "filtered feed falls back to retained exact gallery", feed: tile, images: [first, second, tile],
      html: `<div class="photos-list"><a class="chocolat-image" href="${gallery}">Gallery</a></div>`,
      photos: [gallery, first, second], evidence: { url: gallery, basis: "property_gallery" } },
    { name: "no retained witness preserves harvest order", feed: tile, images: [first, second, tile],
      html: `<div class="photos-list"><a class="chocolat-image" href="${tile}">Map</a></div>`,
      photos: [first, second], evidence: undefined },
    { name: "promotion preserves existing deduplication", feed, images: [first, feed, first, second, feed],
      html: `<div class="photos-list"><a class="chocolat-image" href="${feed}">Gallery</a></div>`,
      photos: [feed, first, second], evidence: { url: feed, basis: "provider_feed" } },
  ];
  for (const scenario of cases) {
    await t.test(scenario.name, async () => {
      const original = firecrawl.scrape;
      const row = { PageUrl: "sample-property", BuildingName: "Sample Property",
        PropertySize: 10000, Price: 2500000, PropertyImage: scenario.feed };
      (firecrawl as any).scrape = async (url: string) => {
        if (url.includes("/properties?")) return { rawHtml: JSON.stringify([row]) };
        return { rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
          <section class="property-dscptn">Current property overview</section>${scenario.html}</main>`,
          markdown: "Current property overview", images: scenario.images, links: [] };
      };
      try {
        const result = await srcTranswestern("sale", 1, false);
        const listing = result.listings[0]!;
        assert.equal(listing.detailError, undefined);
        assert.deepEqual(listing.photos, scenario.photos);
        assert.deepEqual(listing.transwesternPrimaryPhotoEvidence, scenario.evidence);
        assert.deepEqual(listing.rawTranswesternFeed, JSON.parse(JSON.stringify(row)));
        assert.equal(listing.salePriceUsd, 2500000);
        assert.equal(listing.buildingSizeSqft, 10000);
        assert.equal(listing.markdown, "Current property overview");
      } finally {
        (firecrawl as any).scrape = original;
      }
    });
  }
});

test("Transwestern real mapper excludes known nonphoto roles without losing contact or property facts", async () => {
  const original = firecrawl.scrape;
  // Exact retained 9701 image URLs; contact identity text is sanitized.
  const avatar = "https://images.transwestern.com/f00000000081388/s3.amazonaws.com/transwestern-userphoto/THAWP1.jpg";
  const templates = [
    "https://transwestern.com/assets/images/tw_gl.png",
    "https://images.transwestern.com/f00000000081388/transwestern.com/assets/images/mail-3.png",
    "https://transwestern.com/assets/images/connect-image.png",
    "https://transwestern.com/assets/images/transwestern-mapmarker.png",
  ];
  const flyer = "https://transwestern.com/property/flyer.pdf";
  const row = { PageUrl: "sample-property", BuildingName: "Sample Property", PropertySize: 10000 };
  const markdown = "Sample Property\nCurrent property overview and broker contact";
  (firecrawl as any).scrape = async (url: string) => {
    if (url.includes("/properties?")) return { rawHtml: JSON.stringify([row]) };
    return {
      rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
        <section class="property-dscptn">Current property overview</section>
        <ul class="property-facts"><li><b>Year Built:</b> 1987</li></ul>
        <table id="tblAttachments"><tr><td><a href="${flyer}">Flyer</a></td></tr></table>
        <div class="PropertyVcard"><div class="v-card"><h3>Sample Broker</h3>
          <a href="/people/sample-broker">Profile</a><img src="${avatar}">
          <a href="mailto:sample@example.test">Email</a><a href="tel:2145550100">214-555-0100</a>
        </div></div></main>`,
      markdown, images: [avatar, ...templates], links: [flyer],
    };
  };
  try {
    const result = await srcTranswestern("sale", 1, false);
    const listing = result.listings[0]!;
    assert.equal(listing.detailError, undefined);
    // Existing prune semantics omit empty arrays; neither form may retain noise.
    assert.ok(listing.photos === undefined || Array.isArray(listing.photos));
    assert.deepEqual(listing.photos ?? [], []);
    assert.equal(listing.transwesternPhotoRoleVersion, "v1");
    assert.equal(listing.transwesternPrimaryPhotoEvidence, undefined);
    assert.deepEqual(listing.transwesternExcludedPhotoEvidence, {
      schema: "transwestern-photo-role-v1",
      entries: [
        { url: avatar, role: "broker_portrait", basis: "parsed_contact_avatar" },
        ...templates.map((url) => ({ url, role: "template_resource", basis: "existing_source_template_policy" })),
      ],
    });
    assert.equal(listing.contactsDetailed.length, 1);
    assert.equal(listing.contactsDetailed[0].avatarUrl, avatar);
    assert.equal(listing.contactsDetailed[0].name, "Sample Broker");
    assert.equal(listing.contactsDetailed[0].email, "sample@example.test");
    assert.equal(listing.contactsDetailed[0].phone, "214-555-0100");
    assert.equal(listing.contactsDetailed[0].profileUrl, "https://transwestern.com/people/sample-broker");
    assert.equal(listing.brokerIds.length, 1);
    assert.ok(listing.documents.some((item: { url: string }) => item.url === flyer));
    assert.equal(listing.markdown, markdown);
    assert.equal(listing.yearBuilt, 1987);
    assert.equal(listing.buildingSizeSqft, 10000);
    assert.deepEqual(listing.rawTranswesternFeed, row);
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("Transwestern real mapper retains positive property references and unknown external image roles", async (t) => {
  const avatar = "https://images.transwestern.com/f00000000081388/s3.amazonaws.com/transwestern-userphoto/THAWP1.jpg";
  const template = "https://transwestern.com/assets/images/tw_gl.png";
  const unknown = "https://external.example.test/unknown-resource.png";
  const cases = [
    { name: "feed beats parsed avatar role", feed: avatar, gallery: undefined,
      images: [avatar], expected: [avatar], basis: "provider_feed", extraCard: "" },
    { name: "exact gallery beats known template role", feed: undefined, gallery: template,
      images: [template], expected: [template], basis: "property_gallery", extraCard: "" },
    { name: "unknown external resource stays unknown and retained", feed: undefined, gallery: undefined,
      images: [unknown], expected: [unknown], basis: undefined, extraCard: "" },
    { name: "avatar-only card is not enough contact-role evidence", feed: undefined, gallery: undefined,
      images: [avatar], expected: [avatar], basis: undefined,
      extraCard: `<div class="v-card"><img src="${avatar}"></div>` },
    { name: "exact gallery wins over the same parsed broker avatar URL", feed: undefined, gallery: avatar,
      images: [avatar], expected: [avatar], basis: "property_gallery",
      extraCard: `<div class="v-card"><h3>Sample Broker</h3><img src="${avatar}"></div>` },
  ];
  for (const scenario of cases) {
    await t.test(scenario.name, async () => {
      const original = firecrawl.scrape;
      const row = { PageUrl: "sample-property", BuildingName: "Sample Property", PropertyImage: scenario.feed };
      (firecrawl as any).scrape = async (url: string) => {
        if (url.includes("/properties?")) return { rawHtml: JSON.stringify([row]) };
        return { rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
          <section class="property-dscptn">Current detail</section>
          ${scenario.gallery ? `<div class="photos-list"><a class="chocolat-image" href="${scenario.gallery}">Gallery</a></div>` : ""}
          ${scenario.feed ? `<div class="v-card"><h3>Sample Broker</h3><img src="${avatar}"></div>` : ""}
          ${scenario.extraCard}
          </main>`, markdown: "Current detail", images: scenario.images, links: [] };
      };
      try {
        const result = await srcTranswestern("sale", 1, false);
        const listing = result.listings[0]!;
        assert.equal(listing.detailError, undefined);
        assert.deepEqual(listing.photos, scenario.expected);
        assert.equal(listing.transwesternPhotoRoleVersion, "v1");
        assert.deepEqual(listing.transwesternPrimaryPhotoEvidence,
          scenario.basis ? { url: scenario.expected[0], basis: scenario.basis } : undefined);
        assert.equal(listing.transwesternExcludedPhotoEvidence, undefined);
      } finally {
        (firecrawl as any).scrape = original;
      }
    });
  }
});

test("Transwestern unavailable detail does not fabricate photo exclusion metadata", async () => {
  const original = firecrawl.scrape;
  const row = { PageUrl: "sample-property", BuildingName: "Sample Property" };
  (firecrawl as any).scrape = async (url: string) => url.includes("/properties?")
    ? { rawHtml: JSON.stringify([row]) }
    : { rawHtml: "<h1>Other property</h1>", markdown: "Not the expected detail", images: [], links: [] };
  try {
    const result = await srcTranswestern("sale", 1, false);
    assert.equal(result.listings.length, 1);
    assert.match(result.listings[0]!.detailError, /expected Transwestern property identity/);
    assert.equal(result.listings[0]!.transwesternExcludedPhotoEvidence, undefined);
    assert.equal(result.listings[0]!.transwesternPrimaryPhotoEvidence, undefined);
    assert.equal(result.listings[0]!.transwesternPhotoRoleVersion, undefined);
  } finally {
    (firecrawl as any).scrape = original;
  }
});

test("Transwestern real mapper records HTML-only template exclusion when doc images is empty", async () => {
  const original = firecrawl.scrape;
  const marker = "https://transwestern.com/assets/images/transwestern-mapmarker.png";
  const row = { PageUrl: "sample-property", BuildingName: "Sample Property" };
  (firecrawl as any).scrape = async (url: string) => url.includes("/properties?")
    ? { rawHtml: JSON.stringify([row]) }
    : { rawHtml: `<main class="property-dtl"><h1>Sample Property</h1>
        <section class="property-dscptn">Current detail</section><img src="${marker}"></main>`,
        markdown: "Current detail", images: [], links: [] };
  try {
    const result = await srcTranswestern("sale", 1, false);
    const listing = result.listings[0]!;
    assert.equal(listing.detailError, undefined);
    assert.deepEqual(listing.photos ?? [], []);
    assert.equal(listing.transwesternPhotoRoleVersion, "v1");
    assert.deepEqual(listing.transwesternExcludedPhotoEvidence, {
      schema: "transwestern-photo-role-v1",
      entries: [{ url: marker, role: "template_resource", basis: "existing_source_template_policy" }],
    });
    assert.equal(listing.transwesternPrimaryPhotoEvidence, undefined);
    assert.equal(listing.markdown, "Current detail");
  } finally {
    (firecrawl as any).scrape = original;
  }
});
