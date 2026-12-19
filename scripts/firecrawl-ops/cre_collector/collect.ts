import { PARTIAL_PAGE_SOURCES, PartialPageSpool, partialPageEnvName, type PartialPageSource } from "./lib/partial-page-spool.js";
import { NativeEvidenceTerminalError } from "./lib/source-evidence/terminal-error.js";
import { observationNow } from "./lib/observation-clock.js";
import { reservePrivateCollectorDirectory, writeCollectorArtifact, writeTerminalCollectorArtifact } from "./lib/source-evidence/artifact-output.js";
import { join } from "node:path";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { observePages, readObservationInput } from "./lib/page-observations/index.js";
import { captureBergerObservationForCaller, fetchBergerObservationDoc } from "./sources/berger-public-observation.js";
import { captureBuildoutObservationForCaller } from "./sources/pure/buildout-property-observations/index.js";
// collect.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import {
  AVISON_YOUNG_TERMINAL_404_EXIT_CODE,
  AVISON_YOUNG_PRIVATE_PARTIAL_EXIT_CODE,
  AVISON_YOUNG_ACCESS_DENIED_EXIT_CODE,
  AVISON_YOUNG_UNSETTLED_EXIT_CODE,
  AvisonYoungAccessDeniedError,
  isAvisonYoungTerminalSourceError,
  isExclusiveAvisonYoungTerminal404Failure,
  srcAvisonYoung,
} from "./sources/avison-young.js";
import { AvisonYoungUnsettledError } from "./sources/avison-young-transport.js";
import { brokerIndex, brokers } from "./lib/broker.js";
import {
  srcBuildout,
  strictBuildoutInventoryOpts,
} from "./sources/buildout.js";
import { allBuildoutFeeds, buildoutFeedFor } from "./sources/buildout-feeds/index.js";
import { srcCbre } from "./sources/cbre.js";
import { srcCbreDealflow } from "./sources/cbre-dealflow.js";
import { srcColliers } from "./sources/colliers.js";
import {
  COLLIERS_MAIN_BOOTSTRAP_DENIED_EXIT_CODE,
  COLLIERS_MAIN_RATE_LIMIT_EXIT_CODE,
  ColliersMainBootstrapDeniedError, ColliersMainRateLimitedError, srcColliersMain,
} from "./sources/colliers-main.js";
import { API_URL, OUT_PATH, PAGE_CAP, flags } from "./lib/config.js";
import { isolateCushmanHeldKeys, srcCushman } from "./sources/cushman-wakefield.js";
import { srcDaumCommercial } from "./sources/daum-commercial.js";
import { srcEssexRealty } from "./sources/essex-realty.js";
import { providerOutcome, ProviderCleanupUnknown, ProviderDeferred,
  SETTLED_PROVIDER_STOP_EXIT, PROVIDER_CLEANUP_UNKNOWN_EXIT } from "./lib/provider-outcome.js";
import { foundryRun } from "./sources/foundry-commercial.js";
import { srcFranklinStreet } from "./sources/franklin-street.js";
import { srcHanley } from "./sources/hanley.js";
import { srcInterraRealty } from "./sources/interra-realty.js";
import {
  JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT, JllSearchOperationRejectedError,
  preserveJllSubleaseFact, srcJll,
} from "./sources/jll.js";
import { srcJllInvestor } from "./sources/jll-investor.js";
import {
  KIDDER_CLEANUP_UNKNOWN_EXIT, KIDDER_INVENTORY_TERMINAL_EXIT,
  KidderInventoryCleanupUnknown, KidderSettledInventoryDenial, srcKidderMathews,
} from "./sources/kidder-mathews.js";
import { preserveLyonStahlOffers, srcLyonStahl } from "./sources/lyon-stahl.js";
import { srcLyonSearchPartial } from "./sources/lyon-search-observation.js";
import { srcMarcusMillichap } from "./sources/marcus-millichap.js";
import { MatthewsPartialOutcomeError, srcMatthews, validateMatthewsTargetedRefresh } from "./sources/matthews.js";
import { MatthewsRedirectCleanupUnknown, MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT } from "./sources/matthews-transport.js";
import { srcNaiGlobal } from "./sources/nai-global.js";
import { NEWMARK_NIM_HELD_IDENTITY_SCHEMA } from "./sources/pure/newmark-nim-identity.js";
import { srcNewmark } from "./sources/newmark.js";
import { srcPyramidBrokerage, PyramidAccessDenied, PYRAMID_DENIED_EXIT } from "./sources/pyramid-brokerage.js";
import { srcSavills } from "./sources/savills.js";
import { srcSrs } from "./sources/srs.js";
import { preserveSrsRaw } from "./sources/pure/srs-raw-retention.js";
import { preserveBuildoutRaw } from "./sources/pure/buildout-raw-retention.js";
import { preserveKidderRaw } from "./sources/pure/kidder-raw-retention.js";
import { preserveNewmarkNimRaw } from "./sources/pure/newmark-nim-raw-retention.js";
import { transwesternRun } from "./sources/transwestern.js";
import { SOURCE_KEYS, SourceKey, SourceResult, Tx } from "./types.js";
import { prune } from "./lib/util.js";
import { RetainedSourceError } from "./lib/source-observations.js";
import { readFileSync } from "node:fs";
import { EnrichItem, groupEnrichItems, resolveEnricher, runEnrichGroups } from "./lib/enrich.js";
import {
  refreshGenerationId,
  refreshStartedAt,
  requireFreshDetails,
  requireFreshPropertyDetails,
  summarizeListingFreshness,
} from "./lib/freshness.js";
import {
  flushPerformance,
  recordSourceCompleted,
  recordSourceStarted,
  withPerformanceSource,
} from "./lib/performance.js";


// ---------- CLI ----------

if (flags["observe-input"] !== undefined && (!flags["observe-input"] || !OUT_PATH ||
    ["source", "transaction", "max-items", "page-cap", "concurrency", "monitor", "enrich-input", "matthews-targeted-refresh"].some(key => flags[key as keyof typeof flags] !== undefined))) {
  throw new Error("observe mode requires --out and forbids other collection mode flags");
}
const sourceArg = (flags.source ?? "all").toLowerCase();
const requestedSources: SourceKey[] =
  sourceArg === "all"
    ? [...SOURCE_KEYS]
    : (sourceArg.split(",").map((s) => s.trim()) as SourceKey[]);
