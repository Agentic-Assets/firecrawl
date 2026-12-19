import {
  cancelResponseBody,
  readBoundedBytes,
  ResponseBodyDeadlineError,
  ResponseBodyLimitError,
  settleResponseBodyRead,
} from "../lib/response-body.js";
import { isProviderAccessWall, ProviderDeferred, ProviderCleanupUnknown } from "../lib/provider-outcome.js";
import {
  recordDirectProviderAttemptStarted, recordDirectProviderAttemptCompleted,
  recordDirectProviderPacingWaitStarted, recordDirectProviderPacingWaitCompleted,
} from "../lib/performance.js";
import { providerRetryDelayMs } from "../lib/provider-delay.js";
import { observationNow } from "../lib/observation-clock.js";
import { RetainedSourceError } from "../lib/source-observations.js";
import * as cheerio from "cheerio";
import { CONCURRENCY, FOUNDRY_REQUEST_INTERVAL_MS } from "../lib/config.js";
import { refreshGenerationId, requireFreshDetails } from "../lib/freshness.js";
import { dedupeStrings, jsonLdObjects } from "../lib/html.js";
import { clean, pmap, prune } from "../lib/util.js";
import type { SourceResult, Tx } from "../types.js";
import {
  foundryPropertySitemaps,
  foundryPropertyEntries,
  foundryPropertyNotes,
  foundryProviderIdentity,
  foundryListingId,
  foundryUrl,
  FOUNDRY_HOST,
  FOUNDRY_SITEMAP_URL,
  samePage,
} from "./pure/foundry-identity.js";
import {
  classifyFoundryStatus,
  explicitFoundryTenures,
  foundryAvailableOffer,
  foundryTitleTenure,
  type FoundryStatusDecision,
} from "./pure/foundry-status.js";
import { facetTenures, isFoundryFacetUrl, readFoundryFacets, type FoundryFacet } from "./pure/foundry-facets.js";
import { captureFoundryPageContext } from "./pure/foundry-observation.js";
import { isSourceChallengeShell } from "../lib/source-page-context/index.js";

export const FOUNDRY_SOURCE_URL = `${FOUNDRY_HOST}/properties/`;
export const FOUNDRY_FETCH_TIMEOUT_MS = 60_000;
export const FOUNDRY_MAX_RESPONSE_BYTES = 32 * 1024 * 1024;

const FOUNDRY_DETAIL_CONCURRENCY = Math.min(CONCURRENCY, 2);
const FOUNDRY_NON_PHOTO = /avatar|headshot|logo|favicon|placeholder|sprite|cropped-/i;
const FOUNDRY_ASSET_QUERY_KEYS = new Set(["ver", "w"]);
export {
  foundryPropertySitemaps,
  foundryPropertyUrls,
  foundryProviderIdentity,
  foundryListingId,
  FOUNDRY_HOST,
  FOUNDRY_SITEMAP_URL,
} from "./pure/foundry-identity.js";
export { classifyFoundryStatus, type FoundryStatusDecision } from "./pure/foundry-status.js";

export type FoundryParseContext = {
  inventoryObservedAt?: string;
  detailObservedAt?: string;
  strict?: boolean;
  facets?: ReadonlyMap<string, FoundryFacet | null>;
};

type FoundryHeldObservation = {
  id: string;
  foundryPostId: string;
  url: string;
  propertyNotes: string[];
  status: string | null;
  reason: string;
  requestedTransaction: Tx;
  inventoryObservedAt?: string;
  detailObservedAt?: string;
};

export type FoundryParseOutcome =
  | { kind: "accepted"; listing: any; status: string }
  | { kind: "terminal"; status: string; reason: string }
  | { kind: "other_tenure"; status: string; reason: string }
  | { kind: "held"; status: string | null; reason: string; observation: FoundryHeldObservation; pageContext?: ReturnType<typeof captureFoundryPageContext> }
  | { kind: "rejected"; reason: string; pageContext?: ReturnType<typeof captureFoundryPageContext> };

type FetchLike = (
  input: string | URL | Request,
  init?: RequestInit
) => Promise<Response>;

function foundryAssetQueryIsBenign(url: URL): boolean {
  const seen = new Set<string>();
  for (const [key, value] of url.searchParams) {
    if (!FOUNDRY_ASSET_QUERY_KEYS.has(key) || seen.has(key)) return false;
    seen.add(key);
    if (key === "w" && !/^[1-9]\d{0,4}$/.test(value)) return false;
    if (key === "ver" && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(value)) return false;
  }
  return true;
}


export function foundryAssetUrl(value: unknown): string | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const url = new URL(raw, FOUNDRY_HOST);
    if (
      url.protocol !== "https:"
      || url.username
      || url.password
      || url.port
      || Boolean(url.hash)
      || !foundryAssetQueryIsBenign(url)
    ) {
      return null;
    }
    return url.toString();
  } catch {
    return null;
  }
}

