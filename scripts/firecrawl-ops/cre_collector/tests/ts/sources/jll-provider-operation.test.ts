// Isolate argv before jll.ts loads config (strict parseArgs).
process.argv = [process.argv[0]!, process.argv[1]!];

import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  fetchJllSearchPage, JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT, JllSearchOperationRejectedError,
} from "../../../sources/jll.js";

// Public JLL client operation observed 2026-10-10. The endpoint now rejects
// reduced operations even when they request valid schema fields.
const provider = JSON.parse(readFileSync(new URL(
  "../../fixtures/jll-search-results-operation.json", import.meta.url,
), "utf8")) as { query: string };

const normalize = (query: string) => query.replace(/\s+/g, " ").trim();

function providerResponse(body: { query: string; operationName: string }): Response {
  if (body.operationName !== "SearchResults" || normalize(body.query) !== normalize(provider.query)) {
    return Response.json({ error: 'Operation "SearchResults" does not match the allowed query.', requestId: "provider-42" }, { status: 400 });
  }
  return Response.json({
    data: {
      properties: {
        count: 1,
        items: [{
          id: "123", title: "Example Office", pageUrl: "/listings/example-office",
          address: "100 Main Street", city: "Miami", state: "FL", postcode: "33131",
          propertyTypes: ["office"], tenureTypes: ["sale"], hidePrice: false,
          salePrice: { amount: 2500000, currency: "USD", unit: "total" },
          surfaceAreas: [{ value: 10000, unit: "feet" }], images: [],
        }],
      },
    },
  });
}

