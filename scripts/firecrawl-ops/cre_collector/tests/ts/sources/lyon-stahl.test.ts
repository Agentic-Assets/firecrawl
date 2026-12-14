import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { type TestContext } from "node:test";
import { brokers, resetBrokerStateForTests } from "../../../lib/broker.js";
import {
  LYON_SEARCH_URLS,
  assertLyonStahlUniqueProviderIds,
  classifyLyonStahlAvailability,
  lyonStahlAssetUrl,
  lyonStahlFetchText,
  lyonStahlPacedFetch,
  lyonStahlPropertySitemaps,
  lyonStahlPropertyUrls,
  lyonStahlProviderIdentity,
  parseLyonStahlDetail,
  srcLyonStahl,
} from "../../../sources/lyon-stahl.js";

type LyonFixtureOptions = {
  id?: string;
  path?: string;
  availability?: string | null;
  name?: string;
};

async function withLyonClock<T>(t: TestContext, run: () => Promise<T>): Promise<T> {
  t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: 100_000 });
  t.mock.method(performance, "now", () => Date.now());
  let settled = false;
  const result = run();
  void result.then(() => { settled = true; }, () => { settled = true; });
  for (let tick = 0; !settled && tick < 2_000; tick++) {
    await new Promise<void>((resolve) => setImmediate(resolve));
    if (!settled) t.mock.timers.tick(250);
  }
  assert.ok(settled, "bounded fake-clock source must settle");
  return result;
}

test("Lyon actual source spaces sitemap, concurrent detail, redirect and retry starts", async (t) => {
  const originalFetch = globalThis.fetch;
  const starts: number[] = [];
  const calls = new Map<string, number>();
  globalThis.fetch = (async (input) => {
    const url = String(input);
    starts.push(Date.now());
    const count = (calls.get(url) ?? 0) + 1;
    calls.set(url, count);
    if (url.endsWith("/sitemap.xml")) return new Response("", { status: 301, headers: { location: "/sitemap_index.xml" } });
    if (url.endsWith("/sitemap_index.xml")) return new Response(`<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap><sitemap><loc>https://lyonstahl.com/properties-sitemap2.xml</loc></sitemap></sitemapindex>`);
    if (url.includes("properties-sitemap")) {
      if (url.endsWith("1.xml") && count === 1) return new Response("unavailable", { status: 502 });
      const slug = url.endsWith("1.xml") ? "one" : "two";
      return new Response(`<urlset><url><loc>https://lyonstahl.com/properties/${slug}/</loc></url></urlset>`);
    }
    return new Response(lyonFixture({ id: url.endsWith("one/") ? "50001" : "50002", path: url.endsWith("one/") ? "one" : "two" }), { headers: { "content-type": "text/html" } });
  }) as typeof fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  const result = await withLyonClock(t, () => srcLyonStahl("sale", Infinity, false));
  assert.equal(result.listings.length, 2);
  assert.equal(result.truncated, false);
  assert.equal(starts.length, 7);
  for (let i = 1; i < starts.length; i++) assert.ok(starts[i] - starts[i - 1] >= 10_000, `physical starts ${i - 1}/${i} must be separated`);
});

test("Lyon start gate shares spacing without serializing responses or adding elapsed delay", async (t) => {
  await withLyonClock(t, async () => {
    const starts: number[] = [];
    let finishFirst!: (response: Response) => void;
    const paced = lyonStahlPacedFetch(async () => {
      starts.push(Date.now());
      return starts.length === 1 ? new Promise<Response>((resolve) => { finishFirst = resolve; }) : new Response("ok");
    });
    const first = paced("first");
    const second = paced("second");
    await second;
    assert.deepEqual(starts, [100_000, 110_000]);
    finishFirst(new Response("first"));
    await first;
    t.mock.timers.tick(15_000);
    await paced("third");
    assert.equal(starts[2], 125_000, "elapsed interval must not add another ten seconds");
  });
});

test("Lyon aborted queued start never dispatches or poisons the following start", async (t) => {
  await withLyonClock(t, async () => {
    const calls: string[] = [];
    const starts: number[] = [];
    const paced = lyonStahlPacedFetch(async (url, init) => {
      assert.equal(init?.signal?.aborted ?? false, false);
      calls.push(String(url)); starts.push(Date.now());
      return new Response("ok");
    });
    await paced("first");
    const controller = new AbortController();
    const aborted = assert.rejects(paced("cancelled", { signal: controller.signal }), /cancelled/);
    setTimeout(() => controller.abort(new Error("cancelled")), 5_000);
    const following = paced("following");
    await Promise.all([aborted, following]);
    assert.deepEqual(calls, ["first", "following"]);
    assert.deepEqual(starts, [100_000, 110_000]);
    await assert.rejects(paced("already-aborted", { signal: AbortSignal.abort(new Error("pre-aborted")) }), /pre-aborted/);
    assert.equal(calls.length, 2);
  });
});

test("Lyon forward wall-clock adjustment cannot shorten physical start spacing", async (t) => {
  await withLyonClock(t, async () => {
    let wallCorrection = 0;
    t.mock.method(performance, "now", () => Date.now() - wallCorrection);
    const monotonicStarts: number[] = [];
    const paced = lyonStahlPacedFetch(async () => {
      monotonicStarts.push(performance.now());
      return new Response("ok");
    });
    await paced("before-wall-jump");
    wallCorrection = 60_000;
    t.mock.timers.setTime(160_000);
    await paced("after-wall-jump");
    assert.deepEqual(monotonicStarts, [100_000, 110_000]);
  });
});

test("Lyon fail-fast refusals preserve request spacing and a usable start queue", async (t) => {
  await withLyonClock(t, async () => {
    const starts: number[] = [];
    const paced = lyonStahlPacedFetch(async () => {
      starts.push(Date.now());
      if (starts.length === 1) {
        throw new TypeError("fetch failed", { cause: { code: "ECONNRESET" } });
      }
      return new Response("not found", { status: 404 });
    });
    await assert.rejects(lyonStahlFetchText("https://lyonstahl.com/properties/failure/", "html", paced), /HTTP 404/);
    assert.deepEqual(starts, [100_000, 110_000]);
    await paced("next");
    assert.deepEqual(starts, [100_000, 110_000, 120_000]);
    await assert.rejects(lyonStahlFetchText("http://foreign.example/", "html", paced, 60_000, 100, 1), /unsafe/);
    assert.equal(starts.length, 3, "URL refusal must not reserve a physical request");
  });
});