export function assertFoundryUniqueProviderIds(
  listings: Array<{ id?: unknown; foundryPostId?: unknown }>
): void {
  const ids = new Set<string>();
  const keys = new Set<string>();
  for (const listing of listings) {
    const id = clean(String(listing?.foundryPostId ?? ""));
    const key = clean(String(listing?.id ?? ""));
    if (!id || !/^[1-9]\d*$/.test(id) || !Number.isSafeInteger(Number(id))) throw new Error("Foundry emitted a listing without a valid provider ID");
    if (!key) throw new Error("Foundry emitted a listing without a listing key");
    if (ids.has(id)) throw new Error(`Foundry emitted duplicate provider ID ${id}`);
    if (keys.has(key)) throw new Error(`Foundry emitted duplicate listing key ${key}`);
    ids.add(id);
    keys.add(key);
  }
}

function ldTypes(value: any): string[] {
  const raw = value?.["@type"];
  return (Array.isArray(raw) ? raw : [raw]).map(String);
}

function metaContent($: cheerio.CheerioAPI, property: string): string | null {
  return clean($(`meta[property="${property}"]`).first().attr("content"));
}

function numeric(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(String(value).replace(/[$,\s]/g, ""));
  return Number.isFinite(number) && number > 0 ? number : null;
}

function foundryAddress(raw: any): {
  street: string | null;
  city: string | null;
  state: string | null;
  postalCode: string | null;
  country: string | null;
} {
  const out = {
    street: clean(raw?.streetAddress),
    city: clean(raw?.addressLocality),
    state: clean(raw?.addressRegion),
    postalCode: clean(raw?.postalCode),
    country: clean(raw?.addressCountry),
  };
  if (!out.street) return out;

  const parts = out.street.split(",").map((part) => part.trim()).filter(Boolean);
  if (parts.length >= 3 && !out.city) {
    out.street = parts.shift() ?? out.street;
    out.city = parts.shift() ?? null;
    const region = parts.shift() ?? "";
    const match = region.match(/^([A-Z]{2}|[A-Za-z ]+?)(?:\s+(\d{5}(?:-\d{4})?))?$/);
    out.state = out.state ?? clean(match?.[1]);
    out.postalCode = out.postalCode ?? clean(match?.[2]);
  }
  if (!out.postalCode) {
    out.postalCode = clean(out.street.match(/\b(\d{5}(?:-\d{4})?)\b/)?.[1]);
  }
  return out;
}

function foundryFactMap($: cheerio.CheerioAPI): Map<string, string> {
  const facts = new Map<string, string>();
  $("tr").each((_, row) => {
    const label = clean($(row).find("th").first().text())?.replace(/:$/, "");
    const value = clean($(row).find("td").first().text());
    if (label && value && !facts.has(label.toLowerCase())) {
      facts.set(label.toLowerCase(), value);
    }
  });
  return facts;
}

function fact(facts: Map<string, string>, pattern: RegExp): string | null {
  for (const [label, value] of facts) {
    if (pattern.test(label)) return value;
  }
  return null;
}

function foundryStatusFromNotes(notes: string[]): FoundryStatusDecision {
  return classifyFoundryStatus(notes[0] ?? null);
}

