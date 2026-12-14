// The candidate catalog is used only by private diagnostics.
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import * as cheerio from "cheerio";
import { observationNow } from "../lib/observation-clock.js";
import { possibleChallengeHeader } from "../lib/page-observations/index.js";
import { cancelResponseBody, readBoundedUtf8, settleResponseBodyRead } from "../lib/response-body.js";

const candidateUrls = new Map<string, string>(Object.entries(JSON.parse(
  readFileSync(new URL("../data/cre-public-sample-candidates.json", import.meta.url), "utf8"),
)));
const MAX_HTML_BYTES = 2 * 1024 * 1024;
const REQUEST_TIMEOUT_MS = 15_000;

type CandidateCard = {
  sourceListingId: string;
  listingUrl: string;
  title: string;
  address?: string;
  location?: string;
  propertyType?: string;
  transactionLabel?: string;
  statusLabel?: string;
  priceText?: string;
  sizeText?: string;
  sizeBands?: string[];
};

export function isPublicSampleCandidate(key: string): boolean {
  return candidateUrls.has(key);
}

function listingUrl(value: string | undefined, pageUrl: string, host: string): URL | undefined {
  if (!value) return;
  try {
    const url = new URL(value, pageUrl);
    if (url.origin === `https://${host}` && !url.username && !url.password && !url.hash) return url;
  } catch { /* Hold a malformed listing link. */ }
}

function readCards(key: string, html: string, pageUrl: string) {
  const $ = cheerio.load(html);
  const cards: (CandidateCard | undefined)[] = [];
  const text = (value: string) => value.trim() || undefined;
  if (key === "tok-commercial") {
    $("table tbody tr").each((_, element) => {
      const cells = $(element).children("td");
      if (cells.length !== 5) return;
      const link = cells.eq(2).children("a");
      const url = listingUrl(link.attr("href"), pageUrl, "www.tokcommercial.com");
      const sourceListingId = url?.searchParams.get("propertyId");
      const title = text(link.text());
      cards.push(url && /^\/properties\/?$/.test(url.pathname) && url.searchParams.size === 1
        && sourceListingId && /^[A-Za-z0-9-]+$/.test(sourceListingId) && title
        ? {
          sourceListingId, listingUrl: url.href, title,
          propertyType: text(cells.eq(1).text()),
          address: [text(cells.eq(3).text()), text(cells.eq(4).text())].filter(Boolean).join(", ") || undefined,
          // The table does not label tenure. Keep the offer ID as published.
          location: text(cells.eq(0).text()),
        } : undefined);
    });
    return cards;
  }

  const optionsByKey: Record<string, { selector: string; host: string; link: string; path: RegExp }> = {
    "blanca-commercial": { selector: ".properties-collection-item", host: "blancacre.com", link: 'a[fs-list-field="title"]', path: /^\/properties\/([a-z0-9-]+)\/?$/ },
    bwe: { selector: ".card-available-properties", host: "bwe.com", link: ".card-footer-link a", path: /^\/available-property\/([a-z0-9-]+)\/?$/ },
    dahlem: { selector: ".properties-list .property-item-info", host: "www.dahlem.com", link: 'a[data-action="goToDetail"]', path: /^\/properties\/([a-z0-9-]+)\/?$/ },
  };
  const options = optionsByKey[key];
  if (!options) throw new Error("Unknown public candidate parser");
  $(options.selector).each((_, element) => {
    const card = $(element);
    const link = card.find(options.link);
    const url = listingUrl(link.attr("href"), pageUrl, options.host);
    const sourceListingId = url && !url.search ? options.path.exec(url.pathname)?.[1] : undefined;
    const field = (selector: string) => text(card.find(selector).first().text());
    const title = key === "blanca-commercial" ? text(link.text())
      : field(key === "bwe" ? ".property-loan-amount" : "h2");
    if (!url || !sourceListingId || !title || link.length !== 1) {
      cards.push(undefined);
      return;
    }
    const identity = { sourceListingId, listingUrl: url.href, title };
    if (key === "blanca-commercial") {
      cards.push({
        ...identity,
        address: field('[fs-list-field="address"]'),
        propertyType: field('[fs-list-field="property"]'),
        transactionLabel: field('[fs-list-field="transaction"]'),
        sizeBands: card.find('[fs-list-field="property-square-footage"]').map((_, node) => $(node).text().trim()).get(),
      });
    } else if (key === "bwe") {
      cards.push({
        ...identity,
        location: field(".property-location"),
        propertyType: field(".property-loan-details"),
        statusLabel: field(".property-label"),
      });
    } else {
      const facts = new Map(card.find(".property-list-info li").map((_, node) => {
        const match = /^([^:]+):\s*(.*)$/.exec($(node).text().trim());
        return match ? [[match[1], match[2]] as const] : [];
      }).get());
      cards.push({
        ...identity,
        address: facts.get("Location"),
        sizeText: facts.get("Size"),
        priceText: facts.get("Price"),
        propertyType: facts.get("Property Type"),
        transactionLabel: card.parent().attr("class")?.trim() || undefined,
      });
    }
  });
  return cards;
}

