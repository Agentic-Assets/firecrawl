import { NativeEvidenceTerminalError } from "../lib/source-evidence/terminal-error.js";
import { RetainedSourceError } from "../lib/source-observations.js";
// sources/nai-global.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import { createHash } from "node:crypto";
import * as cheerio from "cheerio";
import {
  NAI_OFFICE_CLEANUP_TIMEOUT_MS,
  NAI_OFFICE_TIMEOUT_RETRIES,
  NAI_OFFICE_TIMEOUT_RETRY_DELAY_MS,
  PAGE_CAP,
} from "../lib/config.js";
import { ProviderCleanupUnknown } from "../lib/provider-outcome.js";
import { stripHtmlText, titleFromFilename } from "../lib/html.js";
import { harvestDetail } from "../lib/harvest.js";
import {
  detailObservation,
  generationMatches,
  refreshGenerationId,
  requireFreshDetails,
} from "../lib/freshness.js";
import { parseAmountIgnoringCurrencyLabel, normBuildingClass } from "../lib/parse.js";
import { DetailObservation, LinkItem, ScrapedDoc, SourceResult, Tx } from "../types.js";
import { boundedInt, clean, num, pmap } from "../lib/util.js";
import { naiDocumentUrls, naiImageUrls } from "./pure/nai-assets.js";
import { naiPublicPostId } from "./pure/nai-identity.js";
import { cancelResponseBody, settleResponseBodyRead, type ResponseBodyReader } from "../lib/response-body.js";
import { NAI_CAPTURE_MAX_BODY_BYTES, publishNaiNativePage } from "../lib/source-evidence/nai-page.js";
import { observationNow } from "../lib/observation-clock.js";


// --- NAI Global: Infabode public GraphQL feed ---

export const NAI_WIDGET_URL = "https://ab.infabode.com/nai-global/listings3";
export const NAI_PUBLIC_POST_URL = "https://infabode.com/graphql";
export const NAI_LISTING_URL_BASE = "https://infabode.com/services/listings";
// Infabode accepts 100 rows per public GraphQL page. Its widget uses 18, but
// retaining that UI-sized page makes a complete 116-office monitor take dozens
// of slow round trips. A bounded 100-row page preserves offset pagination
// while making the source practical to refresh.
export const NAI_PAGE_SIZE = boundedInt(process.env.NAI_PAGE_SIZE, 100, 18, 100);
// Infabode occasionally accepts a request then stalls while streaming the body.
// This must bound both headers and body consumption: timing out only `fetch()`
// leaves `res.text()` unbounded and can strand the entire enumeration pass.
export const NAI_GRAPHQL_TIMEOUT_MS = boundedInt(
  process.env.NAI_GRAPHQL_TIMEOUT_MS,
  30000,
  5000,
  60000
);
// The public API becomes unreliable when every member-office id is placed in
// one large filter. Enumerating the live widget offices in modest, disjoint
// batches returns the same public feed without making a partial source result
// look complete. Each batch is paginated to its own short page.
export const NAI_SOURCE_BATCH_SIZE = boundedInt(process.env.NAI_SOURCE_BATCH_SIZE, 40, 1, 40);
// Each batch is independently paginated. A small bounded fan-out makes the
// full public-feed pass finish in practical time without turning a source
// timeout into an unbounded concurrency storm.
export const NAI_ENUMERATION_CONCURRENCY = boundedInt(
  process.env.NAI_ENUMERATION_CONCURRENCY,
  2,
  1,
  3
);
export const NAI_CONTENT_TYPE_BY_TX: Record<Tx, number> = { sale: 4, lease: 10 };
export const NAI_SOURCE_IDS = [
  99487, 99571, 99491, 99492, 84593, 99494, 99495, 84587, 99573, 161338, 84617, 268182,
  84557, 99574, 99499, 268184, 99500, 85394, 99501, 99502, 99503, 99577, 84594, 209408,
  99505, 99506, 77674, 99507, 99508, 85523, 99509, 85516, 99510, 77668, 99511, 99513,
  99514, 99516, 99517, 99518, 99519, 84585, 92844, 99520, 99581, 99521, 99522, 84591,
  99523, 77643, 99524, 99525, 77682, 85417, 99526, 77670, 99527, 99530, 99532, 200927,
  99533, 99534, 87675, 194245, 99536, 99537, 87673, 84622, 99538, 99540, 210201, 194610,
  99543, 77675, 86241, 87997, 149117, 234516, 99545, 99546, 92845, 99548, 99549, 99550,
  99583, 182876, 99551, 99531, 99552, 84621, 99486, 99554, 99555, 99556, 83286, 294858,
  268194, 99557, 92846, 77680, 99558, 99559, 99560, 268195, 99561, 99535, 99584, 99562,
  99563, 109852, 99498, 99566, 99567, 99569, 99585, 92843,
];
export const NAI_SOURCE_DISCOVERY_TIMEOUT_MS = boundedInt(
  process.env.NAI_SOURCE_DISCOVERY_TIMEOUT_MS,
  15000,
  3000,
  60000
);
export const NAI_SOURCE_DISCOVERY_MAX_SCRIPTS = 20;
export const NAI_SOURCE_DISCOVERY_MAX_BODY_BYTES = 750_000;
export const NAI_SOURCE_DISCOVERY_MIN_IDS = Math.floor(NAI_SOURCE_IDS.length * 0.75);
export const NAI_SOURCE_DISCOVERY_MAX_IDS = 500;
export const NAI_SOURCE_DISCOVERY_PARSER = "next-static-nai-office-array-v1";

export type NaiSourceIdDiscovery = {
  sourceIds: number[];
  usedFallback: boolean;
  warning: string | null;
  provenance: {
    mode: "live-widget-js" | "documented-fallback";
    widgetUrl: string;
    scriptUrl: string | null;
    parser: string;
    sourceIdCount: number;
    sourceIdsSha256: string;
    configSha256: string | null;
  };
};

type NaiSourceIdDiscoveryOptions = {
  fetchImpl?: typeof fetch;
  strict?: boolean;
  widgetUrl?: string;
  timeoutMs?: number;
};

function naiSha256(value: string): string {
  return createHash("sha256").update(value).digest("hex");
}

function naiDiscoveryError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

class NaiDiscoveryUnsettledError extends Error {
  constructor(cause: unknown) {
    super(`NAI discovery response cleanup was not acknowledged: ${naiDiscoveryError(cause)}`, { cause });
    this.name = "NaiDiscoveryUnsettledError";
  }
}