function foundryVisibleText($: cheerio.CheerioAPI, node: cheerio.Cheerio<any>): string | null {
  const concealed = (element: cheerio.Cheerio<any>) => {
    const style = element.attr("style")?.replace(/\/\*[\s\S]*?\*\//g, "") ?? "";
    return element.is("[hidden], [inert], template, script, style, noscript")
      || element.attr("aria-hidden")?.trim().toLowerCase() === "true"
      || /(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b/i.test(style);
  };
  if (node.parents().addBack().toArray().some(element => concealed($(element)))) return null;
  const visible = node.clone();
  visible.find("*").filter((_, element) => concealed($(element))).remove();
  return clean(visible.text());
}

function foundryBannerOffer($: cheerio.CheerioAPI, heading: string) {
  const hero = $(".hero--property");
  const notes = hero.find("ul.property-notes");
  if (hero.length !== 1 || notes.length !== 1 || $(".property-notes").length !== 1
    || foundryVisibleText($, hero.find("h1")) !== heading) return null;
  const items = notes.children("li").toArray().map(element => foundryVisibleText($, $(element)));
  if (classifyFoundryStatus(items[0] ?? null).status !== "available") return null;
  return foundryAvailableOffer(heading, items.filter((text): text is string => Boolean(text)));
}

export function parseFoundryCommercialDetail(
  html: string,
  requestedUrl: string,
  tx: Tx,
  context: FoundryParseContext = {}
): FoundryParseOutcome {
  return parseFoundryPage(html, requestedUrl, [tx], context)(tx);
}

// Use the projector immediately. No HTML, Cheerio tree or callback survives the worker.
function parseFoundryPage(
  html: string, requestedUrl: string, transactions: readonly Tx[], context: FoundryParseContext,
): (tx: Tx) => FoundryParseOutcome {
  const strict = context.strict ?? requireFreshDetails();
  const $ = cheerio.load(html);
  const identity = foundryProviderIdentity($, requestedUrl);
  let captured: ReturnType<typeof captureFoundryPageContext> | undefined;
  const pageContext = () => captured ??= captureFoundryPageContext(html, requestedUrl, context.detailObservedAt);
  const headings = $("h1");
  const heading = clean(headings.first().text());
  const visibleHeading = [clean($("title").first().text()), heading].filter(Boolean).join(" ");
  const shell =
    /\b(?:404|not found|access denied|forbidden|captcha|just a moment|service unavailable)\b/i.test(
      visibleHeading
    );
  const observationShell = isSourceChallengeShell($);
  if (!identity) return () => ({ kind: "rejected", reason: "canonical or WordPress shortlink identity mismatch",
    ...(!observationShell && foundryUrl(requestedUrl, "detail")
      ? { pageContext: pageContext() } : {}) });
  if (shell) {
    return () => ({ kind: "rejected", reason: "challenge or error shell" });
  }

  const nodes = jsonLdObjects($);
  const listingNodes = nodes.filter((node) => ldTypes(node).includes("RealEstateListing"));
  const listing = listingNodes[0];
  const listingUrl = clean(listing?.url);
  if (strict && (!listingUrl || !samePage(listingUrl, requestedUrl))) {
    return () => ({ kind: "rejected", reason: "RealEstateListing identity mismatch",
      ...(!observationShell ? { pageContext: pageContext() } : {}) });
  }
  const notes = foundryPropertyNotes($);
  const status = foundryStatusFromNotes(notes);
  const heldOutcome = (reason: string) => (tx: Tx): FoundryParseOutcome => ({
    kind: "held",
    status: status.status,
    reason,
    ...(!observationShell ? { pageContext: pageContext() } : {}),
    observation: {
      id: foundryListingId(requestedUrl),
      foundryPostId: identity,
      url: requestedUrl,
      propertyNotes: [...notes],
      status: status.status,
      reason,
      requestedTransaction: tx,
      ...(context.inventoryObservedAt !== undefined ? { inventoryObservedAt: context.inventoryObservedAt } : {}),
      ...(context.detailObservedAt !== undefined ? { detailObservedAt: context.detailObservedAt } : {}),
    },
  });
  if (status.disposition === "terminal") {
    return () => ({
      kind: "terminal",
      status: status.status ?? "terminal",
      reason: status.reason,
    });
  }
  if (status.disposition === "held") {
    return heldOutcome(status.reason);
  }
  const entity = listing?.mainEntity ?? {};
  const address = foundryAddress(entity?.address);
  const noteTenures = status.tenures.length ? status.tenures : explicitFoundryTenures(notes);
  const available = !noteTenures.length && status.status === "available"
    && heading && headings.length === 1 && clean(listing?.name) === heading
    && listingNodes.length === 1 && listingUrl && foundryUrl(listingUrl, "detail")
    && samePage(listingUrl, requestedUrl);
  const titleTenure = available ? foundryTitleTenure(heading, notes, address) : null;
  const availableFallback = available && !titleTenure && !observationShell && $("body").hasClass("postid-" + identity);
  const availableOffer = availableFallback ? foundryBannerOffer($, heading) : null;
  const indexedFacet = availableFallback ? context.facets?.get(identity) : undefined;
  const confirmedOffer = availableOffer && (indexedFacet === undefined
    || (indexedFacet && facetTenures(indexedFacet).join() === availableOffer.tenures.join())) ? availableOffer : null;
  // A filter supplies tenure only. Fully leased properties also appear on the map.
  const facet = indexedFacet && !availableOffer
    && !/\b(?:sale|lease|sublease|sold|leased|closed|withdrawn|pending|contract|unavailable|off.market|not.available)\b/i.test([heading, ...notes].join(" "))
    ? indexedFacet : null;
  const tenures = facet ? facetTenures(facet) : titleTenure ? [titleTenure] : confirmedOffer?.tenures ?? noteTenures;
  if (!tenures.length) {
    return heldOutcome(`${status.reason}; no explicit sale or lease tenure found`);
  }
  const otherTenure = (tx: Tx): FoundryParseOutcome => ({
    kind: "other_tenure",
    status: status.status ?? "active",
    reason: `explicit Foundry status does not include ${tx}`,
  });
  if (!transactions.some(tx => tenures.includes(tx))) return otherTenure;

  const name = clean(listing?.name) ?? metaContent($, "og:title") ?? heading;
  if (!name) return tx => !tenures.includes(tx) ? otherTenure(tx) : {
    kind: "rejected", reason: "property page has no listing name",
    ...(!observationShell ? { pageContext: pageContext() } : {}),
  };
  const facts = foundryFactMap($);
  const priceText = fact(facts, /^(?:asking |sale |list )?price$/i);
  const floorSize = numeric(entity?.floorSize?.value);
  const availableText = fact(facts, /space available|available (?:sf|space)|building size/i);
  const buildingSizeSqft = floorSize ?? numeric(availableText);
  const lat = numeric(entity?.geo?.latitude);
  const lngRaw = entity?.geo?.longitude;
  const lng = lngRaw !== null && lngRaw !== undefined && Number.isFinite(Number(lngRaw))
    ? Number(lngRaw)
    : null;
  const assetType =
    clean(entity?.additionalType)
    ?? notes.find((note) => note.includes("/") && !/for sale|for lease/i.test(note))
    ?? null;
  const brochures = dedupeStrings(
    $("a.brochure-download-button[href], a.property-pdf[href]")
      .map((_, element) => {
        const href = clean($(element).attr("href"));
        if (!href) return null;
        const url = foundryAssetUrl(href);
        return url && /\.pdf$/i.test(new URL(url).pathname) ? url : null;
      })
      .get()
  ).map((url) => ({ name: "Property Brochure", url }));
  const photos = dedupeStrings(
    [
      ...(Array.isArray(listing?.image) ? listing.image : [listing?.image]),
      metaContent($, "og:image"),
      ...$(".slider--property img[src]")
        .map((_, element) => clean($(element).attr("src")))
        .get(),
    ]
      .map(foundryAssetUrl)
      .filter((url): url is string => Boolean(url))
  ).filter((url) => {
    try {
      const parsed = new URL(url, FOUNDRY_HOST);
      return (
        parsed.hostname.toLowerCase().replace(/^www\./, "") === "foundrycommercial.com"
        && /\/wp-content\//i.test(parsed.pathname)
        && !FOUNDRY_NON_PHOTO.test(parsed.pathname)
      );
    } catch {
      return false;
    }
  });

  const common = {
    id: foundryListingId(requestedUrl),
    foundryPostId: identity,
    inventoryObservedAt: context.inventoryObservedAt,
    detailObservedAt: context.detailObservedAt,
    freshnessProvenance:
      context.inventoryObservedAt && context.detailObservedAt
        ? {
            detailScope: "detail_page",
            generationId: refreshGenerationId(),
            method: "foundry_wordpress_detail",
            cacheDisposition: "live",
            identityMethod: "wordpress_shortlink_id",
          }
        : undefined,
    name,
    assetType,
    description: clean(listing?.description) ?? clean($(".property-description").first().text()),
    street: address.street,
    city: address.city,
    state: address.state,
    postalCode: address.postalCode,
    country: address.country ?? "US",
    latitude: lat,
    longitude: lng,
    sizeText: availableText,
    buildingSizeSqft,
    statusBadge: status.status,
    extraFacts: {
      providerStatus: status.status,
      providerTenureSource: facet ? "property_filter" : titleTenure ? "property_title" : confirmedOffer?.source,
      ...(facet ? { providerTenureEvidence: facet, propertyNotes: notes } : {}),
      ...(confirmedOffer ? { providerTenureText: confirmedOffer.text, propertyNotes: notes } : {}),
    },
    brochures,
    photos,
    url: foundryUrl(requestedUrl, "detail"),
    canonicalUrl: foundryUrl(requestedUrl, "detail"),
    lastUpdated: metaContent($, "article:modified_time"),
    brokerIds: [],
  };
  return tx => !tenures.includes(tx) ? otherTenure(tx) : {
    kind: "accepted",
    status: status.status ?? "active",
    listing: prune({
      ...common,
      transactionType: tx === "sale" ? "Sale" : "Lease",
      salePriceUsd: tx === "sale" ? numeric(priceText) : null,
      salePriceText: tx === "sale" ? priceText : null,
      leaseRateText: tx === "lease" ? fact(facts, /lease rate|asking rent/i) : null,
    }),
  };
}

type FetchKind = "html" | "xml" | "facet";

const FOUNDRY_RETRYABLE_NATIVE_CODES = new Set([
  "ETIMEDOUT",
  "ECONNRESET",
  "UND_ERR_SOCKET",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
]);
const FOUNDRY_RETRYABLE_HTTP_STATUSES = new Set([429, 500, 502, 503, 504]);

class FoundryRetryableFetchError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "FoundryRetryableFetchError";
  }
}

