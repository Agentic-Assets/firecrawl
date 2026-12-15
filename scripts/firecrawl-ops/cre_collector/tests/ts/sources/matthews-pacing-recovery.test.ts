import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { ProviderDeferred } from "../../../lib/provider-outcome.js";

let fixtureId = 0;
async function fixture(t: TestContext) {
  // Import before replacing fetch so the real transport recognizes the injected
  // fixture instead of constructing an undici dispatcher. Each case owns state.
  const source = await import(new URL("../../../sources/matthews-transport.js", import.meta.url).href
    + "?pacing-fixture=" + fixtureId++) as typeof import("../../../sources/matthews-transport.js");
  t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: 100_000 });
  t.mock.method(performance, "now", () => Date.now());
  t.mock.method(Math, "random", () => 0);
  t.mock.method(console, "warn", () => {});
  const starts: number[] = [];
  let reply = async (): Promise<Response> => new Response("unchanged");
  t.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, options?: RequestInit) => {
    assert.equal(new URL(String(input)).hostname, "www.matthews.com");
    assert.ok(options?.redirect === "follow" || options?.redirect === "manual");
    assert.equal((options?.headers as Record<string, string>)["Cache-Control"], "no-cache");
    starts.push(Date.now());
    return reply();
  });
  async function finish<T>(pending: Promise<T>): Promise<T> {
    let done = false;
    void pending.then(() => { done = true; }, () => { done = true; });
    for (let ticks = 0; !done && ticks < 10_000; ticks++) {
      await new Promise<void>(resolve => setImmediate(resolve));
      if (!done) t.mock.timers.tick(100);
    }
    assert.ok(done, "the bounded operation must finish in the fixture clock");
    return pending;
  }
  const detail = () => source.matthewsFetch("https://www.matthews.com/properties/synthetic", false, true);
  async function clean(count: number) {
    for (let i = 0; i < count; i++) await finish(detail());
  }
  async function fail(count = 1, status?: number, retryAfter?: string) {
    let remaining = count;
    reply = async () => {
      if (remaining-- > 0) {
        if (status) return new Response(null, { status, headers: retryAfter ? { "Retry-After": retryAfter } : {} });
        throw new Error("synthetic settled transport timeout");
      }
      return new Response("unchanged");
    };
    await finish(detail());
    reply = async () => new Response("unchanged");
  }
  return { source, starts, finish, detail, clean, fail,
    reply: (value: typeof reply) => { reply = value; } };
}

test("Matthews unwinds four timeout steps only after 60 clean details per step and preserves reserved starts", async t => {
  const f = await fixture(t);
  guarded(t);
  await f.fail(4);
  const index = f.starts.length;
  await f.clean(242);
  const starts = f.starts.slice(index);
  assert.equal(starts[59]! - starts[58]!, 4_600);
  assert.equal(starts[60]! - starts[59]!, 4_600, "an existing reservation is never pulled forward");
  assert.equal(starts[61]! - starts[60]!, 3_900);
  assert.equal(starts[121]! - starts[120]!, 3_200);
  assert.equal(starts[181]! - starts[180]!, 2_500);
  assert.equal(starts[241]! - starts[240]!, 1_800);
  await f.clean(65);
  assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, 1_800, "recovery never beats the original minimum");
});

test("a Matthews provider delay invalidates an older detail before asynchronous cleanup", async t => {
  const f = await fixture(t);
  guarded(t);
  await f.fail();
  await f.clean(59);
  let resolveOlder!: (response: Response) => void;
  let acknowledge!: () => void;
  let calls = 0;
  f.reply(async () => {
    if (++calls === 1) return new Promise(resolve => { resolveOlder = resolve; });
    if (calls === 2) return new Response(new ReadableStream({
      cancel() { return new Promise<void>(resolve => { acknowledge = resolve; }); },
    }), {status: 429, headers: {"Retry-After":"45"}});
    return new Response("ok");
  });
  const old = f.detail(), limited = f.detail();
  for (let i = 0; !acknowledge && i < 55; i++) {
    await new Promise<void>(resolve => setImmediate(resolve));
    if (!acknowledge) t.mock.timers.tick(100);
  }
  const queued = f.detail();
  resolveOlder(new Response("ok"));
  await old;
  acknowledge();
  await f.finish(Promise.all([limited, queued]));
  assert.equal(f.starts.at(-2)! - f.starts.at(-3)!, 45_000);
  assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, 3_200);
});

test("unconfirmed Matthews cleanup takes precedence over a provider hold", async t => {
  const f = await fixture(t);
  guarded(t);
  f.reply(async () => new Response(new ReadableStream({
    cancel() { return Promise.reject(new Error("unsettled")); },
  }), {status: 429, headers: {"Retry-After":"900"}}));
  const results = await f.finish(Promise.allSettled([f.detail(), f.detail()]));
  assert.ok(results.every(x => x.status === "rejected" && x.reason instanceof f.source.MatthewsRedirectCleanupUnknown));
  assert.equal(f.starts.length, 1);
});

