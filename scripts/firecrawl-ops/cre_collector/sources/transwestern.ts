import { observationNow } from "../lib/observation-clock.js";
import { publishTranswesternParsedPage } from "../lib/source-evidence/transwestern-page.js";
import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { NativeEvidenceTerminalError } from "../lib/source-evidence/terminal-error.js";
// sources/transwestern.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import * as cheerio from "cheerio";
import { brokerRef } from "../lib/broker.js";
import { CONCURRENCY, TRANSWESTERN_DETAIL_REUSE_MAX_BYTES } from "../lib/config.js";
import { decodeHtmlEntities, dedupeStrings, titleFromFilename } from "../lib/html.js";
import { scrapeDoc, scrapeJson, scrapeRawWithObservation } from "../lib/scrape.js";
import { harvestDetail } from "../lib/harvest.js";
import { detailObservation, refreshGenerationId, refreshStartedAt, requireFreshDetails } from "../lib/freshness.js";
import { DetailObservation, ScrapedDoc, SourceResult, Tx } from "../types.js";
import { clean, num, pmap, prune } from "../lib/util.js";
import { parseLeaseRate, normBuildingClass, acresToSf } from "../lib/parse.js";
import { canonicalTranswesternUrl, TRANSWESTERN_HOST, transwesternDetailUrl } from "./pure/transwestern-identity.js";
import { requireUniqueTranswesternPlaceholderIdentity, transwesternIdentityTuple, transwesternPrimaryIdentityMatches } from "./pure/transwestern-published-identity.js";
import { proveTranswesternPublishedIdentity, requireCurrentTranswesternPublishedProof, TranswesternPublishedIdentityProof } from "./transwestern-published-identity.js";
import { filterTranswesternImages, transwesternPropertyImage } from "./pure/transwestern-images.js";
import { transwesternFieldObservations } from "./pure/transwestern-field-observations.js";
import { transwesternBuildingFacts } from "./pure/transwestern-building-facts.js";
import { transwesternDocumentMediaObservations } from "./pure/transwestern-document-media-observations.js";
import { transwesternConcealed, transwesternPropertyPanel } from "./pure/transwestern-property-panel.js";
import TurndownService from "turndown";


// --- Transwestern: public properties GET feed plus detail enrichment ---

export { canonicalTranswesternUrl, TRANSWESTERN_HOST, transwesternDetailUrl } from "./pure/transwestern-identity.js";
export const TRANSWESTERN_BUCKETS: Record<Tx, string[]> = {
  sale: ["Sale", "Sale or Lease"],
  lease: ["Lease", "Sublease", "Sale or Lease"],
};

type TranswesternDetailReuse = {
  responses: Map<string, { doc: ScrapedDoc; observed: DetailObservation }>;
  generation: string;
  started: string;
  availableBytes: number;
  skippedByBudget: number;
  hits: number;
};

function sharedDetailKey(row: any, bucket: string, url: string): string | null {
  if (bucket !== "Sale or Lease" || typeof row.PageUrl !== "string" || row.PageUrl !== clean(row.PageUrl) || row.PageUrl === "-") return null;
  try { transwesternIdentityTuple(row); } catch { return null; }
  return JSON.stringify([url, row.PageUrl, row.BuildingName, row.FullAddress, row.City, row.State, row.ZipCode]);
}

export function transwesternFeedUrl(bucket: string): string {
  const params = new URLSearchParams({
    call: "ajax",
    search: "",
    Latitude: "",
    Longitude: "",
    DealsType: bucket,
    PropertyType: "0",
    MetroName: "",
    SubTypeIDs: "",
    TenancyTypes: "",
    CheckLeed: "false",
    IsEnergyStar: "false",
    MinPrice: "",
    MaxPrice: "",
    MinSize: "",
    MaxSize: "",
    SortType: "asc",
    SortColumn: "",
    class: "",
    TotalLotSizeMin: "",
    TotalLotSizeMax: "",
    NoOfUnitsMin: "",
    NoOfUnitsMax: "",
  });
  return `${TRANSWESTERN_HOST}/properties?${params.toString()}`;
}


export function transwesternTransactionType(bucket: string): string {
  if (/sale or lease/i.test(bucket)) return "Sale/Lease";
  if (/sublease/i.test(bucket)) return "Sublease";
  if (/lease/i.test(bucket)) return "Lease";
  return "Sale";
}

export function transwesternSizeText(row: any): string | null {
  const size = num(Number(row.PropertySize));
  return size ? `${size.toLocaleString("en-US")} SF` : null;
}

export function transwesternPriceText(row: any, tx: Tx): string | null {
  const price = num(Number(row.Price));
  if (!price) return tx === "sale" ? "Contact broker for pricing" : null;
  return `$${price.toLocaleString("en-US")}`;
}

export function transwesternCapTruncated(
  max: number,
  emitted: number,
  knownInventory: number
): boolean {
  return Number.isFinite(max) && emitted < knownInventory;
}

export function parseTranswesternFacts($: cheerio.CheerioAPI): Record<string, string> {
  const facts: Record<string, string> = {};
  $("li, .property-detail li, .property-facts li").each((_, el) => {
    const label = clean($(el).find("b,strong").first().text()?.replace(/:$/, ""));
    if (!label) return;
    const value = clean($(el).text().replace($(el).find("b,strong").first().text(), ""));
    if (value) facts[label] = value.replace(/^:\s*/, "");
  });
  return facts;
}

export function parseTranswesternAvailability($: cheerio.CheerioAPI): any[] {
  const rows: any[] = [];
  $("#tblAvailability tr").each((_, tr) => {
    const cells = $(tr)
      .find("th,td")
      .map((__, td) => clean($(td).text()))
      .get()
      .filter(Boolean);
    if (cells.length < 2 || /suite/i.test(cells.join(" ")) && $(tr).find("th").length) return;
    rows.push({
      suite: cells[0] ?? null,
      size: cells[1] ?? null,
      rate: cells[2] ?? null,
      type: cells[3] ?? null,
      raw: cells,
    });
  });
  return rows;
}

