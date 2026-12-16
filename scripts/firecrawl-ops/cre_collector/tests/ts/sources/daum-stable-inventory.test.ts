import "../../fixtures/daum-offline-deny.mjs";
import test, { type TestContext } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { DaumPoliteTransport, parseDaumSearchPage, srcDaumCommercial } from "../../../sources/daum-commercial.js";
import { daumStableInventory } from "../../../sources/pure/daum-stable-inventory.js";
import { daumPageUrl } from "../../../sources/pure/daum-identity.js";
import { observationNow } from "../../../lib/observation-clock.js";
import { RetainedSourceError } from "../../../lib/source-observations.js";
import { ProviderDeferred, providerOutcome } from "../../../lib/provider-outcome.js";
import { daumProofDetail, daumProofPage } from "../../fixtures/daum-proof-pages.js";

const context = { generationId: "stable-test", generationStartedAt: "2026-12-15T12:00:00.000Z" };
const observedAt = "2026-12-15T12:01:00.000Z";
const url = (id: number) => `https://daumcommercial.com/property/Synthetic-${id}/`;
const pageHtml = (page: number, duplicate = true, total = 120) =>
  daumProofPage(total, page, true).replaceAll(duplicate && page === 2 ? `Synthetic-${total - 1}` : "NO_MATCH", "Synthetic-0");

function witnesses(total = 120): any[] {
  return [1, 2, 3].map(pass => ({
    schema: "daum-rejected-duplicate-inventory-pass-v2", sourceKey: "daum-commercial", ...context,
    pass, wholeSourceCoverage: false,
    duplicate: { url: url(0), first: { page: 1, row: 1 }, repeat: { page: 2, row: total - 90 } },
    pages: [1, 2].map(page => {
      const html = pageHtml(page, true, total), parsed = parseDaumSearchPage(html);
      return { page, endpoint: daumPageUrl(page), method: "POST",
        observedAt: `2026-12-15T12:00:${String((pass - 1) * 2 + page).padStart(2, "0")}.000Z`,
        responseTextSha256: createHash("sha256").update(html).digest("hex"),
        reportedTotal: total, reportedPages: 2,
        members: parsed.rows.map(row => [row.url, row.tenure, row.tenureText]), inventory: parsed.rows };
    }),
  }));
}

test("stable intersection excludes every repeated URL and exact-card drift while preserving full witnesses", () => {
  const evidence = witnesses();
  evidence[1].pages[0].inventory[7].city = "Different city";
  const stable = daumStableInventory(evidence, context, observedAt);
  assert.ok(stable);
  assert.equal(stable.total, 120);
  assert.equal(stable.rows.length, 117);
  assert.deepEqual(stable.stableInventory, { schema: "daum-stable-cards-v1", wholeSourceCoverage: false,
    excludedUrls: [url(0), url(7)].sort() });
  assert.deepEqual(stable.passes, evidence.map(pass => ({ index: pass.pass, total: 120, pages: pass.pages })));
  assert.ok(stable.rows.every(card => card.url !== url(0) && card.url !== url(7)));
  stable.passes[0].pages[0].inventory[0].title = "changed copy";
  assert.notEqual(evidence[0].pages[0].inventory[0].title, "changed copy");
});

test("stable intersection permits order drift without borrowing missing or repeated cards", () => {
  const evidence = witnesses();
  for (const key of ["inventory", "members"]) {
    const rows = evidence[1].pages[0][key];
    [rows[1], rows[2]] = [rows[2], rows[1]];
  }
  assert.equal(daumStableInventory(evidence, context, observedAt)?.rows.length, 118);
});