export async function samplePublicCandidate(key: string, max: number, fetchImpl: typeof fetch = fetch) {
  const pageUrl = candidateUrls.get(key);
  if (!pageUrl) throw new Error("Unknown public sample candidate");
  if (!Number.isSafeInteger(max) || max < 1 || max > 10) throw new Error("Invalid public sample cap");
  const signal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  const deadlineAt = performance.now() + REQUEST_TIMEOUT_MS;
  const response = await fetchImpl(pageUrl, {
    redirect: "manual",
    cache: "no-store",
    signal,
    headers: { Accept: "text/html", "User-Agent": "Agentic Assets CRE candidate sampler (+https://agenticassets.ai)" },
  });
  if (response.status !== 200 || response.url !== pageUrl || !response.body
    || !/^text\/html(?:\s*;|$)/i.test(response.headers.get("content-type") ?? "")
    || response.headers.has("retry-after") || response.headers.get("cf-mitigated") === "challenge") {
    if (!await cancelResponseBody(response.body, 1000)) throw new Error("Candidate response cleanup unsettled");
    throw new Error(`Candidate page unavailable (HTTP ${response.status})`);
  }
  const reader = response.body.getReader();
  let html: string;
  try {
    html = await readBoundedUtf8(reader, { maxBytes: MAX_HTML_BYTES, signal, deadlineAt });
  } catch (error) {
    if (!await settleResponseBodyRead(reader, error, 1000)) throw new Error("Candidate response read cleanup unsettled");
    throw error;
  } finally {
    reader.releaseLock();
  }
  if (possibleChallengeHeader(html)) throw new Error("Candidate page returned an access challenge");
  const observedAt = observationNow();
  const cards = readCards(key, html, pageUrl);
  if (!cards.length) throw new Error("Candidate page has no recognized listing cards");
  const counts = new Map<string, number>();
  for (const card of cards) {
    if (card) counts.set(card.sourceListingId, (counts.get(card.sourceListingId) ?? 0) + 1);
  }
  const held = [];
  const samples = [];
  for (const [occurrence, card] of cards.entries()) {
    if (!card || counts.get(card.sourceListingId) !== 1) {
      held.push({ occurrence, sourceListingId: card?.sourceListingId, reason: card ? "duplicate_listing_id" : "invalid_listing_card" });
    } else if (samples.length < max) {
      samples.push({ ...card, sourcePageUrl: pageUrl, observedAt });
    }
  }
  return {
    pageUrl, observedAt,
    decodedHtmlSha256: createHash("sha256").update(html, "utf8").digest("hex"),
    pageRowCount: cards.length,
    held, samples,
  };
}
