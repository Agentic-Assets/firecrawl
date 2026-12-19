import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { setImmediate } from "node:timers/promises";
import { createPerformanceRecorder, resetPerformanceRecorderForTests, setPerformanceRecorderForTests } from "../../../lib/performance.js";
import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { RetainedSourceError } from "../../../lib/source-observations.js";

process.argv = [process.argv[0]!, process.argv[1]!];
const { FOUNDRY_REQUEST_INTERVAL_MS } = await import("../../../lib/config.js");
const { foundryRun, parseFoundryCommercialDetail, srcFoundryCommercial } = await import("../../../sources/foundry-commercial.js");

// Entirely synthetic parser/transport fixtures; no historical Foundry body is recreated.
const host = "https://www.foundrycommercial.com";
const detailUrl = (slug: string) => `${host}/property/${slug}/`;
function page(slug: string, id: string, notes: string[]): string {
  const url = detailUrl(slug);
  return `<html><head><link rel="canonical" href="${url}">
    <link rel="shortlink" href="${host}/?p=${id}">
    <script type="application/ld+json">${JSON.stringify({
      "@type": "RealEstateListing", url, name: `Synthetic ${slug}`,
      mainEntity: { additionalType: "Office", floorSize: { value: 4000 } },
    })}</script></head><body class="postid-${id}"><h1>Synthetic ${slug}</h1>
    <ul class="property-notes">${notes.map((note) => `<li>${note}</li>`).join("")}</ul>
    <table><tr><th>Price</th><td>$900,000</td></tr></table></body></html>`;
}
type Observation = {
  id: string; foundryPostId: string; url: string; propertyNotes: string[];
  status: string | null; reason: string; requestedTransaction: "sale" | "lease";
  inventoryObservedAt?: string; detailObservedAt?: string;
};
function held(html: string, slug: string, tx: "sale" | "lease", context = {}) {
  const outcome = parseFoundryCommercialDetail(html, detailUrl(slug), tx, { strict: true, ...context });
  assert.equal(outcome.kind, "held");
  if (outcome.kind !== "held") throw new Error("expected synthetic held outcome");
  // Baseline type intentionally compiles; RED must fail for missing retention, not a new export.
  const observation = (outcome as typeof outcome & { observation?: Observation }).observation;
  assert.ok(observation, "held outcome must retain the parsed observation");
  return { outcome, observation };
}

test("synthetic held unknown status retains all parsed notes, exact association and supplied clocks", () => {
  const notes = ["Temporarily Paused", "Office / Flex", "123 Synthetic Road", "For Lease"];
  const context = { inventoryObservedAt: "2026-10-16T01:00:00Z", detailObservedAt: "2026-10-16T01:01:00Z" };
  const { outcome, observation } = held(page("held", "70001", notes), "held", "sale", context);
  assert.equal(outcome.status, "temporarily paused");
  assert.equal(outcome.reason, "unknown Foundry property status: temporarily paused");
  assert.deepEqual(observation, {
    id: "property/held", foundryPostId: "70001", url: detailUrl("held"), propertyNotes: notes,
    status: outcome.status, reason: outcome.reason, requestedTransaction: "sale", ...context,
  });
  assert.deepEqual(JSON.parse(JSON.stringify(observation)), observation);
  assert.equal("transactionType" in observation, false);
  assert.equal("freshnessProvenance" in observation, false);
  assert.equal("listing" in outcome, false);
});

test("synthetic missing status preserves null and empty notes without invented clocks", () => {
  const { outcome, observation } = held(page("empty", "70002", []), "empty", "lease");
  assert.equal(outcome.status, null);
  assert.equal(outcome.reason, "missing explicit Foundry property status");
  assert.deepEqual(observation, {
    id: "property/empty", foundryPostId: "70002", url: detailUrl("empty"),
    propertyNotes: [], status: null, reason: outcome.reason, requestedTransaction: "lease",
  });
  assert.deepEqual(JSON.parse(JSON.stringify(observation)).propertyNotes, []);
});

