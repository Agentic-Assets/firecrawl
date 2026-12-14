import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { firecrawl } from "../../../lib/scrape.js";

const fixtures = new URL("../../fixtures/raw_data/", import.meta.url);
const first = JSON.parse(readFileSync(new URL("avison-young-official-display-role-18194.json", fixtures), "utf8")).feed_row;
const second = JSON.parse(readFileSync(new URL("avison-young-official-display-role-50399.json", fixtures), "utf8")).feed_row;
const firstHtml = readFileSync(new URL("avison-young-official-display-role-18194.html", fixtures), "utf8");
const secondHtml = readFileSync(new URL("avison-young-official-display-role-50399.html", fixtures), "utf8");
const native = "https://alternate-failure.sharplaunch.com";
const secret = "0123456789abcdef0123456789abcdef";

async function fixture(mode: "valid" | "wrong-subject" | "wrong-address" | "secret"
  | "zip-conflict" | "zip-conflict-wrong-address" | "sample-zip-conflict" | "generic-zip-conflict") {
  const keys = ["CRE_REQUIRE_FRESH_DETAILS", "CRE_REQUIRE_FRESH_PROPERTY_DETAILS", "CRE_REFRESH_GENERATION", "AVISON_YOUNG_DETAIL_TRANSPORT", "AVISON_YOUNG_DETAIL_CONCURRENCY"];
  const previous = new Map(keys.map(key => [key, process.env[key]]));
  const originalFetch = globalThis.fetch;
  const originalScrape = firecrawl.scrape;
  const outcomes: any[] = [], peers: any[] = [];
  const sample = mode === "sample-zip-conflict";
  try {
    delete process.env.CRE_REQUIRE_FRESH_DETAILS;
    delete process.env.AVISON_YOUNG_DETAIL_TRANSPORT;
    if (sample) delete process.env.CRE_REQUIRE_FRESH_PROPERTY_DETAILS;
    else process.env.CRE_REQUIRE_FRESH_PROPERTY_DETAILS = "1";
    process.env.CRE_REFRESH_GENERATION = "alternate-test";
    process.env.AVISON_YOUNG_DETAIL_CONCURRENCY = "1";
    const held = { ...first, url: mode === "generic-zip-conflict" ? undefined : native,
      order_id: 1, transaction: ["sale"], status: "active" };
    const peer = { ...second, order_id: 2, transaction: ["sale"], status: "active" };
    globalThis.fetch = async input => {
      const url = new URL(String(input));
      if (url.hostname === "www.avisonyoung.us") return new Response(`SharpLaunch.PSE.create('${secret}')`);
      if (!url.hostname.endsWith("sharplaunch.com")) throw new Error("unexpected network");
      return new Response(JSON.stringify({ items: url.searchParams.get("entity") === "website" ? [held, peer] : [{ id: 999 }] }),
        { status: 200, headers: { "content-type": "application/json" } });
    };
    firecrawl.scrape = async (url: string) => {
      let html = url === native ? "<html><body>unrelated page</body></html>" : url === first.external_url ? firstHtml : secondHtml;
      if (url === first.external_url && mode === "wrong-subject") html = html.replaceAll("4235 W Ann Lurie Place", "Wrong subject");
      if (url === first.external_url && (mode === "wrong-address" || mode === "zip-conflict-wrong-address"))
        html = html.replaceAll("4235 West Ann Lurie Place", "9999 Wrong Street");
      if (url === first.external_url && mode.includes("zip-conflict")) html = html.replaceAll("60632", "60638");
      if (url === first.external_url && mode === "generic-zip-conflict") {
        const structured = {
          "@type": "RealEstateListing",
          name: first.name,
          url,
          address: {
            streetAddress: first.address,
            addressLocality: first.city,
            addressRegion: first.state,
            postalCode: "60638",
          },
        };
        html = `<main><h1>${first.name}</h1></main>
          <script type="application/ld+json">${JSON.stringify(structured)}</script>`;
      }
      if (url === first.external_url && mode === "secret") html += `<p>${secret}</p>`;
      return { rawHtml: html, markdown: "", links: [], metadata: { sourceURL: url, url, statusCode: 200 } };
    };
    const source = await import("../../../sources/avison-young.js");
    if (sample) {
      const result = await source.srcAvisonYoung("sale", 100, false);
      return { outcomes, peers, listings: result.listings };
    }
    await assert.rejects(() => source.srcAvisonYoung("sale", 100, false,
      listing => peers.push(listing), result => outcomes.push(...result)), source.AvisonYoungPartialDetailError);
    return { outcomes, peers };
  } finally {
    globalThis.fetch = originalFetch; firecrawl.scrape = originalScrape;
    for (const [key, value] of previous) if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }
}

