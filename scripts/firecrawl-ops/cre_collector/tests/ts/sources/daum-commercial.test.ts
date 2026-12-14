import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  DAUM_PAGE_SIZE,
  DAUM_MAX_RESPONSE_BYTES,
  DaumInventoryRow,
  DaumPoliteTransport,
  assembleDaumSnapshot,
  assertDaumSnapshot,
  assertDaumUniqueProviderIds,
  canonicalDaumPropertyUrl,
  daumPageUrl,
  daumRejectedPages,
  daumSnapshotIdentitySignature,
  daumTenure,
  daumBelongsToTx,
  fetchDaumSnapshot,
  mapDaumListing,
  parseDaumDetail,
  parseDaumSearchPage,
  resolveDaumTenure,
  srcDaumCommercial,
} from "../../../sources/daum-commercial.js";
import { resetBrokerStateForTests } from "../../../lib/broker.js";
import { providerOutcome, ProviderCleanupUnknown, ProviderDeferred } from "../../../lib/provider-outcome.js";
import { RetainedSourceError } from "../../../lib/source-observations.js";
import type { DaumInventoryPass } from "../../../types.js";

function searchHtml(options: {
  total?: number;
  tenure?: string;
  url?: string;
  malformedData?: boolean;
} = {}): string {
  const total = options.total ?? 1;
  const tenure = options.tenure ?? "Sale- Investment";
  const url = options.url ?? "https://daumcommercial.com/property/main-street/";
  const data = JSON.stringify([
    {
      title: "100 Main Street",
      address: "100 Main Street, Phoenix, AZ, 85001",
      single_post_link: url,
      lat: "33.4484",
      lng: "-112.0740",
      image: "https://daumcommercial.com/wp-content/uploads/main.jpg",
      totalsqft: "12,500",
      "property-type": "Industrial",
      "link-to": url,
    },
  ]);
  return `
    <html><body>
      <div class="results-list-controls"><div class="results">${total} Results Showing</div></div>
      <div class="results-list wrap-row"><div class="item">
        <a class="photo" href="${url}">
          <div data-bg-image="url('https://daumcommercial.com/wp-content/uploads/thumb.jpg')"></div>
        </a>
        <div class="content">
          <p class="listing-type">${tenure}</p>
          <a class="red-text" href="${url}">100 Main Street</a>
          <p class="info-location">Phoenix <span>|</span> AZ <span>|</span> 85001</p>
        </div>
        <div class="content">
          <p>12,500 SF</p>
          <div class="sale-price">$ 3,250,000</div>
          <p>2 Spaces</p>
          <p>Industrial</p>
        </div>
        <div class="wrap-links-prop">
          <a class="red-text" href="${url}">Jane Doe</a>
          <a class="red-text" href="${url}">John Doe</a>
        </div>
      </div></div>
      <script>${options.malformedData ? "var propertySearchData = [;" : `var propertySearchData = ${data};`}</script>
    </body></html>
  `;
}

const detailHtml = `
  <html>
    <head>
      <link rel="canonical" href="https://daumcommercial.com/property/main-street/">
      <link rel="shortlink" href="https://daumcommercial.com/?p=50388">
    </head>
    <body>
      <section id="agent-contact"><div class="item">
        <a class="photo-link" data-bg-image="url('https://daumcommercial.com/agent.jpg')"></a>
        <a class="name" href="https://daumcommercial.com/employee/jane-doe/">Jane Doe</a>
        <div class="content"><p>100 Office Way</p><p>Phoenix | AZ | 85001</p></div>
        <div class="content">
          <p>License: AZ 123456</p>
          <p><a class="email" href="mailto:jane@example.com">jane@example.com</a></p>
          <p><a class="phone" href="tel:(602) 555-0100">P (602) 555-0100</a></p>
        </div>
      </div></section>
      <div class="main-section">
        <div class="title-property">100 Main Street</div>
        <ul class="state-city"><li>Phoenix</li><li>AZ</li><li>85001</li></ul>
        <div class="title-about">Sale- Investment</div>
        <div class="info-wrap">
          <div class="info-units">$ 3,250,000</div>
          <div class="info-units">12,500 SF</div>
          <a href="https://daumcommercial.com/wp-content/uploads/brochure.pdf">property brochure</a>
        </div>
        <div class="property-summary"><ul>
          <li><span class="title">Property Type:</span><span class="info">Industrial</span></li>
          <li><span class="title">Total Space Available:</span><span class="info">12,500 SF</span></li>
          <li><span class="title">Smallest Space:</span><span class="info">2,500 SF</span></li>
          <li><span class="title">Largest Space:</span><span class="info">10,000 SF</span></li>
          <li><span class="title">Zoning:</span><span class="info">M-1</span></li>
        </ul></div>
        <div class="units-info"><div class="left-side"><div class="content"><ul>
          <li>Dock-high loading</li><li>Fenced yard</li>
        </ul></div></div></div>
        <div data-bg-image="url('https://daumcommercial.com/wp-content/uploads/detail.jpg')"></div>
      </div>
    </body>
  </html>
`;

