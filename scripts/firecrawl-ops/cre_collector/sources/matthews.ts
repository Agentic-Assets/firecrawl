import type { PartialPageSpool } from "../lib/partial-page-spool.js";
import { observationNow } from "../lib/observation-clock.js";
import * as cheerio from "cheerio";
import { brokerRef } from "../lib/broker.js";
import { CONCURRENCY } from "../lib/config.js";
import {
  refreshGenerationId,
  refreshStartedAt,
  requireFreshDetails,
} from "../lib/freshness.js";
import { parseMoney } from "../lib/parse.js";
import { clean, pmap, prune } from "../lib/util.js";
import { SourceResult, Tx } from "../types.js";
import { matthewsTenureFromUrl } from "./pure/matthews-identity.js";
import { matthewsSpaceFacts } from "./pure/matthews-space-facts.js";
import { RetainedSourceError } from "../lib/source-observations.js";
import { captureSourcePageContext, isSourceChallengeShell } from "../lib/source-page-context/index.js";

import { matthewsFetch, MatthewsRedirectCleanupUnknown } from "./matthews-transport.js";
import { ProviderDeferred } from "../lib/provider-outcome.js";
export {
  MATTHEWS_FETCH_TIMEOUT_MS,
  MATTHEWS_MAX_RESPONSE_BYTES,
  MatthewsResponseLimitError,
  matthewsFetch,
  matthewsFetchOptions,
  matthewsFetchResponse,
  matthewsResponseText,
  matthewsRetryableFetchFailure,
} from "./matthews-transport.js";

const MATTHEWS_HOST = "https://www.matthews.com";
const MATTHEWS_SOURCE_URL = `${MATTHEWS_HOST}/listings`;
const MATTHEWS_SITEMAP_URL = `${MATTHEWS_HOST}/sitemap.xml`;
const MATTHEWS_NON_PHOTO = /headshot|web-use|brand-logo|logo|og-default|placeholder|favicon|sprite/i;