if (new Set(requestedSources).size !== requestedSources.length) {
  throw new Error("duplicate source keys are not allowed");
}
for (const s of requestedSources) {
  if (!SOURCE_KEYS.includes(s)) {
    console.error(`unknown source '${s}'. Valid: all, ${SOURCE_KEYS.join(", ")}`);
    process.exit(1);
  }
}
const txArg = (flags.transaction ?? "both").toLowerCase();
if (!["sale", "lease", "both"].includes(txArg)) {
  console.error(`--transaction must be sale|lease|both, got '${txArg}'`);
  process.exit(1);
}
const TRANSACTIONS: Tx[] = txArg === "both" ? ["sale", "lease"] : [txArg as Tx];
const rawMax = Number(flags["max-items"] ?? "0");
const MAX_ITEMS = rawMax <= 0 ? Number.POSITIVE_INFINITY : rawMax;
// Monitor mode: run only each source's cheap enumeration step (list/search/API/
// sitemap) and emit the freely-available enumeration fields, skipping the
// detail-page render/enrichment. Additive and gated entirely on this flag; the
// default (non-monitor) full-collection path is byte-identical when absent.
const MONITOR = flags.monitor === true;

const UNSUPPORTED: Record<string, string> = {};

// ---------- main ----------

const runFoundry = foundryRun(MAX_ITEMS, MONITOR, txArg === "both" && PAGE_CAP === 0);
// A recovered pass includes private evidence of the superseded observations.
const runTranswestern = transwesternRun(MAX_ITEMS, MONITOR, txArg === "both" && PAGE_CAP === 0 && !!OUT_PATH);
let providerExit: number | undefined;

async function runSource(key: SourceKey, tx: Tx, max: number, monitor: boolean,
  spools: Partial<Record<PartialPageSource, PartialPageSpool>>): Promise<SourceResult> {
  const cbreSpool = spools.cbre;
  // Franklin has no default feed and keeps its transaction-specific adapter.
  const buildoutFeed = buildoutFeedFor(key);
  if (buildoutFeed) {
    return srcBuildout(
      buildoutFeed.company,
      buildoutFeed.pluginKey,
      buildoutFeed.listingsPage,
      tx,
      max,
      monitor,
      strictBuildoutInventoryOpts(buildoutFeed)
    );
  }
  switch (key) {
    case "cbre":
      return srcCbre(tx, max, monitor, cbreSpool
        ? (page, pass, documents) => {
            try { cbreSpool.record({ transaction: tx, page, pass,
              observedAt: observationNow(), documents }); }
            catch { cbreSpool.markFailure(); }
          }
        : undefined);
    case "cbre-dealflow":
      return srcCbreDealflow(tx, max, monitor);
    case "jll":
      return srcJll(tx, max, monitor);
    case "jll-investor":
      return srcJllInvestor(tx, max, monitor);
    case "cushman-wakefield":
      return srcCushman(tx, max, monitor);
    case "colliers":
      return srcColliers(tx, max, monitor, spools.colliers
        ? (page, start, documents, pageSize) => {
            try { spools.colliers!.record({ transaction: tx, page, pass: 1, start,
              pageSize, observedAt: observationNow(), documents }); }
            catch { spools.colliers!.markFailure(); }
          }
        : undefined, spools.colliers
        ? (page, start, pairAttempt, responses, pageSize) => {
            try { spools.colliers!.record({ transaction: tx, page, pass: 1, start,
              pageSize, pairAttempt, kind: "unqualified_response_pair", observedAt: observationNow(), documents: [responses] }); }
            catch { spools.colliers!.markFailure(); }
          }
        : undefined, spools.colliers
        ? (page, start, pageSize, reason) => {
            try { spools.colliers!.record({ transaction: tx, page, pass: 1, start, pageSize,
              reason, kind: "recovery_hole", observedAt: observationNow(), documents: [] }); }
            catch { spools.colliers!.markFailure(); }
          }
        : undefined, spools.colliers ? () => spools.colliers!.writable : undefined);
    case "colliers-main":
      return srcColliersMain(tx, max, monitor);
    case "newmark":
      return srcNewmark(tx, max, monitor);
    case "marcus-millichap":
      return srcMarcusMillichap(tx, max, monitor);
    case "avison-young":
      return srcAvisonYoung(tx, max, monitor, spools["avison-young"]
        ? (listing, index) => {
            try { spools["avison-young"]!.record({ transaction: tx, page: index + 1,
              kind: "validated_detail", pass: 1, observedAt: observationNow(), documents: [{ ...listing, sourceKey: key, transactionMode: tx }] }); }
            catch { spools["avison-young"]!.markFailure(); }
          }
        : undefined, spools["avison-young"]
        ? (outcomes) => {
            try { spools["avison-young"]!.record({ transaction: tx, page: 1,
              kind: "detail_outcomes", pass: 1, observedAt: observationNow(), documents: outcomes }); }
            catch { spools["avison-young"]!.markFailure(); }
          }
        : undefined,
        Boolean(OUT_PATH) && requestedSources.length === 1 && process.env.AVISON_YOUNG_DETAIL_TRANSPORT === "direct");
    case "savills":
      return srcSavills(tx, max, monitor);
    case "nai-global":
      return srcNaiGlobal(tx, max, monitor, Boolean(OUT_PATH) && requestedSources.length === 1);
    case "transwestern":
      return runTranswestern(tx);
    case "matthews":
      return srcMatthews(tx, max, monitor, spools.matthews);
    case "franklin-street":
      return srcFranklinStreet(tx, max, monitor);
    case "srs":
      return srcSrs(tx, max, monitor);
    case "hanley":
      return srcHanley(tx, max, monitor);
    case "kidder-mathews":
      return srcKidderMathews(tx, max, monitor);
    case "interra-realty":
      return srcInterraRealty(tx, max, monitor);
    case "essex-realty":
      return srcEssexRealty(tx, max, monitor);
    case "pyramid-brokerage":
      return srcPyramidBrokerage(tx, max, monitor);
    case "daum-commercial":
      return srcDaumCommercial(tx, max, monitor, Boolean(OUT_PATH) && requestedSources.length === 1);
    case "foundry-commercial":
      return runFoundry(tx);
    case "lyon-stahl":
      if (!monitor && tx === "sale" && spools["lyon-stahl"]) return srcLyonSearchPartial(spools["lyon-stahl"]);
      return srcLyonStahl(tx, max, monitor);
    default:
      throw new Error(`unhandled source ${key}`);
  }
}

