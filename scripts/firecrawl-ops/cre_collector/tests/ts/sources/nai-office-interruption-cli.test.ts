import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = fileURLToPath(new URL("../../../", import.meta.url));
const sourceModule = new URL("../../../sources/nai-global.ts", import.meta.url).href;

function collect(t: TestContext, outcome: "connection" | "http" | "complete" | "oversized"
  | "timeout-once" | "timeout-exhausted" | "timeout-exhausted-body" | "timeout-body"
  | "timeout-late" | "timeout-closed" | "timeout-body-reject" | "timeout-peer" | "timeout-large"
  | "timeout-unsettled" | "timeout-body-unsettled" | "timeout-slowdown", options: {
  output?: boolean; both?: boolean; parallel?: boolean; mixed?: boolean; capped?: boolean; monitor?: boolean;
} = {}) {
  const { output = true, both = false, parallel = false, mixed = false, capped = false, monitor = false } = options;
  const fixture = mkdtempSync(join(tmpdir(), "nai-rejected-office-"));
  t.after(() => rmSync(fixture, { recursive: true, force: true }));
  const loader = join(fixture, "fixture.mjs");
  const attempted = join(fixture, "attempted.json");
  const lifecycle = join(fixture, "lifecycle.json");
  const artifact = join(fixture, "output.json");
  writeFileSync(loader, `
import { writeFileSync } from "node:fs";
import { NAI_WIDGET_URL, NAI_SOURCE_IDS, NAI_PUBLIC_POST_URL } from ${JSON.stringify(sourceModule)};
const config = new URL("/_next/static/chunks/synthetic.js", NAI_WIDGET_URL).href;
const attempts = [];
const lifecycle = [];
process.on("exit", () => {
  writeFileSync(${JSON.stringify(attempted)}, JSON.stringify(attempts));
  writeFileSync(${JSON.stringify(lifecycle)}, JSON.stringify(lifecycle));
});
const mode = ${JSON.stringify(outcome)};
// Exercise the production deadline without a five-second delay per fixture.
const originalTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => originalTimeout(fn, ms === 5000 ? 20 : ms, ...args);
const parallel = ${JSON.stringify(parallel)};
const mixed = ${JSON.stringify(mixed)};
let finishFirstBatch;
const sale = (title, id = 8001) => ({
  id, title, listingStatus: "FOR_SALE_ON_MARKET", contentType: { id: 4 },
  source: { name: "Synthetic office", id: 1200 }
});
const lease = { ...sale("Synthetic lease sibling", 8002), contentType: { id: 10 } };
const aliased = (title, id, slug) => ({ ...sale(title, id), urlOriginal: "https://office.example/" + slug });
const completePage = [
  sale("Synthetic second source witness"),
  ...Array.from({length: 99}, (_, index) => ({ ...sale("Not on market", 10000 + index), listingStatus: "OFF_MARKET" })),
];
globalThis.fetch = async (input, init) => {
  if (String(input) === NAI_WIDGET_URL) return new Response('<script src="' + config + '"></script>');
  if (String(input) === config) {
    const offices = NAI_SOURCE_IDS.map((id, i) => '{id:' + id + ',name:"' + (i === 0 ? "NAI Global" : "NAI Test Office " + i) + '",country:"United States"}');
    return new Response('self.webpackChunk_N_E.push([[651],{4373:()=>{let a=[' + offices.join(",") + '],o=[];}}]);');
  }
  if (mixed && new URL(String(input)).hostname === "search.savills.com") {
    const property = {
      ExternalPropertyID: "US-SYNTHETIC-PEER", ExternalPropertyIDFormatted: "us-synthetic-peer",
      IsCommercial: true, AddressLine1: "100 Main Street", AddressLine2: "Dallas, TX 75201",
      PropertyTypes: [{ Caption: "Office" }],
    };
    const initialReduxState = {
      listPage: { currentPage: 1, pageMap: { "1": { paging: { total: 0, totalItems: 1 }, metaData: { NextUrl: null } } } },
      properties: { "US-SYNTHETIC-PEER": property },
    };
    return new Response('<script id="__NEXT_DATA__" type="application/json">' +
      JSON.stringify({ props: { initialReduxState } }) + '</script>', {
        headers: { "content-type": "text/html" },
      });
  }
  if (String(input) !== NAI_PUBLIC_POST_URL) throw new Error("unexpected fixture operation");
  const { operationName, variables } = JSON.parse(init.body);
  if (operationName !== "GET_LISTINGS_PUBLIC_POSTS") throw new Error("unexpected fixture operation name");
  const { offset, filter, limit } = variables;
  const batch = NAI_SOURCE_IDS.indexOf(filter.sourcesIds[0]) / 40 + 1;
  attempts.push([batch, offset]);
  if (mode === "complete") {
    if (batch === 1) return Response.json({ data: { publicPosts: [
      lease, aliased("Synthetic first source witness", 8001, "initial?tracking=private")
    ] } });
    if (batch === 2) return Response.json({ data: { publicPosts: [
      {
        ...aliased("Synthetic second source witness", 8001, offset === 0 ? "competing" : "replayed"),
        listingStatus: offset === 0 ? "FOR_SALE_ON_MARKET" : "OFF_MARKET",
      },
      aliased("Synthetic distinct post", 8003, "competing"),
      ...Array.from({length: limit - 2}, (_, index) => ({
        ...sale("Not on market", 10000 + index), listingStatus: "OFF_MARKET"
      })),
    ] } });
    if (batch === 3) return Response.json({ data: { publicPosts: [] } });
    throw new Error("unexpected office request");
  }
  if (mode === "oversized") {
    const publicPosts = batch === 1 && offset < 10200 ? [
      ...Array.from({length: limit - 1}, (_, index) => sale("Synthetic repeated post", index + 1)),
      { ...sale("Not on market", 10000 + offset), listingStatus: "OFF_MARKET" },
    ] : [];
    return Response.json({ data: { publicPosts } });
  }
  if (batch === 1 && offset === 0) {
    const reply = () => Response.json({ data: { publicPosts: [sale("Synthetic first source witness"), lease] } });
    if (parallel) return new Promise(resolve => { finishFirstBatch = () => resolve(mode === "timeout-peer" ? Response.json({}, {status: 503}) : reply()); });
    return reply();
  }
  if (batch === 2 && offset === 0) return Response.json({ data: { publicPosts: completePage } });
  if (batch === 2 && offset === 100) {
    const current = attempts.filter(([b,o]) => b === 2 && o === 100).length;
    lifecycle.push({ event: "start", at: performance.now(), body: init.body });
    if (mode.startsWith("timeout-") && current <= (mode.startsWith("timeout-exhausted") ? 2 : 1)) {
      if (parallel) setImmediate(finishFirstBatch);
      if (mode === "timeout-unsettled" || mode === "timeout-peer") return new Promise(() => {});
      if (mode === "timeout-large") return new Response(new Uint8Array(16 * 1024 ** 2 + 1));
      if (mode === "timeout-late") {
        return new Promise(resolve => init.signal.addEventListener("abort", () => {
          setImmediate(() => resolve(new Response(new ReadableStream({
            cancel() { lifecycle.push({event: "settled", at: performance.now()}); }
          }))));
        }, { once: true }));
      }
      if (mode === "timeout-closed") {
        return new Response(new ReadableStream({
          start(controller) {
            init.signal.addEventListener("abort", () => {
              lifecycle.push({event: "settled", at: performance.now()});
              controller.error(init.signal.reason);
            }, { once: true });
          }
        }));
      }
      if (mode.includes("body") || mode === "timeout-slowdown") {
        return new Response(new ReadableStream({
          cancel() {
            if (mode === "timeout-body-reject") throw new Error("cancel refused");
            if (mode === "timeout-body-unsettled") return new Promise(() => {});
            lifecycle.push({ event: "settled", at: performance.now() });
          }
        }), { status: mode === "timeout-slowdown" ? 429 : 200 });
      }
      return new Promise((_, reject) => init.signal.addEventListener("abort", () => {
        lifecycle.push({ event: "settled", at: performance.now() });
        reject(init.signal.reason);
      }, { once: true }));
    }
    if (mode.startsWith("timeout-")) return Response.json({ data: { publicPosts: [] } });
    if (current === 1 && mode === "connection") {
      if (parallel) setImmediate(finishFirstBatch);
      throw new TypeError("fetch failed", { cause: Object.assign(new Error("SYNTHETIC_PRIVATE_TRANSPORT_MESSAGE"), { code: "ECONNRESET" }) });
    }
    if (current === 1) return Response.json({}, { status: 429 });
    return Response.json({ data: { publicPosts: [] } });
  }
  if (batch === 3 && offset === 0) return Response.json({ data: { publicPosts: [] } });
  throw new Error("unexpected office request");
};
`);
  const argv = ["--import", "tsx", "--import", pathToFileURL(loader).href, "collect.ts", "--source",
    mixed ? "nai-global,savills" : "nai-global", "--transaction", both ? "both" : "sale", "--max-items", capped ? "1" : "0"];
  if (mixed) writeFileSync(artifact, "existing caller output");
  if (monitor) argv.push("--monitor");
  if (output) argv.push("--out", artifact);
  const child = spawnSync(process.execPath, argv, {
    cwd: root, timeout: 15_000, encoding: "utf8",
    env: {
      ...process.env, CRE_REFRESH_GENERATION: "nai-interruption-fixture", CRE_REQUIRE_FRESH_DETAILS: "1",
      CRE_REFRESH_STARTED_AT: new Date().toISOString(), NAI_ENUMERATION_CONCURRENCY: parallel ? "2" : "1",
      NAI_PAGE_SIZE: "100", NAI_SOURCE_BATCH_SIZE: "40", CRE_NAI_NATIVE_CAPTURE_DIR: "",
      NAI_GRAPHQL_TIMEOUT_MS: "5000",
    },
  });
  assert.ifError(child.error);
  assert.equal(child.stdout, "");
  assert.doesNotMatch(child.stderr, /Synthetic (?:first|second) source witness|SYNTHETIC_PRIVATE_TRANSPORT_MESSAGE/);
  return { child, artifact, operations: JSON.parse(readFileSync(attempted, "utf8")),
    lifecycle: JSON.parse(readFileSync(lifecycle, "utf8")) };
}

