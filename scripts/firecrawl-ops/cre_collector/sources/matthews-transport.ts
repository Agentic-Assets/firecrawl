import { cancelResponseBody, readBoundedBytes, ResponseBodyDeadlineError, ResponseBodyLimitError } from "../lib/response-body.js";
import { Agent, fetch as undiciFetch } from "undici";
import { refreshGenerationId, requireFreshDetails } from "../lib/freshness.js";
import { providerRetryDelayMs } from "../lib/provider-delay.js";
import { ProviderDeferred } from "../lib/provider-outcome.js";
import {
  MATTHEWS_MIN_REQUEST_INTERVAL_MS, MATTHEWS_MAX_REQUEST_INTERVAL_MS,
  MATTHEWS_INTERVAL_STEP_MS, MATTHEWS_CLEAN_DETAIL_RECOVERY_COUNT,
  MATTHEWS_MAX_PROVIDER_WAIT_MS,
} from "../lib/config.js";
import {
  recordDirectProviderAttemptStarted, recordDirectProviderAttemptCompleted,
  recordDirectProviderPacingWaitStarted, recordDirectProviderPacingWaitCompleted,
} from "../lib/performance.js";

export const MATTHEWS_FETCH_TIMEOUT_MS = 30_000;
export const MATTHEWS_MAX_RESPONSE_BYTES = 32 * 1024 * 1024;
const NATIVE_FETCH = globalThis.fetch;

let matthewsNextSlot = 0;
let matthewsInterval = MATTHEWS_MIN_REQUEST_INTERVAL_MS;
let matthewsProviderFloor = MATTHEWS_MIN_REQUEST_INTERVAL_MS;
let matthewsCleanDetails = 0;
let matthewsRecoveryEpoch = 0;
let providerStop: ProviderDeferred | MatthewsRedirectCleanupUnknown | undefined;
let providerResumeAt = 0;
const providerCleanup = new Set<Promise<void>>();

function resetCleanDetails() {
  matthewsCleanDetails = 0;
  matthewsRecoveryEpoch++;
}

type MatthewsMetricRole = "sitemap" | "detail";

async function matthewsSleep(ms: number, role?: MatthewsMetricRole): Promise<void> {
  const token = role && recordDirectProviderPacingWaitStarted(role, ms, "matthews");
  try { await new Promise<void>((resolve) => setTimeout(resolve, ms)); }
  finally { recordDirectProviderPacingWaitCompleted(token); }
}

async function matthewsGate(role: MatthewsMetricRole | undefined, guarded: boolean): Promise<void> {
  if (guarded) {
    // Recheck every wake. A sibling can receive a delay while we are waiting.
    for (;;) {
      if (providerCleanup.size) {
        await Promise.all(providerCleanup);
        continue;
      }
      if (providerStop) throw providerStop;
      const remaining = providerResumeAt - performance.now();
      if (remaining <= 0) {
        providerResumeAt = performance.now() + matthewsInterval;
        return;
      }
      await matthewsSleep(Math.ceil(remaining), role);
    }
  }
  const now = Date.now();
  const slot = Math.max(now, matthewsNextSlot);
  matthewsNextSlot = slot + matthewsInterval;
  const wait = slot - now;
  if (wait > 0) await matthewsSleep(wait, role);
}

export function matthewsFetchOptions(
  strict = requireFreshDetails(),
  timeoutMs = MATTHEWS_FETCH_TIMEOUT_MS,
  redirect: RequestRedirect = "follow",
  signal: AbortSignal = AbortSignal.timeout(timeoutMs)
): RequestInit {
  const headers: Record<string, string> = {
    "User-Agent":
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
    Accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
  };
  if (strict) headers["Cache-Control"] = "no-cache";
  return {
    headers,
    signal,
    redirect,
    ...(strict ? { cache: "no-store" as const } : {}),
  };
}

/**
 * AbortSignal is necessary to close a request, but an upstream HTTP stack can
 * occasionally fail to settle the fetch promise after it observes that abort.
 * Race the header phase against an explicit rejecting deadline so one stalled
 * provider connection can never hold the full refresh indefinitely.
 */
export async function matthewsFetchResponse(
  url: string,
  options: RequestInit,
  controller: AbortController,
  timeoutMs = MATTHEWS_FETCH_TIMEOUT_MS,
  request: (url: string, options: RequestInit) => Promise<Response> = fetch
): Promise<Response> {
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timeout = setTimeout(() => {
      controller.abort();
      reject(new Error(`Matthews response headers timed out after ${timeoutMs}ms`));
    }, timeoutMs);
  });
  try {
    return await Promise.race([request(url, options), deadline]);
  } finally {
    if (timeout) clearTimeout(timeout);
  }
}

