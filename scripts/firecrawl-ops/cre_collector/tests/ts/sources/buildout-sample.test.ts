import assert from "node:assert/strict";
import test from "node:test";
import { buildoutCache, buildoutFailureCache, sampleBuildout } from "../../../sources/buildout.js";
import { buildoutFeedFor } from "../../../sources/buildout-feeds/index.js";

const feed = buildoutFeedFor("svn")!;
const row = (id: number, sale: boolean, closed = false) => ({
  id, sale, closed, display_name: `Property ${id}`,
  show_link: `https://svn.com/properties/?propertyId=${id}`,
  index_attributes: [["Price", "$1,000,000"], ["Lease Rate", "$17.00/SF/YR"]],
});

test("Buildout diagnostic requests and maps one shared page without inventory proof or cache changes", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input));
    assert.equal(url.href, `https://buildout.com/plugins/${feed.pluginKey}/inventory.json?page=0&q%5Bs%5D%5B%5D=created_at+asc%2C+id+asc`);
    assert.equal(new Headers(init?.headers).get("referer"), feed.listingsPage);
    return Response.json({
      inventory: [row(1, true), row(2, false), row(3, true), row(4, false, true)],
      meta: { total: 20, limit: 4 },
    });
  });
  const results = await sampleBuildout("svn", 1);
  assert.equal(fetch.mock.callCount(), 1);
  assert.deepEqual(results.map(result => result.listings.map(item => item.id)), [["1"], ["2"]]);
  assert.equal(results[0].listings[0].salePriceUsd, 1_000_000);
  assert.equal(results[1].listings[0].leaseRateMin, 17);
  assert.deepEqual(results.map(result => result.transaction), ["sale", "lease"]);
  for (const result of results) {
    assert.equal(result.totalAvailable, 20);
    assert.equal(result.pageRowCount, 4);
    assert.equal(result.truncated, true);
    assert.equal(result.currentInventoryProof, undefined);
    assert.equal(result.listings[0].buildoutRawRetention.sourceKey, "svn");
    assert.ok(result.listings[0].inventoryObservedAt);
  }
  assert.equal(buildoutCache.size, 0);
  assert.equal(buildoutFailureCache.size, 0);
});

test("Buildout diagnostic refuses matching JSON from a different feed endpoint", async t => {
  const otherFeed = buildoutFeedFor("lee-associates")!;
  const request = t.mock.method(globalThis, "fetch", async () => {
    const response = Response.json({ inventory: [row(1, true)], meta: { total: 1, limit: 1 } });
    Object.defineProperty(response, "url", {
      value: `https://buildout.com/plugins/${otherFeed.pluginKey}/inventory.json?page=0&q%5Bs%5D%5B%5D=created_at+asc%2C+id+asc`,
    });
    return response;
  });
  await assert.rejects(sampleBuildout("svn", 1), /did not match the requested feed endpoint/);
  assert.equal(request.mock.callCount(), 1);
});

test("Buildout diagnostic rejects incomplete page shape and duplicate identity", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({
    inventory: [row(1, true)],
    meta: { total: 20, limit: 2 },
  }));
  await assert.rejects(sampleBuildout("svn", 3), /expected 2 inventory rows/);
  fetch.mock.mockImplementation(async () => Response.json({
    inventory: [row(1, true), row(1, false)],
    meta: { total: 20, limit: 2 },
  }));
  await assert.rejects(sampleBuildout("svn", 3), /duplicate inventory identity/);
  assert.equal(fetch.mock.callCount(), 2);
});

test("Buildout diagnostic issues one request on denial and skips nondefault feeds", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(null, {
    status: 403,
  }));
  await assert.rejects(sampleBuildout("svn", 3), /direct GET 403/);
  await assert.rejects(sampleBuildout("franklin-street", 3), /no default Buildout sample feed/);
  await assert.rejects(sampleBuildout("berger-commercial", 3), /no default Buildout sample feed/);
  await assert.rejects(sampleBuildout("svn", 0), /positive listing cap/);
  assert.equal(fetch.mock.callCount(), 1);
});

test("Buildout sample honors a short Retry-After and bounds long delays", async t => {
  const start = performance.now();
  const request = t.mock.method(globalThis, "fetch", async () => new Response(null, {
    status: 429, headers: { "retry-after": "1" },
  }));
  request.mock.mockImplementationOnce(async () => Response.json({
    inventory: [row(1, true)], meta: { total: 1, limit: 1 },
  }), 1);
  const results = await sampleBuildout("svn", 1);
  assert.equal(results[0].listings.length, 1);
  assert.ok(performance.now() - start >= 990);
  request.mock.mockImplementation(async () => new Response(null, {
    status: 429, headers: { "retry-after": "120" },
  }));
  await assert.rejects(sampleBuildout("svn", 1), /direct GET 429/);
  assert.equal(request.mock.callCount(), 3);
});

test("Buildout retries one settled connect timeout, without retrying unrelated errors", async t => {
  const timeout = new TypeError("fetch failed", { cause: { code: "UND_ERR_CONNECT_TIMEOUT" } });
  const fetch = t.mock.method(globalThis, "fetch", async (): Promise<Response> => {
    throw timeout;
  });
  fetch.mock.mockImplementationOnce(async () => Response.json({
    inventory: [row(1, true)], meta: { total: 1, limit: 1 },
  }), 1);
  const results = await sampleBuildout("svn", 1);
  assert.equal(results[0].listings.length, 1);
  assert.equal(fetch.mock.callCount(), 2);
  await assert.rejects(sampleBuildout("svn", 1), timeout);
  assert.equal(fetch.mock.callCount(), 4);
  fetch.mock.mockImplementation(async () => { throw new TypeError("fetch failed"); });
  await assert.rejects(sampleBuildout("svn", 1), /fetch failed/);
  assert.equal(fetch.mock.callCount(), 5);
});

test("a connect timeout does not consume the initial 429 backoff", async t => {
  const jitter = process.env.BUILDOUT_PAGE_JITTER_MS;
  delete process.env.BUILDOUT_PAGE_JITTER_MS;
  t.after(() => {
    if (jitter !== undefined) process.env.BUILDOUT_PAGE_JITTER_MS = jitter;
  });
  let now = 0;
  t.mock.method(performance, "now", () => now);
  const request = t.mock.method(globalThis, "fetch", async (): Promise<Response> => {
    return Response.json({ inventory: [row(1, true)], meta: { total: 1, limit: 1 } });
  });
  request.mock.mockImplementationOnce(async () => {
    now = 10_000;
    throw new TypeError("fetch failed", { cause: { code: "UND_ERR_CONNECT_TIMEOUT" } });
  }, 0);
  request.mock.mockImplementationOnce(async () => new Response(null, { status: 429 }), 1);
  t.mock.method(globalThis, "setTimeout", (resolve: () => void, ms: number) =>
    setImmediate(() => { now += ms; resolve(); }));
  t.mock.method(globalThis, "clearTimeout", clearImmediate);
  await sampleBuildout("svn", 1);
  assert.equal(now, 13_000);
  assert.equal(request.mock.callCount(), 3);
});
