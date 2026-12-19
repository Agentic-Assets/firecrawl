import type { Meta } from "../..";
import { stat, readFile } from "node:fs/promises";
import { config } from "../../../../config";
import type { PDFMode } from "../../../../controllers/v2/types";
import {
  getPDFPageMarkdown,
  getPDFBlocks,
  getPDFPageMarkers,
  getFirePdfAsync,
} from "../../../../controllers/v2/types";
import {
  contextAllowedVendors,
  contextUsOnly,
} from "../../../../lib/request-context";
import {
  PDFLowQualityError,
  PDFOCRBackpressureError,
  PDFOCRTimeoutError,
  RemoveFeatureError,
  ReservedCapacityUnavailableError,
  UsOnlyUnavailableError,
} from "../../error";
import { AbortManagerThrownError } from "../../lib/abortManager";
import type { processPdf } from "@mendable/firecrawl-rs";
import { reconcilePageCountWithFirePdf, scrapePDFWithFirePDF } from "./firePDF";
import { scrapePDFWithFirePDFAsync } from "./fire-pdf/async";
import { isLocalFirePdfAdapter } from "./fire-pdf/cache";
import {
  byReferenceReachableForRequest,
  largePdfLimitBytes,
  mineruDiverted,
} from "./fire-pdf/by-reference";
import { runFirePdfByReferenceAttempt } from "./fire-pdf/by-reference-flow";
import {
  decideFirePdfAsyncRoute,
  firePdfFeaturesLabel,
  recordFirePdfRoute,
} from "./fire-pdf/routing";
import { scrapePDFWithRunPodMU } from "./runpodMU";
import { comparePdfOutputs } from "./shadowComparison";
import {
  FIRE_PDF_INLINE_HARD_MAX_FILE_SIZE,
  FIRE_PDF_MAX_FILE_SIZE,
  MAX_FILE_SIZE,
  PDF_DOWNLOAD_MAX_FILE_SIZE,
} from "./types";
import type { PDFProcessorResult } from "./types";

export function preparePdfProvider(meta: Meta, mode: PDFMode) {
  const includePageMarkdown = getPDFPageMarkdown(meta.options.parsers);
  const includeBlocks = getPDFBlocks(meta.options.parsers);
  const pageMarkers = getPDFPageMarkers(meta.options.parsers);
  const hasOcrFeatures = includePageMarkdown || includeBlocks || pageMarkers;
  if (hasOcrFeatures && !config.FIRE_PDF_BASE_URL) {
    throw new Error("The requested PDF layout options require FirePDF");
  }

  const usOnly = contextUsOnly(meta.ctx, {
    flags: meta.internalOptions.teamFlags,
  });
  const reservedCapacity =
    (meta.ctx?.flags ?? meta.internalOptions.teamFlags)?.reservedCapacity ===
    true;
  const restricted =
    usOnly || reservedCapacity || contextAllowedVendors(meta.ctx) !== undefined;
  const forceFirePDF =
    (meta.options.__forceFirePDF === true || hasOcrFeatures) &&
    !!config.FIRE_PDF_BASE_URL;
  const routeToMinerU = !restricted && !forceFirePDF && mineruDiverted(meta);
  const byReferenceReachable =
    !restricted && byReferenceReachableForRequest(meta);

  return {
    includePageMarkdown,
    includeBlocks,
    pageMarkers,
    forceFirePDF,
    routeToMinerU,
    byReferenceReachable,
    downloadLimit: byReferenceReachable
      ? largePdfLimitBytes(meta)
      : PDF_DOWNLOAD_MAX_FILE_SIZE,
    detectOnly: mode === "ocr" || forceFirePDF || routeToMinerU,
    restriction: restricted
      ? reservedCapacity
        ? new ReservedCapacityUnavailableError()
        : new UsOnlyUnavailableError(
            "PDF OCR cannot confirm the processing restrictions for this team.",
          )
      : undefined,
  };
}