/** A deterministic refusal, never a transient provider/transport retry. */
export class MatthewsResponseLimitError extends Error {
  constructor(maxBytes: number) {
    super(`Matthews response body exceeds ${maxBytes} byte limit`);
    this.name = "MatthewsResponseLimitError";
  }
}

/**
 * Count actual HTTP-decoded stream bytes before copying them. Content-Length
 * cannot establish the decoded body size. This is an input-byte bound, not a
 * process heap ceiling: fetch owns each incoming chunk, growth briefly retains
 * two buffers, and the final decoded string has its own representation cost.
 * One deadline race avoids retaining a pending deadline reaction per chunk.
 */
async function matthewsResponsePayload(
  response: Pick<Response, "body">,
  controller: AbortController,
  timeoutMs = MATTHEWS_FETCH_TIMEOUT_MS,
  maxBytes = MATTHEWS_MAX_RESPONSE_BYTES
): Promise<{ html: string; payloadBytes: number }> {
  if (!Number.isSafeInteger(maxBytes) || maxBytes <= 0 || maxBytes > MATTHEWS_MAX_RESPONSE_BYTES) {
    throw new RangeError("Matthews response body limit must be a positive safe integer at most 32 MiB");
  }
  if (response.body === null) return { html: "", payloadBytes: 0 };
  const reader = response.body.getReader();
  try {
    const bytes = await readBoundedBytes(reader, {
      maxBytes,
      signal: controller.signal,
      deadlineAt: performance.now() + timeoutMs,
    });
    return { html: new TextDecoder().decode(bytes), payloadBytes: bytes.byteLength };
  } catch (error) {
    const cause = error instanceof ResponseBodyLimitError
      ? new MatthewsResponseLimitError(maxBytes)
      : error instanceof ResponseBodyDeadlineError
        ? new Error(`Matthews response body timed out after ${timeoutMs}ms`) : error;
    controller.abort(cause);
    // Matthews retains best-effort cleanup; sibling retry acknowledgement
    // policy does not apply to this separately owned transport.
    try { void Promise.resolve(reader.cancel(cause)).catch(() => {}); } catch { /* best effort */ }
    throw cause;
  } finally {
    try { reader.releaseLock(); } catch { /* preserve the request outcome */ }
  }
}

export async function matthewsResponseText(
  ...args: Parameters<typeof matthewsResponsePayload>
): Promise<string> {
  return (await matthewsResponsePayload(...args)).html;
}

type MatthewsFetchResult = {
  html: string | null;
  status: number;
  location: string | null;
};

/**
 * A response body can time out after a successful HTTP status. Treat that as
 * a transport failure, not as a deterministic HTTP 200 validation failure.
 */
export function matthewsRetryableFetchFailure(status: number, error: unknown): boolean {
  if (error instanceof MatthewsResponseLimitError) return false;
  return error != null || status === 0 || status === 429 || status === 403 || status === 503;
}

function matthewsRequestRole(url: string): "inventory" | "sitemap" | "detail" | "other" {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:" || !["matthews.com", "www.matthews.com"].includes(parsed.hostname)) return "other";
    if (parsed.pathname === "/sitemap.xml") return "sitemap";
    if (parsed.pathname === "/listings") return "inventory";
    if (/^\/properties\/[^/]+\/?$/.test(parsed.pathname)) return "detail";
  } catch { /* A diagnostic role never changes transport behavior. */ }
  return "other";
}

function logMatthewsAttempt(event: {
  role: ReturnType<typeof matthewsRequestRole>;
  attempt: number;
  maxAttempts: number;
  phase: "headers" | "body" | "http";
  status: number | null;
  elapsedMs: number;
  cooldownMs: number;
  nextAction: "retry_after_cooldown" | "final_cooldown_before_failure" | "terminal_failure";
}): void {
  // Never include URL, response content, headers or exception text. Diagnostics
  // must not turn an otherwise bounded request/retry into a logging failure.
  try { console.warn(`  matthews/http ${JSON.stringify(event)}`); } catch { /* best effort */ }
}

export class MatthewsRedirectCleanupUnknown extends Error {}
export const MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT = 71;