function foundryIsTransientTransportFailure(error: unknown, timedOut: boolean): boolean {
  if (timedOut) return true;
  if (error instanceof DOMException && error.name === "TimeoutError") return true;
  if (!(error instanceof TypeError)) return false;
  const cause = (error as TypeError & { cause?: unknown }).cause;
  if (typeof cause !== "object" || cause === null || !("code" in cause)) return false;
  const code = (cause as { code?: unknown }).code;
  return typeof code === "string" && FOUNDRY_RETRYABLE_NATIVE_CODES.has(code);
}

/** A failed or stalled cancel must never authorize another request. */
async function foundryCancelBody(
  body: { cancel(): Promise<unknown> } | null,
  timeoutMs = 1_000
): Promise<void> {
  if (!await cancelResponseBody(body, Math.min(timeoutMs, 1_000))) {
    throw new ProviderCleanupUnknown("Foundry response body cancellation did not settle");
  }
}

async function foundryBoundedResponse(
  response: Response,
  maxBytes: number,
  timeoutMs: number,
  controller: AbortController,
  deadlineAt: number
): Promise<Uint8Array> {
  const declaredLength = Number(response.headers.get("content-length"));
  if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
    await foundryCancelBody(response.body, timeoutMs);
    throw new Error(`Foundry response exceeds ${maxBytes} bytes`);
  }
  if (!response.body) return new Uint8Array(0);
  const reader = response.body.getReader();
  try {
    return await readBoundedBytes(reader, { maxBytes, signal: controller.signal, deadlineAt });
  } catch (error) {
    // A deterministic size refusal remains terminal even if cleanup aborts.
    if (error instanceof ResponseBodyLimitError) {
      await foundryCancelBody(reader, timeoutMs);
      throw new Error(`Foundry response exceeds ${maxBytes} bytes`, { cause: error });
    }
    const timedOut = error instanceof ResponseBodyDeadlineError || controller.signal.aborted;
    const cause = timedOut
      ? new Error(`Foundry response body timed out after ${timeoutMs}ms`, { cause: error }) : error;
    if (error instanceof ResponseBodyDeadlineError) controller.abort(cause);
    if (!await settleResponseBodyRead(reader, error, Math.min(timeoutMs, 1_000))) {
      throw new ProviderCleanupUnknown(timedOut
        ? `Foundry response body timed out after ${timeoutMs}ms and did not cancel`
        : "Foundry response body read failed and did not cancel", { cause });
    }
    if (!foundryIsTransientTransportFailure(error, timedOut)) throw cause;
    const message = cause instanceof Error ? cause.message : String(cause);
    throw new FoundryRetryableFetchError(`Foundry response body read failed: ${message}`, { cause });
  } finally {
    try { reader.releaseLock(); } catch { /* preserve the primary outcome */ }
  }
}

