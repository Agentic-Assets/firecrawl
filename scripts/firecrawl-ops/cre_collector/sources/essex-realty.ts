import { observationNow } from "../lib/observation-clock.js";
import { RetainedSourceError } from "../lib/source-observations.js";
import { NativeEvidenceTerminalError } from "../lib/source-evidence/terminal-error.js";
import { cancelResponseBody, readBoundedUtf8, ResponseBodyLimitError, settleResponseBodyRead } from "../lib/response-body.js";
import { isProviderAccessWall, ProviderCleanupUnknown, ProviderDeferred } from "../lib/provider-outcome.js";
import { providerRetryDelayMs } from "../lib/provider-delay.js";
import { createHash } from "node:crypto";
import * as cheerio from "cheerio";
import {
  recordDirectProviderAttemptCompleted,
  recordDirectProviderAttemptStarted,
  recordDirectProviderPacingWaitCompleted,
  recordDirectProviderPacingWaitStarted,
  type DirectProviderRequestRole,
} from "../lib/performance.js";
import { detailObservation, refreshGenerationId, refreshStartedAt, requireFreshDetails } from "../lib/freshness.js";
import { parseMoney } from "../lib/parse.js";
import { clean, prune } from "../lib/util.js";
import type { EssexArchiveProof, EssexCurrentInventoryProof, EssexInventoryPass, SourceResult, Tx } from "../types.js";

export const ESSEX_LISTINGS_URL = "https://essexrealtygroup.com/properties/";
export const ESSEX_CLOSED_URL =
  "https://essexrealtygroup.com/properties/?sale_deal_status_id=3";
export const ESSEX_SITEMAP_URL =
  "https://essexrealtygroup.com/properties-sitemap.xml";
export const ESSEX_CRAWL_DELAY_MS = 10_000;
export const ESSEX_TIMEOUT_MS = 60_000;
export const ESSEX_MAX_ARCHIVE_BYTES = 32 * 1024 * 1024;
export const ESSEX_MAX_DETAIL_BYTES = 16 * 1024 * 1024;
const ESSEX_BODY_CLEANUP_TIMEOUT_MS = 1_000;

export type EssexCurrentLifecycle = "on_market" | "under_contract";

export type EssexArchiveRow = {
  url: string;
  lifecycle: EssexCurrentLifecycle | "closed";
  name: string;
  location: string | null;
  units: number | null;
};

export type EssexInventory = {
  current: EssexArchiveRow[];
  closed: EssexArchiveRow[];
  sitemapUrls: string[];
  lifecycleCounts: Record<EssexCurrentLifecycle | "closed", number>;
};

export type EssexTransport = {
  getText(url: string, maxBytes?: number): Promise<string>;
};

const textSha256 = (text: string) => createHash("sha256").update(text, "utf8").digest("hex");
let completedProof: { key: string; proof: EssexCurrentInventoryProof } | undefined;

class EssexResponseLimitError extends Error {}
class EssexAccessStoppedError extends ProviderDeferred {
  constructor(message: string, readonly retryDelayMs: number | null = null) { super(message); }
}

class EssexDetailLifecycleError extends Error {
  constructor(
    readonly wordpressPageId: string,
    readonly detailLifecycle: EssexArchiveRow["lifecycle"] | null,
    readonly archiveLifecycle: EssexCurrentLifecycle
  ) {
    super(`Essex detail lifecycle ${detailLifecycle ?? "unknown"} does not match archive ${archiveLifecycle}`);
  }
}

class EssexPassMismatch extends RetainedSourceError {
  constructor(
    original: EssexInventoryMismatchError,
    observation: unknown,
    readonly peers: EssexArchiveRow[]
  ) {
    super(original, [observation]);
  }
}

class EssexInventoryMismatchError extends Error {
  constructor(message: string, readonly archiveOnly: string[], readonly sitemapOnly: string[],
    readonly lifecycleOverlap: string[] = []) {
    super(message);
  }
}

function essexRequestRole(url: string): DirectProviderRequestRole {
  if (url === ESSEX_LISTINGS_URL) return "current_archive";
  if (url === ESSEX_CLOSED_URL) return "closed_archive";
  if (url === ESSEX_SITEMAP_URL) return "sitemap";
  return "detail";
}

function proofPath(url: string): string {
  const owned = essexUrl(url);
  if (!owned) throw new Error("Essex proof requires an owned property URL");
  const parsed = new URL(owned);
  if (parsed.search || parsed.hash || !/^\/properties\/[^/]+\/$/.test(parsed.pathname)) {
    throw new Error("Essex proof requires a literal query-free property detail URL");
  }
  return parsed.pathname.replace(/^\/+|\/+$/g, "");
}

