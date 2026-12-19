import { buildoutRawScope, captureBuildoutRaw, preserveBuildoutRaw } from "./pure/buildout-raw-retention.js";
import { buildoutCanonicalAttributeMap, buildoutFieldObservations, MAX_BUILDOUT_FIELD_ATTRIBUTES, safeBuildoutSpaceLiteral } from "./buildout-field-observations.js";
import { observationNow } from "../lib/observation-clock.js";
import { ProviderCleanupUnknown, ProviderDeferred } from "../lib/provider-outcome.js";
import { providerRetryDelayMs } from "../lib/provider-delay.js";
import { cancelResponseBody } from "../lib/response-body.js";
import { possibleChallengeHeader } from "../lib/page-observations/index.js";
// sources/buildout.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { createHash } from "node:crypto";
import * as cheerio from "cheerio";
import { Marked } from "marked";
import { brokerRef } from "../lib/broker.js";
import {
  allBuildoutFeeds,
  buildoutFeedFor,
  type BuildoutFeedCoordinates,
} from "./buildout-feeds/index.js";
import { CONCURRENCY } from "../lib/config.js";
import { parseJsonBody, scrapeDoc, scrapeJson } from "../lib/scrape.js";
import { BuildoutCurrentInventoryProof, BuildoutInventoryProofPage, SourceResult, Tx } from "../types.js";
import { harvestDetail } from "../lib/harvest.js";
import { captureDetailTables } from "../lib/detail-tables/index.js";
import { assertBuildoutCaptureScope, BuildoutNativeCaptureError, BuildoutRepresentationError, publishBuildoutParsedPage, requireBuildoutJsonValue } from "../lib/source-evidence/buildout-page.js";
import { clean, isPerSfPriceText, num, pmap } from "../lib/util.js";
import { isPerSfText, parseLeaseRate, parseMoney, parseSizeText } from "../lib/parse.js";
import {
  generationMatches,
  refreshGenerationId,
  requireFreshDetails,
} from "../lib/freshness.js";


// --- Buildout platform (SVN, Lee & Associates): inventory JSON API, paginated ---
// The inventory feed has no server-side sale/lease filter; items carry a `sale`
// boolean (false = lease availability). Fetch the full inventory once per
// brokerage (cached across the sale and lease passes) and partition client-side.

export const BUILDOUT_STABLE_INVENTORY_SORT = "created_at asc, id asc";

type BuildoutInventoryResult = {
  items: any[];
  total: number | null;
  incomplete?: boolean;
  strictValidated?: boolean;
  generationId?: string | null;
  proofPages?: BuildoutInventoryProofPage[];
};

export const buildoutCache = new Map<string, BuildoutInventoryResult>();
export const buildoutFailureCache = new Map<string, Error>();

export type BuildoutInventoryOpts = {
  preferDirectJson?: boolean;
  directReferer?: string;
  inventorySort?: string;
  pageConcurrency?: number;
  requireCompletePages?: boolean;
  cacheSlug?: string;
  usePageCache?: boolean;
  recoveryPasses?: number;
  recoveryCooldownMs?: number;
  maxRecoveryPages?: number;
  jsonAttempts?: number;
  jsonBackoffMs?: number;
};

// Stable provider ordering reduces drift at page boundaries. Exact metadata,
// page shape and unique-ID checks still determine completeness.
export function strictBuildoutInventoryOpts(
  feed: Pick<BuildoutFeedCoordinates, "sourceKey" | "feedKey" | "listingsPage">
): BuildoutInventoryOpts {
  return {
    preferDirectJson: true,
    directReferer: feed.listingsPage,
    inventorySort: BUILDOUT_STABLE_INVENTORY_SORT,
    pageConcurrency: feed.sourceKey === "lee-associates" ? 3 : 1,
    requireCompletePages: true,
    cacheSlug: feed.feedKey,
    usePageCache: true,
    recoveryPasses: 1,
    recoveryCooldownMs: 15000,
    maxRecoveryPages: feed.sourceKey === "franklin-street" ? 30 : 60,
  };
}

export function buildoutInventoryUrl(
  pluginKey: string,
  page: number,
  inventorySort?: string
): string {
  const url = new URL(`https://buildout.com/plugins/${pluginKey}/inventory.json`);
  url.searchParams.set("page", String(page));
  if (inventorySort) url.searchParams.set("q[s][]", inventorySort);
  return url.toString();
}

export function buildoutQueryFingerprint(opts: BuildoutInventoryOpts): string {
  return JSON.stringify({
    inventorySort: clean(opts.inventorySort),
  });
}

function buildoutMemoryCacheKey(
  pluginKey: string,
  opts: BuildoutInventoryOpts
): string {
  return `${pluginKey}\u0000${buildoutQueryFingerprint(opts)}`;
}

export function requireCompleteBuildoutInventory(
  opts: BuildoutInventoryOpts
): boolean {
  return requireFreshDetails() || opts.requireCompletePages === true;
}

type BuildoutInventoryPageExpectation = {
  total: number;
  limit: number;
};

export function assertBuildoutInventoryPage(
  data: any,
  page: number,
  expected: BuildoutInventoryPageExpectation | null = null,
  strict = requireFreshDetails()
): BuildoutInventoryPageExpectation {
  if (!strict) {
    return {
      total: Number.isInteger(data?.meta?.total) && data.meta.total >= 0 ? data.meta.total : 0,
      limit: Number.isInteger(data?.meta?.limit) && data.meta.limit > 0 ? data.meta.limit : 30,
    };
  }
  if (!Array.isArray(data?.inventory)) {
    throw new Error(`Buildout page ${page} response lacks an inventory array`);
  }
  const total = data?.meta?.total;
  if (!Number.isInteger(total) || total < 0) {
    throw new Error(`Buildout page ${page} response lacks a valid integer meta.total`);
  }
  const limit = data?.meta?.limit;
  if (!Number.isInteger(limit) || limit <= 0) {
    throw new Error(`Buildout page ${page} response lacks a valid positive integer meta.limit`);
  }
  if (expected && (total !== expected.total || limit !== expected.limit)) {
    throw new Error(
      `Buildout page ${page} metadata changed from total=${expected.total}, limit=${expected.limit} ` +
        `to total=${total}, limit=${limit}`
    );
  }
  const pages = Math.max(1, Math.ceil(total / limit));
  if (!Number.isInteger(page) || page < 0 || page >= pages) {
    throw new Error(`Buildout page ${page} falls outside the declared ${pages}-page inventory`);
  }
  const expectedRows = page < pages - 1 ? limit : total - page * limit;
  if (data.inventory.length !== expectedRows) {
    throw new Error(
      `Buildout page ${page} expected ${expectedRows} inventory rows from total=${total}, ` +
        `limit=${limit}, received ${data.inventory.length}`
    );
  }
  return { total, limit };
}

export function assertBuildoutInventoryReconciled(
  items: any[],
  total: number | null,
  strict = requireFreshDetails()
): void {
  if (!strict) return;
  if (!Number.isInteger(total) || (total as number) < 0) {
    throw new Error("Buildout strict inventory reconciliation requires a valid provider total");
  }
  const identities = new Set<string>();
  for (const item of items) {
    const id =
      typeof item?.id === "string" || typeof item?.id === "number"
        ? clean(String(item.id))
        : null;
    if (!id) {
      throw new Error("Buildout inventory row is missing a stable id");
    }
    if (identities.has(id)) {
      throw new Error(`Buildout duplicate inventory identity ${id}`);
    }
    identities.add(id);
  }
  if (identities.size !== total) {
    throw new Error(
      `Buildout reconciled ${identities.size} unique inventory rows against provider total ${total}`
    );
  }
}

// Parse a Buildout "Available" attribute (e.g. "175 - 2,396 SF" or "4,750 SF")
// into the available / min-divisible / max-divisible square-foot triple that
// cre_ingest.to_row lifts into existing cre_listings columns. Returns an empty
// object when no numeric SF is present. Pure; never throws.
export function buildoutAvailableSf(text: string | null | undefined): {
  availableSf?: number;
  minDivisibleSf?: number;
  maxDivisibleSf?: number;
} {
  const t = clean(text);
  if (!t || !/sf|sq|square/i.test(t)) return {};
  const nums = (t.match(/\d[\d,]*(?:\.\d+)?/g) ?? [])
    .map((n) => Number(n.replace(/,/g, "")))
    .filter((n) => Number.isFinite(n) && n > 0);
  if (!nums.length) return {};
  if (nums.length === 1) return { availableSf: nums[0], minDivisibleSf: nums[0], maxDivisibleSf: nums[0] };
  const lo = Math.min(...nums);
  const hi = Math.max(...nums);
  return { availableSf: lo, minDivisibleSf: lo, maxDivisibleSf: hi };
}