function inventory(overrides: Partial<DaumInventoryRow> = {}): DaumInventoryRow {
  return {
    url: "https://daumcommercial.com/property/main-street/",
    title: "100 Main Street",
    tenure: "sale",
    tenureText: "Sale- Investment",
    city: "Phoenix",
    state: "AZ",
    postalCode: "85001",
    sizeText: "12,500 SF",
    spaceCount: 2,
    assetType: "Industrial",
    salePriceText: "$ 3,250,000",
    leaseRateText: null,
    brokerNames: ["Jane Doe", "John Doe"],
    imageUrl: "https://daumcommercial.com/wp-content/uploads/main.jpg",
    latitude: 33.4484,
    longitude: -112.074,
    ...overrides,
  };
}

test("DAUM page URLs are clean path pagination with no query strings", () => {
  assert.equal(daumPageUrl(1), "https://daumcommercial.com/property-search/");
  assert.equal(daumPageUrl(7), "https://daumcommercial.com/property-search/page/7/");
  assert.equal(new URL(daumPageUrl(7)).search, "");
});

test("DAUM canonical property URLs reject query, fragments, foreign hosts, and malformed paths", () => {
  assert.equal(
    canonicalDaumPropertyUrl("https://daumcommercial.com/property/main-street/"),
    "https://daumcommercial.com/property/main-street/"
  );
  assert.equal(canonicalDaumPropertyUrl("https://daumcommercial.com/property/main-street/?x=1"), null);
  assert.equal(canonicalDaumPropertyUrl("https://example.com/property/main-street/"), null);
  assert.equal(canonicalDaumPropertyUrl("https://daumcommercial.com/property-search/"), null);
  assert.equal(canonicalDaumPropertyUrl("http://daumcommercial.com/property/main-street/"), null);
  assert.equal(canonicalDaumPropertyUrl("https://user@daumcommercial.com/property/main-street/"), null);
  assert.equal(canonicalDaumPropertyUrl("https://daumcommercial.com:8443/property/main-street/"), null);
});

test("DAUM tenure parser retains blank values as unknown and rejects new provider labels", () => {
  assert.equal(daumTenure("Lease"), "lease");
  assert.equal(daumTenure("Sublease"), "lease");
  assert.equal(daumTenure("Lease or Sale"), "sale_or_lease");
  assert.equal(daumTenure("Sale- User"), "sale");
  assert.equal(daumTenure(""), "unknown");
  assert.throws(() => daumTenure("Auction"), /unknown transaction type/);
});

test("DAUM search parser deterministically extracts tenure, price, space, brokers, image, and coordinates", () => {
  const page = parseDaumSearchPage(searchHtml());
  assert.equal(page.reportedTotal, 1);
  assert.equal(page.reportedPages, 1);
  assert.equal(page.rows.length, 1);
  assert.equal(page.rows[0].tenure, "sale");
  assert.equal(page.rows[0].salePriceText, "$ 3,250,000");
  assert.equal(page.rows[0].sizeText, "12,500 SF");
  assert.equal(page.rows[0].spaceCount, 2);
  assert.deepEqual(page.rows[0].brokerNames, ["Jane Doe", "John Doe"]);
  assert.equal(page.rows[0].imageUrl, "https://daumcommercial.com/wp-content/uploads/main.jpg");
  assert.equal(page.rows[0].longitude, -112.074);
});

test("DAUM search parser retains a blank-tenure card as unknown", () => {
  const page = parseDaumSearchPage(searchHtml({ tenure: "" }));
  assert.equal(page.rows[0].tenure, "unknown");
  assert.equal(page.rows[0].tenureText, null);
});

test("DAUM search parser recovers a blank card title from matched embedded data", () => {
  const html = searchHtml().replace(">100 Main Street</a>", "></a>");
  const page = parseDaumSearchPage(html);
  assert.equal(page.rows[0].title, "100 Main Street");
});

test("DAUM search parser rejects malformed data, duplicate embedded URLs, and card/map mismatch", () => {
  assert.throws(() => parseDaumSearchPage(searchHtml({ malformedData: true })), /malformed/);
  const duplicateData = searchHtml().replace(
    /var propertySearchData = (\[[\s\S]*?\]);/,
    (_, json) => `var propertySearchData = ${JSON.stringify([...JSON.parse(json), ...JSON.parse(json)])};`
  );
  assert.throws(() => parseDaumSearchPage(duplicateData), /duplicate URL/);
  const mismatch = searchHtml().replace(
    /"single_post_link":"[^"]+"/,
    '"single_post_link":"https://daumcommercial.com/property/other/"'
  ).replace(
    /"link-to":"[^"]+"/,
    '"link-to":"https://daumcommercial.com/property/other/"'
  );
  assert.throws(() => parseDaumSearchPage(mismatch), /absent from propertySearchData/);
});

