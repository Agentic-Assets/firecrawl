import { createHash } from "node:crypto";
import * as cheerio from "cheerio";
import { cancelResponseBody, readBoundedUtf8, settleResponseBodyRead } from "../lib/response-body.js";
import type { ScrapedDoc } from "../types.js";

const ORIGIN = "https://bergercommercial.com";
const INDEX_PATH = "/property-search";
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const MAX_BODY_BYTES = 2_000_000;
const REQUEST_TIMEOUT_MS = 15_000;
const BODY_CLEANUP_TIMEOUT_MS = 1_000;

function propertyPath(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const path = value.startsWith(ORIGIN + "/") ? value.slice(ORIGIN.length) : value;
  if (!/^\/property-search(?:\/[a-z0-9-]+)?\/?$/.test(path)) return null;
  return path.replace(/\/$/, "");
}

function requestedPropertyPage(value: unknown): { path: string; indexPage: number | null } | null {
  if (typeof value !== "string" || !value.startsWith(ORIGIN + "/")) return null;
  const match = /^(.*)\?pg=([1-9]\d{0,3})$/.exec(value);
  const path = propertyPath(match ? match[1] : value);
  if (!path || (match && path !== INDEX_PATH)) return null;
  return { path, indexPage: path === INDEX_PATH ? Number(match?.[2] ?? 1) : null };
}

