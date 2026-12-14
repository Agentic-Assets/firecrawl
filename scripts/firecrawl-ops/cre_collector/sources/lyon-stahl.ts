import {
  cancelResponseBody,
  readBoundedUtf8,
  ResponseBodyDeadlineError,
  ResponseBodyLimitError,
  settleResponseBodyRead,
} from "../lib/response-body.js";
import { observationNow } from "../lib/observation-clock.js";
import { RetainedSourceError } from "../lib/source-observations.js";
import { NativeEvidenceTerminalError } from "../lib/source-evidence/terminal-error.js";
import { LyonSearchAccessError, LyonSearchHttpError, lyonSearchHeaders } from "./lyon-search-headers.js";
import { captureSourcePageContext, isSourceChallengeShell } from "../lib/source-page-context/index.js";
import * as cheerio from "cheerio";
import { brokerRef } from "../lib/broker.js";
import { CONCURRENCY } from "../lib/config.js";
import { refreshGenerationId, requireFreshDetails } from "../lib/freshness.js";
import { dedupeStrings, jsonLdObjects } from "../lib/html.js";
import { clean, pmap, prune } from "../lib/util.js";
import type { SourceResult, Tx } from "../types.js";

export const LYON_STAHL_HOST = "https://lyonstahl.com";
export const LYON_STAHL_SOURCE_URL = `${LYON_STAHL_HOST}/properties/`;
export const LYON_STAHL_SITEMAP_URL = `${LYON_STAHL_HOST}/sitemap.xml`;
export const LYON_STAHL_FETCH_TIMEOUT_MS = 60_000;
export const LYON_STAHL_MAX_RESPONSE_BYTES = 32 * 1024 * 1024;
const LYON_STAHL_REQUEST_INTERVAL_MS = 10_000;
export const LYON_SEARCH_URLS = {
  all: `${LYON_STAHL_HOST}/wp-admin/admin-ajax.php?action=FilterProperties&markets=all-markets&Status=all-status&propertyType=all-property-types`,
  sale: `${LYON_STAHL_HOST}/wp-admin/admin-ajax.php?action=FilterProperties&markets=all-markets&Status=for-sale&propertyType=all-property-types`,
  lease: `${LYON_STAHL_HOST}/wp-admin/admin-ajax.php?action=FilterProperties&markets=all-markets&Status=for-lease&propertyType=all-property-types`,
} as const;
const LYON_STAHL_RETRYABLE_NATIVE_CODES = new Set([
  "ETIMEDOUT",
  "ECONNRESET",
  "UND_ERR_SOCKET",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
]);

const LYON_STAHL_DETAIL_CONCURRENCY = Math.min(CONCURRENCY, 2);
const LYON_STAHL_NON_PHOTO = /avatar|headshot|logo|favicon|placeholder|sprite|cropped-/i;
const LYON_STAHL_ASSET_QUERY_KEYS = new Set(["ver", "w"]);
const LYON_STAHL_PROPERTY_SITEMAP_PATH = /(?:^|\/)properties-sitemap\d+\.xml$/i;

export type LyonStahlAvailabilityDecision = {
  disposition: "active" | "terminal" | "held";
  availability: string | null;
  reason: string;
};

export type LyonStahlParseContext = {
  inventoryObservedAt?: string;
  detailObservedAt?: string;
  strict?: boolean;
};

export type LyonStahlParseOutcome =
  | { kind: "accepted"; listing: any; availability: string }
  | { kind: "terminal"; availability: string; reason: string }
  | { kind: "held"; availability: string | null; reason: string }
  | { kind: "rejected"; reason: string };

type LyonStahlDetailOutcome =
  | (LyonStahlParseOutcome & { retainedObservation?: unknown })
  | { kind: "fetch_failed"; reason: string; retainedObservation?: never };

type FetchLike = (
  input: string | URL | Request,
  init?: RequestInit
) => Promise<Response>;

function lyonStahlAssetQueryIsBenign(url: URL): boolean {
  const seen = new Set<string>();
  for (const [key, value] of url.searchParams) {
    if (!LYON_STAHL_ASSET_QUERY_KEYS.has(key) || seen.has(key)) return false;
    seen.add(key);
    if (key === "w" && !/^[1-9]\d{0,4}$/.test(value)) return false;
    if (key === "ver" && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(value)) return false;
  }
  return true;
}

