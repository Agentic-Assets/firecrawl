import assert from "node:assert/strict";
import test from "node:test";
import {
  assertFoundryUniqueProviderIds,
  classifyFoundryStatus,
  foundryAssetUrl,
  foundryPropertySitemaps,
  foundryPropertyUrls,
  foundryProviderIdentity,
  parseFoundryCommercialDetail,
  srcFoundryCommercial,
} from "../../../sources/foundry-commercial.js";

type FoundryFixtureOptions = {
  id?: string;
  path?: string;
  status?: string;
  title?: string;
  transactionNote?: string | null;
};

function foundryFixture(options: FoundryFixtureOptions = {}): string {
  const id = options.id ?? "23716";
  const path = options.path ?? "offices-at-wade-park-wade-ii";
  const status = options.status ?? "For Lease";
  const title = options.title ?? "Offices at Wade Park | Wade II";
  const transactionNote = options.transactionNote ?? null;
  const url = `https://www.foundrycommercial.com/property/${path}/`;
  return `
    <html>
      <head>
        <link rel="canonical" href="${url}">
        <link rel="shortlink" href="https://www.foundrycommercial.com/?p=${id}">
        <meta property="og:title" content="${title}">
        <meta property="og:url" content="${url}">
        <meta property="og:image"
          content="https://www.foundrycommercial.com/wp-content/uploads/wade-two.jpg">
        <meta property="article:modified_time" content="2026-07-30T15:03:00+00:00">
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "RealEstateListing",
            "name": "${title}",
            "url": "${url}",
            "description": "LEED Gold office building",
            "image": [
              "https://www.foundrycommercial.com/wp-content/uploads/wade-two.jpg"
            ],
            "mainEntity": {
              "@type": "Accommodation",
              "additionalType": "Office",
              "address": {
                "@type": "PostalAddress",
                "streetAddress": "5430 Wade Park Boulevard, Raleigh, NC, USA"
              },
              "geo": {
                "@type": "GeoCoordinates",
                "latitude": 35.8077617,
                "longitude": -78.7290377
              },
              "floorSize": {
                "@type": "QuantitativeValue",
                "value": 16464,
                "unitCode": "FTK"
              }
            }
          }
        </script>
      </head>
      <body class="single-property postid-${id}">
        <section class="hero--property">
          <h1>${title}</h1>
          <ul class="property-notes">
            <li>${status}</li>
            ${transactionNote ? `<li>${transactionNote}</li>` : ""}
            <li>office</li>
            <li>5430 Wade Park Boulevard Raleigh, North Carolina 27607</li>
          </ul>
          <a class="brochure-download-button"
            href="https://www.foundrycommercial.com/wp-content/uploads/wade-two.pdf">
            Download Brochure
          </a>
        </section>
        <section id="property-overview">
          <p class="property-description">LEED Gold office building</p>
          <table>
            <tr><th>Space Available</th><td>16,464</td></tr>
            <tr><th>Lease Rate</th><td>$32.00/SF/YR</td></tr>
          </table>
        </section>
      </body>
    </html>`;
}

test("Foundry sitemap parsers keep only same-host HTML property details", () => {
  assert.deepEqual(
    foundryPropertySitemaps(`
      <sitemapindex>
        <sitemap><loc>https://www.foundrycommercial.com/post-sitemap.xml</loc></sitemap>
        <sitemap><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemap>
        <sitemap><loc>https://foundrycommercial.com/property-sitemap2.xml</loc></sitemap>
        <sitemap><loc>https://example.com/post-sitemap.xml</loc></sitemap>
      </sitemapindex>
    `),
    [
      "https://www.foundrycommercial.com/property-sitemap.xml",
      "https://foundrycommercial.com/property-sitemap2.xml",
    ]
  );
  assert.deepEqual(
    foundryPropertyUrls(`
      <urlset>
        <url><loc>https://www.foundrycommercial.com/property/alpha/</loc></url>
        <url><loc>https://www.foundrycommercial.com/property/alpha/</loc></url>
      </urlset>
    `),
    ["https://www.foundrycommercial.com/property/alpha/"]
  );
});