async function fetchNaiDiscoveryText(
  url: string,
  fetchImpl: typeof fetch,
  timeoutMs: number,
  referer = NAI_WIDGET_URL
): Promise<string> {
  const controller = new AbortController();
  let response: Response | undefined;
  let reader: ResponseBodyReader | undefined;
  let readFailure: { error: unknown } | undefined;
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timeout = setTimeout(() => {
      controller.abort();
      reject(new Error(`request timed out after ${timeoutMs}ms`));
    }, timeoutMs);
  });
  try {
    response = await Promise.race([
      fetchImpl(url, {
        headers: {
          referer,
          "user-agent": "Mozilla/5.0 CRE collector",
        },
        signal: controller.signal,
      }),
      deadline,
    ]);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const contentLength = Number(response.headers.get("content-length"));
    if (Number.isFinite(contentLength) && contentLength > NAI_SOURCE_DISCOVERY_MAX_BODY_BYTES) {
      throw new Error(`body exceeds ${NAI_SOURCE_DISCOVERY_MAX_BODY_BYTES} bytes`);
    }
    if (!response.body) return "";
    reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let totalBytes = 0;
    while (true) {
      const { done, value } = await Promise.race([
        reader.read().catch((error: unknown) => { readFailure = { error }; throw error; }),
        deadline,
      ]);
      if (done) break;
      totalBytes += value.byteLength;
      if (totalBytes > NAI_SOURCE_DISCOVERY_MAX_BODY_BYTES) {
        throw new Error(`body exceeds ${NAI_SOURCE_DISCOVERY_MAX_BODY_BYTES} bytes`);
      }
      chunks.push(value);
    }
    const body = new Uint8Array(totalBytes);
    let offset = 0;
    for (const chunk of chunks) {
      body.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return new TextDecoder().decode(body);
  } catch (error) {
    controller.abort();
    await Promise.resolve();
    // A separate one-second cleanup allowance bounds refusal; it is not an
    // observed provider duration or permission to continue without an ACK.
    const readError = readFailure ? readFailure.error : error;
    let settled = reader
      ? await settleResponseBodyRead(reader, readError, 1_000)
      : await cancelResponseBody(response?.body ?? null, 1_000);
    if (!settled && reader && readFailure && readFailure.error !== readError) {
      settled = await settleResponseBodyRead(reader, readFailure.error, 0);
    }
    if (!settled) {
      throw new NaiDiscoveryUnsettledError(error);
    }
    throw error;
  } finally {
    if (timeout) clearTimeout(timeout);
    reader?.releaseLock();
  }
}

export function naiWidgetScriptUrls(html: string, widgetUrl = NAI_WIDGET_URL): string[] {
  const widget = new URL(widgetUrl);
  const urls: string[] = [];
  const seen = new Set<string>();
  for (const match of html.matchAll(/<script\b[^>]*\bsrc=["']([^"']+)["'][^>]*>/gi)) {
    const url = new URL(match[1]!, widget);
    if (
      url.origin !== widget.origin ||
      !url.pathname.startsWith("/_next/static/chunks/") ||
      !url.pathname.endsWith(".js") ||
      seen.has(url.href)
    ) {
      continue;
    }
    seen.add(url.href);
    urls.push(url.href);
    if (urls.length >= NAI_SOURCE_DISCOVERY_MAX_SCRIPTS) break;
  }
  return urls;
}

/**
 * Parse the widget's domestic NAI-office config without evaluating provider JS.
 * The domestic and international configs are emitted as contiguous arrays of
 * exact `{id,name,country}` objects. Only one current array is large enough to
 * satisfy the domestic-list sanity bound; ambiguity or malformed IDs fails.
 */
export function parseNaiSourceIdsFromScript(
  script: string,
  scriptUrl: string
): NaiSourceIdDiscovery | null {
  const objectPattern =
    String.raw`\{id:(\d+),name:"((?:\\.|[^"\\])*)",country:(?:null|"(?:\\.|[^"\\])*")\}`;
  const arrayPattern = new RegExp(String.raw`\[((?:${objectPattern},?)+)\]`, "g");
  const candidates: Array<{ literal: string; sourceIds: number[] }> = [];
  for (const match of script.matchAll(arrayPattern)) {
    const literal = match[0]!;
    const entries = [...literal.matchAll(new RegExp(objectPattern, "g"))];
    const sourceIds = entries.map((entry) => Number(entry[1]));
    const names = entries.map((entry) => entry[2]!);
    if (
      sourceIds.length >= NAI_SOURCE_DISCOVERY_MIN_IDS &&
      names.every((name) => /^NAI(?: |$)/.test(name)) &&
      names.includes("NAI Global")
    ) {
      candidates.push({ literal, sourceIds });
    }
  }
  if (!candidates.length) return null;
  if (candidates.length !== 1) {
    throw new Error(
      `ambiguous NAI office config in ${scriptUrl}: found ${candidates.length} sane-size arrays`
    );
  }
  const candidate = candidates[0]!;
  if (candidate.sourceIds.length > NAI_SOURCE_DISCOVERY_MAX_IDS) {
    throw new Error(
      `NAI office config in ${scriptUrl} has ${candidate.sourceIds.length} ids, above ${NAI_SOURCE_DISCOVERY_MAX_IDS}`
    );
  }
  if (
    candidate.sourceIds.some((id) => !Number.isSafeInteger(id) || id <= 0) ||
    new Set(candidate.sourceIds).size !== candidate.sourceIds.length
  ) {
    throw new Error(`NAI office config in ${scriptUrl} contains invalid or duplicate ids`);
  }
  return {
    sourceIds: candidate.sourceIds,
    usedFallback: false,
    warning: null,
    provenance: {
      mode: "live-widget-js",
      widgetUrl: NAI_WIDGET_URL,
      scriptUrl,
      parser: NAI_SOURCE_DISCOVERY_PARSER,
      sourceIdCount: candidate.sourceIds.length,
      sourceIdsSha256: naiSha256(candidate.sourceIds.join(",")),
      configSha256: naiSha256(candidate.literal),
    },
  };
}

function naiDocumentedSourceIdFallback(error: unknown, widgetUrl: string): NaiSourceIdDiscovery {
  const warning =
    `live NAI widget source-id discovery failed; using ${NAI_SOURCE_IDS.length} documented ids: ` +
    naiDiscoveryError(error);
  return {
    sourceIds: [...NAI_SOURCE_IDS],
    usedFallback: true,
    warning,
    provenance: {
      mode: "documented-fallback",
      widgetUrl,
      scriptUrl: null,
      parser: NAI_SOURCE_DISCOVERY_PARSER,
      sourceIdCount: NAI_SOURCE_IDS.length,
      sourceIdsSha256: naiSha256(NAI_SOURCE_IDS.join(",")),
      configSha256: null,
    },
  };
}

export async function discoverNaiSourceIds(
  options: NaiSourceIdDiscoveryOptions = {}
): Promise<NaiSourceIdDiscovery> {
  const fetchImpl = options.fetchImpl ?? fetch;
  const strict = options.strict ?? true;
  const widgetUrl = options.widgetUrl ?? NAI_WIDGET_URL;
  const timeoutMs = options.timeoutMs ?? NAI_SOURCE_DISCOVERY_TIMEOUT_MS;
  try {
    const html = await fetchNaiDiscoveryText(widgetUrl, fetchImpl, timeoutMs, widgetUrl);
    const scriptUrls = naiWidgetScriptUrls(html, widgetUrl);
    if (!scriptUrls.length) throw new Error("widget HTML contains no eligible Next.js script chunks");
    const scriptErrors: string[] = [];
    for (const scriptUrl of scriptUrls) {
      try {
        const script = await fetchNaiDiscoveryText(scriptUrl, fetchImpl, timeoutMs, widgetUrl);
        const discovered = parseNaiSourceIdsFromScript(script, scriptUrl);
        if (discovered) {
          discovered.provenance.widgetUrl = widgetUrl;
          const liveIds = new Set(discovered.sourceIds);
          const missingDocumentedIds = NAI_SOURCE_IDS.filter((id) => !liveIds.has(id));
          if (strict && missingDocumentedIds.length) {
            throw new Error(
              `live NAI office config omitted ${missingDocumentedIds.length} documented id(s): ` +
                missingDocumentedIds.join(",")
            );
          }
          return discovered;
        }
      } catch (error) {
        if (error instanceof NaiDiscoveryUnsettledError) throw error;
        scriptErrors.push(`${scriptUrl}: ${naiDiscoveryError(error)}`);
      }
    }
    const suffix = scriptErrors.length ? `; ${scriptErrors.join("; ")}` : "";
    throw new Error(`no validated domestic NAI office config found in ${scriptUrls.length} chunks${suffix}`);
  } catch (error) {
    if (error instanceof NaiDiscoveryUnsettledError) throw error;
    const wrapped = new Error(`NAI source organization discovery failed: ${naiDiscoveryError(error)}`);
    if (strict) throw wrapped;
    return naiDocumentedSourceIdFallback(wrapped, widgetUrl);
  }
}