test("synthetic unresolved tenure remains held for both request contexts without accepted enrichment", () => {
  for (const tx of ["sale", "lease"] as const) {
    const { outcome, observation } = held(page("ambiguous", "70003", ["Available", "Office"]), "ambiguous", tx, { detailObservedAt: "2026-10-16T01:02:00Z" });
    assert.equal(outcome.reason, "active status available requires a separate explicit transaction token; no explicit sale or lease tenure found");
    assert.equal(observation.requestedTransaction, tx);
    assert.deepEqual(observation.propertyNotes, ["Available", "Office"]);
    assert.equal(observation.status, "available");
    assert.equal("inventoryObservedAt" in observation, false);
    assert.equal("salePriceUsd" in observation, false);
    assert.equal("buildingSizeSqft" in observation, false);
  }
});

test("held native context keeps ordered duplicate facts, scripts and page resources", () => {
  const html = page("context", "70004", ["Paused", "Office"])
    .replace("</body>", `<div class="property-description">Literal description</div>
      <table><tr><th>Rate</th><td>one</td></tr><tr><th>Rate</th><td>two</td></tr><tr><th>Empty</th><td></td></tr></table>
      <script type="application/ld+json">{"@type":"Offer","price":null}</script>
      <a href="/brochure.pdf">Brochure</a><img src="/photo.jpg" alt="Photo"></body>`);
  const outcome = parseFoundryCommercialDetail(html, detailUrl("context"), "sale", {
    strict: true, detailObservedAt: "2026-10-16T01:02:00Z",
  });
  assert.equal(outcome.kind, "held");
  if (outcome.kind !== "held") throw new Error("expected held outcome");
  assert.ok(outcome.pageContext);
  assert.equal(outcome.pageContext.scripts.length, 2);
  assert.equal(outcome.pageContext.scripts[1]!.text, '{"@type":"Offer","price":null}');
  assert.deepEqual(outcome.pageContext.descriptions, ["Literal description"]);
  assert.equal(outcome.pageContext.tables.status, "observed");
  const rows = outcome.pageContext.tables.tables[1]!.rows;
  assert.deepEqual(rows.map((row) => row.cells.map((cell) => cell.rawText)), [["Rate", "one"], ["Rate", "two"], ["Empty", ""]]);
  assert.equal(outcome.pageContext.links[0]!.href, "/brochure.pdf");
  assert.equal(outcome.pageContext.images[0]!.src, "/photo.jpg");
});

test("identity conflicts retain source context while challenge shells do not", () => {
  const html = page("conflict", "70005", ["Paused"]).replace(`href="${detailUrl("conflict")}"`, `href="${detailUrl("other")}"`);
  const conflict = parseFoundryCommercialDetail(html, detailUrl("conflict"), "sale", { strict: true });
  assert.equal(conflict.kind, "rejected");
  if (conflict.kind !== "rejected") throw new Error("expected rejection");
  assert.equal(conflict.pageContext?.schema, "foundry-native-page-context/v1");
  assert.equal(conflict.pageContext?.scripts.length, 1);
  assert.equal(conflict.pageContext?.detailObservedAt, null);
  const shell = parseFoundryCommercialDetail(html.replace("Synthetic conflict</h1>", "Access Denied</h1>"), detailUrl("conflict"), "sale", { strict: true });
  assert.equal(shell.kind, "rejected");
  if (shell.kind !== "rejected") throw new Error("expected rejection");
  assert.equal(shell.pageContext, undefined);
});

test("held outcome on a recognized body challenge omits page context", () => {
  const html = page("held-challenge", "70006", ["Paused"])
    .replace("</body>", "<p>Checking your browser</p></body>");
  const outcome = parseFoundryCommercialDetail(html, detailUrl("held-challenge"), "sale", { strict: true });
  assert.equal(outcome.kind, "held");
  if (outcome.kind !== "held") throw new Error("expected held outcome");
  assert.equal(outcome.pageContext, undefined);
  assert.deepEqual(outcome.observation.propertyNotes, ["Paused"]);
});