test("DAUM snapshot rejects partial pages and cross-page duplicate identities", () => {
  const base = inventory();
  assert.throws(
    () =>
      assertDaumSnapshot([
        { reportedTotal: DAUM_PAGE_SIZE + 1, reportedPages: 2, rows: [base] },
      ]),
    /pages/
  );
  const fullFirst = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) =>
    inventory({
      url: `https://daumcommercial.com/property/item-${index}/`,
      title: `Item ${index}`,
    })
  );
  assert.throws(
    () =>
      assertDaumSnapshot([
        { reportedTotal: DAUM_PAGE_SIZE + 1, reportedPages: 2, rows: fullFirst },
        {
          reportedTotal: DAUM_PAGE_SIZE + 1,
          reportedPages: 2,
          rows: [fullFirst[0]],
        },
      ]),
    /duplicate URL/
  );
});

test("DAUM cache-skewed totals retain a complete union but block lifecycle authority", () => {
  const first = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) =>
    inventory({
      url: `https://daumcommercial.com/property/item-${index}/`,
      title: `Item ${index}`,
    })
  );
  const final = [
    inventory({
      url: "https://daumcommercial.com/property/final-item/",
      title: "Final Item",
    }),
  ];
  const snapshot = assembleDaumSnapshot([
    { reportedTotal: DAUM_PAGE_SIZE, reportedPages: 2, rows: first },
    {
      reportedTotal: DAUM_PAGE_SIZE + 1,
      reportedPages: 2,
      rows: final,
    },
  ]);
  assert.equal(snapshot.total, DAUM_PAGE_SIZE + 1);
  assert.equal(snapshot.rows.length, DAUM_PAGE_SIZE + 1);
  assert.equal(snapshot.lifecycleExact, false);
  assert.deepEqual(snapshot.reportedTotals, [DAUM_PAGE_SIZE, DAUM_PAGE_SIZE + 1]);
});

test("DAUM detail parser extracts stable shortlink ID and deterministic detail fields", () => {
  const detail = parseDaumDetail(
    detailHtml,
    "https://daumcommercial.com/property/main-street/"
  );
  assert.equal(detail.postId, 50388);
  assert.equal(detail.tenure, "sale");
  assert.equal(detail.salePriceText, "$ 3,250,000");
  assert.equal(detail.sizeText, "12,500 SF");
  assert.equal(detail.facts.Zoning, "M-1");
  assert.deepEqual(detail.highlights, ["Dock-high loading", "Fenced yard"]);
  assert.equal(detail.contacts[0].name, "Jane Doe");
  assert.equal(detail.contacts[0].license, "AZ 123456");
  assert.equal(detail.brochures[0].url, "https://daumcommercial.com/wp-content/uploads/brochure.pdf");
});

test("DAUM empty visible title resolves only from agreeing card and owned document title", () => {
  const empty = detailHtml.replace('<div class="title-property">100 Main Street</div>', '<div class="title-property"></div>')
    .replace('<head>', '<head><title>100 Main Street – Daum Commercial</title>');
  const url = "https://daumcommercial.com/property/main-street/";
  const detail = parseDaumDetail(empty, url, true, "100 Main Street");
  assert.ok(!("emptyRequiredTitle" in detail));
  assert.equal(detail.title, "100 Main Street");
  assert.deepEqual(detail.titleFallback, {cardTitle: "100 Main Street", documentTitle: "100 Main Street – Daum Commercial"});
  assert.equal(detail.facts.Zoning, "M-1");
  assert.ok("emptyRequiredTitle" in parseDaumDetail(empty, url, true, "Different address"));
  assert.ok("emptyRequiredTitle" in parseDaumDetail(empty.replace("100 Main Street – Daum Commercial", "Other – Daum Commercial"), url, true, "100 Main Street"));
  assert.ok("emptyRequiredTitle" in parseDaumDetail(empty.replace("<title>", "<title>first</title><title>"), url, true, "100 Main Street"));
});

test("DAUM retains each available-space observation and conflicting source rents", () => {
  const spaces = `<div class="units-info"><div class="right-side">
    <div class="unit-item"><ul><li>Unit #: 7101-B</li><li>Mo. Rent PSF: $0.00</li>
      <li>Unit/Suite Comments: <p>$6,600.00 Per Month</p></li></ul></div>
    <div class="unit-item"><ul><li>Unit #: 7105</li><li>Space Available: 2 SF</li>
      <li>Unit/Suite Comments: <p>$5,645.25 per month</p></li></ul></div>
  </div></div>`;
  const html = detailHtml.replace('<div data-bg-image="url(', `${spaces}<div data-bg-image="url(`);
  const detail = parseDaumDetail(html, "https://daumcommercial.com/property/main-street/");
  const observations = detail.availableSpaceObservations;
  assert.ok(observations);
  assert.equal(observations.length, 2);
  assert.match(observations[0].html, /\$0\.00/);
  assert.match(observations[0].html, /\$6,600\.00 Per Month/);
  assert.match(observations[1].text, /2 SF/);
  assert.match(observations[1].text, /\$5,645\.25 per month/);
  const listing = mapDaumListing(inventory(), detail, "sale", "2026-07-30T18:00:00.000Z", "2026-07-30T18:01:00.000Z");
  assert.deepEqual(listing.daumAvailableSpaceObservations, observations);

  const emptyTitle = parseDaumDetail(
    html.replace('<div class="title-property">100 Main Street</div>', '<div class="title-property"></div>'),
    "https://daumcommercial.com/property/main-street/", true
  );
  assert.deepEqual(emptyTitle.availableSpaceObservations, observations);
});