test("Lyon existing attempt timeout prevents expired queued physical requests", async (t) => {
  await withLyonClock(t, async () => {
    const starts: number[] = [];
    const paced = lyonStahlPacedFetch(async (_url, init) => {
      assert.equal(init?.signal?.aborted ?? false, false);
      starts.push(Date.now());
      return new Response("ok", { headers: { "content-type": "text/html" } });
    });
    const outcomes = await Promise.allSettled(Array.from({ length: 8 }, (_, index) =>
      lyonStahlFetchText(`https://lyonstahl.com/properties/queued-${index}/`, "html", paced, 60_000, 100, 1)));
    assert.equal(outcomes.filter((outcome) => outcome.status === "fulfilled").length, 6);
    assert.equal(outcomes.filter((outcome) => outcome.status === "rejected").length, 2);
    assert.deepEqual(starts, [100_000, 110_000, 120_000, 130_000, 140_000, 150_000]);
    await paced("after-timeout");
    assert.equal(starts.at(-1), 160_000);
  });
});

function lyonFixture(options: LyonFixtureOptions = {}): string {
  const id = options.id ?? "39858";
  const path = options.path ?? "6789-sabado-tarde-rd-goleta-ca-93117";
  const availability =
    options.availability === undefined
      ? "https://schema.org/InStock"
      : options.availability;
  const name = options.name ?? "6789 Sabado Tarde Rd, Goleta, CA 93117";
  const url = `https://lyonstahl.com/properties/${path}/`;
  return `
    <html>
      <head>
        <link rel="canonical" href="${url}">
        <link rel="shortlink" href="https://lyonstahl.com/?p=${id}">
        <meta property="og:title" content="${name} - Lyon Stahl">
        <meta property="og:description" content="Coastal duplex near UCSB">
        <meta property="og:url" content="${url}">
        <meta property="og:updated_time" content="2026-04-17T18:00:05+00:00">
        <meta property="og:image"
          content="https://lyonstahl.com/wp-content/uploads/2026/03/property.jpg">
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@graph": [
              {
                "@type": "RealEstateListing",
                "@id": "${url}#listing",
                "name": "${name}",
                "description": "Coastal duplex near UCSB",
                "url": "${url}",
                "price": "1800000",
                "priceCurrency": "USD",
                "image": [
                  "https://lyonstahl.com/wp-content/uploads/2026/03/property.jpg"
                ],
                "offers": {
                  "@type": "Offer",
                  "price": "1800000",
                  "priceCurrency": "USD"
                  ${availability ? `, "availability": "${availability}"` : ""}
                },
                "agent": [
                  {
                    "@type": "RealEstateAgent",
                    "name": "Spencer Chan",
                    "jobTitle": "Associate Agent",
                    "image": "https://lyonstahl.com/wp-content/uploads/team/spencer.png"
                  }
                ]
              },
              {
                "@type": "ApartmentComplex",
                "@id": "${url}#property",
                "name": "6789 Sabado Tarde Rd",
                "url": "${url}",
                "address": {
                  "@type": "PostalAddress",
                  "streetAddress": "6789 Sabado Tarde Rd",
                  "addressLocality": "Goleta",
                  "addressRegion": "CA",
                  "postalCode": "93117",
                  "addressCountry": "US"
                },
                "geo": {
                  "@type": "GeoCoordinates",
                  "latitude": "34.4124",
                  "longitude": "-119.8610"
                },
                "numberOfRooms": "2",
                "yearBuilt": "1968",
                "floorSize": {
                  "@type": "QuantitativeValue",
                  "value": "2200",
                  "unitCode": "FTK"
                },
                "accommodationCategory": "Duplex / Student Housing",
                "additionalProperty": [
                  {
                    "@type": "PropertyValue",
                    "name": "Current CAP Rate (In-Place)",
                    "value": "5.25%"
                  },
                  {
                    "@type": "PropertyValue",
                    "name": "Stabilized CAP Rate (Projected)",
                    "value": "5.51%"
                  }
                ]
              }
            ]
          }
        </script>
      </head>
      <body class="single-properties postid-${id}">
        <h1>${name}</h1>
      </body>
    </html>`;
}

test("Lyon Stahl sitemap parsers keep only numbered same-host property sitemaps and HTML details", () => {
  assert.deepEqual(
    lyonStahlPropertySitemaps(`
      <sitemapindex>
        <sitemap><loc>https://lyonstahl.com/post-sitemap.xml</loc></sitemap>
        <sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap>
        <sitemap><loc>https://www.lyonstahl.com/properties-sitemap2.xml</loc></sitemap>
        <sitemap><loc>https://example.com/post-sitemap.xml</loc></sitemap>
      </sitemapindex>
    `),
    [
      "https://lyonstahl.com/properties-sitemap1.xml",
      "https://lyonstahl.com/properties-sitemap2.xml",
    ]
  );
  assert.deepEqual(
    lyonStahlPropertyUrls(`
      <urlset>
        <url><loc>https://lyonstahl.com/properties/alpha/</loc></url>
        <url><loc>https://www.lyonstahl.com/properties/alpha/</loc></url>
      </urlset>
    `),
    ["https://lyonstahl.com/properties/alpha/"]
  );
});

// First three locs from the retained primary shard (SHA256 c37dd421d712d8b5e1ecf5281e28cc46e4b32219e11ed39cc0759aecbfc931e4).
// Detail HTML below remains synthetic; these URLs do not assert provider IDs/status.
const archiveAndDetailsSitemap = `
  <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url><loc>https://lyonstahl.com/properties/</loc><lastmod>2026-04-17T18:00:05+00:00</lastmod></url>
    <url><loc>https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/</loc><lastmod>2026-04-17T18:00:05+00:00</lastmod></url>
    <url><loc>https://lyonstahl.com/properties/2536-atlantic-ave-long-beach-ca-90806/</loc><lastmod>2026-04-17T17:58:04+00:00</lastmod></url>
  </urlset>`;

test("Lyon Stahl excludes the observed exact listing archive while retaining its detail members", () => {
  assert.deepEqual(lyonStahlPropertyUrls(archiveAndDetailsSitemap), [
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/",
    "https://lyonstahl.com/properties/2536-atlantic-ave-long-beach-ca-90806/",
  ]);
});

test("Lyon Stahl refuses archive-only or empty detail snapshots", () => {
  assert.throws(
    () => lyonStahlPropertyUrls("<urlset><url><loc>https://lyonstahl.com/properties/</loc></url></urlset>"),
    /no valid detail URL/
  );
  assert.throws(() => lyonStahlPropertyUrls("<urlset/>"), /url child/);
});

