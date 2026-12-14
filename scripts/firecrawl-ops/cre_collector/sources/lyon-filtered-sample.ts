import * as cheerio from "cheerio";
import { observationNow } from "../lib/observation-clock.js";
import { isSourceChallengeShell } from "../lib/source-page-context/index.js";
import type { SourceResult, Tx } from "../types.js";
import { LyonSearchAccessError, LyonSearchHttpError } from "./lyon-search-headers.js";
import { projectLyonSearch } from "./lyon-search-observation.js";
import {
  LYON_SEARCH_URLS, LyonStahlRetryableFetchError, lyonStahlFetchText, lyonStahlPacedFetch, lyonStahlProviderIdentity, parseLyonStahlDetail,
} from "./lyon-stahl.js";

const DETAIL_LIMIT_PER_FILTER = 6;
// Includes up to ten seconds waiting for the next permitted request start.
// Leave time to settle the last response and serialize before the CLI cutoff.
const REQUEST_DEADLINE_MS = 25_000;
const LAST_START_MS = 205_000;

function observedCardFields(row: Record<string, unknown>) {
  return Object.fromEntries(
    ["title", "address", "status", "sale_price", "rent", "closing_date"].flatMap(key => {
      const value = row[key];
      return value === null || typeof value === "number" || typeof value === "string"
        ? [[key, value]] : [];
    })
  );
}

type VisibleTransactionEvidence = {
  source: "property_features" | "property_description";
  transaction: Tx | null;
  text: string;
};

function visibleText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

const tenantIncomePhrases = [
  { kind: "occupancy", pattern: /\b(?:(?:previously|formerly|historically|projected|not)\s+)?(?:fully occupied(?:,? \d{1,3}-tenant)?|\d{1,3}(?:\.\d{1,2})?% occupancy)\b/gi },
  { kind: "existing_tenant_lease_structure", pattern: /\b(?:long[- ]term|existing|in[- ]place) tenants? (?:on|under|with) (?:an? )?(?:NNN|triple[- ]net|modified gross|gross) leases?(?: structure)?\b/gi },
  { kind: "in_place_rental_income", pattern: /\b(?:(?:previously|historically|projected|estimated|pro forma) )?in[- ]place (?:annual|monthly) (?:base )?rent(?:al income)?(?: of|:)? \$\s*\d[\d,]{0,14}(?:\.\d{2})?\b/gi },
] as const;

function tenantIncomeEvidence($: cheerio.CheerioAPI, header: ReturnType<cheerio.CheerioAPI>) {
  const sections = [
    { selector: "section.highlights", heading: "Investment Highlights", source: "property_highlights" },
    { selector: "section.description", heading: "Executive Summary", source: "property_description" },
  ] as const;
  const property = header.closest(".singleLeftProperties");
  return sections.flatMap(({ selector, heading, source }) => {
    const section = property.find(selector).filter((_, element) =>
      visibleText($(element).find("h2, h3, h4").first().text()).replace(/:$/, "").toLowerCase() === heading.toLowerCase()).first();
    const segments = source === "property_highlights" ? section.find("li") : section.contents();
    const text = visibleText(segments.toArray().map(element => $(element).text()).join(" ")).slice(0, 4000);
    return tenantIncomePhrases.flatMap(({ kind, pattern }) =>
      Array.from(new Set(Array.from(text.matchAll(pattern), match => match[0]))).slice(0, 2)
        .map(quote => ({ source, kind, text: quote }))
    );
  });
}