let avisonBlockedExit: number | undefined;

async function main() {
  const startedAt = observationNow();
  const spools: Partial<Record<PartialPageSource, PartialPageSpool>> = {};
  const attempts: Partial<Record<PartialPageSource, number>> = {};
  for (const key of PARTIAL_PAGE_SOURCES) {
    const path = process.env[partialPageEnvName(key, "PATH")];
    const attempt = Number(process.env[partialPageEnvName(key, "ATTEMPT")]);
    if (!MONITOR && OUT_PATH && requestedSources.includes(key) && path) {
      spools[key] = new PartialPageSpool(path, refreshGenerationId() ?? "", attempt, undefined, key);
      attempts[key] = attempt;
    }
  }
  let matthewsDirectSpool = false;
  let matthewsSpoolUnavailable = false;
  if (!MONITOR && requireFreshDetails() && requestedSources.includes("matthews")) {
    try {
      if (!spools.matthews) {
        const directory = mkdtempSync(join(tmpdir(), "cre-matthews-partial-"));
        spools.matthews = new PartialPageSpool(join(directory, "attempt-1.jsonl"),
          refreshGenerationId() ?? "direct-unbound", 1, undefined, "matthews");
        attempts.matthews = 1;
        matthewsDirectSpool = true;
      }
      if (!spools.matthews.writable) throw new Error("spool unavailable");
      console.error(`Matthews private evidence (unverified until sealed): ${spools.matthews.path}`);
    } catch {
      matthewsSpoolUnavailable = true;
      console.error("Matthews private evidence spool unavailable; interrupted observations may be lost");
    }
  }
  const sources: any[] = [];
  let listings: any[] = [];
  const avisonRawByListing = new Map<any, unknown>();
  const avisonTerminalFailures: Array<{
    transaction: Tx;
    failures: Array<{ listingId: string; role: string; status: 404 }>;
  }> = [];
  let avisonOtherFailures = 0;
  let terminalCaptureFailure = false;
  let jllTerminalRejection = false;

  sourceLoop: for (const key of requestedSources) {
    if (UNSUPPORTED[key]) {
      console.error(`skipping unsupported source ${key}`);
      sources.push({ sourceKey: key, supported: false, note: UNSUPPORTED[key] });
      continue;
    }
    const pyramidStart = key === "pyramid-brokerage" ? {
      listingCount: listings.length,
      sourceCount: sources.length,
      brokers: brokers.map(broker => ({ ...broker })),
      brokerIndex: new Map(brokerIndex),
    } : null;
    for (const tx of TRANSACTIONS) {
      console.error(
        `collecting ${key}/${tx} (max ${Number.isFinite(MAX_ITEMS) ? MAX_ITEMS : "unlimited"})...`
      );
      recordSourceStarted(key, tx);
      try {
        const res = await withPerformanceSource(key, tx, () =>
          runSource(key, tx, MAX_ITEMS, MONITOR, spools)
        );
        const freshness = summarizeListingFreshness(res.listings);
        sources.push({
          sourceKey: key,
          transaction: tx,
          supported: true,
          company: res.company,
          sourceUrl: res.sourceUrl,
          method: res.method,
          totalAvailableOnSource: res.totalAvailable,
          listingsCollected: res.listings.length,
          truncated: res.truncated === true,
          note: res.note ?? null,
          ...(res.currentInventoryProof ? { currentInventoryProof: res.currentInventoryProof } : {}),
          ...(res.retainedObservations !== undefined ? { retainedObservations: res.retainedObservations } : {}),
          ...(res.jllInvestorHeldObservations !== undefined ? { jllInvestorHeldObservations: res.jllInvestorHeldObservations } : {}),
          ...(res.jllInvestorNotFoundObservations !== undefined ? { jllInvestorNotFoundObservations: res.jllInvestorNotFoundObservations } : {}),
          freshness,
        });
        for (const l of res.listings) {
          const listing = prune({ sourceKey: key, sourceCompany: res.company, transactionMode: tx, ...l });
          if (key === "cushman-wakefield" && l.rawCushmanApi) listing.rawCushmanApi = l.rawCushmanApi;
          if (l.buildoutRawRetention) preserveBuildoutRaw(listing, l.rawBuildout, l.buildoutRawRetention, key);
          if (key === "newmark" && l.newmarkNimRawRetention) preserveNewmarkNimRaw(listing, l.rawNewmarkNimRecord, l.newmarkNimRawRetention);
          if (key === "kidder-mathews") preserveKidderRaw(listing, l.rawKidder, l.kidderRawRetention);
          if (key === "srs") preserveSrsRaw(listing, l.rawSrs, l.srsRawRetention);
          if (key === "lyon-stahl") preserveLyonStahlOffers(listing, l.extraFacts?.providerOffers);
          if (key === "avison-young" && l.rawSharpLaunch !== undefined) {
            avisonRawByListing.set(listing, l.rawSharpLaunch);
          }
          listings.push(key === "jll"
            ? preserveJllSubleaseFact(listing, l.jllDetail?.isSubleaseOnly)
            : listing);
        }
        console.error(
          `  ${key}/${tx}: ${res.listings.length} listings (source total: ${res.totalAvailable ?? "unknown"})`
        );
        recordSourceCompleted(key, tx, {
          outcome: "succeeded",
          listingsEmitted: res.listings.length,
        });
      } catch (err) {
        recordSourceCompleted(key, tx, { outcome: "failed" });
        if (key === "pyramid-brokerage" && err instanceof PyramidAccessDenied) {
          if (pyramidStart) {
            listings.splice(pyramidStart.listingCount);
            sources.splice(pyramidStart.sourceCount);
            brokers.splice(0, brokers.length, ...pyramidStart.brokers);
            brokerIndex.clear();
            for (const [brokerKey, index] of pyramidStart.brokerIndex) brokerIndex.set(brokerKey, index);
          }
          sources.push({ sourceKey: key, transaction: tx, supported: true, error: `HTTP ${err.status} access denied` });
          console.error(`  ${key}/${tx} FAILED: HTTP ${err.status} access denied`);
          if (requestedSources.length === 1) {
            process.exitCode = PYRAMID_DENIED_EXIT[err.status];
            return;
          }
          break;
        }
        if (key === "kidder-mathews" &&
            (err instanceof KidderInventoryCleanupUnknown || err instanceof KidderSettledInventoryDenial)) {
          const unknown = err instanceof KidderInventoryCleanupUnknown;
          const message = unknown ? "inventory response cleanup unknown" : `inventory HTTP ${err.status}`;
          console.error(`  ${key}/${tx} FAILED: ${message}`);
          sources.push({ sourceKey: key, transaction: tx, supported: true, error: message,
            ...(err.retainedObservations ? { retainedObservations: err.retainedObservations } : {}) });
          if (unknown || err.nativeCaptureFailed || requestedSources.length === 1) {
            providerExit = unknown ? KIDDER_CLEANUP_UNKNOWN_EXIT : KIDDER_INVENTORY_TERMINAL_EXIT[err.status];
            if (!err.retainedObservations) {
              process.exitCode = providerExit;
              return;
            }
            terminalCaptureFailure = unknown || err.nativeCaptureFailed;
            break sourceLoop;
          }
          break;
        }
        if (key === "matthews" && (err instanceof MatthewsRedirectCleanupUnknown ||
            (err instanceof RetainedSourceError && err.cause instanceof MatthewsRedirectCleanupUnknown))) {
          console.error("  matthews: redirect response cleanup unknown; source dispatch stopped");
          process.exitCode = MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT;
          return;
        }
        const stopped = providerOutcome(err);
        if (stopped instanceof ProviderCleanupUnknown) {
          providerExit = PROVIDER_CLEANUP_UNKNOWN_EXIT;
          sources.push({ sourceKey: key, transaction: tx, supported: true, error: "provider_cleanup_unknown",
            ...(err instanceof RetainedSourceError ? { retainedObservations: err.retainedObservations } : {}) });
          terminalCaptureFailure = true;
          break sourceLoop;
        }
        if (err instanceof NativeEvidenceTerminalError) {
          sources.push({ sourceKey: key, transaction: tx, supported: true, error: "native_capture_failed" });
          console.error(`  ${key}/${tx} FAILED: native_capture_failed`);
          terminalCaptureFailure = true;
          break sourceLoop;
        }
        console.error(`  ${key}/${tx} FAILED: ${err}`);
        if (
          !MONITOR && key === "colliers-main" && requestedSources.length === 1
          && err instanceof ColliersMainBootstrapDeniedError
        ) {
          console.error(JSON.stringify({
            event: "colliers_main_terminal_bootstrap_denial", code: err.code, http_status: 403,
          }));
          process.exitCode = COLLIERS_MAIN_BOOTSTRAP_DENIED_EXIT_CODE;
          return;
        }
        if (key === "colliers-main" && err instanceof ColliersMainRateLimitedError) {
          console.error(JSON.stringify({
            event: "colliers_main_terminal_rate_limit", code: err.code, http_status: 429, stage: err.stage,
          }));
          if (!MONITOR && requestedSources.length === 1) {
            process.exitCode = COLLIERS_MAIN_RATE_LIMIT_EXIT_CODE;
            return;
          }
          sources.push({ sourceKey: key, transaction: tx, supported: true, error: err.message });
          break;
        }
        if (key === "jll" && err instanceof RetainedSourceError
            && err.cause instanceof JllSearchOperationRejectedError) {
          console.error(JSON.stringify({
            event: "jll_main_terminal_search_operation_rejection",
            code: err.cause.code,
            http_status: err.cause.status,
          }));
          sources.push({
            sourceKey: key, transaction: tx, supported: true, error: err.message,
            ...(err.retainedObservations.length ? { retainedObservations: err.retainedObservations } : {}),
          });
          if (requestedSources.length === 1) {
            if (listings.length === 0 && err.retainedObservations.length === 0) {
              process.exitCode = JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT;
              return;
            }
            jllTerminalRejection = true;
          }
          break;
        }
        if (key === "avison-young") {
          if (isAvisonYoungTerminalSourceError(err)) {
            avisonTerminalFailures.push({ transaction: tx, failures: err.failures });
          } else {
            avisonOtherFailures += 1;
          }
        }
        sources.push({
          sourceKey: key,
          transaction: tx,
          supported: true,
          error: String(err).slice(0, 300),
          ...(err instanceof RetainedSourceError ? { retainedObservations: err.retainedObservations } : {}),
          ...(key === "matthews" && err instanceof RetainedSourceError &&
            err.cause instanceof MatthewsPartialOutcomeError ? { matthewsPartialOutcome: err.cause.outcome } : {}),
        });
        if (stopped instanceof ProviderDeferred) {
          if (requestedSources.length === 1) providerExit = SETTLED_PROVIDER_STOP_EXIT;
          break;
        }
        if (key === "avison-young" &&
            (err instanceof AvisonYoungAccessDeniedError || err instanceof AvisonYoungUnsettledError)) {
          if (requestedSources.length === 1) {
            avisonBlockedExit = err instanceof AvisonYoungAccessDeniedError
              ? AVISON_YOUNG_ACCESS_DENIED_EXIT_CODE : AVISON_YOUNG_UNSETTLED_EXIT_CODE;
          }
          break;
        }
      }
    }
  }

  listings = isolateCushmanHeldKeys(sources, listings);
  if ((requestedSources.length > 1 || !OUT_PATH) &&
      sources.some(source => source.sourceKey === "avison-young" && source.error)) {
    for (let index = listings.length - 1; index >= 0; index--) {
      if (listings[index].sourceKey === "avison-young") listings.splice(index, 1);
    }
    for (const source of sources) {
      if (source.sourceKey === "avison-young" && !source.error) {
        source.error = "Avison Young listings held after a failed transaction";
        source.listingsCollected = 0;
        source.truncated = true;
      }
    }
  }
  let partialCaptureAttached = false;
  let partialSourceFailed = false;
  for (const key of PARTIAL_PAGE_SOURCES) {
    const spool = spools[key];
    if (!spool) continue;
    const receipt = spool.finish();
    if (key === "matthews" && receipt.state !== "sealed") {
      matthewsSpoolUnavailable = true;
      console.error("Matthews private evidence spool was not fully sealed; interrupted observations may be lost");
    }
    const failed = sources.find((source) => source.sourceKey === key && source.error);
    const source = failed ?? sources.find((entry) => entry.sourceKey === key);
    if (source) {
      partialCaptureAttached ||= key !== "matthews" || receipt.state !== "failed";
      partialSourceFailed ||= Boolean(failed);
      source.partialCapture = { ...receipt, sourceKey: key,
        generationId: refreshGenerationId(), attempt: attempts[key],
        path: key === "matthews" && matthewsDirectSpool ? spool.path : `${key}-partial/attempt-${attempts[key]}.jsonl`,
        coverage: "unverified", outcome: failed ? "source_error" : "source_returned" };
    }
  }
  if (matthewsSpoolUnavailable && !spools.matthews) {
    const source = sources.find(entry => entry.sourceKey === "matthews" && entry.error)
      ?? sources.find(entry => entry.sourceKey === "matthews");
    if (source) source.partialCapture = { state: "failed", sourceKey: "matthews", coverage: "unverified" };
  }
  const succeeded = new Set(
    sources.filter((s) => s.listingsCollected > 0).map((s) => s.sourceKey)
  ).size;
  const evidenceOnly = !MONITOR && listings.length === 0 &&
    (providerExit !== undefined || partialSourceFailed || sources.some((source) => Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0));
  let avisonTerminal404 = false;
  if (listings.length === 0) {
    if (
      !MONITOR
      && isExclusiveAvisonYoungTerminal404Failure({
        requestedSources,
        transactions: TRANSACTIONS,
        listingsCollected: listings.length,
        terminalFailureTransactions: avisonTerminalFailures.length,
        otherFailureCount: avisonOtherFailures,
      })
    ) {
      // This exit is reserved for the typed direct-HTTP 404 path. It carries no
      // accepted artifact and is used only when every selected transaction failed
      // with that terminal response. If a private spool captured validated peers,
      // write a rejected evidence-only artifact before returning the same code.
      console.error(JSON.stringify({
        event: "avison_young_terminal_required_detail_failure",
        code: "AVISON_YOUNG_REQUIRED_DETAIL_HTTP_404",
        failures: avisonTerminalFailures.flatMap(({ transaction, failures }) =>
          failures.map(({ listingId, role, status }) => ({
            transaction,
            listingId,
            role,
            status,
          }))
        ),
      }));
      avisonTerminal404 = true;
      const capture = sources.find(source => source.sourceKey === "avison-young" && source.partialCapture)?.partialCapture;
      if (!capture || !["sealed", "sealed_partial"].includes(capture.state)
          || capture.observationRecords < 1) {
        process.exitCode = AVISON_YOUNG_TERMINAL_404_EXIT_CODE;
        return;
      }
    }
    // Full mode: zero listings means collection failed -> hard error.
    // Monitor mode: zero listings is legitimate (e.g. monitoring only sources that
    // are excluded from monitor: jll, jll-investor, cbre-dealflow, colliers), so
    // write an empty artifact instead of failing the pipeline. Per-source errors are
    // still recorded in `sources[].error` (enforced by the downstream coverage gate),
    // and a source emitting 0 rows is never evaluated for disappearance because its
    // key is absent from run_source_keys.
    if (!MONITOR && !evidenceOnly && !terminalCaptureFailure) {
      if (avisonBlockedExit !== undefined) {
        process.exitCode = avisonBlockedExit;
        return;
      }
      throw new Error("no listings collected from any source");
    }
    if (MONITOR) {
      console.error(
        "monitor: 0 listings enumerated (all targeted sources are monitor-excluded or empty); writing empty artifact"
      );
    }
  }
  if (!evidenceOnly && !terminalCaptureFailure && !jllTerminalRejection) {
    console.error(
      `done: ${listings.length} listings from ${succeeded} sources, ${brokers.length} unique brokers`
    );
  }

  const out = {
    description:
      "Commercial real estate listings (for sale and for lease) collected from major brokerage websites via local self-hosted Firecrawl, normalized to a common structure.",
    runMeta: {
      apiUrl: API_URL,
      transactions: TRANSACTIONS,
      maxItemsPerSource: Number.isFinite(MAX_ITEMS) ? MAX_ITEMS : null,
      pageCap: PAGE_CAP,
      mode: MONITOR ? "monitor" : "full",
      ...(terminalCaptureFailure ? { terminalCaptureFailure: true } : {}),
      ...(evidenceOnly || jllTerminalRejection || providerExit !== undefined
        ? { evidenceOnly: true, evidencePurpose: "private_unqualified_source_observations" }
        : {}),
      startedAt,
      finishedAt: observationNow(),
      freshness: {
        generationId: refreshGenerationId(),
        generationStartedAt: refreshStartedAt() ?? startedAt,
        requireFreshDetails: requireFreshDetails(),
        requireFreshPropertyDetails: requireFreshPropertyDetails(),
      },
    },
    sources,
    listings,
    brokers: brokers.map((b) => prune(b) ?? {}),
    totalListings: listings.length,
  };
  const avisonHeldInventory = sources.some(source => source.sourceKey === "avison-young" &&
    source.retainedObservations?.some((receipt: any) => receipt?.schema === "avison-young-held-inventory-v1"));
  const avisonPrivateEvidence = avisonHeldInventory || (Boolean(OUT_PATH) && avisonBlockedExit !== undefined);
  if (avisonPrivateEvidence) {
    for (const listing of listings) {
      if (avisonRawByListing.has(listing)) listing.rawSharpLaunch = avisonRawByListing.get(listing);
    }
    // The listing rows are indexed for review in a rejected artifact. The live
    // writer accepts partial mode only under an existing source-specific claim.
    Object.assign(out.runMeta, { mode: "partial", evidenceOnly: true, evidencePurpose: "avison_young_inventory_holds" });
  }
  if (sources.some(source => source.sourceKey === "newmark" &&
      source.retainedObservations?.some((receipt: any) => receipt?.schema === NEWMARK_NIM_HELD_IDENTITY_SCHEMA))) {
    Object.assign(out.runMeta, { evidenceOnly: true, evidencePurpose: "newmark_nim_identity_holds" });
  }
  const localSample = process.env.CRE_LOCAL_SAMPLE === "1";
  if (localSample && !out.runMeta.evidenceOnly) {
    Object.assign(out.runMeta, { evidenceOnly: true, evidencePurpose: "local_feed_sample" });
  }
  const json = JSON.stringify(out);
  const privateEvidence = localSample || providerExit !== undefined || avisonPrivateEvidence || partialCaptureAttached || sources.some(source =>
    source.currentInventoryProof?.schema === "daum-verified-subset-v2" && source.currentInventoryProof.stableInventory) ||
    sources.some((source) => Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) ||
    listings.some((listing) => listing.srsRawRetention || listing.buildoutRawRetention || listing.kidderRawRetention || listing.newmarkNimRawRetention);
  const franklinFallback = !partialCaptureAttached && sources.some(source => source.sourceKey === "franklin-street" &&
      Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) &&
    !sources.some(source => source.sourceKey !== "franklin-street" &&
      Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) &&
    !listings.some(listing => listing.sourceKey !== "franklin-street" &&
      (listing.srsRawRetention || listing.buildoutRawRetention || listing.kidderRawRetention || listing.newmarkNimRawRetention));
  let outputCollision = false;
  const writeFranklinProjection = () => {
    let sidecar = "written";
    const sidecarJson = JSON.stringify({ ...out, runMeta: { ...out.runMeta, evidenceOnly: true, evidencePurpose: "franklin_private_sidecar" } });
    try { console.error(`Franklin private sidecar: ${writeTerminalCollectorArtifact(undefined, sidecarJson)}`); }
    catch {
      sidecar = "failed";
      console.error("Franklin private sidecar failed; private evidence was not retained");
      process.exitCode = 1;
    }
    const projection = {
      ...out,
      runMeta: { ...out.runMeta, evidenceOnly: true, evidencePurpose: "franklin_sidecar_projection", franklinSidecar: sidecar },
      sources: sources.map(source => {
        if (source.sourceKey !== "franklin-street") return source;
        const { retainedObservations, ...projection } = source;
        return projection;
      }),
      listings: listings.map(listing => {
        if (listing.sourceKey !== "franklin-street") return listing;
        const { rawBuildout, buildoutRawRetention, ...projection } = listing;
        return projection;
      }),
    };
    if (outputCollision) process.exitCode = 1;
    writeCollectorArtifact(outputCollision ? undefined : OUT_PATH, JSON.stringify(projection), false);
    if (outputCollision) console.error("existing output unchanged; Franklin projection written to stdout");
  };
  if (jllTerminalRejection) {
    try {
      const path = writeTerminalCollectorArtifact(OUT_PATH, json);
      console.error(`terminal partial artifact: ${path}`);
    } catch {
      // A local evidence-output failure does not make the provider refusal retryable.
      if (OUT_PATH) {
        try {
          const path = writeTerminalCollectorArtifact(undefined, json);
          console.error(`JLL Main private fallback artifact: ${path}`);
        } catch {
          console.error("JLL Main rejected search observations could not be retained");
        }
      } else {
        console.error("JLL Main rejected search observations could not be retained");
      }
    }
    process.exitCode = JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT;
    return;
  }
  if (terminalCaptureFailure) {
    const path = writeTerminalCollectorArtifact(OUT_PATH, json);
    console.error(`terminal partial artifact: ${path}`);
  } else if (!OUT_PATH && privateEvidence && sources.some(source => source.sourceKey === "matthews") &&
      (matthewsSpoolUnavailable || sources.some(source => source.sourceKey === "essex-realty" &&
        Array.isArray(source.retainedObservations) && source.retainedObservations.some((value: any) =>
          value?.schema === "essex-inventory-mismatch-v1")))) {
    try {
      const path = writeTerminalCollectorArtifact(undefined, json);
      console.error(`Matthews private fallback artifact: ${path}`);
    } catch {
      console.error("Matthews private fallback artifact could not be retained; observations may be lost");
      // Only bounded source status is safe to print: other sources may carry
      // private observations or raw provider fields in either entry or listing.
      // Use the existing Essex stdout eligibility boundary for peer rows.
      // A private sidecar or non-Matthews retained/raw evidence forces status-only.
      const healthyPeerKeys = new Set(requestedSources.filter(key => {
        if (key === "matthews") return false;
        const entries = sources.filter(source => source.sourceKey === key);
        return entries.length > 0 && entries.every(source =>
          source.supported === true && !source.error && source.truncated === false);
      }));
      const peerRows = listings.filter(listing => healthyPeerKeys.has(listing.sourceKey));
      const withheldPeerRows = listings.filter(listing =>
        listing.sourceKey !== "matthews" && !healthyPeerKeys.has(listing.sourceKey)).length;
      const peerBrokerIds = new Set<number>();
      let safeProjection = !partialCaptureAttached &&
        !sources.some(source => source.sourceKey !== "matthews" &&
          Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) &&
        !listings.some(listing => listing.srsRawRetention || listing.buildoutRawRetention ||
          listing.kidderRawRetention || listing.newmarkNimRawRetention);
      for (const listing of peerRows) {
        if (listing.brokerIds !== undefined && !Array.isArray(listing.brokerIds)) safeProjection = false;
        for (const id of Array.isArray(listing.brokerIds) ? listing.brokerIds : []) {
          if (!Number.isSafeInteger(id) || id < 0 || id >= brokers.length ||
              brokers[id]?.company === "Matthews") safeProjection = false;
          else peerBrokerIds.add(id);
        }
      }
      const secrets = Object.entries(process.env).flatMap(([key, value]) =>
        /(?:api.?key|token|password|secret|credential)/i.test(key) && value && value.length >= 8 ? [value] : []);
      const safeText = (value: unknown): value is string => typeof value === "string" &&
        value.length > 0 && value.length <= 500 && !/[\u0000-\u001f\u007f]/.test(value) &&
        !/(?:bearer\s+|(?:api.?key|token|password|secret|credential)\s*[:=])/i.test(value) &&
        !secrets.some(secret => {
          try { return value.includes(secret) || value.toLowerCase().includes(encodeURIComponent(secret).toLowerCase()) ||
            value.includes(Buffer.from(secret).toString("base64")); }
          catch { return true; }
        });
      const orderedIds = [...peerBrokerIds].sort((a, b) => a - b);
      const remap = new Map(orderedIds.map((id, index) => [id, index]));
      const brokerProjection = orderedIds.map(id => {
        const broker = brokers[id];
        if (!safeText(broker?.name) || !safeText(broker?.company)) safeProjection = false;
        return { name: broker?.name, company: broker?.company };
      });
      const rowProjection = peerRows.map(listing => {
        const row: Record<string, unknown> = { sourceKey: listing.sourceKey };
        // Without source-specific proof an ID or URL path can itself contain
        // opaque credentials. Neither belongs in this emergency stdout view.
        if (!safeText(listing.name)) safeProjection = false;
        for (const field of ["name", "transactionType", "transactionMode", "street", "city", "state"]) {
          if (listing[field] === undefined || listing[field] === null) continue;
          if (!safeText(listing[field])) safeProjection = false;
          else row[field] = listing[field];
        }
        if (Array.isArray(listing.brokerIds)) row.brokerIds = listing.brokerIds.map((id: number) => remap.get(id));
        return row;
      });
      const projectedListings = safeProjection ? rowProjection : [];
      const projection = {
        runMeta: { mode: MONITOR ? "monitor" : "full", evidenceOnly: true,
          evidencePurpose: "private_retention_failed", coverage: "unverified",
          peerRowsAvailable: safeProjection, withheldPeerRows,
          omittedFields: "Only source, name, transaction, location and broker name/company are projected; IDs, URLs and other fields omitted" },
        sources: sources.map(source => ({
          sourceKey: requestedSources.includes(source.sourceKey) ? source.sourceKey : "unknown",
          transaction: ["sale", "lease"].includes(source.transaction) ? source.transaction : null,
          supported: source.supported === true,
          failed: Boolean(source.error),
          truncated: typeof source.truncated === "boolean" ? source.truncated : null,
          listingsCollected: Number.isSafeInteger(source.listingsCollected) && source.listingsCollected >= 0
            ? source.listingsCollected : null,
        })),
        listings: projectedListings,
        brokers: safeProjection ? brokerProjection : [],
        totalListings: projectedListings.length,
      };
      if (!safeProjection) console.error("Private peer evidence prevents row projection; peer data was not retained");
      else if (withheldPeerRows) console.error("Incomplete peer source rows were not retained in the status projection");
      writeCollectorArtifact(undefined, JSON.stringify(projection), false);
    }
    process.exitCode = 1;
  } else if (!OUT_PATH && sources.some(source => source.sourceKey === "essex-realty" &&
      Array.isArray(source.retainedObservations) && source.retainedObservations.some((value: any) =>
        value?.schema === "essex-inventory-mismatch-v1"))) {
    const path = writeTerminalCollectorArtifact(undefined, json);
    console.error(`Essex private evidence artifact: ${path}`);
    const safeProjection = !partialCaptureAttached &&
      !sources.some(source => source.sourceKey !== "essex-realty" &&
        Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) &&
      !listings.some(listing => listing.srsRawRetention || listing.buildoutRawRetention ||
        listing.kidderRawRetention || listing.newmarkNimRawRetention);
    if (safeProjection) {
      const projection = { ...out,
        runMeta: { ...out.runMeta, evidenceOnly: true, evidencePurpose: "essex_private_sidecar_projection" },
        sources: sources.map(source => {
          if (source.sourceKey !== "essex-realty") return source;
          const { retainedObservations, ...entry } = source;
          return entry;
        }),
      };
      writeCollectorArtifact(undefined, JSON.stringify(projection), false);
    } else {
      console.error("Other private evidence prevents a stdout projection; use the private artifact.");
      process.exitCode = 1;
    }
  } else if (franklinFallback && !OUT_PATH) writeFranklinProjection();
  else {
    try { writeCollectorArtifact(OUT_PATH, json, privateEvidence); }
    catch (error) {
      if (franklinFallback && (error as NodeJS.ErrnoException).code === "EEXIST") {
        outputCollision = true;
        writeFranklinProjection();
      }
      else throw error;
    }
  }
  if (OUT_PATH && !outputCollision) {
    console.error(`wrote ${OUT_PATH} (${(json.length / 1e6).toFixed(1)} MB)`);
  }
  if (providerExit !== undefined) {
    process.exitCode = providerExit;
    return;
  }
  if (terminalCaptureFailure) process.exitCode = 1;
  if (avisonBlockedExit !== undefined) {
    process.exitCode = avisonBlockedExit;
    return;
  }
  if (avisonHeldInventory) {
    console.error("Avison Young peer observations retained privately; coverage is incomplete");
    process.exitCode = AVISON_YOUNG_PRIVATE_PARTIAL_EXIT_CODE;
    return;
  }
  if (evidenceOnly) {
    console.error("no listings collected from any source");
    process.exitCode = avisonTerminal404 ? AVISON_YOUNG_TERMINAL_404_EXIT_CODE : 1;
  }
}

