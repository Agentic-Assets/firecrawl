/** Bounded, unqualified evidence from a caller-supplied enrichment result. */
import type { ScrapedDoc } from "../../types.js";
import { captureSourcePageContext } from "../source-page-context/index.js";
import { RetainedSourceError } from "../source-observations.js";
import { preservesJsonValue } from "../json-value.js";
export { preservesJsonValue } from "../json-value.js";

export type EnrichmentClaim = { sourceKey: string; externalId: string | null; url: string; transaction?: "sale" | "lease" };
const FIELD_BYTES = 256 * 1024;
const HTML_CONTEXT_BYTES = 2_000_000;
const OBSERVATION_BYTES = 2_500_000;
const GROUP_BYTES = 8 * 1024 * 1024;
const MAX_OBSERVATIONS = 10000;

function jsonBytes(value: unknown): number {
  const serialized = JSON.stringify(value);
  if (serialized === undefined) throw new Error("value is not JSON serializable");
  return Buffer.byteLength(serialized, "utf8");
}


function witness(item: EnrichmentClaim) {
  return { sourceKey: item.sourceKey, externalId: item.externalId, url: item.url,
    transaction: item.transaction ?? null, identity: "unverified" as const };
}

export function captureEnrichmentEvidence(item: EnrichmentClaim, doc: ScrapedDoc, capturedAt: string | null,
  options: { pageUrl?: string; kind?: "generic" | "buildout";
    qualification?: "usable_detail" | "rejected_missing_detail_shell" | "rejected_unqualified_detail";
    sourceObservation?: unknown; sourceObservationIncomplete?: boolean; sourceObservationError?: "capture_failed";
    sourceProjectionOnly?: boolean } = {}) {
  const { pageUrl = item.url, kind = "generic", qualification, sourceProjectionOnly = false } = options;
  const fields: Record<string, unknown> = {};
  const omissions: Record<string, string> = {};
  const docKeys = ["rawHtml", "markdown", "links", "images", "attributes", "metadata", "detailObservation"] as const;
  if (sourceProjectionOnly) {
    const statusCode = doc.metadata?.statusCode;
    if (typeof statusCode === "number" && Number.isInteger(statusCode) && statusCode >= 100 && statusCode <= 599) {
      fields.metadata = { statusCode };
    }
    omissions.scrapedDoc = "source_projection_only";
  }
  for (const key of sourceProjectionOnly ? [] : docKeys) {
    if (!Object.prototype.hasOwnProperty.call(doc, key)) continue;
    try {
      const original = doc[key];
      if (!preservesJsonValue(original)) { omissions[key] = "non_json_value"; continue; }
      const serialized = JSON.stringify(original);
      if (serialized === undefined) omissions[key] = "non_json_value";
      else if (Buffer.byteLength(serialized, "utf8") > FIELD_BYTES) omissions[key] = "field_byte_limit";
      else fields[key] = JSON.parse(serialized);
    } catch {
      omissions[key] = "not_json_serializable";
    }
  }
  let sourceObservation: unknown;
  if (options.sourceObservationError) omissions.sourceObservation = options.sourceObservationError;
  if (options.sourceObservation !== undefined) {
    try {
      if (!preservesJsonValue(options.sourceObservation)) omissions.sourceObservation = "invalid_source_observation";
      else if (jsonBytes(options.sourceObservation) > FIELD_BYTES) omissions.sourceObservation = "field_byte_limit";
      else {
        sourceObservation = JSON.parse(JSON.stringify(options.sourceObservation));
        if (options.sourceObservationIncomplete) omissions.sourceObservation = "source_observation_partial";
      }
    } catch { omissions.sourceObservation = "not_json_serializable"; }
  }
  let pageContext: ReturnType<typeof captureSourcePageContext> | null = null;
  if (sourceProjectionOnly) omissions.pageContext = "source_projection_only";
  else if (typeof doc.rawHtml === "string") {
    if (Buffer.byteLength(doc.rawHtml, "utf8") > HTML_CONTEXT_BYTES) omissions.pageContext = "html_byte_limit";
    else {
      try {
        pageContext = captureSourcePageContext(doc.rawHtml, { sourceUrl: pageUrl, detailObservedAt: capturedAt ?? undefined });
      } catch {
        omissions.pageContext = "context_capture_failed";
      }
    }
  } else omissions.pageContext = "raw_html_unavailable";
  const result = { event: `${kind}_enrichment_observation`, schema: `cre-${kind}-enrichment-observation/v1`,
    claim: witness(item), requestedPageUrl: pageUrl, capturedAt, captureClock: capturedAt === null ? "unavailable" : "collector_after_scrape_return",
    ...(qualification === undefined ? {} : { qualification }),
    ...(sourceObservation === undefined ? {} : { sourceObservation }),
    pageContextClockOrigin: capturedAt === null ? "unavailable" : "collector_after_scrape_return_not_provider_freshness",
    sourceFreshness: "unverified", cacheDisposition: "unverified", pageContext, scrapedDoc: fields, omissions };
  if (jsonBytes(result) <= OBSERVATION_BYTES) return result;
  const fieldOmissions = Object.fromEntries(Object.keys(fields).map((key) => [key, "observation_byte_limit"]));
  const { sourceObservation: discarded, ...rest } = result;
  return { ...rest, pageContext: null, scrapedDoc: {},
    omissions: { ...omissions, ...fieldOmissions, ...(pageContext === null ? {} : { pageContext: "observation_byte_limit" }),
      ...(discarded === undefined ? {} : { sourceObservation: "observation_byte_limit" }),
      observation: "observation_byte_limit" } };
}