let naiLiveSourceIdDiscovery: Promise<NaiSourceIdDiscovery> | null = null;

async function resolveNaiSourceIds(strict: boolean): Promise<NaiSourceIdDiscovery> {
  if (!naiLiveSourceIdDiscovery) {
    naiLiveSourceIdDiscovery = discoverNaiSourceIds({ strict: true });
  }
  try {
    return await naiLiveSourceIdDiscovery;
  } catch (error) {
    if (error instanceof NaiDiscoveryUnsettledError) throw error;
    naiLiveSourceIdDiscovery = null;
    if (strict) throw error;
    return naiDocumentedSourceIdFallback(error, NAI_WIDGET_URL);
  }
}

export function naiStrictSourceDiscovery(monitor: boolean): boolean {
  if (!monitor) return true;
  return /^(1|true|yes)$/i.test(clean(process.env.NAI_STRICT_SOURCE_DISCOVERY) ?? "");
}

export function naiSourceDiscoveryNote(discovery: NaiSourceIdDiscovery): string {
  const provenance = discovery.provenance;
  const script = provenance.scriptUrl ? ` from ${provenance.scriptUrl}` : "";
  const configHash = provenance.configSha256 ? `; config sha256 ${provenance.configSha256}` : "";
  return (
    `${provenance.sourceIdCount} NAI source organization ids (${provenance.mode}${script}; ` +
    `${provenance.parser}; ids sha256 ${provenance.sourceIdsSha256}${configHash})` +
    (discovery.warning ? `; WARNING: ${discovery.warning}` : "")
  );
}

export const NAI_FEED_QUERY =
  "query GET_LISTINGS_PUBLIC_POSTS($filter: PostFilter, $offset: Int, $limit: Int) { publicPosts(filter: $filter, offset: $offset, limit: $limit) { id title summary content tags currency listingStatus price landSize sizeTotal sizeRangeH sizeRangeL url urlOriginal contactEmail urlDocument documentPreview updatedAt publishedAt contentType { id name } postImages { id url index } locations { id name geometry path } source { id socialLinks name bannerS3 logoS3(format: LOGO_100X100) } } }";

export const naiFeedPageCache = new Map<string, any[]>();
const naiFeedRowObservations = new WeakMap<object, DetailObservation>();

export function naiSourceIdBatches(sourceIds = NAI_SOURCE_IDS, batchSize = NAI_SOURCE_BATCH_SIZE): number[][] {
  const unique = [...new Set(sourceIds.filter((id) => Number.isInteger(id) && id > 0))];
  const boundedBatchSize = Math.max(1, Math.trunc(batchSize));
  const batches: number[][] = [];
  for (let index = 0; index < unique.length; index += boundedBatchSize) {
    batches.push(unique.slice(index, index + boundedBatchSize));
  }
  return batches;
}

export function naiFeedPageCacheKey(offset: number, sourceIds: number[] = NAI_SOURCE_IDS): string {
  return `${sourceIds.join(",")}:${offset}`;
}

/**
 * Infabode can repeat its final full page at later offsets instead of returning
 * a short page. The ordered post-id signature lets enumeration stop at that
 * verified replay instead of needlessly consuming the configured page cap.
 */
export function naiPageSignature(rows: any[]): string | null {
  const ids = rows
    .map((row) => naiPublicPostId(row?.id))
    .filter((id): id is string => !!id);
  return ids.length === rows.length && ids.length > 0 ? ids.join(",") : null;
}
export { naiPublicPostId } from "./pure/nai-identity.js";

export function naiResultTruncated(
  max: number,
  selected: number,
  knownEligible: number,
  incompleteSourceBatches: number,
  unenumeratedSourceBatches: number
): boolean {
  return (
    incompleteSourceBatches > 0 ||
    (Number.isFinite(max) &&
      (selected < knownEligible || unenumeratedSourceBatches > 0))
  );
}

const NAI_OFFICE_TRANSPORT_CODES = new Set([
  "EAI_AGAIN", "ENOTFOUND", "EHOSTUNREACH", "ENETUNREACH", "ECONNREFUSED",
  "ECONNRESET", "ETIMEDOUT", "UND_ERR_CONNECT_TIMEOUT", "UND_ERR_SOCKET",
]);

class NaiOfficeFetchRejectedError extends Error {
  readonly causeCode: string | null;

  constructor(error: TypeError) {
    super("NAI Infabode fetch failed before a response");
    const code: unknown = (error.cause as { code?: unknown } | undefined)?.code;
    this.causeCode = typeof code === "string" && NAI_OFFICE_TRANSPORT_CODES.has(code) ? code : null;
  }
}

class NaiOfficeTimeoutError extends Error {
  constructor(readonly httpStatus: number | null) {
    super("NAI Infabode office page timed out after settled cleanup");
  }
}

// An uncertain response must not permit another transaction or office request.
let naiOfficeCleanupFailure: ProviderCleanupUnknown | null = null;