export function envBool(name: string): boolean {
  return ["1", "true", "yes", "on"].includes((process.env[name] ?? "").toLowerCase());
}

/**
 * Opt in to a live Buildout inventory pass when a normal source run would
 * otherwise reuse its durable page cache.  The cache is still written with
 * successfully fetched pages so the recovery path has the newest good copy.
 *
 * This deliberately does not bypass the in-process inventory cache: sale and
 * lease collection share the one live inventory read made by this invocation.
 */
export function buildoutRefreshPageCache(): boolean {
  return envBool("BUILDOUT_REFRESH_PAGE_CACHE");
}

export function buildoutPageCachePolicy(opts: BuildoutInventoryOpts): {
  read: boolean;
  write: boolean;
} {
  const cacheOnly = envBool("BUILDOUT_CACHE_ONLY");
  const assembleFromCache = envBool("BUILDOUT_ASSEMBLE_FROM_CACHE");
  const refresh = buildoutRefreshPageCache();
  if (refresh && (cacheOnly || assembleFromCache)) {
    throw new Error(
      "BUILDOUT_REFRESH_PAGE_CACHE=1 cannot be combined with BUILDOUT_CACHE_ONLY=1 or BUILDOUT_ASSEMBLE_FROM_CACHE=1"
    );
  }
  // Every successful live page is written as generation-scoped recovery
  // evidence. Ordinary collection never reads that cache: a fresh invocation
  // must observe the public provider again. Cache reads require an explicit
  // operator mode. BUILDOUT_REFRESH_PAGE_CACHE keeps writes enabled but forces
  // another live read after an identity/count failure.
  const explicitRead =
    envBool("BUILDOUT_USE_PAGE_CACHE") || cacheOnly || assembleFromCache;
  return { read: explicitRead && !refresh, write: true };
}

export function envInt(name: string): number | null {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === "") return null;
  const n = Number(raw);
  return Number.isFinite(n) ? Math.max(0, Math.trunc(n)) : null;
}

export function buildoutCacheSlug(company: string, pluginKey: string, opts: BuildoutInventoryOpts): string {
  return (
    opts.cacheSlug ??
    company
      .toLowerCase()
      .replace(/&/g, "and")
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "") ??
    pluginKey.slice(0, 12)
  );
}

export function buildoutCacheDir(): string {
  return process.env.BUILDOUT_CACHE_DIR ?? "out/cache/buildout";
}

export function buildoutPageCachePath(company: string, pluginKey: string, page: number, opts: BuildoutInventoryOpts): string {
  return `${buildoutCacheDir()}/${buildoutCacheSlug(company, pluginKey, opts)}/page-${String(page).padStart(4, "0")}.json`;
}

type BuildoutPageObservation = {
  observedAt: string;
  generationId: string | null;
  cacheDisposition: "live" | "generation_cache";
  endpoint?: string;
  transport?: "direct_json" | "firecrawl_json";
  parsedJsonSha256?: string;
};

function observeValidatedPage(data: any, endpoint: string, transport: "direct_json" | "firecrawl_json"): any {
  return annotateBuildoutPage(data, {
    observedAt: observationNow(),
    generationId: refreshGenerationId(),
    cacheDisposition: "live",
    endpoint,
    transport,
    parsedJsonSha256: createHash("sha256").update(JSON.stringify(data), "utf8").digest("hex"),
  });
}

// An unusable receipt never changes ordinary collection semantics. The explicit
// opt-in consumer requires this proof and refuses unknown lifecycle/URL facts.
function buildoutProofPage(data: any, index: number): BuildoutInventoryProofPage | null {
  const observation = buildoutPageObservation(data);
  if (!observation?.generationId || !generationMatches(observation.generationId) ||
      !observation.endpoint || !observation.transport || !observation.parsedJsonSha256 ||
      !Array.isArray(data?.inventory)) return null;
  const rows = [];
  for (const row of data.inventory) {
    if (!["sale", "closed", "under_contract", "also_for_sale_or_lease"].every(
      (key) => typeof row?.[key] === "boolean"
    ) || !["string", "number"].includes(typeof row?.id) || !clean(String(row.id)) ||
      typeof row?.show_link !== "string" || !clean(row.show_link)) return null;
    rows.push({
      id: String(row.id), showLink: row.show_link, sale: row.sale, closed: row.closed,
      underContract: row.under_contract, alsoForSaleOrLease: row.also_for_sale_or_lease,
    });
  }
  return {
    index, endpoint: observation.endpoint, observedAt: observation.observedAt,
    generationId: observation.generationId, cacheDisposition: observation.cacheDisposition,
    transport: observation.transport, parsedJsonSha256: observation.parsedJsonSha256,
    total: data.meta.total, limit: data.meta.limit, rows,
  };
}

const buildoutObservations = new WeakMap<object, BuildoutPageObservation>();

function buildoutPageObservation(data: unknown): BuildoutPageObservation | undefined {
  return data !== null && typeof data === "object" ? buildoutObservations.get(data) : undefined;
}

function annotateBuildoutPage(data: any, observation: BuildoutPageObservation): any {
  if (data && typeof data === "object") buildoutObservations.set(data, observation);
  return data;
}

function buildoutInventoryRows(data: any): any[] {
  const observation = buildoutPageObservation(data);
  return (Array.isArray(data?.inventory) ? data.inventory : []).map((item: any) => {
    // JSON.parse gives each object its own identity. Preserve the legacy
    // projection for malformed non-object rows in non-strict inventories.
    const row = item && typeof item === "object" && !Array.isArray(item) ? item : { ...item };
    if (observation) annotateBuildoutPage(row, observation);
    return row;
  });
}

export function readBuildoutPageCache(
  company: string,
  pluginKey: string,
  page: number,
  opts: BuildoutInventoryOpts
): any | null {
  const path = buildoutPageCachePath(company, pluginKey, page, opts);
  if (!existsSync(path)) return null;
  try {
    const cached = JSON.parse(readFileSync(path, "utf8"));
    if (cached.pluginKey !== pluginKey || cached.page !== page) return null;
    if (cached.queryFingerprint !== buildoutQueryFingerprint(opts)) return null;
    if (!generationMatches(cached.generationId)) return null;
    const data = cached.data;
    if (!data || !Array.isArray(data.inventory)) return null;
    requireBuildoutJsonValue(data);
    if (typeof cached.cachedAt !== "string" || !Number.isFinite(Date.parse(cached.cachedAt))) {
      return null;
    }
    // Old cache files retain their original freshness behavior but cannot acquire
    // proof retroactively. Verify new provenance against the retained parsed page.
    const evidence = cached.observation;
    const validEvidence = evidence && evidence.observedAt === cached.cachedAt &&
      evidence.generationId === cached.generationId &&
      evidence.endpoint === buildoutInventoryUrl(pluginKey, page, opts.inventorySort) &&
      ["direct_json", "firecrawl_json"].includes(evidence.transport) &&
      evidence.parsedJsonSha256 === createHash("sha256").update(JSON.stringify(data), "utf8").digest("hex");
    return annotateBuildoutPage(data, {
      ...(validEvidence ? evidence : {}),
      observedAt: cached.cachedAt,
      generationId: cached.generationId ?? null,
      cacheDisposition: "generation_cache",
    });
  } catch (error) {
    if (error instanceof BuildoutRepresentationError) throw error;
    return null;
  }
}