function observeVisibleDetail(html: string, url: string, transaction: Tx, lyonStahlPostId: string, detailObservedAt: string) {
  const $ = cheerio.load(html);
  $("script, style, noscript, template, [hidden], [aria-hidden='true']").remove();
  const header = $(".singleLeftProperties .propertyShortDesc").first();
  const title = visibleText(header.find("h2").first().text()).slice(0, 250);
  if (!title) return null;

  const visibleTransactionEvidence: VisibleTransactionEvidence[] = [];
  for (const feature of header.closest(".row.marginsm").find(".property-features-sec > li").toArray()) {
    const label = visibleText($(feature).children("strong").first().text());
    if (!/^(?:Sale Price|Lease Rate|Rent|Rental Rate):$/i.test(label)) continue;
    const text = visibleText($(feature).text());
    const value = text.slice(label.length).trim();
    if (!value) continue;
    const leaseRate = /^(?:Lease Rate|Rent|Rental Rate):$/i.test(label)
      || (/\b(?:SF|RSF|sq(?:uare)?\.?\s*(?:ft|feet|foot))\b/i.test(value)
        && /(?:\b(?:monthly|annually|yearly|per month|per year)\b|\/\s*(?:yr|mo)\b)/i.test(value));
    const salePrice = /^Sale Price:$/i.test(label) && /^\$\s*\d[\d,]*(?:\.\d{2})?$/.test(value);
    visibleTransactionEvidence.push({
      source: "property_features", transaction: leaseRate ? "lease" : salePrice ? "sale" : null,
      text: text.slice(0, 250),
    });
    if (visibleTransactionEvidence.length === 4) break;
  }
  const description = visibleText($(".singleLeftProperties .description-text, .singleLeftProperties .marketingRemarks .remarks")
    .slice(0, 4).toArray().map(element => $(element).text()).join(" ")).slice(0, 4000);
  const explicit = /\b(?:available|offered) for (sale|lease)(?:\s*(?:or|and|\/)\s*(?:for\s+)?(sale|lease))?\b/gi;
  for (const match of description.matchAll(explicit)) {
    const start = Math.max(0, match.index - 60);
    const text = description.slice(start, match.index + match[0].length + 60);
    const qualified = /\b(?:not|never|no longer|previously|formerly)\b[^,.!?;]{0,35}$/i
      .test(description.slice(start, match.index));
    const tenures = qualified ? [null] : [match[1], match[2]].filter(Boolean).map(value => value.toLowerCase() as Tx);
    for (const tenure of new Set(tenures)) {
      visibleTransactionEvidence.push({ source: "property_description", transaction: tenure, text });
    }
    if (visibleTransactionEvidence.length >= 8) break;
  }
  const tenures = new Set(visibleTransactionEvidence.map(evidence => evidence.transaction).filter(Boolean));
  return {
    url, lyonStahlPostId, detailObservedAt, title,
    location: visibleText(header.find("i.fa-map-marker + strong").first().text()).slice(0, 200) || null,
    currentMarketStatus: null,
    oppositeFilterEvidence: tenures.size > 0 && !tenures.has(transaction),
    visibleTransactionEvidence,
    tenantIncomeEvidence: tenantIncomeEvidence($, header),
  };
}

