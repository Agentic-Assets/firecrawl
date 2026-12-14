import assert from "node:assert/strict";
import test from "node:test";
import { observePages } from "../../../lib/page-observations/index.js";
import type { ScrapedDoc } from "../../../types.js";
import { captureBergerObservationForCaller, fetchBergerObservationDoc } from "../../../sources/berger-public-observation.js";

const origin = "https://bergercommercial.com";
const path = "/property-search";
const firstId = "4d560fb4-4f87-45af-8537-7704c013c3d0";
const secondId = "4d560fb4-4f87-45af-8537-7704c013c3d1";
const first = { listingId: firstId, url: path + "/plaza", offerType: "FOR_SALE", filter: { status: "ACTIVE" } };
const second = { listingId: secondId, url: path + "/warehouse", offerType: "FOR_LEASE", filter: { status: "CLOSED" } };
function page(route = path, listings: Array<typeof first & { dealStatus?: string }> = [first, second], ids = [firstId, secondId]): ScrapedDoc {
  const isIndex = route === path;
  const payload = {
    version: "1.0.89", basePath: path, token: "fixture-bootstrap-credential", mapsApiKey: "fixture-maps-credential",
    pageView: { organizationSlug: "berger-commercial-realty", ...(isIndex ? {} : { listingSlug: "plaza" }) },
    ...(isIndex ? { indexPage: { page: 1, ids } } : {}),
    listings,
  };
  return {
    metadata: { statusCode: 200, sourceURL: origin + route, debug: "fixture-metadata-credential" },
    rawHtml: `<link rel="canonical" href="${origin + route}">
      <a data-listing-card-media-link="true" href="${first.url}">Plaza</a>
      <script type="application/json" data-intellcre-hydration="true">${JSON.stringify(payload)}</script>
      <script>window.key = "fixture-script-credential";</script>`,
    markdown: "fixture-markdown-credential", links: ["https://example.com/report.pdf?token=fixture-link-credential"],
    images: ["https://example.com/image.jpg?token=fixture-image-credential"],
  };
}

test("Berger private observation holds an index row with no rendered owned link", async () => {
  const url = origin + path + "/";
  const result = await observePages(
    [{ sourceKey: "berger-commercial", url }],
    async () => page(),
    captureBergerObservationForCaller
  );
  const part = result.parts[0];
  assert.equal(part.runMeta.evidenceOnly, true);
  assert.deepEqual(part.listings, []);
  assert.equal(part.sources[0].evidenceIncomplete, true);
  const observation = (part.sources[0].retainedObservations[0] as any).evidence.sourceObservation;
  assert.equal(observation.coverage, "public_index_page_only");
  assert.deepEqual(observation.publicIndexIds, [firstId, secondId]);
  assert.deepEqual(observation.heldOccurrences, [1]);
  assert.deepEqual(observation.renderedCards, [{
    occurrence: 0, providerListingId: firstId, brokerUrl: origin + first.url,
    offerType: "FOR_SALE", rendererFilterStatus: "ACTIVE", detailDealStatus: null, repeatedProviderId: false,
  }]);
  const evidence = (part.sources[0].retainedObservations[0] as any).evidence;
  assert.deepEqual(evidence.scrapedDoc, { metadata: { statusCode: 200 } });
  assert.equal(evidence.pageContext, null);
  assert.equal(evidence.omissions.scrapedDoc, "source_projection_only");
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
});

test("Berger minimizes the entire evidence envelope even when the detail projection fails", async () => {
  const url = origin + first.url;
  const doc = page(first.url, [first]);
  const result = await observePages(
    [{ sourceKey: "berger-commercial", url }],
    async () => ({ ...doc, rawHtml: doc.rawHtml.replace("berger-commercial-realty", "wrong-company") }),
    captureBergerObservationForCaller
  );
  const evidence = (result.parts[0].sources[0].retainedObservations[0] as any).evidence;
  assert.equal(evidence.omissions.sourceObservation, "capture_failed");
  assert.deepEqual(evidence.scrapedDoc, { metadata: { statusCode: 200 } });
  assert.equal(evidence.pageContext, null);
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
});

test("Berger never includes a signed card target in its evidence", async () => {
  const url = origin + path;
  const signed = { ...first, url: first.url + "?signature=fixture-card-credential" };
  const result = await observePages(
    [{ sourceKey: "berger-commercial", url }],
    async () => page(path, [signed]),
    captureBergerObservationForCaller
  );
  const evidence = (result.parts[0].sources[0].retainedObservations[0] as any).evidence;
  assert.deepEqual(evidence.sourceObservation.renderedCards, []);
  assert.deepEqual(evidence.sourceObservation.heldOccurrences, [0]);
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
});