/** Read the owned native renderer in memory without sending its bootstrap to the scraper. */
export async function fetchBergerObservationDoc(url: string, fetchImpl: typeof fetch = fetch): Promise<ScrapedDoc> {
  if (!requestedPropertyPage(url)) throw new Error("Berger observation URL is outside the owned renderer");
  const deadlineAt = performance.now() + REQUEST_TIMEOUT_MS;
  const signal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  const response = await fetchImpl(url, {
    redirect: "manual", cache: "no-store", signal, headers: { Accept: "text/html" },
  });
  const doc = { rawHtml: "", markdown: "", links: [], metadata: { url: response.url, statusCode: response.status } };
  const pause = response.headers.has("retry-after") || response.headers.get("cf-mitigated") === "challenge";
  if (pause ||
      response.status !== 200 || !response.body || !/^text\/html(?:;|$)/i.test(response.headers.get("content-type") ?? "")) {
    if (!await cancelResponseBody(response.body, BODY_CLEANUP_TIMEOUT_MS)) {
      throw new Error("Berger observation response cleanup could not be confirmed");
    }
    if (pause) throw new Error("Berger requested a pause");
    return doc;
  }
  const reader = response.body.getReader();
  try {
    doc.rawHtml = await readBoundedUtf8(reader, { maxBytes: MAX_BODY_BYTES, signal, deadlineAt });
  } catch (error) {
    if (!await settleResponseBodyRead(reader, error, BODY_CLEANUP_TIMEOUT_MS)) {
      throw new Error("Berger observation response cleanup could not be confirmed");
    }
    throw new Error("Berger observation body could not be read within bounds");
  }
  return doc;
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function sourceLabel(value: unknown): string | null {
  return typeof value === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(value) ? value : null;
}

// Retain public location facts only. The hydration object also contains
// bootstrap credentials and must never be copied into the artifact.
function publicLocation(row: Record<string, unknown> | undefined) {
  const { address, lat, lng } = row ?? {};
  return {
    ...(typeof address === "string" && /^[\p{L}\p{N} .,'’#&()/-]{1,256}$/u.test(address) && address.trim()
      ? { address } : {}),
    ...(typeof lat === "number" && Math.abs(lat) <= 90 && typeof lng === "number" && Math.abs(lng) <= 180
      ? { latitude: lat, longitude: lng } : {}),
  };
}

/** Project the public renderer's identity and status labels for private inspection. */
export function captureBergerObservationForCaller(sourceKey: string, url: string, doc: ScrapedDoc) {
  if (sourceKey !== "berger-commercial") return undefined;
  const requested = requestedPropertyPage(url);
  if (!requested) return undefined;
  const { path } = requested;
  const meta = doc.metadata;
  const finalUrl = meta?.url ?? meta?.sourceURL ?? meta?.sourceUrl;
  if (meta?.statusCode !== undefined && meta.statusCode !== 200) return undefined;
  if (finalUrl !== undefined) {
    const finalPage = requestedPropertyPage(finalUrl);
    if (finalPage?.path !== path || finalPage.indexPage !== requested.indexPage) return undefined;
  }
  if (Buffer.byteLength(doc.rawHtml, "utf8") > MAX_BODY_BYTES) throw new Error("Berger public page exceeds observation bound");

  const $ = cheerio.load(doc.rawHtml);
  const canonical = $('link[rel="canonical"]');
  const hydration = $('script[type="application/json"][data-intellcre-hydration="true"]');
  if (canonical.length !== 1 || propertyPath(canonical.attr("href")) !== path || hydration.length !== 1) {
    throw new Error("Berger public page identity is ambiguous");
  }
  const payload = record(JSON.parse(hydration.text()));
  const view = record(payload?.pageView);
  if (!payload || payload.basePath !== INDEX_PATH || view?.organizationSlug !== "berger-commercial-realty" ||
      !Array.isArray(payload.listings) || payload.listings.length > 1000) {
    throw new Error("Berger public renderer envelope is invalid");
  }
  const isIndex = path === INDEX_PATH;
  const indexPage = record(payload.indexPage);
  const ids: unknown = indexPage?.ids;
  const indexIds = new Set<string>();
  let pageSize: number | null = null;
  let pageIds: string[] | null = null;
  if (isIndex) {
    if (view.listingSlug !== undefined || indexPage?.page !== requested.indexPage ||
        !Array.isArray(ids) || ids.length > 2000) {
      throw new Error("Berger public index page is invalid");
    }
    for (const id of ids) {
      if (typeof id !== "string" || !UUID.test(id) || indexIds.has(id.toLowerCase())) {
        throw new Error("Berger public index has an invalid or repeated identity");
      }
      indexIds.add(id.toLowerCase());
    }
    const viewports = $("[data-listings-page-size]");
    const size = viewports.attr("data-listings-page-size");
    if (viewports.length === 1 && size && /^[1-9]\d{0,2}$/.test(size)) {
      pageSize = Number(size);
      const from = (Number(indexPage.page) - 1) * pageSize;
      if (from > 0 && from >= indexIds.size) throw new Error("Berger public page is outside the index");
      pageIds = [...indexIds].slice(from, from + pageSize);
    } else if (requested.indexPage !== 1) {
      throw new Error("Berger public page size is unverified");
    }
  } else if (path !== `${INDEX_PATH}/${view.listingSlug}` || payload.listings.length !== 1) {
    throw new Error("Berger public detail does not identify one listing");
  }
  const links = new Set($("a[data-listing-card-media-link]").toArray()
    .map(node => propertyPath($(node).attr("href"))).filter(Boolean));
  const applicableIds = pageIds === null ? indexIds : new Set(pageIds);
  const held: number[] = [];
  const observed = payload.listings.flatMap((value, occurrence) => {
    const row = record(value);
    const id = row?.listingId;
    const listingPath = propertyPath(row?.url);
    if (typeof id !== "string" || !UUID.test(id) || !listingPath || listingPath === INDEX_PATH ||
        (isIndex ? !applicableIds.has(id.toLowerCase()) || !links.has(listingPath) : listingPath !== path)) {
      held.push(occurrence);
      return [];
    }
    return [{
      occurrence, providerListingId: id, brokerUrl: ORIGIN + listingPath,
      ...publicLocation(row),
      offerType: sourceLabel(row?.offerType),
      rendererFilterStatus: sourceLabel(record(row?.filter)?.status),
      detailDealStatus: sourceLabel(row?.dealStatus),
    }];
  });
  const counts = new Map<string, number>();
  for (const row of observed) {
    const key = row.providerListingId.toLowerCase();
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  const cards = observed.map(row => ({ ...row,
    repeatedProviderId: (counts.get(row.providerListingId.toLowerCase()) ?? 0) > 1,
  }));
  return {
    incomplete: isIndex || held.length > 0,
    value: {
      schema: "berger-intellcre-public-observation-v1",
      coverage: isIndex ? "public_index_page_only" : "single_detail_only",
      rendererVersion: typeof payload.version === "string" && /^\d+\.\d+\.\d+$/.test(payload.version)
        ? payload.version : null,
      responseTextSha256: createHash("sha256").update(doc.rawHtml, "utf8").digest("hex"),
      indexPage: requested.indexPage,
      indexPageSize: pageSize,
      renderedMatchesOrderedPage: pageIds === null ? null : held.length === 0
        && cards.length === pageIds.length && cards.every((card, index) => card.providerListingId.toLowerCase() === pageIds[index]),
      publicIndexIds: [...indexIds],
      renderedCards: cards,
      heldOccurrences: held,
    },
  };
}