for (const mode of ["timeout-once", "timeout-body", "timeout-late", "timeout-closed"] as const) {
  test(`NAI retries one settled ${mode} page after a delay with the identical read-only request`, t => {
    const { child, artifact, operations, lifecycle } = collect(t, mode);
    assert.equal(child.status, 0, child.stderr);
    assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100], [2, 100], [3, 0]]);
    assert.deepEqual(lifecycle.map(({ event }: any) => event), ["start", "settled", "start"]);
    assert.ok(lifecycle[2].at - lifecycle[1].at >= 950, "retry waits after actual response settlement");
    assert.equal(lifecycle[0].body, lifecycle[2].body);
    const output = JSON.parse(readFileSync(artifact, "utf8"));
    assert.equal(output.sources[0].error, undefined);
    assert.deepEqual(output.listings.map(({ id }: any) => id), ["infabode:8001"]);
  });
}

for (const mode of ["timeout-exhausted", "timeout-exhausted-body"] as const) {
  test(`NAI ${mode} drains in-flight peers and retains truthful incomplete office evidence`, t => {
    const { child, artifact, operations } = collect(t, mode, { parallel: true });
    assert.equal(child.status, 1, child.stderr);
    assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100], [3, 0], [2, 100]]);
    const output = JSON.parse(readFileSync(artifact, "utf8"));
    assert.deepEqual(output.listings, []);
    const [source] = output.sources;
    assert.match(source.error, /office page timed out after settled cleanup in office batch 2 at offset 100/);
    const [receipt] = source.retainedObservations;
    assert.equal(receipt.failures.length, 1);
    assert.deepEqual(receipt.failures[0], {
      officeBatch: 2, offset: 100, observedAt: receipt.failures[0].observedAt,
      causeCode: "ETIMEDOUT", httpStatus: mode === "timeout-exhausted-body" ? 200 : null,
      failureKind: "settled_timeout", attempts: 2,
    });
    assert.deepEqual(receipt.batches.slice(0, 2).map(({ officeBatch, completed, posts }: any) =>
      [officeBatch, completed, posts.map(({ publicPost }: any) => publicPost.id)]),
    [[1, true, [8001]], [2, false, [8001]]]);
  });
}