function responsesFor(rows: Array<{ slug: string; id: string; notes: string[]; html?: string }>) {
  return new Map([
    [`${host}/sitemap.xml`, `<sitemapindex><sitemap><loc>${host}/property-sitemap.xml</loc></sitemap></sitemapindex>`],
    [`${host}/property-sitemap.xml`, `<urlset>${rows.map(({ slug }) => `<url><loc>${detailUrl(slug)}</loc></url>`).join("")}</urlset>`],
    ...rows.map((row): [string, string] => [detailUrl(row.slug), row.html ?? page(row.slug, row.id, row.notes)]),
  ]);
}
function events(lines: string[]) {
  return lines.filter((line) => line.startsWith("{")).map((line) => JSON.parse(line))
    .filter((event) => event.event === "foundry_held_observation");
}

test("synthetic mixed producer preserves accepted rows, fetches, order and all nonheld dispositions", async (t) => {
  const rows = [
    { slug: "first", id: "71001", notes: ["For Sale"] },
    { slug: "unknown", id: "71002", notes: ["Paused", "Office", "Location"] },
    { slug: "terminal", id: "71003", notes: ["Closed"] },
    { slug: "lease", id: "71004", notes: ["For Lease"] },
    { slug: "ambiguous", id: "71005", notes: ["Available", "Office"] },
    { slug: "challenge", id: "71006", notes: ["Paused"], html: page("challenge", "71006", ["Paused"]).replace("<h1>Synthetic challenge</h1>", "<h1>Access Denied</h1>") },
    { slug: "conflict", id: "71007", notes: ["Paused"], html: page("conflict", "71007", ["Paused"]).replace(`href="${detailUrl("conflict")}"`, `href="${detailUrl("foreign")}"`) },
    { slug: "last", id: "71008", notes: ["For Sale"] },
  ];
  const responses = responsesFor(rows);
  const calls: string[] = [], lines: string[] = [];
  const oldFetch = globalThis.fetch, oldError = console.error;
  t.after(() => { globalThis.fetch = oldFetch; console.error = oldError; });
  globalThis.fetch = async (input) => {
    const url = String(input); calls.push(url);
    assert.ok(responses.has(url), `unexpected synthetic transport URL ${url}`);
    return new Response(responses.get(url), { headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" } });
  };
  console.error = (...args: unknown[]) => { lines.push(args.map(String).join(" ")); };
  const result = await srcFoundryCommercial("sale", Infinity, false);
  assert.equal(result.totalAvailable, rows.length);
  assert.equal(result.truncated, true);
  assert.equal(calls.length, rows.length + 2);
  assert.deepEqual(calls.slice(0, 2), [`${host}/sitemap.xml`, `${host}/property-sitemap.xml`]);
  assert.deepEqual(calls.slice(2).sort(), rows.map(({ slug }) => detailUrl(slug)).sort());
  assert.deepEqual(result.listings.map((row) => row.id), ["property/first", "property/last"]);
  for (const [index, slug] of ["first", "last"].entries()) {
    const actual = result.listings[index]!;
    const expected = parseFoundryCommercialDetail(page(slug, index ? "71008" : "71001", ["For Sale"]), detailUrl(slug), "sale", {
      inventoryObservedAt: actual.inventoryObservedAt, detailObservedAt: actual.detailObservedAt,
    });
    assert.equal(expected.kind, "accepted");
    if (expected.kind === "accepted") assert.deepEqual(actual, expected.listing);
    assert.equal("observation" in actual, false);
  }
  assert.equal(result.note, "2 detail page(s) held for unknown or ambiguous status; 1 detail page(s) belong only to the other transaction; 1 terminal detail page(s) excluded; 2 detail page(s) failed identity or structure validation");
  const retained = events(lines);
  assert.equal(retained.length, 2);
  const sourceObservations = result.retainedObservations as Array<{
    event: string; schema: string; observation?: Observation; pageContext?: { schema: string };
  }>;
  const sourceHeld = sourceObservations.filter((event) => event.event === "foundry_held_observation")
    .map(({ event, schema, observation }) => ({ event, schema, observation: observation! }));
  assert.deepEqual(
    [...sourceHeld].sort((a, b) => a.observation.id.localeCompare(b.observation.id)),
    [...retained].sort((a, b) => a.observation.id.localeCompare(b.observation.id)),
  );
  assert.deepEqual(sourceHeld.map((event) => event.observation.id), ["property/unknown", "property/ambiguous"]);
  assert.equal(sourceObservations.filter((event) => event.event === "foundry_rejected_observation").length, 1);
  assert.ok(sourceObservations.every((event) => event.pageContext?.schema === "foundry-native-page-context/v1"));
  assert.deepEqual(retained.map((event) => event.observation.id).sort(), ["property/ambiguous", "property/unknown"]);
  for (const event of retained) {
    assert.equal(event.schema, "foundry-held-observation-v1");
    const fixture = rows.find((row) => detailUrl(row.slug) === event.observation.url)!;
    assert.deepEqual(event.observation.propertyNotes, fixture.notes);
    assert.equal(event.observation.foundryPostId, fixture.id);
    assert.equal(event.observation.requestedTransaction, "sale");
    assert.ok(event.observation.inventoryObservedAt);
    assert.ok(event.observation.detailObservedAt);
  }
});

test("synthetic completed source has an explicit empty observation carrier when no pages are held", async (t) => {
  const responses = responsesFor([{ slug: "accepted", id: "74001", notes: ["For Sale"] }]);
  const oldFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = oldFetch; });
  globalThis.fetch = async (input) => {
    const url = String(input);
    assert.ok(responses.has(url), `unexpected synthetic transport URL ${url}`);
    return new Response(responses.get(url), { headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" } });
  };
  const result = await srcFoundryCommercial("sale", Infinity, false);
  assert.deepEqual(result.retainedObservations, []);
  assert.deepEqual(result.listings.map((row) => row.id), ["property/accepted"]);
  assert.equal(result.truncated, false);
});

test("synthetic source carrier preserves a held empty-notes observation with null status", async (t) => {
  const responses = responsesFor([{ slug: "empty", id: "74002", notes: [] }]);
  const lines: string[] = [];
  const oldFetch = globalThis.fetch, oldError = console.error;
  t.after(() => { globalThis.fetch = oldFetch; console.error = oldError; });
  globalThis.fetch = async (input) => {
    const url = String(input);
    assert.ok(responses.has(url), `unexpected synthetic transport URL ${url}`);
    return new Response(responses.get(url), { headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" } });
  };
  console.error = (...args: unknown[]) => { lines.push(args.map(String).join(" ")); };
  const result = await srcFoundryCommercial("sale", Infinity, false);
  const retained = events(lines);
  const carrier = result.retainedObservations as Array<{ event: string; schema: string; observation: Observation }>;
  assert.deepEqual(carrier.map(({ event, schema, observation }) => ({ event, schema, observation })), retained);
  assert.equal(retained.length, 1);
  assert.equal(retained[0].observation.status, null);
  assert.deepEqual(retained[0].observation.propertyNotes, []);
  assert.deepEqual(result.listings, []);
  assert.equal(result.truncated, true);
});

test("synthetic completed held event survives a later fatal accepted-ID uniqueness assertion", async (t) => {
  const responses = responsesFor([
    { slug: "held-before-failure", id: "73001", notes: ["Paused", "Office", "Location"] },
    { slug: "duplicate-one", id: "73002", notes: ["For Sale"] },
    { slug: "duplicate-two", id: "73002", notes: ["For Sale"] },
  ]);
  const lines: string[] = [], calls: string[] = [];
  const oldFetch = globalThis.fetch, oldError = console.error;
  t.after(() => { globalThis.fetch = oldFetch; console.error = oldError; });
  globalThis.fetch = async (input) => {
    const url = String(input); calls.push(url);
    assert.ok(responses.has(url), `unexpected synthetic transport URL ${url}`);
    return new Response(responses.get(url), { headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" } });
  };
  console.error = (...args: unknown[]) => { lines.push(args.map(String).join(" ")); };
  await assert.rejects(() => srcFoundryCommercial("sale", Infinity, false), (error: unknown) => {
    assert.ok(error instanceof RetainedSourceError);
    assert.equal(error.name, "Error");
    assert.match(error.message, /duplicate provider ID 73002/);
    assert.ok(error.cause instanceof Error);
    assert.equal(error.cause.message, error.message);
    assert.equal(error.cause.name, error.name);
    assert.equal(JSON.stringify(error), '{"name":"Error"}');
    const observations = error.retainedObservations as Array<{
      event: string; schema: string; reason?: string; observation: { id: string; foundryPostId: string };
    }>;
    assert.deepEqual(observations.map((entry) => entry.schema), [
      "foundry-held-observation-v1", "foundry-identity-conflict-observation-v1", "foundry-identity-conflict-observation-v1",
    ]);
    assert.deepEqual(observations.map((entry) => entry.observation.id), [
      "property/held-before-failure", "property/duplicate-one", "property/duplicate-two",
    ]);
    assert.deepEqual(observations.slice(1).map((entry) => entry.observation.foundryPostId), ["73002", "73002"]);
    assert.ok(observations.slice(1).every((entry) => entry.reason === "source_identity_validation_failed"));
    return true;
  });
  assert.equal(calls.length, 5);
  const retained = events(lines);
  assert.equal(retained.length, 1, "completed held event must precede the fatal uniqueness assertion");
  assert.equal(retained[0].schema, "foundry-held-observation-v1");
  assert.equal(retained[0].observation.id, "property/held-before-failure");
  assert.equal(retained[0].observation.foundryPostId, "73001");
  assert.deepEqual(retained[0].observation.propertyNotes, ["Paused", "Office", "Location"]);
});

test("synthetic real all-held CLI fails after writing an evidence-only artifact", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "foundry-held-cli-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const preload = join(dir, "transport.mjs"), callsPath = join(dir, "calls.jsonl"), out = join(dir, "artifact.json");
  const responses = responsesFor([{ slug: "empty", id: "72001", notes: [] }, { slug: "paused", id: "72002", notes: ["Paused", "Office", "Location"] }]);
  writeFileSync(preload, `
    import { appendFileSync } from "node:fs";
    import net from "node:net";
    import tls from "node:tls";
    import http from "node:http";
    import https from "node:https";
    const deny = () => { throw new Error("NETWORK_DENIED_BY_SYNTHETIC_FIXTURE"); };
    net.Socket.prototype.connect = deny; tls.connect = deny;
    http.request = deny; http.get = deny; https.request = deny; https.get = deny;
    const responses = new Map(${JSON.stringify([...responses])});
    globalThis.fetch = async (input) => {
      const url = String(input);
      if (!responses.has(url)) throw new Error("UNEXPECTED_SYNTHETIC_FETCH");
      appendFileSync(${JSON.stringify(callsPath)}, JSON.stringify(url) + "\\n");
      return new Response(responses.get(url), {headers:{"content-type":url.endsWith(".xml")?"application/xml":"text/html"}});
    };
    console.error("SYNTHETIC_TRANSPORT_INSTALLED");
  `);
  const child = spawnSync(process.execPath, ["--import", "tsx", "--import", pathToFileURL(preload).href, "collect.ts", "--source=foundry-commercial", "--transaction=sale", `--out=${out}`], {
    cwd: fileURLToPath(new URL("../../../", import.meta.url)), encoding: "utf8", timeout: 30_000, maxBuffer: 1024 * 1024,
  });
  assert.ifError(child.error);
  assert.notEqual(child.status, 0);
  assert.match(child.stderr, /SYNTHETIC_TRANSPORT_INSTALLED/);
  assert.doesNotMatch(child.stderr, /NETWORK_DENIED|UNEXPECTED_SYNTHETIC_FETCH/);
  assert.match(child.stderr, /no listings collected from any source/);
  assert.equal(existsSync(out), true);
  const artifact = JSON.parse(readFileSync(out, "utf8"));
  assert.equal(artifact.runMeta.evidenceOnly, true);
  assert.equal(artifact.runMeta.evidencePurpose, "private_unqualified_source_observations");
  assert.deepEqual(artifact.listings, []);
  assert.equal(artifact.totalListings, 0);
  assert.deepEqual(readFileSync(callsPath, "utf8").trim().split("\n").map((line) => JSON.parse(line)).sort(), [...responses.keys()].sort());
  const retained = events(child.stderr.split(/\r?\n/));
  assert.equal(retained.length, 2, "all-held zero-row failure must retain both completed observations");
  assert.deepEqual(
    [...artifact.sources[0].retainedObservations].map(({ event, schema, observation }: { event: string; schema: string; observation: Observation }) => ({ event, schema, observation }))
      .sort((a, b) => a.observation.id.localeCompare(b.observation.id)),
    [...retained].sort((a, b) => a.observation.id.localeCompare(b.observation.id)),
  );
  const empty = retained.find((event) => event.observation.id === "property/empty")!;
  assert.ok(empty);
  assert.equal(empty.observation.status, null);
  assert.deepEqual(empty.observation.propertyNotes, []);
  assert.deepEqual(retained.find((event) => event.observation.id === "property/paused")?.observation.propertyNotes, ["Paused", "Office", "Location"]);
});

function directCounters(t: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), "foundry-metrics-"));
  t.after(() => { resetPerformanceRecorderForTests(); rmSync(directory, { recursive: true, force: true }); });
  const path = join(directory, "snapshot.json");
  const recorder = createPerformanceRecorder({
    path, runId: "2026-12-14T000000Z", commandId: "1".repeat(32),
  });
  assert.ok(recorder);
  setPerformanceRecorderForTests(recorder);
  return () => {
    recorder.flush(true);
    const json = readFileSync(path, "utf8");
    assert.doesNotMatch(json, /foundrycommercial.com|fixture-|private|Paused/);
    return JSON.parse(json).metrics.direct_provider_requests.by_source_transaction_role;
  };
}

const html = (value: string) => new Response(value, { headers: { "content-type": "text/html" } });

test("one uncapped attempt projects both tenures from 845 GETs, retaining clocks, terms and holds", async t => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: Date.now() });
  t.mock.method(performance, "now", () => Date.now());
  const starts: number[] = [];
  const rows = Array.from({ length: 845 }, (_, i) => {
    const notes = [i < 42 ? "For Sale or Lease" : i < 226 ? "For Sale" : i < 580 ? "For Lease" : i < 710 ? "Sold" : "Paused"];
    const slug = `fixture-${i}`, id = String(1001 + i);
    // Avoid the existing 404 challenge-shell sentinel in the synthetic heading.
    const content = page(slug, id, notes).replaceAll(`Synthetic ${slug}`, "Sample café")
      .replace("</table>", "<tr><th>Lease rate</th><td>$27/SF</td></tr></table>");
    return { slug, id, notes, html: content };
  });
  const responses = responsesFor(rows);
  const counters = directCounters(t);
  let calls = 0, bytes = 0, pending = 0, peak = 0;
  const eventsLogged = t.mock.method(console, "error", () => {});
  t.mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
    starts.push(performance.now());
    assert.equal(init.method ?? "GET", "GET");
    if (url.includes("/properties/?")) return html("<html>unknown filter</html>");
    const text = responses.get(url);
    assert.ok(text, url);
    if (url.endsWith(".xml")) return new Response(text);
    calls++;
    bytes += Buffer.byteLength(text);
    peak = Math.max(++pending, peak);
    // Leave the first detail in flight long enough to allow a second start.
    if (calls === 1) await new Promise(resolve => setTimeout(resolve, 2 * FOUNDRY_REQUEST_INTERVAL_MS));
    else await setImmediate();
    pending--;
    return html(text);
  });
  const run = foundryRun(Infinity, false, true);
  const pendingRun = Promise.all([run("sale"), run("lease")]);
  let settled = false;
  void pendingRun.then(() => { settled = true; }, () => { settled = true; });
  for (let i = 0; !settled && i < 6_000; i++) {
    await setImmediate();
    if (!settled) t.mock.timers.tick(500);
  }
  assert.ok(settled);
  const [sale, lease] = await pendingRun;
  assert.ok(starts.every((start, i) => i === 0 || start - starts[i - 1]! >= FOUNDRY_REQUEST_INTERVAL_MS));
  assert.equal(calls, 845);
  assert.equal(peak, 2);
  assert.deepEqual([sale.listings.length, lease.listings.length], [226, 396]);
  assert.equal(new Set([...sale.listings, ...lease.listings].map(row => row.id)).size, 580);
  for (const [tx, result] of [["sale", sale], ["lease", lease]] as const) {
    assert.equal(result.totalAvailable, 845);
    assert.equal(result.truncated, true);
    assert.equal(result.retainedObservations?.length, 135);
    for (const item of result.retainedObservations as {observation: Observation}[]) {
      assert.equal(item.observation.requestedTransaction, tx);
      assert.equal(item.observation.status, "paused");
    }
    for (const row of result.listings) {
      assert.equal(row.salePriceUsd, tx === "sale" ? 900000 : undefined);
      assert.equal(row.leaseRateText, tx === "lease" ? "$27/SF" : undefined);
      assert.equal(row.freshnessProvenance.cacheDisposition, "live");
    }
  }
  for (const [i, row] of sale.listings.slice(0, 42).entries()) {
    for (const field of ["id", "foundryPostId", "inventoryObservedAt", "detailObservedAt", "freshnessProvenance"]) {
      assert.ok(row[field]);
      assert.deepEqual(row[field], lease.listings[i][field]);
    }
  }
  assert.equal(eventsLogged.mock.calls.filter(call => String(call.arguments[0]).includes("foundry_held_observation")).length, 270);
  const detail = counters().find((row: any) => row.role === "detail");
  assert.equal(detail.transaction, "both");
  assert.deepEqual([detail.initial_fetches, detail.retries, detail.responses_received, detail.bodies_measured], [845, 0, 845, 845]);
  assert.equal(detail.payload_method, "http_decoded_body");
  assert.equal(detail.payload_bytes, bytes);
});

