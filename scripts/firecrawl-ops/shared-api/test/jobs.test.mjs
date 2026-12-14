import { DatabaseSync } from "node:sqlite";
import test from "node:test";
import assert from "node:assert/strict";
import { init, handle, expire } from "../jobs.mjs";
import { limits as L } from "../limits.mjs";
import { validatedJob, readJson } from "../contract.mjs";
import { connect } from "../client.mjs";
import { engine, step } from "../worker.mjs";

const client = {
  name: "mac",
  role: "client",
  hosts: ["example.com"],
  operations: ["scrape"],
};
const worker = { name: "runner", role: "worker" };
const submit = {
  key: "first-request-key",
  job: { operation: "scrape", url: "https://example.com" },
};
function setup() {
  const db = new DatabaseSync(":memory:");
  const sql = (q, ...args) => db.prepare(q).all(...args);
  init(sql);
  let now = 1000;
  const request = async (
    actor = client,
    method = "POST",
    path = "/v1/jobs",
    data = submit,
  ) => {
    const res = handle(sql, actor, method, path, data, now);
    return { status: res.status, ...(await res.json()) };
  };
  return {
    sql,
    request,
    claim: () => request(worker, "POST", "/v1/claim", {}),
    tick: (ms) => (now += ms),
  };
}

test("enforces tenant ownership, roles and per-client deduplication", async () => {
  const { request, claim } = setup();
  const { id, status } = await request();
  assert.equal(status, 202);
  assert.equal((await request()).id, id);
  const different = {
    ...submit,
    job: { ...submit.job, url: submit.job.url + "/other" },
  };
  assert.equal(
    (await request(client, "POST", "/v1/jobs", different)).status,
    409,
  );
  const other = { ...client, name: "other" };
  assert.notEqual((await request(other)).id, id);
  assert.equal((await request(other, "GET", "/v1/jobs/" + id)).status, 404);
  assert.equal((await request(worker, "GET", "/v1/jobs/" + id)).status, 404);
  assert.equal((await request(client, "POST", "/v1/claim")).status, 404);
  assert.equal((await request(worker)).status, 404);
  const { job } = await claim();
  const path = "/v1/jobs/" + job.id;
  const report = {
    lease: job.lease,
    outcome: "ok",
    result: { markdown: "example" },
  };
  assert.equal((await request(client, "POST", path, report)).status, 404);
  assert.equal((await request(worker, "POST", path, report)).state, "done");
  assert.equal((await request(worker, "POST", path, report)).status, 409);
  assert.equal(
    (await request(job.id === id ? client : other, "GET", path)).result
      .markdown,
    "example",
  );
});

test("expired leases cannot overwrite retries and attempts are bounded", async () => {
  const { request, claim, tick, sql } = setup();
  const { id } = await request();
  const path = "/v1/jobs/" + id;
  const first = (await claim()).job;
  assert.equal((await claim()).job, null);
  tick(L.leaseMs);
  init(sql);
  const second = (await claim()).job;
  assert.notEqual(first.lease, second.lease);
  const stale = {
    lease: first.lease,
    outcome: "ok",
    result: { markdown: "late" },
  };
  assert.equal((await request(worker, "POST", path, stale)).status, 409);
  tick(L.leaseMs);
  assert.equal((await claim()).job, null);
  const final = await request(client, "GET", path);
  assert.equal(final.attempts, L.attempts);
  assert.equal(final.state, "failed");
  tick(L.retentionMs);
  assert.equal((await request(client, "GET", path)).status, 404);
});

test("queue, rolling minute and daily quotas persist independently of results", async () => {
  const { request, claim, tick, sql } = setup();
  const add = () =>
    request(client, "POST", "/v1/jobs", {
      ...submit,
      key: crypto.randomUUID(),
    });
  for (let i = 0; i < L.maxPending; i++)
    assert.equal((await add()).status, 202);
  assert.equal((await add()).status, 429);
  for (let i = 0; i < L.requestsPerMinute - L.maxPending; i++) {
    const { job } = await claim();
    await request(worker, "POST", "/v1/jobs/" + job.id, {
      lease: job.lease,
      outcome: "failed",
    });
    assert.equal((await add()).status, 202);
  }
  assert.equal((await add()).status, 429);
  tick(L.retentionMs);
  sql("UPDATE daily SET used=?", L.requestsPerDay);
  assert.equal((await add()).status, 429);
  tick(86400000);
  assert.equal((await add()).status, 202);
  expire(sql, Number.MAX_SAFE_INTEGER);
  assert.equal(sql("SELECT count(*) n FROM jobs")[0].n, 0);
});

test("rate limit defers a job without delaying its peers", async () => {
  const { request, claim, tick } = setup();
  const { id } = await request();
  const { job } = await claim();
  await request(worker, "POST", "/v1/jobs/" + id, {
    lease: job.lease,
    outcome: "retry",
    error: "rate_limited",
  });
  assert.equal((await claim()).job, null);
  const other = await request({ ...client, name: "other" });
  assert.equal((await claim()).job.id, other.id);
  tick(L.retryMs);
  assert.equal((await claim()).job.id, id);
});