test("Lyon Stahl archive exclusion never hides another invalid sitemap member", () => {
  for (const invalid of [
    "https://example.com/properties/",
    "https://www.lyonstahl.com/properties/",
    "https://lyonstahl.com/properties",
    "https://lyonstahl.com/properties/?preview=1",
    "https://lyonstahl.com/properties/#listing",
    "https://user@lyonstahl.com/properties/",
    "https://lyonstahl.com/properties/nested/detail/",
    "https://lyonstahl.com/team/",
    "https://lyonstahl.com/properties/brochure.pdf",
    "https://lyonstahl.com:bad/properties/",
  ]) {
    assert.throws(
      () => lyonStahlPropertyUrls(`<urlset>
        <url><loc>https://lyonstahl.com/properties/</loc></url>
        <url><loc>https://lyonstahl.com/properties/valid/</loc></url>
        <url><loc>${invalid}</loc></url>
      </urlset>`),
      /URL 2 is invalid/
    );
  }
});

test("Lyon Stahl source fetches details but never the archive member", async (t) => {
  const originalFetch = globalThis.fetch;
  const requests: string[] = [];
  const responses = new Map<string, string>([
    ["https://lyonstahl.com/sitemap.xml", "<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap></sitemapindex>"],
    ["https://lyonstahl.com/properties-sitemap1.xml", archiveAndDetailsSitemap],
    ["https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/", lyonFixture()],
    ["https://lyonstahl.com/properties/2536-atlantic-ave-long-beach-ca-90806/", lyonFixture({ id: "40000", path: "2536-atlantic-ave-long-beach-ca-90806" })],
  ]);
  globalThis.fetch = (async (input) => {
    const url = String(input);
    requests.push(url);
    assert.ok(responses.has(url), `unexpected source request: ${url}`);
    return new Response(responses.get(url), {
      headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" },
    });
  }) as typeof fetch;
  t.after(() => { globalThis.fetch = originalFetch; });
  const result = await withLyonClock(t, () => srcLyonStahl("sale", Infinity, false));
  assert.equal(result.totalAvailable, 2);
  assert.equal(result.truncated, false);
  assert.deepEqual(result.listings.map((row) => row.id).sort(), ["2536-atlantic-ave-long-beach-ca-90806", "6789-sabado-tarde-rd-goleta-ca-93117"]);
  assert.deepEqual(result.listings.map((row) => row.lyonStahlPostId).sort(), ["39858", "40000"]);
  assert.deepEqual(requests.slice().sort(), [...responses.keys()].sort());
  assert.equal(requests.includes("https://lyonstahl.com/properties/"), false);
});

test("Lyon Stahl sitemap parsing rejects malformed structure, unsafe URLs, and empty property snapshots", () => {
  assert.throws(
    () => lyonStahlPropertySitemaps("<urlset><url><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></url></urlset>"),
    /sitemapindex root/
  );
  assert.throws(
    () => lyonStahlPropertySitemaps("<sitemapindex><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemapindex>"),
    /sitemap child/
  );
  for (const unsafe of [
    "https://example.com/properties/foreign/",
    "http://lyonstahl.com/properties/insecure/",
    "https://user@lyonstahl.com/properties/credentialed/",
    "https://lyonstahl.com:8443/properties/ported/",
  ]) {
    assert.throws(
      () => lyonStahlPropertyUrls(`<urlset><url><loc>${unsafe}</loc></url></urlset>`),
      /URL 0 is invalid/
    );
  }
  assert.throws(
    () =>
      lyonStahlPropertyUrls(
        `<urlset>
          <url><loc>https://lyonstahl.com/properties/valid/</loc></url>
          <url><loc>https://example.com/properties/invalid/</loc></url>
        </urlset>`
      ),
    /URL 1 is invalid/
  );
  for (const unsafe of [
    "https://example.com/properties-sitemap3.xml",
    "http://lyonstahl.com/properties-sitemap3.xml",
    "https://user@lyonstahl.com/properties-sitemap3.xml",
    "https://lyonstahl.com:8443/properties-sitemap3.xml",
    "https://lyonstahl.com/properties-sitemap3.xml?session=synthetic-secret",
    "https://lyonstahl.com/properties-sitemap3.xml#synthetic-secret",
    "javascript:properties-sitemap3.xml",
  ]) {
    assert.throws(
      () =>
        lyonStahlPropertySitemaps(
          `<sitemapindex>
            <sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap>
            <sitemap><loc>${unsafe}</loc></sitemap>
          </sitemapindex>`
        ),
      /property loc 1 is invalid/
    );
  }
  for (const unsafe of [
    "https://lyonstahl.com/properties/query/?session=synthetic-secret",
    "https://lyonstahl.com/properties/fragment/#synthetic-secret",
  ]) {
    assert.throws(
      () => lyonStahlPropertyUrls(`<urlset><url><loc>${unsafe}</loc></url></urlset>`),
      /URL 0 is invalid/
    );
  }
});

test("Lyon Stahl asset URLs preserve benign queries and reject unsafe or sensitive URLs", () => {
  assert.equal(
    lyonStahlAssetUrl("https://cdn.example.com/photo.jpg?ver=2&w=1200"),
    "https://cdn.example.com/photo.jpg?ver=2&w=1200"
  );
  for (const unsafe of [
    "http://lyonstahl.com/wp-content/uploads/photo.jpg",
    "https://user@lyonstahl.com/wp-content/uploads/photo.jpg",
    "https://lyonstahl.com:8443/wp-content/uploads/photo.jpg",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg?session=secret",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg?download_token=secret",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg?X-Goog-Signature=secret",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg?ver=2&ver=3",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg?w=0",
    "https://lyonstahl.com/wp-content/uploads/photo.jpg#token=secret",
  ]) {
    assert.equal(lyonStahlAssetUrl(unsafe), null);
  }
});

test("Lyon Stahl emitted provider IDs must be unique", () => {
  assert.doesNotThrow(() =>
    assertLyonStahlUniqueProviderIds([{ id: "first", lyonStahlPostId: "1" }, { id: "second", lyonStahlPostId: "2" }])
  );
  assert.throws(
    () => assertLyonStahlUniqueProviderIds([{ id: "first", lyonStahlPostId: "1" }, { id: "second", lyonStahlPostId: "1" }]),
    /duplicate provider ID 1/
  );
});