function matthewsImages(html: string): string[] {
  const urls: string[] = [];
  const seen = new Set<string>();
  const add = (raw: string | null) => {
    if (!raw) return;
    let url = raw.trim();
    if (url.startsWith("//")) url = "https:" + url;
    if (!/^https:\/\/cms\.matthews\.com\/wp-content\/uploads\//i.test(url)) return;
    if (MATTHEWS_NON_PHOTO.test(url) || seen.has(url)) return;
    seen.add(url);
    urls.push(url);
  };

  const nextRe = /\/_next\/image\?url=([^&"'\\ ]+)/gi;
  let match: RegExpExecArray | null;
  while ((match = nextRe.exec(html))) {
    try {
      add(decodeURIComponent(match[1]));
    } catch {
      /* ignore malformed image proxy URLs */
    }
  }

  const directRe =
    /https?:\/\/cms\.matthews\.com\/wp-content\/uploads\/[^"'\\ )]+?\.(?:jpe?g|png|webp)/gi;
  while ((match = directRe.exec(html))) add(match[0]);
  return urls;
}

function matthewsBrokers($: cheerio.CheerioAPI): {
  name: string | null;
  email: string | null;
  phone: string | null;
  avatarUrl: string | null;
}[] {
  const out: {
    name: string | null;
    email: string | null;
    phone: string | null;
    avatarUrl: string | null;
  }[] = [];

  $('a[id="agentName"]').each((_, el) => {
    const name = clean($(el).text());
    if (!name || out.some((broker) => broker.name === name)) return;

    let card = $(el);
    for (let i = 0; i < 6; i++) {
      const parent = card.parent();
      if (parent.length === 0) break;
      card = parent;
      if (card.find('a[href^="tel:"], a[href^="mailto:"]').length > 0) break;
    }

    const mailHref = card.find('a[href^="mailto:"]').first().attr("href") ?? "";
    const telText = clean(card.find('a[href^="tel:"]').first().text());
    const telHref = card.find('a[href^="tel:"]').first().attr("href") ?? "";
    let avatar = card.find('img[src*="cms.matthews.com"]').first().attr("src") ?? null;
    if (avatar?.startsWith("//")) avatar = "https:" + avatar;

    out.push({
      name,
      email: clean(mailHref.replace(/^mailto:/i, "").split("?")[0]),
      phone: telText || clean(telHref.replace(/^tel:/i, "")),
      avatarUrl: avatar?.startsWith("http") ? avatar : null,
    });
  });

  return out;
}

function parseMatthewsAddress(line: string | null): {
  street: string | null;
  city: string | null;
  state: string | null;
  postalCode: string | null;
} {
  const out = {
    street: null as string | null,
    city: null as string | null,
    state: null as string | null,
    postalCode: null as string | null,
  };
  if (!line) return out;

  const parts = line
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
  const stateZip = parts[parts.length - 1]?.match(/^([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$/);
  if (stateZip) {
    out.state = stateZip[1];
    out.postalCode = stateZip[2];
    parts.pop();
  } else {
    if (parts.length && /^\d{5}(-\d{4})?$/.test(parts[parts.length - 1])) {
      out.postalCode = parts.pop()!;
    }
    if (parts.length && /^[A-Z]{2}$/.test(parts[parts.length - 1])) {
      out.state = parts.pop()!;
    }
  }
  if (parts.length) out.city = parts.pop()!;
  if (parts.length) out.street = parts.join(", ");
  return out;
}

function matthewsDetailUrlsFromSitemap(xml: string): string[] {
  const urls: string[] = [];
  const seen = new Set<string>();
  for (const raw of xml.match(/https:\/\/www\.matthews\.com\/properties\/[^<\s"')]+/gi) ?? []) {
    const normalized = normalizedMatthewsPropertyUrl(raw, MATTHEWS_HOST);
    const comparison = matthewsPropertyComparisonUrl(raw, MATTHEWS_HOST);
    if (!normalized || !comparison || seen.has(comparison)) continue;
    seen.add(comparison);
    urls.push(normalized);
  }
  return urls;
}

export { matthewsTenureFromUrl } from "./pure/matthews-identity.js";

function normalizedMatthewsPropertyUrl(raw: string | null, baseUrl: string): string | null {
  const value = clean(raw);
  if (!value) return null;
  try {
    const parsed = new URL(value, baseUrl);
    if (parsed.hostname.toLowerCase().replace(/^www\./, "") !== "matthews.com") {
      return null;
    }
    const path = parsed.pathname.replace(/\/+$/, "");
    if (!/^\/properties\/[^/]+$/i.test(path)) return null;
    return `https://www.matthews.com${path}`;
  } catch {
    return null;
  }
}

/**
 * RFC 3986 makes percent-escape hexadecimal digits case-insensitive. Use this
 * key for equality, sitemap membership, and the stable Matthews external ID.
 * The emitted URL fields retain the provider-declared spelling for provenance.
 */
function matthewsPropertyComparisonUrl(raw: string | null, baseUrl: string): string | null {
  const normalized = normalizedMatthewsPropertyUrl(raw, baseUrl);
  return normalized?.replace(/%[0-9a-f]{2}/gi, (escape) => escape.toLowerCase()) ?? null;
}

/**
 * A permanent first-party redirect can retire a sitemap alias without making
 * the target listing unavailable. The caller must still prove the target is
 * enumerated in the same fresh sitemap before treating the alias as excluded.
 *
 * Matthews can also move a current property between its leasing and investment
 * URL families. The target's own fresh sitemap entry, rather than the retired
 * alias's legacy URL family, is authoritative for its current transaction
 * classification.
 */
export function matthewsPermanentRedirectTarget(
  status: number,
  location: string | null,
  requestedUrl: string
): string | null {
  if (status !== 301 && status !== 308) return null;
  const requested = normalizedMatthewsPropertyUrl(requestedUrl, MATTHEWS_HOST);
  const target = normalizedMatthewsPropertyUrl(location, requestedUrl);
  const requestedComparison = matthewsPropertyComparisonUrl(requestedUrl, MATTHEWS_HOST);
  const targetComparison = matthewsPropertyComparisonUrl(location, requestedUrl);
  if (
    !requested
    || !target
    || !requestedComparison
    || !targetComparison
    || targetComparison === requestedComparison
  ) {
    return null;
  }
  return target;
}

export function matthewsProviderIdentity(
  html: string,
  url: string,
  strict = requireFreshDetails()
): string | null {
  return matthewsIdentityFromDom(cheerio.load(html), url, strict);
}

function matthewsIdentityFromDom(
  $: cheerio.CheerioAPI,
  url: string,
  strict: boolean
): string | null {
  const requested = normalizedMatthewsPropertyUrl(url, MATTHEWS_HOST);
  const requestedComparison = matthewsPropertyComparisonUrl(url, MATTHEWS_HOST);
  if (!requested || !requestedComparison) return null;
  const declaredRaw =
    $("link[rel='canonical']").first().attr("href") ??
    $("meta[property='og:url']").first().attr("content") ??
    null;
  const declared = normalizedMatthewsPropertyUrl(declaredRaw, requested);
  const declaredComparison = matthewsPropertyComparisonUrl(declaredRaw, requested);
  if (declaredRaw && declaredComparison !== requestedComparison) return null;
  if (strict && declaredComparison !== requestedComparison) return null;
  const identityUrl = declared ?? requested;
  const identityComparison = matthewsPropertyComparisonUrl(identityUrl, MATTHEWS_HOST);
  if (!identityComparison || matthewsTenureFromUrl(identityUrl) !== matthewsTenureFromUrl(requested)) {
    return null;
  }
  return identityComparison.split("/properties/")[1] ?? null;
}

export type MatthewsParseContext = {
  inventoryObservedAt?: string;
  detailObservedAt?: string;
  strict?: boolean;
};

/**
 * Matthews leaves historical property URLs in its sitemap after the property
 * page has been removed. Those URLs return HTTP 200, self-canonicalize, and
 * carry a Next.js redirect payload instead of a property detail. Treat only
 * this exact provider-originated inactive signal as absent inventory. Every
 * other malformed, blocked, or incomplete detail remains a hard truncation.
 */
export function matthewsProviderNotFound(
  html: string,
  url: string,
  tx: Tx
): boolean {
  if (
    !html.includes("NEXT_REDIRECT;replace;/listings;307;")
    || !/404\s*-\s*Page Not Found/i.test(html)
    || matthewsTenureFromUrl(url) !== tx
  ) {
    return false;
  }
  const $ = cheerio.load(html);
  if (!matthewsIdentityFromDom($, url, true)) return false;
  const hasPropertyDetailDom = Boolean(
    $("#propertyTitle").length
    || $("#propertyAddress").length
    || $("#propertyPrice").length
    || $(".key-info-title").length
    || $(".key-info-value").length
    || $("#propertyDocumentLink").length
    || $('a[id="agentName"]').length
  );
  return !hasPropertyDetailDom;
}

export function parseMatthewsDetail(
  html: string,
  url: string,
  tx: Tx,
  context: MatthewsParseContext = {}
): any | null {
  const $ = cheerio.load(html);
  const strict = context.strict ?? requireFreshDetails();
  const identity = matthewsIdentityFromDom($, url, strict);
  if (!identity || matthewsTenureFromUrl(url) !== tx) return null;
  const propertyTitle = clean($("#propertyTitle").first().text());
  if (strict) {
    const visibleBody = $("body").clone();
    visibleBody.find("script, style, noscript").remove();
    const visibleText = [
      clean($("title").first().text()),
      clean($("h1").first().text()),
      clean(visibleBody.text()),
    ]
      .filter((value): value is string => Boolean(value))
      .join("\n");
    const headingText = [
      clean($("title").first().text()),
      clean($("h1").first().text()),
    ]
      .filter((value): value is string => Boolean(value))
      .join("\n");
    const hasStandalone404Heading = headingText
      .split("\n")
      .some((value) =>
        /^404(?:\s*[-:]\s*(?:page\s*)?not found)?[.!]?\s*$/i.test(value)
      );
    const isErrorShell =
      hasStandalone404Heading
      || /\b(?:not found|error|access denied|forbidden|captcha|just a moment|something went wrong)\b/i.test(
        headingText
      )
      ||
      /\b(?:404(?:\s*[-:]\s*)?(?:page\s*)?not found|page not found|property not found|requested property (?:was )?not found|internal server error|service unavailable|access denied|request blocked|forbidden|captcha|verify you are human|checking (?:your )?browser|just a moment|an? error (?:occurred|has occurred)|something went wrong)\b/i.test(
        visibleText
      )
      || /\b(?:cf-chl-|g-recaptcha|hcaptcha)\b/i.test(html);
    const hasPropertyDetailStructure = Boolean(
      propertyTitle
      && (
        clean($("#propertyAddress").first().text())
        || clean($("#propertyPrice").first().text())
        || (
          $(".key-info-title").length > 0
          && $(".key-info-value").length > 0
        )
        || clean($("#propertyDocumentLink").first().attr("href"))
        || $('a[id="agentName"]').length > 0
      )
    );
    if (isErrorShell || !hasPropertyDetailStructure) return null;
  }
  const title = propertyTitle || clean($("h1").first().text());
  const photos = matthewsImages(html);
  if (!title && photos.length === 0) return null;

  const addr = parseMatthewsAddress(clean($("#propertyAddress").first().text()));
  const priceText = clean($("#propertyPrice").first().text());
  const realPrice =
    priceText && !/call|inquire|contact|request|tbd|offer/i.test(priceText) ? priceText : null;

  const labels: string[] = [];
  const values: string[] = [];
  $(".key-info-title").each((_, el) => {
    const text = clean($(el).text());
    if (text) labels.push(text.replace(/:$/, ""));
  });
  $(".key-info-value").each((_, el) => {
    values.push(clean($(el).text()) ?? "");
  });

  const facts: Record<string, string> = {};
  for (let i = 0; i < Math.min(labels.length, values.length); i++) {
    if (labels[i] && values[i] && !(labels[i] in facts)) facts[labels[i]] = values[i];
  }
  const factGet = (re: RegExp): string | null => {
    const key = Object.keys(facts).find((factKey) => re.test(factKey));
    return key ? facts[key] : null;
  };

  const capText = factGet(/cap\s*rate|^cap\b/i);
  const capRatePct = capText ? Number((capText.match(/([0-9]+(?:\.[0-9]+)?)/) ?? [])[1]) || null : null;
  const assetType = factGet(/^type$|property type/i);
  const leasableText = factGet(/leasable area|building (?:size|sf)|gla|rentable/i);
  const buildingSizeSqft = leasableText ? Number(leasableText.replace(/[^0-9.]/g, "")) || null : null;
  const lotText = factGet(/lot size/i);
  const lotSizeAcres = lotText ? Number((lotText.match(/([0-9.]+)\s*acre/i) ?? [])[1]) || null : null;
  const yearText = factGet(/year built/i);
  const yearBuilt = yearText ? Number((yearText.match(/(\d{4})/) ?? [])[1]) || null : null;

  const highlights: string[] = [];
  $("h3").each((_, el) => {
    if (!/^highlights$/i.test(clean($(el).text()) ?? "")) return;
    const prose = $(el).nextAll(".prose").first();
    const text = prose.length ? prose.text() : "";
    for (const part of text.split(/\u2022|\*/)) {
      const item = clean(part);
      if (item && !highlights.includes(item)) highlights.push(item);
    }
  });

  const docHref = $("#propertyDocumentLink").first().attr("href") ?? null;
  const brochures = docHref
    ? [
        {
          name: "Offering Memorandum",
          url: docHref.startsWith("http") ? docHref : `${MATTHEWS_HOST}${docHref}`,
        },
      ]
    : [];

  const brokerIds = matthewsBrokers($)
    .map((broker) =>
      brokerRef({
        name: broker.name,
        email: broker.email,
        phone: broker.phone,
        avatarUrl: broker.avatarUrl,
        office: null,
        company: "Matthews",
      })
    )
    .filter((id): id is number => id !== null);

  return prune({
    id: identity,
    inventoryObservedAt: context.inventoryObservedAt,
    detailObservedAt: context.detailObservedAt,
    freshnessProvenance:
      context.inventoryObservedAt && context.detailObservedAt
        ? {
            detailScope: "detail_page",
            generationId: refreshGenerationId(),
            method: "matthews_canonical_detail",
            cacheDisposition: "live",
            identityMethod: "canonical_property_url",
          }
        : undefined,
    name: title,
    transactionType: tx === "sale" ? "Sale" : "Lease",
    assetType,
    description: highlights.length ? highlights.join("; ") : null,
    street: addr.street,
    city: addr.city,
    state: addr.state,
    postalCode: addr.postalCode,
    country: "US",
    salePriceUsd: tx === "sale" && realPrice ? parseMoney(realPrice) : null,
    salePriceText: tx === "sale" ? realPrice : null,
    capRatePct,
    leaseRateText: tx === "lease" ? realPrice ?? priceText ?? null : null,
    extraFacts: matthewsSpaceFacts($),
    sizeText: leasableText ? `${leasableText} SF` : null,
    buildingSizeSqft,
    lotSizeAcres,
    yearBuilt,
    brokerIds,
    brochures,
    photos,
    url,
    canonicalUrl: url,
    highlights,
  });
}

/**
 * Targeted detail is partial-source work. The queue supplies identity/URL,
 * never inventory or generation proof. A refusal stays omitted for retry;
 * permanent aliases must not be rekeyed or falsely marked complete by URL.
 */
export async function enrichMatthewsObservedListing(item: {
  externalId: string;
  url: string;
  transaction?: Tx;
}, inventoryObservedAt?: string, observe?: (value: { reason: string; html?: string; observedAt?: string; redirectTarget?: string; status?: number }) => void): Promise<any | null> {
  try {
    const requested = new URL(item.url);
    if (
      requested.protocol !== "https:"
      || requested.username || requested.password || requested.port
      || requested.search || requested.hash
    ) return null;
    const normalized = normalizedMatthewsPropertyUrl(item.url, MATTHEWS_HOST);
    const comparison = matthewsPropertyComparisonUrl(item.url, MATTHEWS_HOST);
    const tx = item.transaction ?? "sale";
    if (
      !normalized || !comparison
      || comparison.split("/properties/")[1] !== item.externalId
      || matthewsTenureFromUrl(normalized) !== tx
    ) return null;

    // Explicit freshness on the existing bounded transport does not depend on
    // the full-generation CLI flag. Never follow redirects for queue completion.
    const response = await matthewsFetch(normalized, true, true, !!observe);
    if (response.status === 307 && observe && response.location) {
      try {
        const target = new URL(response.location, normalized);
        const targetUrl = target.href;
        if (target.protocol === "https:" && !target.username && !target.password && !target.port && !target.search && !target.hash
          && normalizedMatthewsPropertyUrl(targetUrl, MATTHEWS_HOST)
          && matthewsTenureFromUrl(targetUrl) === tx) {
          observe({ reason: "temporary_redirect", redirectTarget: targetUrl, status: response.status });
        } else if (target.protocol === "https:" && !target.username && !target.password && !target.port
          && !target.search && !target.hash && ["matthews.com", "www.matthews.com"].includes(target.hostname.toLowerCase())
          && /^\/listings\/?$/.test(target.pathname)) {
          let observedAt: string | undefined;
          try { observedAt = observationNow(); } catch { /* No clock is invented. */ }
          observe({ reason: "native_redirect_not_listing", redirectTarget: targetUrl, status: response.status, observedAt });
        }
      } catch { /* Invalid location is never retried. */ }
      return null;
    }
    if (!response.html || matthewsProviderNotFound(response.html, normalized, tx)) return null;
    let listing: any = null;
    try {
      listing = parseMatthewsDetail(response.html, normalized, tx, {
        strict: true,
        inventoryObservedAt,
        detailObservedAt: observationNow(),
      });
    } catch { /* The unqualified body may still be retained privately. */ }
    if (!listing || listing.id !== item.externalId) {
      if (observe && !isSourceChallengeShell(response.html)) {
        observe({ reason: "native_detail_unqualified", html: response.html, observedAt: observationNow(), status: response.status });
      }
      return null;
    }
    return prune({ ...listing, url: item.url });
  } catch {
    return null;
  }
}

export async function enrichMatthewsListing(item: {
  externalId: string;
  url: string;
  transaction?: Tx;
}): Promise<any | null> {
  return enrichMatthewsObservedListing(item);
}

export type MatthewsTargetedRefresh = {
  sourceKey: "matthews";
  generationId: string;
  generationStartedAt: string;
};

export function validateMatthewsTargetedRefresh(value: unknown): MatthewsTargetedRefresh {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Matthews targeted: missing batch context");
  }
  const context = value as MatthewsTargetedRefresh;
  if (
    Object.keys(context).sort().join(",") !== "generationId,generationStartedAt,sourceKey"
    || context.sourceKey !== "matthews"
    || typeof context.generationId !== "string"
    || !/^matthews-targeted-[0-9a-f]{32}$/.test(context.generationId)
    || typeof context.generationStartedAt !== "string"
    || !/(?:Z|[+-]\d{2}:\d{2})$/.test(context.generationStartedAt)
  ) throw new Error("Matthews targeted: invalid batch context");
  const start = Date.parse(context.generationStartedAt);
  const age = Date.now() - start;
  if (!Number.isFinite(start) || age < 0 || age > 600_000) {
    throw new Error("Matthews targeted: batch start must be within the preceding 600 seconds");
  }
  if (
    !requireFreshDetails()
    || refreshGenerationId() !== context.generationId
    || refreshStartedAt() !== context.generationStartedAt
  ) throw new Error("Matthews targeted: caller environment does not match batch context");
  return Object.freeze({ ...context });
}

/** One actual sitemap response, shared by full/monitor and targeted callers. */
export async function matthewsFreshInventory(targeted = false): Promise<{
  detailUrls: string[];
  inventoryObservedAt: string;
  duplicateComparisons: Set<string>;
}> {
  const sitemap = await matthewsFetch(MATTHEWS_SITEMAP_URL, targeted, targeted || requireFreshDetails());
  if (!sitemap.html) throw new Error("Matthews: sitemap did not return an XML response body");
  const xml = sitemap.html;
  // Legacy full/monitor keeps its existing receipt instant and URL projection.
  const receivedAt = observationNow();
  const duplicateComparisons = new Set<string>();
  let detailUrls: string[];
  if (targeted) {
    const $ = cheerio.load(xml, { xml: { xmlMode: true, withStartIndices: true, withEndIndices: true } });
    const roots = $.root().children();
    const root = roots.get(0);
    if (
      roots.length !== 1 || !root || root.type !== "tag"
      || root.name !== "urlset" || !xml.trim().endsWith("</urlset>")
    ) throw new Error("Matthews targeted: invalid XML sitemap structure");
    // Cheerio repairs mismatched XML closes; require each parsed element's
    // original span to end with its own explicit close (or self-closing tag).
    for (const element of $("*").toArray()) {
      if (element.type !== "tag") throw new Error("Matthews targeted: unsupported XML element");
      const span = xml.slice(element.startIndex ?? -1, (element.endIndex ?? -1) + 1);
      const closed = span.endsWith(`</${element.name}>`) || /^<[^<>]*\/\s*>$/.test(span);
      if (!closed) throw new Error("Matthews targeted: repaired XML element is not authoritative inventory");
    }
    if ($(root).contents().toArray().some(node =>
      node.type === "tag" ? node.name !== "url" : node.type === "text" && !!node.data.trim()
    )) throw new Error("Matthews targeted: unsupported sitemap root content");
    const seen = new Set<string>();
    detailUrls = [];
    for (const entry of $(root).children().toArray()) {
      if (entry.type !== "tag" || entry.name !== "url") continue;
      if ($(entry).contents().toArray().some(node =>
        node.type === "tag"
          ? !["loc", "lastmod", "changefreq", "priority"].includes(node.name) || $(node).children().length > 0
          : node.type === "text" && !!node.data.trim()
      )) throw new Error("Matthews targeted: unsupported sitemap entry content");
      const loc = $(entry).children("loc");
      if (loc.length !== 1 || loc.children().length) {
        throw new Error("Matthews targeted: ambiguous sitemap location");
      }
      const raw = clean(loc.text());
      if (!raw || !raw.startsWith("https://")) continue;
      const rawUrl = new URL(raw);
      if (
        rawUrl.hostname.toLowerCase().replace(/^www\./, "") !== "matthews.com"
        || !/^\/properties\//i.test(rawUrl.pathname)
      ) continue;
      if (
        rawUrl.protocol !== "https:"
        || rawUrl.username || rawUrl.password || rawUrl.port || rawUrl.search || rawUrl.hash
      ) throw new Error("Matthews targeted: invalid raw sitemap location authority");
      const normalized = normalizedMatthewsPropertyUrl(raw, MATTHEWS_HOST);
      const comparison = matthewsPropertyComparisonUrl(raw, MATTHEWS_HOST);
      if (!normalized || !comparison) continue;
      if (seen.has(comparison)) duplicateComparisons.add(comparison);
      else { seen.add(comparison); detailUrls.push(normalized); }
    }
  } else detailUrls = matthewsDetailUrlsFromSitemap(xml);
  if (!detailUrls.length) {
    throw new Error("Matthews: no /properties/ URLs found in sitemap.xml (fetch may have been blocked or transformed)");
  }
  return {
    detailUrls,
    inventoryObservedAt: targeted ? observationNow() : receivedAt,
    duplicateComparisons,
  };
}

export async function enrichMatthewsTargetedBatch(items: Array<{
  sourceKey: string;
  externalId: string;
  url: string;
  transaction?: Tx;
}>, suppliedContext: MatthewsTargetedRefresh): Promise<any[]> {
  const context = validateMatthewsTargetedRefresh(suppliedContext);
  if (items.length < 1 || items.length > 50) throw new Error("Matthews targeted: batch must contain 1–50 claims");
  const seenIds = new Set<string>(), seenUrls = new Set<string>();
  const claims = items.map(item => {
    const requested = new URL(item.url);
    const comparison = matthewsPropertyComparisonUrl(item.url, MATTHEWS_HOST);
    if (
      item.sourceKey !== "matthews" || requested.protocol !== "https:"
      || requested.username || requested.password || requested.port || requested.search || requested.hash
      || !comparison || comparison.split("/properties/")[1] !== item.externalId
      || (item.transaction !== undefined && !["sale", "lease"].includes(item.transaction))
      || seenIds.has(item.externalId) || seenUrls.has(comparison)
    ) throw new Error("Matthews targeted: invalid or duplicate claimed identity");
    seenIds.add(item.externalId); seenUrls.add(comparison);
    return { item, comparison };
  });
  const inventory = await matthewsFreshInventory(true);
  validateMatthewsTargetedRefresh(context);
  if (Date.parse(inventory.inventoryObservedAt) < Date.parse(context.generationStartedAt)) {
    throw new Error("Matthews targeted: inventory predates batch start");
  }
  const current = new Map(inventory.detailUrls.map(url => [matthewsPropertyComparisonUrl(url, MATTHEWS_HOST), url]));
  const admitted = claims.flatMap(({ item, comparison }) => {
    const currentUrl = current.get(comparison);
    if (!currentUrl || inventory.duplicateComparisons.has(comparison)) {
      return [];
    }
    const transaction = matthewsTenureFromUrl(currentUrl);
    if (item.transaction !== undefined && item.transaction !== transaction) {
      return [];
    }
    return [{ ...item, transaction }];
  });
  const rows = await pmap(admitted, Math.min(CONCURRENCY, 2), async item => {
    validateMatthewsTargetedRefresh(context);
    const listing = await enrichMatthewsObservedListing(item, inventory.inventoryObservedAt);
    validateMatthewsTargetedRefresh(context);
    if (!listing) return null;
    if (
      listing.freshnessProvenance?.generationId !== context.generationId
      || Date.parse(listing.detailObservedAt) < Date.parse(inventory.inventoryObservedAt)
      || Date.parse(listing.detailObservedAt) > Date.now() + 300_000
    ) throw new Error("Matthews targeted: invalid detail observation binding");
    return prune({ ...listing, transactionMode: item.transaction });
  });
  return rows.filter(Boolean);
}

export function matthewsParsedCoverage(
  parsed: Array<any | null | undefined>,
  providerNotFound = 0,
  permanentRedirectAliases = 0
): {
  listings: any[];
  failures: number;
  providerNotFound: number;
  permanentRedirectAliases: number;
  truncated: boolean;
} {
  const listings = parsed.filter((listing): listing is any => listing != null);
  const failures =
    parsed.length - listings.length - providerNotFound - permanentRedirectAliases;
  if (providerNotFound < 0 || permanentRedirectAliases < 0 || failures < 0) {
    throw new Error("Matthews parsed coverage has an invalid excluded-page count");
  }
  return {
    listings,
    failures,
    providerNotFound,
    permanentRedirectAliases,
    truncated: failures > 0,
  };
}

/** A settled, record-local partial, distinct from provider or cleanup failure. */
export class MatthewsPartialOutcomeError extends Error {
  readonly outcome: Readonly<{ schema: "matthews-partial-outcome/v1"; transaction: Tx;
    temporaryRedirects: number; detailFailures: number; httpFailures: number }>;

  constructor(tx: Tx, temporaryRedirects: number, detailFailures: number, httpFailures: number) {
    super(`Matthews strict ${tx} partial: ${temporaryRedirects} temporary redirect(s) held; ${detailFailures} detail parse or identity failure(s) held; ${httpFailures} settled HTTP detail failure(s) held`);
    this.outcome = Object.freeze({ schema: "matthews-partial-outcome/v1", transaction: tx,
      temporaryRedirects, detailFailures, httpFailures });
  }
}

export async function srcMatthews(tx: Tx, max: number, monitor: boolean, spool?: PartialPageSpool): Promise<SourceResult> {
  const { detailUrls, inventoryObservedAt } = await matthewsFreshInventory();

  const urls = detailUrls.filter((url) => matthewsTenureFromUrl(url) === tx);
  const sitemapUrlSet = new Set(
    detailUrls
      .map((url) => matthewsPropertyComparisonUrl(url, MATTHEWS_HOST))
      .filter((url): url is string => url != null)
  );
  const take = Number.isFinite(max) ? urls.slice(0, max) : urls;

  if (monitor) {
    const truncated = take.length !== urls.length;
    return {
      company: "Matthews",
      sourceUrl: MATTHEWS_SOURCE_URL,
      method: "Public sitemap.xml enumeration filtered by /properties/leasing-* tenure slug",
      totalAvailable: urls.length,
      truncated,
      note: truncated
        ? `Selected ${take.length}/${urls.length} sitemap detail page(s)`
        : undefined,
      listings: take.map((url) =>
        prune({
          id: (matthewsPropertyComparisonUrl(url, MATTHEWS_HOST) ?? url)
            .split("/properties/")[1]
            ?.replace(/[/?#].*$/, ""),
          url,
          canonicalUrl: url,
          transactionType: tx === "sale" ? "Sale" : "Lease",
        })
      ),
    };
  }

  // Keep evidence outside the mapper so its strict rejection semantics stay
  // unchanged. pmap settles already-started workers before rejecting.
  const observations: unknown[] = new Array(take.length);
  const parsedObservations: unknown[] = new Array(take.length);
  let heldRedirects = 0;
  let heldDetailFailures = 0;
  let heldHttpFailures = 0;
  let cleanupUnknown: MatthewsRedirectCleanupUnknown | undefined;
  let deferred: ProviderDeferred | undefined;
  let spoolFailureReported = false;
  let settledDetails = 0;
  const record = (observation: unknown) => {
    if (!spool || spoolFailureReported) return;
    spool.record({ transaction: tx, pass: 1, page: 0, observedAt: observationNow(),
      kind: "matthews_detail_outcome", documents: [observation] });
    if (!spool.writable) {
      spoolFailureReported = true;
      console.error("Matthews private evidence spool failed; interrupted observations may be lost");
    }
  };
  const retain = (error: unknown): never => {
    const completed = take.map((_, index) => observations[index] ?? parsedObservations[index])
      .filter((value) => value !== undefined);
    if (completed.length && error instanceof Error) throw new RetainedSourceError(error, completed);
    throw error;
  };
  const parsed = await pmap(take, Math.min(CONCURRENCY, 2), async (url, index) => {
    try {
      const response = await matthewsFetch(url, true, requireFreshDetails(), requireFreshDetails(), requireFreshDetails());
      if (requireFreshDetails() && response.status === 307) {
        observations[index] = {
          schema: "matthews-detail-redirect-observation/v1",
          sourceKey: "matthews", requestedUrl: url, requestedTransaction: tx,
          inventoryObservedAt, detailObservedAt: observationNow(), httpStatus: response.status,
          identity: "unverified", coverage: "unverified", outcome: "held_temporary_redirect",
        };
        record(observations[index]);
        heldRedirects++;
        return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
      }
      if (requireFreshDetails() && (response.status === 404 || response.status === 410)) {
        observations[index] = {
          schema: "matthews-detail-http-observation/v1", sourceKey: "matthews",
          requestedUrl: url, requestedTransaction: tx, inventoryObservedAt,
          detailObservedAt: observationNow(), httpStatus: response.status,
          identity: "unverified", coverage: "unverified", outcome: "held_http_error",
        };
        record(observations[index]);
        heldHttpFailures++;
        return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
      }
      const permanentRedirectTarget = matthewsPermanentRedirectTarget(
        response.status,
        response.location,
        url
      );
      if (permanentRedirectTarget) {
        if (sitemapUrlSet.has(matthewsPropertyComparisonUrl(permanentRedirectTarget, url) ?? "")) {
          console.warn(
            `  matthews/${tx}: ${url} excluded as permanent redirect alias to ${permanentRedirectTarget}`
          );
          return {
            listing: null,
            providerNotFound: false,
            permanentRedirectAlias: true,
          };
        }
        console.error(
          `  matthews/${tx}: ${url} permanently redirects to a target absent from the fresh sitemap`
        );
        if (requireFreshDetails()) {
          observations[index] = {
            schema: "matthews-detail-redirect-observation/v1",
            sourceKey: "matthews", requestedUrl: url, requestedTransaction: tx,
            inventoryObservedAt, detailObservedAt: observationNow(), httpStatus: response.status,
            identity: "unverified", coverage: "unverified", outcome: "held_unlisted_permanent_redirect",
            targetUrl: permanentRedirectTarget,
          };
          record(observations[index]);
          heldHttpFailures++;
        }
        return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
      }
      if (!response.html) {
        console.error(`  matthews/${tx}: ${url} returned HTTP ${response.status}`);
        if (requireFreshDetails()) {
          throw new Error(`Matthews strict ${tx} detail returned HTTP ${response.status}: ${url}`);
        }
        return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
      }
      const html = response.html;
      if (matthewsProviderNotFound(html, url, tx)) {
        console.warn(`  matthews/${tx}: ${url} excluded as provider 404`);
        return { listing: null, providerNotFound: true, permanentRedirectAlias: false };
      }
      const detailObservedAt = observationNow();
      const retainPage = () => {
        const metadata = {
          schema: "matthews-detail-observation/v1",
          sourceKey: "matthews",
          requestedUrl: url,
          requestedTransaction: tx,
          inventoryObservedAt,
          detailObservedAt,
          httpStatus: response.status,
          identity: "unverified",
          coverage: "unverified",
        };
        try {
          if (isSourceChallengeShell(html)) {
            observations[index] = { ...metadata, contextStatus: "omitted", reason: "challenge_shell" };
            return;
          }
          observations[index] = { ...metadata, contextStatus: "captured",
            pageContext: captureSourcePageContext(html, { sourceUrl: url, detailObservedAt,
              descriptionSelector: "section:has(#propertyTitle), .prose" }) };
        } catch {
          // An evidence capture failure cannot turn a canonical rejection into
          // success, or discard an otherwise valid canonical parse.
          observations[index] = { ...metadata, contextStatus: "failed",
            reason: "page_context_capture_failed" };
        }
      };
      let listing: any | null;
      try {
        listing = parseMatthewsDetail(html, url, tx, { inventoryObservedAt, detailObservedAt });
      } catch (error) {
        retainPage();
        if (observations[index]) record(observations[index]);
        if (!requireFreshDetails()) throw error;
        console.error(`  matthews/${tx}: ${url} detail parse failed: ${error}`);
        heldDetailFailures++;
        return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
      }
      if (!listing) {
        retainPage();
        if (observations[index]) record(observations[index]);
        console.error(`  matthews/${tx}: ${url} failed identity or detail validation`);
        if (requireFreshDetails()) {
          heldDetailFailures++;
        }
      } else {
        parsedObservations[index] = { schema: "matthews-completed-parse-observation/v1",
          sourceKey: "matthews", reason: "source_run_failed_after_completed_parse",
          observation: listing };
        record(parsedObservations[index]);
      }
      return { listing, providerNotFound: false, permanentRedirectAlias: false };
    } catch (err) {
      if (err instanceof MatthewsRedirectCleanupUnknown) cleanupUnknown = err;
      if (err instanceof ProviderDeferred) deferred = err;
      console.error(`  matthews/${tx}: ${url} failed: ${err}`);
      if (requireFreshDetails()) {
        throw err;
      }
      return { listing: null, providerNotFound: false, permanentRedirectAlias: false };
    } finally {
      spool?.detailProgress(tx, ++settledDetails, take.length, observationNow());
    }
  }).catch(error => retain(cleanupUnknown ?? deferred ?? error));
  if (heldRedirects || heldDetailFailures || heldHttpFailures) {
    retain(new MatthewsPartialOutcomeError(tx, heldRedirects, heldDetailFailures, heldHttpFailures));
  }
  const coverage = matthewsParsedCoverage(
    parsed.map((result) => result.listing),
    parsed.filter((result) => result.providerNotFound).length,
    parsed.filter((result) => result.permanentRedirectAlias).length
  );
  const listings = coverage.listings;
  const failures = coverage.failures;
  if (!listings.length) {
    retain(new Error("Matthews: sitemap enumerated detail pages but none parsed"));
  }
  const incompleteEnumeration = take.length !== urls.length;
  const truncated = coverage.truncated || incompleteEnumeration;
  const verifiedActiveTotal =
    urls.length - coverage.providerNotFound - coverage.permanentRedirectAliases;
  const notes: string[] = [];
  if (coverage.providerNotFound > 0) {
    notes.push(
      `Excluded ${coverage.providerNotFound} sitemap URL(s) with verified Matthews provider 404 responses`
    );
  }
  if (coverage.permanentRedirectAliases > 0) {
    notes.push(
      `Excluded ${coverage.permanentRedirectAliases} sitemap URL(s) with permanent redirects to same-sitemap Matthews property URLs`
    );
  }
  if (failures > 0) {
    notes.push(`${failures} detail page(s) failed to fetch, parse, or validate identity`);
  }
  if (incompleteEnumeration) {
    notes.push(`Selected ${take.length}/${urls.length} sitemap detail page(s)`);
  }

  return {
    company: "Matthews",
    sourceUrl: MATTHEWS_SOURCE_URL,
    method: "Public sitemap.xml enumeration to server-rendered detail pages, DOM parsed via throttled plain fetch",
    totalAvailable: verifiedActiveTotal,
    listings,
    retainedObservations: observations.filter((value) => value !== undefined),
    truncated,
    note: notes.length ? notes.join("; ") : undefined,
  };
}
