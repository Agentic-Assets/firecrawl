/** Diagnostics only. No inventory proof, staging, writes, or lifecycle authority. */
import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { brokers } from "../lib/broker.js";
import { flags } from "../lib/config.js";
import { observationNow } from "../lib/observation-clock.js";
import type { Tx } from "../types.js";
import { scrapeRaw } from "../lib/scrape.js";
import {
  JLL_INVESTOR_DETAIL_WAIT_MS, JLL_INVESTOR_SEARCH_URL, enrichJllInvestorListing, jllInvestorBuildId,
  jllInvestorSearchCountryClassification, jllInvestorSearchListing, parseJllInvestorSearchPage,
} from "./jll-investor.js";
import {
  LYON_STAHL_SITEMAP_URL, lyonStahlFetchText, lyonStahlPacedFetch, lyonStahlPropertySitemaps,
  lyonStahlPropertyUrls, parseLyonStahlDetail,
} from "./lyon-stahl.js";
import { sampleBuildout } from "./buildout.js";
import { captureFranklinPage } from "./franklin-street-evidence.js";
import { projectFranklinSiteCards } from "./franklin-site-cards.js";
import {
  DAUM_SEARCH_URL, DaumPoliteTransport, daumBelongsToTx, mapDaumListing,
  parseDaumDetail, parseDaumSearchPage, resolveDaumTenure,
} from "./daum-commercial.js";
import {
  mapPyramidListing, parsePyramidDetail, pyramidAbsoluteUrl, pyramidFetch,
  pyramidInventoryUrl, pyramidTransaction,
} from "./pyramid-brokerage.js";

type SamplePass = {
  transaction: Tx | "both";
  method: string;
  combinedProviderTotal: number | null;
  pageRowCount: number;
  sampleOffset: number;
  sampleCount: number;
  publisherIndex?: { basis: string; referencedListings: number };
};

// Keep per-record failures local. Stop further requests for the site on an
// unresolved transport error or refusal, retaining every unattempted peer.
async function sampleDetails<T>(
  selected: T[], held: unknown[], fetchBody: (row: T) => Promise<string | undefined>,
  project: (row: T, body: string) => void,
) {
  for (const [index, row] of selected.entries()) {
    let body;
    try { body = await fetchBody(row); }
    catch (error) {
      held.push({ row, reason: "detail_request_failed" });
      if (error instanceof Error && /HTTP (404|410)$/.test(error.message)) continue;
      for (const peer of selected.slice(index + 1)) held.push({ row: peer, reason: "not_attempted" });
      break;
    }
    if (body === undefined) continue; // Already held during identity checks.
    try { project(row, body); }
    catch { held.push({ row, reason: "detail_not_qualified" }); }
  }
}