test("Lyon Stahl fetch validates redirect targets, streams byte bounds, and supplies an abort signal", async () => {
  let cancelled = false;
  await assert.rejects(
    () =>
      lyonStahlFetchText(
        "https://lyonstahl.com/properties/oversized/",
        "html",
        async (_input, init) => {
          assert.ok(init?.signal);
          assert.equal(init?.redirect, "manual");
          return new Response(
            new ReadableStream<Uint8Array>({
              start(controller) {
                controller.enqueue(new TextEncoder().encode("abc"));
                controller.enqueue(new TextEncoder().encode("def"));
              },
              cancel() {
                cancelled = true;
              },
            }),
            { headers: { "content-type": "text/html" } }
          );
        },
        1_000,
        4,
        1
      ),
    /exceeds 4 bytes/
  );
  assert.equal(cancelled, true);
  let redirectCalls = 0;
  assert.equal(
    await lyonStahlFetchText(
      "https://lyonstahl.com/sitemap.xml",
      "xml",
      async (_input, init) => {
        assert.equal(init?.redirect, "manual");
        redirectCalls++;
        return redirectCalls === 1
          ? new Response("", {
              status: 301,
              headers: { location: "/sitemap_index.xml" },
            })
          : new Response("<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap></sitemapindex>", {
              headers: { "content-type": "application/xml" },
            });
      },
      1_000,
      1_000,
      1
    ),
    "<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap></sitemapindex>"
  );
  assert.equal(redirectCalls, 2);
  await assert.rejects(
    () =>
      lyonStahlFetchText(
        "https://lyonstahl.com/properties/redirected/",
        "html",
        async () =>
          new Response("", {
            status: 302,
            headers: { location: "http://lyonstahl.com/properties/insecure/" },
          }),
        1_000,
        1_000,
        1
      ),
    /refused unsafe html URL/
  );
  const secret = "synthetic-redirect-secret";
  await assert.rejects(
    () =>
      lyonStahlFetchText(
        "https://lyonstahl.com/properties/redirected/",
        "html",
        async () =>
          new Response("", {
            status: 302,
            headers: {
              location:
                `/properties/redirected/?session=${secret}#${secret}`,
            },
          }),
        1_000,
        1_000,
        1
      ),
    (error: unknown) => {
      assert.match(String(error), /refused unsafe html URL/);
      assert.equal(String(error).includes(secret), false);
      return true;
    }
  );
  await assert.rejects(
    () =>
      lyonStahlFetchText(
        "https://lyonstahl.com/properties/timeout/",
        "html",
        async (_input, init) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new Error("aborted")), {
              once: true,
            });
          }),
        5,
        100,
        1
      ),
    /aborted/
  );
});

test("Lyon Stahl rejects the run when any indexed property sitemap has no valid snapshot", async (t) => {
  const originalFetch = globalThis.fetch;
  const responses = new Map<string, string>([
    [
      "https://lyonstahl.com/sitemap.xml",
      `<sitemapindex>
        <sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap>
        <sitemap><loc>https://lyonstahl.com/properties-sitemap2.xml</loc></sitemap>
      </sitemapindex>`,
    ],
    [
      "https://lyonstahl.com/properties-sitemap1.xml",
      `<urlset><url><loc>https://lyonstahl.com/properties/valid/</loc></url></urlset>`,
    ],
    [
      "https://lyonstahl.com/properties-sitemap2.xml",
      `<urlset><url><loc>https://example.com/properties/not-lyon/</loc></url></urlset>`,
    ],
  ]);
  globalThis.fetch = (async (input) =>
    new Response(responses.get(String(input)) ?? "not found", {
      status: responses.has(String(input)) ? 200 : 404,
      headers: { "content-type": "application/xml" },
    })) as typeof fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });
  await assert.rejects(
    () => withLyonClock(t, () => srcLyonStahl("sale", Infinity, false)),
    /properties-sitemap2\.xml is invalid/
  );
});

test("Lyon Stahl availability policy admits only known Schema.org tokens", () => {
  assert.equal(
    classifyLyonStahlAvailability("https://schema.org/InStock").disposition,
    "active"
  );
  assert.equal(classifyLyonStahlAvailability("SoldOut").disposition, "terminal");
  assert.equal(classifyLyonStahlAvailability("BackOrder").disposition, "held");
  assert.equal(classifyLyonStahlAvailability(null).disposition, "held");
});

test("Lyon Stahl provider identity requires matching canonical and numeric shortlink", () => {
  const url =
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/";
  assert.equal(lyonStahlProviderIdentity(lyonFixture(), url), "39858");
  assert.equal(
    lyonStahlProviderIdentity(
      lyonFixture().replace(
        "/properties/6789-sabado-tarde-rd-goleta-ca-93117/",
        "/properties/different/"
      ),
      url
    ),
    null
  );
  assert.equal(
    lyonStahlProviderIdentity(lyonFixture().replace("?p=39858", "?post=39858"), url),
    null
  );
  for (const shortlink of [
    "https://www.lyonstahl.com/?p=39858",
    "http://lyonstahl.com/?p=39858",
    "https://user@lyonstahl.com/?p=39858",
    "https://lyonstahl.com:8443/?p=39858",
    "https://lyonstahl.com/properties/?p=39858",
    "https://lyonstahl.com/?p=39858&p=39858",
    "https://lyonstahl.com/?p=39858&preview=true",
    "https://lyonstahl.com/?p=0",
    "https://lyonstahl.com/?p=9007199254740992",
    "https://lyonstahl.com/?p=39858#preview",
    "/?p=39858",
  ]) {
    assert.equal(
      lyonStahlProviderIdentity(
        lyonFixture().replace("https://lyonstahl.com/?p=39858", shortlink),
        url
      ),
      null
    );
  }
});

test("Lyon Stahl parser maps current rich JSON-LD with stable identity and provenance", () => {
  resetBrokerStateForTests();
  const url =
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/";
  const outcome = parseLyonStahlDetail(lyonFixture(), url, "sale", {
    strict: true,
    inventoryObservedAt: "2026-07-30T16:00:00.000Z",
    detailObservedAt: "2026-07-30T16:01:00.000Z",
  });
  assert.equal(outcome.kind, "accepted");
  if (outcome.kind !== "accepted") return;
  assert.equal(outcome.listing.id, "6789-sabado-tarde-rd-goleta-ca-93117");
  assert.equal(outcome.listing.lyonStahlPostId, "39858");
  assert.equal(outcome.listing.transactionType, "Sale");
  assert.equal(outcome.listing.street, "6789 Sabado Tarde Rd");
  assert.equal(outcome.listing.city, "Goleta");
  assert.equal(outcome.listing.state, "CA");
  assert.equal(outcome.listing.salePriceUsd, 1800000);
  assert.equal(outcome.listing.capRatePct, 5.25);
  assert.equal(outcome.listing.buildingSizeSqft, 2200);
  assert.equal(outcome.listing.yearBuilt, 1968);
  assert.equal(outcome.listing.units, 2);
  assert.equal(outcome.listing.photos.length, 1);
  assert.equal(outcome.listing.brokerIds.length, 1);
  assert.equal(outcome.listing.statusBadge, "instock");
  assert.equal(
    outcome.listing.freshnessProvenance.identityMethod,
    "wordpress_shortlink_id"
  );
});

