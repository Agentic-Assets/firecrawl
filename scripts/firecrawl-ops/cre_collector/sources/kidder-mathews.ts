import { captureKidderRaw, preserveKidderRaw } from "./pure/kidder-raw-retention.js";
import { publishNativeJsonFeed, NativeJsonFeedCaptureError, nativeJsonFeedCaptureEnabled } from "../lib/source-evidence/native-json-feed.js";
import { observationNow } from "../lib/observation-clock.js";
import { cancelResponseBody } from "../lib/response-body.js";
import { brokerRef } from "../lib/broker.js";
import { CONCURRENCY } from "../lib/config.js";
import {
  generationMatches,
  refreshGenerationId,
  requireFreshDetails,
} from "../lib/freshness.js";
import { clean, pmap, prune } from "../lib/util.js";
import { CacheDisposition, SourceResult, Tx } from "../types.js";

const KIDDER_API = "https://services.kidder.com/search/public/listing";
const KIDDER_PAGE_SIZE = 50;
// The official property-search frontend requests 8000 rows from offset zero
// and sorts them locally. Strict runs use that complete response, avoiding
// unstable boundaries between unsorted 50-row pages. Never deduplicate a feed
// or accept a provider total beyond this bound as complete.
export const KIDDER_STRICT_MAX_RESULTS = 8000;
const KIDDER_COMPLETE_BODY = JSON.stringify({ startIndex: 0, numResults: KIDDER_STRICT_MAX_RESULTS, includeAggregations: false });
export const KIDDER_MAX_RESPONSE_BYTES = 32 * 1024 * 1024;
export const KIDDER_INVENTORY_TIMEOUT_MS = 30_000;

export type KidderInventoryResult = {
  items: any[];
  total: number;
  truncated: boolean;
  inventoryObservedAt: string;
  generationId: string | null;
  strictValidated: boolean;
};

export type KidderInventoryPageEvidence = {
  total: number;
  pageSize: number;
};

export type KidderMappingContext = {
  inventoryObservedAt?: string;
  generationId?: string | null;
  cacheDisposition?: CacheDisposition;
  strict?: boolean;
};

let kidderCache: KidderInventoryResult | null = null;
let strictInventoryRequest: { key: string; promise: Promise<KidderInventoryResult> } | null = null;
export const KIDDER_INVENTORY_TERMINAL_EXIT = { 401: 92, 403: 93, 429: 94 } as const;
export const KIDDER_CLEANUP_UNKNOWN_EXIT = 95;
class KidderInventoryStop extends Error {
  retainedObservations?: unknown[];
  nativeCaptureFailed = false;
}
export class KidderSettledInventoryDenial extends KidderInventoryStop {
  constructor(message: string, readonly status: keyof typeof KIDDER_INVENTORY_TERMINAL_EXIT) {
    super(message);
  }
}
export class KidderInventoryCleanupUnknown extends KidderInventoryStop {}
type KidderDeniedStatus = keyof typeof KIDDER_INVENTORY_TERMINAL_EXIT;
type KidderDenial = KidderSettledInventoryDenial | KidderInventoryCleanupUnknown;

function kidderDeniedStatus(status: number): status is KidderDeniedStatus {
  return status === 401 || status === 403 || status === 429;
}

async function settleKidderDenial(response: Response, status: KidderDeniedStatus, message: string): Promise<KidderDenial> {
  return await cancelResponseBody(response.body, 1000)
    ? new KidderSettledInventoryDenial(message, status)
    : new KidderInventoryCleanupUnknown(message + "; response cleanup was not confirmed");
}

const kidderCacheDisposition = new WeakMap<object, CacheDisposition>();
function kidderDisposition(row: any): CacheDisposition {
  return kidderCacheDisposition.get(row) ?? "live";
}

function numeric(value: any): number | null {
  return value != null && value !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
}

function kidderProviderIdentity(row: any): string | null {
  const value = row?.listing_key;
  if (typeof value === "string") return clean(value);
  return typeof value === "number" && Number.isFinite(value) ? String(value) : null;
}