export async function naiGraphqlPost(
  url: string,
  body: any,
  referer: string,
  timeoutMs = NAI_GRAPHQL_TIMEOUT_MS,
  retainOfficeTransportFailure = false
): Promise<any> {
  if (naiOfficeCleanupFailure) throw naiOfficeCleanupFailure;
  const controller = new AbortController();
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let timedOut = false;
  let officeResponse: Response | undefined;
  let readFailure: { error: unknown } | undefined;
  let bodySettled = false;
  const requestBody = JSON.stringify(body);
  const captureDir = process.env.CRE_NAI_NATIVE_CAPTURE_DIR;
  const capture = !!captureDir && url === NAI_PUBLIC_POST_URL && body?.operationName === "GET_LISTINGS_PUBLIC_POSTS";
  if (capture && (body?.query !== NAI_FEED_QUERY || process.env.CRE_NAI_NATIVE_CAPTURE_SINGLE_WRITER !== "1"))
    throw new NativeEvidenceTerminalError("NAI native capture failed");
  const office = retainOfficeTransportFailure && !capture && url === NAI_PUBLIC_POST_URL
    && body?.operationName === "GET_LISTINGS_PUBLIC_POSTS" && body?.query === NAI_FEED_QUERY;
  const startedAt = capture ? observationNow() : "";
  let reader: ResponseBodyReader | undefined;
  let stopped = false;
  const request = fetch(url, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      origin: new URL(referer).origin,
      referer,
      "user-agent": "Mozilla/5.0 CRE collector",
    },
    body: requestBody,
    signal: controller.signal,
  }).then(response => {
    if (office) officeResponse = response;
    return response;
  }).catch((error: unknown) => {
    // Only a failure of fetch itself before headers earns this receipt.
    // HTTP, response-body, and native custody failures keep their original paths.
    if (retainOfficeTransportFailure && !capture && error instanceof TypeError && error.message === "fetch failed") {
      throw new NaiOfficeFetchRejectedError(error);
    }
    throw error;
  });
  // Keep the deadline live through both fetch and response-body consumption.
  // `fetch()` can settle as soon as response headers arrive; clearing a timer
  // there would leave a stalled `res.text()` unbounded.
  const deadline = new Promise<never>((_, reject) => {
    timeout = setTimeout(() => {
      timedOut = true;
      controller.abort();
      reject(new Error(`Infabode GraphQL request timed out after ${timeoutMs}ms`));
    }, timeoutMs);
  });
  let res: Response;
  let text: string;
  try {
    if (capture || office) {
      const received = await Promise.race([
        request.then(async (response) => {
          if (stopped) {
            if (capture) await cancelResponseBody(response.body, 1_000);
            throw new Error("NAI deadline expired");
          }
          const chunks: Uint8Array[] = [];
          let bytes = 0;
          if (response.body) {
            reader = response.body.getReader();
            while (true) {
              const next = await reader.read().catch((error: unknown) => {
                readFailure = { error };
                throw error;
              });
              if (stopped) throw new Error("NAI deadline expired");
              if (next.done) break;
              bytes += next.value.byteLength;
              if (bytes > NAI_CAPTURE_MAX_BODY_BYTES) throw new Error("response limit");
              chunks.push(next.value);
            }
          }
          return { res: response, bytes: Buffer.concat(chunks, bytes) };
        }),
        deadline,
      ]);
      res = received.res;
      bodySettled = true;
      if (capture) {
        await publishNaiNativePage(captureDir, { requestUrl: url, finalUrl: res.url, status: res.status,
          startedAt, finishedAt: observationNow(), requestBody, responseBody: received.bytes });
      }
      text = new TextDecoder("utf-8", { fatal: capture }).decode(received.bytes);
    } else {
      ({ res, text } = await Promise.race([
        request.then(async (response) => ({ res: response, text: await response.text() })),
        deadline,
      ]));
    }
  } catch (error) {
    if (office) {
      if (timeout) clearTimeout(timeout);
      stopped = true;
      controller.abort();
      await Promise.resolve();
      // Before headers, wait for fetch rejection or cancel its eventual body.
      // An abort alone is not an acknowledgement of response settlement.
      let cleanupTimer: ReturnType<typeof setTimeout> | undefined;
      const readError = readFailure?.error ?? error;
      try {
        bodySettled = reader
          ? await settleResponseBodyRead(reader, readError, NAI_OFFICE_CLEANUP_TIMEOUT_MS)
          : await Promise.race([
            request.then(response => cancelResponseBody(response.body, NAI_OFFICE_CLEANUP_TIMEOUT_MS), () => true),
            new Promise<boolean>(resolve => { cleanupTimer = setTimeout(() => resolve(false), NAI_OFFICE_CLEANUP_TIMEOUT_MS); }),
          ]);
      } finally {
        if (cleanupTimer) clearTimeout(cleanupTimer);
      }
      if (!bodySettled && reader && readFailure && readFailure.error !== readError) {
        // A second cancel on an already closed reader cannot prove cleanup.
        bodySettled = await reader.closed.then(() => false, reason => reason === readFailure?.error);
      }
      if (!bodySettled) {
        naiOfficeCleanupFailure = new ProviderCleanupUnknown("NAI office response cleanup unconfirmed");
        throw naiOfficeCleanupFailure;
      }
      // An observed denial or slowdown response never becomes a timeout retry.
      if (timedOut && (!officeResponse || officeResponse.ok)) {
        throw new NaiOfficeTimeoutError(officeResponse?.status ?? null);
      }
      throw error;
    }
    if (!capture) throw error;
    stopped = true;
    controller.abort();
    if (!reader || !(await settleResponseBodyRead(reader, error, 1_000))) {
      throw new NativeEvidenceTerminalError("NAI native capture failed: response settlement unconfirmed");
    }
    throw new NativeEvidenceTerminalError("NAI native capture failed");
  } finally {
    stopped = true;
    if (timeout) clearTimeout(timeout);
    if (!office || bodySettled) reader?.releaseLock();
  }
  let parsed: any = null;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new Error(`Infabode GraphQL returned non-JSON HTTP ${res.status}`);
  }
  if (!res.ok || parsed.errors?.length) {
    const msg = parsed.errors?.map((e: any) => e?.message).filter(Boolean).join("; ");
    throw new Error(`Infabode GraphQL HTTP ${res.status}${msg ? `: ${msg}` : ""}`);
  }
  return parsed.data;
}

export async function fetchNaiFeedPage(
  offset: number,
  sourceIds: number[] = NAI_SOURCE_IDS,
  retainOfficeTransportFailure = false
): Promise<any[]> {
  const cacheKey = naiFeedPageCacheKey(offset, sourceIds);
  const cached = naiFeedPageCache.get(cacheKey);
  if (cached) return cached;
  const data = await naiGraphqlPost(
    NAI_PUBLIC_POST_URL,
    {
      operationName: "GET_LISTINGS_PUBLIC_POSTS",
      query: NAI_FEED_QUERY,
      variables: {
        offset,
        limit: NAI_PAGE_SIZE,
        filter: {
          contentTypesIds: [NAI_CONTENT_TYPE_BY_TX.sale, NAI_CONTENT_TYPE_BY_TX.lease],
          sourcesIds: sourceIds,
          locationsIds: [],
          title: "",
        },
      },
    },
    NAI_WIDGET_URL,
    NAI_GRAPHQL_TIMEOUT_MS,
    retainOfficeTransportFailure
  );
  if (!Array.isArray(data?.publicPosts)) {
    throw new Error("Infabode GraphQL response lacks a publicPosts array");
  }
  const rows = data.publicPosts;
  const observed = detailObservation("infabode_public_posts_graphql", "live");
  for (const row of rows) {
    if (row && typeof row === "object") naiFeedRowObservations.set(row, observed);
  }
  naiFeedPageCache.set(cacheKey, rows);
  return rows;
}

export function naiLocation(partsSource: any[]): { city: string | null; state: string | null; country: string | null } {
  const path = clean(partsSource[0]?.path ?? partsSource[0]?.name);
  const parts = path ? path.split(",").map((p) => clean(p)).filter(Boolean) : [];
  return {
    city: parts[0] ?? null,
    state: parts.find((p) => /^[A-Z]{2}$/.test(p ?? "")) ?? null,
    country: parts.find((p) => /^United States$/i.test(p ?? "")) ?? "US",
  };
}

export { naiDocumentUrls, naiImageUrls } from "./pure/nai-assets.js";

export function naiPriceText(detail: any): string | null {
  if (detail?.price === null || detail?.price === undefined) return null;
  const value = String(detail.price);
  const currency = clean(detail.currency);
  return currency ? `${currency} ${value}` : value;
}

