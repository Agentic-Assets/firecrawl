/** Inspect inventory beyond page one without creating an ingestible artifact. */
import { createHash } from "node:crypto";
import { writeFileSync } from "node:fs";
import { setTimeout as pause } from "node:timers/promises";
import { pathToFileURL } from "node:url";
import { flags } from "../lib/config.js";
import { observationNow } from "../lib/observation-clock.js";
import { assertDaumSnapshot, daumPageUrl, daumRejectedPages, DaumPoliteTransport,
  parseDaumSearchPage, type DaumPage } from "./daum-commercial.js";
import type { DaumInventoryPass } from "../types.js";
import { isSourceChallengeShell } from "../lib/source-page-context/index.js";
import { captureBergerObservationForCaller, fetchBergerObservationDoc } from "./berger-public-observation.js";
import { captureIntellcreInventory } from "./intellcre-inventory.js";

// One bounded, serial pass. Preserve duplicates at their original positions.
// Never merge different passes to manufacture a complete snapshot.
export async function sampleDaumInventory(transport: Pick<DaumPoliteTransport, "post"> = new DaumPoliteTransport()) {
  const pages: DaumPage[] = [];
  const receipts: DaumInventoryPass["pages"] = [];
  let failure: string | undefined;
  for (let n = 1; n <= Math.min(12, pages[0]?.reportedPages ?? 1); n++) {
    const endpoint = daumPageUrl(n);
    let html;
    try { html = await transport.post(endpoint); }
    catch { failure = "page_request_failed"; break; }
    const observedAt = observationNow();
    const responseTextSha256 = createHash("sha256").update(html).digest("hex");
    try {
      const page = parseDaumSearchPage(html);
      receipts.push({
        endpoint, method: "POST", observedAt, responseTextSha256,
        reportedTotal: page.reportedTotal, reportedPages: page.reportedPages,
        members: page.rows.map(row => [row.url, row.tenure, row.tenureText]),
      });
      pages.push(page);
    } catch { failure = "page_not_qualified"; break; }
  }
  try { assertDaumSnapshot(pages); }
  catch { failure ??= "inventory_not_reconciled"; }
  const retained = daumRejectedPages(receipts, pages);
  const urls = retained.flatMap(page => "inventory" in page ? page.inventory.map(row => row.url) : []);
  if (retained.some(page => !("inventory" in page))) failure ??= "inventory_size_limit";
  const unique = new Set(urls).size;
  return {
    schema: "daum-public-inventory-sample-v1", pages: retained, failure,
    unique, repeated: urls.length - unique, reportedTotal: pages[0]?.reportedTotal,
    wholeSourceCoverage: false,
  };
}

// Repeat only when the entire page sequence was read and the broker repeated
// a URL. Count cross-pass sightings, never substitute them for a strict pass.
export async function sampleDaumSightings(transport: Pick<DaumPoliteTransport, "post"> = new DaumPoliteTransport()) {
  const passes = [];
  const urls = new Set<string>();
  for (let pass = 0; pass < 3; pass++) {
    const result = await sampleDaumInventory(transport);
    passes.push(result);
    for (const page of result.pages) {
      if ("inventory" in page) for (const row of page.inventory) urls.add(row.url);
    }
    if (!result.reportedTotal || result.reportedTotal !== passes[0].reportedTotal ||
        result.failure !== "inventory_not_reconciled" || !result.repeated || urls.size >= result.reportedTotal ||
        result.pages.some(page => page.reportedTotal !== result.reportedTotal || page.reportedPages !== result.pages.length ||
          !("inventory" in page))) break;
  }
  return { schema: "daum-public-sightings-v1", passes, distinctUrls: urls.size, wholeSourceCoverage: false };
}

// Compare a few examples from both renderer buckets. Their labels and the
// detail's deal stage describe different things. Neither grants lifecycle
// authority or establishes a link to a historical Buildout identity.
async function checkBergerDetails(
  records: Awaited<ReturnType<typeof captureIntellcreInventory>>["records"],
  wait: (ms: number) => Promise<void>,
) {
  const groups = ["ACTIVE", "CLOSED"].map(status => records.filter(row => row.rendererFilterStatus === status));
  const selected = groups.flatMap(group => group.slice(0, 3));
  const checks = [];
  let stopped = false;
  for (const { occurrence, id, url, offerType } of selected) {
    if (stopped || !url) {
      checks.push({ occurrence, reason: "not_attempted" });
      continue;
    }
    await wait(10_000);
    let doc;
    try { doc = await fetchBergerObservationDoc(url); }
    catch {
      checks.push({ occurrence, reason: "detail_request_failed" });
      stopped = true;
      continue;
    }
    const observedAt = observationNow();
    const status = doc.metadata?.statusCode;
    if (status !== 200 || !doc.rawHtml || isSourceChallengeShell(doc.rawHtml)) {
      checks.push({ occurrence, observedAt, status, reason: "detail_unavailable" });
      stopped = status !== 404 && status !== 410;
      continue;
    }
    try {
      const detail = captureBergerObservationForCaller("berger-commercial", url, doc)?.value;
      const card = detail?.renderedCards[0];
      const matched = card && card.providerListingId.toLowerCase() === id && card.brokerUrl === url
        && card.offerType === offerType;
      checks.push({ occurrence, observedAt, detail, ...(!matched && { reason: "detail_mismatch" }) });
    } catch {
      checks.push({ occurrence, observedAt, reason: "detail_not_qualified" });
    }
  }
  return checks;
}

export async function inventorySample(key: string, wait: (ms: number) => Promise<void> = pause) {
  const startedAt = observationNow();
  const retainedObservations = [];
  if (key === "daum-commercial") {
    retainedObservations.push(await sampleDaumSightings());
  } else {
    if (key !== "franklin-street" && key !== "berger-commercial") throw new Error("Unsupported inventory sample");
    const routes = key === "berger-commercial" ? [key] as const : ["sale", "lease"] as const;
    for (const route of routes) {
      if (route === "lease") await wait(10_000);
      try {
        const inventory = await captureIntellcreInventory(route);
        retainedObservations.push(route === "berger-commercial" && !inventory.failure
          ? { ...inventory, detailChecks: await checkBergerDetails(inventory.records, wait) }
          : inventory);
      }
      catch {
        retainedObservations.push({ route, failure: "inventory_unavailable" });
        break;
      }
    }
  }
  return {
    runMeta: { mode: "observe", evidenceOnly: true, evidencePurpose: "inventory_sample", startedAt, finishedAt: observationNow() },
    sources: [{ sourceKey: key, listingsCollected: 0, truncated: true, retainedObservations }],
    listings: [],
  };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  if (!flags.out || !flags.source) throw new Error("Provide a private file and a single source");
  writeFileSync(flags.out, JSON.stringify(await inventorySample(flags.source)), { flag: "wx", mode: 0o600 });
}