test("Foundry sitemap parsing rejects malformed structure, unsafe URLs, and empty property snapshots", () => {
  assert.throws(
    () => foundryPropertySitemaps("<urlset><url><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></url></urlset>"),
    /sitemapindex root/
  );
  assert.throws(
    () => foundryPropertySitemaps("<sitemapindex><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemapindex>"),
    /sitemap child/
  );
  assert.throws(
    () => foundryPropertyUrls("<urlset><url><loc>https://example.com/property/foreign/</loc></url></urlset>"),
    /URL 0 is invalid/
  );
  assert.throws(
    () => foundryPropertyUrls("<urlset><url><loc>http://www.foundrycommercial.com/property/insecure/</loc></url></urlset>"),
    /URL 0 is invalid/
  );
  assert.throws(
    () => foundryPropertyUrls("<urlset><url><loc>https://user@www.foundrycommercial.com/property/credentialed/</loc></url></urlset>"),
    /URL 0 is invalid/
  );
  assert.throws(
    () => foundryPropertyUrls("<urlset><url><loc>https://www.foundrycommercial.com:8443/property/ported/</loc></url></urlset>"),
    /URL 0 is invalid/
  );
  assert.throws(
    () =>
      foundryPropertyUrls(
        `<urlset>
          <url><loc>https://www.foundrycommercial.com/property/valid/</loc></url>
          <url><loc>https://example.com/property/invalid/</loc></url>
        </urlset>`
      ),
    /URL 1 is invalid/
  );
  for (const unsafe of [
    "https://example.com/property-sitemap2.xml",
    "http://www.foundrycommercial.com/property-sitemap2.xml",
    "https://user@www.foundrycommercial.com/property-sitemap2.xml",
    "https://www.foundrycommercial.com:8443/property-sitemap2.xml",
    "https://www.foundrycommercial.com/property-sitemap2.xml?session=synthetic-secret",
    "https://www.foundrycommercial.com/property-sitemap2.xml#synthetic-secret",
    "javascript:property-sitemap2.xml",
  ]) {
    assert.throws(
      () =>
        foundryPropertySitemaps(
          `<sitemapindex>
            <sitemap><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemap>
            <sitemap><loc>${unsafe}</loc></sitemap>
          </sitemapindex>`
        ),
      /property loc 1 is invalid/
    );
  }
  for (const unsafe of [
    "https://www.foundrycommercial.com/property/query/?session=synthetic-secret",
    "https://www.foundrycommercial.com/property/fragment/#synthetic-secret",
  ]) {
    assert.throws(
      () => foundryPropertyUrls(`<urlset><url><loc>${unsafe}</loc></url></urlset>`),
      /URL 0 is invalid/
    );
  }
});

test("Foundry asset URLs preserve benign queries and reject unsafe or sensitive URLs", () => {
  assert.equal(
    foundryAssetUrl("https://cdn.example.com/brochure.pdf?ver=2&w=1200"),
    "https://cdn.example.com/brochure.pdf?ver=2&w=1200"
  );
  for (const unsafe of [
    "http://www.foundrycommercial.com/wp-content/photo.jpg",
    "https://user@www.foundrycommercial.com/wp-content/photo.jpg",
    "https://www.foundrycommercial.com:8443/wp-content/photo.jpg",
    "https://www.foundrycommercial.com/wp-content/photo.jpg?session=secret",
    "https://www.foundrycommercial.com/wp-content/photo.jpg?download_token=secret",
    "https://www.foundrycommercial.com/wp-content/photo.jpg?X-Amz-Signature=secret",
    "https://www.foundrycommercial.com/wp-content/photo.jpg?ver=2&ver=3",
    "https://www.foundrycommercial.com/wp-content/photo.jpg?w=0",
    "https://www.foundrycommercial.com/wp-content/photo.jpg#token=secret",
  ]) {
    assert.equal(foundryAssetUrl(unsafe), null);
  }
});

test("Foundry emitted provider IDs must be unique", () => {
  assert.doesNotThrow(() =>
    assertFoundryUniqueProviderIds([{ id: "property/first", foundryPostId: "1" }, { id: "property/second", foundryPostId: "2" }])
  );
  assert.throws(
    () => assertFoundryUniqueProviderIds([{ id: "property/first", foundryPostId: "1" }, { id: "property/second", foundryPostId: "1" }]),
    /duplicate provider ID 1/
  );
});