test("contract accepts only the configured hosts and options", async () => {
  for (const url of [
    "https://unknown.example",
    "http://example.com",
    "https://example.com?q=1",
    "https://example.com:9000",
    "https://user@example.com",
  ]) {
    assert.throws(() => validatedJob({ ...submit.job, url }, client.hosts));
  }
  assert.throws(() =>
    validatedJob({ ...submit.job, headers: {} }, client.hosts),
  );
  assert.throws(() => engine("https://example.com/", client.hosts));
  assert.throws(() =>
    connect({ endpoint: "http://example.com", token: "a".repeat(64) }),
  );
  await assert.rejects(readJson(new Response("12345"), 3), /size/);
  const { request } = setup();
  assert.equal(
    (
      await request(client, "POST", "/v1/jobs", {
        ...submit,
        job: { ...submit.job, operation: "map" },
      })
    ).status,
    403,
  );
});

test("a failed page does not discard crawl peers or reveal a raw provider error", async (t) => {
  const pages = [
    "https://example.com/ok",
    "https://example.com/bad",
    "https://other.example/",
  ];
  const seen = [];
  t.mock.method(globalThis, "fetch", async (path, { body }) => {
    const { url } = JSON.parse(body);
    if (path.endsWith("/map"))
      return Response.json({
        success: true,
        links: pages.map((url) => ({ url })),
      });
    seen.push(url);
    if (url === pages[1]) return new Response("PRIVATE", { status: 404 });
    return Response.json({
      success: true,
      data: { metadata: { url, statusCode: 200 }, markdown: "ok" },
    });
  });
  const run = engine("http://127.0.0.1:3002", client.hosts);
  const result = await run({ ...submit.job, operation: "crawl" });
  assert.equal(result.pages.length, 2);
  assert.deepEqual(result.failures, [pages[1]]);
  assert.ok(!seen.includes(pages[2]));
  let received;
  const api = {
    request: async (path, body) => {
      if (path.endsWith("/claim"))
        return { job: { ...submit.job, id: "test", lease: "test" } };
      received = body;
      return { state: "failed" };
    },
  };
  await step(api, async () => {
    throw new Error("private message");
  });
  assert.equal(received.error, "invalid_result");
});

test("preserves Local throttling and temporary engine errors for retry", async (t) => {
  const run = engine("http://127.0.0.1:3002", client.hosts);
  let status = 429;
  t.mock.method(globalThis, "fetch", async (path, { body }) => {
    if (path.endsWith("/map")) {
      assert.equal(JSON.parse(body).includeSubdomains, false);
      return Response.json({
        success: true,
        links: [{ url: "https://example.com/b" }],
      });
    }
    if (!status) throw new TypeError("connection reset");
    return Response.json({
      success: true,
      data: { blocked: true, metadata: { statusCode: status } },
    });
  });
  await assert.rejects(run(submit.job), /rate_limited/);
  status = 503;
  await assert.rejects(
    run({ ...submit.job, operation: "crawl" }),
    /unavailable/,
  );
  status = 0;
  await assert.rejects(run(submit.job), /unavailable/);
});

test("empty or restricted discovery never falls through to a direct seed", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    calls.push(url);
    return Response.json({ success: true, links: [] });
  });
  const run = engine("http://127.0.0.1:3002", client.hosts);
  await assert.rejects(run({ ...submit.job, operation: "crawl" }), /empty/);
  assert.deepEqual(calls, ["http://127.0.0.1:3002/v2/map"]);
});

test("uses an independent token only for loopback and refuses redirects", async (t) => {
  const key = "1".repeat(64);
  assert.throws(() => engine("http://127.0.0.1:3002", client.hosts, ""));
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, "http://127.0.0.1:3002/v2/scrape");
    assert.equal(options.redirect, "error");
    assert.equal(options.headers.Authorization, "Bearer " + key);
    return new Response(null, { status: 401 });
  });
  await assert.rejects(
    engine("http://127.0.0.1:3002", client.hosts, key)(submit.job),
    /engine_401/,
  );
});

test("engine auth failure leaves a reclaimable job, target auth failure stays local", async (t) => {
  let calls = 0;
  const gateway = {
    async request(path) {
      assert.equal(path, "/v1/claim");
      calls++;
      return { job: submit.job };
    },
  };
  let refused = true;
  t.mock.method(globalThis, "fetch", async () =>
    refused
      ? new Response(null, { status: 401 })
      : Response.json({
          success: true,
          data: { metadata: { statusCode: 401 } },
        }),
  );
  const execute = engine("http://127.0.0.1:3002", client.hosts);
  await assert.rejects(step(gateway, execute), /engine_401/);
  assert.equal(calls, 1);
  refused = false;
  await assert.rejects(execute(submit.job), /blocked/);
});
