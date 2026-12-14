import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { allBuildoutFeeds, buildoutFeedFor, registeredBuildoutTuples } from "../../../sources/buildout-feeds/index.js";
import { BUILDOUT_ENRICH_CONFIG, strictBuildoutInventoryOpts } from "../../../sources/buildout.js";
import { franklinStreetBuildoutConfig } from "../../../sources/franklin-street.js";

test("shared registry preserves 26 registered tuples and exposes 30 distinct feeds", () => {
  const original = JSON.parse(readFileSync(new URL("../../../data/cre-buildout-sources.json", import.meta.url), "utf8"));
  assert.deepEqual(registeredBuildoutTuples, original);
  assert.equal(allBuildoutFeeds.length, 30);
  assert.equal(new Set(allBuildoutFeeds.map((feed) => feed.sourceKey)).size, 29);
  assert.equal(new Set(allBuildoutFeeds.map((feed) => feed.pluginKey)).size, 30);
  assert.equal(new Set(allBuildoutFeeds.map((feed) => feed.feedKey)).size, 30);
  assert.equal(buildoutFeedFor("franklin-street"), null);
  assert.equal(buildoutFeedFor("svn", "lee-associates"), null);
  assert.equal(buildoutFeedFor("unknown"), null);
});

test("McGraw resolves to its exact publisher feed and listing host", () => {
  assert.deepEqual(buildoutFeedFor("mcgraw-commercial"), {
    sourceKey: "mcgraw-commercial",
    company: "McGraw Commercial Properties",
    pluginKey: "fb6d5eb760cb093c1ca0cb3172e37f523eb6a05f",
    listingsPage: "https://www.mcgrawcp.com/commercial-listings",
    detailHost: "www.mcgrawcp.com",
    feedKey: "mcgraw-commercial",
  });
});

test("core SVN and Lee bindings exactly match the existing collection routes", () => {
  assert.deepEqual(buildoutFeedFor("svn"), {
    sourceKey: "svn", company: "SVN", pluginKey: "b933480474026c41d248b77156c84aef37dcac68",
    listingsPage: "https://svn.com/properties/", detailHost: "svn.com", feedKey: "svn",
  });
  assert.deepEqual(buildoutFeedFor("lee-associates"), {
    sourceKey: "lee-associates", company: "Lee & Associates", pluginKey: "9a64a93980aeae8db347e72cdfa8ca61017acc9a",
    listingsPage: "https://www.lee-associates.com/properties/", detailHost: "www.lee-associates.com", feedKey: "lee-associates",
  });
});

test("SVN and Lee retain strict inventory settings and their pinned detail hosts", () => {
  for (const [sourceKey, pageConcurrency] of [["svn", 1], ["lee-associates", 3]] as const) {
    const feed = buildoutFeedFor(sourceKey)!;
    assert.deepEqual(strictBuildoutInventoryOpts(feed), {
      preferDirectJson: true,
      directReferer: feed.listingsPage,
      inventorySort: "created_at asc, id asc",
      pageConcurrency,
      requireCompletePages: true,
      cacheSlug: sourceKey,
      usePageCache: true,
      recoveryPasses: 1,
      recoveryCooldownMs: 15000,
      maxRecoveryPages: 60,
    });
    assert.deepEqual(BUILDOUT_ENRICH_CONFIG[sourceKey], {
      pluginKey: feed.pluginKey,
      host: feed.detailHost,
      listingHosts: [feed.detailHost],
      company: feed.company,
    });
  }
  assert.deepEqual(Object.keys(BUILDOUT_ENRICH_CONFIG), ["svn", "lee-associates"]);
});

test("Franklin sale and lease maintain distinct public feeds and original pacing", () => {
  for (const [tx, key] of [["sale", "a234450b432b2b2bebc1ace7e6f692e4489bde70"],
    ["lease", "2f82fcd26667c4b0126d0084938ffa265f05fa4a"]] as const) {
    const feedKey = `franklin-street-${tx}`;
    const feed = buildoutFeedFor("franklin-street", feedKey);
    assert.equal(feed?.pluginKey, key);
    assert.equal(feed?.feedKey, feedKey);
    const config = franklinStreetBuildoutConfig(tx);
    assert.deepEqual(config, {
      company: "Franklin Street", pluginKey: key, listingsPage: "https://www.franklinst.com/properties/",
      opts: { preferDirectJson: true, inventorySort: "created_at asc, id asc", directReferer: "https://www.franklinst.com/properties/",
        pageConcurrency: 1, requireCompletePages: true, cacheSlug: feedKey, usePageCache: true,
        recoveryPasses: 1, recoveryCooldownMs: 15000, maxRecoveryPages: 30 },
    });
  }
});