test("NAI never retries a timed-out slowdown response and unknown fetch cleanup stops both transactions", t => {
  const large = collect(t, "timeout-large");
  assert.equal(large.child.status, 1, large.child.stderr);
  assert.deepEqual(large.operations, [[1, 0], [2, 0], [2, 100]]);
  assert.throws(() => statSync(large.artifact), { code: "ENOENT" });
  const denied = collect(t, "timeout-slowdown");
  assert.equal(denied.child.status, 1, denied.child.stderr);
  assert.deepEqual(denied.operations, [[1, 0], [2, 0], [2, 100]]);
  assert.throws(() => statSync(denied.artifact), { code: "ENOENT" });
  for (const mode of ["timeout-unsettled", "timeout-body-unsettled", "timeout-body-reject", "timeout-peer"] as const) {
    const unknown = collect(t, mode, { both: true, parallel: mode === "timeout-peer" });
    assert.equal(unknown.child.status, 105, unknown.child.stderr);
    assert.deepEqual(unknown.operations, [[1, 0], [2, 0], [2, 100]]);
    assert.deepEqual(unknown.lifecycle.map(({ event }: any) => event), ["start"]);
  }
  const monitor = collect(t, "timeout-once", { monitor: true });
  assert.equal(monitor.child.status, 0, monitor.child.stderr);
  assert.deepEqual(monitor.operations, [[1, 0], [2, 0], [2, 100]]);
  const monitored = JSON.parse(readFileSync(monitor.artifact, "utf8"));
  assert.equal(monitored.runMeta.mode, "monitor");
  assert.deepEqual(monitored.listings, []);
  assert.match(monitored.sources[0].error, /timed out/);
  assert.equal(monitored.sources[0].retainedObservations, undefined);
});