test("DAUM detail parser rejects missing shells, missing IDs, and canonical mismatches", () => {
  assert.throws(() => parseDaumDetail("<html>Page not found</html>"), /shell/);
  assert.throws(
    () => parseDaumDetail(detailHtml.replace(/<link rel="shortlink"[^>]+>/, "")),
    /shortlink ID/
  );
  for (const shortlink of [
    "https://example.com/?p=50388",
    "http://daumcommercial.com/?p=50388",
    "https://user@daumcommercial.com/?p=50388",
    "https://daumcommercial.com:8443/?p=50388",
    "https://daumcommercial.com/property/?p=50388",
    "https://daumcommercial.com/?p=50388&p=50388",
    "https://daumcommercial.com/?p=50388&preview=true",
    "https://daumcommercial.com/?p=0",
  ]) {
    assert.throws(
      () =>
        parseDaumDetail(
          detailHtml.replace(
            "https://daumcommercial.com/?p=50388",
            shortlink
          )
        ),
      /shortlink ID/
    );
  }
  assert.throws(
    () => parseDaumDetail(detailHtml, "https://daumcommercial.com/property/other/"),
    /identity mismatch/
  );
});

test("DAUM mapper rejects unresolved tenure so ingest cannot fall back to sale", () => {
  resetBrokerStateForTests();
  const detail = parseDaumDetail(
    detailHtml.replace("Sale- Investment", ""),
    "https://daumcommercial.com/property/main-street/"
  );
  for (const tx of ["sale", "lease"] as const) {
    assert.throws(
      () =>
        mapDaumListing(
          inventory({ tenure: "unknown", tenureText: null }),
          detail,
          tx,
          "2026-07-30T18:00:00.000Z",
          "2026-07-30T18:01:00.000Z"
        ),
      /unresolved transaction tenure/
    );
  }
  assert.equal(daumBelongsToTx("unknown", "sale"), false);
  assert.equal(daumBelongsToTx("unknown", "lease"), false);
});

test("DAUM mapper emits a recognized detail-resolved tenure with live freshness", () => {
  resetBrokerStateForTests();
  const detail = parseDaumDetail(
    detailHtml,
    "https://daumcommercial.com/property/main-street/"
  );
  const mapped = mapDaumListing(
    inventory({ tenure: "unknown", tenureText: null }),
    detail,
    "sale",
    "2026-07-30T18:00:00.000Z",
    "2026-07-30T18:01:00.000Z"
  );
  assert.equal(mapped.id, "property/main-street");
  assert.equal(mapped.daumPostId, "50388");
  assert.equal(mapped.transactionType, "Sale");
  assert.equal(mapped.salePriceUsd, 3_250_000);
  assert.equal(mapped.freshnessProvenance.detailScope, "detail_page");
  assert.equal(mapped.freshnessProvenance.cacheDisposition, "live");
});

test("DAUM tenure resolution holds unknown and rejects inventory/detail disagreement", () => {
  assert.equal(resolveDaumTenure("unknown", "unknown"), "unknown");
  assert.equal(resolveDaumTenure("unknown", "lease"), "lease");
  assert.equal(resolveDaumTenure("sale", "unknown"), "sale");
  assert.throws(() => resolveDaumTenure("sale", "lease"), /disagrees/);
});

test("DAUM polite transport refuses query URLs before network access", async () => {
  let called = false;
  const transport = new DaumPoliteTransport(async () => {
    called = true;
    return new Response("<html></html>");
  }, 0);
  await assert.rejects(
    transport.get("https://daumcommercial.com/property-search/?page=2"),
    /forbids query URL/
  );
  assert.equal(called, false);
  await assert.rejects(
    transport.get("http://daumcommercial.com/property/main-street/"),
    /unsafe URL/
  );
  await assert.rejects(
    transport.get("https://user@daumcommercial.com/property/main-street/"),
    /unsafe URL/
  );
  await assert.rejects(
    transport.get("https://daumcommercial.com:8443/property/main-street/"),
    /unsafe URL/
  );
  assert.equal(called, false);
});

test("DAUM polite transport uses an empty POST to bypass path-page caches", async () => {
  const calls: Array<{ input: string; init?: RequestInit }> = [];
  const transport = new DaumPoliteTransport(async (input, init) => {
    calls.push({ input: String(input), init });
    return new Response("<html></html>");
  }, 0);
  await transport.post("https://daumcommercial.com/property-search/page/2/");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].init?.method, "POST");
  assert.equal(calls[0].init?.redirect, "manual");
  assert.equal(calls[0].init?.body, "");
  assert.equal(
    new Headers(calls[0].init?.headers).get("Content-Type"),
    "application/x-www-form-urlencoded"
  );
});

test("DAUM polite transport rejects redirects and oversized bodies", async () => {
  const redirected = new DaumPoliteTransport(
    async () =>
      new Response("", {
        status: 302,
        headers: { Location: "https://example.com/" },
      }),
    0
  );
  await assert.rejects(
    redirected.get("https://daumcommercial.com/property/main-street/"),
    /HTTP 302/
  );

  const oversized = new DaumPoliteTransport(
    async () => new Response("x".repeat(32)),
    0,
    30_000,
    16
  );
  await assert.rejects(
    oversized.get("https://daumcommercial.com/property/main-street/"),
    /exceeds 16 bytes/
  );
  assert.ok(DAUM_MAX_RESPONSE_BYTES > 283_608);
});