function extractTranswesternContacts($: cheerio.CheerioAPI): any[] {
  const contactsByKey = new Map<string, any>();
  $(".PropertyVcard .v-card, .v-card").each((_, el) => {
    const card = $(el);
    const profileUrl = canonicalTranswesternUrl(
      card.find('a[href^="/"]:not([href*="vcard-generator"])').first().attr("href") ?? null
    );
    const vcardUrl = canonicalTranswesternUrl(
      card.find('a[href*="vcard-generator"]').first().attr("href") ?? null
    );
    const avatarUrl = canonicalTranswesternUrl(card.find("img").first().attr("src") ?? null);
    const phone =
      clean(card.find('a[href^="tel:"]').first().text()) ??
      clean(card.text().match(/(\+?1?\s*\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4})/)?.[1] ?? null);
    const email = clean(card.find('a[href^="mailto:"]').first().attr("href")?.replace(/^mailto:/i, ""));
    const linkText = clean(
      card.find('a[href^="/"]:not([href*="vcard-generator"])').first().text()
    );
    const name =
      clean(card.find(".name, .broker-name, h3, h4").first().text()) ??
      linkText ??
      clean(card.find("strong").first().text());
    const title =
      clean(card.find(".title, .job-title").first().text()) ??
      clean(
        card
          .text()
          .split("\n")
          .map((s) => s.trim())
          .find((s) => /associate|director|broker|principal|vice president|managing/i.test(s)) ??
          null
      );
    const key = profileUrl ?? vcardUrl ?? email ?? name;
    if (!key) return;
    contactsByKey.set(key, {
      name,
      title,
      email,
      phone,
      company: "Transwestern",
      profileUrl,
      avatarUrl,
      vcardUrl,
    });
  });
  return [...contactsByKey.values()].filter(
    (c) => c.name || c.email || c.phone || c.profileUrl || c.avatarUrl || c.vcardUrl
  );
}

function extractTranswesternDocuments(doc: ScrapedDoc, $: cheerio.CheerioAPI): any[] {
  const candidates: string[] = [];
  $('#tblAttachments a[href], a.download-att-btn[href], a.download-flyer-btn[href], a[href$=".pdf"], a[href*=".pdf"], a[href*="twurls.com"]').each(
    (_, el) => {
      const href = $(el).attr("href") ?? null;
      // A same-page anchor (the "Download flyer" button's `#property-downloads`) points into
      // this page, not at a file; resolving it against the site host would attach the home page.
      if (href?.trim().startsWith("#")) return;
      const u = canonicalTranswesternUrl(href);
      if (u) candidates.push(u);
    }
  );
  for (const link of doc.links ?? []) {
    if (/\.pdf(?:\?|$)|twurls\.com/i.test(link)) {
      const u = canonicalTranswesternUrl(link);
      if (u) candidates.push(u);
    }
  }
  // Footer notices and service pages (TREC PDFs, privacy policy, /service/ pages) are not
  // dropped here: harvestDetail() re-harvests the same links from doc.links, so the one
  // filter is the shared lib/document-boilerplate.ts rule list, applied in its document sink.
  return dedupeStrings(candidates).map((url) => ({ name: titleFromFilename(url), url }));
}

function extractTranswesternPhotos($: cheerio.CheerioAPI, feedImage: string | null): string[] {
  const candidates: Array<string | null> = [feedImage];
  $('.photos-list a.chocolat-image[href], a.chocolat-image[href], a[href*="/images/"], img[src*="/images/"]').each(
    (_, el) => {
      candidates.push(canonicalTranswesternUrl($(el).attr("href") ?? $(el).attr("src") ?? null));
    }
  );
  // Keep image candidates until the final source-role filter can record why a
  // template resource is excluded, including when doc.images is present/empty.
  return dedupeStrings(candidates).filter((url) => !/\.pdf(?:\?|$)/i.test(url));
}

function transwesternDetailCover($: cheerio.CheerioAPI, feedImage: string | null, gallery: readonly string[]) {
  const feed = transwesternPropertyImage(feedImage);
  if (feed?.size !== "s") return null;
  const banner = $("section.property-dtl-bnr");
  const style = banner.length === 1 ? banner.attr("style") : undefined;
  const background = /^\s*background-image:\s*url\(\s*(?:"([^"]+)"|'([^']+)'|([^'"\s)]+))\s*\)\s*;?\s*$/.exec(style ?? "");
  const bannerUrl = background?.[1] ?? background?.[2] ?? background?.[3];
  for (const url of bannerUrl ? [bannerUrl, ...gallery] : gallery) {
    const candidate = transwesternPropertyImage(url);
    if (candidate?.asset === feed.asset && candidate.size === "t") return { url, asset: feed.asset };
  }
  return null;
}