export function writeBuildoutPageCache(
  company: string,
  pluginKey: string,
  page: number,
  opts: BuildoutInventoryOpts,
  data: any
): void {
  if (!data || !Array.isArray(data.inventory)) return;
  requireBuildoutJsonValue(data);
  const path = buildoutPageCachePath(company, pluginKey, page, opts);
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp-${process.pid}-${Date.now()}`;
  const observation = buildoutPageObservation(data);
  const cachedAt = observation?.observedAt ?? observationNow();
  writeFileSync(tmp, JSON.stringify({
    pluginKey,
    page,
    queryFingerprint: buildoutQueryFingerprint(opts),
    cachedAt,
    generationId: observation?.generationId ?? refreshGenerationId(),
    observation,
    data,
  }));
  renameSync(tmp, path);
}

export function buildoutPageWindow(pages: number): { start: number; end: number } | null {
  const start = envInt("BUILDOUT_PAGE_START");
  const end = envInt("BUILDOUT_PAGE_END");
  if (start === null && end === null) return null;
  const lo = Math.max(0, start ?? 0);
  const hi = Math.min(pages - 1, end ?? lo);
  if (hi < lo) throw new Error(`invalid Buildout page window ${lo}-${hi}`);
  return { start: lo, end: hi };
}

export function buildoutJitterMs(): [number, number] | null {
  const raw = process.env.BUILDOUT_PAGE_JITTER_MS;
  if (!raw) return null;
  const parts = raw.split(",").map((p) => Number(p.trim()));
  if (!parts.every(Number.isFinite)) return null;
  const lo = Math.max(0, Math.trunc(parts[0] ?? 0));
  const hi = Math.max(lo, Math.trunc(parts[1] ?? parts[0] ?? 0));
  return [lo, hi];
}

export async function sleepBuildoutJitter(): Promise<void> {
  const jitter = buildoutJitterMs();
  if (!jitter || jitter[1] <= 0) return;
  const [lo, hi] = jitter;
  const ms = lo + Math.floor(Math.random() * (hi - lo + 1));
  await new Promise((r) => setTimeout(r, ms));
}

const BUILDOUT_DIRECT_BUDGET_MS = 15_000;

function isProviderHold(error: unknown): error is ProviderDeferred | ProviderCleanupUnknown {
  return error instanceof ProviderDeferred || error instanceof ProviderCleanupUnknown;
}

class BuildoutDirectBackpressure extends ProviderDeferred {
  readonly headers = new Headers();
  constructor(readonly status: number, retryAfter: string | null) {
    super(`direct GET ${status} (Buildout requested a retry delay)`);
    if (retryAfter !== null) this.headers.set("retry-after", retryAfter);
  }
}

type BuildoutRequestControl = { notBefore: number; hold?: ProviderDeferred | ProviderCleanupUnknown };

async function awaitBuildoutRequestWindow(control: BuildoutRequestControl, deadline = Infinity): Promise<void> {
  for (;;) {
    if (control.hold) throw control.hold;
    const waitMs = Math.ceil(control.notBefore - performance.now());
    if (waitMs <= 0) return;
    if (performance.now() + waitMs >= deadline) {
      control.hold = new ProviderDeferred("Buildout provider retry delay exceeds the direct request budget");
      throw control.hold;
    }
    await new Promise<void>(resolve => setTimeout(resolve, waitMs));
  }
}

export async function directBuildoutJson(
  url: string, referer: string, timeoutMs = BUILDOUT_DIRECT_BUDGET_MS
): Promise<any> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      signal: controller.signal,
      headers: {
        accept: "application/json,text/plain,*/*",
        "user-agent":
          "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
        referer,
      },
    });
    const denied = [401, 403, 451].includes(res.status);
    const ratePressure = res.status === 429 || (!res.ok && res.headers.has("retry-after"));
    if (denied || ratePressure) {
      const settled = await cancelResponseBody(res.body, Math.min(1000, timeoutMs));
      if (!settled) throw new ProviderCleanupUnknown(`direct GET ${res.status} response did not settle`);
      if (denied) throw new ProviderDeferred(`direct GET ${res.status} (Buildout access refused)`);
      throw new BuildoutDirectBackpressure(res.status, res.headers.get("retry-after"));
    }
    const body = await res.text();
    const parsed = parseJsonBody(body);
    if (parsed === null && body.trimStart().startsWith("<") && possibleChallengeHeader(body)) {
      throw new ProviderDeferred(`direct GET ${res.status} (Buildout access challenge)`);
    }
    if (res.ok && parsed !== null) {
      requireBuildoutJsonValue(parsed);
      return observeValidatedPage(parsed, res.url || url, "direct_json");
    }
    const contentType = res.headers.get("content-type") ?? "unknown";
    const shape = parsed === null ? "non-json" : "json-error-status";
    throw new Error(`direct GET ${res.status} ${contentType} (${shape})`);
  } finally {
    clearTimeout(timer);
  }
}

async function directBuildoutInventoryPage(url: string, referer: string, control: BuildoutRequestControl): Promise<any> {
  const deadline = performance.now() + BUILDOUT_DIRECT_BUDGET_MS;
  let pressure: BuildoutDirectBackpressure | undefined;
  let connectTimeout: TypeError | undefined;
  let pressureCount = 0;
  for (;;) {
    await awaitBuildoutRequestWindow(control, deadline);
    if (control.hold) throw control.hold;
    const remaining = Math.floor(deadline - performance.now());
    if (remaining <= 0) {
      if (pressure) control.hold = pressure;
      throw pressure ?? connectTimeout ?? new Error("Buildout direct request budget exhausted");
    }
    try {
      return await directBuildoutJson(url, referer, remaining);
    } catch (error) {
      if (error instanceof ProviderCleanupUnknown) control.hold = error;
      if (control.hold) throw control.hold;
      // Node can time out before connecting. Retry only that GET, inside the
      // original deadline. Never retry an ambiguous body read or a refusal.
      if (!pressure && !connectTimeout && error instanceof TypeError &&
          (error.cause as NodeJS.ErrnoException | undefined)?.code === "UND_ERR_CONNECT_TIMEOUT" &&
          performance.now() < deadline) {
        connectTimeout = error;
        console.error("Buildout connection timed out, retrying once");
        continue;
      }
      if (error instanceof BuildoutDirectBackpressure) {
        pressure = error;
        const delayMs = providerRetryDelayMs(error.headers, error.status, deadline - performance.now(), ++pressureCount);
        if (delayMs !== null) {
          control.notBefore = Math.max(control.notBefore, performance.now() + delayMs);
          await sleepBuildoutJitter();
          continue;
        }
      }
      if (error instanceof BuildoutRepresentationError) throw error;
      const hold = isProviderHold(error) ? error : pressure;
      if (!hold) throw error;
      control.hold = hold;
      throw hold;
    }
  }
}

export async function fetchBuildoutInventoryPage(
  company: string,
  pluginKey: string,
  page: number,
  opts: BuildoutInventoryOpts,
  expected: BuildoutInventoryPageExpectation | null = null,
  control: BuildoutRequestControl = { notBefore: 0 }
): Promise<any> {
  assertBuildoutCaptureScope(pluginKey, opts.cacheSlug);
  const url = buildoutInventoryUrl(pluginKey, page, opts.inventorySort);
  const requireComplete = requireCompleteBuildoutInventory(opts);
  const cachePolicy = buildoutPageCachePolicy(opts);
  if (cachePolicy.read) {
    const cached = readBuildoutPageCache(company, pluginKey, page, opts);
    if (cached) {
      captureBuildoutParsedPage(pluginKey, page, opts, cached, "generation_cache", null);
      return cached;
    }
    if (envBool("BUILDOUT_ASSEMBLE_FROM_CACHE")) {
      throw new Error(`missing Buildout cache page ${page} for ${buildoutCacheSlug(company, pluginKey, opts)}`);
    }
  }
  await sleepBuildoutJitter();
  let data: any;
  let directSucceeded = false;
  if (opts.preferDirectJson) {
    try {
      data = await directBuildoutInventoryPage(url, opts.directReferer ?? "https://buildout.com/", control);
      directSucceeded = true;
      if (page === 0) console.error(`  ${company}: direct Buildout JSON available`);
    } catch (err) {
      if (err instanceof BuildoutRepresentationError || isProviderHold(err)) throw err;
      console.error(`  ${company}: direct Buildout JSON failed for page ${page} (${err}); falling back to Firecrawl`);
    }
  }
  const directObservation = buildoutPageObservation(data);
  if (data == null) await awaitBuildoutRequestWindow(control);
  if (control.hold) throw control.hold;
  data ??= await scrapeJson(url, {
    timeout: 60000,
    jsonAttempts: opts.jsonAttempts,
    jsonBackoffMs: opts.jsonBackoffMs,
    onNonJson: (attempt: number, status: number | null) => {
      const feed = allBuildoutFeeds.find((item) => item.pluginKey === pluginKey)?.feedKey ?? "unknown";
      console.error(`  ${feed}: Firecrawl non-JSON page ${page} attempt ${attempt} status ${status ?? "unknown"}`);
    },
    ...(requireFreshDetails() ? { maxAge: 0 } : {}),
  });
  if (!directSucceeded) requireBuildoutJsonValue(data);
  captureBuildoutParsedPage(pluginKey, page, opts, data, "live", directSucceeded ? "direct_json" : "firecrawl_json");
  // Reject malformed, partial, or cross-page-incoherent strict pages before
  // they can poison the generation-scoped recovery cache.
  assertBuildoutInventoryPage(data, page, expected, requireComplete);
  if (!directObservation) observeValidatedPage(data, url, "firecrawl_json");
  if (cachePolicy.write) writeBuildoutPageCache(company, pluginKey, page, opts, data);
  return data;
}

function captureBuildoutParsedPage(pluginKey: string, page: number, opts: BuildoutInventoryOpts, data: any,
  disposition: "generation_cache" | "live", liveTransport: "direct_json" | "firecrawl_json" | null): void {
  const observed = buildoutPageObservation(data);
  const sourceObservedAt = typeof observed?.observedAt === "string" ? observed.observedAt : null;
  const transport = disposition === "generation_cache"
    ? (observed?.transport === "direct_json" || observed?.transport === "firecrawl_json" ? observed.transport : null)
    : liveTransport;
  publishBuildoutParsedPage({ pluginKey, cacheSlug: opts.cacheSlug, page, inventorySort: opts.inventorySort,
    data, sourceObservedAt, cacheDisposition: disposition, transport });
}

export async function buildoutInventory(
  company: string,
  pluginKey: string,
  opts: BuildoutInventoryOpts = {}
): Promise<BuildoutInventoryResult> {
  assertBuildoutCaptureScope(pluginKey, opts.cacheSlug);
  const requireComplete = requireCompleteBuildoutInventory(opts);
  const memoryCacheKey = buildoutMemoryCacheKey(pluginKey, opts);
  const cached = buildoutCache.get(memoryCacheKey);
  if (
    cached &&
    (!requireComplete ||
      (cached.strictValidated === true && generationMatches(cached.generationId)))
  ) {
    return cached;
  }
  if (cached) buildoutCache.delete(memoryCacheKey);
  const cachedFailure = buildoutFailureCache.get(memoryCacheKey);
  if (cachedFailure) throw cachedFailure;
  const control: BuildoutRequestControl = { notBefore: 0 };
  const first = await fetchBuildoutInventoryPage(company, pluginKey, 0, opts, null, control)
    .catch(error => {
      if (isProviderHold(error)) buildoutFailureCache.set(memoryCacheKey, error);
      throw error;
    });
  const firstPage = assertBuildoutInventoryPage(first, 0, null, requireComplete);
  const total: number | null = requireComplete ? firstPage.total :
    Number.isInteger(first?.meta?.total) && first.meta.total >= 0 ? first.meta.total : null;
  const limit: number = requireComplete ? firstPage.limit :
    Number.isInteger(first?.meta?.limit) && first.meta.limit > 0 ? first.meta.limit : 30;
  const declaredPages = total && total > limit ? Math.ceil(total / limit) : 1;
  if (requireComplete && declaredPages > 1200) {
    throw new Error(
      `${company}: Buildout declared ${declaredPages} pages, exceeding the 1200-page safety cap`
    );
  }
  const pages = Math.min(declaredPages, 1200);
  const pageWindow = buildoutPageWindow(pages);
  const cacheOnly = envBool("BUILDOUT_CACHE_ONLY");
  const assembleFromCache = envBool("BUILDOUT_ASSEMBLE_FROM_CACHE");
  if (pageWindow) {
    console.error(
      `  ${company}: Buildout page window ${pageWindow.start}-${pageWindow.end}/${pages - 1}${
        cacheOnly ? " (cache-only)" : assembleFromCache ? " (assembling from cache)" : ""
      }`
    );
  }
  const observedPages = new Map<number, any>([[0, first]]);
  const failedPages = new Set<number>();
  const attemptedPages = new Set<number>([0]);
  const unattemptedPages = new Set<number>();
  if (total && total > limit) {
    const failureLimit = Math.max(3, Math.floor(pages * 0.03));
    const allPageNums = Array.from({ length: pages - 1 }, (_, i) => i + 1);
    const pageNums =
      pageWindow && !assembleFromCache
        ? allPageNums.filter((p) => p >= pageWindow.start && p <= pageWindow.end)
        : allPageNums;
    if (pageWindow && !assembleFromCache) {
      for (const p of allPageNums) {
        if (!pageNums.includes(p)) unattemptedPages.add(p);
      }
    }
    const pageConcurrency = Math.max(1, Math.min(opts.pageConcurrency ?? Math.min(CONCURRENCY, 2), pageNums.length));
    let done = 1;
    let aborting = false;
    await pmap(pageNums, pageConcurrency, async (p) => {
      if (aborting || control.hold) {
        unattemptedPages.add(p);
        return;
      }
      try {
        attemptedPages.add(p);
        const d = await fetchBuildoutInventoryPage(
          company,
          pluginKey,
          p,
          opts,
          requireComplete ? firstPage : null,
          control
        );
        assertBuildoutInventoryPage(d, p, firstPage, requireComplete);
        observedPages.set(p, d);
        done++;
        if (done % 25 === 0) console.error(`  ${company}: inventory page ${done}/${pages}`);
      } catch (err) {
        if (isProviderHold(err)) return;
        if (err instanceof BuildoutNativeCaptureError || err instanceof BuildoutRepresentationError) throw err;
        failedPages.add(p);
        console.error(`  ${company}: inventory page ${p} FAILED after retries: ${err}`);
        if (failedPages.size > failureLimit) {
          aborting = true;
        }
      }
    }).catch(error => {
      // A sibling may discover an unsettled response while pmap drains.
      if (!control.hold) throw error;
    });

    if (control.hold) {
      buildoutFailureCache.set(memoryCacheKey, control.hold);
      throw control.hold;
    }
    const recoveryPasses = assembleFromCache ? 0 : opts.recoveryPasses ?? 0;
    const maxRecoveryPages = opts.maxRecoveryPages ?? failureLimit;
    for (let pass = 1; pass <= recoveryPasses && failedPages.size > 0; pass++) {
      if (failedPages.size > maxRecoveryPages) break;
      const retryPages = [...failedPages].sort((a, b) => a - b);
      console.error(
        `  ${company}: retrying ${retryPages.length} failed Buildout page(s), recovery pass ${pass}/${recoveryPasses}`
      );
      await new Promise((r) => setTimeout(r, opts.recoveryCooldownMs ?? 15000));
      for (const p of retryPages) {
        try {
          let d: any;
          let directRecovered = false;
          if (opts.preferDirectJson) {
            try {
              d = await directBuildoutInventoryPage(
                buildoutInventoryUrl(pluginKey, p, opts.inventorySort),
                opts.directReferer ?? "https://buildout.com/",
                control
              );
              directRecovered = true;
            } catch (err) {
              if (err instanceof BuildoutRepresentationError || isProviderHold(err)) throw err;
              d = await fetchBuildoutInventoryPage(
                company,
                pluginKey,
                p,
                {
                  ...opts,
                  jsonAttempts: opts.jsonAttempts ?? 4,
                  jsonBackoffMs: opts.jsonBackoffMs ?? 12000,
                },
                requireComplete ? firstPage : null,
                control
              );
            }
          } else {
            d = await fetchBuildoutInventoryPage(
              company,
              pluginKey,
              p,
              {
                ...opts,
                jsonAttempts: opts.jsonAttempts ?? 4,
                jsonBackoffMs: opts.jsonBackoffMs ?? 12000,
              },
              requireComplete ? firstPage : null,
              control
            );
          }
          if (directRecovered) captureBuildoutParsedPage(pluginKey, p, opts, d, "live", "direct_json");
          assertBuildoutInventoryPage(d, p, firstPage, requireComplete);
          if (!buildoutPageObservation(d)) {
            annotateBuildoutPage(d, {
              observedAt: observationNow(),
              generationId: refreshGenerationId(),
              cacheDisposition: "live",
            });
          }
          observedPages.set(p, d);
          if (buildoutPageCachePolicy(opts).write) {
            writeBuildoutPageCache(company, pluginKey, p, opts, d);
          }
          failedPages.delete(p);
          console.error(`  ${company}: recovered Buildout inventory page ${p}`);
        } catch (err) {
          if (isProviderHold(err)) {
            buildoutFailureCache.set(memoryCacheKey, err);
            throw err;
          }
          if (err instanceof BuildoutNativeCaptureError || err instanceof BuildoutRepresentationError) throw err;
          console.error(`  ${company}: inventory page ${p} still failed on recovery pass ${pass}: ${err}`);
        }
      }
    }

    if (cacheOnly) {
      const missingAttempted = [...pageNums].filter((p) => !observedPages.has(p));
      const cacheError = new Error(
        `${company}: cache-only Buildout window complete (${pageWindow?.start ?? 0}-${pageWindow?.end ?? pages - 1}); ` +
          `${attemptedPages.size} page(s) attempted, ${missingAttempted.length} selected page(s) missing; not producing listing artifact`
      );
      buildoutFailureCache.set(memoryCacheKey, cacheError);
      throw cacheError;
    }

    if (pageWindow && !assembleFromCache) {
      const windowError = new Error(
        `${company}: Buildout page window was requested without BUILDOUT_CACHE_ONLY=1 or BUILDOUT_ASSEMBLE_FROM_CACHE=1; refusing partial listing artifact`
      );
      buildoutFailureCache.set(memoryCacheKey, windowError);
      throw windowError;
    }

    if (assembleFromCache) {
      for (let p = 0; p < pages; p++) {
        if (!observedPages.has(p)) failedPages.add(p);
      }
    }

    // A few rate-limited pages are tolerable (gap fills on the next run);
    // a large gap means the feed is unusable and must not be cached or
    // ingested (mark-missing on a gappy run would soft-delete live rows).
    if (opts.requireCompletePages ? failedPages.size > 0 : failedPages.size > failureLimit) {
      const failed = [...failedPages].sort((a, b) => a - b);
      const shown = failed.slice(0, 20).join(",");
      const suffix = failed.length > 20 ? `... (+${failed.length - 20} more)` : "";
      const unattempted = unattemptedPages.size ? `, ${unattemptedPages.size} unattempted page(s)` : "";
      const abortError = new Error(
        `${company}: ${failedPages.size}/${pages} inventory pages failed (${shown}${suffix}${unattempted}); aborting this source`
      );
      buildoutFailureCache.set(memoryCacheKey, abortError);
      throw abortError;
    }
  }
  const items: any[] = [];
  // Pages may finish out of order. Flatten once after recovery in provider order.
  for (let p = 0; p < pages; p++) items.push(...buildoutInventoryRows(observedPages.get(p)));
  assertBuildoutInventoryReconciled(items, total, requireComplete);
  // In non-strict mode retain readable rows, but do not imply complete
  // coverage when the same page and identity checks used by strict mode fail.
  let incompleteShape = false;
  if (!requireComplete) {
    try {
      const expected = assertBuildoutInventoryPage(first, 0, null, true);
      for (const [page, data] of observedPages) {
        assertBuildoutInventoryPage(data, page, expected, true);
      }
      assertBuildoutInventoryReconciled(items, total, true);
    } catch {
      incompleteShape = true;
    }
  }
  const proofPages = Array.from({ length: pages }, (_, index) =>
    observedPages.has(index) ? buildoutProofPage(observedPages.get(index), index) : null
  );
  const result: BuildoutInventoryResult = {
    ...(requireComplete && proofPages.every((page) => page !== null)
      ? { proofPages: proofPages as BuildoutInventoryProofPage[] } : {}),
    items,
    total,
    incomplete: incompleteShape || failedPages.size > 0 || unattemptedPages.size > 0 || declaredPages > pages,
    strictValidated: requireComplete,
    generationId: refreshGenerationId(),
  };
  buildoutCache.set(memoryCacheKey, result);
  console.error(
    `  ${company}: full inventory cached (${items.length} items, total ${total ?? "?"}${failedPages.size ? `, ${failedPages.size} pages skipped` : ""})`
  );
  return result;
}

// --- Tier-B (enrich-input only) Buildout detail iframe resolver + enricher ---
//
// The bulk srcBuildout path reads inventory.json ONLY; the per-property
// media / virtual-tour / full image gallery / OM documents live inside the
// Buildout detail IFRAME, which the bulk path never renders. Those are captured
// forward-only via the monitor -> cre_enrichment_queue -> cre_enrich.py Tier-B
// worker, which calls collect.ts --enrich-input. This block is invoked ONLY on
// that enrich path; it does NOT add detail rendering to the daily bulk collect.

// Static per-source Buildout coordinates the EnrichItem does not carry: the
// plugin key and the brokerage host that compose the iframe content URL. The
// host is also recoverable from item.url, but pinning it keeps a malformed
// show_link from yielding a wrong-host iframe URL.
export type BuildoutDetailConfig = {
  pluginKey: string;
  host: string;
  /** Permit a source-provided HTTP listing URL as local route input only. */
  allowHttpListingInput?: boolean;
  /**
   * Public listing hosts allowed to supply `propertyId` values for this
   * plugin, with central bare/www equivalence. A queue row must prove ownership
   * before its slug is used to fetch and complete a Buildout detail claim.
   */
  listingHosts: readonly string[];
  company: string;
};

function coreBuildoutDetailConfig(sourceKey: "svn" | "lee-associates"): BuildoutDetailConfig {
  const feed = buildoutFeedFor(sourceKey);
  if (!feed) throw new Error(`missing Buildout coordinates for ${sourceKey}`);
  return {
    pluginKey: feed.pluginKey,
    host: feed.detailHost,
    listingHosts: [feed.detailHost],
    company: feed.company,
  };
}

export const BUILDOUT_ENRICH_CONFIG: Record<string, BuildoutDetailConfig> = {
  svn: coreBuildoutDetailConfig("svn"),
  "lee-associates": coreBuildoutDetailConfig("lee-associates"),
};

// Pull the Buildout property slug (the show_link `?propertyId=` value) off a
// listing url, dropping the dual-mode `-sale` / `-lease` suffix for the shared
// canonical identity using the same case-sensitive rule as cre_ingest.to_row.
// Detail requests retain the literal propertyId. Returns
// null when no propertyId is present. Pure; never throws.
export function buildoutSlugFromUrl(url: string | null): string | null {
  const u = clean(url);
  if (!u) return null;
  try {
    const parsed = new URL(u);
    const pid = parsed.searchParams.get("propertyId");
    if (pid) return pid.replace(/-(?:sale|lease)$/, "") || null;
  } catch {
    const m = u.match(/[?&]propertyId=([^&#]+)/i);
    if (m) return decodeURIComponent(m[1]).replace(/-(?:sale|lease)$/, "") || null;
  }
  return null;
}

// Listing ownership permits only the same DNS host with one optional leading
// www. label. Keep the configured iframe host and the original listing URL intact.
function buildoutOwnedListingUrl(
  listingUrl: string | null,
  listingHosts: readonly string[],
  allowHttp = false
): URL | null {
  const rawUrl = clean(listingUrl);
  if (!rawUrl || rawUrl !== listingUrl || /[\s\x00-\x1f\x7f]/.test(rawUrl)) return null;
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return null;
  }
  // URL normalizes an explicit default `:443` away, so inspect the original
  // authority too. These listing hosts are DNS names, not IPv6 literals.
  const authority = rawUrl.match(/^https?:\/\/([^/?#]+)(?:[/?#]|$)/i)?.[1] ?? "";
  const hostPort = authority.slice(authority.lastIndexOf("@") + 1);
  if (
    !(parsed.protocol === "https:" || (allowHttp && parsed.protocol === "http:")) ||
    !authority ||
    authority.toLowerCase() !== parsed.hostname ||
    authority.includes("@") ||
    parsed.username ||
    parsed.password ||
    parsed.port ||
    hostPort.includes(":") ||
    rawUrl.includes("#") ||
    !listingHosts.some(
      (host) => parsed.hostname.toLowerCase().replace(/^www\./, "") ===
        host.toLowerCase().replace(/^www\./, "")
    )
  ) {
    return null;
  }
  return parsed;
}

// Inventory metadata can publish HTTP or path-routed listing URLs. Keep the
// provider's literal URL and the existing ingest identity; this does not prove
// HTTP redirects/TLS or make path URLs resolvable by the detail iframe helper.
function buildoutLiteralPropertyId(parsed: URL, listingUrl: string): string | null {
  if (parsed.search.slice(1).split("&").some(part => {
    const key = part.split("=", 1)[0];
    return key !== "propertyId" && new URLSearchParams(part).has("propertyId");
  })) return null;
  const values = parsed.searchParams.getAll("propertyId").filter(Boolean);
  const literals = [...listingUrl.matchAll(/[?&]propertyId=([^&#]+)/g)].map(match => match[1]);
  if (values.length !== 1 || literals.length !== 1 || literals[0] !== values[0] ||
      !/^[A-Za-z0-9_-]+$/.test(values[0]) || !values[0].replace(/-(sale|lease)$/, "")) return null;
  return values[0];
}

function buildoutInventoryListingUrl(listingUrl: string, host: string): URL | null {
  const parsed = buildoutOwnedListingUrl(listingUrl, [host], true);
  if (!parsed) return null;
  const rawPath = listingUrl.match(/^https?:\/\/[^/?#]+([^?#]*)/i)?.[1] ?? "";
  if ((rawPath || "/") !== parsed.pathname) return null;
  if (parsed.searchParams.has("propertyId")) {
    if (!buildoutLiteralPropertyId(parsed, listingUrl)) return null;
  } else {
    const leaf = parsed.pathname.replace(/\/$/, "").split("/").at(-1)?.toLowerCase();
    if (parsed.search || !/^\/(?:[A-Za-z0-9_-]+\/)+[A-Za-z0-9_-]+\/?$/.test(parsed.pathname) ||
        ["properties", "listings", "inventory", "search", "property-search", "available-properties"].includes(leaf ?? "")) return null;
  }
  return parsed;
}

// Compose the Buildout detail iframe content URL for a source. Returns null when
// the input URL is not a clean admitted listing URL (HTTPS by default)
// (with one optional leading www. label), or when the slug cannot be derived.
// Rejection leaves the claim queued for the weekly additive backstop. Pure;
// never throws.
//   buildout.com/plugins/<key>/<host>/inventory/<slug>?pluginId=0&iframe=true&embedded=true
export function buildoutDetailIframeUrl(
  sourceKey: string,
  listingUrl: string | null,
  detailConfig?: BuildoutDetailConfig
): string | null {
  const cfg = detailConfig ?? BUILDOUT_ENRICH_CONFIG[sourceKey];
  if (!cfg) return null;
  const parsed = buildoutOwnedListingUrl(listingUrl, cfg.listingHosts,
    sourceKey === "leibsohn" && cfg.allowHttpListingInput === true);
  if (!parsed) return null;
  const propertyId = buildoutLiteralPropertyId(parsed, listingUrl!);
  if (!propertyId?.replace(/-(?:sale|lease)$/i, "")) return null;
  // Publisher api.js appends the selected propertyId to its detail route.
  // Canonical identity normalization is separate in buildoutSlugFromUrl.
  const slug = propertyId;
  return (
    `https://buildout.com/plugins/${cfg.pluginKey}/${cfg.host}/inventory/` +
    `${encodeURIComponent(slug)}?pluginId=0&iframe=true&embedded=true`
  );
}