test("DAUM identity convergence signature compares literal URL and tenure membership", () => {
  const one = inventory();
  const two = inventory({
    url: "https://daumcommercial.com/property/second/",
    title: "Second",
  });
  assert.equal(
    daumSnapshotIdentitySignature([one, two]),
    `${one.url}\t${one.tenure}\n${two.url}\t${two.tenure}`
  );
  assert.equal(
    daumSnapshotIdentitySignature([one, two]),
    daumSnapshotIdentitySignature([two, one])
  );
  assert.notEqual(daumSnapshotIdentitySignature([one]), daumSnapshotIdentitySignature([one, two]));
  assert.notEqual(daumSnapshotIdentitySignature([one]), daumSnapshotIdentitySignature([two]));
  assert.notEqual(
    daumSnapshotIdentitySignature([one]),
    daumSnapshotIdentitySignature([{ ...one, url: "https://daumcommercial.com/property/Main-street/" }])
  );
  assert.equal(
    daumSnapshotIdentitySignature([one]),
    daumSnapshotIdentitySignature([{ ...one, salePriceText: "$ 4,000,000" }])
  );
  assert.notEqual(
    daumSnapshotIdentitySignature([one]),
    daumSnapshotIdentitySignature([{ ...one, tenure: "lease" }])
  );
});

test("DAUM emitted provider IDs must be unique", () => {
  assert.doesNotThrow(() => assertDaumUniqueProviderIds([{ id: "property/first", daumPostId: "1" }, { id: "property/second", daumPostId: "2" }]));
  assert.throws(
    () => assertDaumUniqueProviderIds([{ id: "property/first", daumPostId: "1" }, { id: "property/second", daumPostId: "1" }]),
    /duplicate provider ID 1/
  );
});

test("DAUM full-pass convergence requires two identical consecutive identity snapshots", async () => {
  const firstUrl = "https://daumcommercial.com/property/first/";
  const finalUrl = "https://daumcommercial.com/property/final/";
  const pages = [
    searchHtml({ url: firstUrl }),
    searchHtml({ url: finalUrl }),
    searchHtml({ url: finalUrl }),
  ];
  let calls = 0;
  const snapshot = await fetchDaumSnapshot(
    {
      post: async () => pages[calls++],
    } as any,
    3
  );
  assert.equal(calls, 3);
  assert.equal(snapshot.total, 1);
  assert.equal(snapshot.lifecycleExact, true);
  assert.equal(snapshot.rows[0].url, finalUrl);
});

test("DAUM convergence requires stable normalized tenure for each identity", async () => {
  const pages = [
    searchHtml({ tenure: "Sale- Investment" }),
    searchHtml({ tenure: "Lease" }),
    searchHtml({ tenure: "Lease" }),
  ];
  let calls = 0;
  const snapshot = await fetchDaumSnapshot(
    { post: async () => pages[calls++] } as any,
    3
  );
  assert.equal(calls, 3);
  assert.equal(snapshot.rows[0].tenure, "lease");

  let divergentCalls = 0;
  await assert.rejects(
    () =>
      fetchDaumSnapshot(
        {
          post: async () =>
            [
              searchHtml({ tenure: "Sale- Investment" }),
              searchHtml({ tenure: "Lease" }),
            ][divergentCalls++],
        } as any,
        2
      ),
    /did not converge/
  );
});

test("DAUM full-pass convergence fails closed after its bounded pass budget", async (t) => {
  const progress: string[] = [];
  t.mock.method(console, "error", (...args: unknown[]) => { progress.push(args.join(" ")); });
  const urls = [
    "https://daumcommercial.com/property/first/",
    "https://daumcommercial.com/property/second/",
    "https://daumcommercial.com/property/third/",
  ];
  let calls = 0;
  await assert.rejects(
    fetchDaumSnapshot(
      {
        post: async () => searchHtml({ url: urls[calls++] }),
      } as any,
      3
    ),
    /did not converge/
  );
  assert.equal(calls, 3);
  assert.deepEqual(progress, [1, 2, 3].map(pass =>
    `  daum-commercial: inventory pass ${pass} completed; pages=1; members=1`));
  assert.doesNotMatch(progress.join("\n"), /matched|detail|verified|https?:|first|second|third/);
  await assert.rejects(
    fetchDaumSnapshot({ post: async () => searchHtml() } as any, 1),
    /integer from 2 to 5/
  );
});

test("DAUM failed inventory pages emit no completed or detail progress", async (t) => {
  const progress: string[] = [];
  t.mock.method(console, "error", (...args: unknown[]) => { progress.push(args.join(" ")); });
  await assert.rejects(fetchDaumSnapshot({ post: async () => { throw Error("PRIVATE_TRANSPORT_FAILURE"); } }), /did not converge/);
  assert.deepEqual(progress, []);
});