test("Berger records publisher detail status separately from search status", () => {
  const doc = page(first.url, [{ ...first, filter: { status: "" }, dealStatus: "IN_PROGRESS" }]);
  const capture = captureBergerObservationForCaller("berger-commercial", origin + first.url, doc)!;
  assert.equal(capture.incomplete, false);
  assert.equal(capture.value.coverage, "single_detail_only");
  assert.deepEqual(capture.value.publicIndexIds, []);
  assert.equal(capture.value.renderedCards[0].detailDealStatus, "IN_PROGRESS");
  assert.equal(capture.value.renderedCards[0].rendererFilterStatus, null);
});

test("Berger preserves repeated carousel IDs only as flagged evidence and refuses ambiguous page identity", () => {
  const index = captureBergerObservationForCaller("berger-commercial", origin + path, page(path, [first, first]))!;
  assert.ok(index.value.renderedCards.every(row => row.repeatedProviderId));
  for (const invalid of [
    page(path, [first], [firstId, firstId]),
    { ...page(), rawHtml: page().rawHtml.repeat(2) },
    { ...page(), rawHtml: page().rawHtml.replace("berger-commercial-realty", "other-tenant") },
  ]) assert.throws(() => captureBergerObservationForCaller("berger-commercial", origin + path, invalid), /Berger public/);
  assert.equal(captureBergerObservationForCaller("berger-commercial", origin + path, {
    ...page(), metadata: { statusCode: 403 },
  }), undefined);
  assert.equal(captureBergerObservationForCaller("berger-commercial", origin + path, {
    ...page(), metadata: { statusCode: 200, url: "https://example.com/property-search/" },
  }), undefined);
  assert.equal(captureBergerObservationForCaller("berger-commercial", "https://example.com/property-search/", page()), undefined);
  assert.equal(captureBergerObservationForCaller("another-source", origin + path, page()), undefined);
});

test("Berger pages cannot enter generic capture under another broker or after a redirect", async () => {
  for (const [requested, metadata] of [
    [origin + path, {}],
    ["https://example.org/listings/", { sourceURL: origin + path }],
    ["https://example.org/listings/", { sourceUrl: origin + path }],
    ["https://example.org/listings/", { url: origin + path }],
  ] as const) {
    const result = await observePages([{ sourceKey: "cbre", url: requested }],
      async () => ({ ...page(), metadata }), () => ({ value: "fixture-wrong-projection-credential", incomplete: false }));
    assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
    assert.match(JSON.stringify(result), /source_projection_only/);
  }
});

test("Berger observes a later public page against its ordered UUID slice", async () => {
  const url = origin + path + "/?pg=2";
  const doc = page(path, [second]);
  const rawHtml = doc.rawHtml.replace('"page":1', '"page":2')
    .replace(first.url, second.url)
    .replace("<a data-listing-card-media-link", '<section data-listings-page-size="1"></section><a data-listing-card-media-link');
  const laterPage = { ...doc, rawHtml, metadata: { ...doc.metadata, url } };
  const result = await observePages([{ sourceKey: "berger-commercial", url }],
    async () => laterPage, captureBergerObservationForCaller);
  const evidence = (result.parts[0].sources[0].retainedObservations[0] as any).evidence;
  assert.equal(evidence.sourceObservation.indexPage, 2);
  assert.equal(evidence.sourceObservation.indexPageSize, 1);
  assert.equal(evidence.sourceObservation.renderedMatchesOrderedPage, true);
  assert.deepEqual(evidence.sourceObservation.renderedCards.map((row: any) => row.providerListingId), [secondId]);
  assert.equal(evidence.sourceObservation.coverage, "public_index_page_only");
  assert.deepEqual(result.parts[0].listings, []);
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);

  const wrongSlice = { ...laterPage, rawHtml: rawHtml.replaceAll(second.url, first.url)
    .replace(`"listingId":"${secondId}"`, `"listingId":"${firstId}"`) };
  const captured = captureBergerObservationForCaller("berger-commercial", url, wrongSlice)!;
  assert.equal(captured.value.renderedMatchesOrderedPage, false);
  assert.deepEqual(captured.value.heldOccurrences, [0]);
});

test("Berger rejects pagination redirects, mismatched hydration and unverified queries", () => {
  const requested = origin + path + "/?pg=2";
  const doc = page();
  assert.equal(captureBergerObservationForCaller("berger-commercial", requested, doc), undefined);
  const sameUrl = { ...doc, metadata: { url: requested } };
  assert.throws(() => captureBergerObservationForCaller("berger-commercial", requested, sameUrl), /index page is invalid/);
  assert.throws(() => captureBergerObservationForCaller("berger-commercial", requested, {
    ...sameUrl, rawHtml: sameUrl.rawHtml.replace('"page":1', '"page":2'),
  }), /page size is unverified/);
  for (const suffix of ["?pg=02", "?pg=0", "?pg=2&pg=2", "?pg=2&signature=fixture", "/plaza?pg=2"]) {
    assert.equal(captureBergerObservationForCaller("berger-commercial", origin + path + suffix, doc), undefined);
  }
});