/** A fulfilled destroy promise is required; timeout and rejection remain unknown. */
export async function confirmMatthewsDestroy(destroy: () => Promise<unknown>, timeoutMs = 1000): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      Promise.resolve().then(destroy).then(() => true, () => false),
      new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(false), timeoutMs); }),
    ]);
  } finally { if (timer) clearTimeout(timer); }
}

export async function matthewsFetch(
  url: string,
  manualRedirect = false,
  strict = requireFreshDetails(),
  observeTemporaryRedirect = false,
  requireRedirectSettlement = false
): Promise<MatthewsFetchResult> {
  let lastError: unknown = null;
  const role = matthewsRequestRole(url);
  const metricRole = role === "sitemap" || role === "detail" ? role : undefined;
  const guarded = strict && requireFreshDetails() && !!refreshGenerationId();
  for (let attempt = 0; attempt < 6; attempt++) {
    await matthewsGate(metricRole, guarded);
    if (guarded && providerStop) throw providerStop;
    const recoveryEpoch = matthewsRecoveryEpoch;
    const started = performance.now();
    let phase: "headers" | "body" | "http" = "headers";
    let status = 0;
    let confirmRedirectCleanup = false;
    let attemptError: unknown = null;
    let acceptedResponse = false;
    let providerDirected = false;
    let releaseCleanup: (() => void) | undefined;
    let settling: Promise<void> | undefined;
    let payloadBytes: number | undefined;
    const controller = new AbortController();
    // Own each transport so a provider socket that ignores abort cannot remain
    // alive after a timed-out attempt and keep the collector process running.
    const agent = globalThis.fetch === NATIVE_FETCH
      ? new Agent({
          connectTimeout: MATTHEWS_FETCH_TIMEOUT_MS,
          headersTimeout: MATTHEWS_FETCH_TIMEOUT_MS,
          bodyTimeout: MATTHEWS_FETCH_TIMEOUT_MS,
          keepAliveTimeout: 1,
        })
      : null;
    // Each token describes one local fetch attempt; automatic redirect hops
    // and discarded response bytes are outside this measurement.
    const token = metricRole && recordDirectProviderAttemptStarted(metricRole, "matthews", false, attempt ? "retry" : "initial");
    try {
      const res = await matthewsFetchResponse(
        url,
        matthewsFetchOptions(
          strict,
          MATTHEWS_FETCH_TIMEOUT_MS,
          manualRedirect ? "manual" : "follow",
          controller.signal
        ),
        controller,
        MATTHEWS_FETCH_TIMEOUT_MS,
        (requestUrl, requestOptions) => {
          if (!agent) return globalThis.fetch(requestUrl, requestOptions);
          return undiciFetch(
            requestUrl,
            { ...requestOptions, dispatcher: agent } as unknown as Parameters<typeof undiciFetch>[1]
          ) as unknown as Promise<Response>;
        }
      );
      status = res.status;
      providerDirected = status === 403 || status === 429 || status === 503 || res.headers?.has("retry-after");
      phase = "http";
      // Invalidate older successes before any asynchronous cancellation.
      if (status !== 200 || providerDirected) resetCleanDetails();
      if (guarded && !res.ok && (providerDirected || status === 401 || status === 451)) {
        confirmRedirectCleanup = true;
        settling = new Promise<void>(resolve => { releaseCleanup = resolve; });
        providerCleanup.add(settling);
        const delay = providerRetryDelayMs(res.headers, status, MATTHEWS_MAX_PROVIDER_WAIT_MS, attempt + 1);
        if (delay === null) providerStop ??= new ProviderDeferred(`Matthews HTTP ${status} provider hold`);
        else providerResumeAt = Math.max(providerResumeAt, performance.now() + delay);
        if (!await cancelResponseBody(res.body, 1000)) {
          throw new MatthewsRedirectCleanupUnknown("Matthews provider response cleanup unknown");
        }
        if (providerStop) throw providerStop;
      }
      if (res.ok) {
        phase = "body";
        const payload = await matthewsResponsePayload(res, controller);
        payloadBytes = payload.payloadBytes;
        acceptedResponse = true;
        return { html: payload.html, status, location: null };
      }
      // Only settled, exact detail HTTP 404/410 responses are record-local. Provider-wide
      // access denial, throttling, and uncertain cleanup keep the stop fence.
      if (manualRedirect && strict && requireRedirectSettlement && role === "detail" && (status === 404 || status === 410)) {
        confirmRedirectCleanup = true;
        if (!await cancelResponseBody(res.body, 1000)) throw new MatthewsRedirectCleanupUnknown("Matthews detail HTTP error body cleanup unknown");
        return { html: null, status, location: null };
      }
      if (manualRedirect && (status === 301 || status === 308 || (observeTemporaryRedirect && status === 307))) {
        if (requireRedirectSettlement) {
          confirmRedirectCleanup = true;
          if (!await cancelResponseBody(res.body, 1000)) throw new MatthewsRedirectCleanupUnknown("Matthews redirect body cleanup unknown");
        }
        const location = res.headers.get("location");
        // A settled redirect can succeed without a measured body. A missing
        // location or a provider HTTP error still counts as a failed response.
        acceptedResponse = Boolean(location);
        return { html: null, status, location };
      }
    } catch (error) {
      // This includes the separately bounded response-body timeout. `status`
      // may already be 200 at this point, so retaining the error is essential
      // to avoid converting a transient body stall into a hard HTTP failure.
      attemptError = error;
    } finally {
      try {
        if (confirmRedirectCleanup && agent && !await confirmMatthewsDestroy(() => agent.destroy())) {
          throw new MatthewsRedirectCleanupUnknown("Matthews redirect dispatcher cleanup unknown");
        }
        if (!confirmRedirectCleanup) agent?.destroy();
      } catch (error) {
        attemptError = error;
        throw error;
      } finally {
        if (settling) {
          providerCleanup.delete(settling);
          releaseCleanup!();
        }
        // Count only fully read, first-attempt details. Redirects, retries and
        // provider hints cannot certify recovery; stale in-flight successes
        // from before a refusal cannot advance the new clean streak.
        if (guarded && attemptError instanceof MatthewsRedirectCleanupUnknown) providerStop = attemptError;
        if (acceptedResponse && attemptError == null && status === 200 && payloadBytes
            && role === "detail" && attempt === 0 && !providerDirected) {
          if (recoveryEpoch === matthewsRecoveryEpoch && ++matthewsCleanDetails >= MATTHEWS_CLEAN_DETAIL_RECOVERY_COUNT) {
            matthewsInterval = Math.max(matthewsProviderFloor, matthewsInterval - MATTHEWS_INTERVAL_STEP_MS);
            resetCleanDetails();
          }
        } else {
          resetCleanDetails();
        }
        recordDirectProviderAttemptCompleted(token, {
          outcome: acceptedResponse && attemptError == null ? "succeeded" : "failed",
          status: status || undefined, payloadBytes, error: attemptError,
          errorCategory: attemptError instanceof MatthewsResponseLimitError ? "response_too_large" : undefined,
          refusal: attemptError instanceof MatthewsRedirectCleanupUnknown ? "cleanup_unknown" :
            status === 403 ? "denial" : status === 429 || status === 503 ? "delay" : undefined,
        });
      }
    }
    if (attemptError instanceof MatthewsRedirectCleanupUnknown) throw attemptError;
    if (guarded && providerStop) throw providerStop;
    if (matthewsRetryableFetchFailure(status, attemptError)) {
      lastError = attemptError;
      matthewsInterval = Math.min(matthewsInterval + MATTHEWS_INTERVAL_STEP_MS, MATTHEWS_MAX_REQUEST_INTERVAL_MS);
      if (providerDirected) {
        matthewsProviderFloor = Math.min(matthewsProviderFloor + MATTHEWS_INTERVAL_STEP_MS, MATTHEWS_MAX_REQUEST_INTERVAL_MS);
      }
      const cooldownMs = 20000 + attempt * 15000 + Math.random() * 5000;
      logMatthewsAttempt({
        role, attempt: attempt + 1, maxAttempts: 6, phase,
        status: status > 0 ? status : null,
        elapsedMs: Math.max(0, Math.round(performance.now() - started)),
        cooldownMs,
        nextAction: attempt < 5 ? "retry_after_cooldown" : "final_cooldown_before_failure",
      });
      await matthewsSleep(cooldownMs, metricRole);
      continue;
    }
    logMatthewsAttempt({
      role, attempt: attempt + 1, maxAttempts: 6, phase,
      status: status > 0 ? status : null,
      elapsedMs: Math.max(0, Math.round(performance.now() - started)),
      cooldownMs: 0, nextAction: "terminal_failure",
    });
    if (attemptError != null) throw attemptError;
    throw new Error(`Matthews HTTP ${status}`);
  }
  if (lastError instanceof Error) throw lastError;
  throw new Error("Matthews: throttled after retries");
}