// One collector invocation shares start spacing and provider backpressure.
type FoundryPacing = {
  resumeAt: number;
  nextStartAt?: number;
  startQueue?: Promise<void>;
  settling?: Set<Promise<void>>;
  shared?: boolean;
  stopped?: ProviderDeferred | ProviderCleanupUnknown;
};

export async function foundryFetchText(
  url: string,
  kind: FetchKind,
  fetchImpl: FetchLike = fetch,
  timeoutMs = FOUNDRY_FETCH_TIMEOUT_MS,
  maxBytes = FOUNDRY_MAX_RESPONSE_BYTES,
  attempts = 3,
  pacing: FoundryPacing = { resumeAt: 0 },
): Promise<string> {
  const role = kind === "html" ? "detail" : kind === "xml" ? "sitemap" : "facet";
  const safeUrl = (current: string) => kind === "facet"
    ? (current === url && isFoundryFacetUrl(current) ? current : null)
    : foundryUrl(current, kind === "html" ? "detail" : "sitemap");
  const wait = async (ms: number) => {
    const token = recordDirectProviderPacingWaitStarted(role, ms, "foundry-commercial", pacing.shared);
    try { await new Promise(resolve => setTimeout(resolve, ms)); }
    finally { recordDirectProviderPacingWaitCompleted(token); }
  };
  let lastError: unknown = null;
  const startedAt = performance.now();
  const rateDeadline = startedAt + timeoutMs;
  attemptLoop: for (let attempt = 1; attempt <= attempts; attempt++) {
    let request: ReturnType<typeof recordDirectProviderAttemptStarted>;
    let releaseStart: (() => void) | undefined;
    let status: number | undefined;
    let payloadBytes: number | undefined;
    const deadlineAt = performance.now() + timeoutMs;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      let allowed = safeUrl(url);
      if (!allowed) throw new Error(`Foundry refused unsafe ${kind} URL`);
      for (let redirect = 0; ; redirect++) {
        // Queue starts in order, without serializing downloads. Racing wakeups
        // can let the faster worker repeatedly take a waiting sibling's slot.
        const previous = pacing.startQueue;
        pacing.startQueue = new Promise<void>(resolve => { releaseStart = resolve; });
        if (previous) await previous;
        // Recheck after every wake. A sibling may have started or received a longer delay.
        while (!pacing.stopped) {
          if (pacing.settling?.size) {
            await Promise.all(pacing.settling);
            continue;
          }
          const readyAt = Math.max(pacing.resumeAt, pacing.nextStartAt ?? 0);
          const remaining = readyAt - performance.now();
          if (remaining <= 0) break;
          if (pacing.resumeAt > startedAt && readyAt >= rateDeadline) {
            throw new ProviderDeferred("Foundry provider delay exceeds budget");
          }
          if (readyAt >= deadlineAt) throw new FoundryRetryableFetchError("Foundry request timed out before start");
          await wait(Math.ceil(remaining));
        }
        if (pacing.stopped) throw pacing.stopped;
        if (pacing.resumeAt > startedAt && performance.now() >= rateDeadline) {
          throw new ProviderDeferred("Foundry provider delay exhausted budget");
        }
        if (controller.signal.aborted || performance.now() >= deadlineAt) {
          throw new FoundryRetryableFetchError("Foundry request timed out before start");
        }
        const strict = requireFreshDetails();
        request = recordDirectProviderAttemptStarted(role, "foundry-commercial", pacing.shared,
          redirect > 0 ? "redirect" : attempt > 1 ? "retry" : "initial");
        let response: Response;
        try {
          if (pacing.nextStartAt !== undefined) pacing.nextStartAt = performance.now() + FOUNDRY_REQUEST_INTERVAL_MS;
          releaseStart!();
          releaseStart = undefined;
          response = await fetchImpl(allowed, {
            redirect: "manual",
            signal: controller.signal,
            headers: {
              "User-Agent": "Mozilla/5.0 CRE collector",
              Accept: kind !== "xml" ? "text/html,application/xhtml+xml" : "application/xml,text/xml,text/plain",
              ...(strict ? { "Cache-Control": "no-cache" } : {}),
            },
            ...(strict ? { cache: "no-store" as const } : {}),
          });
        } catch (error) {
          if (foundryIsTransientTransportFailure(error, controller.signal.aborted)) {
            const message = error instanceof Error ? error.message : String(error);
            throw new FoundryRetryableFetchError(`Foundry transient transport failure: ${message}`, { cause: error });
          }
          throw error;
        }
        status = response.status;
        if (response.status >= 300 && response.status < 400) {
          const location = response.headers.get("location");
          if (!location) {
            await foundryCancelBody(response.body);
            throw new Error(`Foundry redirect ${response.status} lacks Location`);
          }
          let next: string;
          try {
            next = new URL(location, allowed).toString();
          } catch {
            await foundryCancelBody(response.body);
            throw new Error(`Foundry redirect ${response.status} has invalid Location`);
          }
          await foundryCancelBody(response.body, timeoutMs);
          if (redirect === 3) throw new Error("Foundry exceeded redirect cap");
          allowed = safeUrl(next);
          if (!allowed) throw new Error(`Foundry refused unsafe ${kind} URL`);
          recordDirectProviderAttemptCompleted(request, { outcome: "succeeded", status });
          request = undefined;
          status = undefined;
          continue;
        }
        if (!response.ok) {
          if (response.headers.has("retry-after") || [401, 403, 429, 451].includes(status)) {
            // Fence queued starts from receipt of the headers through body cleanup.
            // Still let a failed cleanup override any settled provider stop.
            const cleanup = foundryCancelBody(response.body, timeoutMs);
            (pacing.settling ??= new Set()).add(cleanup);
            try { await cleanup; }
            finally { pacing.settling.delete(cleanup); }
            const delay = providerRetryDelayMs(response.headers, status, rateDeadline - performance.now(), attempt);
            if (delay === null || attempt === attempts) throw new ProviderDeferred(`Foundry HTTP ${status}`);
            recordDirectProviderAttemptCompleted(request, { outcome: "failed", status, refusal: "delay" });
            pacing.resumeAt = Math.max(pacing.resumeAt, performance.now() + delay);
            continue attemptLoop;
          }
          await foundryCancelBody(response.body, timeoutMs);
          if (FOUNDRY_RETRYABLE_HTTP_STATUSES.has(status)) {
            throw new FoundryRetryableFetchError(`Foundry HTTP ${status}`);
          }
          throw new Error(`Foundry HTTP ${status}`);
        }
        const contentType = response.headers.get("content-type")?.toLowerCase() ?? "";
        if (contentType.includes("application/pdf")) {
          await foundryCancelBody(response.body, timeoutMs);
          throw new Error("Foundry refused PDF response");
        }
        if (
          contentType
          && kind !== "xml"
          && !contentType.includes("text/html")
          && !contentType.includes("application/xhtml+xml")
        ) {
          await foundryCancelBody(response.body, timeoutMs);
          throw new Error(`Foundry detail returned ${contentType}`);
        }
        const bytes = await foundryBoundedResponse(response, maxBytes, timeoutMs, controller, deadlineAt);
        payloadBytes = bytes.byteLength;
        const body = new TextDecoder().decode(bytes);
        if (isProviderAccessWall(body)) {
          throw new ProviderDeferred("Foundry provider returned a challenge");
        }
        if (!body.trim()) throw new Error(`Foundry returned empty ${kind}`);
        recordDirectProviderAttemptCompleted(request, { outcome: "succeeded", status, payloadBytes });
        return body;
      }
    } catch (error) {
      recordDirectProviderAttemptCompleted(request, {
        outcome: "failed", status, payloadBytes, error,
        errorCategory: error instanceof Error && error.message.startsWith("Foundry response exceeds")
          ? "response_too_large" : payloadBytes === 0 ? "empty_response" : undefined,
        refusal: error instanceof ProviderCleanupUnknown ? "cleanup_unknown" :
          error instanceof ProviderDeferred ? (status === 429 || status === 503 ? "delay"
            : payloadBytes !== undefined ? "challenge" : "denial") : undefined,
      });
      lastError = error;
      if (error instanceof ProviderCleanupUnknown || (error instanceof ProviderDeferred && !pacing.stopped)) {
        pacing.stopped = error;
      }
      if (!(error instanceof FoundryRetryableFetchError) || attempt >= attempts) break;
      await wait(250 * attempt);
    } finally {
      releaseStart?.();
      clearTimeout(timer);
    }
  }
  throw lastError;
}