function schemaToken(value: unknown): string | null {
  const text = clean(value);
  if (!text) return null;
  const token = text.split(/[\/#]/).filter(Boolean).at(-1);
  return clean(token)?.toLowerCase() ?? null;
}

/**
 * Lyon Stahl exposes Schema.org Offer.availability. Only explicit availability
 * tokens are admitted. A missing or newly introduced token is held rather than
 * being interpreted as active.
 */
export function classifyLyonStahlAvailability(
  value: unknown
): LyonStahlAvailabilityDecision {
  const availability = schemaToken(value);
  if (!availability) {
    return {
      disposition: "held",
      availability: null,
      reason: "missing Schema.org offer availability",
    };
  }
  if (["instock", "onlineonly", "preorder", "presale", "limitedavailability"].includes(availability)) {
    return {
      disposition: "active",
      availability,
      reason: `explicit active Schema.org availability: ${availability}`,
    };
  }
  if (["discontinued", "outofstock", "soldout"].includes(availability)) {
    return {
      disposition: "terminal",
      availability,
      reason: `terminal Schema.org availability: ${availability}`,
    };
  }
  return {
    disposition: "held",
    availability,
    reason: `unknown Schema.org availability: ${availability}`,
  };
}

function lyonStahlUrl(value: string, kind: "detail" | "sitemap"): string | null {
  try {
    const parsed = new URL(value, LYON_STAHL_HOST);
    if (
      parsed.protocol !== "https:"
      || parsed.hostname.toLowerCase().replace(/^www\./, "") !== "lyonstahl.com"
      || parsed.username
      || parsed.password
      || parsed.port
      || parsed.search
      || parsed.hash
    ) {
      return null;
    }
    if (/\.pdf$/i.test(parsed.pathname)) return null;
    if (kind === "detail" && !/^\/properties\/[^/]+\/?$/i.test(parsed.pathname)) return null;
    if (
      kind === "sitemap"
      && !/^\/(?:sitemap|sitemap_index|properties-sitemap\d+)\.xml$/i.test(parsed.pathname)
    ) {
      return null;
    }
    parsed.hostname = "lyonstahl.com";
    return parsed.toString();
  } catch {
    return null;
  }
}

function samePage(left: string, right: string): boolean {
  const normalize = (value: string) => {
    const parsed = new URL(value);
    return `${parsed.hostname.toLowerCase().replace(/^www\./, "")}${parsed.pathname
      .replace(/\/+$/, "")
      .toLowerCase()}`;
  };
  try {
    return normalize(left) === normalize(right);
  } catch {
    return false;
  }
}

export function lyonStahlListingId(value: string): string {
  const url = lyonStahlUrl(value, "detail");
  if (!url) throw new Error("Lyon Stahl listing key requires an owned property URL");
  return new URL(url).pathname.replace(/\/$/, "").split("/").at(-1)!;
}

export function lyonStahlPropertySitemaps(indexXml: string): string[] {
  const locations = sitemapLocations(indexXml, "sitemapindex", "sitemap", "Lyon Stahl sitemap index");
  const urls = dedupeStrings(
    locations.flatMap((value, index) => {
      let propertyShaped = false;
      try {
        propertyShaped = LYON_STAHL_PROPERTY_SITEMAP_PATH.test(
          new URL(value, LYON_STAHL_HOST).pathname
        );
      } catch {
        propertyShaped = LYON_STAHL_PROPERTY_SITEMAP_PATH.test(value.split(/[?#]/, 1)[0]);
      }
      if (!propertyShaped) return [];
      const url = lyonStahlUrl(value, "sitemap");
      if (!url) throw new Error(`Lyon Stahl sitemap index property loc ${index} is invalid`);
      return [url];
    })
  );
  if (!urls.length) throw new Error("Lyon Stahl sitemap index has no valid property sitemap");
  return urls;
}

export function lyonStahlPropertyUrls(propertyXml: string): string[] {
  const locations = sitemapLocations(propertyXml, "urlset", "url", "Lyon Stahl property sitemap");
  const urls = dedupeStrings(
    locations.flatMap((value, index) => {
      if (value === LYON_STAHL_SOURCE_URL) return [];
      const url = lyonStahlUrl(value, "detail");
      if (!url) throw new Error(`Lyon Stahl property sitemap URL ${index} is invalid`);
      return [url];
    })
  );
  if (!urls.length) throw new Error("Lyon Stahl property sitemap has no valid detail URL");
  return urls;
}

function sitemapLocations(
  xml: string,
  rootName: "sitemapindex" | "urlset",
  entryName: "sitemap" | "url",
  label: string
): string[] {
  if (!xml.trim()) throw new Error(`${label} is empty`);
  const $ = cheerio.load(xml, { xmlMode: true });
  const roots = $.root().children().toArray();
  if (
    roots.length !== 1
    || roots[0].type !== "tag"
    || roots[0].name.toLowerCase() !== rootName
  ) {
    throw new Error(`${label} requires one ${rootName} root`);
  }
  const entries = $(roots[0]).children().toArray();
  if (
    entries.length === 0
    || entries.some((entry) => entry.type !== "tag" || entry.name.toLowerCase() !== entryName)
  ) {
    throw new Error(`${label} requires ${entryName} child elements`);
  }
  return entries.map((entry, index) => {
    const locs = $(entry)
      .children()
      .filter((_, child) => child.type === "tag" && child.name.toLowerCase() === "loc")
      .toArray();
    const location = locs.length === 1 ? clean($(locs[0]).text()) : null;
    if (!location) throw new Error(`${label} ${entryName} ${index} requires exactly one loc`);
    return location;
  });
}

export function lyonStahlAssetUrl(value: unknown): string | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const url = new URL(raw, LYON_STAHL_HOST);
    if (
      url.protocol !== "https:"
      || url.username
      || url.password
      || url.port
      || Boolean(url.hash)
      || !lyonStahlAssetQueryIsBenign(url)
    ) {
      return null;
    }
    return url.toString();
  } catch {
    return null;
  }
}

export function assertLyonStahlUniqueProviderIds(
  listings: Array<{ id?: unknown; lyonStahlPostId?: unknown }>
): void {
  const ids = new Set<string>();
  const keys = new Set<string>();
  for (const listing of listings) {
    const id = clean(String(listing?.lyonStahlPostId ?? ""));
    const key = clean(String(listing?.id ?? ""));
    if (!id || !/^[1-9]\d*$/.test(id) || !Number.isSafeInteger(Number(id))) throw new Error("Lyon Stahl emitted a listing without a valid provider ID");
    if (!key) throw new Error("Lyon Stahl emitted a listing without a listing key");
    if (ids.has(id)) throw new Error(`Lyon Stahl emitted duplicate provider ID ${id}`);
    if (keys.has(key)) throw new Error(`Lyon Stahl emitted duplicate listing key ${key}`);
    ids.add(id);
    keys.add(key);
  }
}

export function lyonStahlProviderIdentity(html: string, requestedUrl: string): string | null {
  const requested = lyonStahlUrl(requestedUrl, "detail");
  if (!requested) return null;
  const $ = cheerio.load(html);
  const canonicalRaw =
    clean($("link[rel='canonical']").first().attr("href"))
    ?? clean($("meta[property='og:url']").first().attr("content"));
  const canonical = canonicalRaw ? lyonStahlUrl(canonicalRaw, "detail") : null;
  if (!canonical || !samePage(canonical, requested)) return null;
  const shortlink = clean($("link[rel='shortlink']").first().attr("href"));
  if (!shortlink) return null;
  try {
    const parsed = new URL(shortlink);
    if (
      parsed.origin !== LYON_STAHL_HOST
      || parsed.pathname !== "/"
      || parsed.hash
      || parsed.username
      || parsed.password
      || parsed.port
      || parsed.searchParams.size !== 1
      || parsed.searchParams.getAll("p").length !== 1
    ) {
      return null;
    }
    const rawId = parsed.searchParams.get("p");
    const id = rawId && /^[1-9]\d*$/.test(rawId) ? Number(rawId) : NaN;
    return Number.isSafeInteger(id) ? String(id) : null;
  } catch {
    return null;
  }
}

function ldTypes(value: any): string[] {
  const raw = value?.["@type"];
  return (Array.isArray(raw) ? raw : [raw]).map(String);
}

function metaContent($: cheerio.CheerioAPI, property: string): string | null {
  return clean($(`meta[property="${property}"]`).first().attr("content"));
}

function positiveNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(String(value).replace(/[$,\s]/g, ""));
  return Number.isFinite(number) && number > 0 ? number : null;
}

function finiteNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(String(value).replace(/[,\s]/g, ""));
  return Number.isFinite(number) ? number : null;
}

function firstValue(objects: any[], namePattern: RegExp): string | null {
  for (const object of objects) {
    const values = Array.isArray(object?.additionalProperty)
      ? object.additionalProperty
      : [];
    for (const value of values) {
      const name = clean(value?.name);
      if (name && namePattern.test(name)) return clean(value?.value);
    }
  }
  return null;
}

function offerFromListing(
  listing: any,
  nodes: any[],
  requestedUrl: string,
  canonicalUrl: string | undefined,
  tx: Tx
): { offer: any | null; ownOffers?: any[]; problem?: string } {
  const offers = listing?.offers;
  const original = Array.isArray(offers) ? offers[0] ?? null : offers ?? null;
  const products = nodes.filter((node) => ldTypes(node).includes("Product") && (
    node?.["@id"] === `${requestedUrl}#product`
    || (Array.isArray(node?.offers) ? node.offers : [node?.offers])
      .some((offer: any) => offer?.url === requestedUrl)
  ));
  const fail = (problem: string) => ({ offer: null, problem });
  let selected = original;
  if (products.length) {
    if (
      products.length !== 1
      || nodes.filter((node) => ldTypes(node).includes("RealEstateListing")).length !== 1
      || listing?.url !== requestedUrl
      || canonicalUrl !== requestedUrl
      || products[0]?.["@id"] !== `${requestedUrl}#product`
    ) return fail("ambiguous or mismatched same-page Product Offer identity");
    const productOffers = Array.isArray(products[0].offers)
      ? products[0].offers : [products[0].offers];
    const productOffer = productOffers[0];
    if (
      productOffers.length !== 1
      || !ldTypes(productOffer).includes("Offer")
      || productOffer?.url !== requestedUrl
    ) return fail("ambiguous or mismatched same-page Product Offer");
    if (Object.hasOwn(listing, "offers")) {
      if (Array.isArray(offers) && offers.length !== 1) {
        return fail("ambiguous listing Offers with Product availability");
      }
      const primary = classifyLyonStahlAvailability(original?.availability);
      const secondary = classifyLyonStahlAvailability(productOffer?.availability);
      if (
        primary.disposition === "held"
        || secondary.disposition === "held"
        || primary.availability !== secondary.availability
      ) return fail("blank, unknown or conflicting listing and Product availability");
      selected = original;
    } else {
      selected = productOffer;
    }
  }
  const candidates = Object.hasOwn(listing, "offers")
    ? (Array.isArray(offers) ? offers : [offers]) : [selected];
  if (candidates.some((offer) => offer?.name != null && typeof offer.name !== "string")) {
    return fail("malformed transaction Offer name");
  }
  const named = candidates.some((offer) => clean(offer?.name));
  if (named) {
    const wanted = tx === "sale" ? "for sale" : "for lease";
    const matches = candidates.filter((offer) => clean(offer?.name)?.toLowerCase() === wanted);
    if (matches.length !== 1) return fail("missing or ambiguous requested transaction Offer");
    selected = matches[0];
    if (!ldTypes(selected).includes("Offer") || selected.url !== requestedUrl) {
      return fail("requested transaction Offer identity mismatch");
    }
  } else if (tx !== "sale" || candidates.length !== 1) {
    return fail("missing explicit requested transaction Offer");
  }
  if (["url", "businessFunction"].some((field) =>
    selected?.[field] != null && typeof selected[field] !== "string")) {
    return fail("malformed requested Offer authority");
  }
  if (clean(selected?.businessFunction)) {
    return fail("unverified requested Offer business function");
  }
  if ((clean(selected?.url) && selected.url !== requestedUrl)
      || (selected && Object.hasOwn(selected, "@type") && !ldTypes(selected).includes("Offer"))) {
    return fail("requested Offer identity or type mismatch");
  }
  // Opposite-tenure availability is not the requested Offer's status.
  // Preserve every own-property Offer verbatim for future field mapping.
  const ownOffers = [...(Object.hasOwn(listing, "offers") ? candidates : []), ...products.flatMap((product) =>
    Array.isArray(product.offers) ? product.offers : [product.offers])].filter((offer) =>
    offer && typeof offer === "object"
    && (offer.url == null || (typeof offer.url === "string"
      && (!clean(offer.url) || offer.url === requestedUrl))));
  return { offer: selected, ownOffers };
}

// Source-owned raw Offer preservation after parser and outer collector prune.
export function preserveLyonStahlOffers(listing: any, offers: unknown): any {
  if (Array.isArray(offers) && offers.length) {
    listing.extraFacts ??= {};
    listing.extraFacts.providerOffers = structuredClone(offers);
  }
  return listing;
}

function lyonStahlPropertyNode(nodes: any[], listing: any): any {
  const listingUrl = clean(listing?.url);
  return (
    nodes.find((node) => {
      const types = ldTypes(node);
      return (
        types.some((type) =>
          /ApartmentComplex|Residence|House|SingleFamily|Accommodation|Place/i.test(type)
        )
        && node?.address
        && (!listingUrl || !node?.url || samePage(String(node.url), listingUrl))
      );
    })
    ?? nodes.find((node) => node?.address)
    ?? {}
  );
}

export function parseLyonStahlDetail(
  html: string,
  requestedUrl: string,
  tx: Tx,
  context: LyonStahlParseContext = {}
): LyonStahlParseOutcome {
  const strict = context.strict ?? requireFreshDetails();
  const identity = lyonStahlProviderIdentity(html, requestedUrl);
  if (!identity) return { kind: "rejected", reason: "canonical or WordPress shortlink identity mismatch" };

  const $ = cheerio.load(html);
  const heading = [clean($("title").first().text()), clean($("h1").first().text())]
    .filter(Boolean)
    .join(" ");
  if (
    /\b(?:404|not found|access denied|forbidden|captcha|just a moment|service unavailable)\b/i.test(
      heading
    )
  ) {
    return { kind: "rejected", reason: "challenge or error shell" };
  }

  const nodes = jsonLdObjects(html);
  const listing = nodes.find((node) =>
    ldTypes(node).some((type) => type === "RealEstateListing")
  );
  if (!listing) return { kind: "rejected", reason: "missing RealEstateListing JSON-LD" };
  if (strict && (!clean(listing.url) || !samePage(String(listing.url), requestedUrl))) {
    return { kind: "rejected", reason: "RealEstateListing identity mismatch" };
  }
  const resolved = offerFromListing(listing, nodes, requestedUrl, $("link[rel='canonical']").attr("href"), tx);
  if (resolved.problem) {
    return { kind: "held", availability: null, reason: resolved.problem };
  }
  const offer = resolved.offer;
  const availability = classifyLyonStahlAvailability(offer?.availability);
  if (availability.disposition === "terminal") {
    return {
      kind: "terminal",
      availability: availability.availability ?? "terminal",
      reason: availability.reason,
    };
  }
  if (availability.disposition === "held") {
    return {
      kind: "held",
      availability: availability.availability,
      reason: availability.reason,
    };
  }

  const property = lyonStahlPropertyNode(nodes, listing);
  const address = property?.address && typeof property.address === "object"
    ? property.address
    : listing?.mainEntity?.address ?? {};
  const name =
    clean(listing?.name)
    ?? clean(property?.name)
    ?? metaContent($, "og:title")?.replace(/\s*[-|]\s*Lyon Stahl.*$/i, "").trim()
    ?? null;
  const street = clean(address?.streetAddress);
  if (!name && !street) return { kind: "rejected", reason: "listing has no name or street" };

  const price = positiveNumber(listing?.price) ?? positiveNumber(offer?.price);
  const currentCapText = firstValue(
    [property, listing],
    /^(?!.*(?:projected|stabilized|pro forma))(?:(?:current|in-place)\s+)?cap\s*rate/i
  );
  const capRate = positiveNumber(currentCapText?.match(/([0-9]+(?:\.[0-9]+)?)/)?.[1]);
  const capRatePct = capRate && capRate <= 20 ? capRate : null;
  const yearBuilt =
    positiveNumber(property?.yearBuilt)
    ?? positiveNumber(firstValue([property, listing], /year built/i)?.match(/(\d{4})/)?.[1]);
  const buildingSizeSqft = positiveNumber(property?.floorSize?.value);
  const units =
    positiveNumber(property?.containsPlace?.[0]?.numberOfUnitsTotal)
    ?? positiveNumber(property?.numberOfRooms);
  const photos = dedupeStrings(
    [
      ...(Array.isArray(listing?.image) ? listing.image : [listing?.image]),
      ...(Array.isArray(property?.image) ? property.image : [property?.image]),
      metaContent($, "og:image"),
    ]
      .map(lyonStahlAssetUrl)
      .filter((url): url is string => Boolean(url))
  ).filter((url) => {
    try {
      const parsed = new URL(url, LYON_STAHL_HOST);
      return (
        parsed.hostname.toLowerCase().replace(/^www\./, "") === "lyonstahl.com"
        && /\/wp-content\/uploads\//i.test(parsed.pathname)
        && !LYON_STAHL_NON_PHOTO.test(parsed.pathname)
      );
    } catch {
      return false;
    }
  });
  const agents = [
    ...(Array.isArray(listing?.agent) ? listing.agent : listing?.agent ? [listing.agent] : []),
    ...nodes.filter((node) =>
      ldTypes(node).some((type) => type === "Person" || type === "RealEstateAgent")
    ),
  ];
  const brokerIds = agents
    .map((agent) =>
      brokerRef({
        name: clean(agent?.name),
        email: clean(agent?.email),
        phone: clean(agent?.telephone),
        avatarUrl: lyonStahlAssetUrl(
          typeof agent?.image === "string" ? agent.image : agent?.image?.url
        ),
        company: "Lyon Stahl",
      })
    )
    .filter((value): value is number => value !== null);

  const row = prune({
    id: lyonStahlListingId(requestedUrl),
    lyonStahlPostId: identity,
    inventoryObservedAt: context.inventoryObservedAt,
    detailObservedAt: context.detailObservedAt,
    freshnessProvenance:
      context.inventoryObservedAt && context.detailObservedAt
        ? {
            detailScope: "detail_page",
            generationId: refreshGenerationId(),
            method: "lyon_stahl_wordpress_detail",
            cacheDisposition: "live",
            identityMethod: "wordpress_shortlink_id",
          }
        : undefined,
    name,
    transactionType: tx === "sale" ? "Sale" : "Lease",
    assetType:
      clean(property?.accommodationCategory)
      ?? (ldTypes(property).some((type) => /Apartment|Residence/i.test(type))
        ? "Multifamily"
        : null),
    description: clean(listing?.description) ?? clean(property?.description) ?? metaContent($, "og:description"),
    street,
    city: clean(address?.addressLocality),
    state: clean(address?.addressRegion),
    postalCode: clean(address?.postalCode),
    country: clean(address?.addressCountry) ?? "US",
    latitude: finiteNumber(property?.geo?.latitude),
    longitude: finiteNumber(property?.geo?.longitude),
    salePriceUsd: tx === "sale" ? price : null,
    salePriceText: tx === "sale" && price ? `$${price.toLocaleString("en-US")}` : null,
    capRatePct,
    buildingSizeSqft,
    yearBuilt,
    units,
    brokerIds: [...new Set(brokerIds)],
    photos,
    statusBadge: availability.availability,
    extraFacts: { providerAvailability: availability.availability },
    url: lyonStahlUrl(requestedUrl, "detail"),
    canonicalUrl: lyonStahlUrl(requestedUrl, "detail"),
    lastUpdated: metaContent($, "og:updated_time"),
  });
  preserveLyonStahlOffers(row, resolved.ownOffers);
  return {
    kind: "accepted",
    listing: row,
    availability: availability.availability ?? "instock",
  };
}

type FetchKind = "html" | "xml" | "search" | "sample_detail";

export class LyonStahlRetryableFetchError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "LyonStahlRetryableFetchError";
  }
}