// ---------- enrich mode ----------

// Display company per source key, mirroring the `res.company` the full path
// attaches as `sourceCompany`. The enrich path's per-listing rows do not carry a
// company field (the enrichers return parsed listing fields only), so it is
// supplied here. `sourceCompany` is metadata; `sourceKey` is what cre_ingest
// maps to a brokerage, so an absent/loose company never affects ingest keys.
const ENRICH_COMPANY: Partial<Record<SourceKey, string>> = {
  "colliers-main": "Colliers",
  "jll-investor": "JLL Investor Center",
  cbre: "CBRE",
  "cbre-dealflow": "CBRE",
  jll: "JLL",
  "cushman-wakefield": "Cushman & Wakefield",
  colliers: "Colliers",
  newmark: "Newmark",
  "marcus-millichap": "Marcus & Millichap",
  "avison-young": "Avison Young",
  savills: "Savills",
  "nai-global": "NAI Global",
  transwestern: "Transwestern",
  matthews: "Matthews",
  srs: "SRS Real Estate Partners",
  hanley: "Hanley Investment Group",
  "kidder-mathews": "Kidder Mathews",
  "interra-realty": "Interra Realty",
  "essex-realty": "Essex Realty Group",
  "pyramid-brokerage": "Cushman & Wakefield | Pyramid Brokerage Company",
  "daum-commercial": "DAUM Commercial Real Estate Services",
  "foundry-commercial": "Foundry Commercial",
  "lyon-stahl": "Lyon Stahl",
};

