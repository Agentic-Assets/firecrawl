import assert from "node:assert/strict";
import test from "node:test";
import { createJev, modelId } from "../index.js";
import { maxReviewRows } from "../limits.generated.js";
import { reviewRents } from "../rent-review.js";

test("fields stay local, including unrecognized quotes and missing periods", async () => {
  const fields = ["$14.00 /SF", "**$16 (Annual)** USD", "$1 SF/month (NNN)", "Contact agent", "$1 - 2 SF/year (Net, Gross)"];
  const result = await reviewRents(fields.map(leaseRateText => ({ leaseRateText })), createJev({ apiKey: "" }));
  assert.equal(result.ok, true);
  assert.equal(result.uniqueExcerpts, 0);
  assert.deepEqual(result.results?.map(r => "explicitPeriod" in r ? r.explicitPeriod : null), [false, true, true, null, true]);
});

test("only unique approved passages leave the process, and a failed decision does not discard peers", async () => {
  const requests: unknown[] = [];
  const run = createJev({ apiKey: "fixture", fetch: async (url, init) => {
    requests.push((await new Request(url, init).json()).stateParts);
    if (requests.length === 1) return Response.json({}, { status: 503 });
    return Response.json({ model: modelId, usage: { inputTokens: 50, outputTokens: 15 }, answers: {
      rentMeaning: { type: "choice", choice: "existingIncome", probabilities: {
        existingIncome: 0.9, askingRent: 0.1, unclear: 0, projected: 0,
      } },
      explicitPeriod: { type: "boolean", probability: 0.9 },
    } });
  } });
  const one = { approvedExcerpt: "Lease is $5 per month" };
  const two = { approvedExcerpt: "Existing tenant pays $500 monthly" };
  const result = await reviewRents([
    one, { ...one, raw: "secret" }, { approvedExcerpt: "https://private.example" },
    one, { leaseRateText: "local" }, two, { approvedExcerpt: " " + two.approvedExcerpt },
  ], run);
  assert.equal(result.ok, false);
  assert.deepEqual(requests, [one, two].map(value => [{ type: "json", value }]));
  assert.deepEqual(result.results?.map(r => r.ok), [false, false, false, false, true, true, true]);
  assert.deepEqual(result.results?.[3], { index: 3, ok: false, duplicateOf: 0 });
  assert.deepEqual(result.results?.[6], { index: 6, ok: true, duplicateOf: 5 });
  assert.doesNotMatch(JSON.stringify(result), /secret|private|tenant/);
  assert.equal((await reviewRents(Array(maxReviewRows + 1).fill(one), run)).ok, false);
  assert.equal(requests.length, 2);
});

test("a provider pause defers later model calls but local fields still finish", async () => {
  let calls = 0;
  const run = createJev({ apiKey: "fixture", fetch: async () => {
    calls++;
    return Response.json({ error: { message: "backoff" } }, { status: 503, headers: { "Retry-After": "60" } });
  } });
  const result = await reviewRents([
    { approvedExcerpt: "One" }, { approvedExcerpt: "Two" }, { leaseRateText: "$3/SF" },
  ], run);
  assert.equal(calls, 1);
  assert.deepEqual(result.results?.map(row => "reason" in row ? row.reason : row.ok), ["deferred", "deferred", true]);
});

test("do not treat explicit expenses, contradictory periods or malformed currency as quotes", async () => {
  const fields = ["$5/SF/yr (CAM)", "$0/month (NOI)", "$25/SF/mo (Annual)", "$12345,678.00 (Annual)"];
  const result = await reviewRents(fields.map(leaseRateText => ({ leaseRateText })));
  for (const row of result.results ?? []) assert.ok("review" in row && row.review === "unparsed_field");
});