test("Lyon Stahl parser drops unsafe agent avatars before broker registration", () => {
  resetBrokerStateForTests();
  const html = lyonFixture().replace(
    "https://lyonstahl.com/wp-content/uploads/team/spencer.png",
    "https://user@lyonstahl.com/wp-content/uploads/team/spencer.png?token=secret"
  );
  const outcome = parseLyonStahlDetail(
    html,
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/",
    "sale",
    { strict: true }
  );
  assert.equal(outcome.kind, "accepted");
  assert.equal(brokers[0].avatarUrl, null);
});

test("Lyon Stahl parser output drops unsafe assets and rejects query-bearing requested identities", () => {
  resetBrokerStateForTests();
  const url =
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/";
  const html = lyonFixture()
    .replaceAll(
      "https://lyonstahl.com/wp-content/uploads/2026/03/property.jpg",
      "https://lyonstahl.com/wp-content/uploads/2026/03/property.jpg?session=synthetic-secret#token"
    )
    .replace(
      "https://lyonstahl.com/wp-content/uploads/team/spencer.png",
      "https://lyonstahl.com/wp-content/uploads/team/spencer.png?session=synthetic-secret#token"
    );
  const outcome = parseLyonStahlDetail(html, url, "sale", { strict: true });
  assert.equal(outcome.kind, "accepted");
  if (outcome.kind !== "accepted") return;
  assert.deepEqual(outcome.listing.photos ?? [], []);
  assert.equal(brokers[0].avatarUrl, null);
  assert.equal(JSON.stringify(outcome.listing).includes("synthetic-secret"), false);
  assert.equal(
    parseLyonStahlDetail(
      lyonFixture(),
      `${url}?session=synthetic-secret`,
      "sale",
      { strict: true }
    ).kind,
    "rejected"
  );
});

test("Lyon Stahl parser excludes terminal rows and holds missing or novel availability", () => {
  const url =
    "https://lyonstahl.com/properties/6789-sabado-tarde-rd-goleta-ca-93117/";
  assert.equal(
    parseLyonStahlDetail(
      lyonFixture({ availability: "https://schema.org/SoldOut" }),
      url,
      "sale",
      { strict: true }
    ).kind,
    "terminal"
  );
  assert.equal(
    parseLyonStahlDetail(
      lyonFixture({ availability: null }),
      url,
      "sale",
      { strict: true }
    ).kind,
    "held"
  );
  assert.equal(
    parseLyonStahlDetail(
      lyonFixture({ availability: "https://schema.org/BackOrder" }),
      url,
      "sale",
      { strict: true }
    ).kind,
    "held"
  );
});

test("Lyon Stahl lease acquisition is explicitly incomplete and performs no network calls", async (t) => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = (async () => {
    calls++;
    return new Response("unexpected", { status: 500 });
  }) as typeof fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const result = await srcLyonStahl("lease", Infinity, false);
  assert.equal(result.totalAvailable, null);
  assert.equal(result.truncated, true);
  assert.deepEqual(result.listings, []);
  assert.equal(calls, 0);
});