test("DAUM keeps only the response hash for a first page that cannot be parsed", async () => {
  const html = "<title>Invalid private fixture</title>";
  const rejected = { generationId: "first-page-failure", generationStartedAt: "2026-12-14T00:00:00Z" };
  await assert.rejects(fetchDaumSnapshot({ post: async () => html }, 2, rejected), error => {
    assert.ok(error instanceof RetainedSourceError);
    assert.deepEqual(error.retainedObservations, [1, 2].map(pass => ({
      schema: "daum-unreconciled-inventory-pass-v1", sourceKey: "daum-commercial",
      ...rejected, pass, wholeSourceCoverage: false, reason: "page_failed", failedPage: 1,
      failedResponseTextSha256: createHash("sha256").update(html).digest("hex"), pages: [],
    })));
    return true;
  });
});

test("DAUM stops the initial convergence sequence on provider refusals and retains any parsed prefix", async (t) => {
  const rows = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) => ({
    url: `https://daumcommercial.com/property/provider-stop-${index + 1}/`, tenure: "Lease",
  }));
  const pageOne = searchPageHtml(rows, rows.length + 1);
  for (const [status, retryAfter] of [[403, false], [429, false], [503, true], [200, true]] as const) {
    for (const laterPage of [false, true]) {
      await t.test(`HTTP ${status} ${laterPage ? "on page 2" : "on page 1"}`, async () => {
        const requests: string[] = [];
        const transport = new DaumPoliteTransport(async (url) => {
          requests.push(String(url));
          if (laterPage && requests.length === 1) return new Response(pageOne);
          const headers = retryAfter ? { "Retry-After": "60" } : undefined;
          return new Response("Provider stop", { status, headers });
        }, 0);
        await assert.rejects(fetchDaumSnapshot(transport, undefined, {
          generationId: "daum-provider-stop", generationStartedAt: "2026-12-14T00:00:00.000Z",
        }), (error: Error) => {
          assert.ok(providerOutcome(error) instanceof ProviderDeferred);
          assert.match(error.message, new RegExp(`HTTP ${status}${retryAfter ? " with Retry-After" : ""}`));
          assert.match(error.message, /across 1 cache-bypassed/);
          if (laterPage) {
            assert.ok(error instanceof RetainedSourceError);
            const [receipt] = error.retainedObservations as Array<{
              failedPage: number; wholeSourceCoverage: boolean; pages: Array<{ inventory: DaumInventoryRow[] }>;
            }>;
            assert.equal(receipt.failedPage, 2);
            assert.equal(receipt.wholeSourceCoverage, false);
            assert.deepEqual(receipt.pages[0].inventory, parseDaumSearchPage(pageOne).rows);
          } else {
            assert.ok(!(error instanceof RetainedSourceError));
          }
          return true;
        });
        assert.deepEqual(requests, laterPage ? [daumPageUrl(1), daumPageUrl(2)] : [daumPageUrl(1)]);
      });
    }
  }
});

test("DAUM refuses further convergence when a provider response cannot be settled", async () => {
  let calls = 0;
  const transport = new DaumPoliteTransport(async () => {
    calls++;
    return new Response(new ReadableStream({ cancel() { throw new Error("Unsettled fixture"); } }), {
      status: 429, headers: { "Retry-After": "60" },
    });
  }, 0);
  await assert.rejects(fetchDaumSnapshot(transport), error => {
    assert.ok(providerOutcome(error) instanceof ProviderCleanupUnknown);
    return true;
  });
  assert.equal(calls, 1);
});

function searchPageHtml(items: Array<{ url: string; tenure: string }>, total = items.length): string {
  const data = items.map(({ url }) => ({
    title: "100 Main Street", address: "100 Main Street, Phoenix, AZ, 85001",
    single_post_link: url, "link-to": url, lat: "33.4484", lng: "-112.0740",
    image: "https://daumcommercial.com/wp-content/uploads/main.jpg",
    totalsqft: "12,500", "property-type": "Industrial",
  }));
  return `<html><body><div class="results-list-controls"><div class="results">${total} Results Showing</div></div>`
    + '<div class="results-list wrap-row">'
    + items.map(({ url, tenure }) =>
      '<div class="item"><a class="photo" href="' + url + '"></a>'
      + '<div class="content"><p class="listing-type">' + tenure + '</p>'
      + '<a class="red-text" href="' + url + '">100 Main Street</a>'
      + '<p class="info-location">Phoenix | AZ | 85001</p></div></div>').join("")
    + '</div><script>var propertySearchData = ' + JSON.stringify(data) + ';</script></body></html>';
}