test("JLL stops after the provider rejects an unapproved operation", async () => {
  const originalFetch = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async () => {
    requests++;
    return providerResponse({
      operationName: "SearchResults",
      query: "query SearchResults($market: String!, $language: String!) { properties(market: $market, language: $language) { count items { id pageUrl } } }",
    });
  };
  try {
    await assert.rejects(fetchJllSearchPage("sale", "office", 1), (error) =>
      error instanceof JllSearchOperationRejectedError
      && error.code === "JLL_MAIN_SEARCH_OPERATION_REJECTED" && error.status === 400
      && error.retryable === false
    );
    assert.equal(requests, 1);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("JLL sends the public allowed operation and preserves listing mapping", async () => {
  const originalFetch = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async (_input, init) => {
    requests++;
    const body = JSON.parse(String(init?.body));
    assert.deepEqual(body.variables, {
      market: "us", language: "en", propertyTypes: ["office"], tenureTypes: ["sale"],
      skip: 0, take: 50,
      orderBy: { field: "dateModified", direction: "desc", imagePriority: true },
    });
    return providerResponse(body);
  };
  try {
    const result = await fetchJllSearchPage("sale", "office", 1);
    assert.equal(requests, 1);
    assert.equal(result.total, 1);
    assert.equal(result.listings.length, 1);
    const listing = result.listings[0];
    assert.equal(listing.id, "123");
    assert.equal(listing.name, "Example Office");
    assert.equal(listing.url, "https://property.jll.com/listings/example-office");
    assert.equal(listing.salePriceUsd, 2500000);
    assert.equal(listing.buildingSizeSqft, 10000);
    assert.equal(listing.state, "FL");
    assert.equal(listing.transactionType, "Sale");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("JLL keeps ordinary errors distinct and retries transient HTTP failures", async () => {
  const originalFetch = globalThis.fetch;
  const rejection = { error: 'Operation "SearchResults" does not match the allowed query.' };
  try {
    for (const response of [
      Response.json({ error: "A different bad request" }, { status: 400 }),
      new Response(JSON.stringify(rejection), { status: 400, headers: { "content-type": "text/html" } }),
      Response.json({ errors: [rejection] }, { status: 400 }),
    ]) {
      globalThis.fetch = async () => response;
      await assert.rejects(fetchJllSearchPage("sale", "office", 1), {
        name: "JllGraphqlRequestError", message: "JLL GraphQL HTTP 400", retryable: false,
      });
    }
    let requests = 0;
    globalThis.fetch = async (_input, init) => ++requests === 1
      ? Response.json(rejection, { status: 503 })
      : providerResponse(JSON.parse(String(init?.body)));
    assert.equal((await fetchJllSearchPage("sale", "office", 1)).total, 1);
    assert.equal(requests, 2);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("the collector stops JLL filters and transactions and keeps a settled search peer private", () => {
  const directory = mkdtempSync(join(tmpdir(), "jll-operation-rejection-"));
  try {
    const preload = join(directory, "preload.mjs");
    const trace = join(directory, "requests.json");
    const output = join(directory, "attempt.json");
    const sibling = "export async function srcInterraRealty() { return {"
      + 'company:"Interra",sourceUrl:"https://interrarealty.com/",method:"fixture",totalAvailable:1,'
      + 'listings:[{id:"healthy-peer"}]}; }';
    writeFileSync(preload, `
      import {writeFileSync} from "node:fs";
      import {registerHooks} from "node:module";
      const sibling = ${JSON.stringify("data:text/javascript," + encodeURIComponent(sibling))};
      registerHooks({resolve(specifier, context, next) {
        if (specifier === "./sources/interra-realty.js" && context.parentURL?.endsWith("/collect.ts")) {
          return {url:sibling, shortCircuit:true};
        }
        return next(specifier, context);
      }});
      const calls = [];
      globalThis.fetch = async (_input, init) => {
        const {propertyTypes, tenureTypes, skip} = JSON.parse(init.body).variables;
        calls.push({propertyTypes, tenureTypes, skip});
        writeFileSync(${JSON.stringify(trace)}, JSON.stringify(calls));
        if (propertyTypes[0] === "industrial") {
          return Response.json({error: 'Operation "SearchResults" does not match the allowed query.'}, {status: 400});
        }
        if (propertyTypes[0] !== "office") throw new Error("unexpected request after refusal");
        return Response.json({data:{properties:{count:1,items:[{
          id:"search-peer", pageUrl:"/listings/public-peer", title:"Public peer",
          propertyTypes:["office"], tenureTypes:["sale"], hidePrice:true,
          salePrice:{amount:3456789,currency:"USD",unit:"total"},
        }]}}});
      };
    `);
    const child = spawnSync(process.execPath, [
      "--import", "tsx", "--import", preload, "collect.ts", "--source=jll", "--transaction=both",
      "--concurrency=2", `--out=${output}`,
    ], { cwd: process.cwd(), encoding: "utf8", timeout: 20_000 });
    assert.equal(child.status, JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT, child.stderr);
    assert.equal(child.stdout, "");
    assert.doesNotMatch(child.stderr, /search-peer|3456789/);
    assert.deepEqual(JSON.parse(readFileSync(trace, "utf8")), [
      { propertyTypes: ["office"], tenureTypes: ["sale"], skip: 0 },
      { propertyTypes: ["industrial"], tenureTypes: ["sale"], skip: 0 },
    ]);
    assert.equal(statSync(output).mode & 0o777, 0o600);
    const content = readFileSync(output, "utf8");
    const artifact = JSON.parse(content);
    assert.equal(artifact.runMeta.evidenceOnly, true);
    assert.deepEqual(artifact.listings, []);
    assert.equal(artifact.sources[0].sourceKey, "jll");
    assert.equal(artifact.sources[0].retainedObservations[0].card.id, "search-peer");
    assert.doesNotMatch(content, /3456789/);

    const mixedOutput = join(directory, "mixed.json");
    const mixed = spawnSync(process.execPath, [
      "--import", "tsx", "--import", preload, "collect.ts", "--source=jll,interra-realty",
      "--transaction=both", "--concurrency=2", `--out=${mixedOutput}`,
    ], { cwd: process.cwd(), encoding: "utf8", timeout: 20_000 });
    assert.equal(mixed.status, 0, mixed.stderr);
    assert.equal(mixed.stdout, "");
    const mixedArtifact = JSON.parse(readFileSync(mixedOutput, "utf8"));
    assert.equal(mixedArtifact.runMeta.evidenceOnly, undefined);
    assert.deepEqual(mixedArtifact.listings.map((listing: { id: string }) => listing.id), ["healthy-peer", "healthy-peer"]);
    assert.deepEqual(mixedArtifact.sources
      .filter((source: { sourceKey: string }) => source.sourceKey === "jll")
      .map((source: { transaction: string }) => source.transaction), ["sale"]);
    assert.equal(mixedArtifact.sources[0].retainedObservations[0].card.id, "search-peer");

    const collision = spawnSync(process.execPath, [
      "--import", "tsx", "--import", preload, "collect.ts", "--source=jll", "--transaction=both",
      "--concurrency=2", `--out=${output}`,
    ], { cwd: process.cwd(), env: { ...process.env, TMPDIR: directory }, encoding: "utf8", timeout: 20_000 });
    assert.equal(collision.status, JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT, collision.stderr);
    assert.equal(collision.stdout, "");
    assert.equal(readFileSync(output, "utf8"), content);
    const fallback = /JLL Main private fallback artifact: ([^\r\n]+)/.exec(collision.stderr)?.[1];
    assert.ok(fallback);
    assert.equal(statSync(fallback).mode & 0o777, 0o600);
    assert.equal(JSON.parse(readFileSync(fallback, "utf8")).sources[0].retainedObservations[0].card.id, "search-peer");
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
