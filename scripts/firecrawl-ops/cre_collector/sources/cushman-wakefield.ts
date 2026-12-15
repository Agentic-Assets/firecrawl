import { observationNow } from "../lib/observation-clock.js";
// sources/cushman-wakefield.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import * as cheerio from "cheerio";
import { createHash } from "node:crypto";
import { brokerRef } from "../lib/broker.js";
import { CONCURRENCY } from "../lib/config.js";
import { decodeHtmlEntities, firstJsonLd, titleFromFilename } from "../lib/html.js";
import { harvestDetail } from "../lib/harvest.js";
import { parseLeaseRate, parseMoney } from "../lib/parse.js";
import { recordRetry } from "../lib/performance.js";
import { scrapeDoc, scrapeJson } from "../lib/scrape.js";
import { ScrapeOpts, ScrapedDoc, SourceResult, Tx } from "../types.js";
import { boundedInt, clean, pmap, prune } from "../lib/util.js";
import {
  detailObservation,
  refreshGenerationId,
  requireFreshDetails,
  requireFreshPropertyDetails,
  summarizeListingFreshness,
} from "../lib/freshness.js";


// --- Cushman & Wakefield: public JSON search API plus detail enrichment ---

export const CUSHMAN_HOST = "https://www.cushmanwakefield.com";
export const CUSHMAN_API_BASE = `${CUSHMAN_HOST}/api/properties/search`;
export const CUSHMAN_ONECAP_HOST = "onecap.cushmanwakefield.com";
export const CUSHMAN_AZURE_HOST = "cw-prod-gblgws-a-cm.azurewebsites.net";
const CUSHMAN_UPGRADE_ORIGIN = "https://cw-gbl-gws-rg-prod-upgrade-553080-cm.azurewebsites.net";
const CUSHMAN_PUBLIC_LEASE_PATH = /^\/en\/united-states\/properties\/for-lease(?:\/[a-z0-9][a-z0-9-]*){5}$/;
export const CUSHMAN_PAGE_SIZE = 100;
export const CUSHMAN_QUERY = clean(process.env.CUSHMAN_QUERY ?? null);
export const CUSHMAN_API_CONCURRENCY = boundedInt(process.env.CUSHMAN_API_CONCURRENCY, 1, 1, CONCURRENCY);
export const CUSHMAN_DETAIL_CONCURRENCY = boundedInt(
  process.env.CUSHMAN_DETAIL_CONCURRENCY,
  CONCURRENCY,
  1,
  CONCURRENCY
);
// The public search API carries a per-observation provider GUID and primary
// inventory fields. The normalized public URL is the canonical identity. In
// strict mode the API is the authoritative inventory surface: every uncached
// page is reconciled before rows are admitted, while detail-only fields and
// child collections remain explicitly preserved. Non-strict full collection
// can still attempt optional rendered-page enrichment.
export function cushmanUseBaseRows(monitor: boolean): boolean {
  return (
    monitor
    || requireFreshDetails()
    || process.env.CUSHMAN_DETAIL_MODE === "base"
  );
}

export function assertCushmanFreshnessMode(_monitor: boolean): void {
  if (requireFreshDetails() && !refreshGenerationId()) {
    throw new Error(
      "Cushman strict authoritative inventory refresh requires CRE_REFRESH_GENERATION"
    );
  }
}

export function canonicalCushmanUrl(url: string | null): string | null {
  if (!url) return null;
  const decoded = decodeHtmlEntities(url).trim();
  if (!decoded || /^javascript:/i.test(decoded)) return null;
  const abs = decoded.startsWith("http")
    ? decoded
    : decoded.startsWith("/")
      ? `${CUSHMAN_HOST}${decoded}`
      : `${CUSHMAN_HOST}/${decoded}`;
  try {
    const u = new URL(abs);
    if (u.hostname === "sitecore-www.cushmanwakefield.com") u.hostname = "www.cushmanwakefield.com";
    return u.toString();
  } catch {
    return abs;
  }
}

function cushmanInventoryUrl(row: any): string | null {
  const relativePath = row?.relative_url;
  // The first-party feed sometimes emits an upgrade deployment origin.
  // Use the public lease route only when both feed URL fields name the same path.
  if (
    typeof relativePath === "string"
    && CUSHMAN_PUBLIC_LEASE_PATH.test(relativePath)
    && row.url === CUSHMAN_UPGRADE_ORIGIN + relativePath
  ) {
    return CUSHMAN_HOST + relativePath;
  }
  const url = row?.url ?? relativePath;
  return typeof url === "string" ? canonicalCushmanUrl(url) : null;
}

/**
 * Cushman's search API `id` is an observation identifier, not a durable
 * property identifier. The provider has emitted new GUIDs for an unchanged
 * canonical property URL, which creates duplicate database rows when the GUID
 * is used as `external_id`. Keep the provider GUID in `rawCushmanApi` and key
 * the normalized public property URL instead.
 */