for (const scenario of [
  { name: "requires two fresh clean passes after the final duplicate", tail: "matching", calls: 10 },
  { name: "holds a disagreement during recovery", tail: "changed", calls: 10 },
  { name: "stops after a recovery request is rate-limited", tail: "limited", calls: 7 },
  { name: "honors an explicit three-pass limit", tail: "matching", limit: 3, calls: 6 },
  { name: "does not extend after another failure class", tail: "matching", malformedFirst: true, calls: 6 },
] as const) {
  test(`DAUM convergence recovery ${scenario.name}`, async () => {
    const rows = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) => ({
      url: `https://daumcommercial.com/property/recovery-${index + 1}/`, tenure: "Lease",
    }));
    const cleanTail = { url: "https://daumcommercial.com/property/recovery-tail/", tenure: "Lease" };
    const changedTail = { ...cleanTail, tenure: "Sale- Investment" };
    const total = rows.length + 1;
    const pageOne = searchPageHtml(rows, total);
    const duplicate = searchPageHtml([rows[0]], total);
    const cleanPage = searchPageHtml([cleanTail], total);
    const finalPage = scenario.tail === "changed" ? searchPageHtml([changedTail], total) : cleanPage;
    const firstTail = "malformedFirst" in scenario ? "Invalid inventory page" : duplicate;
    const responses = [pageOne, firstTail, pageOne, cleanPage, pageOne, duplicate, pageOne, cleanPage, pageOne, finalPage];
    let calls = 0;
    const transport = new DaumPoliteTransport(async (url) => {
      assert.equal(url, daumPageUrl(calls % 2 + 1));
      const body = responses[calls++];
      if (scenario.tail === "limited" && calls === 7) {
        return new Response("Rate limited", { status: 429, headers: { "Retry-After": "60" } });
      }
      assert.ok(body, "should not fetch beyond the bounded recovery budget");
      return new Response(body);
    }, 0);
    const result = fetchDaumSnapshot(transport, "limit" in scenario ? scenario.limit : undefined, {
      generationId: "daum-duplicate-recovery", generationStartedAt: "2000-01-01T00:00:00.000Z",
    });
    if (scenario.calls === 10 && scenario.tail === "matching") {
      const recovered = await result;
      assert.equal(recovered.total, total);
      assert.equal(recovered.lifecycleExact, true);
      assert.deepEqual(recovered.passes.map(pass => pass.index), [4, 5]);
      assert.deepEqual(recovered.rows.at(-1), parseDaumSearchPage(cleanPage).rows[0]);
    } else {
      await assert.rejects(result, (error: unknown) => {
        assert.ok(error instanceof RetainedSourceError);
        assert.match(error.message, /did not converge/);
        if (scenario.tail === "limited") assert.match(error.message, /HTTP 429/);
        const receipts = error.retainedObservations as Array<{
          pass: number; reason?: string; wholeSourceCoverage: boolean; failedPage?: number;
          failedResponseTextSha256?: string; pages: Array<{ inventory: DaumInventoryRow[] }>;
        }>;
        assert.deepEqual(receipts.map(receipt => receipt.pass), scenario.tail === "changed" ? [1, 2, 3, 4, 5] : [1, 2, 3]);
        assert.ok(receipts.every(receipt => receipt.wholeSourceCoverage === false));
        assert.deepEqual(receipts[1].pages[1].inventory, parseDaumSearchPage(cleanPage).rows);
        assert.equal(receipts[1].reason, "no_matching_pass");
        if ("malformedFirst" in scenario) {
          assert.equal(receipts[0].reason, "page_failed");
          assert.equal(receipts[0].failedPage, 2);
          assert.deepEqual(receipts[0].pages[0].inventory, parseDaumSearchPage(pageOne).rows);
          assert.equal(receipts[0].failedResponseTextSha256, createHash("sha256").update(firstTail).digest("hex"));
        }
        return true;
      });
    }
    assert.equal(calls, scenario.calls);
  });
}

test("DAUM rejected pages share one budget and keep compact evidence on overflow", () => {
  const page = parseDaumSearchPage(searchHtml());
  const members: DaumInventoryPass["pages"][number]["members"] =
    page.rows.map(row => [row.url, row.tenure, row.tenureText]);
  const receipt = {
    endpoint: daumPageUrl(1), method: "POST" as const, observedAt: new Date().toISOString(),
    responseTextSha256: "a".repeat(64), reportedTotal: 1, reportedPages: 1, members,
  };
  const budget = 2 * Buffer.byteLength(JSON.stringify(members)) + Buffer.byteLength(JSON.stringify(page.rows));
  const result = daumRejectedPages([receipt, receipt, receipt], [page, page, page], budget);
  const { members: _members, ...metadata } = receipt;
  assert.deepEqual(result, [
    { ...receipt, page: 1, inventory: page.rows },
    { ...receipt, page: 2, omittedInventory: 1 },
    { ...metadata, page: 3, omittedMembers: 1, omittedInventory: 1 },
  ]);
});