test("NAI settled timeout exhaustion preserves the other tenure without admitting the failed pass", t => {
  const { child, artifact, operations } = collect(t, "timeout-exhausted", { both: true });
  assert.equal(child.status, 0, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100], [2, 100], [2, 100], [3, 0]]);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.ok(output.sources[0].error);
  assert.equal(output.sources[0].retainedObservations[0].failures[0].attempts, 2);
  assert.equal(output.sources[1].error, undefined);
  assert.deepEqual(output.listings.map(({ transactionMode }: any) => transactionMode), ["lease"]);
});

test("NAI retains both repeated post occurrences from successful office pages in private rejected output", t => {
  const { child, artifact, operations } = collect(t, "connection");
  assert.equal(child.status, 1, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100]]);
  if (process.platform !== "win32") assert.equal(statSync(artifact).mode & 0o777, 0o600);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.deepEqual(output.listings, []);
  const [sale] = output.sources;
  assert.match(sale.error, /before a response in office batch 2 at offset 100/);
  const [receipt] = sale.retainedObservations;
  assert.equal(receipt.schema, "nai-global-office-interruption-v1");
  assert.equal(receipt.generationId, "nai-interruption-fixture");
  assert.equal(receipt.requestedTransaction, "sale");
  assert.equal(receipt.officeBatchCount, 3);
  assert.equal(receipt.failures.length, 1);
  assert.equal(receipt.failures[0].officeBatch, 2);
  assert.equal(receipt.failures[0].offset, 100);
  assert.equal(receipt.failures[0].causeCode, "ECONNRESET");
  assert.equal(receipt.failures[0].httpStatus, null);
  assert.ok(Date.parse(receipt.failures[0].observedAt));
  assert.deepEqual(receipt.batches.map(({ officeBatch, completed, enumeratedFeedRows, posts }: any) =>
    [officeBatch, completed, enumeratedFeedRows, posts.map(({ offset, publicPost, observation }: any) =>
      [offset, publicPost.id, publicPost.title, observation.generationId])]),
  [
    [1, true, 2, [[0, 8001, "Synthetic first source witness", "nai-interruption-fixture"]]],
    [2, false, 100, [[0, 8001, "Synthetic second source witness", "nai-interruption-fixture"]]],
  ]);
});