export function cushmanIdentityUrl(url: string | null): string | null {
  const canonical = canonicalCushmanUrl(url);
  if (!canonical) return null;
  try {
    const parsed = new URL(canonical);
    let host = parsed.hostname.toLowerCase();
    if (
      host === "sitecore-www.cushmanwakefield.com"
      || host === CUSHMAN_AZURE_HOST
    ) {
      host = "www.cushmanwakefield.com";
    }
    if (host !== "www.cushmanwakefield.com" && host !== CUSHMAN_ONECAP_HOST) {
      return null;
    }
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port) {
      return null;
    }
    parsed.hostname = host;
    if (host === CUSHMAN_ONECAP_HOST) {
      const recordIds = parsed.searchParams
        .getAll("recordId")
        .map((value) => clean(value));
      if (recordIds.length !== 1) return null;
      const recordId = recordIds[0];
      if (!recordId) return null;
      parsed.search = "";
      // Keep the identity byte-for-byte equivalent to Python. WHATWG
      // URLSearchParams and urllib disagree about escaping "~", so use one
      // explicit encoding that leaves only alphanumerics plus -_. unescaped.
      const encodedRecordId = [...Buffer.from(recordId, "utf8")]
        .map((byte) => (
          (byte >= 0x41 && byte <= 0x5a)
          || (byte >= 0x61 && byte <= 0x7a)
          || (byte >= 0x30 && byte <= 0x39)
          || byte === 0x2d
          || byte === 0x5f
          || byte === 0x2e
            ? String.fromCharCode(byte)
            : `%${byte.toString(16).toUpperCase().padStart(2, "0")}`
        ))
        .join("");
      parsed.search = `?recordId=${encodedRecordId}`;
    } else {
      parsed.search = "";
    }
    parsed.hash = "";
    parsed.pathname = parsed.pathname.replace(/\/+$/, "") || "/";
    return parsed.toString();
  } catch {
    return null;
  }
}

export function cushmanCanonicalIdentity(url: string | null): string | null {
  const identityUrl = cushmanIdentityUrl(url);
  if (!identityUrl) return null;
  const digest = createHash("sha256").update(identityUrl, "utf8").digest("hex");
  return `url:v1:${digest.slice(0, 32)}`;
}