// One lookup per collector invocation. Both transaction passes need the same evidence.
export function foundryRunFacets() {
  let snapshot: { total: number; result: ReturnType<typeof readFoundryFacets> } | undefined;
  return async (total: number, pacing?: FoundryPacing) => {
    snapshot ??= {
      total,
      result: readFoundryFacets(total, url => foundryFetchText(url, "facet", fetch, 15_000, 2_000_000, 3, pacing), observationNow),
    };
    try {
      return snapshot.total === total ? await snapshot.result : undefined;
    } catch (error) {
      // Do not continue on an unsettled reader or a refused provider request.
      if (error instanceof ProviderCleanupUnknown || error instanceof ProviderDeferred) throw error;
      console.error("  foundry-commercial: filters unavailable, using detail evidence only");
      return undefined;
    }
  };
}

// One collector invocation owns this function. Only uncapped full runs may
// share observations. Diagnostics and monitor calls keep one pass per tenure.
export function foundryRun(max: number, monitor: boolean, bothUncapped: boolean) {
  const facets = foundryRunFacets();
  const pacing: FoundryPacing = { resumeAt: 0, nextStartAt: 0, shared: bothUncapped && !monitor && max === Infinity };
  let shared: ReturnType<typeof collectFoundry> | undefined;
  const remaining = new Set<Tx>(["sale", "lease"]);
  return async (tx: Tx) => {
    if (!pacing.shared) return (await collectFoundry([tx], max, monitor, facets, pacing))(tx);
    if (!remaining.delete(tx)) throw new Error("Foundry transaction already requested in this attempt");
    const result = shared ??= collectFoundry(["sale", "lease"], max, false, facets, pacing);
    if (!remaining.size) shared = undefined;
    return (await result)(tx);
  };
}