// Targeted-detail (enrich) mode: read a worker claim batch, group by sourceKey,
// dispatch each group to its registered enricher (generic fallback when none),
// and emit the standard artifact with runMeta.mode="enrich". cre_ingest.py
// consumes this artifact unchanged.
async function enrichMain(claimPath: string): Promise<void> {
  const startedAt = observationNow();
  const raw = readFileSync(claimPath, "utf8");
  const parsed = JSON.parse(raw) as { items?: EnrichItem[]; matthewsTargetedRefresh?: unknown };
  const items = Array.isArray(parsed.items) ? parsed.items : [];
  const optedIn = flags["matthews-targeted-refresh"] === true;
  const hasContext = Object.hasOwn(parsed, "matthewsTargetedRefresh");
  if (optedIn !== hasContext) throw new Error("Matthews targeted: CLI opt-in and input context must agree");
  const context = optedIn ? validateMatthewsTargetedRefresh(parsed.matthewsTargetedRefresh) : undefined;
  const groups = groupEnrichItems(items);
  if (!OUT_PATH && groups.has("kidder-mathews")) {
    throw new Error("Kidder targeted enrichment requires a private --out file");
  }
  if (context && (MONITOR || (flags.source !== undefined && sourceArg !== "matthews") || groups.size !== 1 || !groups.has("matthews") || groups.get("matthews")?.length !== items.length)) {
    throw new Error("Matthews targeted: requires an exact Matthews-only enrichment input");
  }
  const companyFor = (key: string) =>
    ENRICH_COMPANY[key as SourceKey] ??
    allBuildoutFeeds.find((feed) => feed.sourceKey === key)?.company ??
    key;
  const { sources, listings, terminalCaptureFailure } = await runEnrichGroups(groups, resolveEnricher, companyFor, context);
  if (context) validateMatthewsTargetedRefresh(context);
  const privateEvidence = sources.some((source) => Array.isArray(source.retainedObservations) && source.retainedObservations.length > 0) ||
    listings.some((listing) => listing.srsRawRetention || listing.buildoutRawRetention || listing.kidderRawRetention || listing.newmarkNimRawRetention);
  const evidenceOnly = listings.length === 0 && privateEvidence;

  console.error(
    `enrich done: ${listings.length} listing(s) from ${groups.size} source group(s), ${brokers.length} unique brokers`
  );

  const out = {
    description:
      "Commercial real estate listings (for sale and for lease) collected from major brokerage websites via local self-hosted Firecrawl, normalized to a common structure.",
    runMeta: {
      apiUrl: API_URL,
      mode: "enrich",
      ...(terminalCaptureFailure ? { terminalCaptureFailure: true } : {}),
      enrichInput: claimPath,
      ...(evidenceOnly ? { evidenceOnly: true, evidencePurpose: "private_unqualified_source_observations" } : {}),
      ...(context ? {
        matthewsTargetedRefresh: context,
        freshness: {
          generationId: context.generationId,
          generationStartedAt: context.generationStartedAt,
          requireFreshDetails: true,
          requireFreshPropertyDetails: requireFreshPropertyDetails(),
        },
      } : {}),
      startedAt,
      finishedAt: observationNow(),
    },
    sources,
    listings,
    brokers: brokers.map((b) => prune(b) ?? {}),
    totalListings: listings.length,
  };
  const json = JSON.stringify(out);
  // All targeted artifacts belong to the worker's private custody, including
  // empty and bespoke-only results without retained observation arrays.
  if (terminalCaptureFailure) {
    const path = writeTerminalCollectorArtifact(OUT_PATH, json);
    console.error(`terminal partial artifact: ${path}`);
    process.exitCode = 1;
  } else writeCollectorArtifact(OUT_PATH, json, true);
  if (OUT_PATH) {
    console.error(`wrote ${OUT_PATH} (${(json.length / 1e6).toFixed(1)} MB)`);
  }
}