test("Lyon Stahl source holds unknown availability, marks coverage incomplete, and never requests PDFs", async (t) => {
  resetBrokerStateForTests();
  const originalFetch = globalThis.fetch;
  const calls: string[] = [];
  const activeUrl = "https://lyonstahl.com/properties/active-sale/";
  const unknownUrl = "https://lyonstahl.com/properties/unknown-status/";
  const responses = new Map<string, string>([
    [
      "https://lyonstahl.com/sitemap.xml",
      `<sitemapindex>
        <sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap>
        <sitemap><loc>https://lyonstahl.com/properties-sitemap2.xml</loc></sitemap>
      </sitemapindex>`,
    ],
    [
      "https://lyonstahl.com/properties-sitemap1.xml",
      `<urlset>
        <url><loc>${activeUrl}</loc></url>
      </urlset>`,
    ],
    [
      "https://lyonstahl.com/properties-sitemap2.xml",
      `<urlset><url><loc>${unknownUrl}</loc></url></urlset>`,
    ],
    [
      activeUrl,
      lyonFixture({
        id: "40001",
        path: "active-sale",
        name: "Active Sale",
      }),
    ],
    [
      unknownUrl,
      lyonFixture({
        id: "40002",
        path: "unknown-status",
        availability: "https://schema.org/BackOrder",
        name: "Unknown Status",
      }),
    ],
  ]);
  globalThis.fetch = (async (input) => {
    const url = String(input);
    calls.push(url);
    const body = responses.get(url);
    if (body === undefined) return new Response("not found", { status: 404 });
    return new Response(body, {
      status: 200,
      headers: {
        "content-type": url.endsWith(".xml") ? "application/xml" : "text/html",
      },
    });
  }) as typeof fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const result = await withLyonClock(t, () => srcLyonStahl("sale", Infinity, false));
  assert.equal(result.totalAvailable, 2);
  assert.equal(result.listings.length, 1);
  assert.equal(result.listings[0].id, "active-sale");
  assert.equal(result.listings[0].lyonStahlPostId, "40001");
  assert.equal(result.truncated, true);
  assert.match(result.note ?? "", /1 detail page\(s\) held/);
  assert.equal(calls.some((url) => /\.pdf(?:$|[?#])/i.test(url)), false);
});

test("Lyon Stahl reports detail acquisition failures separately from parser rejects", async (t) => {
  resetBrokerStateForTests();
  const originalFetch = globalThis.fetch;
  const acceptedUrl = "https://lyonstahl.com/properties/accepted/";
  const identityRejectUrl = "https://lyonstahl.com/properties/identity-reject/";
  const parserExceptionUrl = "https://lyonstahl.com/properties/parser-exception/";
  const heldUrl = "https://lyonstahl.com/properties/held/";
  const terminalUrl = "https://lyonstahl.com/properties/terminal/";
  const notFoundUrl = "https://lyonstahl.com/properties/not-found/";
  const rateLimitedUrl = "https://lyonstahl.com/properties/rate-limited/";
  const details = new Map<string, string>([
    [acceptedUrl, lyonFixture({ id: "42001", path: "accepted", name: "Accepted" })],
    [
      identityRejectUrl,
      lyonFixture({ id: "42002", path: "identity-reject", name: "Identity Reject" })
        .replace(
          'href="https://lyonstahl.com/properties/identity-reject/"',
          'href="https://lyonstahl.com/properties/not-this-listing/"'
        ),
    ],
    [
      parserExceptionUrl,
      lyonFixture({ id: "42007", path: "parser-exception", name: "Parser Exception" })
        .replace('"price": "1800000"', '"price": {"toString": null}'),
    ],
    [
      heldUrl,
      lyonFixture({
        id: "42003",
        path: "held",
        name: "Held",
        availability: "https://schema.org/BackOrder",
      }),
    ],
    [
      terminalUrl,
      lyonFixture({
        id: "42004",
        path: "terminal",
        name: "Terminal",
        availability: "https://schema.org/SoldOut",
      }),
    ],
  ]);
  const sitemap = `<urlset>${[
    acceptedUrl,
    identityRejectUrl,
    parserExceptionUrl,
    heldUrl,
    terminalUrl,
    notFoundUrl,
    rateLimitedUrl,
  ].map((url) => `<url><loc>${url}</loc></url>`).join("")}</urlset>`;
  const calls = new Map<string, number>();
  globalThis.fetch = (async (input) => {
    const url = String(input);
    calls.set(url, (calls.get(url) ?? 0) + 1);
    if (url === "https://lyonstahl.com/sitemap.xml") {
      return new Response(
        `<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap></sitemapindex>`,
        { headers: { "content-type": "application/xml" } }
      );
    }
    if (url === "https://lyonstahl.com/properties-sitemap1.xml") {
      return new Response(sitemap, { headers: { "content-type": "application/xml" } });
    }
    if (url === notFoundUrl) return new Response("not found", { status: 404 });
    if (url === rateLimitedUrl) return new Response("rate limited", { status: 429 });
    const body = details.get(url);
    assert.ok(body, `unexpected source request: ${url}`);
    return new Response(body, { headers: { "content-type": "text/html" } });
  }) as typeof fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  const result = await withLyonClock(t, () => srcLyonStahl("sale", Infinity, false));

  assert.equal(result.totalAvailable, 7);
  assert.deepEqual(result.listings.map((listing) => listing.id), ["accepted"]);
  assert.equal(result.truncated, true);
  assert.match(result.note ?? "", /1 detail page\(s\) held for unknown availability/);
  assert.match(result.note ?? "", /1 terminal detail page\(s\) excluded/);
  assert.match(result.note ?? "", /2 detail page\(s\) failed identity or structure validation/);
  assert.match(result.note ?? "", /2 detail page\(s\) failed acquisition/);
  assert.equal(calls.get(notFoundUrl), 1);
  assert.equal(calls.get(rateLimitedUrl), 3);
});

test("Lyon Stahl source rejects duplicate emitted shortlink IDs across different property URLs", async (t) => {
  resetBrokerStateForTests();
  const originalFetch = globalThis.fetch;
  const one = "https://lyonstahl.com/properties/duplicate-one/";
  const two = "https://lyonstahl.com/properties/duplicate-two/";
  const responses = new Map<string, string>([
    [
      "https://lyonstahl.com/sitemap.xml",
      `<sitemapindex><sitemap><loc>https://lyonstahl.com/properties-sitemap1.xml</loc></sitemap></sitemapindex>`,
    ],
    [
      "https://lyonstahl.com/properties-sitemap1.xml",
      `<urlset><url><loc>${one}</loc></url><url><loc>${two}</loc></url></urlset>`,
    ],
    [one, lyonFixture({ id: "41001", path: "duplicate-one", name: "Duplicate One" })],
    [two, lyonFixture({ id: "41001", path: "duplicate-two", name: "Duplicate Two" })],
  ]);
  globalThis.fetch = (async (input) => {
    const body = responses.get(String(input));
    return new Response(body ?? "not found", {
      status: body === undefined ? 404 : 200,
      headers: {
        "content-type": String(input).endsWith(".xml") ? "application/xml" : "text/html",
      },
    });
  }) as typeof fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });
  await assert.rejects(
    () => withLyonClock(t, () => srcLyonStahl("sale", Infinity, false)),
    /duplicate provider ID 41001/
  );
});

test("Lyon diagnostic samples both filters through one paced transport and preserves explicit offers", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const starts: number[] = [];
  const calls: string[] = [];
  const url = "https://lyonstahl.com/properties/314-n-wilmington-blvd-915-w-c-st-wilmington-ca-90744/";
  const detail = readFileSync(new URL("../../fixtures/lyon-stahl-dual-offer.html", import.meta.url), "utf8");
  t.mock.method(globalThis, "fetch", async (input: string) => {
    starts.push(Date.now());
    calls.push(input);
    if (input === LYON_SEARCH_URLS.sale || input === LYON_SEARCH_URLS.lease) {
      return Response.json([{ permalink: url, status: null, sale_price: "$2,125,000" },
        { permalink: "https://lyonstahl.com/properties/not-selected/" }]);
    }
    assert.equal(input, url);
    return new Response(detail, { headers: { "content-type": "text/html" } });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 1));
  assert.equal(result.runMeta.evidenceOnly, true);
  assert.deepEqual(result.listings, []);
  const page = result.sources[0].retainedObservations[0];
  assert.deepEqual(page.passes.map(pass =>
    [pass.transaction, pass.pageRowCount, pass.combinedProviderTotal, pass.sampleCount]), [
    ["sale", 2, null, 1], ["lease", 2, null, 1],
  ]);
  assert.equal(page.passes[1].filterEvidence?.cardEvidence[0].fields.status, null);
  assert.equal(page.passes[1].filterEvidence?.cardEvidence[0].detailIdentity?.lyonStahlPostId, "40528");
  assert.deepEqual(page.samples.map(sample => (sample as { transactionType: string }).transactionType), ["Sale", "Lease"]);
  assert.equal((page.samples[1] as { salePriceUsd?: number }).salePriceUsd, undefined);
  assert.deepEqual(calls, [LYON_SEARCH_URLS.sale, LYON_SEARCH_URLS.lease, url, url]);
  assert.ok(starts.slice(1).every((start, i) => start - starts[i] >= 10_000));
});

test("Lyon diagnostic preserves observed lease cards without treating their prices as lease Offers", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const leaseCard = "https://lyonstahl.com/properties/lease-card/";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string) => {
    calls.push(input);
    if (input === LYON_SEARCH_URLS.sale) return Response.json([]);
    if (input === LYON_SEARCH_URLS.lease) {
      return Response.json([{ permalink: leaseCard, sale_price: "$5,300,000", status: null }]);
    }
    assert.equal(input, leaseCard);
    // The public detail has identity and visible sale text but no current lease Offer.
    return new Response(`<title>Investment property</title><link rel="canonical" href="${leaseCard}"><link rel="shortlink" href="https://lyonstahl.com/?p=44759">
      <div class="row marginsm"><div class="singleLeftProperties"><div class="propertyShortDesc">
        <h2>3062-3074 W 8th St, Los Angeles, CA 90005</h2><i class="fa fa-map-marker"></i><strong>Los Angeles, CA</strong>
      </div>
      <div class="description-text"><p>Fully leased. Long-term tenants on NNN leases.</p>
        <p hidden>Available for lease</p></div>
      <section class="highlights"><h3>Investment Highlights</h3><ul>
        <li>Fully occupied 8-tenant center.</li><li>Long-Term Tenants on NNN lease structure.</li>
        <li hidden>In-place annual base rental income of $200,000.</li>
      </ul></section>
      <section class="description"><div><h3>Executive Summary</h3></div><div>
        Example broker Alex Sample reports in-place annual base rental income of $321,000.25.
      </div></section></div>
      <aside><section class="description"><h3>Executive Summary</h3>In-place annual base rental income of $10,000.</section></aside>
      <ul class="property-features-sec"><li><strong>Sale Price:</strong> $5,300,000</li></ul></div>`, {
      headers: { "content-type": "text/html" },
    });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 10));
  const page = result.sources[0].retainedObservations[0];
  assert.deepEqual(calls, [LYON_SEARCH_URLS.sale, LYON_SEARCH_URLS.lease, leaseCard]);
  assert.deepEqual(page.samples, []);
  assert.deepEqual(page.passes.map(pass => [pass.transaction, pass.pageRowCount]), [["sale", 0], ["lease", 1]]);
  assert.equal(page.passes[1].filterEvidence?.cardEvidence[0].fields.sale_price, "$5,300,000");
  assert.equal(page.passes[1].filterEvidence?.cardEvidence[0].detailIdentity?.lyonStahlPostId, "44759");
  const observation = page.passes[1].filterEvidence?.detailObservations[0];
  assert.equal(observation?.title, "3062-3074 W 8th St, Los Angeles, CA 90005");
  assert.equal(observation?.location, "Los Angeles, CA");
  assert.equal(observation?.currentMarketStatus, null);
  assert.equal(observation?.oppositeFilterEvidence, true);
  assert.deepEqual(observation?.visibleTransactionEvidence,
    [{ source: "property_features", transaction: "sale", text: "Sale Price: $5,300,000" }]);
  assert.deepEqual(observation?.tenantIncomeEvidence, [
    { source: "property_highlights", kind: "occupancy", text: "Fully occupied 8-tenant" },
    { source: "property_highlights", kind: "existing_tenant_lease_structure", text: "Long-Term Tenants on NNN lease structure" },
    { source: "property_description", kind: "in_place_rental_income", text: "in-place annual base rental income of $321,000.25" },
  ]);
  assert.deepEqual(page.heldOccurrences, [{
    transaction: "lease", url: leaseCard, reason: "detail_not_qualified",
    detail: { kind: "rejected", reason: "missing RealEstateListing JSON-LD" },
  }]);
});