export function naiSizeText(detail: any): string | null {
  const pieces = [
    num(detail?.sizeTotal) ? `${detail.sizeTotal} SF` : null,
    num(detail?.sizeRangeL) || num(detail?.sizeRangeH)
      ? `${detail.sizeRangeL ?? "?"}-${detail.sizeRangeH ?? "?"} SF`
      : null,
    num(detail?.landSize) ? `${detail.landSize} acres land` : null,
  ].filter(Boolean);
  return pieces.length ? pieces.join("; ") : null;
}

/**
 * Derive building class from the NAI tags array.
 * Infabode tags carry explicit "BuildingClassA", "BuildingClassB", "BuildingClassC"
 * tokens. Returns the first matched class letter via normBuildingClass, or null.
 */
export function naiBuildingClassFromTags(tags: any): "A" | "B" | "C" | "D" | null {
  if (!Array.isArray(tags)) return null;
  for (const tag of tags) {
    const s = typeof tag === "string" ? tag.trim() : null;
    if (!s) continue;
    // Match "BuildingClassA", "BuildingClassB", "BuildingClassC" (case-insensitive).
    const m = s.match(/^BuildingClass([A-Da-d])$/i);
    if (m) return normBuildingClass(m[1]) as "A" | "B" | "C" | "D" | null;
  }
  return null;
}

export function naiListingStatus(detail: any): string | null {
  const value = detail?.listingStatus;
  if (Array.isArray(value)) {
    const statuses = value.map((status) => clean(status)).filter(Boolean);
    return statuses.length ? statuses.join(",") : null;
  }
  return clean(value);
}

export function naiHasListingStatus(detail: any, wantedStatus: string): boolean {
  const wanted = clean(wantedStatus)?.toUpperCase();
  if (!wanted) return false;
  const values: unknown[] = Array.isArray(detail?.listingStatus)
    ? detail.listingStatus
    : [detail?.listingStatus];
  return values.some((value) => clean(value)?.toUpperCase() === wanted);
}

/**
 * Infabode historically labelled lease posts FOR_SALE_ON_MARKET too. From about
 * 2026-12-26 its lease posts carry FOR_LEASE_ON_MARKET and none carry the sale
 * label, so a sale-only rule left the lease half empty and the whole NAI Global
 * artifact was refused ("no lease listing rows found", AGENTIC-7808). Lease keeps
 * the legacy label and accepts the new one; sale is unchanged.
 */
export const NAI_ELIGIBLE_LISTING_STATUSES: Record<Tx, readonly string[]> = {
  sale: ["FOR_SALE_ON_MARKET"],
  lease: ["FOR_SALE_ON_MARKET", "FOR_LEASE_ON_MARKET"],
};

/**
 * The publicPosts feed includes historical posts. Keep one eligibility rule for
 * both full ingestion and monitoring so the two paths compare like-for-like.
 */
export function naiIsSourceEligible(row: any, tx: Tx): boolean {
  return (
    Number(row?.contentType?.id) === NAI_CONTENT_TYPE_BY_TX[tx] &&
    NAI_ELIGIBLE_LISTING_STATUSES[tx].some((status) => naiHasListingStatus(row, status))
  );
}

// Harvest media/links/documents from the Infabode publicPost detail payload.
// There is no rendered detail page (the source is a GraphQL JSON API), so a
// minimal ScrapedDoc is synthesized from detail.content (HTML that may embed a
// video/tour iframe) and detail.postImages, then the stranded structured fields
// are promoted via ctx.extra*: urlDocument/documentPreview -> documents,
// urlOriginal -> external_listing link, source.socialLinks -> social links.
// Pure (no network); never throws (harvestDetail is guarded). Returns nothing
// useful when detailError is set or detail is absent.
export function harvestNai(row: any, detail: any): {
  media: any[];
  links: any[];
  documents: any[];
  images: string[];
} {
  if (!detail || typeof detail !== "object") return { media: [], links: [], documents: [], images: [] };
  const content = typeof detail.content === "string" ? detail.content : "";
  const images = naiImageUrls(row, detail);
  const docUrls = naiDocumentUrls(detail);
  const extraLinks: (LinkItem | string)[] = [];
  const original = clean(detail.urlOriginal);
  if (original) extraLinks.push({ url: original, rel: null, linkType: "external_listing" });
  for (const s of Array.isArray(detail?.source?.socialLinks) ? detail.source.socialLinks : []) {
    const u =
      typeof s === "string" ? clean(s) : clean(s?.url) ?? clean(s?.href) ?? clean(s?.link);
    if (u) extraLinks.push(u); // re-classified (facebook/linkedin/... -> social)
  }
  const synthetic: ScrapedDoc = { rawHtml: content, markdown: "", links: [], images };
  const r = harvestDetail(synthetic, {
    extraDocs: docUrls,
    extraImages: images,
    extraLinks,
  });
  return { media: r.media, links: r.links, documents: r.documents, images: r.images };
}

/** Explicit property facts in the Infabode post's two-cell editor tables. */
function naiPhysicalFacts(content: unknown): { yearBuilt?: number; assetType?: string } {
  if (typeof content !== "string" || !content.trim()) return {};
  const $ = cheerio.load(content);
  const facts = new Map<string, Map<string, string>>();
  $("table tr").each((_, row) => {
    const cells = $(row).children("td,th");
    // Nested tables are not one unambiguous label/value pair.
    if (
      cells.length !== 2 || $(row).parents("table").length !== 1 || cells.find("table").length
    ) return;
    const label = cells.eq(0).text().replace(/\s+/g, " ").trim()
      .replace(/\s*:\s*$/, "").toLowerCase();
    if (label !== "year built" && label !== "property type") return;
    const value = clean(cells.eq(1).text().replace(/\s+/g, " "));
    if (!value) return;
    const values = facts.get(label) ?? new Map<string, string>();
    const key = value.toLowerCase();
    if (!values.has(key)) values.set(key, value);
    facts.set(label, values);
  });
  const unique = (label: string): string | undefined => {
    const values = facts.get(label);
    return values?.size === 1 ? values.values().next().value : undefined;
  };
  const year = unique("year built");
  return {
    yearBuilt: year && /^\d{4}$/.test(year) && Number(year) > 1700 && Number(year) < 2100
      ? Number(year)
      : undefined,
    assetType: unique("property type"),
  };
}