export function canonicalCushmanAssetUrl(url: string): string | null {
  const decoded = decodeHtmlEntities(url)
    .replace(/[)"'\]>]+$/g, "")
    .replace(/,$/, "");
  if (!/^https?:\/\/assets\.cushmanwakefield\.com\//i.test(decoded)) return null;
  try {
    const u = new URL(decoded);
    u.searchParams.delete("sc");
    u.searchParams.delete("hash");
    return u.toString();
  } catch {
    return null;
  }
}

export function dedupeAssetsBestWidth(urls: string[]): string[] {
  const best = new Map<string, string>();
  const score = (url: string) => {
    try {
      const u = new URL(url);
      const width = Number(u.searchParams.get("w") ?? "0");
      return Number.isFinite(width) ? width : 0;
    } catch {
      return 0;
    }
  };
  for (const url of urls) {
    try {
      const u = new URL(url);
      const key = `${u.origin}${u.pathname}?rev=${u.searchParams.get("rev") ?? ""}`;
      const prev = best.get(key);
      if (!prev || score(url) > score(prev)) best.set(key, url);
    } catch {
      if (!best.has(url)) best.set(url, url);
    }
  }
  return [...best.values()];
}

export function extractCushmanAssetUrls(doc: ScrapedDoc): string[] {
  const text = [doc.rawHtml, doc.markdown, ...(doc.links ?? [])].join("\n");
  const candidates = text.match(/https?:\/\/assets\.cushmanwakefield\.com\/[^"'<>\s\])]+/gi) ?? [];
  return dedupeAssetsBestWidth(
    candidates
      .map((u) => canonicalCushmanAssetUrl(u))
      .filter((u: string | null): u is string => Boolean(u))
  );
}

export function pmediaId(url: string): string | null {
  return url.match(/\/pmedia\/([^/]+)\//i)?.[1] ?? null;
}

export function extractCushmanDocuments(assetUrls: string[]): any[] {
  const seen = new Set<string>();
  const docs: any[] = [];
  for (const url of assetUrls) {
    if (!/\.pdf(?:\?|$)/i.test(url) || seen.has(url)) continue;
    seen.add(url);
    docs.push({ name: titleFromFilename(url), url });
  }
  return docs;
}

export function extractCushmanPhotos(assetUrls: string[]): string[] {
  const pdfIds = new Set(assetUrls.filter((u) => /\.pdf(?:\?|$)/i.test(u)).map(pmediaId).filter(Boolean));
  const imageUrls = assetUrls.filter(
    (u) =>
      /\/pmedia\//i.test(u) &&
      /\.(?:webp|png|jpe?g)(?:\?|$)/i.test(u) &&
      !/\/people\//i.test(u)
  );
  const firstImageId = imageUrls.map(pmediaId).find(Boolean) ?? null;
  const targetIds = pdfIds.size ? pdfIds : firstImageId ? new Set([firstImageId]) : new Set<string>();
  const selected = imageUrls.filter((u) => {
    const id = pmediaId(u);
    return id ? targetIds.has(id) : false;
  });
  if (selected.length || !firstImageId) return selected;
  return imageUrls.filter((u) => pmediaId(u) === firstImageId);
}

export function markdownLabel(markdown: string, label: string): string | null {
  const escaped = label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const m = markdown.match(new RegExp(`${escaped}:?\\s*\\n+\\s*([^\\n]+)`, "i"));
  return clean(m?.[1] ?? null);
}

export function firstNumberText(text: string | null): number | null {
  if (!text) return null;
  const m = text.replace(/,/g, "").match(/([0-9]+(?:\.[0-9]+)?)/);
  return m ? Number(m[1]) : null;
}

export function sqftFromText(text: string | null): number | null {
  if (!text) return null;
  const m = text.replace(/,/g, "").match(/([0-9]+(?:\.[0-9]+)?)\s*(?:SF|sq\.?\s*ft\.?)/i);
  return m ? Number(m[1]) : null;
}

export function acresFromText(text: string | null): number | null {
  if (!text) return null;
  const acres = text.replace(/,/g, "").match(/([0-9]*\.?[0-9]+)\s*Acres?/i);
  if (acres) return Number(acres[1]);
  const sqft = sqftFromText(text);
  return sqft ? sqft / 43560 : null;
}

export function extractCushmanContacts(doc: ScrapedDoc): any[] {
  const $ = cheerio.load(doc.rawHtml);
  const contactsByKey = new Map<string, any>();
  const listing = firstJsonLd(doc.rawHtml, "RealEstateListing");
  const offeredBy = Array.isArray(listing?.offeredBy) ? listing.offeredBy : listing?.offeredBy ? [listing.offeredBy] : [];

  for (const person of offeredBy) {
    if (!person || String(person["@type"] ?? "").toLowerCase() !== "person") continue;
    const profileUrl = canonicalCushmanUrl(clean(person.url));
    const key = profileUrl ?? clean(person.name) ?? JSON.stringify(person);
    contactsByKey.set(key, {
      name: clean(person.name),
      title: clean(person.jobTitle),
      phone: clean(person.telephone),
      profileUrl,
      company: "Cushman & Wakefield",
    });
  }

  $('a[href*="/people/"], a[href*="/api/GetVCard"]').each((_, el) => {
    const href = canonicalCushmanUrl($(el).attr("href") ?? null);
    if (!href) return;
    const block = $(el).closest("li, article, section, div").first();
    const profileHref =
      href.includes("/people/") ? href : canonicalCushmanUrl(block.find('a[href*="/people/"]').first().attr("href") ?? null);
    const key = profileHref ?? href;
    const text = clean(block.text()) ?? "";
    const existing = contactsByKey.get(key) ?? { company: "Cushman & Wakefield" };
    const phone =
      clean(block.find('a[href^="tel:"]').first().text()) ??
      clean(text.match(/(\+?1?\s*\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4})/)?.[1] ?? null);
    const name =
      existing.name ??
      clean(block.find('a[href*="/people/"]').last().text()) ??
      clean($(el).text());
    const avatar = canonicalCushmanAssetUrl(block.find("img").first().attr("src") ?? "");
    contactsByKey.set(key, {
      ...existing,
      name,
      phone: existing.phone ?? phone,
      profileUrl: existing.profileUrl ?? profileHref,
      avatarUrl: existing.avatarUrl ?? avatar,
      vcardUrl: existing.vcardUrl ?? (href.includes("/api/GetVCard") ? href : null),
    });
  });

  return [...contactsByKey.values()].filter((c) => c.name || c.phone || c.profileUrl || c.vcardUrl);
}

export function assertCushmanDetailDoc(doc: ScrapedDoc, expected: any): any {
  const status = Number(doc.metadata?.statusCode);
  if (Number.isFinite(status) && status >= 400) {
    throw new Error(`Cushman detail returned HTTP ${status}`);
  }
  const combined = `${doc.rawHtml ?? ""}\n${doc.markdown ?? ""}`;
  if (
    !combined.trim()
    || /just a moment|checking your browser|verify you are human|access denied|cf-chl-|page not found|404\s*[-:]\s*page not found|internal server error|service unavailable/i.test(
      combined
    )
  ) {
    // Every live Cushman & Wakefield property page renders a "Request Info"
    // lead-gen form with a Google reCAPTCHA widget, so bare "captcha" text is
    // not challenge evidence (confirmed live 2026-09-16: 8/8 sampled detail
    // fetches tripped a bare-captcha match against a normal 195KB property
    // page). Same fix shape as sources/hanley.ts's hanleyChallenge.
    throw new Error("Cushman detail returned a challenge or error shell");
  }

  const listing = firstJsonLd(doc.rawHtml, "RealEstateListing");
  const expectedUrl = canonicalCushmanUrl(clean(expected?.url));
  const observedUrl = canonicalCushmanUrl(
    clean(
      listing?.url
      ?? doc.metadata?.sourceURL
      ?? doc.metadata?.url
    )
  );
  let urlMatches = false;
  if (expectedUrl && observedUrl) {
    try {
      urlMatches =
        new URL(expectedUrl).pathname.replace(/\/+$/, "").toLowerCase()
        === new URL(observedUrl).pathname.replace(/\/+$/, "").toLowerCase();
    } catch {
      urlMatches = expectedUrl === observedUrl;
    }
    if (!urlMatches) {
      throw new Error(
        `Cushman detail identity does not match expected URL ${expectedUrl}`
      );
    }
  }

  const $ = cheerio.load(doc.rawHtml);
  const normalizedText = clean(
    $("body").text()
    || doc.markdown
  )?.toLowerCase() ?? "";
  const identityValues = [
    clean(expected?.name),
    clean(expected?.street),
    clean(expected?.id),
  ]
    .filter((value): value is string => Boolean(value && value.length >= 4))
    .map((value) => value.toLowerCase());
  const contentMatches = identityValues.some((value) =>
    normalizedText.includes(value)
  );
  const hasListingStructure = Boolean(
    listing
    || clean($("h1").first().text())
    || /(?:property details|property overview|available space|building size|sale price|lease rate)/i.test(
      doc.markdown ?? ""
    )
  );
  if (!hasListingStructure || (!urlMatches && !contentMatches)) {
    throw new Error("Cushman detail identity does not match the requested property");
  }
  return listing;
}

export type CushmanInventoryPageEvidence = {
  total: number;
};

function cushmanProviderIdentity(row: any): string | null {
  const value = row?.id;
  if (typeof value === "string") return clean(value);
  return typeof value === "number" && Number.isFinite(value)
    ? String(value)
    : null;
}

function cushmanInventoryTotal(value: unknown): number {
  return typeof value === "number"
    || (typeof value === "string" && value.trim() !== "")
    ? Number(value)
    : Number.NaN;
}

export function assertCushmanInventoryPage(
  data: any,
  offset: number,
  expected: CushmanInventoryPageEvidence | null = null,
  strict = requireFreshDetails(),
  deferIdentityChecks = false,
): CushmanInventoryPageEvidence {
  if (!strict) {
    const rows = Array.isArray(data?.content) ? data.content : [];
    const parsedTotal = Number(data?.total_item);
    return {
      total: Number.isFinite(parsedTotal) ? parsedTotal : rows.length,
    };
  }
  if (
    !data
    || typeof data !== "object"
    || Array.isArray(data)
    || !Array.isArray(data.content)
  ) {
    throw new Error(
      `Cushman strict inventory offset ${offset} requires a content array`
    );
  }
  const total = cushmanInventoryTotal(data.total_item);
  if (!Number.isFinite(total) || !Number.isInteger(total) || total < 0) {
    throw new Error(
      `Cushman strict inventory offset ${offset} requires a valid integer total`
    );
  }
  if (expected && total !== expected.total) {
    throw new Error(
      `Cushman strict inventory total changed from ${expected.total} to ${total} at offset ${offset}`
    );
  }
  const validOffset =
    Number.isInteger(offset)
    && offset >= 0
    && offset % CUSHMAN_PAGE_SIZE === 0
    && (total === 0 ? offset === 0 : offset < total);
  if (!validOffset) {
    throw new Error(
      `Cushman strict inventory requested invalid offset ${offset} for total ${total}`
    );
  }
  const expectedRows = Math.max(
    0,
    Math.min(CUSHMAN_PAGE_SIZE, total - offset)
  );
  if (data.content.length !== expectedRows) {
    throw new Error(
      `Cushman strict inventory offset ${offset} expected ${expectedRows} rows, received ${data.content.length}`
    );
  }
  if (deferIdentityChecks) return { total };
  const identities = new Set<string>();
  for (const [index, row] of data.content.entries()) {
    const identity = cushmanProviderIdentity(row);
    if (!identity) {
      throw new Error(
        `Cushman strict inventory offset ${offset} row ${index} requires a nonempty provider id`
      );
    }
    if (identities.has(identity)) {
      throw new Error(
        `Cushman strict inventory offset ${offset} has duplicate provider identity ${identity}`
      );
    }
    identities.add(identity);
    if (!cushmanCanonicalIdentity(cushmanInventoryUrl(row))) {
      throw new Error(
        `Cushman strict inventory offset ${offset} row ${index} requires a canonical URL-v1 identity`
      );
    }
  }
  return { total };
}

export function partitionCushmanInventory(rows: any[], total: number) {
  if (rows.length !== total) {
    throw new Error(`Cushman strict inventory expected ${total} rows, collected ${rows.length}`);
  }
  const occurrences = new Map<string, number>();
  for (const row of rows) {
    const id = cushmanProviderIdentity(row);
    if (id) occurrences.set(id, (occurrences.get(id) ?? 0) + 1);
  }
  const accepted: { position: number; row: any }[] = [];
  const held: { position: number; row: unknown; reason: string }[] = [];
  for (const [position, row] of rows.entries()) {
    const id = cushmanProviderIdentity(row);
    if (!id) held.push({ position, row, reason: "missing_provider_id" });
    else if (occurrences.get(id) !== 1) held.push({ position, row, reason: "duplicate_provider_id" });
    else if (!cushmanCanonicalIdentity(cushmanInventoryUrl(row))) {
      held.push({ position, row, reason: "invalid_canonical_url" });
    } else accepted.push({ position, row });
  }
  return { accepted, held };
}

function cushmanInventoryIdentityKeys(row: any): Set<string> {
  const keys = new Set<string>();
  const nativeId = cushmanProviderIdentity(row);
  if (nativeId) keys.add(`provider:${nativeId}`);
  const primary = cushmanCanonicalIdentity(cushmanInventoryUrl(row));
  if (primary) keys.add(primary);
  const relative = row?.relative_url;
  if (typeof relative === "string" && relative.startsWith("/") && !relative.startsWith("//")) {
    const alias = cushmanCanonicalIdentity(relative);
    if (alias) keys.add(alias);
  }
  return keys;
}

// An unresolved observation can name a property through either pass, even if
// its primary URL is unusable. Use these aliases only to hold related rows.
export function isolateCushmanHeldKeys(sources: any[], listings: any[]): any[] {
  const passes = sources.filter(source => source.sourceKey === "cushman-wakefield" && !source.error);
  const queue = passes.flatMap(source =>
    (source.retainedObservations?.[0].held ?? []).map((hold: { row: unknown }) => hold.row)
  );
  if (!queue.length) return listings;
  const byKey = new Map<string, any[]>();
  const cushman = listings.filter(listing => listing.sourceKey === "cushman-wakefield");
  for (const listing of cushman) {
    for (const key of cushmanInventoryIdentityKeys(listing.rawCushmanApi)) {
      let peers = byKey.get(key);
      if (!peers) {
        peers = [];
        byKey.set(key, peers);
      }
      peers.push(listing);
    }
  }
  const removed = new Set<any>();
  const visitedKeys = new Set<string>();
  for (let index = 0; index < queue.length; index++) {
    for (const key of cushmanInventoryIdentityKeys(queue[index])) {
      if (visitedKeys.has(key)) continue;
      visitedKeys.add(key);
      for (const listing of byKey.get(key) ?? []) {
        if (removed.has(listing)) continue;
        removed.add(listing);
        queue.push(listing.rawCushmanApi);
      }
    }
  }
  if (!removed.size) return listings;

  for (const source of passes) {
    const rows = cushman.filter(listing => listing.transactionMode === source.transaction);
    if (!rows.some(listing => removed.has(listing))) continue;
    const proof = source.retainedObservations?.[0] ?? {
      schema: "cushman-inventory-holds-v1", total: source.totalAvailableOnSource, held: [],
    };
    for (const [index, listing] of rows.entries()) {
      const position = listing.cushmanInventoryPosition ?? index;
      if (removed.has(listing)) {
        proof.held.push({ position, row: listing.rawCushmanApi, reason: "held_identity_alias" });
      } else {
        listing.cushmanInventoryPosition = position;
      }
    }
    const peers = rows.filter(listing => !removed.has(listing));
    source.truncated = true;
    source.retainedObservations = [proof];
    source.listingsCollected = peers.length;
    source.freshness = summarizeListingFreshness(peers);
  }
  return listings.filter(listing => !removed.has(listing));
}

export function assertCushmanInventoryReconciled(
  rows: any[],
  total: number,
  strict = requireFreshDetails()
): void {
  if (!strict) return;
  const identities = new Set<string>();
  for (const [index, row] of rows.entries()) {
    const identity = cushmanProviderIdentity(row);
    if (!identity) {
      throw new Error(
        `Cushman strict inventory aggregate row ${index} requires a nonempty provider id`
      );
    }
    if (identities.has(identity)) {
      throw new Error(
        `Cushman strict inventory aggregate has duplicate provider identity ${identity}`
      );
    }
    identities.add(identity);
    if (!cushmanCanonicalIdentity(cushmanInventoryUrl(row))) {
      throw new Error(
        `Cushman strict inventory aggregate row ${index} requires a canonical URL-v1 identity`
      );
    }
  }
  if (rows.length !== total || identities.size !== total) {
    throw new Error(
      `Cushman strict inventory expected ${total} unique rows, reconciled ${identities.size}`
    );
  }
}

export function cushmanSearchApiUrl(tx: Tx, offset: number): string {
  const listingType = tx === "sale" ? "Buy" : "Lease";
  const params = new URLSearchParams({
    rfkId: "property_search",
    view: "pins",
    site_country: "US",
    listing_type: listingType,
    language: "en",
    limit: String(CUSHMAN_PAGE_SIZE),
    offset: String(offset),
  });
  if (CUSHMAN_QUERY) params.set("q", CUSHMAN_QUERY);
  return `${CUSHMAN_API_BASE}?${params.toString()}`;
}

export function baseCushmanExtraFacts(row: any): Record<string, unknown> | undefined {
  const headlineText = clean(row.attribute1);
  const isSublease = headlineText != null && /sublease/i.test(headlineText);
  const isInvestment: boolean | null =
    row.is_investment_property === true ? true : null;
  const ef: Record<string, unknown> = {};
  if (isSublease) ef["sublease"] = true;
  if (isInvestment != null) ef["is_investment_property"] = isInvestment;
  return Object.keys(ef).length > 0 ? ef : undefined;
}

export function baseCushmanListing(row: any, tx: Tx): any {
  const url = cushmanInventoryUrl(row);
  const providerId = clean(row.id);
  const canonicalIdentity = cushmanCanonicalIdentity(url);
  const street = clean(row.property_street);
  const city = clean(row.property_city);
  const state = clean(row.state_or_province)?.toUpperCase() ?? null;
  const zip = clean(row.property_postal_code);
  const listingStatus = clean(row.listing_status);
  const extraFacts = baseCushmanExtraFacts(row);
  return {
    id: canonicalIdentity,
    providerId,
    name: clean(row.nav_title) ?? street,
    headline: clean(row.attribute1),
    transactionType: tx === "sale" ? "Sale" : "Lease",
    assetType: clean(row.property_type),
    street,
    city,
    state,
    postalCode: zip,
    country: clean(row.property_country) ?? "US",
    latitude: row.property_latitude != null ? Number(row.property_latitude) : null,
    longitude: row.property_longitude != null ? Number(row.property_longitude) : null,
    salePriceText: tx === "sale" ? "Contact broker for pricing" : null,
    brokerIds: [],
    photos: clean(row.image_url) ? [canonicalCushmanAssetUrl(row.image_url) ?? clean(row.image_url)] : [],
    url,
    // Phase-2 scalar lifts (WS1):
    canonicalUrl: url,
    listingStatus,
    statusBadge: listingStatus,
    extraFacts,
    rawCushmanApi: row,
  };
}

export function cushmanBaseRefreshListing(
  row: any,
  tx: Tx,
  inventoryObservedAt = observationNow(),
  strict = requireFreshDetails()
): any {
  const observed = detailObservation(
    "cushman_search_api",
    "live",
    inventoryObservedAt
  );
  return {
    ...baseCushmanListing(row, tx),
    // The API does not contain rendered-page facts. Preserve previously
    // harvested contacts/documents/images/media/links and retain rich raw_data;
    // strict mode proves current inventory only, never current detail.
    preserveChildCollections: true,
    inventoryObservedAt,
    freshnessProvenance: {
      detailScope: strict
        ? "authoritative_inventory_feed"
        : "inventory_only",
      generationId: observed.generationId,
      method: observed.method,
      cacheDisposition: observed.cacheDisposition,
    },
  };
}

export async function enrichCushmanListing(
  row: any,
  tx: Tx,
  inventoryObservedAt = observationNow()
): Promise<any> {
  const base = baseCushmanListing(row, tx);
  if (!base.url) {
    return {
      ...base,
      inventoryObservedAt,
      detailError: "missing canonical detail URL",
    };
  }
  try {
    const doc = await scrapeDoc(base.url, {
      waitFor: 1000,
      timeout: 60000,
      ...(requireFreshDetails() || requireFreshPropertyDetails() ? { maxAge: 0 } : {}),
    });
    const listingLd = assertCushmanDetailDoc(doc, base);
    const assetUrls = extractCushmanAssetUrls(doc);
    const documents = extractCushmanDocuments(assetUrls);
    const photos = extractCushmanPhotos(assetUrls);
    const contacts = extractCushmanContacts(doc);
    const brokerIds = contacts
      .map((c) =>
        brokerRef({
          name: clean(c.name),
          phone: clean(c.phone),
          avatarUrl: clean(c.avatarUrl),
          office: clean(c.office),
          company: "Cushman & Wakefield",
        })
      )
      .filter((v: number | null): v is number => v !== null);
    // Related property cards repeat the same fact labels as the subject.
    const facts = doc.markdown.split(/^[ \t#*]*(?:related|similar) properties[ \t:*]*\r?$/im, 1)[0];
    const buildingSizeText =
      markdownLabel(facts, "Building Size") ?? markdownLabel(facts, "Available Space");
    const lotSizeText = markdownLabel(facts, "Lot Size");
    const salePriceText = markdownLabel(facts, "Sale Price");
    // Suite cards can change order between visits. Only promote a single
    // unambiguous label, retaining every distinct offer and the original page.
    const rates = new Set<string>();
    if (tx === "lease") {
      for (const match of facts.matchAll(/^[ \t*]*(?:Rental Price|Lease Rate)[:* \t]*\r?\n\s*([^\r\n]+)/gim)) {
        const value = clean(match[1]);
        if (value) rates.add(value);
      }
    }
    const leaseRateText = rates.size === 1 ? [...rates][0] : null;
    const yearText =
      markdownLabel(facts, "Year Built/Renovated") ??
      markdownLabel(facts, "Built") ??
      markdownLabel(facts, "Year Built");
    // Stranded labeled structured fields lifted onto existing cre_listings cols
    // (only when clearly labeled on the detail markdown).
    const occupancyText = markdownLabel(facts, "Occupancy") ?? markdownLabel(facts, "Percent Leased");
    const occupancyPct = occupancyText && /%/.test(occupancyText) ? firstNumberText(occupancyText) : null;
    const zoning = markdownLabel(facts, "Zoning");
    // Capture-everything: harvest video/tour media, outbound links, and any
    // ADDITIONAL classified documents from the rendered detail page. The asset-
    // derived documents/photos keep their existing channels (with titles); only
    // the cushman assets.cushmanwakefield.com PDFs are re-passed so harvest can
    // classify them (om/financials/etc.) into the documents superset.
    const harvested = harvestDetail(doc, {
      extraDocs: documents.map((d) => d.url as string),
      baseUrl: base.url,
    });
    // Phase-2 scalar lifts (WS1): parse lease rate from the scraped label.
    const parsedRate = tx === "lease" && leaseRateText ? parseLeaseRate(leaseRateText) : null;
    const leaseRateMin = parsedRate?.min ?? null;
    const leaseRateMax = parsedRate?.max ?? null;
    const leaseRateType = parsedRate?.type ?? null;

    const observed = detailObservation("cushman_detail", "live");
    return prune({
      ...base,
      inventoryObservedAt,
      detailObservedAt: observed.observedAt,
      freshnessProvenance: {
        detailScope: "detail_page",
        generationId: observed.generationId,
        method: observed.method,
        cacheDisposition: observed.cacheDisposition,
      },
      name: clean(listingLd?.name) ?? base.name,
      description: clean(listingLd?.description) ?? clean(doc.markdown.match(/Overview\s*-+\s*([\s\S]{1,2500}?)(?:\n[A-Z][A-Za-z ]+\n-+|\n#{1,6}\s|\nCONTACT|\nLOCATION|$)/i)?.[1]),
      salePriceUsd: tx === "sale" ? parseMoney(salePriceText) : null,
      salePriceText: tx === "sale" ? salePriceText ?? base.salePriceText : null,
      leaseRateText,
      extraFacts: rates.size > 1
        ? { ...base.extraFacts, lease_rate_options: [...rates].sort() }
        : base.extraFacts,
      leaseRateMin: leaseRateMin ?? undefined,
      leaseRateMax: leaseRateMax ?? undefined,
      leaseRateType: leaseRateType ?? undefined,
      sizeText: buildingSizeText ?? lotSizeText,
      buildingSizeSqft: sqftFromText(buildingSizeText),
      lotSizeAcres: acresFromText(lotSizeText),
      yearBuilt: firstNumberText(yearText),
      occupancyRate: occupancyPct != null ? occupancyPct : null,
      zoning: clean(zoning),
      brokerIds,
      brochures: documents,
      photos: photos.length ? photos : base.photos,
      documents: harvested.documents.length ? harvested.documents : undefined,
      media: harvested.media.length ? harvested.media : undefined,
      links: harvested.links.length ? harvested.links : undefined,
      markdown: doc.markdown || undefined,
      lastUpdated: clean(listingLd?.datePosted)?.slice(0, 10) ?? null,
      contactsDetailed: contacts,
      documentCount: documents.length,
      photoCount: photos.length || base.photos.length,
      detailScrape: {
        url: base.url,
        markdownLength: doc.markdown.length,
        rawHtmlLength: doc.rawHtml.length,
        linkCount: doc.links.length,
        assetCount: assetUrls.length,
        mediaCount: harvested.media.length,
        harvestLinkCount: harvested.links.length,
      },
    });
  } catch (err) {
    console.error(`  cushman-wakefield/${tx}: detail failed for ${base.url}: ${err}`);
    return prune({
      ...base,
      inventoryObservedAt,
      detailError: String(err),
    });
  }
}

export async function srcCushman(tx: Tx, max: number, monitor: boolean): Promise<SourceResult> {
  assertCushmanFreshnessMode(monitor);
  const strict = requireFreshDetails();
  const allowRowHolds = strict && !monitor && max === Infinity;
  const sourceUrl =
    tx === "sale"
      ? "https://www.cushmanwakefield.com/en/united-states/properties/invest/search"
      : "https://www.cushmanwakefield.com/en/united-states/properties/lease/search";
  const apiOpts: ScrapeOpts = { timeout: 90000, jsonAttempts: 8, jsonBackoffMs: 12000 };
  const strictApiOpts = {
    ...apiOpts,
    ...(strict || requireFreshPropertyDetails() ? { maxAge: 0 } : {}),
  };
  const first = await scrapeJson(cushmanSearchApiUrl(tx, 0), strictApiOpts);
  const firstPage = assertCushmanInventoryPage(first, 0, null, strict, allowRowHolds);
  const content = Array.isArray(first.content) ? first.content : [];
  const total: number = strict
    ? firstPage.total
    : Number(first.total_item ?? content.length);
  if (!content.length) throw new Error(`Cushman & Wakefield API returned no ${tx} content`);
  const want = Math.min(max, total);
  const fetchCount = strict ? total : want;
  const pages = Math.ceil(fetchCount / CUSHMAN_PAGE_SIZE);
  console.error(`  cushman-wakefield/${tx}: ${total} total, fetching ${pages} API page(s)`);
  const chunks: any[][] = [content];
  if (pages > 1) {
    const offsets = Array.from({ length: pages - 1 }, (_, i) => (i + 1) * CUSHMAN_PAGE_SIZE);
    const rest = await pmap(offsets, CUSHMAN_API_CONCURRENCY, async (offset) => {
      const url = cushmanSearchApiUrl(tx, offset);
      let d = await scrapeJson(url, strictApiOpts);
      if (
        strict && offset > 0 && firstPage.total > 0
        && cushmanInventoryTotal(d?.total_item) === 0
        && Array.isArray(d?.content) && d.content.length === 0
      ) {
        // One semantic read retry, separate from scrapeJson's parse retries.
        console.error(`  cushman-wakefield/${tx}: API offset ${offset} returned empty zero total; retry 2/2 after 12000ms`);
        recordRetry("http_helper", 12000, true);
        await new Promise(resolve => setTimeout(resolve, 12000));
        d = await scrapeJson(url, strictApiOpts);
      }
      const rows = Array.isArray(d.content) ? d.content : [];
      assertCushmanInventoryPage(d, offset, firstPage, strict, allowRowHolds);
      console.error(`  cushman-wakefield/${tx}: API offset ${offset}, ${rows.length} rows`);
      return rows;
    });
    chunks.push(...rest);
  }
  // Strict refreshes validate every page, fetch the full provider inventory,
  // and reconcile unique provider ids before a finite output cap is applied.
  // Non-strict monitoring retains the prior tolerant behavior and reports a
  // short later page as truncation rather than failing the whole collection.
  // Both paths report a finite output cap below the provider total.
  const collectedRows = chunks.flat();
  const partition = allowRowHolds ? partitionCushmanInventory(collectedRows, total) : null;
  if (!partition) assertCushmanInventoryReconciled(collectedRows, total, strict);
  const held = partition?.held ?? [];
  const truncated =
    (strict ? collectedRows.length < total : collectedRows.length < want)
    || want < total || held.length > 0;
  const rows = (partition?.accepted ?? collectedRows.map((row, position) => ({ row, position }))).slice(0, want);
  const inventoryObservedAt = observationNow();
  let done = 0;
  // Strict refreshes, monitor mode, and explicit API-base mode skip rendered
  // detail pages. Strict mode admits the fully reconciled public API as an
  // authoritative inventory observation while preserving all detail-only
  // fields and child collections.
  const useBaseRows = cushmanUseBaseRows(monitor);
  const listings = useBaseRows
    ? rows.map(({ row, position }) => {
        const listing = cushmanBaseRefreshListing(row, tx, inventoryObservedAt, strict);
        if (held.length) listing.cushmanInventoryPosition = position;
        return listing;
      })
    : await pmap(rows, CUSHMAN_DETAIL_CONCURRENCY, async ({ row }) => {
        const enriched = await enrichCushmanListing(row, tx, inventoryObservedAt);
        done++;
        if (done % 25 === 0 || done === rows.length) {
          console.error(`  cushman-wakefield/${tx}: detail enriched ${done}/${rows.length}`);
        }
        return enriched;
      });
  return {
    company: "Cushman & Wakefield",
    sourceUrl,
    method: useBaseRows
      ? strict
        ? held.length
          ? "Cushman authoritative inventory feed (uncached reconciled pages with record-local holds; detail children preserved)"
          : "Cushman public /api/properties/search JSON authoritative inventory feed (uncached complete pagination with exact provider reconciliation; detail children preserved)"
        : "Cushman public /api/properties/search JSON pagination (API-base mode; detail children preserved)"
      : "Cushman public /api/properties/search JSON pagination plus detail-page raw HTML enrichment",
    totalAvailable: total,
    listings,
    truncated,
    ...(held.length ? { retainedObservations: [{ schema: "cushman-inventory-holds-v1", total, held }] } : {}),
  };
}