const ESSEX_ASSET_QUERY_KEYS = new Set(["ver", "w"]);

function essexAssetQueryIsBenign(url: URL): boolean {
  const seen = new Set<string>();
  for (const [key, value] of url.searchParams) {
    if (!ESSEX_ASSET_QUERY_KEYS.has(key) || seen.has(key)) return false;
    seen.add(key);
    if (key === "w" && !/^[1-9]\d{0,4}$/.test(value)) return false;
    if (key === "ver" && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(value)) return false;
  }
  return true;
}

function essexUrl(value: unknown): string | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const url = new URL(raw, ESSEX_LISTINGS_URL);
    if (
      url.protocol !== "https:"
      || url.hostname.toLowerCase() !== "essexrealtygroup.com"
      || url.username
      || url.password
      || url.port
    ) {
      return null;
    }
    return url.toString();
  } catch {
    return null;
  }
}

function sameEssexPage(left: string, right: string): boolean {
  const normalize = (value: string): string | null => {
    const url = essexUrl(value);
    if (!url) return null;
    const parsed = new URL(url);
    return parsed.pathname.replace(/\/+$/, "").toLowerCase();
  };
  return normalize(left) !== null && normalize(left) === normalize(right);
}

export function essexAssetUrl(value: unknown): string | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const url = new URL(raw);
    if (
      url.protocol !== "https:"
      || url.username
      || url.password
      || url.port
      || Boolean(url.hash)
      || !essexAssetQueryIsBenign(url)
    ) {
      return null;
    }
    return url.toString();
  } catch {
    return null;
  }
}

async function discardEssexResponseBody(response: Response, controller: AbortController): Promise<void> {
  if (!await cancelResponseBody(response.body, ESSEX_BODY_CLEANUP_TIMEOUT_MS)) {
    controller.abort();
    throw new ProviderCleanupUnknown(`Essex HTTP ${response.status} response body cleanup unsettled`);
  }
}

async function essexBoundedResponseText(response: Response, maxBytes: number, controller: AbortController, deadlineAt: number): Promise<string> {
  const declaredLength = Number(response.headers.get("content-length"));
  if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
    await discardEssexResponseBody(response, controller);
    throw new EssexResponseLimitError(`Essex response exceeds ${maxBytes} bytes`);
  }
  if (!response.body) return "";
  const reader = response.body.getReader();
  try {
    return await readBoundedUtf8(reader, { maxBytes, signal: controller.signal, deadlineAt });
  } catch (error) {
    if (!await settleResponseBodyRead(reader, error, ESSEX_BODY_CLEANUP_TIMEOUT_MS)) {
      controller.abort();
      throw new ProviderCleanupUnknown("Essex response read cleanup unsettled", { cause: error });
    }
    if (error instanceof ResponseBodyLimitError) {
      throw new EssexResponseLimitError(`Essex response exceeds ${maxBytes} bytes`, { cause: error });
    }
    throw error;
  } finally {
    try { reader.releaseLock(); } catch { /* Preserve the primary outcome. */ }
  }
}