function lyonStahlIsTransientTransportFailure(error: unknown, timedOut: boolean): boolean {
  if (timedOut) return true;
  if (error instanceof DOMException && error.name === "TimeoutError") return true;
  if (!(error instanceof TypeError)) return false;
  const cause = (error as TypeError & { cause?: unknown }).cause;
  if (typeof cause !== "object" || cause === null || !("code" in cause)) return false;
  const code = (cause as { code?: unknown }).code;
  return typeof code === "string" && LYON_STAHL_RETRYABLE_NATIVE_CODES.has(code);
}

/** A failed or stalled cancel must never authorize another request. */
async function lyonStahlCancelBody(
  body: { cancel(): Promise<unknown> } | null,
  timeoutMs = 1_000
): Promise<boolean> {
  return cancelResponseBody(body, Math.min(timeoutMs, 1_000));
}

/** One invocation's physical request starts, including redirects and retries. */
const lyonPacedTransports = new WeakSet<FetchLike>();
export function isLyonStahlPacedFetch(fetchImpl: FetchLike): boolean {
  return lyonPacedTransports.has(fetchImpl);
}
export function lyonStahlPacedFetch(fetchImpl: FetchLike = fetch): FetchLike {
  let lastStartedAt: number | null = null;
  let queue: Promise<void> = Promise.resolve();
  const paced: FetchLike = (input, init) => {
    const start = queue.then(async () => {
      const signal = init?.signal;
      signal?.throwIfAborted();
      const waitMs = lastStartedAt === null
        ? 0 : Math.max(0, LYON_STAHL_REQUEST_INTERVAL_MS - (performance.now() - lastStartedAt));
      if (waitMs) {
        await new Promise<void>((resolve, reject) => {
          const onAbort = () => {
            clearTimeout(timer);
            reject(signal?.reason);
          };
          const timer = setTimeout(() => {
            signal?.removeEventListener("abort", onAbort);
            resolve();
          }, waitMs);
          signal?.addEventListener("abort", onAbort, { once: true });
        });
      }
      signal?.throwIfAborted();
      lastStartedAt = performance.now();
      // Release the start queue without waiting for headers or the response body.
      return { response: fetchImpl(input, init) };
    });
    queue = start.then(() => undefined, () => undefined);
    return start.then(({ response }) => response);
  };
  lyonPacedTransports.add(paced);
  return paced;
}

