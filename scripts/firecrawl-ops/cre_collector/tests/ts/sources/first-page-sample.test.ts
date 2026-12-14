import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { daumProofDetail, daumProofPage } from "../../fixtures/daum-proof-pages.js";
import { DAUM_SEARCH_URL } from "../../../sources/daum-commercial.js";
import { sampleFirstPage } from "../../../sources/first-page-sample.js";
import { pyramidInventoryUrl } from "../../../sources/pyramid-brokerage.js";

function evidenceFor(artifact: Awaited<ReturnType<typeof sampleFirstPage>>) {
  assert.equal(artifact.runMeta.mode, "observe");
  assert.equal(artifact.runMeta.evidenceOnly, true);
  assert.deepEqual(artifact.listings, []);
  assert.equal(artifact.sources[0].listingsCollected, 0);
  assert.equal(artifact.sources[0].truncated, true);
  return artifact.sources[0].retainedObservations[0];
}

test("Buildout diagnostic retains separate sale and lease observations with the shared advertised total", async (t) => {
  const inventory = [
    { id: 1, sale: true, also_for_sale_or_lease: true, show_link: "https://svn.com/properties/?propertyId=1" },
    { id: 2, sale: false, show_link: "https://svn.com/properties/?propertyId=2" },
  ];
  const request = t.mock.method(globalThis, "fetch", async () => Response.json({
    inventory, meta: { total: 31, limit: 2 },
  }));

  const evidence = evidenceFor(await sampleFirstPage("svn", 1));
  assert.equal(request.mock.callCount(), 1);
  assert.deepEqual(evidence.passes.map(({ method: _method, ...pass }) => pass), [
    { transaction: "sale", combinedProviderTotal: 31, pageRowCount: 2, sampleOffset: 0, sampleCount: 1 },
    { transaction: "lease", combinedProviderTotal: 31, pageRowCount: 2, sampleOffset: 1, sampleCount: 1 },
  ]);
  assert.deepEqual(evidence.samples.map((sample) => (sample as { transactionType: string }).transactionType), ["Sale/Lease", "Lease"]);
});

test("DAUM diagnostic retains the mixed provider total and reads only the requested detail count", async (t) => {
  const detailUrl = "https://daumcommercial.com/property/Synthetic-0/";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string | URL | Request, options?: RequestInit) => {
    const url = String(input);
    calls.push(`${options?.method} ${url}`);
    if (url === DAUM_SEARCH_URL) return new Response(daumProofPage(100));
    if (url === detailUrl) return new Response(daumProofDetail(0));
    throw new Error("Unexpected DAUM diagnostic request");
  });

  const evidence = evidenceFor(await sampleFirstPage("daum-commercial", 1));
  assert.deepEqual(calls, [`POST ${DAUM_SEARCH_URL}`, `GET ${detailUrl}`]);
  assert.deepEqual(evidence.passes, [{
    transaction: "both", method: "DAUM public property search and selected details",
    combinedProviderTotal: 100, pageRowCount: 90, sampleOffset: 0, sampleCount: 1,
  }]);
  assert.deepEqual(evidence.heldOccurrences, []);
  assert.deepEqual(evidence.samples.map((sample) => (sample as { id: string }).id), ["property/Synthetic-0"]);
});

test("Pyramid diagnostic retains the WordPress total and holds a mismatched detail identity", async (t) => {
  const row = JSON.parse(readFileSync(new URL("../../fixtures/pyramid-354272-record.json", import.meta.url), "utf8"));
  const detail = readFileSync(new URL("../../fixtures/pyramid-354272-detail.html", import.meta.url), "utf8");
  const otherUrl = "https://www.pyramidbrokerage.com/listings/other/";
  const inventory = [row, { ...row, id: row.id + 1, link: otherUrl }];
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string | URL | Request) => {
    const url = String(input);
    calls.push(url);
    if (url === pyramidInventoryUrl(1)) return Response.json(inventory, { headers: { "x-wp-total": "123" } });
    if (url === row.link || url === otherUrl) return new Response(detail);
    throw new Error("Unexpected Pyramid diagnostic request");
  });

  const evidence = evidenceFor(await sampleFirstPage("pyramid-brokerage", 2));
  assert.deepEqual(calls, [pyramidInventoryUrl(1), row.link, otherUrl]);
  assert.deepEqual(evidence.passes, [{
    transaction: "both", method: "Pyramid WordPress inventory and selected details",
    combinedProviderTotal: 123, pageRowCount: 2, sampleOffset: 0, sampleCount: 1,
  }]);
  assert.deepEqual(evidence.samples.map((sample) => (sample as { url: string }).url), [row.link]);
  assert.deepEqual(evidence.heldOccurrences, [{ row: inventory[1], reason: "detail_not_qualified" }]);
});