// Lift structured fields out of the Transwestern property-facts label/value map
// onto the shared listing vocabulary keys that cre_ingest.to_row maps into the
// existing cre_listings columns (year_built, units, floors, parking_spaces,
// zoning). Case-insensitive label match; only emits a key when a clean numeric /
// text value is present, so a sparse facts block never fabricates a column.
export function transwesternStructured(facts: Record<string, string>): {
  yearBuilt?: number;
  units?: number;
  floors?: number;
  parkingSpaces?: number;
  zoning?: string;
} {
  const byLabel = (re: RegExp): string | null => {
    for (const [label, value] of Object.entries(facts)) {
      if (re.test(label)) {
        const v = clean(value);
        if (v) return v;
      }
    }
    return null;
  };
  const intOf = (s: string | null): number | undefined => {
    if (!s) return undefined;
    const m = s.replace(/,/g, "").match(/-?\d+(?:\.\d+)?/);
    const n = m ? Number(m[0]) : NaN;
    return Number.isFinite(n) && n !== 0 ? n : undefined;
  };
  const out: {
    yearBuilt?: number;
    units?: number;
    floors?: number;
    parkingSpaces?: number;
    zoning?: string;
  } = {};
  const yb = intOf(byLabel(/year\s*built|built/i));
  if (yb && yb > 1700 && yb < 2100) out.yearBuilt = yb;
  const units = intOf(byLabel(/\b(?:no\.?\s*of\s*)?units\b|number\s*of\s*units/i));
  if (units) out.units = units;
  const floors = intOf(byLabel(/\bfloors?\b|\bstories\b|\bno\.?\s*of\s*floors\b/i));
  if (floors) out.floors = floors;
  const parking = intOf(byLabel(/parking\s*(?:spaces|spots|stalls)?/i));
  if (parking) out.parkingSpaces = parking;
  const zoning = byLabel(/\bzoning\b/i);
  if (zoning) out.zoning = zoning;
  return out;
}

// ---------------------------------------------------------------------------
// Phase-2 Data-Lift: lift recoverable scalars from transwesternFacts +
// availability[] into the contract camelCase vocabulary (Section B).
// Called at detail-scrape time after parseTranswesternFacts / parseTranswesternAvailability.
// Never duplicates fields already set by transwesternStructured (yearBuilt/units/floors/
// parkingSpaces/zoning). additive-only: returns undefined on absent fields.
// ---------------------------------------------------------------------------

// Vocabulary for the lease-rate-type token scan (gap doc: FSG/NNN/MG/IG/'Absolute Net').
const LEASE_TYPE_VOCAB: Array<{ re: RegExp; token: string }> = [
  { re: /modified\s+gross|mod\s+gross/i, token: "modified_gross" },
  { re: /full\s+service|\bfsg\b/i, token: "full_service" },
  { re: /nnn|triple\s+net/i, token: "nnn" },
  // "Absolute Net" is a TW-specific alias for NNN.
  { re: /absolute\s+net/i, token: "nnn" },
  // "IG" (industrial gross) or bare "Gross".
  { re: /\bgrosse?\b|\big\b/i, token: "gross" },
];

// Threshold for the Land Area (ac) unit guard.
// Values >= this are almost certainly already in SF (e.g. 29,185 SF is not 29,185 acres).
// A legitimate large acreage above ~10,000 acres would be extremely rare for a commercial listing.
const LAND_AREA_ACRES_THRESHOLD = 10000;

export interface TranswesternScalars {
  buildingClass?: string | null;
  clearHeightFt?: number | null;
  dockDoors?: number | null;
  driveInDoors?: number | null;
  powerService?: string | null;
  railServed?: boolean | null;
  apn?: string | null;
  lotSf?: number | null;
  minDivisibleSf?: number | null;
  maxDivisibleSf?: number | null;
  availableSf?: number | null;
  leaseRateMin?: number | null;
  leaseRateMax?: number | null;
  leaseRateType?: string | null;
  canonicalUrl?: string | null;
  extraFacts?: Record<string, string | number> | null;
}

/**
 * Lift Phase-2 recoverable scalar fields from transwesternFacts + availability[].
 *
 * Contract semantics:
 * - buildingClass: normBuildingClass(facts['Class']); A/B/C/D or null.
 * - clearHeightFt: first numeric in facts['Clear Height(max)'] or 'Clear Height(min)'.
 * - dockDoors: facts['Docks'] integer.
 * - driveInDoors: facts['Grade Level Doors'] integer.
 * - powerService: facts['Power'] clean text.
 * - railServed: facts['Rail'] -> true when 'yes'/truthy non-'no'; false when 'No'; null when absent.
 * - apn: facts['Parcel'] clean text.
 * - lotSf: facts['Land Area (ac)'] converted x43560 ONLY when the value looks like acres
 *   (< LAND_AREA_ACRES_THRESHOLD), else null (DQ guard: 29,185 is plainly SF, not acres).
 * - minDivisibleSf/maxDivisibleSf: min/max over availability[].size (comma-stripped numeric).
 * - availableSf: sum of availability[].size where type does NOT contain 'sale'.
 * - leaseRateMin/Max: min/max over availability[].rate where type NOT sale AND parsed $/SF < 1000.
 * - leaseRateType: first matching vocabulary token across all availability[].raw[] strings
 *   (vocabulary-matched, not hardcoded by index).
 * - canonicalUrl: the listing url field.
 * - extraFacts: long-tail facts (Year Renovated, Typical Floor Size, Elevators, Yard, Crane).
 */