test("held record retains validated official page and independently validated peer", async () => {
  const { outcomes, peers } = await fixture("valid");
  const held = outcomes.find(item => item.id === "18194");
  assert.equal(held.state, "failed");
  assert.equal(held.validatedOfficialDetail.qualification, "page_identity_validated_record_held");
  assert.equal(held.validatedOfficialDetail.pages[0].url, first.external_url);
  assert.equal(held.validatedOfficialDetail.pages[0].doc.rawHtml, firstHtml);
  assert.ok(Date.parse(held.validatedOfficialDetail.pages[0].observedAt) <= Date.parse(held.validatedOfficialDetail.retainedAt));
  assert.ok(peers.some(item => item.id === "50399"));
});
for (const mode of ["wrong-subject", "wrong-address"] as const) test(`${mode} official page remains held without validated-page evidence`, async () => {
  const { outcomes, peers } = await fixture(mode);
  assert.equal(outcomes.find(item => item.id === "18194").validatedOfficialDetail, undefined);
  assert.ok(peers.some(item => item.id === "50399"));
});
test("secret-bearing official evidence is refused without suppressing peers", async () => {
  const { outcomes, peers } = await fixture("secret");
  assert.deepEqual(outcomes.find(item => item.id === "18194").validatedOfficialDetail, { state: "retention_failed" });
  assert.ok(!JSON.stringify(outcomes).includes(secret));
  assert.ok(peers.some(item => item.id === "50399"));
});

test("a conflicting official ZIP and its original feed ZIP stay in the hold evidence", async () => {
  const { outcomes, peers } = await fixture("zip-conflict");
  const held = outcomes.find(item => item.id === "18194");
  assert.equal(held.state, "failed");
  assert.equal(held.validatedOfficialDetail, undefined);
  assert.equal(JSON.parse(held.feedObservation.sourceRowJson).zip, "60632");
  const { observedAt, ...conflict } = held.postalCodeConflict;
  assert.ok(Number.isFinite(Date.parse(observedAt)));
  assert.deepEqual(conflict, {
    sourceUrl: first.external_url,
    inventoryPostalCode: "60632",
    detailPostalCode: "60638",
    qualification: "unverified_official_detail",
  });
  assert.deepEqual(peers.map(item => item.id), ["50399"]);
});

test("a wrong structured street cannot provide a conflicting ZIP observation", async () => {
  const { outcomes } = await fixture("zip-conflict-wrong-address");
  assert.equal(outcomes.find(item => item.id === "18194").postalCodeConflict, undefined);
});

test("a generic official detail with a conflicting ZIP remains held without a failed alternate", async () => {
  const { outcomes, peers } = await fixture("generic-zip-conflict");
  const held = outcomes.find(item => item.id === "18194");
  assert.equal(held.state, "failed");
  assert.equal(held.validatedOfficialDetail, undefined);
  assert.equal(held.postalCodeConflict.inventoryPostalCode, "60632");
  assert.equal(held.postalCodeConflict.detailPostalCode, "60638");
  assert.deepEqual(peers.map(item => item.id), ["50399"]);
});

test("a bounded sample preserves the base listing and omits the disputed postal code", async () => {
  const { listings } = await fixture("sample-zip-conflict");
  const row = listings?.find(item => item.id === "18194");
  assert.ok(row);
  assert.equal(row.postalCode, undefined);
  assert.equal(row.rawSharpLaunch.zip, "60632");
  assert.equal(row.avisonPostalCodeConflict.detailPostalCode, "60638");
  assert.equal(row.street, first.address);
  assert.equal(row.city, first.city);
  assert.equal(row.state, first.state);
  assert.equal(row.detailUnavailable, true);
  assert.equal(row.preserveChildCollections, true);
});