async function lyonStahlBoundedResponseText(
  response: Response,
  maxBytes: number,
  timeoutMs: number,
  controller: AbortController,
  deadlineAt: number,
  terminalOnUnsettled = false
): Promise<string> {
  const declaredLength = Number(response.headers.get("content-length"));
  if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
    if (!await lyonStahlCancelBody(response.body, timeoutMs) && terminalOnUnsettled) {
      throw new NativeEvidenceTerminalError("Lyon Stahl oversized evidence response body did not settle");
    }
    throw new Error(`Lyon Stahl response exceeds ${maxBytes} bytes`);
  }
  if (!response.body) return "";
  const reader = response.body.getReader();
  try {
    return await readBoundedUtf8(reader, { maxBytes, signal: controller.signal, deadlineAt });
  } catch (error) {
    // A deterministic size refusal remains terminal even if cleanup aborts.
    if (error instanceof ResponseBodyLimitError) {
      if (!await lyonStahlCancelBody(reader, timeoutMs)) {
        const message = "Lyon Stahl response body did not settle after exceeding its size limit";
        throw terminalOnUnsettled ? new NativeEvidenceTerminalError(message, { cause: error }) : new Error(message, { cause: error });
      }
      throw new Error(`Lyon Stahl response exceeds ${maxBytes} bytes`, { cause: error });
    }
    const timedOut = error instanceof ResponseBodyDeadlineError || controller.signal.aborted;
    const cause = timedOut
      ? new Error(`Lyon Stahl response body timed out after ${timeoutMs}ms`, { cause: error }) : error;
    if (error instanceof ResponseBodyDeadlineError) controller.abort(cause);
    if (!await settleResponseBodyRead(reader, error, Math.min(timeoutMs, 1_000))) {
      const message = timedOut ? `Lyon Stahl response body timed out after ${timeoutMs}ms and did not cancel`
        : "Lyon Stahl response body read failed and did not cancel";
      throw terminalOnUnsettled ? new NativeEvidenceTerminalError(message, { cause }) : new Error(message, { cause });
    }
    if (!lyonStahlIsTransientTransportFailure(error, timedOut)) throw cause;
    throw new LyonStahlRetryableFetchError(timedOut
      ? `Lyon Stahl response body timed out after ${timeoutMs}ms`
      : "Lyon Stahl response body read failed", { cause });
  } finally {
    try { reader.releaseLock(); } catch { /* preserve the primary outcome */ }
  }
}

