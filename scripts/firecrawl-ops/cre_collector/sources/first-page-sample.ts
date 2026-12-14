/** Diagnostics only. No inventory proof, staging, writes, or lifecycle authority. */
import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { brokers } from "../lib/broker.js";
import { flags } from "../lib/config.js";
import { observationNow } from "../lib/observation-clock.js";
import type { Tx } from "../types.js";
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
};

export async function sampleFirstPage(key: string, max: number) {
  if (!Number.isSafeInteger(max) || max < 1 || max > 10) throw new Error("Invalid sample cap");
  const samples: unknown[] = [];
  const held: unknown[] = [];
  const passes: SamplePass[] = [];
  const startedAt = observationNow();
  if (key === "daum-commercial") {
    const transport = new DaumPoliteTransport();
    const page = parseDaumSearchPage(await transport.post(DAUM_SEARCH_URL));
    const observed = observationNow();
    const selected = page.rows.slice(0, max);
    for (const [index, row] of selected.entries()) {
      let body;
      try { body = await transport.get(row.url); }
      catch (error) {
        held.push({ row, reason: "detail_request_failed" });
        if (error instanceof Error && /HTTP (404|410)$/.test(error.message)) continue;
        for (const peer of selected.slice(index + 1)) held.push({ row: peer, reason: "not_attempted" });
        break;
      }
      try {
        const detail = parseDaumDetail(body, row.url);
        const tenure = resolveDaumTenure(row.tenure, detail.tenure);
        if (tenure === "unknown") {
          held.push({ row, detail, reason: "unknown_tenure" });
          continue;
        }
        const tx = daumBelongsToTx(tenure, "sale") ? "sale" : "lease";
        samples.push(mapDaumListing(row, detail, tx, observed, observationNow()));
      } catch {
        held.push({ row, reason: "detail_not_qualified" });
      }
    }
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
    const selected = rows.slice(0, max);
    for (const [index, row] of selected.entries()) {
      const url = pyramidAbsoluteUrl(row?.link);
      if (row?.status !== "publish" || row.type !== "pbc-listings" ||
          !url || !new URL(url).pathname.startsWith("/listings/") || !Number.isSafeInteger(row?.id) || row.id <= 0) {
        held.push({ row, reason: "invalid_identity" });
        continue;
      }
      if (ids.has(row.id) || urls.has(url)) {
        held.push({ row, reason: "duplicate_identity" });
        continue;
      }
      ids.add(row.id);
      urls.add(url);
      let body;
      try { body = (await pyramidFetch(url, fetch, undefined, 1)).body; }
      catch (error) {
        held.push({ row, reason: "detail_request_failed" });
        if (error instanceof Error && /HTTP (404|410)$/.test(error.message)) continue;
        for (const peer of selected.slice(index + 1)) held.push({ row: peer, reason: "not_attempted" });
        break;
      }
      try {
        const detail = parsePyramidDetail(body, row.id);
        if (detail.canonicalUrl !== url) throw new Error("Pyramid identity mismatch");
        samples.push(mapPyramidListing(row, pyramidTransaction(row), observed, detail, observationNow(), [1, observed, digest]));
      } catch {
        held.push({ row, reason: "detail_not_qualified" });
      }
    }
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