test("inventory drift retains evidence, capped and monitor requests stay independent, no cross-attempt reuse", async t => {
  let reads = 0, inventory = 0;
  const responses = responsesFor([{ slug: "test", id: "1", notes: ["For Sale or Lease"] }]);
  t.mock.method(console, "error", () => {});
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.includes("/properties/?")) return html("unknown filter");
    const text = responses.get(url)!;
    if (url.endsWith("/property-sitemap.xml") && ++inventory === 2) {
      return new Response(text.replace("test/", "changed/"));
    }
    if (url.endsWith(".xml")) return new Response(text);
    return html(++reads === 1 ? text : text.replace("For Sale or Lease", "For Lease"));
  });
  const run = foundryRun(Infinity, false, true);
  for (const tx of ["sale", "lease"] as const) await assert.rejects(run(tx), err => {
    assert.ok(err instanceof RetainedSourceError);
    assert.match(err.message, /inventory changed/);
    assert.equal(err.retainedObservations.length, 1);
    return true;
  });
  assert.equal(reads, 1);
  const next = foundryRun(Infinity, false, true);
  assert.equal((await next("sale")).listings.length, 0);
  assert.equal((await next("lease")).listings.length, 1);
  assert.equal(reads, 2);
  for (const invoke of [foundryRun(1, false, true), foundryRun(Infinity, true, true), foundryRun(Infinity, false, false)]) {
    await invoke("sale");
    await invoke("lease");
  }
  assert.equal(reads, 8);
});