export async function lyonStahlFetchText(
  url: string,
  kind: FetchKind,
  fetchImpl: FetchLike = fetch,
  timeoutMs = LYON_STAHL_FETCH_TIMEOUT_MS,
  maxBytes = LYON_STAHL_MAX_RESPONSE_BYTES,
  attempts = 3
): Promise<string> {
  const search = kind === "search";
  const detail = kind === "html" || kind === "sample_detail";
  const boundedEvidence = search || kind === "sample_detail";
  let lastError: unknown = null;
  for (let attempt = 1; attempt <= attempts; attempt++) {
    const deadlineAt = performance.now() + timeoutMs;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let retry = false;
    try {
      let current = url;
      for (let redirect = 0; redirect <= 3; redirect++) {
        const allowed = search
          ? (Object.values(LYON_SEARCH_URLS).includes(current as typeof LYON_SEARCH_URLS[keyof typeof LYON_SEARCH_URLS]) ? current : null)
          : lyonStahlUrl(current, detail ? "detail" : "sitemap");
        if (!allowed) throw new Error(`Lyon Stahl refused unsafe ${kind} URL`);
        const strict = requireFreshDetails();
        let response: Response;
        try {
          const request: RequestInit = {
            redirect: "manual",
            signal: controller.signal,
            headers: {
              "User-Agent": "Mozilla/5.0 CRE collector",
              Accept: detail ? "text/html,application/xhtml+xml" : search ? "application/json" : "application/xml,text/xml,text/plain",
              ...(strict ? { "Cache-Control": "no-cache" } : {}),
            },
            ...(strict ? { cache: "no-store" as const } : {}),
          };
          response = boundedEvidence
            ? await lyonSearchHeaders(fetchImpl, allowed, request, controller.signal)
            : await fetchImpl(allowed, request);
        } catch (error) {
          if (error instanceof NativeEvidenceTerminalError || error instanceof LyonSearchAccessError) throw error;
          if (lyonStahlIsTransientTransportFailure(error, controller.signal.aborted)) {
            const message = error instanceof Error ? error.message : String(error);
            throw new LyonStahlRetryableFetchError(`Lyon Stahl fetch failed: ${message}`, { cause: error });
          }
          throw error;
        }
        if (boundedEvidence && (response.headers.get("cf-mitigated") === "challenge" || response.headers.has("retry-after"))) {
          if (!await lyonStahlCancelBody(response.body, timeoutMs)) {
            throw new NativeEvidenceTerminalError("Lyon Stahl access response body did not settle");
          }
          throw new LyonSearchAccessError(`Lyon Stahl evidence HTTP ${response.status} access stopped`, response.status);
        }
        if (response.status >= 300 && response.status < 400) {
          if (boundedEvidence) {
            if (!await lyonStahlCancelBody(response.body, timeoutMs)) throw new NativeEvidenceTerminalError("Lyon Stahl evidence redirect body did not settle");
            throw new LyonSearchAccessError("Lyon Stahl evidence redirect refused", response.status);
          }
          const location = response.headers.get("location");
          if (!location) {
            await lyonStahlCancelBody(response.body, timeoutMs);
            throw new Error(`Lyon Stahl redirect ${response.status} lacks Location`);
          }
          let next: string;
          try {
            next = new URL(location, allowed).toString();
          } catch {
            await lyonStahlCancelBody(response.body, timeoutMs);
            throw new Error(`Lyon Stahl redirect ${response.status} has invalid Location`);
          }
          if (!lyonStahlUrl(next, detail ? "detail" : "sitemap")) {
            await lyonStahlCancelBody(response.body, timeoutMs);
            throw new Error(`Lyon Stahl refused unsafe ${kind} URL`);
          }
          if (!await lyonStahlCancelBody(response.body, timeoutMs)) {
            throw new Error("Lyon Stahl redirect body did not settle before the next request");
          }
          current = next;
          continue;
        }
        if (!response.ok) {
          const status = response.status;
          const hasRetryAfter = response.headers.has("retry-after");
          const cancelled = await lyonStahlCancelBody(response.body, timeoutMs);
          if (!cancelled) {
            const message = `Lyon Stahl HTTP ${status} response body did not settle`;
            throw boundedEvidence ? new NativeEvidenceTerminalError(message) : new Error(message);
          }
          if (boundedEvidence && ([401, 403, 429].includes(status) || hasRetryAfter)) throw new LyonSearchAccessError(`Lyon Stahl evidence HTTP ${status}`, status);
          if (boundedEvidence) throw new LyonSearchHttpError(status);
          if ([429, 500, 502, 503, 504].includes(status) && !hasRetryAfter) {
            throw new LyonStahlRetryableFetchError(`Lyon Stahl HTTP ${status}`);
          }
          throw new Error(`Lyon Stahl HTTP ${status}`);
        }
        const contentType = response.headers.get("content-type")?.toLowerCase() ?? "";
        if (search && !/^application\/json(?:\s*;|$)/.test(contentType)) {
          if (!await lyonStahlCancelBody(response.body, timeoutMs)) throw new NativeEvidenceTerminalError("Lyon Stahl search response body did not settle");
          throw new LyonSearchAccessError("Lyon Stahl search response is not JSON", response.status);
        }
        const pdf = contentType.includes("application/pdf");
        const nonHtmlDetail = detail && contentType && !contentType.includes("text/html")
          && !contentType.includes("application/xhtml+xml");
        if (pdf || nonHtmlDetail) {
          if (!await lyonStahlCancelBody(response.body, timeoutMs) && boundedEvidence) {
            throw new NativeEvidenceTerminalError("Lyon Stahl unexpected evidence body did not settle");
          }
          throw new Error(pdf ? "Lyon Stahl refused PDF response" : `Lyon Stahl detail returned ${contentType}`);
        }
        const body = await lyonStahlBoundedResponseText(response, maxBytes, timeoutMs, controller, deadlineAt, boundedEvidence);
        if (!body.trim()) throw new Error(`Lyon Stahl returned empty ${kind}`);
        return body;
      }
      throw new Error("Lyon Stahl exceeded redirect cap");
    } catch (error) {
      lastError = error;
      retry = error instanceof LyonStahlRetryableFetchError;
    } finally {
      clearTimeout(timer);
    }
    if (!retry || attempt >= attempts) break;
    await new Promise((resolve) => setTimeout(resolve, 250 * attempt));
  }
  throw lastError;
}