export async function extractPdfWithProvider(
  meta: Meta,
  tempFilePath: string,
  mode: PDFMode,
  maxPages: number | undefined,
  effectivePageCount: number,
  options: ReturnType<typeof preparePdfProvider>,
  rustOutput?: Awaited<ReturnType<typeof processPdf>>,
  ineligibleReason?: string | null,
): Promise<{ result: PDFProcessorResult | null; effectivePageCount: number }> {
  const {
    byReferenceReachable,
    forceFirePDF,
    routeToMinerU,
    includePageMarkdown,
    includeBlocks,
    pageMarkers,
    restriction,
  } = options;
  if (restriction) {
    if (forceFirePDF || mode === "ocr") {
      throw restriction;
    }
    return { result: null, effectivePageCount };
  }
  if (mode === "fast" && !forceFirePDF && !routeToMinerU) {
    return { result: null, effectivePageCount };
  }

  let result: PDFProcessorResult | null = null;
  const fileSizeBytes = (await stat(tempFilePath)).size;
  // Large PDFs can't travel inline as base64 JSON (fire-pdf's body limit,
  // V8 string ceilings, worker memory), so they go to the fire-pdf async
  // pipeline by GCS reference — streamed from the temp file, never
  // buffered. ZDR stays out: the by-reference input object persists in
  // GCS. MinerU-diverted traffic keeps its route decision (MinerU can't
  // take these sizes, so the legacy chain below just skips through).
  // By-reference has its own explicit switch instead of riding
  // FIRE_PDF_PERCENT: there is no alternative engine at this size, so a
  // sampled-out cohort would only degrade to text-only extraction. The
  // shared predicate matches the download-admission decision above; only
  // the file-dependent conditions are added here.
  if (!result) {
    const useFirePdfByReference =
      byReferenceReachable &&
      fileSizeBytes >= FIRE_PDF_MAX_FILE_SIZE &&
      fileSizeBytes <= largePdfLimitBytes(meta);

    if (useFirePdfByReference) {
      if (effectivePageCount <= 0) {
        // fire-pdf can't probe pages without the bytes, so by-reference
        // submits require our page count. Fall through to the legacy
        // chain (status quo for oversized files).
        meta.logger.warn(
          "Large PDF has no page-count estimate; cannot submit by reference",
          {
            method: "scrapePDF",
            event: "fire_pdf_by_reference_no_pages",
            file_size_bytes: fileSizeBytes,
            scrape_id: meta.id,
            team_id: meta.internalOptions.teamId,
          },
        );
      } else {
        // The whole attempt — raw-sha cache, content adoption, handoff
        // rewrite / streaming upload, fresh async submit — lives in
        // by-reference-flow.ts; this router only gates and reconciles.
        // A null return means the input never made it into the fire-pdf
        // bucket: fall through to the legacy chain, whose oversized-skip
        // warning below still fires (pre-by-reference behavior).
        // Counted only once the attempt used the async transport (a
        // result, or a throw after placement): a null return falls
        // through to the inline chain, which records its own decision,
        // so counting here too would double-count the request.
        const byRefRoute = {
          sourceKind: "pdf" as const,
          path: "async" as const,
          reason: "by_reference" as const,
          features: firePdfFeaturesLabel({
            pageMarkdown: includePageMarkdown,
            blocks: includeBlocks,
            pageMarkers: pageMarkers,
          }),
          remainingMs: meta.abort.scrapeTimeout(),
        };
        let byRefResult: Awaited<
          ReturnType<typeof runFirePdfByReferenceAttempt>
        >;
        try {
          byRefResult = await runFirePdfByReferenceAttempt({
            meta,
            tempFilePath,
            fileSizeBytes,
            pagesEstimate: effectivePageCount,
            mode,
            maxPages,
            includePageMarkdown,
            includeBlocks,
            pageMarkers,
          });
        } catch (error) {
          recordFirePdfRoute(meta, byRefRoute);
          throw error;
        }
        if (byRefResult) {
          recordFirePdfRoute(meta, byRefRoute);
          result = byRefResult;
          effectivePageCount = reconcilePageCountWithFirePdf(
            effectivePageCount,
            result,
          );
        }
      }
    }
  }

  if (!result) {
    // Only materialize the base64 payload for engines that can accept it
    // inline: FirePDF (<30MB, or forced up to fire-pdf's wire ceiling)
    // and MinerU (<19MB). Files above that reach this chain only as
    // fallthrough (ZDR, MinerU-diverted, by-reference failure) and go
    // straight to pdf-parse, which reads from disk — buffering and
    // base64-encoding hundreds of MB here would only burn worker memory.
    // Inline bytes are only materialized when an engine that can accept
    // them on THIS route and size actually exists: FirePDF inline (not
    // MinerU-diverted; under its cap, or forced up to the wire ceiling)
    // or RunPod MU (under its own cap). Everything else goes straight to
    // disk-based pdf-parse without a wasted base64 pass.
    const firePdfInlineUsable =
      (forceFirePDF ||
        (!routeToMinerU &&
          !!config.FIRE_PDF_ENABLE &&
          !!config.FIRE_PDF_BASE_URL)) &&
      (fileSizeBytes < FIRE_PDF_MAX_FILE_SIZE ||
        (forceFirePDF && fileSizeBytes <= FIRE_PDF_INLINE_HARD_MAX_FILE_SIZE));
    const runpodMuUsable =
      !forceFirePDF &&
      fileSizeBytes < MAX_FILE_SIZE &&
      !!config.RUNPOD_MU_API_KEY &&
      !!config.RUNPOD_MU_POD_ID;
    const inlineEligible = firePdfInlineUsable || runpodMuUsable;
    const base64Content = inlineEligible
      ? (await readFile(tempFilePath)).toString("base64")
      : undefined;

    if (!result && forceFirePDF && base64Content === undefined) {
      // Forced FirePDF (pages/blocks/markers) with no viable transport:
      // the file exceeds the inline ceiling and the by-reference path was
      // unavailable (ZDR) or failed. Erroring beats returning an empty
      // document as a 200.
      throw new Error(
        `PDF (${fileSizeBytes} bytes) exceeds the FirePDF inline ceiling and by-reference submission was unavailable`,
      );
    }

    if (
      !forceFirePDF &&
      !routeToMinerU &&
      config.FIRE_PDF_ENABLE &&
      config.FIRE_PDF_BASE_URL &&
      fileSizeBytes >= FIRE_PDF_MAX_FILE_SIZE
    ) {
      meta.logger.warn("PDF skipped by Fire PDF: exceeds size cap", {
        method: "scrapePDF",
        event: "pdf_skipped_size",
        engine: "firepdf",
        file_size_bytes: fileSizeBytes,
        max_size_bytes: FIRE_PDF_MAX_FILE_SIZE,
        scrape_id: meta.id,
        team_id: meta.internalOptions.teamId,
      });
    }

    // Route a percentage of traffic to Fire PDF instead of MinerU.
    // forceFirePDF always wins; skip percentage-based Fire PDF when
    // we explicitly routed to MinerU via MINERU_PERCENT.
    const useFirePDF =
      base64Content !== undefined &&
      (forceFirePDF ||
        (!routeToMinerU &&
          config.FIRE_PDF_ENABLE &&
          config.FIRE_PDF_BASE_URL &&
          fileSizeBytes < FIRE_PDF_MAX_FILE_SIZE &&
          Math.random() * 100 < config.FIRE_PDF_PERCENT));

    if (useFirePDF) {
      // Async is a server-controlled cohort within traffic already selected
      // for FirePDF. ZDR and short-deadline requests are always kept out.
      const asyncDecision = decideFirePdfAsyncRoute({
        scrapeId: meta.id,
        teamId: meta.internalOptions.teamId,
        zeroDataRetention: meta.internalOptions.zeroDataRetention ?? false,
        remainingMs: meta.abort.scrapeTimeout(),
        requestOptIn: getFirePdfAsync(meta.options.parsers),
        percentage: config.FIRE_PDF_ASYNC_PERCENT,
        forceTeamIds: config.FIRE_PDF_ASYNC_FORCE_TEAM_IDS,
        disableTeamIds: config.FIRE_PDF_ASYNC_DISABLE_TEAM_IDS,
        allowRequestOverride: config.FIRE_PDF_ASYNC_ALLOW_REQUEST_OVERRIDE,
        bulkOrigin: Boolean(meta.internalOptions.crawlId),
        bulkOriginPercentage: config.FIRE_PDF_ASYNC_BULK_ORIGIN_PERCENT,
      });
      const localAdapter = isLocalFirePdfAdapter();
      const useAsync = !localAdapter && asyncDecision.enabled;
      recordFirePdfRoute(meta, {
        sourceKind: "pdf",
        path: useAsync ? "async" : "sync",
        reason: localAdapter ? "no_async_route" : asyncDecision.reason,
        features: firePdfFeaturesLabel({
          pageMarkdown: includePageMarkdown,
          blocks: includeBlocks,
          pageMarkers: pageMarkers,
        }),
      });
      if (useAsync) {
        meta.logger.info("Routing FirePDF request to async jobs", {
          method: "scrapePDF",
          event: "fire_pdf_async_routed",
          reason: asyncDecision.reason,
          percentage: config.FIRE_PDF_ASYNC_PERCENT,
          bulk_origin_percentage: config.FIRE_PDF_ASYNC_BULK_ORIGIN_PERCENT,
          scrape_id: meta.id,
          team_id: meta.internalOptions.teamId,
          crawl_id: meta.internalOptions.crawlId,
        });
      }
      try {
        const firePdfMeta = {
          ...meta,
          logger: meta.logger.child({
            method: useAsync ? "scrapePDF/firePDFAsync" : "scrapePDF/firePDF",
          }),
        };
        if (useAsync) {
          try {
            result = await scrapePDFWithFirePDFAsync(
              firePdfMeta,
              base64Content,
              maxPages,
              effectivePageCount,
              mode,
              undefined,
              includePageMarkdown,
              includeBlocks,
              pageMarkers,
            );
          } catch (error) {
            if (
              (!includePageMarkdown && !includeBlocks && !pageMarkers) ||
              error instanceof RemoveFeatureError ||
              error instanceof AbortManagerThrownError ||
              error instanceof PDFOCRBackpressureError ||
              error instanceof PDFOCRTimeoutError ||
              error instanceof PDFLowQualityError
            ) {
              throw error;
            }
            meta.logger.warn(
              "FirePDF async page markdown/blocks/markers failed -- retrying synchronously",
              {
                method: "scrapePDF/firePDFFallback",
                error,
                scrape_id: meta.id,
                team_id: meta.internalOptions.teamId,
              },
            );
            result = await scrapePDFWithFirePDF(
              {
                ...firePdfMeta,
                logger: meta.logger.child({
                  method: "scrapePDF/firePDFSyncFallback",
                }),
              },
              base64Content,
              maxPages,
              effectivePageCount,
              mode,
              includePageMarkdown,
              includeBlocks,
              pageMarkers,
            );
          }
        } else {
          result = await scrapePDFWithFirePDF(
            firePdfMeta,
            base64Content,
            maxPages,
            effectivePageCount,
            mode,
            includePageMarkdown,
            includeBlocks,
            pageMarkers,
          );
        }
        effectivePageCount = reconcilePageCountWithFirePdf(
          effectivePageCount,
          result,
        );
      } catch (error) {
        if (
          error instanceof RemoveFeatureError ||
          error instanceof AbortManagerThrownError ||
          error instanceof PDFOCRBackpressureError ||
          error instanceof PDFOCRTimeoutError ||
          error instanceof PDFLowQualityError
        ) {
          throw error;
        }
        if (forceFirePDF) {
          meta.logger.error("FirePDF failed (forced, no fallback)", {
            method: "scrapePDF/firePDF",
            error,
          });
          throw error;
        }
        meta.logger.warn("FirePDF failed -- falling back to MinerU", {
          method: "scrapePDF/firePDF",
          error,
          event: "pdf_engine_fallback",
          scrape_id: meta.id,
          team_id: meta.internalOptions.teamId,
          from_engine: "firepdf",
          to_engine: "mineru",
          // Coerce both to strings defensively — if someone throws a
          // non-Error (e.g. a plain object or primitive), `.name` /
          // `.message` could be undefined or non-string, and `.slice` would
          // throw inside the fallback logger, masking the original failure.
          error_class:
            (error as { name?: unknown })?.name != null
              ? String((error as { name?: unknown }).name)
              : undefined,
          error_message: String(
            (error as { message?: unknown })?.message ?? "",
          ).slice(0, 500),
        });
      }
    }

    if (
      !result &&
      !forceFirePDF &&
      fileSizeBytes >= MAX_FILE_SIZE &&
      config.RUNPOD_MU_API_KEY &&
      config.RUNPOD_MU_POD_ID
    ) {
      meta.logger.warn("PDF skipped by RunPod MU: exceeds size cap", {
        method: "scrapePDF",
        event: "pdf_skipped_size",
        engine: "mineru",
        file_size_bytes: fileSizeBytes,
        max_size_bytes: MAX_FILE_SIZE,
        scrape_id: meta.id,
        team_id: meta.internalOptions.teamId,
      });
    }

    if (
      !result &&
      !forceFirePDF &&
      fileSizeBytes < MAX_FILE_SIZE &&
      base64Content !== undefined &&
      config.RUNPOD_MU_API_KEY &&
      config.RUNPOD_MU_POD_ID
    ) {
      const muV1StartedAt = Date.now();
      try {
        result = await scrapePDFWithRunPodMU(
          {
            ...meta,
            logger: meta.logger.child({
              method: "scrapePDF/scrapePDFWithRunPodMU",
            }),
          },
          tempFilePath,
          base64Content,
          maxPages,
          effectivePageCount,
        );
        const muV1DurationMs = Date.now() - muV1StartedAt;
        meta.logger
          .child({ method: "scrapePDF/MUv1Experiment" })
          .info("MU v1 completed", {
            durationMs: muV1DurationMs,
            url: meta.rewrittenUrl ?? meta.url,
            pages: effectivePageCount,
            success: true,
          });

        if (
          rustOutput?.markdown &&
          result?.markdown &&
          config.PDF_SHADOW_COMPARISON_ENABLE
        ) {
          const shadowRust = rustOutput.markdown;
          const shadowMu = result.markdown;
          const shadowLogger = meta.logger.child({
            method: "scrapePDF/shadowComparison",
          });
          const isZdr = !!meta.internalOptions.zeroDataRetention;

          (async () => {
            try {
              const metrics = comparePdfOutputs(shadowRust, shadowMu);
              shadowLogger.info("shadow comparison complete", {
                scrapeId: meta.id,
                url: isZdr ? undefined : (meta.rewrittenUrl ?? meta.url),
                pageCount: effectivePageCount,
                pdfType: rustOutput.pdfType,
                confidence: rustOutput.confidence,
                isComplex: rustOutput.isComplex,
                ineligibleReason: ineligibleReason,
                ocrPageCount: rustOutput.pagesNeedingOcr?.length ?? 0,
                ocrPageRatio:
                  effectivePageCount > 0
                    ? Math.round(
                        ((rustOutput.pagesNeedingOcr?.length ?? 0) * 100) /
                          effectivePageCount,
                      ) / 100
                    : 0,
                ...metrics.overall,
              });
            } catch (error) {
              shadowLogger.warn("shadow comparison failed", { error });
            }
          })();
        }
      } catch (error) {
        if (
          error instanceof RemoveFeatureError ||
          error instanceof AbortManagerThrownError
        ) {
          throw error;
        }
        meta.logger.warn(
          "RunPod MU failed to parse PDF (could be due to timeout) -- falling back to parse-pdf",
          { error },
        );
        const muV1DurationMs = Date.now() - muV1StartedAt;
        meta.logger
          .child({ method: "scrapePDF/MUv1Experiment" })
          .info("MU v1 failed", {
            durationMs: muV1DurationMs,
            url: meta.rewrittenUrl ?? meta.url,
            pages: effectivePageCount,
            success: false,
          });
      }
    }
  }
  return { result, effectivePageCount };
}