test("settled failures remain partial, retries counted once, provider interruption retains both projections", async t => {
  const counters = directCounters(t);
  const responses = responsesFor(["ok", "error"].map((slug, i) => ({ slug, id: String(20+i), notes: ["For Sale or Lease"] })));
  t.mock.method(console, "error", () => {});
  let errors = 0;
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.includes("/properties/?")) return html("unknown filter");
    if (url.endsWith(".xml")) return new Response(responses.get(url));
    if (url.endsWith("/ok/")) return html(responses.get(url)!);
    if (++errors === 1) return new Response(null, { status: 429, headers: { "Retry-After": "0" } });
    return new Response(null, { status: errors === 2 ? 404 : 403 });
  });
  const run = foundryRun(Infinity, false, true);
  for (const tx of ["sale", "lease"] as const) {
    const result = await run(tx);
    assert.equal(result.truncated, true);
    assert.equal(result.listings.length, 1);
    assert.match(result.note!, /failed identity/);
  }
  await assert.rejects(foundryRun(Infinity, false, true)("sale"), error => {
    assert.ok(error instanceof RetainedSourceError);
    assert.match(error.message, /HTTP 403/);
    assert.equal(error.retainedObservations.length, 2);
    return true;
  });
  const detail = counters().find((row: any) => row.role === "detail");
  assert.deepEqual([detail.initial_fetches, detail.retries, detail.responses_received, detail.bodies_measured], [4, 1, 5, 2]);
  assert.deepEqual([detail.refusals.delay, detail.refusals.denial], [1, 1]);
  assert.equal(detail.failed, 3);
  assert.equal(detail.active_locally_awaited, 0);
});