export function createEssexTransport(
  fetchImpl: typeof fetch = fetch,
  sleep: (ms: number) => Promise<void> = (ms) =>
    new Promise((resolve) => setTimeout(resolve, ms)),
  crawlDelayMs = ESSEX_CRAWL_DELAY_MS
): EssexTransport {
  let lastStartedAt = 0;
  const crawlWaitMs = () => Math.max(0, lastStartedAt + crawlDelayMs - Date.now());
  async function pace(role: DirectProviderRequestRole, delayMs: number): Promise<void> {
    if (delayMs <= 0) return;
    const pacingToken = recordDirectProviderPacingWaitStarted(role, delayMs);
    try { await sleep(delayMs); }
    finally { recordDirectProviderPacingWaitCompleted(pacingToken); }
  }

  async function readAttempt(url: string, role: DirectProviderRequestRole, maxBytes: number, deadlineAt: number, attempt: number): Promise<string> {
    lastStartedAt = Date.now();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.max(0, Math.ceil(deadlineAt - performance.now())));
    const attemptToken = recordDirectProviderAttemptStarted(role);
    let status: number | undefined;
    try {
      const response = await fetchImpl(url, {
        headers: {
          Accept: "text/html,application/xhtml+xml,application/xml",
          "User-Agent": "Mozilla/5.0 CRE collector",
          "Cache-Control": "no-cache",
        },
        cache: "no-store",
        redirect: "error",
        signal: controller.signal,
      });
      status = response.status;
      if (!response.ok) {
        await discardEssexResponseBody(response, controller);
        const message = `Essex direct transport HTTP ${status}`;
        const retryAfter = response.headers.has("retry-after");
        if ([401, 403, 429, 451].includes(status) || retryAfter) {
          throw new EssexAccessStoppedError(
            retryAfter ? `${message} requested Retry-After` : message,
            providerRetryDelayMs(response.headers, status, deadlineAt - performance.now(), attempt)
          );
        }
        throw new Error(message);
      }
      const text = await essexBoundedResponseText(response, maxBytes, controller, deadlineAt);
      recordDirectProviderAttemptCompleted(attemptToken, { outcome: "succeeded", status });
      return text;
    } catch (error) {
      recordDirectProviderAttemptCompleted(attemptToken, {
        outcome: "failed", status, error,
        ...(error instanceof EssexResponseLimitError ? { errorCategory: "response_too_large" as const } : {}),
      });
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  return {
    async getText(
      requestedUrl: string,
      maxBytes = ESSEX_MAX_ARCHIVE_BYTES
    ): Promise<string> {
      const url = essexUrl(requestedUrl);
      if (!url) throw new Error("Essex direct transport rejected URL");
      const role = essexRequestRole(url);
      await pace(role, crawlWaitMs());
      const deadlineAt = performance.now() + ESSEX_TIMEOUT_MS;
      for (let attempt = 1; ; attempt++) {
        try {
          return await readAttempt(url, role, maxBytes, deadlineAt, attempt);
        } catch (error) {
          if (!(error instanceof EssexAccessStoppedError) || error.retryDelayMs === null) throw error;
          const waitMs = Math.max(error.retryDelayMs, crawlWaitMs());
          if (waitMs >= deadlineAt - performance.now()) throw error;
          await pace(role, waitMs);
          if (performance.now() >= deadlineAt) throw error;
        }
      }
    },
  };
}

function parsePositiveInteger(value: unknown): number | null {
  const match = clean(value)?.match(/\b([\d,]+)\b/);
  if (!match) return null;
  const parsed = Number(match[1].replace(/,/g, ""));
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

function archiveLifecycle(value: unknown): EssexArchiveRow["lifecycle"] | null {
  const normalized = clean(value)?.toLowerCase().replace(/\s+/g, "_");
  if (normalized === "on_market") return "on_market";
  if (normalized === "under_contract") return "under_contract";
  if (normalized === "closed") return "closed";
  return null;
}

export function parseEssexArchive(
  html: string,
  expectedScope: "current" | "closed"
): EssexArchiveRow[] {
  if (
    !html.trim()
    || /verify you are human|attention required|cf-chl-|access denied|captcha challenge/i.test(
      html
    )
  ) {
    throw new Error(`Essex ${expectedScope} archive returned an error shell`);
  }
  const declaredMatches = [...html.matchAll(/\bALL\s*\[\s*(\d+)\s*\]/gi)];
  if (declaredMatches.length !== 1) {
    throw new Error(
      `Essex ${expectedScope} archive requires exactly one declared ALL count`
    );
  }
  const declared = Number(declaredMatches[0][1]);
  if (!Number.isSafeInteger(declared) || declared <= 0) {
    throw new Error(`Essex ${expectedScope} archive has invalid declared count`);
  }

  const $ = cheerio.load(html);
  const rows: EssexArchiveRow[] = [];
  const identities = new Set<string>();
  $("a.property-card").each((index, element) => {
    const card = $(element);
    const url = essexUrl(card.attr("href"));
    if (!url || !new URL(url).pathname.startsWith("/properties/")) {
      throw new Error(`Essex ${expectedScope} archive card ${index} has invalid URL`);
    }
    if (identities.has(url)) {
      throw new Error(`Essex ${expectedScope} archive has duplicate URL ${url}`);
    }
    identities.add(url);
    const lifecycle = archiveLifecycle(card.find(".property-card__label").first().text());
    const allowed =
      expectedScope === "closed"
        ? lifecycle === "closed"
        : lifecycle === "on_market" || lifecycle === "under_contract";
    if (!allowed) {
      throw new Error(
        `Essex ${expectedScope} archive card ${url} has unknown or contradictory lifecycle`
      );
    }
    const name = clean(card.find(".property-info__address--address-1").first().text());
    if (!name) throw new Error(`Essex ${expectedScope} archive card ${url} has no name`);
    rows.push({
      url,
      lifecycle: lifecycle!,
      name,
      location: clean(card.find(".property-info__address--address-2").first().text()),
      units: parsePositiveInteger(card.find(".property-info__units").first().text()),
    });
  });
  if (rows.length !== declared) {
    throw new Error(
      `Essex ${expectedScope} archive completeness failed (${rows.length} != ${declared})`
    );
  }
  return rows;
}

export function parseEssexSitemap(xml: string): string[] {
  if (!xml.trim()) throw new Error("Essex sitemap is empty");
  const $ = cheerio.load(xml, { xmlMode: true });
  const urls: string[] = [];
  const seen = new Set<string>();
  $("url > loc").each((index, element) => {
    const url = essexUrl($(element).text());
    if (!url) throw new Error(`Essex sitemap loc ${index} is invalid`);
    const path = new URL(url).pathname.replace(/\/+$/, "/");
    if (path === "/properties/") return;
    if (!/^\/properties\/[^/]+\/$/.test(path)) {
      throw new Error(`Essex sitemap contains unexpected property URL ${url}`);
    }
    if (seen.has(url)) throw new Error(`Essex sitemap duplicate URL ${url}`);
    seen.add(url);
    urls.push(url);
  });
  if (urls.length === 0) throw new Error("Essex sitemap has no property detail URLs");
  return urls;
}

export function reconcileEssexInventory(
  current: EssexArchiveRow[],
  closed: EssexArchiveRow[],
  sitemapUrls: string[]
): EssexInventory {
  const currentUrls = new Set(current.map((row) => row.url));
  const closedUrls = new Set(closed.map((row) => row.url));
  const lifecycleOverlap = [...currentUrls].filter((url) => closedUrls.has(url)).sort();
  const union = new Set([...currentUrls, ...closedUrls]);
  const sitemap = new Set(sitemapUrls);
  const missingFromSitemap = [...union].filter((url) => !sitemap.has(url));
  const missingFromArchives = [...sitemap].filter((url) => !union.has(url));
  if (lifecycleOverlap.length) throw new EssexInventoryMismatchError(
    `Essex lifecycle overlap for ${lifecycleOverlap[0]}`,
    missingFromSitemap.sort(), missingFromArchives.sort(), lifecycleOverlap
  );
  if (
    union.size !== sitemap.size
    || missingFromSitemap.length
    || missingFromArchives.length
  ) {
    throw new EssexInventoryMismatchError(
      `Essex archive/sitemap reconciliation failed `
      + `(archives=${union.size}, sitemap=${sitemap.size}, `
      + `archive_only=${missingFromSitemap.length}, sitemap_only=${missingFromArchives.length})`,
      missingFromSitemap.sort(), missingFromArchives.sort()
    );
  }
  return {
    current,
    closed,
    sitemapUrls,
    lifecycleCounts: {
      on_market: current.filter((row) => row.lifecycle === "on_market").length,
      under_contract: current.filter((row) => row.lifecycle === "under_contract").length,
      closed: closed.length,
    },
  };
}

export async function fetchEssexInventory(
  transport = createEssexTransport()
): Promise<EssexInventory> {
  return (await fetchEssexInventoryPass(transport)).inventory;
}

async function fetchEssexInventoryPass(transport: EssexTransport): Promise<{
  inventory: EssexInventory;
  pass: EssexInventoryPass;
  responseText: { current: string; closed: string; sitemap: string };
}> {
  const responses: { endpoint: string; observedAt: string; responseTextSha256: string; responseText: string }[] = [];
  const read = async (endpoint: string) => {
    const responseText = await transport.getText(endpoint);
    if (isProviderAccessWall(responseText) || /access denied|attention required/i.test(responseText)) {
      throw new EssexAccessStoppedError("Essex inventory returned an access denial shell");
    }
    const observedAt = observationNow();
    responses.push({ endpoint, observedAt, responseTextSha256: textSha256(responseText), responseText });
    return { responseText, observedAt };
  };
  try {
    const { responseText: currentHtml, observedAt: currentAt } = await read(ESSEX_LISTINGS_URL);
    const { responseText: closedHtml, observedAt: closedAt } = await read(ESSEX_CLOSED_URL);
    const { responseText: sitemapXml, observedAt: sitemapAt } = await read(ESSEX_SITEMAP_URL);
    const byUrl = (left: EssexArchiveRow, right: EssexArchiveRow) => left.url < right.url ? -1 : left.url > right.url ? 1 : 0;
    const current = parseEssexArchive(currentHtml, "current").sort(byUrl);
    const closed = parseEssexArchive(closedHtml, "closed").sort(byUrl);
    const sitemapUrls = parseEssexSitemap(sitemapXml).sort();
    const archive = (rows: EssexArchiveRow[], endpoint: string, observedAt: string, html: string): EssexArchiveProof => ({
      endpoint, observedAt, responseTextSha256: textSha256(html), declaredTotal: rows.length,
      rows: rows.map(row => [row.url, row.lifecycle, row.name, row.location, row.units]),
    });
    const pass: EssexInventoryPass = {
      fingerprint: "",
      current: archive(current, ESSEX_LISTINGS_URL, currentAt, currentHtml),
      closed: archive(closed, ESSEX_CLOSED_URL, closedAt, closedHtml),
      sitemap: { endpoint: ESSEX_SITEMAP_URL, observedAt: sitemapAt, responseTextSha256: textSha256(sitemapXml), urls: sitemapUrls },
    };
    pass.fingerprint = textSha256(JSON.stringify([pass.current.rows, pass.closed.rows, sitemapUrls]));
    const responseText = { current: currentHtml, closed: closedHtml, sitemap: sitemapXml };
    try {
      return { inventory: reconcileEssexInventory(current, closed, sitemapUrls), pass, responseText };
    } catch (error) {
      if (!(error instanceof EssexInventoryMismatchError)) throw error;
      const excluded = new Set([...error.archiveOnly, ...error.lifecycleOverlap]);
      throw new EssexPassMismatch(error, {
        schema: "essex-inventory-mismatch-v1",
        coverage: "partial_unknown",
        generationId: refreshGenerationId(),
        generationStartedAt: refreshStartedAt(),
        pass,
        responseText,
        archiveOnly: error.archiveOnly,
        sitemapOnly: error.sitemapOnly,
        lifecycleOverlap: error.lifecycleOverlap,
      }, current.filter(row => !excluded.has(row.url)));
    }
  } catch (error) {
    if (!(error instanceof Error) || error instanceof RetainedSourceError ||
        error instanceof NativeEvidenceTerminalError || responses.length === 0) throw error;
    throw new RetainedSourceError(error, [{
      schema: "essex-inventory-mismatch-v1", coverage: "partial_unknown",
      generationId: refreshGenerationId(), generationStartedAt: refreshStartedAt(),
      kind: "incomplete_pass", responses,
    }]);
  }
}

function labeledDetailValue($: cheerio.CheerioAPI, label: RegExp): string | null {
  let value: string | null = null;
  $(".property-info__label").each((_, element) => {
    if (value || !label.test(clean($(element).text()) ?? "")) return;
    value = clean($(element).next(".property-info__info").text());
  });
  return value;
}

function detailLocation(value: unknown): {
  city: string | null;
  state: string | null;
  postalCode: string | null;
} {
  const normalized = clean(value);
  const match = normalized?.match(/^(.+?),\s*([A-Za-z]{2})(?:\s+(\d{5}(?:-\d{4})?))?$/);
  return {
    city: clean(match?.[1]),
    state: match?.[2]?.toUpperCase() ?? null,
    postalCode: match?.[3] ?? null,
  };
}

export function parseEssexDetail(
  html: string,
  requestedUrl: string,
  expectedLifecycle: EssexCurrentLifecycle
): any {
  const canonicalUrl = essexUrl(requestedUrl);
  if (!canonicalUrl || !/^\/properties\/[^/]+\/?$/.test(new URL(canonicalUrl).pathname)) {
    throw new Error("Essex detail requested URL is invalid");
  }
  if (isProviderAccessWall(html) || /access denied|attention required/i.test(html)) {
    throw new EssexAccessStoppedError("Essex detail returned an access denial shell");
  }
  if (!html.trim() || /page not found|404 error/i.test(html)) {
    throw new Error("Essex detail returned an error shell");
  }
  const idMatches = [...html.matchAll(/\bvar\s+currentPropertyId\s*=\s*(\d+)\s*;/g)];
  if (idMatches.length !== 1) {
    throw new Error("Essex detail requires exactly one currentPropertyId");
  }
  const id = idMatches[0][1];
  if (!Number.isSafeInteger(Number(id)) || Number(id) <= 0) {
    throw new Error("Essex detail currentPropertyId is invalid");
  }
  const $ = cheerio.load(html);
  const bodies = $("body");
  const classes = (bodies.attr("class") ?? "").split(/\s+/);
  const postClasses = classes.filter(value => value.startsWith("postid-"));
  const pageId = postClasses[0]?.slice("postid-".length);
  if (
    [...html.matchAll(/<body(?:\s|>)/gi)].length !== 1
    || bodies.length !== 1 || !classes.includes("single-properties")
    || classes.some(value => value.startsWith("single-") && value !== "single-properties")
    || postClasses.length !== 1 || !pageId || !/^[1-9]\d{0,15}$/.test(pageId)
    || !Number.isSafeInteger(Number(pageId))
  ) {
    throw new Error("Essex detail requires one positive WordPress property page identity");
  }
  const identityUrls = [
    clean($("link[rel='canonical']").first().attr("href")),
    clean($("meta[property='og:url']").first().attr("content")),
  ].filter((value): value is string => Boolean(value));
  if (
    identityUrls.length === 0
    || identityUrls.some((value) => !sameEssexPage(value, canonicalUrl))
  ) {
    throw new Error("Essex detail canonical identity does not match requested archive URL");
  }
  if ($(".property-detail-wrapper").length !== 1) {
    throw new Error("Essex detail requires one property detail wrapper");
  }
  const heading = clean($(".property-info__label.label").first().text()) ?? "";
  const lifecycle = archiveLifecycle(heading.split("-")[0]);
  if (lifecycle !== expectedLifecycle) {
    throw new EssexDetailLifecycleError(pageId, lifecycle ?? null, expectedLifecycle);
  }
  const name = clean($(".property-info__address--address-1").first().text());
  if (!name) throw new Error("Essex detail has no property name");
  const location = detailLocation(
    $(".property-info__address--address-2").first().text()
  );
  const assetType = clean(heading.split("-").slice(1).join("-"));
  const photos = new Set<string>();
  $(".property-photos-carousel__photo").each((_, element) => {
    const style = $(element).attr("style") ?? "";
    const raw = style.match(/background-image\s*:\s*url\((['"]?)(.*?)\1\)/i)?.[2];
    const url = essexAssetUrl(raw);
    if (url) photos.add(url);
  });
  const highlights: string[] = [];
  $(".body-text__subhead").each((_, element) => {
    if (!/^highlights$/i.test(clean($(element).text()) ?? "")) return;
    $(element).next("ul").find("li").each((__, item) => {
      const text = clean($(item).text());
      if (text) highlights.push(text);
    });
  });
  const description = clean(
    $(".body-text__subhead")
      .filter((_, element) => /^property listed$/i.test(clean($(element).text()) ?? ""))
      .first()
      .next("p")
      .text()
  );
  const contactsDetailed: any[] = [];
  $(".small-broker-card").each((_, element) => {
    const card = $(element);
    const profileUrl = essexUrl(card.find(".small-broker-card__name a").attr("href"));
    const name = clean(card.find(".small-broker-card__name").text());
    if (!name || !profileUrl) {
      throw new Error("Essex detail contains an incomplete broker card");
    }
    contactsDetailed.push(prune({
      name,
      title: clean(card.find(".small-broker-card__job-title").text()),
      email: clean(card.find('a[href^="mailto:"]').attr("href"))?.replace(/^mailto:/i, ""),
      phone: clean(
        card
          .find(".small-broker-card__contact")
          .filter((__, node) => !$(node).find("a").length)
          .first()
          .text()
      ),
      company: "Essex Realty Group",
      profileUrl,
    }));
  });
  const documents: any[] = [];
  $('a[href$=".pdf"], a[href*=".pdf?"]').each((_, element) => {
    const url = essexAssetUrl($(element).attr("href"));
    if (!url || !/\.pdf$/i.test(new URL(url).pathname)) return;
    documents.push({
      url,
      title: clean($(element).text()),
      docType: /offering|memorandum|\bom\b/i.test(clean($(element).text()) ?? "")
        ? "om"
        : "brochure",
    });
  });
  return {
    id: new URL(canonicalUrl).pathname.replace(/^\/+|\/+$/g, ""),
    essexPropertyId: id,
    essexWordpressPage: { type: "wordpress_properties_post", id: pageId, canonicalUrl },
    name,
    lifecycle,
    statusBadge: lifecycle === "under_contract" ? "Under Contract" : "On Market",
    transactionType: "Sale",
    assetType,
    description,
    street: name,
    ...location,
    country: "US",
    salePriceUsd: parseMoney(labeledDetailValue($, /^price$/i)),
    salePriceText: labeledDetailValue($, /^price$/i),
    units: parsePositiveInteger(labeledDetailValue($, /^number of units$/i)),
    capRatePct: Number(
      labeledDetailValue($, /^cap rate$/i)?.replace("%", "")
    ) || null,
    highlights: [...new Set(highlights)],
    photos: [...photos],
    contactsDetailed,
    documents,
    url: canonicalUrl,
    canonicalUrl,
  };
}

export function mapEssexDetail(
  parsed: any,
  inventoryObservedAt: string,
  detailObservedAt: string,
  generationId = refreshGenerationId(),
  monitor = false
): any {
  const observation = detailObservation(
    "essex_direct_detail_html",
    "live",
    detailObservedAt,
    { generationId }
  );
  return prune({
    ...parsed,
    inventoryObservedAt,
    detailObservedAt,
    freshnessProvenance: {
      ...observation,
      detailScope: "detail_page",
      identityMethod: "literal_owned_property_path+wordpress_properties_post",
    },
    preserveChildCollections: monitor ? true : undefined,
  });
}

async function collectEssexDetails(
  transport: EssexTransport, rows: EssexArchiveRow[], inventoryObservedAt: string,
  generationId: string | null, monitor: boolean, retainHashes: boolean
) {
  const listings: any[] = [];
  const held: Record<string, unknown>[] = [];
  const heldPageIds = new Set<string>();
  let attempted = 0;
  let firstFailure: Error | undefined;
  for (const row of rows) {
    attempted++;
    let responseTextSha256: string | undefined;
    let detailObservedAt: string | undefined;
    try {
      if (retainHashes) proofPath(row.url);
      const html = await transport.getText(row.url, ESSEX_MAX_DETAIL_BYTES);
      detailObservedAt = observationNow();
      responseTextSha256 = textSha256(html);
      listings.push(mapEssexDetail(
        {
          ...parseEssexDetail(html, row.url, row.lifecycle as EssexCurrentLifecycle),
          ...(retainHashes ? { essexDetailResponseSha256: responseTextSha256 } : {}),
        },
        inventoryObservedAt, detailObservedAt, generationId, monitor
      ));
    } catch (error) {
      if (!(error instanceof Error) || error instanceof NativeEvidenceTerminalError) throw error;
      firstFailure ??= error;
      if (error instanceof EssexDetailLifecycleError) heldPageIds.add(error.wordpressPageId);
      held.push({
        url: row.url, archiveLifecycle: row.lifecycle, reason: error.message,
        detailObservedAt, responseTextSha256,
        ...(error instanceof EssexDetailLifecycleError ? {
          wordpressPageId: error.wordpressPageId, detailLifecycle: error.detailLifecycle,
        } : {}),
      });
      if (error instanceof EssexAccessStoppedError) {
        firstFailure = error;
        break;
      }
    }
  }

  const duplicates = (values: string[]) => {
    const seen = new Set<string>();
    return new Set(values.filter(value => {
      if (seen.has(value)) return true;
      seen.add(value);
      return false;
    }));
  };
  const pageConflicts = duplicates(listings.map(row => row.essexWordpressPage.id));
  const pathConflicts = duplicates(listings.map(row => row.id));
  const peers = listings.filter(row => {
    const reason = pageConflicts.has(row.essexWordpressPage.id) || heldPageIds.has(row.essexWordpressPage.id)
      ? "Essex selected details contain duplicate WordPress property page identities"
      : pathConflicts.has(row.id) ? "Essex selected details contain duplicate canonical path identities" : null;
    if (!reason) return true;
    firstFailure ??= new Error(reason);
    held.push({ url: row.url, reason, detail: row });
    return false;
  });

  return { peers, held, firstFailure, notAttempted: rows.length - attempted };
}

async function retainEssexMismatchPeers(
  mismatch: EssexPassMismatch, observations: readonly unknown[], peers: EssexArchiveRow[],
  transport: EssexTransport, max: number, monitor: boolean
): Promise<never> {
  const selected = peers.slice(0, Math.max(0, max));
  if (!selected.length) throw new RetainedSourceError(mismatch, observations);
  const inventoryObservedAt = observationNow();
  const details = await collectEssexDetails(transport, selected, inventoryObservedAt, refreshGenerationId(), monitor, true);
  const cause = details.firstFailure instanceof EssexAccessStoppedError ? details.firstFailure : mismatch;
  throw new RetainedSourceError(cause, [...observations, {
    schema: "essex-inventory-mismatch-v1", kind: "detail_observations",
    coverage: "partial_unknown", inventoryObservedAt, mismatchReason: mismatch.message,
    selected: selected.length, archiveAndSitemapPeers: peers.length,
    candidates: details.peers, held: details.held, notAttempted: details.notAttempted,
  }]);
}

export async function srcEssexRealty(
  tx: Tx,
  max: number,
  monitor: boolean,
  transport = createEssexTransport()
): Promise<SourceResult> {
  const strict = requireFreshDetails();
  const generationId = refreshGenerationId();
  const generationStartedAt = refreshStartedAt();
  const proofEligible = strict && !monitor && !Number.isFinite(max);
  const proofKey = JSON.stringify([generationId, generationStartedAt]);
  if (tx === "lease") {
    return {
      company: "Essex Realty Group",
      sourceUrl: ESSEX_LISTINGS_URL,
      method: "Sale-only source",
      totalAvailable: 0,
      listings: [],
      ...(proofEligible && generationId && generationStartedAt && completedProof?.key === proofKey
        ? { currentInventoryProof: { ...structuredClone(completedProof.proof), transaction: "lease" as const,
            kind: "known_empty_transaction" as const, reason: "sale_only_source" as const, details: [] } }
        : {}),
    };
  }
  if (strict && !generationId) {
    throw new Error("Essex strict refresh requires CRE_REFRESH_GENERATION");
  }
  if (proofEligible && !generationStartedAt) throw new Error("Essex strict proof requires CRE_REFRESH_STARTED_AT");
  if (proofEligible) completedProof = undefined;
  let first: Awaited<ReturnType<typeof fetchEssexInventoryPass>>;
  try {
    first = await fetchEssexInventoryPass(transport);
  } catch (error) {
    if (!(error instanceof EssexPassMismatch)) throw error;
    return retainEssexMismatchPeers(error, error.retainedObservations, error.peers, transport, max, monitor);
  }
  const passes = [first.pass];
  let inventory = first.inventory;
  if (proofEligible) {
    const retainedPass = (value: typeof first) => ({
      schema: "essex-inventory-mismatch-v1", coverage: "partial_unknown",
      generationId, generationStartedAt, pass: value.pass, responseText: value.responseText,
      archiveOnly: [], sitemapOnly: [], lifecycleOverlap: [],
    });
    let second: typeof first;
    try { second = await fetchEssexInventoryPass(transport); }
    catch (error) {
      if (!(error instanceof Error) || error instanceof NativeEvidenceTerminalError) throw error;
      const observations = [retainedPass(first),
        ...(error instanceof RetainedSourceError ? error.retainedObservations : [])];
      if (error instanceof EssexPassMismatch) {
        const previous = new Map(first.inventory.current.map(row => [row.url, row.lifecycle]));
        const peers = error.peers.filter(row => previous.get(row.url) === row.lifecycle);
        return retainEssexMismatchPeers(error, observations, peers, transport, max, monitor);
      }
      throw new RetainedSourceError(error, observations);
    }
    if (first.pass.fingerprint !== second.pass.fingerprint) {
      throw new RetainedSourceError(new Error("Essex complete inventory passes drifted"),
        [retainedPass(first), retainedPass(second)]);
    }
    inventory = second.inventory;
    passes.push(second.pass);
    for (const url of inventory.sitemapUrls) proofPath(url);
  }
  const inventoryObservedAt = observationNow();
  const selected = inventory.current.slice(0, Math.max(0, max));
  const details = await collectEssexDetails(transport, selected, inventoryObservedAt, generationId, monitor, proofEligible);
  if (details.firstFailure) {
    throw new RetainedSourceError(details.firstFailure, [{
      schema: "essex-inventory-mismatch-v1", kind: "detail_observations",
      coverage: "partial_unknown", generationId, generationStartedAt, inventoryObservedAt, passes,
      selected: selected.length, candidates: details.peers, held: details.held, notAttempted: details.notAttempted,
    }]);
  }
  const listings = details.peers;
  let proof: EssexCurrentInventoryProof | undefined;
  if (proofEligible) {
    proof = {
      schema: "essex-strict-detail-v2", sourceKey: "essex-realty", transaction: "sale",
      kind: "complete_current_inventory", generationId: generationId!, generationStartedAt: generationStartedAt!,
      observedAt: inventoryObservedAt, total: inventory.current.length, passes,
      cohort: listings.map(row => [row.essexWordpressPage.id, row.url, proofPath(row.url), row.lifecycle, row.essexPropertyId]),
      details: listings.map(row => [row.essexWordpressPage.id, row.canonicalUrl, row.detailObservedAt, row.essexDetailResponseSha256]),
    };
    completedProof = { key: proofKey, proof: structuredClone(proof) };
  }
  return {
    company: "Essex Realty Group",
    sourceUrl: ESSEX_LISTINGS_URL,
    method: "Direct archive, sitemap, and rate-limited detail HTML (no LLM)",
    totalAvailable: inventory.current.length,
    listings,
    ...(proof ? { currentInventoryProof: proof } : {}),
    truncated: listings.length < inventory.current.length,
    note:
      `Lifecycle reconciliation: ${inventory.lifecycleCounts.on_market} on market + `
      + `${inventory.lifecycleCounts.under_contract} under contract + `
      + `${inventory.lifecycleCounts.closed} closed = ${inventory.sitemapUrls.length} sitemap properties`,
  };
}