export async function sampleFirstPage(key: string, max: number) {
  if (!Number.isSafeInteger(max) || max < 1 || max > 10) throw new Error("Invalid sample cap");
  const samples: unknown[] = [];
  const held: unknown[] = [];
  const passes: SamplePass[] = [];
  const startedAt = observationNow();
  if (key === "jll-investor") {
    const html = await scrapeRaw(JLL_INVESTOR_SEARCH_URL, {
      waitFor: JLL_INVESTOR_DETAIL_WAIT_MS, timeout: 60_000, maxAge: 0,
    });
    const page = parseJllInvestorSearchPage(html, 1);
    const observed = observationNow();
    const build = jllInvestorBuildId(html);
    const selected = page.rows.filter(row => jllInvestorSearchCountryClassification(row) !== "non_us").slice(0, max);
    for (const row of selected) {
      const base = { ...jllInvestorSearchListing(row), inventoryObservedAt: observed, jllInvestorUsSearchMembership: true };
      if (!build) {
        held.push({ row, reason: "missing_build_id" });
        continue;
      }
      const listing = await enrichJllInvestorListing(base, build);
      if (listing.detailError || listing.skip) held.push({ row, listing, reason: "detail_not_qualified" });
      else samples.push(listing);
    }
    passes.push({
      transaction: "sale", method: "JLL Investor US search and selected details",
      combinedProviderTotal: page.count, pageRowCount: page.rows.length,
      sampleOffset: 0, sampleCount: samples.length,
    });
  } else if (key === "lyon-stahl") {
    const paced = lyonStahlPacedFetch();
    const index = await lyonStahlFetchText(LYON_STAHL_SITEMAP_URL, "xml", paced);
    const [sitemap] = lyonStahlPropertySitemaps(index);
    if (!sitemap) throw new Error("Missing Lyon Stahl property sitemap");
    const urls = lyonStahlPropertyUrls(await lyonStahlFetchText(sitemap, "xml", paced));
    const inventoryObservedAt = observationNow();
    await sampleDetails(urls.slice(0, max), held,
      url => lyonStahlFetchText(url, "html", paced, undefined, undefined, 1),
      (url, body) => {
        const result = parseLyonStahlDetail(body, url, "sale", { inventoryObservedAt, detailObservedAt: observationNow() });
        if (result.kind === "accepted") samples.push(result.listing);
        else held.push({ url, result, reason: "detail_not_qualified" });
      });
    passes.push({
      transaction: "sale", method: "Lyon Stahl first property sitemap and selected details",
      combinedProviderTotal: null, pageRowCount: urls.length, sampleOffset: 0, sampleCount: samples.length,
    });
  } else if (key === "daum-commercial") {
    const transport = new DaumPoliteTransport();
    const page = parseDaumSearchPage(await transport.post(DAUM_SEARCH_URL));
    const observed = observationNow();
    await sampleDetails(page.rows.slice(0, max), held, row => transport.get(row.url), (row, body) => {
      const detail = parseDaumDetail(body, row.url);
      const tenure = resolveDaumTenure(row.tenure, detail.tenure);
      if (tenure === "unknown") {
        held.push({ row, detail, reason: "unknown_tenure" });
        return;
      }
      const tx = daumBelongsToTx(tenure, "sale") ? "sale" : "lease";
      samples.push(mapDaumListing(row, detail, tx, observed, observationNow()));
    });
    passes.push({
      transaction: "both", method: "DAUM public property search and selected details",
      combinedProviderTotal: page.reportedTotal, pageRowCount: page.rows.length,
      sampleOffset: 0, sampleCount: samples.length,
    });
  } else if (key === "pyramid-brokerage") {
    const response = await pyramidFetch(pyramidInventoryUrl(1), fetch, undefined, 1);
    const observed = observationNow();
    const rows = JSON.parse(response.body);
    if (!Array.isArray(rows) || !rows.length) throw new Error("Empty Pyramid page");
    const total = response.headers.get("x-wp-total");
    const providerTotal = total && /^\d+$/.test(total) ? Number(total) : NaN;
    const digest = createHash("sha256").update(response.body).digest("hex");
    const ids = new Set<number>();
    const urls = new Set<string>();
    await sampleDetails(rows.slice(0, max), held, async row => {
      const url = pyramidAbsoluteUrl(row?.link);
      if (row?.status !== "publish" || row.type !== "pbc-listings" ||
          !url || !new URL(url).pathname.startsWith("/listings/") || !Number.isSafeInteger(row?.id) || row.id <= 0) {
        held.push({ row, reason: "invalid_identity" });
        return;
      }
      if (ids.has(row.id) || urls.has(url)) {
        held.push({ row, reason: "duplicate_identity" });
        return;
      }
      ids.add(row.id);
      urls.add(url);
      return (await pyramidFetch(url, fetch, undefined, 1)).body;
    }, (row, body) => {
      const detail = parsePyramidDetail(body, row.id);
      if (detail.canonicalUrl !== pyramidAbsoluteUrl(row.link)) throw new Error("Pyramid identity mismatch");
      samples.push(mapPyramidListing(row, pyramidTransaction(row), observed, detail, observationNow(), [1, observed, digest]));
    });
    passes.push({
      transaction: "both", method: "Pyramid WordPress inventory and selected details",
      combinedProviderTotal: Number.isSafeInteger(providerTotal) && providerTotal >= rows.length ? providerTotal : null,
      pageRowCount: rows.length, sampleOffset: 0, sampleCount: samples.length,
    });
  } else if (key === "franklin-street") {
    for (const tx of ["sale", "lease"] as const) {
      let page;
      try { page = await captureFranklinPage(tx); }
      catch {
        held.push({ tx, reason: "page_request_failed" });
        break;
      }
      const cards = projectFranklinSiteCards(page.decodedHtml, page.observedAt, tx);
      const selected = cards.listings.slice(0, max);
      passes.push({
        transaction: tx, method: "Franklin Street public property cards",
        publisherIndex: page.publisherIndex,
        combinedProviderTotal: null, pageRowCount: cards.listings.length + cards.held.length,
        sampleOffset: samples.length, sampleCount: selected.length,
      });
      samples.push(...selected);
      held.push(...cards.held);
    }
  } else {
    for (const result of await sampleBuildout(key, max)) {
      passes.push({
        transaction: result.transaction, method: result.method,
        combinedProviderTotal: result.totalAvailable, pageRowCount: result.pageRowCount,
        sampleOffset: samples.length, sampleCount: result.listings.length,
      });
      samples.push(...result.listings);
    }
  }
  return {
    runMeta: { mode: "observe", evidenceOnly: true, startedAt, finishedAt: observationNow() },
    sources: [{ sourceKey: key, listingsCollected: 0, truncated: true,
      retainedObservations: [{ schema: "first-page-sample-v1", passes, samples, heldOccurrences: held }] }],
    listings: [], brokers,
  };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  if (!flags.out || !flags.source) throw new Error("A private output file and one source are required");
  const data = await sampleFirstPage(flags.source, Number(flags["max-items"] ?? "2"));
  writeFileSync(flags.out, JSON.stringify(data), { flag: "wx", mode: 0o600 });
}