for (const sameTenure of [false, true]) test(
  `duplicate IDs across ${sameTenure ? "same" : "opposite"} tenures keep typed conflict evidence`, async t => {
    const responses = responsesFor([
      { slug: "first", id: "1", notes: ["For Sale"] },
      { slug: "second", id: "1", notes: [sameTenure ? "For Sale" : "For Lease"] },
    ]);
    t.mock.method(console, "error", () => {});
    t.mock.method(globalThis, "fetch", async (url: string) => html(responses.get(url) ?? "unknown filter"));
    const run = foundryRun(Infinity, false, true);
    for (const tx of ["sale", "lease"] as const) {
      await assert.rejects(run(tx), error => {
        assert.ok(error instanceof RetainedSourceError);
        assert.match(error.message, /duplicate provider ID/);
        assert.equal(error.retainedObservations.length, sameTenure ? (tx === "sale" ? 2 : 0) : 1);
        for (const receipt of error.retainedObservations as Record<string, unknown>[]) {
          assert.equal(receipt.event, "foundry_identity_conflict_observation");
          assert.equal(receipt.schema, "foundry-identity-conflict-observation-v1");
          assert.equal(receipt.reason, "source_identity_validation_failed");
          assert.equal(receipt.status, `for ${tx}`);
          assert.equal((receipt.observation as Observation).foundryPostId, "1");
        }
        return true;
      });
    }
  },
);