test("Foundry rejects the run when any indexed property sitemap has no valid snapshot", async (t) => {
  const originalFetch = globalThis.fetch;
  const responses = new Map<string, string>([
    [
      "https://www.foundrycommercial.com/sitemap.xml",
      `<sitemapindex>
        <sitemap><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemap>
        <sitemap><loc>https://www.foundrycommercial.com/property-sitemap2.xml</loc></sitemap>
      </sitemapindex>`,
    ],
    [
      "https://www.foundrycommercial.com/property-sitemap.xml",
      `<urlset><url><loc>https://www.foundrycommercial.com/property/valid/</loc></url></urlset>`,
    ],
    [
      "https://www.foundrycommercial.com/property-sitemap2.xml",
      `<urlset><url><loc>https://example.com/property/not-foundry/</loc></url></urlset>`,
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
    () => srcFoundryCommercial("sale", Infinity, false),
    /property-sitemap2\.xml is invalid/
  );
});

test("Foundry status policy is explicit and holds unknown values", () => {
  assert.deepEqual(classifyFoundryStatus("For Sale").tenures, ["sale"]);
  assert.deepEqual(classifyFoundryStatus("For Sale / Lease").tenures, ["sale", "lease"]);
  assert.equal(classifyFoundryStatus("Closed").disposition, "terminal");
  assert.equal(classifyFoundryStatus("Available").disposition, "active");
  assert.deepEqual(classifyFoundryStatus("Available").tenures, []);
  assert.equal(classifyFoundryStatus("Temporarily Paused").disposition, "held");
  assert.equal(classifyFoundryStatus(null).disposition, "held");
});

test("Foundry provider identity requires matching canonical and numeric shortlink", () => {
  const url =
    "https://www.foundrycommercial.com/property/offices-at-wade-park-wade-ii/";
  assert.equal(foundryProviderIdentity(foundryFixture(), url), "23716");
  assert.equal(
    foundryProviderIdentity(
      foundryFixture().replace(
        "/property/offices-at-wade-park-wade-ii/",
        "/property/different-page/"
      ),
      url
    ),
    null
  );
  assert.equal(
    foundryProviderIdentity(
      foundryFixture().replace("?p=23716", "?post=23716"),
      url
    ),
    null
  );
  for (const shortlink of [
    "https://foundrycommercial.com/?p=23716",
    "http://www.foundrycommercial.com/?p=23716",
    "https://user@www.foundrycommercial.com/?p=23716",
    "https://www.foundrycommercial.com:8443/?p=23716",
    "https://www.foundrycommercial.com/property/?p=23716",
    "https://www.foundrycommercial.com/?p=23716&p=23716",
    "https://www.foundrycommercial.com/?p=23716&preview=true",
    "https://www.foundrycommercial.com/?p=0",
    "https://www.foundrycommercial.com/?p=9007199254740992",
    "https://www.foundrycommercial.com/?p=23716#preview",
    "/?p=23716",
  ]) {
    assert.equal(
      foundryProviderIdentity(
        foundryFixture().replace(
          "https://www.foundrycommercial.com/?p=23716",
          shortlink
        ),
        url
      ),
      null
    );
  }
});

test("Foundry parser combines stable identity, JSON-LD, and provider DOM without fetching brochure PDFs", () => {
  const url =
    "https://www.foundrycommercial.com/property/offices-at-wade-park-wade-ii/";
  const outcome = parseFoundryCommercialDetail(foundryFixture(), url, "lease", {
    strict: true,
    inventoryObservedAt: "2026-07-30T16:00:00.000Z",
    detailObservedAt: "2026-07-30T16:01:00.000Z",
  });
  assert.equal(outcome.kind, "accepted");
  if (outcome.kind !== "accepted") return;
  assert.equal(outcome.listing.id, "property/offices-at-wade-park-wade-ii");
  assert.equal(outcome.listing.foundryPostId, "23716");
  assert.equal(outcome.listing.name, "Offices at Wade Park | Wade II");
  assert.equal(outcome.listing.transactionType, "Lease");
  assert.equal(outcome.listing.assetType, "Office");
  assert.equal(outcome.listing.street, "5430 Wade Park Boulevard");
  assert.equal(outcome.listing.city, "Raleigh");
  assert.equal(outcome.listing.state, "NC");
  assert.equal(outcome.listing.buildingSizeSqft, 16464);
  assert.equal(outcome.listing.statusBadge, "for lease");
  assert.equal(outcome.listing.brochures[0].url.endsWith(".pdf"), true);
  assert.equal(
    outcome.listing.freshnessProvenance.identityMethod,
    "wordpress_shortlink_id"
  );
});

test("Foundry parser output drops unsafe asset URLs and rejects query-bearing requested identities", () => {
  const url =
    "https://www.foundrycommercial.com/property/offices-at-wade-park-wade-ii/";
  const html = foundryFixture()
    .replaceAll(
      "https://www.foundrycommercial.com/wp-content/uploads/wade-two.jpg",
      "https://www.foundrycommercial.com/wp-content/uploads/wade-two.jpg?session=synthetic-secret#token"
    )
    .replace(
      "https://www.foundrycommercial.com/wp-content/uploads/wade-two.pdf",
      "https://www.foundrycommercial.com/wp-content/uploads/wade-two.pdf?session=synthetic-secret#token"
    );
  const outcome = parseFoundryCommercialDetail(html, url, "lease", { strict: true });
  assert.equal(outcome.kind, "accepted");
  if (outcome.kind !== "accepted") return;
  assert.deepEqual(outcome.listing.photos ?? [], []);
  assert.deepEqual(outcome.listing.brochures ?? [], []);
  assert.equal(JSON.stringify(outcome.listing).includes("synthetic-secret"), false);
  assert.equal(
    parseFoundryCommercialDetail(
      foundryFixture(),
      `${url}?session=synthetic-secret`,
      "lease",
      { strict: true }
    ).kind,
    "rejected"
  );
});

test("Foundry parser excludes terminal pages and holds unknown or tenure-ambiguous pages", () => {
  const base = "https://www.foundrycommercial.com/property/example/";
  assert.equal(
    parseFoundryCommercialDetail(
      foundryFixture({ path: "example", status: "Closed" }),
      base,
      "sale",
      { strict: true }
    ).kind,
    "terminal"
  );
  assert.equal(
    parseFoundryCommercialDetail(
      foundryFixture({ path: "example", status: "Temporarily Paused" }),
      base,
      "sale",
      { strict: true }
    ).kind,
    "held"
  );
  assert.equal(
    parseFoundryCommercialDetail(
      foundryFixture({ path: "example", status: "Available" }),
      base,
      "sale",
      { strict: true }
    ).kind,
    "held"
  );
  assert.equal(
    parseFoundryCommercialDetail(
      foundryFixture({
        path: "example",
        status: "Available",
        transactionNote: "For Sale",
      }),
      base,
      "sale",
      { strict: true }
    ).kind,
    "accepted"
  );
  assert.equal(
    parseFoundryCommercialDetail(foundryFixture(), "https://www.foundrycommercial.com/property/offices-at-wade-park-wade-ii/", "sale", {
      strict: true,
    }).kind,
    "other_tenure"
  );
});

test("Foundry recognizes a single explicit transaction in the matching property title when available", () => {
  // Sanitize the title/status layout observed on Foundry's 4001 35th St N and Dalton Avenue pages.
  for (const [title, transaction, other, expected] of [
    ["4001 35th St N – For Sale", "sale", "lease", "Sale"],
    ["Dalton Avenue – Outside Storage For Lease", "lease", "sale", "Lease"],
  ] as const) {
    const url = "https://www.foundrycommercial.com/property/example/";
    const html = foundryFixture({ path: "example", status: "Available", title });
    const outcome = parseFoundryCommercialDetail(html, url, transaction, { strict: true });
    assert.equal(outcome.kind, "accepted");
    assert.equal(outcome.listing.transactionType, expected);
    assert.equal(outcome.listing.statusBadge, "available");
    assert.equal(outcome.listing.foundryPostId, "23716");
    assert.equal(outcome.listing.extraFacts.providerTenureSource, "property_title");
    assert.equal(parseFoundryCommercialDetail(html, url, other, { strict: true }).kind, "other_tenure");
  }
});

test("Foundry reads explicit offer labels in the available property's banner", () => {
  const url = "https://www.foundrycommercial.com/property/example/";
  const cases = [
    { title: "Industrial Building", note: "Available for Sale", label: "Available for Sale", sale: true, lease: false },
    { title: "Retail Building", note: "Available for lease", label: "Available for lease", sale: false, lease: true },
    { title: "Available for Sublease: One Plaza", note: null, label: "Available for Sublease", sale: false, lease: true },
    { title: "Office Park – SUBLEASE", note: null, label: "SUBLEASE", sale: false, lease: true },
    { title: "FOR LEASE or SALE | Storage Yard", note: null, label: "FOR LEASE or SALE", sale: true, lease: true },
  ];
  for (const { title, note, label, ...included } of cases) {
    const html = foundryFixture({ path: "example", status: "Available", title, transactionNote: note });
    for (const tx of ["sale", "lease"] as const) {
      const outcome = parseFoundryCommercialDetail(html, url, tx, { strict: true });
      if (!included[tx]) {
        assert.equal(outcome.kind, "other_tenure", title);
        continue;
      }
      assert.equal(outcome.kind, "accepted", title);
      assert.equal(outcome.listing.statusBadge, "available");
      assert.equal(outcome.listing.extraFacts.providerTenureSource, note ? "property_notes" : "property_title");
      assert.equal(outcome.listing.extraFacts.providerTenureText, label);
      assert.equal(outcome.listing.leaseRateText, tx === "lease" ? "$32.00/SF/YR" : undefined);
    }
  }
});

test("Foundry keeps banner labels held when identity, availability or tenure disagrees", () => {
  const url = "https://www.foundrycommercial.com/property/example/";
  const fixture = foundryFixture({ path: "example", status: "Available", transactionNote: "Available for Sale" });
  const conflictingFacet = {
    option: "lease" as const, postId: "23716", sourceUrl: "https://www.foundrycommercial.com/properties/?_salelease_options=lease",
    observedAt: "2026-12-14T00:00:00Z", responseSha256: "a".repeat(64),
  };
  for (const html of [
    fixture.replace("postid-23716", "postid-23717"),
    fixture.replace("class=\"hero--property\"", "class=\"header\""),
    fixture.replace("<li>Available for Sale</li>", "<li hidden>Available for Sale</li>"),
    fixture.replace("class=\"hero--property\"", "class=\"hero--property\" style=\"display: NOne !important\""),
    fixture.replace("<ul class=\"property-notes\">", "<ul class=\"property-notes\" aria-hidden=\" TRUE \">"),
    fixture.replace("<li>Available for Sale</li>", "<li>Available for <span style=\"visibility: hidden\">Sale</span></li>"),
    fixture.replace("<li>Available</li>", "<li><span hidden>Available</span></li>"),
    fixture.replace("<li>Available for Sale</li>", "<li>Available for Sale</li><li>Available for Lease</li>"),
    fixture.replace("<li>Available for Sale</li>", "<li>Available for Sale</li><li>Fully Leased</li>"),
    fixture.replace("<li>Available</li>", "<li>Under Contract</li>"),
    fixture.replace("<li>Available for Sale</li>", "<li>17,000 SF Available</li>"),
    foundryFixture({ path: "example", status: "Available", title: "FOR LEASE | Storage Yard", transactionNote: "Available for Sale" }),
  ]) {
    assert.equal(parseFoundryCommercialDetail(html, url, "sale", { strict: true }).kind, "held");
  }
  for (const conflict of [conflictingFacet, null]) {
    const facets = new Map([["23716", conflict]]);
    assert.equal(parseFoundryCommercialDetail(fixture, url, "sale", { strict: true, facets }).kind, "held");
  }
  const validNote = fixture.replace("<li>Available for Sale</li>", "<li><span aria-hidden=\"true\">▶</span>Available for Sale</li>");
  assert.equal(parseFoundryCommercialDetail(validNote, url, "sale", { strict: true }).kind, "accepted");
  const hiddenTitle = foundryFixture({ path: "example", status: "Available", title: "FOR SALE | Storage Yard" })
    .replace("<h1>FOR SALE", "<h1><span style=\"display:none\">FOR SALE</span>");
  assert.equal(parseFoundryCommercialDetail(hiddenTitle, url, "sale", { strict: true }).kind, "held");
});

test("Foundry uses explicit title tenure when its stated city and state match the listing address", () => {
  // These title and address layouts appeared in the retained Foundry attempt.
  const url = "https://www.foundrycommercial.com/property/example/";
  for (const [title, street, transaction, opposite, expected] of [
    ["Religious Property for Sale in Belmont, NH", "304 Laconia Road, Belmont, NH, USA", "sale", "lease", "Sale"],
    ["Religious/Educational Space for Lease in Palm Springs, CA", "1020 East Ramon Road, Palm Springs, CA, USA", "lease", "sale", "Lease"],
  ] as const) {
    const fixture = foundryFixture({ path: "example", status: "Available", title });
    const html = fixture.replace("5430 Wade Park Boulevard, Raleigh, NC, USA", street);
    assert.notEqual(html, fixture);
    const result = parseFoundryCommercialDetail(html, url, transaction, { strict: true });
    assert.equal(result.kind, "accepted");
    assert.equal(result.listing.transactionType, expected);
    assert.equal(result.listing.extraFacts.providerTenureSource, "property_title");
    assert.equal(parseFoundryCommercialDetail(html, url, opposite, { strict: true }).kind, "other_tenure");
  }

  for (const title of [
    "Building 2 For Lease in Durham, NC",
    "Building 2 For Lease in Raleigh, VA",
    "Building 2 For Lease in Downtown Raleigh, NC",
    "Building 2 For Lease in Raleigh, NC or For Sale",
    "Building 2 is Not For Lease in Raleigh, NC",
  ]) {
    const html = foundryFixture({ path: "example", status: "Available", title });
    assert.equal(parseFoundryCommercialDetail(html, url, "lease", { strict: true }).kind, "held", title);
  }
});
test("Foundry leaves unavailable, ambiguous, and mismatched title evidence held or rejected", () => {
  const url = "https://www.foundrycommercial.com/property/example/";
  const title = "Building 2 For Lease";
  const matching = foundryFixture({ path: "example", status: "Available", title });
  const differentHeading = matching.replace("<h1>Building 2 For Lease</h1>", "<h1>Building 2 For Sale</h1>");
  const duplicateListing = matching.replace(/<script type="application\/ld\+json">[\s\S]+?<\/script>/, "$&\n$&");
  const differentListingUrl = matching.replace(
    '"url": "https://www.foundrycommercial.com/property/example/"',
    '"url": "https://www.foundrycommercial.com/property/other/"'
  );
  assert.notEqual(differentHeading, matching);
  assert.notEqual(duplicateListing, matching);
  assert.notEqual(differentListingUrl, matching);

  for (const [html, state] of [
    [differentHeading, "held"],
    [duplicateListing, "held"],
    [differentListingUrl, "rejected"],
    [foundryFixture({ path: "example", status: "Closed", title }), "terminal"],
    [foundryFixture({ path: "example", status: "1,632 - 2,482 +/- RSF", title }), "held"],
    [foundryFixture({ path: "example", status: "Available", title, transactionNote: "Available for sale" }), "held"],
    [foundryFixture({ path: "example", status: "Available", title: "Building 2 For Sale or For Lease" }), "held"],
    [foundryFixture({ path: "example", status: "Available", title: "Building 2 is Not For Lease" }), "held"],
  ] as const) {
    assert.equal(parseFoundryCommercialDetail(html, url, "lease", { strict: true }).kind, state);
  }
});
test("Foundry source holds unknown status, marks coverage incomplete, and never requests PDFs", async (t) => {
  const originalFetch = globalThis.fetch;
  const calls: string[] = [];
  const activeUrl = "https://www.foundrycommercial.com/property/active-sale/";
  const unknownUrl = "https://www.foundrycommercial.com/property/unknown-status/";
  const responses = new Map<string, string>([
    [
      "https://www.foundrycommercial.com/sitemap.xml",
      `<sitemapindex>
        <sitemap><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemap>
      </sitemapindex>`,
    ],
    [
      "https://www.foundrycommercial.com/property-sitemap.xml",
      `<urlset>
        <url><loc>${activeUrl}</loc></url>
        <url><loc>${unknownUrl}</loc></url>
      </urlset>`,
    ],
    [
      activeUrl,
      foundryFixture({
        id: "30001",
        path: "active-sale",
        status: "For Sale",
        title: "Active Sale",
      }),
    ],
    [
      unknownUrl,
      foundryFixture({
        id: "30002",
        path: "unknown-status",
        status: "Temporarily Paused",
        title: "Unknown Status",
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

  const result = await srcFoundryCommercial("sale", Infinity, false);
  assert.equal(result.totalAvailable, 2);
  assert.equal(result.listings.length, 1);
  assert.equal(result.listings[0].id, "property/active-sale");
  assert.equal(result.listings[0].foundryPostId, "30001");
  assert.equal(result.truncated, true);
  assert.match(result.note ?? "", /1 detail page\(s\) held/);
  assert.equal(calls.some((url) => /\.pdf(?:$|[?#])/i.test(url)), false);
});

test("Foundry source rejects duplicate emitted shortlink IDs across different property URLs", async (t) => {
  const originalFetch = globalThis.fetch;
  const one = "https://www.foundrycommercial.com/property/duplicate-one/";
  const two = "https://www.foundrycommercial.com/property/duplicate-two/";
  const responses = new Map<string, string>([
    [
      "https://www.foundrycommercial.com/sitemap.xml",
      `<sitemapindex><sitemap><loc>https://www.foundrycommercial.com/property-sitemap.xml</loc></sitemap></sitemapindex>`,
    ],
    [
      "https://www.foundrycommercial.com/property-sitemap.xml",
      `<urlset><url><loc>${one}</loc></url><url><loc>${two}</loc></url></urlset>`,
    ],
    [one, foundryFixture({ id: "31001", path: "duplicate-one", status: "For Sale" })],
    [two, foundryFixture({ id: "31001", path: "duplicate-two", status: "For Sale" })],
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
    () => srcFoundryCommercial("sale", Infinity, false),
    /duplicate provider ID 31001/
  );
});

test("Foundry ranks only unguarded capped detail samples by published sitemap modification", async (t) => {
  const host = "https://www.foundrycommercial.com";
  const index = `${host}/sitemap.xml`;
  const firstSitemap = `${host}/property-sitemap.xml`;
  const secondSitemap = `${host}/property-sitemap2.xml`;
  const older = `${host}/property/older/`;
  const undated = `${host}/property/undated/`;
  const recent = `${host}/property/recent/`;
  const documents = new Map([
    [index, `<sitemapindex><sitemap><loc>${firstSitemap}</loc></sitemap><sitemap><loc>${secondSitemap}</loc></sitemap></sitemapindex>`],
    [firstSitemap, `<urlset><url><loc>${older}</loc><lastmod>2023-03-02</lastmod></url><url><loc>${undated}</loc><lastmod>unknown</lastmod></url></urlset>`],
    [secondSitemap, `<urlset><url><loc>${recent}</loc><lastmod>2026-12-11T20:26:48+00:00</lastmod></url></urlset>`],
    [older, foundryFixture({ id: "31001", path: "older", status: "For Sale" })],
    [undated, foundryFixture({ id: "31002", path: "undated", status: "For Sale" })],
    [recent, foundryFixture({ id: "31003", path: "recent", status: "For Sale" })],
  ]);
  const requests: string[] = [];
  t.mock.method(globalThis, "fetch", async (input: string | URL | Request) => {
    const url = String(input);
    requests.push(url);
    return new Response(documents.get(url), {
      status: documents.has(url) ? 200 : 404,
      headers: { "content-type": url.endsWith(".xml") ? "application/xml" : "text/html" },
    });
  });

  const sample = await srcFoundryCommercial("sale", 1, false);
  assert.deepEqual(sample.listings.map((listing) => listing.url), [recent]);
  assert.equal(sample.totalAvailable, 3);
  assert.equal(sample.truncated, true);
  assert.match(sample.note ?? "", /by latest sitemap modification/);
  assert.deepEqual(requests.filter((url) => !url.endsWith(".xml")), [recent]);

  const cappedMonitor = await srcFoundryCommercial("sale", 1, true);
  const complete = await srcFoundryCommercial("sale", Infinity, false);
  assert.deepEqual(cappedMonitor.listings.map((listing) => listing.url), [older]);
  assert.deepEqual(complete.listings.map((listing) => listing.url), [older, undated, recent]);
  assert.equal(complete.truncated, false);

  const previousGeneration = process.env.CRE_REFRESH_GENERATION;
  process.env.CRE_REFRESH_GENERATION = "foundry-sampling-test";
  try {
    const guarded = await srcFoundryCommercial("sale", 1, false);
    assert.deepEqual(guarded.listings.map((listing) => listing.url), [older]);
  } finally {
    if (previousGeneration === undefined) delete process.env.CRE_REFRESH_GENERATION;
    else process.env.CRE_REFRESH_GENERATION = previousGeneration;
  }
});