async function dispatch(): Promise<void> {
  flushPerformance({ terminal: false });
  try {
    const enrichInput = flags["enrich-input"];
    if (flags["observe-input"] === undefined && !enrichInput && !OUT_PATH &&
        requestedSources.some((key) => key === "srs" || key === "kidder-mathews" || key === "newmark" || allBuildoutFeeds.some((feed) => feed.sourceKey === key)) &&
        !(requestedSources.length === 1 && requestedSources[0] === "franklin-street")) {
      throw new Error("SRS, Kidder, Newmark and Buildout collection require a private --out file");
    }
    if (enrichInput && process.env.CRE_NEWMARK_PUBLISHED_DETAIL === "1" && !OUT_PATH)
      throw new Error("Newmark published-detail evidence requires a private --out file");
    if (flags["observe-input"] !== undefined) {
      if (!OUT_PATH) throw new Error("observe mode requires --out");
      const items = readObservationInput(flags["observe-input"]);
      try { reservePrivateCollectorDirectory(OUT_PATH); }
      catch { throw new Error("unable to reserve private observation output"); }
      try {
        const fetchDoc = items[0].sourceKey === "berger-commercial" ? (url: string) => fetchBergerObservationDoc(url) : undefined;
        const result = await observePages(items, fetchDoc, (source, url, doc) =>
          source === "berger-commercial" ? captureBergerObservationForCaller(source, url, doc)
            : captureBuildoutObservationForCaller(source, url, doc));
        const names = result.parts.map((_, index) => `part-${String(index + 1).padStart(4, "0")}.json`);
        for (let i = 0; i < result.parts.length; i++)
          writeCollectorArtifact(join(OUT_PATH, names[i]), JSON.stringify(result.parts[i]), true);
        writeCollectorArtifact(join(OUT_PATH, "run-summary.json"), JSON.stringify({ ...result.summary, parts: names }), true);
      } catch {
        try { writeCollectorArtifact(join(OUT_PATH, "run-summary.json"), JSON.stringify({kind: "observation_run_summary", runMeta: { mode: "observe", evidenceOnly: true }, error: "observation_incomplete"}), true); }
        catch { /* A previously written part remains available for inspection. */ }
        process.exitCode = 1;
      }
      return;
    }
    if (flags["matthews-targeted-refresh"] && !enrichInput) {
      throw new Error("Matthews targeted: requires --enrich-input");
    }
    if (enrichInput) {
      await enrichMain(enrichInput);
    } else {
      await main();
    }
  } finally {
    flushPerformance({ terminal: true });
  }
}

dispatch().catch((err) => {
  console.error(err);
  process.exit(providerExit ?? avisonBlockedExit ?? 1);
});