for (const status of [404, 403]) {
  test(`Pyramid diagnostic handles HTTP ${status} without losing peer evidence`, async (t) => {
    const row = JSON.parse(readFileSync(new URL("../../fixtures/pyramid-354272-record.json", import.meta.url), "utf8"));
    const detail = readFileSync(new URL("../../fixtures/pyramid-354272-detail.html", import.meta.url), "utf8");
    const missing = { ...row, id: row.id + 1, link: "https://www.pyramidbrokerage.com/listings/other/" };
    const get = t.mock.method(globalThis, "fetch", async (input: string | URL | Request) => {
      if (String(input) === pyramidInventoryUrl(1)) return Response.json([missing, row]);
      if (String(input) === missing.link) return new Response(null, { status });
      return new Response(detail);
    });
    const page = evidenceFor(await sampleFirstPage("pyramid-brokerage", 2));
    assert.equal(get.mock.callCount(), status === 404 ? 3 : 2);
    assert.equal(page.samples.length, status === 404 ? 1 : 0);
    assert.deepEqual(page.heldOccurrences, [
      { row: missing, reason: "detail_request_failed" },
      ...(status === 403 ? [{ row, reason: "not_attempted" }] : []),
    ]);
  });
}

test("Pyramid diagnostic binds the first-page response and does not recount duplicate posts", async t => {
  const row = JSON.parse(readFileSync(new URL("../../fixtures/pyramid-354272-record.json", import.meta.url), "utf8"));
  const detail = readFileSync(new URL("../../fixtures/pyramid-354272-detail.html", import.meta.url), "utf8");
  const get = t.mock.method(globalThis, "fetch", async (input: string | URL | Request) =>
    String(input) === pyramidInventoryUrl(1) ? Response.json([row, row]) : new Response(detail));
  const page = evidenceFor(await sampleFirstPage("pyramid-brokerage", 2));
  assert.equal(get.mock.callCount(), 2);
  assert.equal(page.samples.length, 1);
  assert.deepEqual(page.heldOccurrences, [{ row, reason: "duplicate_identity" }]);
});

test("JLL Investor sample reads one US search page and keeps a detail peer beside a mismatched ID", async t => {
  const { firecrawl } = await import("../../../lib/scrape.js");
  const { JLL_INVESTOR_SEARCH_URL } = await import("../../../sources/jll-investor.js");
  const calls: string[] = [];
  const listings = Array.from({ length: 50 }, (_, i) => ({
    id: "006" + String(i).padStart(15, "0"), alias: "office/fixture-" + i, country: "United States",
  }));
  const advancedSearch = {
    filters: [{ key: "location", value: "United States", label: "United States", type: "collection" }],
    count: 112, searchPage: 1, listings,
  };
  t.mock.method(firecrawl, "scrape", async (url: string) => {
    calls.push(url);
    if (url === JLL_INVESTOR_SEARCH_URL) {
      const data = { buildId: "current", props: { pageProps: { initialState: { advancedSearch } } } };
      return { rawHtml: `<script id="__NEXT_DATA__" type="application/json">${JSON.stringify(data)}</script>` };
    }
    const listing = url.includes("/fixture-0.json") ? { ...listings[0], id: listings[2].id } : listings[1];
    return { rawHtml: JSON.stringify({ pageProps: { initialState: { pdp: { listing } } } }) };
  });
  const page = evidenceFor(await sampleFirstPage("jll-investor", 2));
  assert.equal(calls.length, 3);
  assert.equal(page.passes[0].combinedProviderTotal, 112);
  assert.equal(page.passes[0].pageRowCount, 50);
  assert.deepEqual(page.samples.map((row: any) => row.id), [listings[1].id]);
  assert.equal(page.heldOccurrences.length, 1);
});

test("Pyramid stops before a peer when a 404 body does not settle", async t => {
  const row = JSON.parse(readFileSync(new URL("../../fixtures/pyramid-354272-record.json", import.meta.url), "utf8"));
  const peer = { ...row, id: row.id + 1, link: "https://www.pyramidbrokerage.com/listings/other/" };
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string) => {
    calls.push(String(input));
    if (String(input) === pyramidInventoryUrl(1)) return Response.json([row, peer]);
    return new Response(new ReadableStream({ cancel() { throw new Error("unsettled"); } }), { status: 404 });
  });
  const page = evidenceFor(await sampleFirstPage("pyramid-brokerage", 2));
  assert.deepEqual(calls, [pyramidInventoryUrl(1), row.link]);
  assert.deepEqual(page.heldOccurrences, [
    { row, reason: "detail_request_failed" }, { row: peer, reason: "not_attempted" },
  ]);
});

