import assert from "node:assert/strict";
import test from "node:test";
import { foundryFetchText, foundryRunFacets, parseFoundryCommercialDetail } from "../../../sources/foundry-commercial.js";
import { readFoundryFacets } from "../../../sources/pure/foundry-facets.js";

const host = "https://www.foundrycommercial.com";
const url = host + "/property/example/";
const groups: Record<string, number[]> = { sale: [81, 82], lease: [82, 83], sublease: [84], "sale-and-lease": [85] };
const at = "2026-12-13T21:00:00Z";

function filter(option: string, ids = groups[option]) {
  const request = { uri: "properties", get: { _salelease_options: option } };
  const preload_data = {
    facets: { salelease_options: `<select><option selected value="${option}">Filter</option></select>` },
    settings: {
      pager: { total_rows: ids.length + 1, total_rows_unfiltered: 10 },
      map: { locations: ids.map(post_id => ({ post_id })) },
    },
  };
  return `<script>window.FWP_HTTP = ${JSON.stringify(request)};</script>
    <script>window.FWP_JSON = ${JSON.stringify({ preload_data })};</script>`;
}
const page = (id: number, status = "Available", title = "Example Plaza") => `
  <link rel="canonical" href="${url}"><link rel="shortlink" href="${host}/?p=${id}">
  <script type="application/ld+json">${JSON.stringify({ "@type": "RealEstateListing", name: title, url })}</script>
  <body class="single-property postid-${id}"><h1>${title}</h1><ul class="property-notes"><li>${status}</li></ul></body>`;
const facets = await readFoundryFacets(10, async link => filter(link.split("=")[1]), () => at);
const parse = (html: string, tx: "sale" | "lease" = "sale") =>
  parseFoundryCommercialDetail(html, url, tx, { strict: true, facets });

test("an exact published filter supplies missing tenure and evidence, never market status", () => {
  for (const [id, tx] of [[81, "sale"], [83, "lease"], [84, "lease"], [85, "sale"], [85, "lease"]] as const) {
    const result = parse(page(id), tx);
    assert.equal(result.kind, "accepted");
    assert.equal(result.listing.statusBadge, "available");
    const evidence = result.listing.extraFacts.providerTenureEvidence;
    assert.equal(evidence.postId, String(id));
    assert.equal(evidence.observedAt, at);
    assert.match(evidence.responseSha256, /^[a-f0-9]{64}$/);
    assert.equal(evidence.sourceUrl, host + "/properties/?_salelease_options=" + evidence.option);
  }
  assert.equal(parse(page(81), "lease").kind, "other_tenure");
  assert.equal(parse(page(81, "Sold")).kind, "terminal");
  for (const html of [page(82), page(86), page(81, "Fully Leased"), page(81, "Office"),
    page(81, "Coming Soon"), page(81, "Available", "Previously Leased"),
    page(81).replace("postid-81", "postid-82"), page(81).replace("<h1>Example", "<h1>Another")]) {
    assert.equal(parse(html).kind, "held");
  }
});

test("a wrong selection, changed cohort, ambiguous payload or malformed map invalidates the lookup", async () => {
  for (const html of [filter("lease"), filter("sale", [82, 82]), filter("sale", [0]),
    filter("sale").replace('unfiltered":10', 'unfiltered":9'), filter("sale").replace("selected", ""),
    filter("sale") + filter("sale"), "<html>unknown</html>"]) {
    await assert.rejects(readFoundryFacets(10, async () => html, () => at));
  }
});

test("the CLI shares one four-filter read across both tenures, scoped to this run", async t => {
  let reads = 0;
  t.mock.method(globalThis, "fetch", async (link: string) => {
    reads++;
    return new Response(filter(link.split("=")[1]), { headers: { "content-type": "text/html" } });
  });
  const lookup = foundryRunFacets();
  const first = await lookup(10);
  assert.equal(first?.get("81")?.option, "sale");
  assert.equal(first, await lookup(10));
  assert.equal(await lookup(11), undefined);
  assert.equal(reads, 4);
  await assert.rejects(foundryFetchText(host + "/properties/?_salelease_options=unlisted", "facet"));
  assert.equal(reads, 4);
});

test("one unusable filter preserves detail-only parsing without using a partial index", async t => {
  t.mock.method(globalThis, "fetch", async () => new Response("<html>changed</html>"));
  assert.equal(await foundryRunFacets()(10), undefined);
  assert.equal(parseFoundryCommercialDetail(page(81), url, "sale").kind, "held");
  assert.equal(parseFoundryCommercialDetail(page(81, "For Sale"), url, "sale").kind, "accepted");
});

test("whitespace changes and script order do not invalidate explicit filters", async () => {
  const map = await readFoundryFacets(10, async link =>
    filter(link.split("=")[1]).replaceAll(" = ", "=").split("\n").reverse().join("\n"), () => at);
  assert.equal(map.get("81")?.option, "sale");
});

test("a settled throttle retries locally, and a denial or long delay cannot start more filters", async t => {
  let calls = 0;
  const stub = t.mock.method(globalThis, "fetch", async (link: string) => {
    if (++calls === 1) return new Response(null, { status: 503, headers: { "Retry-After": "0" } });
    return new Response(filter(link.split("=")[1]), { headers: { "content-type": "text/html" } });
  });
  assert.equal((await foundryRunFacets()(10))?.get("81")?.option, "sale");
  assert.equal(calls, 5);
  for (const response of [new Response(null, { status: 503, headers: { "Retry-After": "180" } }),
    new Response(null, { status: 451 }), new Response("<title>Just a moment</title>", { headers: { "content-type": "text/html" } })]) {
    calls = 0;
    stub.mock.mockImplementation(async () => { calls++; return response; });
    const lookup = foundryRunFacets();
    await assert.rejects(lookup(10));
    await assert.rejects(lookup(10));
    assert.equal(calls, 1);
  }
});