export function liftTranswesternScalars(
  facts: Record<string, string>,
  availability: Array<{ raw?: string[]; rate?: string | null; size?: string | null; type?: string | null }>,
  url: string | null
): TranswesternScalars {
  const out: TranswesternScalars = {};

  // --- Helper: look up a fact label (case-insensitive regex match) ---
  const byLabel = (re: RegExp): string | null => {
    for (const [label, value] of Object.entries(facts)) {
      if (re.test(label)) {
        const v = clean(value);
        if (v) return v;
      }
    }
    return null;
  };

  // --- Helper: parse a plain integer from a string (no-zero) ---
  const intOf = (s: string | null): number | null => {
    if (!s) return null;
    const m = s.replace(/,/g, "").match(/^-?\d+(?:\.\d+)?/);
    if (!m) return null;
    const n = Number(m[0]);
    return Number.isFinite(n) && n > 0 ? Math.round(n) : null;
  };

  // --- Helper: parse a plain float (for clear height) ---
  const floatOf = (s: string | null): number | null => {
    if (!s) return null;
    const m = s.replace(/,/g, "").match(/([0-9]+(?:\.[0-9]+)?)/);
    if (!m) return null;
    const n = Number(m[1]);
    return Number.isFinite(n) && n > 0 ? n : null;
  };

  // 1. buildingClass
  const rawClass = byLabel(/^class$/i);
  if (rawClass !== null) {
    out.buildingClass = normBuildingClass(rawClass);
  }

  // 2. clearHeightFt (prefer max; fall back to min)
  const rawCHMax = byLabel(/clear\s*height\s*\(max\)/i) ?? byLabel(/clear\s*height\s*\(min\)/i) ?? byLabel(/clear\s*height/i) ?? byLabel(/ceiling\s*height/i);
  if (rawCHMax !== null) {
    out.clearHeightFt = floatOf(rawCHMax);
  }

  // 3. dockDoors
  const rawDocks = byLabel(/^docks?$/i);
  if (rawDocks !== null) {
    out.dockDoors = intOf(rawDocks);
  }

  // 4. driveInDoors (grade level = drive-in)
  const rawGrade = byLabel(/grade\s*level\s*doors?/i);
  if (rawGrade !== null) {
    out.driveInDoors = intOf(rawGrade);
  }

  // 5. powerService
  const rawPower = byLabel(/^power$/i);
  if (rawPower !== null) {
    out.powerService = rawPower;
  }

  // 6. railServed
  const rawRail = byLabel(/^rail$/i);
  if (rawRail !== null) {
    const lower = rawRail.toLowerCase();
    out.railServed = lower === "no" ? false : lower === "yes" || lower === "true" ? true : null;
  }

  // 7. apn (Parcel)
  const rawParcel = byLabel(/^parcel$/i);
  if (rawParcel !== null) {
    out.apn = rawParcel;
  }

  // 8. lotSf: Land Area (ac) with unit guard
  const rawLandArea = byLabel(/^land\s*area\s*\(ac\)$/i);
  if (rawLandArea !== null) {
    // Strip commas to get the numeric value for the threshold check.
    const numericStr = rawLandArea.replace(/,/g, "");
    const numericVal = Number(numericStr.match(/([0-9]+(?:\.[0-9]+)?)/)?.[1] ?? "NaN");
    if (Number.isFinite(numericVal) && numericVal > 0 && numericVal < LAND_AREA_ACRES_THRESHOLD) {
      // Looks like a real acreage; convert to SF.
      // acresToSf handles "29.2" and "29.2 ac" equally.
      out.lotSf = acresToSf(rawLandArea) ?? acresToSf(`${numericStr} ac`);
    }
    // If >= threshold (e.g. "29,185"), the value is almost certainly already SF -> suppress.
  }

  // 9-11. Availability-derived fields: minDivisibleSf, maxDivisibleSf, availableSf, rates, type
  const sizesAll: number[] = [];
  const sizesLease: number[] = [];
  const leaseRates: number[] = [];
  let leaseRateType: string | null = null;

  for (const avRow of availability) {
    const rawSize = clean(avRow.size ?? null);
    const rawType = clean(avRow.type ?? null) ?? "";
    const isSaleType = /sale/i.test(rawType);

    // Parse size (comma-stripped integer)
    if (rawSize) {
      const sf = intOf(rawSize.replace(/\s*sf\b/i, ""));
      if (sf !== null && sf > 0) {
        sizesAll.push(sf);
        if (!isSaleType) sizesLease.push(sf);
      }
    }

    // Parse lease rate (only for non-sale rows)
    if (!isSaleType) {
      const rawRate = clean(avRow.rate ?? null);
      if (rawRate) {
        const parsed = parseLeaseRate(rawRate);
        if (parsed.min !== null && parsed.min < 1000) {
          leaseRates.push(parsed.min);
        }
        if (parsed.max !== null && parsed.max < 1000) {
          leaseRates.push(parsed.max);
        }
      }

      // Scan all tokens in raw[] for a lease-type vocabulary match (index-agnostic)
      if (leaseRateType === null && avRow.raw && avRow.raw.length > 0) {
        for (const cell of avRow.raw) {
          const cellStr = clean(cell);
          if (!cellStr) continue;
          for (const { re, token } of LEASE_TYPE_VOCAB) {
            if (re.test(cellStr)) {
              leaseRateType = token;
              break;
            }
          }
          if (leaseRateType !== null) break;
        }
      }
    }
  }

  if (sizesAll.length > 0) {
    out.minDivisibleSf = Math.min(...sizesAll);
    out.maxDivisibleSf = Math.max(...sizesAll);
  }
  if (sizesLease.length > 0) {
    out.availableSf = sizesLease.reduce((a, b) => a + b, 0);
  }
  if (leaseRates.length > 0) {
    out.leaseRateMin = Math.min(...leaseRates);
    out.leaseRateMax = Math.max(...leaseRates);
    // When min == max (single rate), set max to null (no range).
    if (out.leaseRateMax === out.leaseRateMin) out.leaseRateMax = null;
  }
  if (leaseRateType !== null) {
    out.leaseRateType = leaseRateType;
  }

  // 12. canonicalUrl
  const cu = clean(url);
  if (cu) out.canonicalUrl = cu;

  // 13. extraFacts: long-tail fields with no discrete contract column
  const EXTRA_KEYS: Array<{ re: RegExp; key: string }> = [
    { re: /^year\s*renovated$/i, key: "year_renovated" },
    { re: /^typical\s*floor\s*size$/i, key: "typical_floor_size" },
    { re: /^elevators?$/i, key: "elevators" },
    { re: /^yard$/i, key: "yard" },
    { re: /^crane$/i, key: "crane" },
  ];
  const extraFacts: Record<string, string | number> = {};
  for (const { re, key } of EXTRA_KEYS) {
    const v = byLabel(re);
    if (v !== null) extraFacts[key] = v;
  }
  if (Object.keys(extraFacts).length > 0) {
    out.extraFacts = extraFacts;
  }

  return out;
}