for (const [first, second] of [[60, 40], [40, 60]] as const) {
  test(`overlapping Matthews hints respect the later deadline (${first}s and ${second}s)`, async t => {
    const f = await fixture(t);
    guarded(t);
    let release!: (response: Response) => void;
    const busy = (delay: number) => new Response(null, {status: 429, headers: {"Retry-After": String(delay)}});
    f.reply(async () => {
      if (f.starts.length === 1) return new Promise(resolve => { release = resolve; });
      if (f.starts.length === 2) return busy(first);
      return new Response("ok");
    });
    const done = Promise.all([f.detail(), f.detail(), f.detail()]);
    for (let i = 0; f.starts.length < 2 && i < 30; i++) {
      await new Promise<void>(resolve => setImmediate(resolve));
      if (f.starts.length < 2) t.mock.timers.tick(100);
    }
    t.mock.timers.tick(1_000);
    release(busy(second));
    await f.finish(done);
    assert.equal(f.starts.length, 5);
    assert.equal(f.starts[2]! - f.starts[1]!, Math.max(first, second + 1) * 1000);
    for (const i of [3, 4]) assert.ok(f.starts[i]! - f.starts[i - 1]! >= 3200);
  });
}

function guarded(t: TestContext) {
  for (const [key, value] of Object.entries({ CRE_REQUIRE_FRESH_DETAILS: "1", CRE_REFRESH_GENERATION: "guarded-fixture" })) {
    const previous = process.env[key];
    process.env[key] = value;
    t.after(() => { if (previous == null) delete process.env[key]; else process.env[key] = previous; });
  }
}

for (const status of [429, 503]) {
  for (const retryAfter of ["45", new Date(145_000).toUTCString()]) {
    test(`Matthews retains the HTTP ${status} penalty with Retry-After ${retryAfter}`, async t => {
      const f = await fixture(t);
      guarded(t);
      await f.fail(1, status, retryAfter);
      assert.equal(f.starts[1]! - f.starts[0]!, 45_000, "provider minimum outlasts the jittered cooldown");
      await f.fail(2);
      await f.clean(182);
      assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, 2_500, "only the two transport steps recover");
    });
  }
}

for (const [status, value] of [[403, "1"], [429, "900"], [503, "invalid"]] as const) {
  test(`Matthews defers guarded HTTP ${status} without starting a queued request`, async t => {
    const f = await fixture(t);
    guarded(t);
    f.reply(async () => new Response("hold", {status, headers: { "Retry-After": value }}));
    const res = await f.finish(Promise.allSettled([f.detail(), f.detail()]));
    assert.ok(res.every(x => x.status === "rejected" && x.reason instanceof ProviderDeferred));
    assert.equal(f.starts.length, 1);
  });
}

test("Matthews retries, redirects, sitemap and Retry-After successes cannot complete a clean detail streak", async t => {
  const f = await fixture(t);
  await f.fail();
  for (const outcome of ["retry", "redirect", "sitemap", "hint"] as const) {
    await f.clean(59);
    if (outcome === "retry") await f.fail();
    else {
      f.reply(async () => outcome === "redirect"
        ? new Response(null, { status: 308, headers: { Location: "/properties/other" } })
        : new Response("unchanged", { headers: outcome === "hint" ? { "Retry-After": "900" } : {} }));
      await f.finish(outcome === "sitemap"
        ? f.source.matthewsFetch("https://www.matthews.com/sitemap.xml", false, true)
        : outcome === "redirect"
          ? f.source.matthewsFetch("https://www.matthews.com/properties/synthetic", true, true)
          : f.detail());
      f.reply(async () => new Response("unchanged"));
    }
    const before = f.starts.length;
    await f.clean(60);
    const interval = f.starts.at(-1)! - f.starts.at(-2)!;
    assert.equal(f.starts[before + 59]! - f.starts[before + 58]!, interval);
    await f.clean(2);
    assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, Math.max(1_800, interval - 700));
    await f.fail();
  }
});

test("Matthews retains a Retry-After signal even when the HTTP 200 body fails", async t => {
  const f = await fixture(t);
  let first = true;
  f.reply(async () => {
    if (!first) return new Response("unchanged");
    first = false;
    return new Response(new ReadableStream({ start(controller) { controller.error(new Error("synthetic body failure")); } }),
      { headers: { "Retry-After": "invalid" } });
  });
  await f.finish(f.detail());
  await f.clean(122);
  assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, 2_500);
});

test("Matthews does not credit a detail started before a failure or overlap reserved request starts", async t => {
  const f = await fixture(t);
  let release!: (response: Response) => void;
  let first = true;
  f.reply(() => first ? (first = false, new Promise(resolve => { release = resolve; })) : Promise.resolve(new Response("unchanged")));
  const old = f.detail();
  await new Promise<void>(resolve => setImmediate(resolve));
  await f.fail();
  release(new Response("late but successful"));
  await f.finish(old);
  await f.clean(59);
  const prior = f.starts.at(-1)!;
  await f.clean(3);
  assert.equal(f.starts.at(-3)! - prior, 2_500);
  assert.equal(f.starts.at(-2)! - f.starts.at(-3)!, 2_500, "old in-flight success earns no credit");
  assert.equal(f.starts.at(-1)! - f.starts.at(-2)!, 1_800);
  const before = f.starts.length;
  await f.finish(Promise.all([f.detail(), f.detail(), f.detail()]));
  assert.deepEqual(f.starts.slice(before + 1).map((start, i) => start - f.starts[before + i]!), [1_800, 1_800]);
});