export function assertKidderInventoryPage(
  data: any,
  page: number,
  expected: KidderInventoryPageEvidence | null = null,
  strict = requireFreshDetails()
): KidderInventoryPageEvidence {
  if (!strict) {
    return {
      total: Number.isFinite(Number(data?.totalResultCount))
        ? Number(data.totalResultCount)
        : 0,
      pageSize: KIDDER_PAGE_SIZE,
    };
  }
  if (!data || typeof data !== "object" || !Array.isArray(data.results)) {
    throw new Error(`Kidder strict inventory page ${page} requires a results array`);
  }
  const total = Number(data.totalResultCount);
  if (!Number.isFinite(total) || !Number.isInteger(total) || total < 0) {
    throw new Error(
      `Kidder strict inventory page ${page} requires a valid integer totalResultCount`
    );
  }
  if (expected && total !== expected.total) {
    throw new Error(
      `Kidder strict inventory total changed from ${expected.total} to ${total} on page ${page}`
    );
  }
  const allPages = Math.max(1, Math.ceil(total / KIDDER_PAGE_SIZE));
  if (!Number.isInteger(page) || page < 0 || page >= allPages) {
    throw new Error(`Kidder strict inventory requested invalid page ${page} for total ${total}`);
  }
  const expectedRows = Math.max(
    0,
    Math.min(KIDDER_PAGE_SIZE, total - page * KIDDER_PAGE_SIZE)
  );
  if (data.results.length !== expectedRows) {
    throw new Error(
      `Kidder strict inventory page ${page} expected ${expectedRows} rows, received ${data.results.length}`
    );
  }
  return { total, pageSize: KIDDER_PAGE_SIZE };
}

export function assertKidderInventoryReconciled(
  items: any[],
  total: number,
  strict = requireFreshDetails()
): void {
  if (!strict) return;
  const identities = new Set<string>();
  for (const [index, row] of items.entries()) {
    const identity = kidderProviderIdentity(row);
    if (!identity) {
      throw new Error(`Kidder strict inventory row ${index} requires nonempty listing_key`);
    }
    if (identities.has(identity)) {
      throw new Error(`Kidder strict inventory duplicate provider identity ${identity}`);
    }
    identities.add(identity);
  }
  if (identities.size !== total) {
    throw new Error(
      `Kidder strict inventory expected ${total} unique rows, reconciled ${identities.size}`
    );
  }
}

export function assertKidderCompleteInventory(data: any): void {
  if (!data || typeof data !== "object" || Array.isArray(data) || !Array.isArray(data.results)) {
    throw new Error("Kidder complete inventory requires an object with a results array");
  }
  const total = data.totalResultCount;
  if (
    typeof total !== "number" || !Number.isSafeInteger(total) || total < 0
    || total > KIDDER_STRICT_MAX_RESULTS
  ) {
    throw new Error("Kidder complete inventory requires an integer total within the 8000-row ceiling");
  }
  if (data.startIndex !== 0 || data.currentResultCount !== total || data.results.length !== total) {
    throw new Error("Kidder complete inventory must cover the independent provider total in one response");
  }
  assertKidderInventoryReconciled(data.results, total, true);
}