test("NAI drains a successful in-flight peer page and starts no office request after the failure", t => {
  const { child, artifact, operations } = collect(t, "connection", { parallel: true });
  assert.equal(child.status, 1, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100]]);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  const [receipt] = output.sources[0].retainedObservations;
  assert.deepEqual(receipt.batches.map(({ officeBatch, completed, posts }: any) => [officeBatch, completed, posts.length]),
    [[1, true, 1], [2, false, 1]]);
});

test("NAI preserves the other transaction independently while the interrupted transaction stays rejected", t => {
  const { child, artifact, operations } = collect(t, "connection", { both: true });
  assert.equal(child.status, 0, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100], [2, 100], [3, 0]]);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.equal(output.sources[0].transaction, "sale");
  assert.ok(output.sources[0].error);
  assert.equal(output.sources[0].retainedObservations.length, 1);
  assert.equal(output.sources[1].transaction, "lease");
  assert.equal(output.listings.length, 1);
  assert.equal(output.listings[0].transactionMode, "lease");
});

test("NAI HTTP denial and ordinary stdout keep their existing failure disposition", t => {
  const denied = collect(t, "http");
  assert.equal(denied.child.status, 1);
  assert.match(denied.child.stderr, /HTTP 429/);
  assert.deepEqual(denied.operations, [[1, 0], [2, 0], [2, 100]]);
  assert.throws(() => statSync(denied.artifact), { code: "ENOENT" });
  const ordinary = collect(t, "connection", { output: false });
  assert.equal(ordinary.child.status, 1);
  assert.match(ordinary.child.stderr, /TypeError: fetch failed/);
  assert.deepEqual(ordinary.operations, [[1, 0], [2, 0], [2, 100]]);
});

test("NAI's ordinary mixed-source failure preserves a healthy brokerage and caller output behavior", t => {
  const { child, artifact, operations } = collect(t, "connection", { mixed: true });
  assert.equal(child.status, 0, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100]]);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.deepEqual(output.listings.map(({ sourceKey, id }: any) => [sourceKey, id]), [["savills", "US-SYNTHETIC-PEER"]]);
  assert.deepEqual(output.sources.map(({ sourceKey, listingsCollected }: any) => [sourceKey, listingsCollected]),
    [["nai-global", undefined], ["savills", 1]]);
  const [nai] = output.sources;
  assert.match(nai.error, /TypeError: fetch failed/);
  assert.equal(nai.retainedObservations, undefined);
});