export async function srcLyonStahl(
  tx: Tx,
  max: number,
  _monitor: boolean,
  invocationFetch?: FetchLike
): Promise<SourceResult> {
  if (tx === "lease") {
    return {
      company: "Lyon Stahl",
      sourceUrl: LYON_STAHL_SOURCE_URL,
      method: "Complete current lease acquisition not implemented",
      totalAvailable: null,
      listings: [],
      truncated: true,
      note: "Complete current lease acquisition is not implemented; explicit lease detail parsing does not prove inventory coverage (AGENTIC-4308).",
    };
  }

  const pacedFetch = invocationFetch ?? lyonStahlPacedFetch();
  if (!isLyonStahlPacedFetch(pacedFetch)) throw new Error("Lyon source requires an invocation-owned paced fetch");
  const indexXml = await lyonStahlFetchText(LYON_STAHL_SITEMAP_URL, "xml", pacedFetch);
  const propertySitemaps = lyonStahlPropertySitemaps(indexXml);
  if (!propertySitemaps.length) {
    throw new Error("Lyon Stahl: sitemap index has no same-host properties-sitemapN.xml");
  }
  const propertyXml = await pmap(
    propertySitemaps,
    Math.min(propertySitemaps.length, 2),
    (url) => lyonStahlFetchText(url, "xml", pacedFetch)
  );
  const propertySnapshots = propertyXml.map((xml, index) => {
    try {
      return lyonStahlPropertyUrls(xml);
    } catch (error) {
      throw new Error(`Lyon Stahl property sitemap ${propertySitemaps[index]} is invalid: ${String(error)}`);
    }
  });
  const urls = dedupeStrings(propertySnapshots.flat());

  const inventoryObservedAt = observationNow();
  const take = Number.isFinite(max) ? urls.slice(0, Math.max(0, max)) : urls;
  const outcomes = await pmap(take, LYON_STAHL_DETAIL_CONCURRENCY, async (url): Promise<LyonStahlDetailOutcome> => {
    let html: string;
    try {
      html = await lyonStahlFetchText(url, "html", pacedFetch);
    } catch (error) {
      console.error(`  lyon-stahl/${tx}: ${url} failed: ${error}`);
      return { kind: "fetch_failed", reason: String(error) } as LyonStahlDetailOutcome;
    }
    const detailObservedAt = observationNow();
    let outcome: LyonStahlParseOutcome;
    try {
      outcome = parseLyonStahlDetail(html, url, tx, { inventoryObservedAt, detailObservedAt });
    } catch (error) {
      console.error(`  lyon-stahl/${tx}: ${url} failed: ${error}`);
      outcome = { kind: "rejected", reason: String(error) };
    }
    if (outcome.kind !== "held" && outcome.kind !== "rejected") return outcome;
    let shell: boolean;
    try { shell = isSourceChallengeShell(html); } catch { return outcome; }
    if (shell) return outcome;
    let pageContext: unknown;
    let pageContextStatus: "observed" | "failed" = "observed";
    try { pageContext = captureSourcePageContext(html, { sourceUrl: url, detailObservedAt }); }
    catch { pageContextStatus = "failed"; }
    return { ...outcome, retainedObservation: {
      event: "lyon_stahl_unqualified_observation", schema: "lyon-stahl-unqualified-observation-v1",
      sourceUrl: url, requestedTransaction: tx, inventoryObservedAt, detailObservedAt,
      disposition: outcome.kind, reason: outcome.reason,
      ...(outcome.kind === "held" ? { normalizedAvailability: outcome.availability } : {}),
      pageContextStatus, ...(pageContextStatus === "observed" ? { pageContext } : {}),
    } } as LyonStahlDetailOutcome;
  });
  const listings = outcomes
    .filter((outcome): outcome is Extract<LyonStahlParseOutcome, { kind: "accepted" }> => outcome.kind === "accepted")
    .map((outcome) => outcome.listing);
  const retainedObservations = outcomes.flatMap((outcome) =>
    outcome.retainedObservation === undefined ? [] : [outcome.retainedObservation]
  );
  try {
    assertLyonStahlUniqueProviderIds(listings);
  } catch (error) {
    if (!(error instanceof Error)) throw error;
    throw new RetainedSourceError(error, [
      ...retainedObservations,
      ...outcomes.filter((outcome): outcome is Extract<LyonStahlParseOutcome, { kind: "accepted" }> => outcome.kind === "accepted")
        .map((outcome) => ({
          event: "lyon_stahl_identity_conflict_observation", schema: "lyon-stahl-identity-conflict-observation-v1",
          reason: "source_identity_validation_failed", availability: outcome.availability, observation: outcome.listing,
        })),
    ]);
  }
  const held = outcomes.filter((outcome) => outcome.kind === "held").length;
  const terminal = outcomes.filter((outcome) => outcome.kind === "terminal").length;
  const rejected = outcomes.filter((outcome) => outcome.kind === "rejected").length;
  const fetchFailures = outcomes.filter((outcome) => outcome.kind === "fetch_failed").length;
  const finiteCap = take.length !== urls.length;
  const truncated = finiteCap || held > 0 || rejected > 0 || fetchFailures > 0;
  const notes = [
    finiteCap ? `Selected ${take.length}/${urls.length} property sitemap URL(s)` : null,
    held ? `${held} detail page(s) held for unknown availability` : null,
    terminal ? `${terminal} terminal detail page(s) excluded` : null,
    rejected ? `${rejected} detail page(s) failed identity or structure validation` : null,
    fetchFailures ? `${fetchFailures} detail page(s) failed acquisition` : null,
  ].filter((value): value is string => Boolean(value));

  return {
    company: "Lyon Stahl",
    sourceUrl: LYON_STAHL_SOURCE_URL,
    method:
      "WordPress properties-sitemapN.xml enumeration to same-host HTML details; stable shortlink identity plus RealEstateListing JSON-LD; explicit Offer.availability admission",
    totalAvailable: urls.length,
    listings,
    retainedObservations,
    truncated,
    note: notes.length ? notes.join("; ") : undefined,
  };
}