export function naiListingFromFeed(
  row: any,
  tx: Tx,
  detail: any,
  detailError: string | null,
  useFeedScalars = false,
  observation: DetailObservation | null = null
): any {
  // The publicPosts feed carries the public listing detail fields, including
  // price, size, contacts, documents, and the provider status label.
  const scalarSource = detail ?? (useFeedScalars ? row : null);
  const physicalFacts = !detailError ? naiPhysicalFacts(scalarSource?.content) : {};
  const id = Number(row?.id);
  const sourceLocations = Array.isArray(detail?.locations) && detail.locations.length ? detail.locations : row?.locations;
  const loc = naiLocation(Array.isArray(sourceLocations) ? sourceLocations : []);
  const coords = detail?.locations?.[0]?.geometry?.coordinates;
  const priceText = naiPriceText(scalarSource);
  const docs = detailError ? [] : naiDocumentUrls(detail);
  // Capture-everything harvest runs only on a clean publicPosts row. The
  // unified `documents` channel supersedes `brochures` when harvest fires, so
  // the same urlDocument is not inserted twice.
  const harvested = !detailError && detail ? harvestNai(row, detail) : null;
  const contacts =
    !detailError && clean(detail?.contactEmail)
      ? [
          {
            name: null,
            email: clean(detail.contactEmail),
            company: clean(detail?.source?.name ?? row?.source?.name) ?? "NAI Global",
            isPrimary: true,
          },
        ]
      : [];
  // Scalar lift from the publicPosts payload.
  // canonicalUrl: sourceWebsiteUrl == publicPost.urlOriginal.
  // salePrice / leaseRate: publicPost.price keyed by transactionMode using
  //   parseAmountIgnoringCurrencyLabel (provider sends 'POUND' label on USD values).
  // highlights: tags[] array passed through as-is.
  // minDivisibleSf / maxDivisibleSf: publicPost.sizeRangeL / sizeRangeH (non-zero).
  // buildingClass: tags BuildingClassA/B/C via naiBuildingClassFromTags.
  // extraFacts: listingOffice and sourceOrganization.name for long-tail capture.
  // statusBadge: NOT emitted — publicPost.listingStatus is contaminated (lease rows
  //   carry ['FOR_SALE_ON_MARKET']); skip entirely per the gap doc DQ guard.
  const tags = Array.isArray(detail?.tags) ? detail.tags : [];
  const detailScalars = scalarSource
    ? {
        canonicalUrl: clean(scalarSource?.urlOriginal ?? scalarSource?.url),
        ...(tx === "sale"
          ? { salePriceUsd: parseAmountIgnoringCurrencyLabel(priceText) }
          : { leaseRateMin: parseAmountIgnoringCurrencyLabel(priceText) }),
        highlights: tags.length ? [...tags] : undefined,
        minDivisibleSf: num(scalarSource?.sizeRangeL) || undefined,
        maxDivisibleSf: num(scalarSource?.sizeRangeH) || undefined,
        buildingClass: naiBuildingClassFromTags(tags) ?? undefined,
        extraFacts: (() => {
          const facts: Record<string, string> = {};
          // listing_office: the NAI member organization name (e.g. 'NAI Excel').
          const office = clean(detail?.source?.name ?? row?.source?.name);
          if (office) facts["listing_office"] = office;
          // source_organization_name: only distinct from listing_office when the
          // sourceOrganization has a different name than the feed source.
          const sourceOrg = clean((detail?.source ?? row?.source)?.name);
          if (sourceOrg && sourceOrg !== office) facts["source_organization_name"] = sourceOrg;
          return Object.keys(facts).length ? facts : undefined;
        })(),
      }
    : {};

  return {
    id: Number.isFinite(id) ? `infabode:${id}` : null,
    name: clean(detail?.title ?? row?.title),
    transactionType: tx === "sale" ? "Sale" : "Lease",
    // contentType is a publication category, retained verbatim in the raw post.
    assetType: physicalFacts.assetType,
    yearBuilt: physicalFacts.yearBuilt,
    description: stripHtmlText(detail?.content) ?? clean(detail?.summary ?? row?.summary),
    city: loc.city,
    state: loc.state,
    country: loc.country,
    latitude: Array.isArray(coords) ? num(coords[1]) : null,
    longitude: Array.isArray(coords) ? num(coords[0]) : null,
    salePriceText: tx === "sale" ? priceText : null,
    leaseRateText: tx === "lease" ? priceText : null,
    sizeText: naiSizeText(scalarSource),
    buildingSizeSqft: num(scalarSource?.sizeTotal),
    lotSizeAcres: num(scalarSource?.landSize),
    // The publicPost size range maps to the available/divisible square-foot
    // columns cre_ingest.to_row carries. minDivisibleSf/maxDivisibleSf are set
    // by detailScalars above; availableSf remains the existing mapping.
    ...(scalarSource
      ? {
          availableSf:
            num(scalarSource?.sizeRangeL) ?? num(scalarSource?.sizeRangeH) ?? num(scalarSource?.sizeTotal),
        }
      : {}),
    listingOffice: clean(detail?.source?.name ?? row?.source?.name),
    sourceCompany: clean(detail?.source?.name ?? row?.source?.name),
    brokerIds: [],
    contactsDetailed: contacts,
    // When harvest fired (clean detail), documents ride the unified channel and
    // brochures is dropped to avoid a duplicate insert; otherwise keep the legacy
    // brochures so monitor/failed-detail output is byte-identical.
    ...(harvested
      ? {
          brochures: undefined,
          documents: harvested.documents,
          media: harvested.media,
          links: harvested.links,
          markdown:
            typeof detail?.content === "string" && stripHtmlText(detail.content)
              ? stripHtmlText(detail.content)
              : undefined,
        }
      : { brochures: docs.map((url) => ({ name: titleFromFilename(url), url })) }),
    photos: harvested && harvested.images.length ? harvested.images : naiImageUrls(row, detail),
    url: Number.isFinite(id) ? `${NAI_LISTING_URL_BASE}/${id}` : NAI_WIDGET_URL,
    lastUpdated: clean(row?.updatedAt ?? row?.publishedAt),
    feedRow: row,
    publicPost: detail ?? undefined,
    detailError: detailError ?? undefined,
    // Inventory-only and failed-detail rows may carry useful current card
    // fields, but must not authorize wholesale replacement of last-good child
    // collections in the ingest path.
    preserveChildCollections: !detail || detailError ? true : undefined,
    inventoryObservedAt: observation?.observedAt,
    detailObservedAt: detail && !detailError ? observation?.observedAt : undefined,
    freshnessProvenance: observation
      ? {
          detailScope: detail && !detailError ? "source_native_public_record" : "inventory_only",
          generationId: observation.generationId,
          method: observation.method,
          cacheDisposition: observation.cacheDisposition,
        }
      : undefined,
    sourceOrganization: detail?.source ?? row?.source,
    sourceWebsiteUrl: clean(detail?.urlOriginal ?? detail?.url),
    sourceSocialLinks: Array.isArray(detail?.source?.socialLinks) ? detail.source.socialLinks : undefined,
    listingStatus: naiListingStatus(detail),
    tags: tags.length ? tags : undefined,
    providerCurrency: clean(detail?.currency),
    // Phase-2 scalar fields (detail-gated, additive):
    ...detailScalars,
  };
}

type NaiOfficeInterruption = {
  officeBatch: number;
  offset: number;
  observedAt: string;
  causeCode: string | null;
  httpStatus: number | null;
  failureKind?: "settled_timeout";
  attempts?: number;
};

type NaiOfficePostOccurrence = {
  offset: number;
  position: number;
  repeatedPage: boolean;
  eligibleForTransaction: boolean;
  observation: DetailObservation;
  publicPost: any;
};

type NaiOfficeBatchResult = {
  rows: any[];
  enumeratedFeedRows: number;
  complete: boolean;
  evidence: {
    officeBatch: number;
    posts: NaiOfficePostOccurrence[];
  } | null;
};

// Bound successful-artifact growth independently of the existing interrupted
// raw-evidence path. Fingerprints compare exact feed values without copying URLs
// (which can carry query strings) or full source content into this receipt.
const NAI_MAX_RETAINED_POST_OCCURRENCES = 10_000;