for (const fault of ["two-passes", "four-passes", "schema", "generation", "nonconsecutive", "omitted",
  "missing-slot", "wrong-total", "wrong-endpoint", "bad-hash", "clock", "member", "same-page-repeat",
  "wrong-duplicate", "malformed-card", "below-minimum"] as const) {
  test(`stable intersection refuses ${fault}`, () => {
    const evidence = witnesses(fault === "below-minimum" ? 101 : 120);
    const page = evidence[1].pages[0];
    if (fault === "two-passes") evidence.pop();
    if (fault === "four-passes") evidence.push(structuredClone(evidence[2]));
    if (fault === "schema") evidence[1].schema = "daum-unreconciled-inventory-pass-v1";
    if (fault === "generation") evidence[1].generationId = "other";
    if (fault === "nonconsecutive") evidence[1].pass = 4;
    if (fault === "omitted") { delete page.inventory; page.omittedInventory = 90; }
    if (fault === "missing-slot") { page.inventory.pop(); page.members.pop(); }
    if (fault === "wrong-total") page.reportedTotal++;
    if (fault === "wrong-endpoint") page.endpoint = daumPageUrl(2);
    if (fault === "bad-hash") page.responseTextSha256 = "not-a-hash";
    if (fault === "clock") page.observedAt = context.generationStartedAt;
    if (fault === "member") page.members[0][1] = "lease";
    if (fault === "same-page-repeat") {
      page.inventory[1] = structuredClone(page.inventory[0]); page.members[1] = [...page.members[0]];
    }
    if (fault === "wrong-duplicate") evidence[1].duplicate.repeat.row--;
    if (fault === "malformed-card") page.inventory[1].brokerNames = null;
    assert.equal(daumStableInventory(evidence, context, observedAt), null);
  });
}

function offline(t: TestContext, policy = "stable-cards-v3", duplicate = true) {
  const saved = { ...process.env };
  t.after(() => {
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
  });
  Object.assign(process.env, { CRE_REQUIRE_FRESH_DETAILS: "1", CRE_REFRESH_GENERATION: t.name,
    CRE_REFRESH_STARTED_AT: observationNow(), DAUM_VERIFIED_SUBSET: "1", DAUM_SUBSET_POLICY: policy });
  const state = { posts: 0, gets: [] as number[], detail: (id: number) => daumProofDetail(id, true) };
  t.mock.method(DaumPoliteTransport.prototype, "post", async (endpoint: string) => {
    const page = state.posts++ % 2 + 1;
    assert.equal(endpoint, daumPageUrl(page));
    return pageHtml(page, duplicate);
  });
  t.mock.method(DaumPoliteTransport.prototype, "get", async (endpoint: string) => {
    const match = endpoint.match(/^https:\/\/daumcommercial[.]com\/property\/Synthetic-(\d+)\/$/);
    assert.ok(match);
    const id = Number(match[1]); state.gets.push(id);
    return state.detail(id);
  });
  return state;
}

test("opt-in fallback shares one incomplete V2 cohort across transactions and is always truncated", async t => {
  const state = offline(t);
  const sale = await srcDaumCommercial("sale", Infinity, false, true);
  const lease = await srcDaumCommercial("lease", Infinity, false, true);
  const proof = sale.currentInventoryProof;
  assert.equal(proof?.schema, "daum-verified-subset-v2");
  if (proof?.schema !== "daum-verified-subset-v2") throw Error("missing V2 proof");
  assert.equal(proof.subsetPolicy, "tenure-and-empty-title-v2");
  assert.equal(proof.total, 120); assert.equal(proof.cohort.length, 118);
  assert.equal(proof.passes.length, 3); assert.equal(proof.held.length, 0);
  assert.equal(proof.stableInventory?.wholeSourceCoverage, false);
  assert.deepEqual(proof.stableInventory?.excludedUrls, [url(0)]);
  assert.deepEqual(lease.currentInventoryProof, { ...proof, transaction: "lease" });
  assert.equal(state.posts, 6); assert.deepEqual(state.gets, Array.from({ length: 118 }, (_, index) => index + 1));
  assert.equal(sale.listings.length, 118); assert.equal(lease.listings.length, 0);
  assert.equal(sale.truncated, true); assert.equal(lease.truncated, true);
});