export function transwesternDescription($: cheerio.CheerioAPI, doc: ScrapedDoc, sourceUrl?: string): string | null {
  const association = transwesternPropertyPanel($, "description");
  let candidate: string | null;
  if (association.panel) {
    const panel = association.panel.clone();
    panel.find("script, style, template, noscript").remove();
    panel.find("*").toArray().filter(node => transwesternConcealed($, node)).forEach(node => $(node).remove());
    panel.find("a[href]").each((_, node) => {
      const anchor = $(node);
      try {
        const url = new URL(anchor.attr("href")!, sourceUrl);
        if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) throw new Error("unsafe link");
        anchor.attr("href", url.href);
      } catch {
        anchor.removeAttr("href");
      }
    });
    candidate = new TurndownService().turndown(panel.html() ?? "").trim() || null;
  } else {
    // Existing layouts without this tab widget retain their legacy fallbacks.
    // A present but ambiguous widget must not borrow unrelated page content.
    const sections = $("section.property-dtl");
    if ($("#prpty-dscptn-tab").length || sections.find(".resp-tabs-list, .resp-tabs-container").length || sections.length > 1 ||
        sections.toArray().some(node => [node, ...$(node).parents().toArray()].some(parent => transwesternConcealed($, parent)))) return null;
    candidate = clean($(".property-description, .PropertyDescription, #overview").first().text()) ??
      clean(doc.markdown.match(/Overview\s*([\s\S]{1,1800}?)(?:\n[A-Z][A-Za-z ]+\n|\n#{1,6}\s|$)/i)?.[1]);
    if (candidate && /TREC Information About Brokerage Services|Privacy Policy|Copyright\s+Transwestern|Sitemap|Working-at-Transwestern/i.test(candidate)) return null;
  }
  return candidate;
}

function usableTranswesternPage(doc: ScrapedDoc, row: any): cheerio.CheerioAPI | null {
  if (
    !doc?.rawHtml?.trim() ||
    /captcha|access denied|verify you are human|cf-chl-|page not found|404 error/i.test(
      `${doc.rawHtml}\n${doc.markdown ?? ""}`
    )
  ) {
    return null;
  }
  const $ = cheerio.load(doc.rawHtml);
  // Public property pages without availability use this template instead of
  // #tblAvailability. Require its property body as well as the outer shell.
  const structure =
    $("#tblAvailability, .property-facts, .property-description, .property-detail").length > 0 ||
    $(".property-dtl .property-dscptn, .property-dtl #tblAttachments").length > 0;
  const heading = clean(
    $("h1").first().text() ||
      $('meta[property="og:title"]').attr("content") ||
      $("title").first().text()
  )?.toLowerCase();
  const identities = [
    clean(row?.BuildingName),
    clean(row?.PropertyName),
    clean(row?.FullAddress),
    clean(row?.Address),
    clean(row?.StreetAddress),
  ]
    .filter((value): value is string => !!value)
    .map((value) => clean(decodeHtmlEntities(value)))
    .filter((value): value is string => !!value)
    .map((value) => value.toLowerCase());
  const matches =
    structure &&
    heading &&
    identities.length > 0 &&
    identities.some((identity) => heading.includes(identity) || identity.includes(heading));
  return matches ? $ : null;
}

export function transwesternDetailPageIsUsable(doc: ScrapedDoc, row: any): boolean {
  return usableTranswesternPage(doc, row) !== null;
}

export async function enrichTranswesternListing(
  row: any,
  bucket: string,
  tx: Tx,
  monitor: boolean,
  inventoryObservedAt = observationNow(),
  publishedProof?: TranswesternPublishedIdentityProof,
  reuse?: TranswesternDetailReuse,
): Promise<any> {
  if (publishedProof) requireCurrentTranswesternPublishedProof(publishedProof, row, inventoryObservedAt);
  const detailUrl = publishedProof?.url ?? transwesternDetailUrl(row.PageUrl);
  const feedImage = canonicalTranswesternUrl(clean(row.PropertyImage));
  const base = {
    id: clean(String(row.PageUrl ?? "")),
    name: clean(row.BuildingName),
    transactionType: transwesternTransactionType(bucket),
    assetType: clean(row.PropertyTypeName),
    street: clean(row.FullAddress),
    city: clean(row.City),
    state: clean(row.State)?.toUpperCase() ?? null,
    postalCode: clean(row.ZipCode),
    country: "US",
    latitude: row.Latitude != null ? Number(row.Latitude) : null,
    longitude: row.Longitude != null ? Number(row.Longitude) : null,
    salePriceUsd: tx === "sale" ? num(Number(row.Price)) : null,
    salePriceText: tx === "sale" ? transwesternPriceText(row, tx) : null,
    sizeText: transwesternSizeText(row),
    buildingSizeSqft: num(Number(row.PropertySize)),
    brokerIds: [],
    photos: feedImage ? [feedImage] : [],
    url: detailUrl,
    rawTranswesternFeed: row,
    transwesternBucket: bucket,
    inventoryObservedAt,
    freshnessProvenance: {
      detailScope: "inventory_feed",
      generationId: refreshGenerationId(),
      method: "transwestern_ajax_feed",
      cacheDisposition: "live",
    },
    ...(publishedProof ? { transwesternPublishedIdentity: publishedProof } : {}),
  };
  // Monitor mode: emit the freely-available feed fields only (id/url/price/size)
  // and skip the detail scrape. Status has no feed field, so it stays absent
  // (do not render just to recover status), exactly per the design 14.1 intent.
  if (monitor) return prune(base);
  if (!detailUrl) return prune({ ...base, detailError: "missing or invalid PageUrl" });
  try {
    const useSharedDetail = reuse && reuse.generation === refreshGenerationId() && reuse.started === refreshStartedAt();
    const key = useSharedDetail ? sharedDetailKey(row, bucket, detailUrl) : null;
    const candidate = tx === "lease" && key ? reuse?.responses.get(key) : undefined;
    if (candidate && key) reuse?.responses.delete(key);
    const cachedPage = candidate ? usableTranswesternPage(candidate.doc, row) : null;
    const cached = cachedPage ? candidate : undefined;
    const doc = cached?.doc ?? await scrapeDoc(detailUrl, { waitFor: 1500, timeout: 60000, maxAge: 0 });
    if (!publishedProof && doc.metadata?.statusCode === 404 && doc.metadata.sourceURL === detailUrl &&
        doc.metadata.url === `${TRANSWESTERN_HOST}/404` &&
        clean(cheerio.load(doc.rawHtml)("title").text()) === "Page Not Found") {
      return prune({ ...base, detailError: "Transwestern property page returned 404",
        transwesternNotFound: { statusCode: 404, url: doc.metadata.url, sourceURL: detailUrl,
          title: "Page Not Found", observedAt: observationNow() } });
    }
    const $ = cachedPage ?? usableTranswesternPage(doc, row);
    if (!$ ||
      (publishedProof && !transwesternPrimaryIdentityMatches(doc.rawHtml, row))) {
      throw new Error("detail response did not contain the expected Transwestern property identity");
    }
    const observed: DetailObservation = cached
      ? { ...cached.observed, cacheDisposition: "generation_cache" }
      : detailObservation("transwestern_detail_page", "live");
    const facts = parseTranswesternFacts($);
    const availability = parseTranswesternAvailability($);
    const contactsDetailed = extractTranswesternContacts($);
    const brokerIds = contactsDetailed
      .map((c) =>
        brokerRef({
          name: clean(c.name),
          email: clean(c.email),
          phone: clean(c.phone),
          office: clean(c.office),
          avatarUrl: clean(c.avatarUrl),
          company: "Transwestern",
        })
      )
      .filter((id: number | null): id is number => id !== null);
    const coordMatch = doc.rawHtml.match(/myLatLng\s*=\s*\{\s*lat:\s*(-?[0-9.]+),\s*lng:\s*(-?[0-9.]+)/i);
    const description = transwesternDescription($, doc, detailUrl);
    const leaseRateText =
      availability.map((a) => clean(a.rate)).find((rate) => rate && /\$|psf|sf|negotiable/i.test(rate)) ??
      null;
    // Capture-everything harvest: fold the source's own document/photo extractors
    // into the harvester (as bare strings so it re-classifies + dedups), and let
    // it lift video/tour media and outbound links from the detail rawHtml/links/
    // iframes. Brochures fold into the unified `documents` channel (cre_ingest
    // reads both `brochures` and `documents`); we drop the legacy `brochures` key
    // so the same PDF is not inserted twice.
    const nativeDocs = extractTranswesternDocuments(doc, $);
    const nativePhotos = extractTranswesternPhotos($, feedImage);
    const gallery = $('.photos-list a.chocolat-image[href]').toArray()
      .map((node) => canonicalTranswesternUrl($(node).attr("href") ?? null));
    const galleryImages = gallery.filter((url): url is string => url !== null);
    const detailCover = transwesternDetailCover($, feedImage, galleryImages);
    const harvested = harvestDetail(doc, {
      baseUrl: detailUrl,
      extraDocs: nativeDocs.map((d: any) => clean(d?.url)).filter((u): u is string => !!u),
      extraImages: detailCover ? [...nativePhotos, detailCover.url] : nativePhotos,
    });
    const filteredImages = filterTranswesternImages(harvested.images, {
      nativePropertyUrls: [
        ...(feedImage ? [feedImage] : []),
        ...galleryImages,
        ...(detailCover ? [detailCover.url] : []),
      ],
      brokerAvatarUrls: contactsDetailed
        .filter((contact) => contact.name || contact.profileUrl || contact.email || contact.phone)
        .map((contact) => contact.avatarUrl)
        .filter((url): url is string => typeof url === "string" && url.length > 0),
    });
    const detailPrimary = detailCover && filteredImages.images.includes(detailCover.url) ? detailCover : null;
    const feedPrimary = feedImage && filteredImages.images.includes(feedImage) ? feedImage : null;
    const firstGalleryImage = gallery[0];
    const galleryPrimary =
      !feedPrimary && firstGalleryImage && filteredImages.images.includes(firstGalleryImage)
        ? firstGalleryImage
        : null;
    const primaryPhoto = detailPrimary?.url ?? feedPrimary ?? galleryPrimary;
    const photos = primaryPhoto
      ? [primaryPhoto, ...filteredImages.images.filter((image) =>
        image !== primaryPhoto && (!detailPrimary || transwesternPropertyImage(image)?.asset !== detailPrimary.asset))]
      : filteredImages.images;
    const structured = transwesternStructured(facts);
    const scalars = liftTranswesternScalars(facts, availability, detailUrl);
    const output = prune({
      ...base,
      name: clean($("h1").first().text()) ?? base.name,
      description,
      latitude: base.latitude ?? (coordMatch ? Number(coordMatch[1]) : null),
      longitude: base.longitude ?? (coordMatch ? Number(coordMatch[2]) : null),
      leaseRateText: tx === "lease" ? leaseRateText : null,
      brokerIds,
      contactsDetailed,
      brochures: undefined,
      documents: harvested.documents,
      photos,
      transwesternPhotoRoleVersion: "v1",
      ...(filteredImages.excluded.length
        ? { transwesternExcludedPhotoEvidence: {
            schema: "transwestern-photo-role-v1", entries: filteredImages.excluded,
          } }
        : {}),
      ...(primaryPhoto
        ? {
            transwesternPrimaryPhotoEvidence: {
              url: primaryPhoto,
              basis: detailPrimary ? "property_detail_rendition" : feedPrimary ? "provider_feed" : "property_gallery",
            },
          }
        : {}),
      media: harvested.media,
      links: harvested.links,
      markdown: doc.markdown,
      // transwesternStructured fields (yearBuilt/units/floors/parkingSpaces/zoning):
      yearBuilt: structured.yearBuilt,
      units: structured.units,
      floors: structured.floors,
      parkingSpaces: structured.parkingSpaces,
      zoning: structured.zoning,
      // Phase-2 scalar lift (additive, no overlap with structured above):
      buildingClass: scalars.buildingClass,
      clearHeightFt: scalars.clearHeightFt,
      dockDoors: scalars.dockDoors,
      driveInDoors: scalars.driveInDoors,
      powerService: scalars.powerService,
      railServed: scalars.railServed,
      apn: scalars.apn,
      lotSf: scalars.lotSf,
      minDivisibleSf: scalars.minDivisibleSf,
      maxDivisibleSf: scalars.maxDivisibleSf,
      availableSf: scalars.availableSf,
      leaseRateMin: scalars.leaseRateMin,
      leaseRateMax: scalars.leaseRateMax,
      leaseRateType: scalars.leaseRateType,
      canonicalUrl: scalars.canonicalUrl,
      extraFacts: scalars.extraFacts,
      transwesternFacts: facts,
      transwesternFieldObservations: transwesternFieldObservations($),
      availability,
      detailScrape: {
        url: detailUrl,
        markdownLength: doc.markdown.length,
        rawHtmlLength: doc.rawHtml.length,
        linkCount: doc.links.length,
      },
      detailObservedAt: observed.observedAt,
      freshnessProvenance: {
        detailScope: "detail_page",
        generationId: observed.generationId,
        method: observed.method,
        cacheDisposition: observed.cacheDisposition,
      },
    });
    const bodySha256 = createHash("sha256").update(doc.rawHtml, "utf8").digest("hex");
    output.transwesternDocumentMediaObservations = transwesternDocumentMediaObservations(
      $, harvested.documents, harvested.media, harvested.links, detailUrl,
      bodySha256, observed.observedAt,
    );
    // The explicit count preserves an inspected empty observation set through outer pruning.
    output.transwesternBuildingFacts = {
      ...transwesternBuildingFacts($),
      sourceUrl: detailUrl,
      bodySha256,
      observedAt: observed.observedAt,
    };
    if (tx === "sale" && key && reuse && observed.generationId === reuse.generation &&
        Date.parse(observed.observedAt) >= Date.parse(reuse.started)) {
      // Keep only the raw channels consumed during enrichment. A response that
      // would exceed the budget can still be fetched normally during lease.
      const { rawHtml, markdown, links, images, attributes } = doc;
      const bytes = Buffer.byteLength(rawHtml) + Buffer.byteLength(markdown) +
        Buffer.byteLength(JSON.stringify([links, images, attributes]));
      if (bytes <= reuse.availableBytes) {
        reuse.responses.set(key, { doc: { rawHtml, markdown, links, images, attributes }, observed });
        reuse.availableBytes -= bytes;
      } else {
        reuse.skippedByBudget++;
      }
    }
    if (cached && reuse) reuse.hits++;
    return output;
  } catch (err) {
    console.error(`  transwestern/${tx}: detail failed for ${detailUrl}: ${err}`);
    return prune({
      ...base,
      detailError: String(err),
    });
  }
}

// A recheck can replace the inventory, so require the complete JSON response
// from the requested bucket. Never accept a repaired fragment as absence proof.
async function recheckBucket(url: string) {
  const { rawHtml, metadata } = await scrapeRawWithObservation(url, { timeout: 60000, maxAge: 0 });
  if (!metadata || typeof metadata !== "object" || !("statusCode" in metadata) || metadata.statusCode !== 200 ||
      !("url" in metadata) || metadata.url !== url || !("sourceURL" in metadata) || metadata.sourceURL !== url) {
    throw new Error("Unconfirmed Transwestern inventory response");
  }
  return JSON.parse(rawHtml.trimStart().startsWith("<") ? cheerio.load(rawHtml)("body").text() : rawHtml);
}

async function inventory(tx: Tx, monitor: boolean, fetchFeed: typeof scrapeJson) {
  const buckets = TRANSWESTERN_BUCKETS[tx];
  const rowsBySlug = new Map<string, { row: any; bucket: string; observedAt: string }>();
  const acquired: Array<{ row: any; bucket: string; observedAt: string }> = [];
  const bucketCounts: Record<string, number> = {};
  for (const [occurrence, bucket] of buckets.entries()) {
    const data = await fetchFeed(transwesternFeedUrl(bucket), {
      timeout: 60000,
      ...(monitor ? {} : { maxAge: 0 }),
    });
    publishTranswesternParsedPage(data, tx, bucket, occurrence, !monitor);
    if (!Array.isArray(data)) {
      throw new Error(`Transwestern ${tx}/${bucket} feed returned a non-array payload`);
    }
    const rows = data;
    const observedAt = observationNow();
    bucketCounts[bucket] = rows.length;
    console.error(`  transwestern/${tx}/${bucket}: ${rows.length} feed rows`);
    for (const row of rows) {
      const slug = clean(String(row.PageUrl ?? ""));
      if (!slug || (slug !== "-" && !transwesternDetailUrl(slug))) {
        throw new Error(
          `Transwestern ${tx}/${bucket} feed row lacks a valid PageUrl identity`
        );
      }
      if (slug === "-") {
        try { transwesternIdentityTuple(row); } catch {
          throw new Error(`Transwestern ${tx}/${bucket} feed row lacks a valid PageUrl identity`);
        }
      }
      acquired.push({ row, bucket, observedAt });
    }
  }
  const placeholders = acquired.filter(({ row }) => clean(String(row.PageUrl ?? "")) === "-");
  let publishedProof: TranswesternPublishedIdentityProof | undefined;
  if (placeholders.length) {
    requireUniqueTranswesternPlaceholderIdentity(placeholders.map(({ row }) => row));
    publishedProof = await proveTranswesternPublishedIdentity(placeholders[0].row, transwesternDetailPageIsUsable);
  }
  for (const entry of acquired) {
    const slug = clean(String(entry.row.PageUrl))!;
    const existing = rowsBySlug.get(slug);
    if (fetchFeed === recheckBucket && existing && !isDeepStrictEqual(existing.row, entry.row)) {
      throw new Error("Conflicting Transwestern inventory recheck rows");
    }
    if (!existing) rowsBySlug.set(slug, entry);
  }
  return { rowsBySlug, bucketCounts, publishedProof };
}

export async function srcTranswestern(tx: Tx, max: number, monitor: boolean,
  fetchFeed: typeof scrapeJson = scrapeJson, reuse?: TranswesternDetailReuse, allowRecheck = false): Promise<SourceResult> {
  const first = await inventory(tx, monitor, fetchFeed);
  let { rowsBySlug, bucketCounts } = first;
  const selected = [...rowsBySlug.values()].slice(0, max);
  let done = 0;
  // In monitor mode enrichTranswesternListing returns feed-only fields and never
  // scrapes detail pages, so the progress verb must reflect enumeration, not the
  // detail enrichment that only the full path performs.
  const progressVerb = monitor ? "enumerated" : "detail enriched";
  let listings = await pmap(selected, CONCURRENCY, async ({ row, bucket, observedAt }) => {
    const listing = await enrichTranswesternListing(row, bucket, tx, monitor, observedAt,
      clean(String(row.PageUrl ?? "")) === "-" ? first.publishedProof : undefined, reuse);
    done++;
    if (done % 25 === 0 || done === selected.length) {
      console.error(`  transwestern/${tx}: ${progressVerb} ${done}/${selected.length}`);
    }
    return listing;
  });
  const failed = listings.filter(row => row.detailError);
  let retainedObservations: SourceResult["retainedObservations"];
  if (allowRecheck && max === Infinity && !monitor && failed.length && failed.length < listings.length &&
      failed.every(row => row.transwesternNotFound)) {
    // A long detail pass can outlast an offer. Require every other slug to
    // survive a fresh enumeration. Keep the first evidence on any uncertainty.
    const next = await inventory(tx, false, recheckBucket).catch(error => {
      if (error instanceof NativeEvidenceTerminalError) throw error;
      console.error(`  transwestern/${tx}: inventory recheck unavailable, retaining original failure`);
    });
    if (next && listings.every(item => next.rowsBySlug.has(item.id) === !item.detailError)) {
      const recheckedAt = observationNow();
      const prior = new Map(listings.map(item => [item.id, item]));
      listings = await pmap([...next.rowsBySlug], CONCURRENCY, async ([slug, entry]) => {
        const before = rowsBySlug.get(slug);
        if (slug !== "-" && before?.bucket === entry.bucket && isDeepStrictEqual(before.row, entry.row)) {
          return prior.get(slug);
        }
        return enrichTranswesternListing(entry.row, entry.bucket, tx, false, entry.observedAt,
          slug === "-" ? next.publishedProof : undefined);
      });
      ({ rowsBySlug, bucketCounts } = next);
      retainedObservations = failed.map(row => ({
        schema: "transwestern-detail-404-before-inventory-recheck-v1", transaction: tx,
        sourceObservation: row, recheckedAt, bucketCounts,
      }));
      console.error(`  transwestern/${tx}: ${failed.length} missing detail pages absent on inventory recheck`);
    }
  }
  const total = rowsBySlug.size;
  return {
    company: "Transwestern",
    sourceUrl: "https://transwestern.com/properties",
    method: "Public /properties?call=ajax GET feed by DealsType plus detail-page raw HTML enrichment",
    totalAvailable: total,
    listings,
    ...(retainedObservations ? { retainedObservations } : {}),
    truncated: transwesternCapTruncated(max, listings.length, total),
    note: (retainedObservations ? `Retained ${failed.length} earlier 404 observations outside the rechecked inventory. ` : "") +
      `Bucket counts before slug de-dupe: ${Object.entries(bucketCounts)
      .map(([bucket, count]) => `${bucket}=${count}`)
      .join(", ")}. Invalid PageUrl rows reject the source unless a unique provider-published URL and complete current identity are verified.`,
  };
}

/** One collector invocation owns the successful sale responses used by its lease pass. */
export function transwesternRun(max: number, monitor: boolean, bothUncapped: boolean) {
  const generation = refreshGenerationId();
  const started = refreshStartedAt();
  // Keep production cold until paired live parity is measured (AGENTIC-4613).
  const eligible = bothUncapped && max === Infinity && !monitor && requireFreshDetails();
  const share = process.env.CRE_TRANSWESTERN_DETAIL_REUSE === "1";
  let sale: TranswesternDetailReuse | undefined;
  return async (tx: Tx): Promise<SourceResult> => {
    const priorSale = sale;
    sale = undefined;
    if (!eligible || !generation || !started || generation !== refreshGenerationId() ||
        started !== refreshStartedAt() || !requireFreshDetails()) {
      return srcTranswestern(tx, max, monitor);
    }
    if (!share || tx === "lease") {
      const result = await srcTranswestern(tx, max, monitor, scrapeJson, priorSale, !share);
      if (priorSale) {
        console.error(`  transwestern: ${priorSale.hits} shared detail responses reused, ${priorSale.skippedByBudget} exceeded the cache budget`);
      }
      return result;
    }
    const reuse: TranswesternDetailReuse = {
      responses: new Map(), generation, started, availableBytes: TRANSWESTERN_DETAIL_REUSE_MAX_BYTES, skippedByBudget: 0, hits: 0,
    };
    const result = await srcTranswestern(tx, max, monitor, scrapeJson, reuse);
    sale = reuse;
    return result;
  };
}