function naiOccurrenceUrlHash(url: unknown): string | null {
  return typeof url === "string" && url.length > 0
    ? createHash("sha256").update(url).digest("hex")
    : null;
}

function naiPostOccurrences(
  results: NaiOfficeBatchResult[],
  tx: Tx,
  generationId: string,
  sourceIdsSha256: string,
  officeBatchCount: number
) {
  const occurrences: Array<Record<string, unknown>> = [];
  let observedCount = 0;
  for (const { evidence } of results) {
    if (!evidence) continue;
    observedCount += evidence.posts.length;
    for (const { offset, position, repeatedPage, eligibleForTransaction, observation, publicPost } of evidence.posts) {
      if (occurrences.length >= NAI_MAX_RETAINED_POST_OCCURRENCES) break;
      const nativeId = naiPublicPostId(publicPost.id);
      if (!nativeId || !Number.isSafeInteger(Number(nativeId))) continue;
      const providerOfficeId = naiPublicPostId(publicPost.source?.id);
      occurrences.push({
        nativeId,
        providerOfficeId: providerOfficeId && Number.isSafeInteger(Number(providerOfficeId)) ? providerOfficeId : null,
        officeBatch: evidence.officeBatch,
        offset,
        position,
        repeatedPage,
        eligibleForTransaction,
        observedAt: observation.observedAt,
        urlSha256: naiOccurrenceUrlHash(publicPost.url),
        urlOriginalSha256: naiOccurrenceUrlHash(publicPost.urlOriginal),
        postSha256: createHash("sha256").update(JSON.stringify(publicPost)).digest("hex"),
      });
    }
  }
  const header = {
    schema: "nai-global-post-occurrences-v1",
    sourceKey: "nai-global",
    requestedTransaction: tx,
    generationId,
    sourceUrl: NAI_PUBLIC_POST_URL,
    operation: "GET_LISTINGS_PUBLIC_POSTS",
    sourceIdsSha256,
    officeBatchCount,
    officeBatchSize: NAI_SOURCE_BATCH_SIZE,
    pageSize: NAI_PAGE_SIZE,
    // Includes formerly eligible IDs whose terminal replay is now ineligible.
    observedCount,
    omittedCount: observedCount - occurrences.length,
  };
  // Keep each observation comfortably below the source-evidence per-fact ceiling.
  const chunkSize = 2_000;
  const parts = Math.max(1, Math.ceil(occurrences.length / chunkSize));
  return Array.from({ length: parts }, (_, index) => ({
    ...header, part: index + 1, parts,
    occurrences: occurrences.slice(index * chunkSize, (index + 1) * chunkSize),
  }));
}