export async function srcFoundryCommercial(
  tx: Tx,
  max: number,
  monitor: boolean,
  getFacets?: ReturnType<typeof foundryRunFacets>,
): Promise<SourceResult> {
  return (await collectFoundry([tx], max, monitor, getFacets))(tx);
}

async function foundryInventory(pacing: FoundryPacing) {
  const get = (url: string) =>
    foundryFetchText(url, "xml", fetch, FOUNDRY_FETCH_TIMEOUT_MS, FOUNDRY_MAX_RESPONSE_BYTES, 3, pacing);
  const indexXml = await get(FOUNDRY_SITEMAP_URL);
  const propertySitemaps = foundryPropertySitemaps(indexXml);
  if (!propertySitemaps.length) {
    throw new Error("Foundry: sitemap index has no same-host property sitemap");
  }
  const propertySnapshots = await pmap(propertySitemaps, 2, async url => {
    const xml = await get(url);
    try {
      return foundryPropertyEntries(xml);
    } catch (error) {
      throw new Error(`Foundry property sitemap ${url} is invalid: ${String(error)}`);
    }
  }).catch(error => {
    // pmap drains in-flight siblings before rethrowing the first error.
    throw pacing.stopped ?? error;
  });
  const lastModifiedByUrl = new Map<string, number>();
  let conflictingDates = false;
  for (const { url, lastModifiedAt } of propertySnapshots.flat()) {
    const first = lastModifiedByUrl.get(url);
    if (first === undefined) lastModifiedByUrl.set(url, lastModifiedAt);
    else if (first !== lastModifiedAt) conflictingDates = true;
  }
  return { lastModifiedByUrl, conflictingDates };
}