test("stable policy with matched normal inventory emits the unchanged V2 proof shape", async t => {
  const state = offline(t, "stable-cards-v3", false);
  const sale = await srcDaumCommercial("sale", Infinity, false, true);
  const proof = sale.currentInventoryProof;
  assert.equal(proof?.schema, "daum-verified-subset-v2");
  if (proof?.schema !== "daum-verified-subset-v2") throw Error("missing V2 proof");
  assert.equal("stableInventory" in proof, false); assert.equal(proof.passes.length, 2);
  assert.equal(proof.total, 120); assert.equal(proof.cohort.length, 120);
  assert.equal(sale.truncated, false); assert.equal(state.posts, 4);
  assert.ok(proof.passes.every(pass => pass.pages.every(page => !("inventory" in page))));
});

test("stable inventory keeps existing V2 empty-title detail holds", async t => {
  const state = offline(t);
  state.detail = id => daumProofDetail(id, true).replace(
    id === 7 ? 'class="title-property">Synthetic 7<' : "NO_MATCH", 'class="title-property"><');
  const sale = await srcDaumCommercial("sale", Infinity, false, true);
  const proof = sale.currentInventoryProof;
  if (proof?.schema !== "daum-verified-subset-v2") throw Error("missing V2 proof");
  assert.deepEqual(proof.held, [["50007", "empty_required_property_title"]]);
  assert.equal(sale.listings.length, 117); assert.equal(sale.truncated, true);
});

for (const fault of ["parse", "transport", "native-collision"] as const) {
  test(`stable detail ${fault} keeps inventory evidence and shares rejection`, async t => {
    const state = offline(t);
    state.detail = id => {
      if (fault === "transport") throw Error("synthetic settled transport error");
      const html = daumProofDetail(id, true);
      return fault === "parse" ? html.replace('rel="shortlink"', 'rel="not-shortlink"')
        : html.replace(/\?p=\d+/, "?p=50001");
    };
    let failure: RetainedSourceError | undefined;
    await assert.rejects(srcDaumCommercial("sale", Infinity, false, true), error => {
      assert.ok(error instanceof RetainedSourceError); failure = error;
      assert.equal(error.retainedObservations.length, 3);
      return true;
    });
    const gets = state.gets.length;
    await assert.rejects(srcDaumCommercial("lease", Infinity, false, true), error => error === failure);
    assert.equal(state.posts, 6); assert.equal(state.gets.length, gets);
  });
}

test("existing V2 policy still refuses duplicate passes before any detail", async t => {
  const state = offline(t, "tenure-and-empty-title-v2");
  await assert.rejects(srcDaumCommercial("sale", Infinity, false, true), RetainedSourceError);
  assert.equal(state.posts, 6); assert.equal(state.gets.length, 0);
});

test("a settled provider stop after duplicate passes never starts stable detail acquisition", async t => {
  const state = offline(t);
  t.mock.method(DaumPoliteTransport.prototype, "post", async (endpoint: string) => {
    if (state.posts === 4) throw new ProviderDeferred("synthetic publisher stop");
    const page = state.posts++ % 2 + 1;
    assert.equal(endpoint, daumPageUrl(page));
    return pageHtml(page);
  });
  await assert.rejects(srcDaumCommercial("sale", Infinity, false, true), error =>
    providerOutcome(error) instanceof ProviderDeferred);
  assert.equal(state.gets.length, 0);
});

test("stable policy requires explicit subset permission", async t => {
  const state = offline(t);
  delete process.env.DAUM_VERIFIED_SUBSET;
  await assert.rejects(srcDaumCommercial("sale", Infinity, false, true), /explicit subset permission/);
  assert.equal(state.posts, 0); assert.equal(state.gets.length, 0);
});

test("stable policy refuses before acquisition without private singleton output", async t => {
  const state = offline(t);
  await assert.rejects(srcDaumCommercial("sale", Infinity, false), /private singleton output/);
  assert.equal(state.posts, 0); assert.equal(state.gets.length, 0);
});