export async function kidderFetchCompleteInventory(
  fetchImpl: typeof fetch = fetch,
  timeoutMs = KIDDER_INVENTORY_TIMEOUT_MS,
  maxBytes = KIDDER_MAX_RESPONSE_BYTES
): Promise<any> {
  if (
    !Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > KIDDER_INVENTORY_TIMEOUT_MS
    || !Number.isSafeInteger(maxBytes) || maxBytes <= 0 || maxBytes > KIDDER_MAX_RESPONSE_BYTES
  ) {
    throw new Error("Kidder complete inventory transport bounds are invalid");
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
  try {
    const requestBody = KIDDER_COMPLETE_BODY;
    const response = await fetchImpl(KIDDER_API, {
      method: "POST",
      headers: {
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": "Mozilla/5.0",
        Origin: "https://www.kidder.com",
        "Cache-Control": "no-cache",
      },
      body: requestBody,
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (!response.ok) {
      const { status } = response;
      const message = "Kidder complete inventory HTTP " + status;
      if (kidderDeniedStatus(status)) throw await settleKidderDenial(response, status, message);
      throw new Error(message);
    }
    if (Number(response.headers.get("content-length")) > maxBytes) {
      throw new Error("Kidder complete inventory exceeds " + maxBytes + " bytes");
    }
    if (!response.body) throw new Error("Kidder complete inventory response body is missing");
    reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8", { fatal: true });
    let bytes = 0;
    let text = "";
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      bytes += chunk.value.byteLength;
      if (bytes > maxBytes) throw new Error("Kidder complete inventory exceeds " + maxBytes + " bytes");
      text += decoder.decode(chunk.value, { stream: true });
    }
    text += decoder.decode();
    publishNativeJsonFeed({ profile: "kidder_bulk_post_v1", sourceKey: "kidder-mathews", requestVariant: "strict",
      requestBody, page: 0, offset: 0, status: response.status, body: text });
    const data = JSON.parse(text);
    assertKidderCompleteInventory(data);
    return data;
  } finally {
    clearTimeout(timer);
    controller.abort();
    if (reader) {
      // Do not let a stalled cancellation extend the request's work budget.
      void reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }
}

function strictGeneration(strict: boolean): string | null {
  const generationId = refreshGenerationId();
  if (strict && !generationId) {
    throw new Error("Kidder strict inventory requires CRE_REFRESH_GENERATION");
  }
  return generationId;
}

async function kidderPost(startIndex: number, denials: Promise<KidderDenial>[]): Promise<any> {
  const body = JSON.stringify({ startIndex, numResults: KIDDER_PAGE_SIZE, includeAggregations: false });
  for (let attempt = 1; attempt <= 3; attempt++) {
    if (denials.length) throw await denials[0];
    try {
      const res = await fetch(KIDDER_API, {
        method: "POST",
        redirect: "error",
        signal: AbortSignal.timeout(KIDDER_INVENTORY_TIMEOUT_MS),
        headers: {
          "Content-Type": "application/json;charset=UTF-8",
          "User-Agent": "Mozilla/5.0",
          Origin: "https://www.kidder.com",
        },
        body,
      });
      if (!res.ok) {
        const message = `Kidder API HTTP ${res.status}`;
        if (kidderDeniedStatus(res.status)) {
          const outcome = settleKidderDenial(res, res.status, message);
          denials.push(outcome);
          throw await outcome;
        }
        throw new Error(message);
      }
      let data: any;
      if (nativeJsonFeedCaptureEnabled()) {
        const text = await res.text();
        publishNativeJsonFeed({ profile: "kidder_paged_post_v1", sourceKey: "kidder-mathews", requestVariant: "standard",
          requestBody: body, page: startIndex / KIDDER_PAGE_SIZE, offset: startIndex, status: res.status, body: text });
        data = JSON.parse(text);
      } else data = await res.json();
      if (data && Array.isArray(data.results)) return data;
      throw new Error("Kidder API response missing results[]");
    } catch (err) {
      if (err instanceof NativeJsonFeedCaptureError || err instanceof KidderSettledInventoryDenial
          || err instanceof KidderInventoryCleanupUnknown) throw err;
      if (denials.length) throw await denials[0];
      if (attempt === 3) throw err;
      await new Promise((resolve) => setTimeout(resolve, 2000 * attempt));
    }
  }
}

export async function kidderFetchAll(max: number): Promise<KidderInventoryResult> {
  const strict = requireFreshDetails();
  const generationId = strictGeneration(strict);
  if (
    kidderCache &&
    (!strict || (kidderCache.strictValidated && generationMatches(kidderCache.generationId)))
  ) {
    return {
      ...kidderCache,
      items: kidderCache.items.map((row) => {
        const copy = { ...row };
        kidderCacheDisposition.set(copy, "generation_cache");
        return copy;
      }),
    };
  }
  if (kidderCache) kidderCache = null;
  if (strict) {
    // Both transaction passes use the same fixed URL and complete-inventory
    // request body. Share in-flight work and retain a settled denial or an
    // unknown cleanup for this generation; other failures remain retryable.
    const key = JSON.stringify([generationId, KIDDER_API, KIDDER_COMPLETE_BODY]);
    if (strictInventoryRequest?.key === key) {
      const shared = await strictInventoryRequest.promise;
      return { ...shared, items: shared.items.map((row) => {
        const copy = { ...row };
        kidderCacheDisposition.set(copy, "generation_cache");
        return copy;
      }) };
    }
    const promise = kidderFetchCompleteInventory().then((data): KidderInventoryResult => ({
      items: data.results, total: data.totalResultCount, truncated: false,
      inventoryObservedAt: observationNow(), generationId, strictValidated: true,
    }));
    const request = { key, promise };
    strictInventoryRequest = request;
    try {
      const result = await promise;
      if (strictInventoryRequest === request) {
        kidderCache = result;
        strictInventoryRequest = null;
      }
      return result;
    } catch (error) {
      if (strictInventoryRequest === request && !(error instanceof KidderSettledInventoryDenial)
          && !(error instanceof KidderInventoryCleanupUnknown)) {
        strictInventoryRequest = null;
      }
      throw error;
    }
  }
  const denials: Promise<KidderDenial>[] = [];
  const first = await kidderPost(0, denials);
  const firstPage = assertKidderInventoryPage(first, 0, null, strict);
  const total = firstPage.total;
  let captureFailed = false;
  const observed = new Map([[0, { at: observationNow(), rows: first.results as unknown[] }]]);
  const items: any[] = [...(first.results ?? [])];
  const allPages = Math.ceil(total / KIDDER_PAGE_SIZE);
  const wantPages = Number.isFinite(max)
    ? Math.min(allPages, Math.ceil((max * 4) / KIDDER_PAGE_SIZE) + 1)
    : allPages;
  let failed = 0;
  const pageNums = Array.from({ length: Math.max(0, wantPages - 1) }, (_, index) => index + 1);
  const chunks = await pmap(pageNums, CONCURRENCY, async (page) => {
    try {
      const data = await kidderPost(page * KIDDER_PAGE_SIZE, denials);
      assertKidderInventoryPage(data, page, firstPage, strict);
      observed.set(page, { at: observationNow(), rows: data.results });
      return data.results;
    } catch (err) {
      if (err instanceof NativeJsonFeedCaptureError) captureFailed = true;
      if (err instanceof NativeJsonFeedCaptureError || err instanceof KidderInventoryStop) throw err;
      failed++;
      console.error(`  kidder: page ${page} failed: ${err}`);
      return [];
    }
  }).catch(async (error: unknown) => {
    // pmap drains started workers. An unsettled body from any of them must
    // retain the global fence, even when another worker settled its denial first.
    const outcomes = await Promise.all(denials);
    const stop = outcomes.find(outcome => outcome instanceof KidderInventoryCleanupUnknown) ?? outcomes[0] ?? error;
    if (stop instanceof KidderInventoryStop) {
      stop.nativeCaptureFailed = captureFailed;
      // Keep completed pages in offset order, including peers that finished while draining.
      let remaining = KIDDER_MAX_RESPONSE_BYTES;
      stop.retainedObservations = [...observed].sort(([a], [b]) => a - b).map(([page, { at, rows }]) => {
        let omitted = 0;
        const heldOccurrences = rows.flatMap((row, position) => {
          const { raw, marker } = captureKidderRaw(row, null, null, at, "live");
          const size = marker.status === "complete" ? Buffer.byteLength(JSON.stringify(raw)) : Infinity;
          if (size > remaining) { omitted++; return []; }
          remaining -= size;
          return [{ position, raw }];
        });
        return { schema: "kidder-interrupted-page-v1", coverage: "partial_unknown", observedAt: at,
          startIndex: page * KIDDER_PAGE_SIZE, reportedTotal: total, heldOccurrences, omitted };
      });
    }
    throw stop;
  });
  for (const chunk of chunks) items.push(...chunk);
  assertKidderInventoryReconciled(items, total, strict);
  const result: KidderInventoryResult = {
    items,
    total,
    truncated: failed > 0 || wantPages < allPages,
    inventoryObservedAt: observationNow(),
    generationId,
    strictValidated: strict,
  };
  if (wantPages >= allPages && failed === 0) kidderCache = result;
  return result;
}

export function kidderTenure(row: any): { isSale: boolean; isLease: boolean } {
  const isLease = row.asking_rent_max != null || row.sublease_flg === true;
  const isSale = row.list_price != null || row.retail_investment_nnn_flg === true || !isLease;
  return { isSale, isLease };
}

function collectKidderPhotoUrls(value: unknown, urls: string[]): void {
  if (typeof value === "string") {
    if (/^https?:\/\//i.test(value) && !urls.includes(value)) urls.push(value);
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectKidderPhotoUrls(item, urls);
    return;
  }
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    for (const key of ["url", "src", "photo_url", "image_url"]) {
      collectKidderPhotoUrls(record[key], urls);
    }
  }
}

export function mapKidderListing(
  row: any,
  tx: Tx,
  context: KidderMappingContext = {}
): any {
  const strict = context.strict ?? requireFreshDetails();
  const providerIdentity = kidderProviderIdentity(row);
  if (strict && !providerIdentity) {
    throw new Error("Kidder strict listing requires nonempty listing_key");
  }
  const { isSale } = kidderTenure(row);
  const sale = isSale ? numeric(row.list_price) : null;
  const rent = numeric(row.asking_rent_max);
  const brokerIds = (Array.isArray(row.brokers) ? row.brokers : [])
    .map((broker: any) =>
      brokerRef({
        name: clean(typeof broker === "string" ? broker : broker?.name),
        company: "Kidder Mathews",
      })
    )
    .filter((id: number | null): id is number => id !== null);
  const photos: string[] = [];
  for (const value of [
    row.listing_photo,
    row.property_photo,
    row.photos,
    row.listing_photos,
    row.property_photos,
    row.images,
  ]) {
    collectKidderPhotoUrls(value, photos);
  }
  const fallbackKey =
    typeof row.property_key === "string"
      ? clean(row.property_key)
      : typeof row.property_key === "number" && Number.isFinite(row.property_key)
        ? String(row.property_key)
        : null;
  const key = providerIdentity ?? fallbackKey;
  const url = key != null ? `https://www.kidder.com/listings/${key}` : "https://www.kidder.com/properties/";
  const size = numeric(row.sf_avail);

  const id = key != null ? String(key) : null;
  const cacheDisposition = context.cacheDisposition ?? kidderDisposition(row);
  const { raw, marker } = captureKidderRaw(row, id, url, context.inventoryObservedAt ?? null, context.inventoryObservedAt ? cacheDisposition : null);
  const listing = prune({
    id,
    inventoryObservedAt: context.inventoryObservedAt,
    freshnessProvenance: context.inventoryObservedAt
      ? {
          detailScope: "authoritative_inventory_feed",
          generationId: context.generationId ?? refreshGenerationId(),
          method: "kidder_public_inventory_feed",
          cacheDisposition,
        }
      : undefined,
    preserveChildCollections: true,
    name: clean(row.property_name) || clean(row.building_name) || clean(row.property_address),
    transactionType: tx === "sale" ? "Sale" : "Lease",
    assetType: clean(row.use_type),
    street: clean(row.property_address),
    city: clean(row.city),
    state: clean(row.state_code),
    postalCode: row.zip_postal_code ? String(row.zip_postal_code).slice(0, 12) : null,
    country: "US",
    latitude: numeric(row.latitude),
    longitude: numeric(row.longitude),
    salePriceUsd: sale,
    salePriceText: sale ? `$${sale.toLocaleString("en-US")}` : null,
    leaseRateText: !isSale && rent != null ? `$${rent}/SF` : null,
    buildingSizeSqft: size,
    sizeText: size ? `${size.toLocaleString("en-US")} SF` : null,
    brokerIds,
    photos,
    url,
    canonicalUrl: url,
  });
  return preserveKidderRaw(listing, raw, marker);
}

export async function srcKidderMathews(tx: Tx, max: number, _monitor: boolean): Promise<SourceResult> {
  const result = await kidderFetchAll(max);
  const { items, total, inventoryObservedAt, generationId } = result;
  const listings: any[] = [];
  let eligible = 0;
  for (const row of items) {
    const { isSale, isLease } = kidderTenure(row);
    if (tx === "sale" && !isSale) continue;
    if (tx === "lease" && !isLease) continue;
    eligible++;
    if (listings.length >= max) continue;
    listings.push(
      mapKidderListing(row, tx, {
        strict: requireFreshDetails(),
        inventoryObservedAt,
        generationId,
        cacheDisposition: kidderDisposition(row),
      })
    );
  }
  return {
    company: "Kidder Mathews",
    sourceUrl: "https://www.kidder.com/properties/",
    method: "Open Kidder backend search API, paginated direct POST",
    totalAvailable: total,
    listings,
    truncated: result.truncated || listings.length < eligible,
  };
}