test("overlapping sitemaps deduplicate identical entries and retain both offers on date conflicts", async t => {
  const rows = responsesFor([{ slug: "test", id: "1", notes: ["For Sale or Lease"] }]);
  const second = `${host}/property-sitemap2.xml`;
  const index = rows.get(`${host}/sitemap.xml`)!.replace("</sitemapindex>",
    `<sitemap><loc>${second}</loc></sitemap></sitemapindex>`);
  let pass = 0, conflictAt = 0, reads = 0;
  t.mock.method(console, "error", () => {});
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url === `${host}/sitemap.xml`) { pass++; return new Response(index); }
    if (url.endsWith(".xml")) {
      const day = url === second && pass === conflictAt ? "02" : "01";
      return new Response(`<urlset><url><loc>${detailUrl("test")}</loc><lastmod>2026-11-${day}</lastmod></url></urlset>`);
    }
    if (url === detailUrl("test")) reads++;
    return html(rows.get(url) ?? "unknown filters");
  });
  for (conflictAt of [0, 1, 2]) {
    pass = reads = 0;
    const run = foundryRun(Infinity, false, true);
    for (const tx of ["sale", "lease"] as const) {
      if (conflictAt === 0) assert.equal((await run(tx)).listings.length, 1);
      else await assert.rejects(run(tx), error => {
        assert.ok(error instanceof RetainedSourceError);
        assert.match(error.message, /conflicting modification dates/);
        assert.equal(error.retainedObservations.length, 1);
        return true;
      });
    }
    assert.equal(reads, 1);
    assert.equal(pass, 2);
  }
});