test("Lyon diagnostic separates lease rate text from known status and excludes mismatched detail identity", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const leaseUrl = "https://lyonstahl.com/properties/lease-rate/";
  const wrong = "https://lyonstahl.com/properties/wrong-canonical/";
  const unknown = "https://lyonstahl.com/properties/rental/";
  t.mock.method(globalThis, "fetch", async (input: string) => {
    if (input === LYON_SEARCH_URLS.sale) return Response.json([]);
    if (input === LYON_SEARCH_URLS.lease) return Response.json([leaseUrl, wrong, unknown].map(permalink => ({ permalink })));
    const canonical = input === wrong ? leaseUrl : input;
    return new Response(`<title>Fixture office</title><link rel="canonical" href="${canonical}">
      <link rel="shortlink" href="https://lyonstahl.com/?p=${input === unknown ? 51012 : 51010}">
      <div class="row marginsm"><div class="singleLeftProperties">
        <div class="propertyShortDesc"><h2>Fixture office</h2></div>
        <div class="description-text">${input === unknown
          ? "This property is no longer available for lease."
          : "Freestanding office building available for lease in Inglewood."}</div>
      </div>
      <ul class="property-features-sec"><li><strong>Sale Price:</strong> ${input === unknown ? "Rental" : "$2.95/RSF NNN monthly"}</li></ul>
      </div>`, { headers: { "content-type": "text/html" } });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 3));
  const page = result.sources[0].retainedObservations[0];
  const observations = page.passes[1].filterEvidence?.detailObservations;
  assert.deepEqual(observations?.map(({ url, currentMarketStatus }) => [url, currentMarketStatus]), [
    [leaseUrl, null], [unknown, null],
  ]);
  assert.deepEqual(observations?.[0].visibleTransactionEvidence, [
    { source: "property_features", transaction: "lease", text: "Sale Price: $2.95/RSF NNN monthly" },
    { source: "property_description", transaction: "lease", text: "Freestanding office building available for lease in Inglewood." },
  ]);
  assert.deepEqual(observations?.[1].visibleTransactionEvidence, [
    { source: "property_features", transaction: null, text: "Sale Price: Rental" },
    { source: "property_description", transaction: null, text: "This property is no longer available for lease." },
  ]);
  assert.deepEqual(page.samples, []);
  assert.deepEqual(page.heldOccurrences[1], {
    transaction: "lease", url: wrong, reason: "detail_not_qualified",
    detail: { kind: "rejected", reason: "canonical or WordPress shortlink identity mismatch" },
  });
});

test("Lyon holds conflicting WordPress IDs across accepted and unqualified details while keeping unique peers", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const sale = "https://lyonstahl.com/properties/sale/";
  const alias = "https://lyonstahl.com/properties/sale-alias/";
  const unique = "https://lyonstahl.com/properties/unique/";
  const lease = "https://lyonstahl.com/properties/lease/";
  t.mock.method(globalThis, "fetch", async (input: string) => {
    if (input === LYON_SEARCH_URLS.sale) return Response.json([sale, alias, unique].map(permalink => ({ permalink })));
    if (input === LYON_SEARCH_URLS.lease) return Response.json([{ permalink: lease }]);
    const property = '<div class="singleLeftProperties"><div class="propertyShortDesc"><h2>Fixture property</h2></div></div>';
    const path = new URL(input).pathname.split("/")[2];
    const html = input === lease ? `<title>Fixture property</title><link rel="canonical" href="${input}">
      <link rel="shortlink" href="https://lyonstahl.com/?p=51011">
      ${property}` : lyonFixture({ path, id: input === unique ? "51012" : "51011" }).replace("</body>", `${property}</body>`);
    return new Response(html, { headers: { "content-type": "text/html" } });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 3));
  const page = result.sources[0].retainedObservations[0];
  assert.deepEqual(page.passes.map(pass => pass.filterEvidence?.detailObservations.map(observation => observation.url)), [[unique], []]);
  assert.deepEqual(page.samples.map(sample => (sample as { url: string }).url), [unique]);
  const holds = page.heldOccurrences as Array<{ reason: string; observation?: { url: string }; listing?: { url: string } }>;
  assert.deepEqual(holds.flatMap(hold => hold.observation ? [hold.observation.url] : []), [sale, alias, lease]);
  assert.deepEqual(holds.flatMap(hold => hold.listing ? [hold.listing.url] : []), [sale, alias]);
});