// Buildout returns an HTTP-success shell when an inventory slug no longer has a
// detail page. Treat that as unavailable detail evidence, not as fresh Markdown:
// ingesting the shell would overwrite the last useful description and falsely
// complete the enrichment packet.
function buildoutDetailQualification(
  doc: { markdown?: string | null; rawHtml?: string | null } | null | undefined
): "usable_detail" | "rejected_missing_detail_shell" | "rejected_unqualified_detail" {
  if ((doc?.rawHtml != null && typeof doc.rawHtml !== "string") ||
      (doc?.markdown != null && typeof doc.markdown !== "string")) {
    return "rejected_unqualified_detail";
  }
  const body = `${doc?.markdown ?? ""}\n${doc?.rawHtml ?? ""}`.toLowerCase();
  if (
    body.includes("listing_not_found") ||
    body.includes("listing not found") ||
    body.includes("sorry, we can't find the listing") ||
    body.includes("sorry, we can&#39;t find the listing")
  ) return "rejected_missing_detail_shell";
  const $ = cheerio.load(doc?.rawHtml ?? "");
  $("head, script, style, template, noscript, svg, a").remove();
  const htmlText = $("body").text().replace(/\s+/g, " ").trim();
  let renderedMarkdown: string;
  try {
    renderedMarkdown = new Marked().parse(doc?.markdown ?? "", { async: false });
  } catch {
    return "rejected_unqualified_detail";
  }
  const markdownHtml = cheerio.load(renderedMarkdown);
  markdownHtml("head, script, style, template, noscript, svg, a").remove();
  const markdownText = markdownHtml("body").text().replace(/[#*_`~>\s-]+/g, " ").trim();
  const hasContent = (value: string) => /[\p{L}\p{N}]/u.test(value) &&
    !/^(?:loading|please wait|loading\.\.\.)[.!…\s]*$/i.test(value);
  return hasContent(htmlText) || hasContent(markdownText) ? "usable_detail" : "rejected_unqualified_detail";
}

export function buildoutDetailDocIsUsable(
  doc: { markdown?: string | null; rawHtml?: string | null } | null | undefined
): boolean {
  return buildoutDetailQualification(doc) === "usable_detail";
}

// Tier-B detail enricher for a single Buildout (svn / lee-associates) listing.
// Scrapes the detail iframe URL with the capture-everything format set, runs
// harvestDetail over the rendered doc, and returns an additive row that echoes
// the input url (URL-keyed completion) plus the harvested media/links/documents/
// images and full-page markdown. Returns null on a derivation or scrape failure
// so the worker leaves the claim queued. NOT used by the bulk collect path.
export async function enrichBuildoutDetailObserved(
  sourceKey: string,
  listingUrl: string,
  detailConfig?: BuildoutDetailConfig,
  onDocument?: (doc: Awaited<ReturnType<typeof scrapeDoc>>, pageUrl: string,
    qualification: "usable_detail" | "rejected_missing_detail_shell" | "rejected_unqualified_detail") => void
): Promise<any | null> {
  const iframeUrl = buildoutDetailIframeUrl(sourceKey, listingUrl, detailConfig);
  if (!iframeUrl) {
    console.error(`  enrich/buildout(${sourceKey}): no iframe url for ${listingUrl}`);
    return null;
  }
  let doc;
  try {
    doc = await scrapeDoc(iframeUrl, {
      waitFor: 1500,
      timeout: 60000,
      ...(requireFreshDetails() ? { maxAge: 0 } : {}),
    });
  } catch (err) {
    console.error(`  enrich/buildout(${sourceKey}): detail iframe scrape failed for ${listingUrl}: ${err}`);
    return null;
  }
  const qualification = buildoutDetailQualification(doc);
  // Retain the returned response separately from canonical qualification.
  if (onDocument) {
    try { onDocument(doc, iframeUrl, qualification); }
    catch { /* Canonical mapping remains independent. */ }
  }
  if (qualification !== "usable_detail") {
    console.error(
      `  enrich/buildout(${sourceKey}): ${qualification} for ${listingUrl}`
    );
    return null;
  }
  const harvested = harvestDetail(doc, { baseUrl: iframeUrl });
  const detailTables = captureDetailTables(doc.rawHtml || undefined, {
    sourceUrl: iframeUrl,
    observedAt: doc.detailObservation?.observedAt ?? observationNow(),
  });
  // An incomplete attempt remains useful evidence, but must not replace the
  // prior complete table snapshot during extra_facts' top-level JSON merge.
  const tableKey = detailTables.status === "observed" &&
    !detailTables.omissions.unknown &&
    Object.values(detailTables.omissions).every(value => value === 0 || value === false)
    ? "detail_tables" : "detail_tables_attempt";
  // Echo the ORIGINAL listing url (not the iframe url) so cre_ingest.to_row
  // recomputes the same Buildout external_id (?propertyId=...) and the worker
  // marks the claim done by url. The artifact is additive: only the harvested
  // child arrays + markdown are populated; price/status are left to the inventory
  // feed (the iframe has no authoritative status field worth flipping).
  const cfg = detailConfig ?? BUILDOUT_ENRICH_CONFIG[sourceKey];
  return {
    id: buildoutSlugFromUrl(listingUrl),
    url: listingUrl,
    sourceCompany: cfg?.company,
    documents: harvested.documents,
    media: harvested.media,
    links: harvested.links,
    photos: harvested.images,
    markdown: typeof doc.markdown === "string" && doc.markdown ? doc.markdown : undefined,
    buildoutDetailIframeUrl: iframeUrl,
    extraFacts: {
      [tableKey]: detailTables,
      [`${tableKey}_observation_origin`]: doc.detailObservation
        ? "recorded_detail_observation" : "collector_result_read_time",
    },
  };
}

export async function enrichBuildoutDetail(
  sourceKey: string,
  listingUrl: string,
  detailConfig?: BuildoutDetailConfig
): Promise<any | null> {
  return enrichBuildoutDetailObserved(sourceKey, listingUrl, detailConfig);
}

// --- Pure listing builder (exported for unit testing) ---
//
// Extracts the Phase-2 camelCase scalar fields from a raw Buildout inventory
// item (x) plus the transaction type. This is the pure, no-network transform
// that tests can call directly against fixture blobs. `srcBuildout` calls this
// internally via the inline expansion; the function below mirrors that logic
// exactly so the test can reach it without triggering network I/O.
//
// The raw_data blobs stored in the DB are already the transformed listing objects
// (after the adapter runs). For forward-path testing, we test the scalar parsers
// directly against stored raw_data fields (leaseRateText, sizeText, salePriceText,
// underContract, url) that the adapter would have consumed from the inventory item.
export function buildoutScalarFields(raw: {
  url?: string | null;
  leaseRateText?: string | null;
  sizeText?: string | null;
  salePriceText?: string | null;
  underContract?: boolean;
  transactionMode?: string;
}): {
  canonicalUrl: string | null;
  leaseRateMin: number | null;
  leaseRateMax: number | null;
  leaseRateType: string | null;
  lotSf: number | null;
  statusBadge: string | null;
  salePricePsfGuard: boolean;
} {
  const canonicalUrl = clean(raw.url) ?? null;

  const parsedRate = parseLeaseRate(raw.leaseRateText ?? null);
  const leaseRateMin = parsedRate.min ?? null;
  const leaseRateMax = parsedRate.max ?? null;
  const leaseRateType = parsedRate.type ?? null;

  const { lotSf } = parseSizeText(raw.sizeText ?? null);

  const statusBadge = raw.underContract === true ? "under_contract" : null;

  // DQ guard: is the salePriceText a per-SF value?
  const salePricePsfGuard = isPerSfText(raw.salePriceText ?? null);

  return {
    canonicalUrl,
    leaseRateMin,
    leaseRateMax,
    leaseRateType,
    lotSf: lotSf ?? null,
    statusBadge,
    salePricePsfGuard,
  };
}

// Availability-space text is a literal long-tail fact, not units or parking.
function buildoutSpaceFacts(attributes: unknown): Record<string, string> | undefined {
  if (!Array.isArray(attributes) || attributes.length > MAX_BUILDOUT_FIELD_ATTRIBUTES) return undefined;
  const values = new Set<string>();
  for (const pair of attributes) {
    if (!Array.isArray(pair) || pair[0] !== "# of Spaces") continue;
    if (pair.length !== 2 || !safeBuildoutSpaceLiteral(pair[1])) return undefined;
    const value = clean(pair[1]);
    if (!value) return undefined;
    values.add(value);
  }
  return values.size === 1 ? { number_of_spaces: [...values][0] } : undefined;
}

function buildoutContacts(contacts: unknown, company: string): {
  brokerIds: number[];
  contactMapping?: { invalidContainer?: true; invalidEntryCount?: number };
} {
  const invalidContainer = contacts != null && !Array.isArray(contacts);
  const contactRows: unknown[] = Array.isArray(contacts) ? contacts : [];
  let invalidEntryCount = 0;
  const brokerIds: number[] = [];
  for (const contact of contactRows) {
    if (!contact || typeof contact !== "object" || Array.isArray(contact)) {
      invalidEntryCount++;
      continue;
    }
    const b = contact as Record<string, unknown>;
    const fields = [b.name, b.email, b.phone, b.photo_url];
    const name = clean(b.name), email = clean(b.email);
    if (fields.some((value) => value != null && typeof value !== "string") || (!name && !email)) {
      invalidEntryCount++;
    }
    const id = brokerRef({ name, email, phone: clean(b.phone), avatarUrl: clean(b.photo_url), company });
    if (id !== null) brokerIds.push(id);
  }
  return { brokerIds, ...(invalidContainer || invalidEntryCount ? { contactMapping: {
    ...(invalidContainer ? { invalidContainer: true as const } : {}),
    ...(invalidEntryCount ? { invalidEntryCount } : {}),
  } } : {}) };
}

export async function srcBuildout(
  company: string,
  pluginKey: string,
  listingsPage: string,
  tx: Tx,
  max: number,
  _monitor: boolean,
  inventoryOpts: BuildoutInventoryOpts = {}
): Promise<SourceResult> {
  // Enumeration-only source: the Buildout inventory API has no per-listing detail
  // render, so monitor output == full output (status/price/id are all in-feed).
  const inventory = await buildoutInventory(company, pluginKey, inventoryOpts);
  return mapBuildoutInventory(company, pluginKey, listingsPage, tx, max, inventoryOpts, inventory);
}

/** One direct public page for a bounded diagnostic, returned in sale then lease order. */
export async function sampleBuildout(key: string, max: number): Promise<Array<SourceResult & {
  transaction: Tx;
  pageRowCount: number;
}>> {
  const feed = buildoutFeedFor(key);
  if (!feed || key === "berger-commercial") throw new Error(`no default Buildout sample feed for ${key}`);
  if (!Number.isSafeInteger(max) || max < 1) throw new Error("Buildout sample requires a positive listing cap");

  const options = strictBuildoutInventoryOpts(feed);
  const endpoint = buildoutInventoryUrl(feed.pluginKey, 0, options.inventorySort);
  const data = await directBuildoutInventoryPage(endpoint, options.directReferer ?? feed.listingsPage, { notBefore: 0 });
  if (buildoutPageObservation(data)?.endpoint !== endpoint) {
    throw new Error("Buildout diagnostic response did not match the requested feed endpoint");
  }
  const { total } = assertBuildoutInventoryPage(data, 0, null, true);
  const items = buildoutInventoryRows(data);
  assertBuildoutInventoryReconciled(items, items.length, true);
  const inventory = { items, total, incomplete: true };

  return (["sale", "lease"] as const).map(tx => ({
    ...mapBuildoutInventory(feed.company, feed.pluginKey, feed.listingsPage, tx, max, options, inventory),
    transaction: tx,
    pageRowCount: items.length,
    method: "Buildout first-page diagnostic (direct JSON)",
    note: "Provider total is advertised for the combined feed. The first page is a sample of each transaction.",
  }));
}

function mapBuildoutInventory(
  company: string,
  pluginKey: string,
  listingsPage: string,
  tx: Tx,
  max: number,
  inventoryOpts: BuildoutInventoryOpts,
  { items, total, proofPages, incomplete }: BuildoutInventoryResult
): SourceResult {
  const eligibleItems = items.filter((x) => {
    if (x.closed === true) return false;
    const isSale = x.sale === true;
    return tx === "sale" ? isSale : !isSale;
  });
  const listings: any[] = [];
  const sourceScope = buildoutRawScope(company, pluginKey, listingsPage, inventoryOpts.cacheSlug);
  for (const x of eligibleItems) {
    if (listings.length >= max) break;
    const isSale = x.sale === true;
    const isLease = x.sale !== true; // inventory rows are active availabilities: not-for-sale = for-lease
    {
      const id = x.id != null ? String(x.id) : null;
      const observedAt = buildoutPageObservation(x)?.observedAt ?? null;
      const { raw, marker } = captureBuildoutRaw(x, id, clean(x.show_link), observedAt, sourceScope);
      const mappedAttributes = buildoutCanonicalAttributeMap(x.index_attributes);
      const attrs = mappedAttributes.values;
      const priceText = attrs.get("Price") ?? null;
      const leaseRateText = mappedAttributes.omittedAttributeCount || mappedAttributes.blockedLabels.has("Lease Rate") ||
        mappedAttributes.blockedLabels.has("Rate") ? null : attrs.get("Lease Rate") ?? attrs.get("Rate") ?? null;
      const sizeText = mappedAttributes.omittedAttributeCount || mappedAttributes.blockedLabels.has("Building Size") ||
        mappedAttributes.blockedLabels.has("Lot Size") ? null :
        attrs.get("Building Size") ?? attrs.get("Lot Size") ?? clean(x.size_summary);
      // Stranded structured-field lift: the inventory "Available" attribute is a
      // dropped available / divisible square-foot signal. Only non-null parsed
      // values are spread in, so a row without an Available attr is unchanged.
      const availSf = buildoutAvailableSf(attrs.get("Available"));
      const spaceFacts = buildoutSpaceFacts(x.index_attributes);
      // Contact metadata is optional and is independent of inventory identity.
      // Keep usable contacts and the listing if the provider returns malformed
      // contact data; preserveChildCollections below retains earlier contacts.
      const { brokerIds, contactMapping } = buildoutContacts(x.broker_contacts, company);

      // --- Phase-2 scalar lift (additive; emits nullable camelCase fields) ---

      // canonicalUrl: the listing URL is the canonical identifier for Buildout rows.
      // COALESCE at backfill time (primary -> secondary_pass -> top-level url).
      const canonicalUrl = clean(x.show_link) ?? null;

      // Lease rate: parse the dense Buildout string ('$35 SF/yr (NNN)',
      // '$1.59 - 1.70 SF/month', '$2.50 - 250 SF/month' suite-size mis-range).
      // parseLeaseRate handles annualization, range rejection, and type extraction.
      const parsedRate = parseLeaseRate(leaseRateText);
      const leaseRateMin = parsedRate.min ?? null;
      const leaseRateMax = parsedRate.max ?? null;
      const leaseRateType = parsedRate.type ?? null;

      // lotSf: route acreage sizeText to lot (not building) SF.
      // parseSizeText returns { sizeSf, lotSf }; an "Acres" token fills lotSf.
      const { lotSf } = parseSizeText(sizeText);

      // statusBadge: underContract flag -> feeds the existing OPT-IN activation gate.
      // Never written directly to status; cre_ingest STATUS_SOURCE_PATHS routes it.
      const statusBadge = x.under_contract === true ? "under_contract" : null;

      // DQ guard (Lee & Associates): salePriceUsd in the Buildout feed conflates
      // an absolute price and a per-SF rate ('$6.00/SF' stored as salePriceUsd:6).
      // Use isPerSfText on salePriceText to detect this and suppress the bad absolute
      // while routing the per-SF value to salePricePerSf instead.
      // Note: the adapter already applies isPerSfPriceText (from lib/util.ts) on
      // priceText from the attrs map; this guard applies isPerSfText (from lib/parse.ts,
      // the contract-specified helper) on the top-level salePriceText field.
      const rawSalePriceText = tx === "sale" ? priceText : null;
      const isSalePsf = isPerSfText(rawSalePriceText);
      const fieldObservations = buildoutFieldObservations(x.index_attributes);

      const listing = {
        id,
        name: clean(x.display_name) ?? clean(x.name),
        transactionType: x.also_for_sale_or_lease ? "Sale/Lease" : isLease ? "Lease" : "Sale",
        assetType: clean(x.property_sub_type_name) ?? attrs.get("Property Type") ?? null,
        street: clean(x.address),
        city: clean(x.city),
        state: clean(x.state),
        postalCode: clean(x.zip),
        country: "US",
        latitude: num(x.latitude),
        longitude: num(x.longitude),
        // Apply the isPerSfText DQ guard: if salePriceText is a per-SF value,
        // suppress salePriceUsd (do not emit a false absolute price) and place
        // the value in salePricePerSf instead.
        salePriceUsd: tx === "sale" && !isSalePsf && !isPerSfPriceText(priceText) ? parseMoney(priceText) : null,
        salePricePerSf: tx === "sale" && (isSalePsf || isPerSfPriceText(priceText)) ? parseMoney(priceText) : null,
        salePriceText: rawSalePriceText,
        leaseRateText,
        leaseRateMin: leaseRateMin,
        leaseRateMax: leaseRateMax,
        leaseRateType: leaseRateType,
        sizeText,
        lotSf: lotSf ?? null,
        canonicalUrl,
        statusBadge,
        ...availSf,
        ...(fieldObservations ? { buildoutFieldObservations: fieldObservations } : {}),
        ...(mappedAttributes.duplicateAttributeCount || mappedAttributes.malformedAttributeCount || mappedAttributes.omittedAttributeCount
          ? { buildoutAttributeMapping: { duplicateAttributeCount: mappedAttributes.duplicateAttributeCount,
              malformedAttributeCount: mappedAttributes.malformedAttributeCount,
              omittedAttributeCount: mappedAttributes.omittedAttributeCount } } : {}),
        ...(spaceFacts ? { extraFacts: spaceFacts } : {}),
        ...(contactMapping ? { buildoutContactMapping: contactMapping } : {}),
        brokerIds,
        brochures: x.pdf_url ? [{ name: "Listing brochure (PDF)", url: x.pdf_url }] : [],
        photos: [x.photo_url, x.large_thumbnail_url].filter(Boolean).slice(0, 1),
        url: clean(x.show_link),
        underContract: x.under_contract === true,
        inventoryObservedAt: observedAt ?? undefined,
        // The bulk Buildout endpoint is an authoritative inventory feed, not a
        // rendered property-detail page. Keep the last-good detail children
        // (contacts, documents, images, media, and links) and add the current
        // card children idempotently during ingest.
        preserveChildCollections: true,
        freshnessProvenance: {
          detailScope: "authoritative_inventory_feed",
          generationId: buildoutPageObservation(x)?.generationId ?? refreshGenerationId(),
          method: "buildout_inventory_feed",
          cacheDisposition: buildoutPageObservation(x)?.cacheDisposition ?? "live",
        },
      };
      listings.push(preserveBuildoutRaw(listing, raw, marker));
    }
  }
  const generationId = refreshGenerationId();
  const currentInventoryProof: BuildoutCurrentInventoryProof | undefined =
    requireFreshDetails() && proofPages && generationId && inventoryOpts.cacheSlug &&
    inventoryOpts.inventorySort === BUILDOUT_STABLE_INVENTORY_SORT &&
    !buildoutCapTruncated(max, listings.length, eligibleItems.length) &&
    proofPages.every((page) => page.rows.every((row) => {
      try {
        return buildoutInventoryListingUrl(row.showLink, new URL(listingsPage).hostname) !== null;
      } catch { return false; }
    }))
      ? {
          schema: "buildout-current-inventory-v1", kind: "complete_paginated_feed",
          sourceKey: inventoryOpts.cacheSlug, transaction: tx, generationId,
          pluginKey, listingsPage, sort: inventoryOpts.inventorySort,
          total: total as number, limit: proofPages[0].limit, pages: proofPages,
        } : undefined;
  return {
    ...(currentInventoryProof ? { currentInventoryProof } : {}),
    company,
    sourceUrl: listingsPage,
    method: "Buildout plugin inventory API (JSON, paginated)",
    totalAvailable: total,
    listings,
    truncated: incomplete === true || buildoutCapTruncated(max, listings.length, eligibleItems.length),
  };
}

export function buildoutCapTruncated(
  max: number,
  emitted: number,
  knownEligible: number
): boolean {
  return Number.isFinite(max) && emitted < knownEligible;
}
