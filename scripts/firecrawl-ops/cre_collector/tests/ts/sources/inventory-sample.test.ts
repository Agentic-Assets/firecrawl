import assert from "node:assert/strict";
import test from "node:test";
import { projectIntellcreInventory } from "../../../sources/intellcre-inventory.js";
import { inventorySample, sampleDaumInventory, sampleDaumSightings } from "../../../sources/inventory-sample.js";
import { daumProofPage } from "../../fixtures/daum-proof-pages.js";

const id = "00000000-0000-0000-0000-000000000001";
const sale = {
  listingId: id, url: "/properties/for-sale/test", offerType: "FOR_SALE",
  address: "1 Example Drive", lat: 33, lng: -100, filter: { status: "CLOSED", brokerTokens: ["secret"] },
};
function envelope(listings: unknown[], basePath = "/properties/for-sale", organizationSlug = "franklin-street") {
  const data = { listings, token: "secret", basePath, pageView: { organizationSlug } };
  return JSON.stringify({ html: '<script type="application/json" data-intellcre-hydration="true">' +
    JSON.stringify(data) + '</script>' });
}

test("IntellCRE keeps public facts without the bootstrap or a guessed market status", () => {
  const page = projectIntellcreInventory("sale", envelope([sale, null, { ...sale, url: sale.url + "-other", listingId: "broken" }]));
  assert.equal(page.records.length, 1);
  assert.equal(page.records[0].id, id);
  assert.equal(page.records[0].rendererFilterStatus, "CLOSED");
  assert.equal(page.records[0].address, sale.address);
  assert.equal(page.held.length, 2);
  assert.equal(page.wholeSourceCoverage, false);
  assert.ok(!JSON.stringify(page).includes("secret"));
  assert.throws(() => projectIntellcreInventory("berger-commercial", envelope([sale])));
  assert.throws(() => projectIntellcreInventory("lease", envelope([sale])));
  const other = { ...sale, url: "/property-search/test" };
  const berger = projectIntellcreInventory("berger-commercial", envelope([other], "/property-search", "berger-commercial-realty"));
  assert.equal(berger.records[0].url, "https://bergercommercial.com/property-search/test");
});

test("hold all occurrences of duplicate IDs or URLs, bad paths and ambiguous offers", () => {
  const page = projectIntellcreInventory("sale", envelope([
    sale, { ...sale, url: sale.url + "-2" }, { ...sale, listingId: id.slice(0, -1) + "2" },
    { ...sale, listingId: id.slice(0, -1) + "3", url: sale.url + "-3", offerType: "FOR_LEASE" },
    { ...sale, listingId: id.slice(0, -1) + "4", url: sale.url + "/../outside" },
  ]));
  assert.deepEqual(page.records, []);
  assert.deepEqual(page.held.map(o => o.reason), [
    "duplicate_identity", "duplicate_identity", "duplicate_identity", "offer_mismatch", "invalid_identity",
  ]);
});

test("Franklin keeps sale on a lease refusal, and never follows a redirect or retries a refusal", async t => {
  const calls: string[] = [];
  const request = t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    assert.equal(init?.redirect, "manual");
    calls.push(url);
    return calls.length > 1 ? new Response("", { status: 403 })
      : new Response(envelope([sale]), { headers: { "content-type": "application/json" } });
  });
  const artifact = await inventorySample("franklin-street", async ms => { assert.equal(ms, 10_000); });
  assert.deepEqual(calls, ["https://franklinst.com/properties/for-sale/?icli_inventory=1",
    "https://franklinst.com/properties/for-lease/?icli_inventory=1"]);
  assert.equal(artifact.runMeta.evidenceOnly, true);
  assert.deepEqual(artifact.listings, []);
  const [first, second] = artifact.sources[0].retainedObservations;
  assert.ok("records" in first && first.records.length === 1);
  assert.deepEqual(second, { route: "lease", failure: "inventory_unavailable" });
  await inventorySample("franklin-street");
  assert.equal(request.mock.callCount(), 3);
});

test("DAUM diagnostic preserves repeated cards in place, counts distinct URLs and keeps earlier pages", async () => {
  for (const mode of ["clean", "repeat", "lost"]) {
    const result = await sampleDaumInventory({ post: async url => {
      if (!url.endsWith("/page/2/")) return daumProofPage(100);
      if (mode === "lost") throw new Error("unavailable");
      const page = daumProofPage(100, 2);
      return mode === "repeat" ? page.replaceAll("Synthetic-90/", "Synthetic-0/") : page;
    } });
    assert.equal(result.unique, mode === "lost" ? 90 : mode === "repeat" ? 99 : 100);
    assert.equal(result.repeated, mode === "repeat" ? 1 : 0);
    assert.equal(result.pages.length, mode === "lost" ? 1 : 2);
    assert.equal(result.wholeSourceCoverage, false);
    assert.equal(Boolean(result.failure), mode !== "clean");
  }
});

test("DAUM recovers different missing URLs across passes without claiming completeness", async () => {
  let calls = 0;
  const result = await sampleDaumSightings({ post: async url => {
    calls++;
    if (!url.endsWith("/page/2/")) return daumProofPage(100);
    return daumProofPage(100, 2).replaceAll(calls === 2 ? "Synthetic-90/" : "Synthetic-91/", "Synthetic-0/");
  } });
  assert.equal(calls, 4);
  assert.equal(result.distinctUrls, 100);
  assert.deepEqual(result.passes.map(p => p.unique), [99, 99]);
  assert.equal(result.wholeSourceCoverage, false);
});

test("DAUM never starts a new pass after an unavailable page", async () => {
  let calls = 0;
  const result = await sampleDaumSightings({ post: async () => {
    if (++calls === 2) throw new Error("provider hold");
    return daumProofPage(100);
  } });
  assert.equal(calls, 2);
  assert.equal(result.distinctUrls, 90);
});

test("an index longer than the returned metadata cannot certify a complete sample", () => {
  const body = JSON.parse(envelope([sale]));
  body.html = body.html.replace('"listings":', '"indexPage":{"ids":["' + id + '","other"]},"listings":');
  const result = projectIntellcreInventory("sale", JSON.stringify(body));
  assert.equal(result.failure, "index_mismatch");
  assert.equal(result.records.length, 1);
});