for (const settles of [true, false]) {
  test(`Lyon diagnostic ${settles ? "continues after a settled" : "stops after an unsettled"} 404`, async t => {
    const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
    const first = "https://lyonstahl.com/properties/one/";
    const peer = "https://lyonstahl.com/properties/two/";
    const request = t.mock.method(globalThis, "fetch", async (url: string) => {
      if (url === LYON_SEARCH_URLS.sale) return Response.json([{ permalink: first }, { permalink: peer }]);
      if (url === LYON_SEARCH_URLS.lease) return Response.json([]);
      if (url === first) {
        const body = settles ? null : new ReadableStream({ cancel() { throw new Error("cleanup failed"); } });
        return new Response(body, { status: 404 });
      }
      assert.equal(url, peer);
      return new Response(lyonFixture({ id: "50002", path: "two" }), { headers: { "content-type": "text/html" } });
    });

    const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 2));
    const page = result.sources[0].retainedObservations[0];
    assert.equal(request.mock.callCount(), settles ? 4 : 3);
    assert.equal(page.samples.length, settles ? 1 : 0);
    assert.deepEqual(page.heldOccurrences, [
      { transaction: "sale", url: first, reason: "detail_request_failed", ...(settles ? { status: 404 } : {}) },
      ...(settles ? [] : [{ transaction: "sale", url: peer, reason: "detail_not_attempted" }]),
    ]);
  });
}

test("Lyon samples both inventories and alternates detail requests before a provider pause", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const sale = "https://lyonstahl.com/properties/sale/";
  const lease = "https://lyonstahl.com/properties/lease/";
  const next = "https://lyonstahl.com/properties/another-sale/";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    if (url === LYON_SEARCH_URLS.sale) return Response.json([{ permalink: sale }, { permalink: next }]);
    if (url === LYON_SEARCH_URLS.lease) return Response.json([{ permalink: lease }]);
    return new Response(null, { status: url === sale ? 404 : 429 });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 6));
  const page = result.sources[0].retainedObservations[0];
  assert.deepEqual(calls, [LYON_SEARCH_URLS.sale, LYON_SEARCH_URLS.lease, sale, lease]);
  assert.deepEqual(page.passes.map(pass => pass.pageRowCount), [2, 1]);
  assert.deepEqual(page.heldOccurrences.at(-1), { transaction: "sale", url: next, reason: "detail_not_attempted" });
});

test("Lyon continues past a settled transient detail failure without repeating the request", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const first = "https://lyonstahl.com/properties/first/";
  const peer = "https://lyonstahl.com/properties/two/";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    if (url === LYON_SEARCH_URLS.sale) return Response.json([{ permalink: first }, { permalink: peer }]);
    if (url === LYON_SEARCH_URLS.lease) return Response.json([]);
    if (url === first) throw new TypeError("fetch failed", { cause: { code: "ECONNRESET" } });
    return new Response(lyonFixture({ id: "50002", path: "two" }), { headers: { "content-type": "text/html" } });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 6));
  const page = result.sources[0].retainedObservations[0];
  assert.deepEqual(calls, [LYON_SEARCH_URLS.sale, LYON_SEARCH_URLS.lease, first, peer]);
  assert.equal(page.samples.length, 1);
  assert.deepEqual(page.heldOccurrences, [{ transaction: "sale", url: first, reason: "detail_request_failed" }]);
});

for (const [status, headers] of [
  [429, { "retry-after": "60" }], [403, {}], [302, {}],
  [503, { "retry-after": "60" }], [200, { "cf-mitigated": "challenge" }],
] as const) {
  test(`Lyon preserves a late HTTP ${status} and stops after cancelling its body`, async t => {
    const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
    const first = "https://lyonstahl.com/properties/one/";
    const peer = "https://lyonstahl.com/properties/two/";
    let cancelled = 0;
    const request = t.mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (url === LYON_SEARCH_URLS.sale) return Response.json([{ permalink: first }, { permalink: peer }]);
      if (url === LYON_SEARCH_URLS.lease) return Response.json([]);
      if (url !== first) return new Response(null, { status: 404 });
      return new Promise<Response>(resolve => init?.signal?.addEventListener("abort", () => {
        const body = new ReadableStream({ cancel() { cancelled++; } });
        resolve(new Response(body, { status, headers }));
      }, { once: true }));
    });
    const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 2));
    assert.equal(cancelled, 1);
    assert.equal(request.mock.callCount(), 3);
    assert.deepEqual(result.sources[0].retainedObservations[0].heldOccurrences, [
      { transaction: "sale", url: first, reason: "detail_request_failed", status },
      { transaction: "sale", url: peer, reason: "detail_not_attempted" },
    ]);
  });
}

test("Lyon limits requests without discarding unvisited or repeated card evidence", async t => {
  const { sampleFirstPage } = await import("../../../sources/first-page-sample.js");
  const first = "https://lyonstahl.com/properties/first/";
  const next = "https://lyonstahl.com/properties/next/";
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (url: string) => {
    calls.push(url);
    if (url === LYON_SEARCH_URLS.sale) return Response.json([
      { permalink: first }, { permalink: next, sale_price: "$100", secret: "omit-me" },
      { permalink: next, sale_price: "$200" }, { permalink: "bad", title: "Orphan" },
    ]);
    if (url === LYON_SEARCH_URLS.lease) return Response.json([]);
    return new Response(null, { status: 404 });
  });
  const result = await withLyonClock(t, () => sampleFirstPage("lyon-stahl", 1));
  assert.deepEqual(calls, [LYON_SEARCH_URLS.sale, LYON_SEARCH_URLS.lease, first]);
  const page = result.sources[0].retainedObservations[0];
  const card = page.passes[0].filterEvidence!.cardEvidence[1];
  assert.deepEqual(card.cardIndexes, [1, 2]);
  assert.equal(card.fields.sale_price, "$100");
  assert.deepEqual(card.repeatedFields, [{ sale_price: "$200" }]);
  assert.equal(card.detailIdentity, null);
  assert.deepEqual(page.heldOccurrences[0], {
    transaction: "sale", cardIndex: 3, reason: "invalid_permalink", fields: { title: "Orphan" },
  });
  assert.doesNotMatch(JSON.stringify(result), /omit-me/);
  assert.deepEqual(page.samples, []);
});