test("Berger reads native HTML only from the exact owned renderer and retains the private projection", async () => {
  const url = origin + path + "/";
  let calls = 0;
  const nativeFetch: typeof fetch = async (request, options) => {
    calls++;
    assert.equal(request, url);
    assert.equal(options?.redirect, "manual");
    assert.equal(options?.cache, "no-store");
    assert.ok(options?.signal);
    const response = new Response(page().rawHtml, { headers: { "content-type": "text/html; charset=UTF-8" } });
    Object.defineProperty(response, "url", { value: url });
    return response;
  };
  for (const invalid of [origin + path + "?token=fixture-credential", "https://www.bergercommercial.com" + path]) {
    await assert.rejects(fetchBergerObservationDoc(invalid, nativeFetch), /outside the owned renderer/);
  }
  const result = await observePages([{ sourceKey: "berger-commercial", url }],
    (requested) => fetchBergerObservationDoc(requested, nativeFetch), captureBergerObservationForCaller);
  assert.equal(calls, 1);
  const evidence = (result.parts[0].sources[0].retainedObservations[0] as any).evidence;
  assert.equal(evidence.sourceObservation.renderedCards.length, 1);
  assert.deepEqual(evidence.scrapedDoc, { metadata: { statusCode: 200 } });
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
});

test("Berger cancels redirect bodies and never follows them or publishes their targets", async () => {
  const url = origin + path;
  let cancelled = false;
  const nativeFetch: typeof fetch = async () => new Response(new ReadableStream({
    cancel() { cancelled = true; },
  }), { status: 302, headers: { location: "https://example.org/?token=fixture-redirect-credential" } });
  const result = await observePages([{ sourceKey: "berger-commercial", url }],
    (requested) => fetchBergerObservationDoc(requested, nativeFetch), captureBergerObservationForCaller);
  assert.equal(cancelled, true);
  const evidence = (result.parts[0].sources[0].retainedObservations[0] as any).evidence;
  assert.deepEqual(evidence.scrapedDoc, { metadata: { statusCode: 302 } });
  assert.equal(evidence.sourceObservation, undefined);
  assert.doesNotMatch(JSON.stringify(result), /fixture-.*credential/);
});

test("Berger keeps bounded public location fields without copying the renderer payload", () => {
  const location = { address: "123 O'Brien Road, Suite #4", lat: 26.3, lng: -80.1, token: "fixture-private-credential" };
  const capture = (fields: object) => captureBergerObservationForCaller("berger-commercial", origin + path,
    page(path, [{ ...first, ...fields }]))!.value.renderedCards[0];
  const baseline = capture({});
  assert.deepEqual(capture(location), {
    ...baseline, address: location.address, latitude: location.lat, longitude: location.lng,
  });
  assert.deepEqual(capture({ ...location, lat: 91, address: "https://example.org/?token=fixture" }), baseline);
  assert.deepEqual(capture({ ...location, lng: null, address: { text: "unexpected" } }), baseline);
});

test("Berger inventory matches the native detail, retains a different deal stage and stops on a provider pause", async t => {
  const { inventorySample } = await import("../../../sources/inventory-sample.js");
  const third = { ...second, url: path + "/lot", listingId: "4d560fb4-4f87-45af-8537-7704c013c3d2" };
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    if (calls.length === 1) return Response.json({ html: page(path, [first, second, third], [firstId, secondId, third.listingId]).rawHtml });
    const doc = page(first.url, [{ ...first, dealStatus: "LEAD" }]);
    const response = new Response(doc.rawHtml, {
      status: calls.length === 3 ? 404 : 200,
      headers: { "content-type": "text/html", ...(calls.length === 3 && { "retry-after": "120" }) },
    });
    Object.defineProperty(response, "url", { value: url });
    return response;
  });
  const artifact = await inventorySample("berger-commercial", async delay => { assert.equal(delay, 10_000); });
  const [inventory] = artifact.sources[0].retainedObservations;
  assert.ok("detailChecks" in inventory);
  const checks = inventory.detailChecks;
  assert.deepEqual(calls.slice(1), [origin + first.url, origin + second.url]);
  assert.deepEqual(checks.map(check => check.reason), [undefined, "detail_request_failed", "not_attempted"]);
  assert.ok("detail" in checks[0]);
  assert.equal(checks[0].detail?.renderedCards[0].detailDealStatus, "LEAD");
  assert.equal(inventory.records[0].rendererFilterStatus, "ACTIVE");
  assert.equal(inventory.wholeSourceCoverage, false);
  assert.deepEqual(artifact.listings, []);
  assert.doesNotMatch(JSON.stringify(artifact), /credential/);
});