/** Compare bounded public filter results with detail evidence without claiming inventory or status. */
export async function sampleLyonStahl(max: number) {
  const lastStart = performance.now() + LAST_START_MS;
  const paced = lyonStahlPacedFetch();
  const results = [];
  const details = [];
  let stopped = false;
  const held: unknown[] = [];
  const urlsByNativeIdentity = new Map<string, Set<string>>();
  const detailLimit = Math.min(max, DETAIL_LIMIT_PER_FILTER);
  for (const tx of ["sale", "lease"] as const) {
    let responseText: string;
    try {
      responseText = await lyonStahlFetchText(LYON_SEARCH_URLS[tx], "search", paced, REQUEST_DEADLINE_MS, undefined, 1);
    } catch (error) {
      held.push({
        transaction: tx, reason: "filter_not_observed",
        ...(error instanceof LyonSearchHttpError || error instanceof LyonSearchAccessError ? { status: error.status } : {}),
      });
      if (error instanceof LyonSearchHttpError || error instanceof LyonStahlRetryableFetchError) continue;
      // Do not try another route after a refusal or unknown settlement.
      stopped = true;
      break;
    }
    let projected;
    try {
      projected = projectLyonSearch([{ filter: tx, observedAt: observationNow(), responseText }]);
    } catch {
      held.push({ transaction: tx, reason: "filter_not_valid" });
      continue;
    }
    const cards: Array<Record<string, unknown>> = JSON.parse(responseText);
    const [{ endpoint, observedAt, responseTextSha256 }] = projected.snapshots;
    const selected = projected.candidates.slice(0, detailLimit);
    // The detail cap limits requests. Preserve all identifiable cards already
    // returned, including disagreements between repeated card occurrences.
    const cardEvidence = projected.candidates.map(({ url, sourceIdentity, identityConflict, occurrences }) => ({
      identityConflict,
      url, sourceIdentity, cardIndexes: occurrences.map(({ index }) => index),
      fields: observedCardFields(cards[occurrences[0].index]),
      ...(occurrences.length > 1 && {
        repeatedFields: occurrences.slice(1).map(({ index }) => observedCardFields(cards[index])),
      }),
      detailIdentity: null as { lyonStahlPostId: string; detailObservedAt: string } | null,
    }));
    held.push(...projected.held.map(({ index, reason }) => ({
      transaction: tx, cardIndex: index, reason,
      ...(reason === "invalid_permalink" && { fields: observedCardFields(cards[index]) }),
    })));

    const listings: SourceResult["listings"] = [];
    const detailObservations: NonNullable<ReturnType<typeof observeVisibleDetail>>[] = [];
    results.push({
      transaction: tx,
      method: "Lyon Stahl public property filter and selected details",
      combinedProviderTotal: null,
      pageRowCount: cards.length,
      filterEvidence: { endpoint, observedAt, responseTextSha256, cardEvidence, detailObservations },
      listings,
    });
    details.push(selected.map((candidate, index) => ({
      tx, candidate, card: cardEvidence[index], observedAt, listings, detailObservations, index,
    })));
  }
  // Capture both inventories first, then alternate details so a slow or
  // refused property cannot hide all evidence from the second filter.
  const work = details.flat().sort((a, b) => a.index - b.index);
  for (const { tx, candidate, card, observedAt, listings, detailObservations } of work) {
    const row = { transaction: tx, url: candidate.url };
    if (stopped || performance.now() >= lastStart) {
      held.push({ ...row, reason: "detail_not_attempted" });
      continue;
    }
    if (candidate.identityConflict || candidate.sourceIdentity.kind !== "property_path") {
      held.push({ ...row, reason: "detail_path_unresolved" });
      continue;
    }
    let html: string;
    try {
      html = await lyonStahlFetchText(candidate.url, "sample_detail", paced, REQUEST_DEADLINE_MS, undefined, 1);
    } catch (error) {
      const status = error instanceof LyonSearchHttpError || error instanceof LyonSearchAccessError ? error.status : undefined;
      held.push({ ...row, reason: "detail_request_failed", ...(status === undefined ? {} : { status }) });
      // Only advance after the transport has confirmed settlement. A
      // declined request or unresolved cancellation still stops this host.
      stopped = !(error instanceof LyonStahlRetryableFetchError ||
        (error instanceof LyonSearchHttpError && [404, 410].includes(error.status)));
      continue;
    }
    if (isSourceChallengeShell(html)) {
      held.push({ ...row, reason: "detail_challenge_or_error" });
      stopped = true;
      continue;
    }
    const detailObservedAt = observationNow();
    const lyonStahlPostId = lyonStahlProviderIdentity(html, candidate.url);
    if (lyonStahlPostId) {
      card.detailIdentity = { lyonStahlPostId, detailObservedAt };
      const urls = urlsByNativeIdentity.get(lyonStahlPostId) ?? new Set<string>();
      urls.add(candidate.url);
      urlsByNativeIdentity.set(lyonStahlPostId, urls);
      const observation = observeVisibleDetail(html, candidate.url, tx, lyonStahlPostId, detailObservedAt);
      if (observation) detailObservations.push(observation);
    }
    let detail;
    try {
      detail = parseLyonStahlDetail(html, candidate.url, tx, { inventoryObservedAt: observedAt, detailObservedAt, strict: true });
    } catch {
      held.push({ ...row, reason: "detail_not_qualified" });
      continue;
    }
    if (detail.kind === "accepted") listings.push(detail.listing);
    else held.push({ ...row, reason: "detail_not_qualified", detail });
  }
  for (const result of results) {
    const { transaction, filterEvidence } = result;
    result.listings = result.listings.filter(listing => {
      if (urlsByNativeIdentity.get(listing.lyonStahlPostId)?.size === 1) return true;
      held.push({ transaction, reason: "detail_identity_conflict", listing });
      return false;
    });
    filterEvidence.detailObservations = filterEvidence.detailObservations.filter(observation => {
      if (urlsByNativeIdentity.get(observation.lyonStahlPostId)?.size === 1) return true;
      held.push({ transaction, reason: "visible_detail_identity_conflict", observation });
      return false;
    });
  }
  return { results, held };
}