test("NAI private checkpoint retains bounded occurrence witnesses before deduplication", t => {
  const sha256 = (value: string) => createHash("sha256").update(value).digest("hex");
  const { child, artifact, operations } = collect(t, "complete", { both: true });
  assert.equal(child.status, 0, child.stderr);
  assert.deepEqual(operations, [[1, 0], [2, 0], [2, 100], [3, 0]]);
  if (process.platform !== "win32") assert.equal(statSync(artifact).mode & 0o777, 0o600);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.deepEqual(output.listings.map(({ id, transactionMode, feedRow }: any) =>
    [id, transactionMode, feedRow.urlOriginal]), [
    ["infabode:8001", "sale", "https://office.example/initial?tracking=private"],
    ["infabode:8003", "sale", "https://office.example/competing"],
    ["infabode:8002", "lease", undefined],
  ]);
  const [sale, lease] = output.sources;
  assert.equal(sale.truncated, true);
  assert.equal(sale.listingsCollected, 2);
  assert.equal(output.runMeta.evidenceOnly, undefined);
  const [receipt] = sale.retainedObservations;
  assert.equal(receipt.schema, "nai-global-post-occurrences-v1");
  assert.equal(receipt.generationId, "nai-interruption-fixture");
  assert.equal(receipt.requestedTransaction, "sale");
  assert.equal(receipt.officeBatchCount, 3);
  assert.equal(receipt.officeBatchSize, 40);
  assert.equal(receipt.pageSize, 100);
  assert.equal(receipt.observedCount, 5);
  assert.equal(receipt.omittedCount, 0);
  assert.deepEqual(receipt.occurrences
    .map(({ nativeId, officeBatch, offset, position, repeatedPage, eligibleForTransaction, urlOriginalSha256 }: any) =>
      [nativeId, officeBatch, offset, position, repeatedPage, eligibleForTransaction, urlOriginalSha256]), [
    ["8001", 1, 0, 1, false, true, sha256("https://office.example/initial?tracking=private")],
    ["8001", 2, 0, 0, false, true, sha256("https://office.example/competing")],
    ["8003", 2, 0, 1, false, true, sha256("https://office.example/competing")],
    ["8001", 2, 100, 0, true, false, sha256("https://office.example/replayed")],
    ["8003", 2, 100, 1, true, true, sha256("https://office.example/competing")],
  ]);
  assert.equal(new Set(receipt.occurrences
    .filter(({ nativeId }: any) => nativeId === "8001")
    .map(({ postSha256 }: any) => postSha256)).size, 3);
  for (const item of receipt.occurrences) {
    assert.equal(item.providerOfficeId, "1200");
    assert.ok(Date.parse(item.observedAt));
  }
  assert.doesNotMatch(JSON.stringify(receipt), /tracking=private|Synthetic first source witness|OFF_MARKET/);
  assert.equal(lease.retainedObservations[0].requestedTransaction, "lease");
  assert.deepEqual(lease.retainedObservations[0].occurrences.map(({ nativeId }: any) => nativeId), ["8002"]);
});

test("bounded NAI probes do not claim checkpoint occurrence retention", t => {
  const { child, artifact } = collect(t, "complete", { capped: true });
  assert.equal(child.status, 0, child.stderr);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  assert.equal(output.sources[0].retainedObservations, undefined);
  assert.equal(output.listings.length, 1);
});


test("NAI successful-artifact witness cap reports omitted occurrences without dropping listings", t => {
  const { child, artifact } = collect(t, "oversized");
  assert.equal(child.status, 0, child.stderr);
  const output = JSON.parse(readFileSync(artifact, "utf8"));
  const [source] = output.sources;
  const [receipt] = source.retainedObservations;
  assert.equal(source.truncated, true);
  assert.equal(output.listings.length, 99);
  assert.equal(receipt.observedCount, 10098);
  assert.equal(source.retainedObservations.flatMap((item: any) => item.occurrences).length, 10000);
  assert.deepEqual(source.retainedObservations.map((item: any) => item.part), [1, 2, 3, 4, 5]);
  for (const item of source.retainedObservations) {
    assert.equal(item.parts, 5);
    assert.ok(Buffer.byteLength(JSON.stringify(item)) < 3.5 * 1024 * 1024);
  }
  assert.equal(receipt.omittedCount, 98);
});