test("DAUM strict failure retains every parsed page and card after exhausting convergence", async (t) => {
  const generationId = "daum-cross-page-duplicate";
  const generationStartedAt = "2000-01-01T00:00:00.000Z";
  for (const [key, value] of Object.entries({
    CRE_REQUIRE_FRESH_DETAILS: "1",
    CRE_REFRESH_GENERATION: generationId,
    CRE_REFRESH_STARTED_AT: generationStartedAt,
  })) {
    const original = process.env[key];
    t.after(() => {
      if (original === undefined) delete process.env[key];
      else process.env[key] = original;
    });
    process.env[key] = value;
  }
  const rows = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) => ({
    url: `https://daumcommercial.com/property/fixture-${index + 1}/`, tenure: "Sale- Investment",
  }));
  const repeated = rows[rows.length - 1];
  const unrelatedPage = Array.from({ length: DAUM_PAGE_SIZE }, (_, index) => ({
    url: `https://daumcommercial.com/property/unrelated-${index + 1}/`, tenure: "Lease",
  }));
  const total = rows.length + unrelatedPage.length + 1;
  const witnessRows = [rows, unrelatedPage, [repeated]];
  const pages = witnessRows.map(items => searchPageHtml(items, total));
  const posts: string[] = [];
  t.mock.method(DaumPoliteTransport.prototype, "post", async (url: string) => {
    posts.push(url);
    const pageIndex = (posts.length - 1) % pages.length;
    assert.equal(url, daumPageUrl(pageIndex + 1));
    return pages[pageIndex];
  });
  t.mock.method(DaumPoliteTransport.prototype, "get", async () => {
    assert.fail("an inconsistent inventory must stop before detail acquisition");
  });

  const [sale, lease] = await Promise.allSettled(
    [srcDaumCommercial("sale", Infinity, false, true), srcDaumCommercial("lease", Infinity, false, true)]
  );
  assert.ok(sale.status === "rejected" && lease.status === "rejected");
  const failure: unknown = sale.reason;
  assert.ok(failure instanceof RetainedSourceError);
  assert.equal(lease.reason, failure);
  assert.equal(posts.length, 9);
  assert.match(failure.message, /did not converge across 3/);
  assert.match(failure.message, /snapshot contains duplicate URL/);
  assert.equal(Object.keys(failure).includes("retainedObservations"), false);

  type WitnessPage = DaumInventoryPass["pages"][number] & { page: number; inventory: DaumInventoryRow[] };
  const withoutClock = failure.retainedObservations.map((item) => {
    const observation = item as { pages: WitnessPage[] };
    return { ...observation, pages: observation.pages.map(({ observedAt, ...receipt }) => {
      assert.ok(Date.parse(observedAt) >= Date.parse(generationStartedAt));
      return receipt;
    }) };
  });
  assert.deepEqual(withoutClock, [1, 2, 3].map(pass => ({
    schema: "daum-rejected-duplicate-inventory-pass-v2", sourceKey: "daum-commercial",
    generationId, generationStartedAt, pass, wholeSourceCoverage: false,
    duplicate: { url: repeated.url, first: { page: 1, row: DAUM_PAGE_SIZE }, repeat: { page: 3, row: 1 } },
    pages: pages.map((html, index) => ({
      page: index + 1, endpoint: daumPageUrl(index + 1), method: "POST",
      responseTextSha256: createHash("sha256").update(html).digest("hex"),
      reportedTotal: total, reportedPages: 3,
      members: witnessRows[index].map(({ url, tenure }) => [url, tenure === "Lease" ? "lease" : "sale", tenure]),
      inventory: parseDaumSearchPage(html).rows,
    })),
  })));
  await assert.rejects(srcDaumCommercial("sale", Infinity, false), (error: unknown) =>
    error instanceof Error && !(error instanceof RetainedSourceError) && error.message === failure.message
  );
  assert.equal(posts.length, 18);
});

test("DAUM full sale and lease collection converges when complete members reorder", async (t) => {
  resetBrokerStateForTests();
  t.after(resetBrokerStateForTests);
  const rows = [
    { url: "https://daumcommercial.com/property/main-street/", tenure: "Sale- Investment" },
    { url: "https://daumcommercial.com/property/second/", tenure: "Lease" },
  ];
  let posts = 0;
  const details: string[] = [];
  t.mock.method(DaumPoliteTransport.prototype, "post", async (url: string) => {
    assert.equal(url, daumPageUrl(1));
    return searchPageHtml(posts++ % 2 === 0 ? rows : [...rows].reverse());
  });
  t.mock.method(DaumPoliteTransport.prototype, "get", async (url: string) => {
    details.push(url);
    if (url === rows[0].url) return detailHtml;
    assert.equal(url, rows[1].url);
    return detailHtml.replaceAll("main-street", "second").replace("50388", "50389")
      .replace("Sale- Investment", "Lease");
  });
  const sale = await srcDaumCommercial("sale", Infinity, false);
  const lease = await srcDaumCommercial("lease", Infinity, false);
  assert.equal(posts, 4);
  assert.deepEqual(details, [rows[0].url, rows[1].url]);
  assert.deepEqual([sale.totalAvailable, lease.totalAvailable], [1, 1]);
  assert.deepEqual([sale.truncated, lease.truncated], [false, false]);
  assert.deepEqual(sale.listings.map(row => [row.id, row.daumPostId, row.transactionType]),
    [["property/main-street", "50388", "Sale"]]);
  assert.deepEqual(lease.listings.map(row => [row.id, row.daumPostId, row.transactionType]),
    [["property/second", "50389", "Lease"]]);
  for (const row of [...sale.listings, ...lease.listings]) {
    assert.ok(Number.isFinite(Date.parse(row.inventoryObservedAt)));
    assert.ok(Number.isFinite(Date.parse(row.detailObservedAt)));
  }
});