async function collectFoundry(
  transactions: readonly Tx[], max: number, monitor: boolean, getFacets?: ReturnType<typeof foundryRunFacets>,
  pacing: FoundryPacing = { resumeAt: 0, nextStartAt: 0 },
): Promise<(tx: Tx) => SourceResult> {
  const { lastModifiedByUrl, conflictingDates } = await foundryInventory(pacing);
  const urls = [...lastModifiedByUrl.keys()];

  const facets = monitor ? undefined : await getFacets?.(urls.length, pacing);
  const inventoryObservedAt = observationNow();
  const sampleRecent = max < urls.length && !monitor && !requireFreshDetails() && !refreshGenerationId();
  // Use sitemap dates only to choose diagnostic candidates. The detail still proves tenure and status.
  if (sampleRecent) {
    urls.sort((left, right) => lastModifiedByUrl.get(right)! - lastModifiedByUrl.get(left)!);
  }
  const take = Number.isFinite(max) ? urls.slice(0, Math.max(0, max)) : urls;
  const pages = await pmap(take, FOUNDRY_DETAIL_CONCURRENCY, async (url): Promise<FoundryParseOutcome[]> => {
    if (pacing.stopped) return [];
    try {
      const html = await foundryFetchText(url, "html", fetch, FOUNDRY_FETCH_TIMEOUT_MS, FOUNDRY_MAX_RESPONSE_BYTES, 3, pacing);
      const project = parseFoundryPage(html, url, transactions, {
        facets, inventoryObservedAt, detailObservedAt: observationNow(),
      });
      return transactions.map(tx => {
        const outcome = project(tx);
        if (outcome.kind === "held") {
          console.error(JSON.stringify({
            event: "foundry_held_observation",
            schema: "foundry-held-observation-v1",
            observation: outcome.observation,
          }));
        }
        return outcome;
      });
    } catch (error) {
      console.error(`  foundry-commercial/${transactions.join("+")}: ${url} failed: ${error}`);
      return transactions.map(() => ({ kind: "rejected", reason: String(error) }));
    }
  });

  const outcomes = (tx: Tx) => {
    const index = transactions.indexOf(tx);
    return pages.map(page => page[index]);
  };
  // The second inventory is an independent check, never a second set of
  // detail downloads. A changed URL or modification time invalidates this run.
  try {
    if (pacing.stopped) throw pacing.stopped;
    if (pacing.shared) {
      const { lastModifiedByUrl: confirmed, conflictingDates: recheckConflict } = await foundryInventory(pacing);
      if (conflictingDates || recheckConflict) {
        throw new Error("Foundry duplicate property URLs have conflicting modification dates");
      }
      if (confirmed.size !== urls.length || urls.some(url => confirmed.get(url) !== lastModifiedByUrl.get(url))) {
        throw new Error("Foundry property inventory changed during collection");
      }
    }
  } catch (error) {
    // Provider stops end the entire feed on the first receipt. Other failures
    // reach each transaction separately, so retain only that pass's evidence.
    return tx => {
      const completed = pacing.stopped ? pages.flat() : outcomes(tx);
      throw new RetainedSourceError(error instanceof Error ? error : new Error(String(error)), [
        ...foundryRetained(completed),
        ...completed.flatMap(outcome => outcome.kind === "accepted"
          ? [{ event: "foundry_interrupted_detail", observation: outcome.listing }] : []),
      ]);
    };
  }
  // Validate one owner per page. Two offers on the same page are valid,
  // but different pages may not claim one ID even across opposite tenures.
  try {
    assertFoundryUniqueProviderIds(pages.flatMap(page => {
      const owner = page.find(o => o.kind === "accepted" || o.kind === "held");
      if (owner?.kind === "accepted") return [owner.listing];
      if (pacing.shared && owner?.kind === "held") return [owner.observation];
      return [];
    }));
  } catch (error) {
    if (!(error instanceof Error)) throw error;
    return tx => {
      const completed = outcomes(tx);
      throw new RetainedSourceError(error, [
        ...foundryRetained(completed),
        ...completed.flatMap(outcome => outcome.kind === "accepted" ? [{
          event: "foundry_identity_conflict_observation",
          schema: "foundry-identity-conflict-observation-v1",
          reason: "source_identity_validation_failed",
          status: outcome.status,
          observation: outcome.listing,
        }] : []),
      ]);
    };
  }
  return tx => foundryResult(outcomes(tx), urls.length, sampleRecent);
}

function foundryRetained(outcomes: FoundryParseOutcome[]) {
  const retainedObservations: unknown[] = [];
  for (const outcome of outcomes) {
    if (outcome.kind === "held") retainedObservations.push({
      event: "foundry_held_observation", schema: "foundry-held-observation-v1",
      observation: outcome.observation, ...(outcome.pageContext ? { pageContext: outcome.pageContext } : {}),
    });
    if (outcome.kind === "rejected" && outcome.pageContext) retainedObservations.push({
      event: "foundry_rejected_observation", schema: "foundry-rejected-observation-v1",
      reason: outcome.reason, pageContext: outcome.pageContext,
    });
  }
  return retainedObservations;
}

function foundryResult(outcomes: FoundryParseOutcome[], total: number, sampleRecent: boolean): SourceResult {
  const retainedObservations = foundryRetained(outcomes);
  const listings = outcomes
    .filter((outcome): outcome is Extract<FoundryParseOutcome, { kind: "accepted" }> => outcome.kind === "accepted")
    .map((outcome) => outcome.listing);
  const held = outcomes.filter((outcome) => outcome.kind === "held").length;
  const rejected = outcomes.filter((outcome) => outcome.kind === "rejected").length;
  const terminal = outcomes.filter((outcome) => outcome.kind === "terminal").length;
  const otherTenure = outcomes.filter((outcome) => outcome.kind === "other_tenure").length;
  const finiteCap = outcomes.length !== total;
  const truncated = finiteCap || held > 0 || rejected > 0;
  const notes = [
    finiteCap ? `Selected ${outcomes.length}/${total} property sitemap URL(s)${sampleRecent ? " by latest sitemap modification" : ""}` : null,
    held ? `${held} detail page(s) held for unknown or ambiguous status` : null,
    otherTenure ? `${otherTenure} detail page(s) belong only to the other transaction` : null,
    terminal ? `${terminal} terminal detail page(s) excluded` : null,
    rejected ? `${rejected} detail page(s) failed identity or structure validation` : null,
  ].filter((value): value is string => Boolean(value));

  return {
    company: "Foundry Commercial",
    sourceUrl: FOUNDRY_SOURCE_URL,
    method:
      "WordPress property sitemap enumeration to same-host HTML details; stable shortlink identity plus JSON-LD/DOM parsing; explicit status admission",
    totalAvailable: total,
    listings,
    retainedObservations,
    truncated,
    note: notes.length ? notes.join("; ") : undefined,
  };
}