test("Candidate diagnostic bounds records, retains address evidence, and never fetches an offer link", async (t) => {
  const index = "https://tokcommercial.com/available-commercial-real-estate-listing-inventory/";
  const table = `<table><thead><tr><th>Market</th><th>Type</th><th>Property Name</th><th>Street address</th><th>City, state ZIP</th></tr></thead>
    <tbody>
      <tr><td>Boise</td><td>Office</td><td><a href="https://www.tokcommercial.com/properties?propertyId=office-lease">Office</a></td><td>1 Test St</td><td>Boise, ID 83713</td></tr>
      <tr><td>Boise</td><td>Land</td><td><a href="https://www.tokcommercial.com/properties?propertyId=land-sale">Land</a></td><td>2 Test St</td><td>Boise, ID 83713</td></tr>
      <tr><td>Boise</td><td>Retail</td><td><a href="https://example.org/properties?propertyId=retail-lease">Wrong host</a></td><td>3 Test St</td><td>Boise, ID 83713</td></tr>
    </tbody></table>`;
  const get = t.mock.method(globalThis, "fetch", async (input: string | URL | Request, options?: RequestInit) => {
    assert.equal(String(input), index);
    assert.equal(options?.redirect, "manual");
    const response = new Response(table, { headers: { "content-type": "text/html" } });
    Object.defineProperty(response, "url", { value: index });
    return response;
  });

  const page = evidenceFor(await sampleFirstPage("tok-commercial", 1));
  assert.equal(get.mock.callCount(), 1);
  assert.equal(page.passes[0].combinedProviderTotal, null);
  assert.equal(page.passes[0].pageRowCount, 3);
  assert.equal(page.passes[0].pageEvidence?.pageUrl, index);
  assert.match(page.passes[0].pageEvidence?.decodedHtmlSha256 ?? "", /^[a-f0-9]{64}$/);
  assert.deepEqual(page.heldOccurrences, [
    { occurrence: 2, sourceListingId: undefined, reason: "invalid_listing_card" },
  ]);
  assert.deepEqual(page.samples.map(sample => {
    const { sourceListingId, address } = sample as { sourceListingId: string; address: string };
    return [sourceListingId, address];
  }), [["office-lease", "1 Test St, Boise, ID 83713"]]);
});

test("Candidate diagnostic stops at refusal without a redirect or fallback", async (t) => {
  const get = t.mock.method(globalThis, "fetch", async () => new Response(null, {
    status: 403,
    headers: { location: "https://example.org/elsewhere" },
  }));
  await assert.rejects(sampleFirstPage("tok-commercial", 6), /HTTP 403/);
  assert.equal(get.mock.callCount(), 1);
});

test("Blanca candidate keeps distinct offer URLs for the same building", async (t) => {
  const index = "https://blancacre.com/properties";
  const card = (slug: string, size: string) => `<div class="properties-collection-item w-dyn-item">
    <div fs-list-field="transaction">Lease</div>
    <a fs-list-field="title" href="/properties/${slug}">Test Financial Center</a>
    <p fs-list-field="address">1 Test St, Miami, FL</p>
    <div fs-list-field="property-square-footage">${size}</div>
  </div>`;
  t.mock.method(globalThis, "fetch", async () => {
    const response = new Response(card("test-financial-center", "1,001 – 2,500 SF")
      + card("test-financial-center-2", "2,501 – 5,000 SF"), { headers: { "content-type": "text/html" } });
    Object.defineProperty(response, "url", { value: index });
    return response;
  });

  const observed = evidenceFor(await sampleFirstPage("blanca-commercial", 2));
  assert.deepEqual(observed.heldOccurrences, []);
  assert.deepEqual(observed.samples.map(sample => {
    const { sourceListingId, transactionLabel, sizeBands } = sample as {
      sourceListingId: string; transactionLabel: string; sizeBands: string[];
    };
    return { sourceListingId, transactionLabel, sizeBands };
  }), [
    { sourceListingId: "test-financial-center", transactionLabel: "Lease", sizeBands: ["1,001 – 2,500 SF"] },
    { sourceListingId: "test-financial-center-2", transactionLabel: "Lease", sizeBands: ["2,501 – 5,000 SF"] },
  ]);
});
