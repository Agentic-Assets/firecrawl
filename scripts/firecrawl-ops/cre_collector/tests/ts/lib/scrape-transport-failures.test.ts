// Firecrawl failure shapes at the client boundary. fetch is replaced in-process,
// so no socket, provider, API or database is contacted.
process.argv = [process.argv[0]!, process.argv[1]!];
process.env.CRE_SCRAPE_MAX_ATTEMPTS = "1";
import assert from "node:assert/strict";
import test from "node:test";
import { CancellableScrapeClient } from "../../../lib/scrape_transport.js";

type Reply = { status: number; body: string };

function withFetch(replies: Reply[]): { calls: () => number; restore: () => void } {
  const original = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = (async () => {
    const reply = replies[Math.min(calls, replies.length - 1)]!;
    calls++;
    return new Response(reply.body, { status: reply.status });
  }) as typeof fetch;
  return { calls: () => calls, restore: () => { globalThis.fetch = original; } };
}

const client = (maxAttempts: number) =>
  new CancellableScrapeClient({ apiUrl: "http://firecrawl.fixture.invalid/", apiKey: "k", maxAttempts });

test("a non-JSON 503 from a busy API surfaces its status and is not retried in the transport", async () => {
  const stub = withFetch([{ status: 503, body: "<html>503 Service Temporarily Unavailable</html>" }]);
  try {
    await assert.rejects(client(3).scrape("https://example.test/a"), (error: any) => {
      assert.match(error.message, /invalid scrape response/);
      assert.equal(error.status, 503);
      return true;
    });
    assert.equal(stub.calls(), 1);
  } finally {
    stub.restore();
  }
});

test("502 is retried only within the attempt budget, then fails with its status", async () => {
  const stub = withFetch([{ status: 502, body: JSON.stringify({ success: false, error: "Bad gateway" }) }]);
  try {
    await assert.rejects(client(2).scrape("https://example.test/a"), (error: any) => {
      assert.equal(error.status, 502);
      return true;
    });
    assert.equal(stub.calls(), 2);
  } finally {
    stub.restore();
  }
});

test("success:false with HTTP 200 is an error, never an empty document", async () => {
  const stub = withFetch([{ status: 200, body: JSON.stringify({ success: false, error: "All browser pages are busy" }) }]);
  try {
    await assert.rejects(client(1).scrape("https://example.test/a"), /All browser pages are busy/);
  } finally {
    stub.restore();
  }
});

test("scrapeRaw rejects a successful response that carries no HTML", async () => {
  const stub = withFetch([{ status: 200, body: JSON.stringify({ success: true, data: {} }) }]);
  const originalError = console.error;
  console.error = () => {};
  try {
    const { scrapeRaw } = await import("../../../lib/scrape.js");
    await assert.rejects(scrapeRaw("https://example.test/a"), /empty response body/);
    assert.equal(stub.calls(), 1);
  } finally {
    console.error = originalError;
    stub.restore();
  }
});