export function failedEnrichmentEvidence(item: EnrichmentClaim, failure: "scrape_failed" | "evidence_capture_failed" | "native_redirect_not_listing" = "scrape_failed",
  kind: "generic" | "buildout" = "generic") {
  return { event: `${kind}_enrichment_failure`, schema: `cre-${kind}-enrichment-observation/v1`,
    claim: witness(item), failure, sourceFreshness: "unverified", cacheDisposition: "unverified" };
}

/** Retain input order and fail visibly if even explicit omission markers cannot fit. */
export function boundEnrichmentObservations(values: readonly unknown[]): unknown[] {
  const output: unknown[] = [];
  let bytes = 2;
  for (const value of values) {
    if (output.length >= MAX_OBSERVATIONS) {
      throw new RetainedSourceError(new Error("enrichment evidence count exceeds bound"), output);
    }
    const length = jsonBytes(value) + 1;
    if (bytes + length > GROUP_BYTES) {
      throw new RetainedSourceError(new Error("enrichment evidence bytes exceed bound"), output);
    }
    bytes += length;
    output.push(value);
  }
  return output;
}

/** Evidence overflow must not discard independently mapped listing rows. */
export function limitEnrichmentObservations(values: readonly unknown[]): {
  retainedObservations: readonly unknown[]; evidenceError?: string;
} {
  try { return { retainedObservations: boundEnrichmentObservations(values) }; }
  catch (error) {
    if (!(error instanceof RetainedSourceError)) throw error;
    return { retainedObservations: error.retainedObservations, evidenceError: error.message };
  }
}

/** Incrementally retain only the bounded prefix while preserving overflow state. */
export function createEnrichmentObservationAccumulator() {
  const retainedObservations: unknown[] = [];
  let bytes = 2;
  let evidenceError: string | undefined;
  return {
    append(value: unknown): boolean {
      if (evidenceError) return false;
      if (retainedObservations.length >= MAX_OBSERVATIONS) {
        evidenceError = "enrichment evidence count exceeds bound";
        return false;
      }
      const length = jsonBytes(value) + 1;
      if (bytes + length > GROUP_BYTES) {
        evidenceError = "enrichment evidence bytes exceed bound";
        return false;
      }
      bytes += length;
      retainedObservations.push(value);
      return true;
    },
    result() { return { retainedObservations, ...(evidenceError ? { evidenceError } : {}) }; },
  };
}