export async function srcNaiGlobal(
  tx: Tx, max: number, monitor: boolean, ownsPrivateRejectedOutput = false
): Promise<SourceResult> {
  if (naiOfficeCleanupFailure) throw naiOfficeCleanupFailure;
  const sourceIdDiscovery = await resolveNaiSourceIds(naiStrictSourceDiscovery(monitor));
  if (sourceIdDiscovery.warning) console.error(`  nai-global/${tx}: ${sourceIdDiscovery.warning}`);
  const sourceBatches = naiSourceIdBatches(sourceIdDiscovery.sourceIds);
  const generationId = refreshGenerationId();
  const retainOfficeObservations = ownsPrivateRejectedOutput && !monitor && !Number.isFinite(max) && PAGE_CAP === 0 &&
    requireFreshDetails() && !!generationId && !process.env.CRE_NAI_NATIVE_CAPTURE_DIR;
  const interruptions: NaiOfficeInterruption[] = [];
  const collectBatch = async (sourceIds: number[], batchIndex: number): Promise<NaiOfficeBatchResult> => {
    const evidence: NaiOfficeBatchResult["evidence"] =
      retainOfficeObservations && interruptions.length === 0 ? { officeBatch: batchIndex + 1, posts: [] } : null;
    const batchRows: any[] = [];
    const seenPageSignatures = new Set<string>();
    const seenIds = new Set<string>();
    const previouslyEligiblePostIds = new Set<string>();
    let enumeratedFeedRows = 0;
    let stoppedOnShortPage = false;
    let identityOverlap = false;
    for (let offset = 0;
      interruptions.length === 0 && (PAGE_CAP === 0 || offset < PAGE_CAP * NAI_PAGE_SIZE);
      offset += NAI_PAGE_SIZE) {
      let page: any[] | undefined;
      let retries = 0;
      while (!page) {
        try {
          page = await fetchNaiFeedPage(offset, sourceIds, retainOfficeObservations);
        } catch (error) {
          if (error instanceof NaiOfficeTimeoutError && retries < NAI_OFFICE_TIMEOUT_RETRIES && interruptions.length === 0) {
            await new Promise(resolve => setTimeout(resolve, NAI_OFFICE_TIMEOUT_RETRY_DELAY_MS));
            if (interruptions.length === 0) { retries++; continue; }
          }
          if (!(error instanceof NaiOfficeFetchRejectedError || error instanceof NaiOfficeTimeoutError)) throw error;
          interruptions.push({
            officeBatch: batchIndex + 1, offset, observedAt: observationNow(),
            causeCode: error instanceof NaiOfficeFetchRejectedError ? error.causeCode : "ETIMEDOUT",
            httpStatus: error instanceof NaiOfficeTimeoutError ? error.httpStatus : null,
            ...(error instanceof NaiOfficeTimeoutError ? { failureKind: "settled_timeout" as const, attempts: retries + 1 } : {}),
          });
          break;
        }
      }
      if (!page) break;
      const signature = naiPageSignature(page);
      const repeatedPage = signature !== null && seenPageSignatures.has(signature);
      if (evidence) {
        // Keep the unfiltered position. A terminal replay can contradict an
        // earlier eligible observation of the same post in this office batch.
        for (const [position, publicPost] of page.entries()) {
          const nativeId = naiPublicPostId(publicPost?.id);
          if (!nativeId) continue;
          const eligibleForTransaction = naiIsSourceEligible(publicPost, tx);
          if (!eligibleForTransaction && !(repeatedPage && previouslyEligiblePostIds.has(nativeId))) continue;
          const observation = naiFeedRowObservations.get(publicPost);
          if (observation?.cacheDisposition === "live" && generationMatches(observation.generationId)) {
            evidence.posts.push({ offset, position, observation, publicPost, repeatedPage, eligibleForTransaction });
            if (!repeatedPage) previouslyEligiblePostIds.add(nativeId);
          }
        }
      }
      if (repeatedPage) {
        console.error(
          `  nai-global/${tx}: office batch ${batchIndex + 1}/${sourceBatches.length}, API offset ${offset}, ` +
            "repeated page; provider enumeration remains incomplete"
        );
        break;
      }
      if (signature) seenPageSignatures.add(signature);
      const pageIds = page.map((row: any) => naiPublicPostId(row?.id)).filter((id: string | null): id is string => !!id);
      const noNewIds = pageIds.length > 0 && pageIds.every((id: string) => seenIds.has(id));
      if (new Set(pageIds).size !== pageIds.length || pageIds.some((id: string) => seenIds.has(id))) {
        identityOverlap = true;
      }
      for (const id of pageIds) seenIds.add(id);
      enumeratedFeedRows += page.length;
      // The public feed contains historical and inactive posts. Use the same
      // conservative eligibility rule on full and monitor paths so their
      // inventories cannot diverge and manufacture false monitor changes.
      const matching = page.filter((row: any) => naiIsSourceEligible(row, tx));
      batchRows.push(...matching);
      console.error(
        `  nai-global/${tx}: office batch ${batchIndex + 1}/${sourceBatches.length}, API offset ${offset}, ` +
          `${page.length} feed rows, ${batchRows.length} ${tx} collected`
      );
      if (noNewIds) {
        console.error(`  nai-global/${tx}: page has no new source identities; enumeration incomplete`);
        break;
      }
      if (page.length && !signature) {
        // A page with missing identities cannot establish complete coverage.
        console.error(`  nai-global/${tx}: page lacks stable identities; enumeration incomplete`);
        break;
      }
      if (page.length < NAI_PAGE_SIZE) {
        stoppedOnShortPage = true;
        break;
      }
    }
    return { rows: batchRows, enumeratedFeedRows, complete: stoppedOnShortPage && !identityOverlap, evidence };
  };

  // An unlimited run can enumerate disjoint source batches in a small bounded
  // fan-out. Capped runs stay sequential so a probe stops after enough
  // source-eligible rows have been found.
  const batchResults: NaiOfficeBatchResult[] = [];
  if (Number.isFinite(max) && !requireFreshDetails()) {
    for (const [batchIndex, sourceIds] of sourceBatches.entries()) {
      const result = await collectBatch(sourceIds, batchIndex);
      batchResults.push(result);
      if (batchResults.reduce((count, batch) => count + batch.rows.length, 0) >= max) break;
    }
  } else {
    batchResults.push(
      ...(await pmap(sourceBatches, NAI_ENUMERATION_CONCURRENCY, (sourceIds, batchIndex) =>
        collectBatch(sourceIds, batchIndex)
      ).catch(error => { throw naiOfficeCleanupFailure ?? error; }))
    );
  }

  if (interruptions.length > 0) {
    // Bound the remaining work to in-flight pages. These posts are evidence only
    // and remain outside ordinary staging until separately qualified by post.
    const { officeBatch, offset, failureKind } = interruptions[0]!;
    const reason = failureKind === "settled_timeout" ? "office page timed out after settled cleanup" : "fetch failed before a response";
    throw new RetainedSourceError(
      new Error(`NAI Infabode ${reason} in office batch ${officeBatch} at offset ${offset}`),
      [{
        schema: "nai-global-office-interruption-v1",
        sourceKey: "nai-global",
        requestedTransaction: tx,
        generationId,
        sourceUrl: NAI_PUBLIC_POST_URL,
        operation: "GET_LISTINGS_PUBLIC_POSTS",
        sourceIdsSha256: sourceIdDiscovery.provenance.sourceIdsSha256,
        officeBatchCount: sourceBatches.length,
        pageSize: NAI_PAGE_SIZE,
        failures: interruptions,
        batches: batchResults.flatMap(({ evidence, complete, enumeratedFeedRows }) => evidence
          ? [{
            officeBatch: evidence.officeBatch,
            posts: evidence.posts.filter((post) => !post.repeatedPage)
              .map(({ offset, observation, publicPost }) => ({ offset, observation, publicPost })),
            completed: complete,
            enumeratedFeedRows,
          }] : []),
      }],
    );
  }

  const eligibleRows: any[] = [];
  const seenPostIds = new Set<string>();
  for (const batch of batchResults) {
    for (const row of batch.rows) {
      const numericId = Number(row?.id);
      const id = Number.isFinite(numericId) ? String(numericId) : clean(row?.id);
      if (id && seenPostIds.has(id)) continue;
      if (id) seenPostIds.add(id);
      eligibleRows.push(row);
    }
  }
  const rows = eligibleRows.slice(0, Math.min(max, Number.MAX_SAFE_INTEGER));
  const incompleteSourceBatches = batchResults.filter((batch) => !batch.complete).length;
  const unenumeratedSourceBatches = sourceBatches.length - batchResults.length;
  const enumeratedFeedRows = batchResults.reduce((count, batch) => count + batch.enumeratedFeedRows, 0);
  const sourceBatchCoverage =
    batchResults.length === sourceBatches.length
      ? String(sourceBatches.length)
      : `${batchResults.length}/${sourceBatches.length}`;
  if (!rows.length) throw new Error(`no ${tx} listing rows found in NAI Global Infabode feed`);
  // A batch is complete only after its short page. Any page-cap hit makes the
  // source artifact explicitly truncated instead of allowing a monitor to
  // infer disappearances from an incomplete office subset. A finite
  // --max-items cap is also truncating whenever it slices known eligible rows
  // or stops before every provider-office batch has been enumerated.
  const truncated = naiResultTruncated(
    max,
    rows.length,
    eligibleRows.length,
    incompleteSourceBatches,
    unenumeratedSourceBatches
  );
  if (monitor) {
    // Monitor uses the same source-eligible inventory as the full path. It
    // neither activates a terminal status nor deactivates a listing; those
    // decisions remain outside the collector/monitor contract.
    const listings = rows.map((row) =>
      naiListingFromFeed(row, tx, row, null, false, naiFeedRowObservations.get(row) ?? null)
    );
    return {
      company: "NAI Global",
      sourceUrl: NAI_WIDGET_URL,
      method: "Infabode publicPosts GraphQL source-eligible enumeration with bulk public detail fields",
      totalAvailable: truncated ? null : listings.length,
      listings,
      truncated,
      note:
        `${naiSourceDiscoveryNote(sourceIdDiscovery)}. ` +
        "Monitor uses the same source-native public detail fields and FOR_SALE_ON_MARKET eligibility as full ingestion, without status activation or listing deactivation.",
    };
  }
  // publicPosts already carries the public detail fields needed for the normal
  // listing shape. A complete source refresh is now bounded by feed pages, not
  // by a potentially hours-long request-per-listing fanout.
  const listings = rows.map((row) => {
    const observation = naiFeedRowObservations.get(row) ?? null;
    if (requireFreshDetails() && (!observation || !generationMatches(observation.generationId))) {
      throw new Error(`NAI ${tx} row ${clean(row?.id) ?? "unknown"} lacks current-generation provenance`);
    }
    return naiListingFromFeed(row, tx, row, null, false, observation);
  });
  const activeListings = listings;
  return {
    company: "NAI Global",
    sourceUrl: NAI_WIDGET_URL,
    method: "Infabode bulk publicPosts GraphQL detail feed, offset paginated, filtered to FOR_SALE_ON_MARKET",
      totalAvailable: truncated ? null : activeListings.length,
    listings: activeListings,
    truncated,
    retainedObservations: retainOfficeObservations && generationId
      ? naiPostOccurrences(batchResults, tx, generationId, sourceIdDiscovery.provenance.sourceIdsSha256, sourceBatches.length)
      : undefined,
    note:
      `${naiSourceDiscoveryNote(sourceIdDiscovery)}; stable Infabode IDs and detail URLs captured. ` +
      `Documents and contacts remain URL-only when public fields exist. ` +
      `Scanned ${enumeratedFeedRows} bulk public-detail rows across ${sourceBatchCoverage} office batches for ${tx}; ` +
      `retained ${activeListings.length} source-eligible on-market rows.`,
  };
}
