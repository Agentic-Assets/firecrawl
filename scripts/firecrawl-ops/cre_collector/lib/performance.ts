import { AsyncLocalStorage } from "node:async_hooks";
import { randomBytes } from "node:crypto";
import {
  closeSync,
  constants as fsConstants,
  lstatSync,
  openSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { SOURCE_KEYS, SourceKey, Tx } from "../types.js";

export const PERFORMANCE_SCHEMA_VERSION = 1;
export const PERFORMANCE_KIND = "cre_scrape_performance";
export const PERFORMANCE_FLUSH_INTERVAL_MS = 10_000;
export const PERFORMANCE_MAX_SNAPSHOT_BYTES = 128 * 1024;
export const PERFORMANCE_WARNING =
  "warning: CRE performance telemetry degraded; acquisition continues";

const LATENCY_BOUNDS_MS = [100, 250, 500, 1_000, 2_500, 5_000, 10_000, 30_000, 60_000, 120_000] as const;
const MAX_STATUS_KEYS = 32;
const MAX_COUNTER = Number.MAX_SAFE_INTEGER;
const RUN_ID_PATTERN = /^(\d{4})-(\d{2})-(\d{2})T(\d{2})(\d{2})(\d{2})Z(?:-[0-9a-f]{12})?$/;
const COMMAND_ID_PATTERN = /^[0-9a-f]{32}$/;
const clientDeadlineErrors = new WeakSet<object>();

export type PerformanceErrorCategory =
  | "timeout"
  | "http_4xx"
  | "http_5xx"
  | "transport"
  | "empty_response"
  | "unknown";

export type RetryLayer = "http_helper" | "json_parse";
export type JllCacheEvent = "hit" | "miss" | "refresh_bypass";
export type LogicalScrapeKind = "raw" | "doc" | "json";
export type DirectProviderRequestRole =
  | "current_archive"
  | "closed_archive"
  | "sitemap"
  | "facet"
  | "detail";

export type DirectProviderSource = "essex-realty" | "pyramid-brokerage" | "foundry-commercial" | "matthews";
const DIRECT_PROVIDER_ROLES = new Map<DirectProviderSource, readonly DirectProviderRequestRole[]>([
  ["essex-realty", ["current_archive", "closed_archive", "sitemap", "detail"]],
  ["pyramid-brokerage", ["current_archive", "detail"]],
  ["foundry-commercial", ["sitemap", "facet", "detail"]],
  ["matthews", ["sitemap", "detail"]],
]);

export type DirectProviderErrorCategory = PerformanceErrorCategory | "response_too_large";
type DirectProviderTransaction = Tx | "both" | "unknown";
type DirectAttempt = "initial" | "retry" | "redirect";
type DirectAttemptResult = {
  outcome: "succeeded" | "failed";
  status?: number;
  error?: unknown;
  errorCategory?: DirectProviderErrorCategory;
  payloadBytes?: number;
  refusal?: "denial" | "challenge" | "delay" | "cleanup_unknown";
};

type SourceContext = {
  source: SourceKey;
  transaction: Tx;
};

export type ClientAttemptToken = {
  readonly startedMs: number;
  readonly sourceContext: SourceContext | undefined;
  completed: boolean;
};

export type DirectProviderAttemptToken = {
  readonly key: string;
  readonly startedMs: number;
  completed: boolean;
};

export type DirectProviderPacingToken = {
  readonly key: string;
  readonly startedMs: number;
  readonly scheduledMs: number;
  completed: boolean;
};

type RequestCounts = {
  attempts_started: number;
  attempts_completed: number;
  succeeded: number;
  failed: number;
  fresh_requested: number;
};

type SourceRequestCounts = RequestCounts & SourceContext;

type SourceRunCounts = SourceContext & {
  started: number;
  completed: number;
  succeeded: number;
  failed: number;
  listings_emitted: number;
  elapsed_ms: number;
  active_started_ms: number | null;
};

type DirectProviderRequestCounts = {
  source: DirectProviderSource;
  transaction: DirectProviderTransaction;
  role: DirectProviderRequestRole;
  attempts_started: number;
  attempts_completed: number;
  succeeded: number;
  failed: number;
  active_locally_awaited: number;
  max_active_locally_awaited: number;
  summed_latency_ms: number;
  latency_histogram: number[];
  error_categories: Record<DirectProviderErrorCategory, number>;
  status_counts: Map<number, number>;
  other_valid_statuses: number;
  initial_fetches?: number;
  retries?: number;
  redirects?: number;
  responses_received?: number;
  bodies_measured?: number;
  payload_bytes?: number;
  payload_method?: "http_decoded_body";
  refusals?: Record<NonNullable<DirectAttemptResult["refusal"]>, number>;
  pacing_waits_started: number;
  pacing_waits_completed: number;
  pacing_waits_active: number;
  pacing_wait_ms_scheduled: number;
  pacing_wait_ms_elapsed: number;
};

type RetryCounts = {
  retry_attempts: number;
  backoff_ms: number;
  terminal_backoff_ms: number;
};

export type PerformanceFileSystem = {
  kind(path: string): "missing" | "regular" | "special";
  openExclusive(path: string): unknown;
  writeOpened(handle: unknown, contents: string): void;
  closeOpened(handle: unknown): void;
  rename(from: string, to: string): void;
  unlink(path: string): void;
};

export type PerformanceDependencies = {
  path?: string;
  runId?: string;
  commandId?: string;
  processId?: number;
  monotonicMs?: () => number;
  nowIso?: () => string;
  processResources?: () => {
    rssBytes: number;
    cpuUserMicros: number;
    cpuSystemMicros: number;
  };
  fs?: PerformanceFileSystem;
  warn?: (message: string) => void;
  flushIntervalMs?: number;
  randomHex?: () => string;
};

function safeAdd(current: number, increment = 1): number {
  if (!Number.isFinite(increment) || increment <= 0) return current;
  return Math.min(MAX_COUNTER, current + increment);
}

function emptyRequestCounts(): RequestCounts {
  return {
    attempts_started: 0,
    attempts_completed: 0,
    succeeded: 0,
    failed: 0,
    fresh_requested: 0,
  };
}

function emptyRetryCounts(): RetryCounts {
  return { retry_attempts: 0, backoff_ms: 0, terminal_backoff_ms: 0 };
}

function emptyDirectProviderErrors(): Record<DirectProviderErrorCategory, number> {
  return {
    timeout: 0,
    http_4xx: 0,
    http_5xx: 0,
    transport: 0,
    empty_response: 0,
    response_too_large: 0,
    unknown: 0,
  };
}

function validRunId(value: string): boolean {
  const match = RUN_ID_PATTERN.exec(value);
  if (!match) return false;
  const [, year, month, day, hour, minute, second] = match;
  const iso = `${year}-${month}-${day}T${hour}:${minute}:${second}.000Z`;
  const parsed = new Date(iso);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString() === iso;
}

function requireMonotonic(value: number): number {
  if (!Number.isFinite(value) || value < 0) {
    throw new Error("performance monotonic clock is unavailable");
  }
  return value;
}

function finiteStatus(error: unknown): number | null {
  if (!error || typeof error !== "object") return null;
  try {
    const candidate = error as {
      status?: unknown;
      statusCode?: unknown;
      response?: { status?: unknown };
    };
    for (const value of [candidate.status, candidate.statusCode, candidate.response?.status]) {
      if (typeof value === "number" && Number.isInteger(value) && value >= 100 && value <= 599) {
        return value;
      }
    }
  } catch {
    return null;
  }
  return null;
}

export function createClientRequestDeadlineError(timeoutMs: number): Error {
  const error = new Error(`Firecrawl scrape request timed out after ${timeoutMs}ms`);
  clientDeadlineErrors.add(error);
  return error;
}

export function classifyPerformanceError(error: unknown): {
  category: PerformanceErrorCategory;
  status: number | null;
  remoteSettlementUnknown: boolean;
} {
  const status = finiteStatus(error);
  if (status !== null && status >= 500) {
    return { category: "http_5xx", status, remoteSettlementUnknown: false };
  }
  if (status !== null && status >= 400) {
    return { category: "http_4xx", status, remoteSettlementUnknown: false };
  }
  let name = "";
  let message = "";
  try {
    name =
      error && typeof error === "object" && typeof (error as { name?: unknown }).name === "string"
        ? (error as { name: string }).name.toLowerCase()
        : "";
    message =
      error && typeof error === "object" && typeof (error as { message?: unknown }).message === "string"
        ? (error as { message: string }).message.toLowerCase()
        : "";
  } catch {
    return { category: "unknown", status, remoteSettlementUnknown: false };
  }
  if (name === "aborterror" || message.includes("timed out")) {
    return {
      category: "timeout",
      status,
      remoteSettlementUnknown:
        typeof error === "object" && error !== null && clientDeadlineErrors.has(error),
    };
  }
  if (message === "empty response body" || message === "empty scraped document") {
    return { category: "empty_response", status, remoteSettlementUnknown: false };
  }
  if (error instanceof Error || typeof error === "string") {
    return { category: "transport", status, remoteSettlementUnknown: false };
  }
  return { category: "unknown", status, remoteSettlementUnknown: false };
}

function defaultFileSystem(): PerformanceFileSystem {
  return {
    kind(path) {
      try {
        return lstatSync(path).isFile() ? "regular" : "special";
      } catch (error) {
        if (
          error &&
          typeof error === "object" &&
          (error as { code?: unknown }).code === "ENOENT"
        ) {
          return "missing";
        }
        throw error;
      }
    },
    openExclusive(path) {
      const flags =
        fsConstants.O_WRONLY |
        fsConstants.O_CREAT |
        fsConstants.O_EXCL |
        (fsConstants.O_NOFOLLOW ?? 0);
      return openSync(path, flags, 0o600);
    },
    writeOpened(handle, contents) {
      if (typeof handle !== "number") throw new Error("invalid snapshot handle");
      writeFileSync(handle, contents, { encoding: "utf8" });
    },
    closeOpened(handle) {
      if (typeof handle !== "number") throw new Error("invalid snapshot handle");
      closeSync(handle);
    },
    rename: renameSync,
    unlink: unlinkSync,
  };
}

function defaultResources(): {
  rssBytes: number;
  cpuUserMicros: number;
  cpuSystemMicros: number;
} {
  const cpu = process.cpuUsage();
  return {
    rssBytes: process.memoryUsage().rss,
    cpuUserMicros: cpu.user,
    cpuSystemMicros: cpu.system,
  };
}

export class PerformanceRecorder {
  private readonly startedAt: string;
  private readonly startedMs: number;
  private readonly requests = emptyRequestCounts();
  private readonly logicalCalls: Record<LogicalScrapeKind, number> = {
    raw: 0,
    doc: 0,
    json: 0,
  };
  private readonly retries: Record<RetryLayer, RetryCounts> = {
    http_helper: emptyRetryCounts(),
    json_parse: emptyRetryCounts(),
  };
  private readonly errorCategories: Record<PerformanceErrorCategory, number> = {
    timeout: 0,
    http_4xx: 0,
    http_5xx: 0,
    transport: 0,
    empty_response: 0,
    unknown: 0,
  };
  private readonly latencyCounts = Array.from(
    { length: LATENCY_BOUNDS_MS.length + 1 },
    () => 0
  );
  private readonly statusCounts = new Map<number, number>();
  private otherValidStatuses = 0;
  private readonly sourceRequests = new Map<string, SourceRequestCounts>();
  private readonly sourceRuns = new Map<string, SourceRunCounts>();
  private readonly directProviderRequests = new Map<string, DirectProviderRequestCounts>();
  private activeLocallyAwaited = 0;
  private maxActiveLocallyAwaited = 0;
  private summedLatencyMs = 0;
  private timedOutRemoteSettlementUnknown = 0;
  private readonly jllCache = { hits: 0, misses: 0, refresh_bypasses: 0 };
  private maxSampledRssBytes: number | null = null;
  private degraded = false;
  private warningEmitted = false;
  private lastFlushMs = Number.NEGATIVE_INFINITY;
  private lastMonotonicMs: number;

  constructor(
    private readonly path: string,
    private readonly runId: string,
    private readonly commandId: string,
    private readonly processId: number,
    private readonly monotonicMs: () => number,
    private readonly nowIso: () => string,
    private readonly processResources: NonNullable<PerformanceDependencies["processResources"]>,
    private readonly fs: PerformanceFileSystem,
    private readonly warn: (message: string) => void,
    private readonly flushIntervalMs: number,
    private readonly randomHex: () => string
  ) {
    this.startedAt = nowIso();
    this.startedMs = requireMonotonic(monotonicMs());
    this.lastMonotonicMs = this.startedMs;
  }

  private readMonotonic(): number {
    const value = requireMonotonic(this.monotonicMs());
    if (value < this.lastMonotonicMs) {
      throw new Error("performance monotonic clock moved backwards");
    }
    this.lastMonotonicMs = value;
    return value;
  }

  private sourceKey(context: SourceContext): string {
    return `${context.source}\u0000${context.transaction}`;
  }

  private requestCountsFor(context: SourceContext): SourceRequestCounts {
    const key = this.sourceKey(context);
    let counts = this.sourceRequests.get(key);
    if (!counts) {
      counts = { ...context, ...emptyRequestCounts() };
      this.sourceRequests.set(key, counts);
    }
    return counts;
  }

  private directProviderCountsFor(
    role: DirectProviderRequestRole,
    context: SourceContext | undefined,
    source: DirectProviderSource,
    shared: boolean
  ): DirectProviderRequestCounts {
    if (!DIRECT_PROVIDER_ROLES.get(source)?.includes(role)) {
      throw new Error("unsupported direct-provider telemetry source or role");
    }
    const transaction: DirectProviderTransaction =
      shared && source === "foundry-commercial" ? "both" : context?.source === source ? context.transaction : "unknown";
    const key = `${source}\u0000${transaction}\u0000${role}`;
    let counts = this.directProviderRequests.get(key);
    if (!counts) {
      counts = {
        source,
        transaction,
        role,
        attempts_started: 0,
        attempts_completed: 0,
        succeeded: 0,
        failed: 0,
        active_locally_awaited: 0,
        max_active_locally_awaited: 0,
        summed_latency_ms: 0,
        latency_histogram: Array.from({ length: LATENCY_BOUNDS_MS.length + 1 }, () => 0),
        error_categories: emptyDirectProviderErrors(),
        status_counts: new Map<number, number>(),
        other_valid_statuses: 0,
        ...(source === "foundry-commercial" || source === "matthews" ? {
          initial_fetches: 0, retries: 0, redirects: 0, responses_received: 0, bodies_measured: 0,
          payload_method: "http_decoded_body" as const,
          refusals: { denial: 0, challenge: 0, delay: 0, cleanup_unknown: 0 },
        } : {}),
        pacing_waits_started: 0,
        pacing_waits_completed: 0,
        pacing_waits_active: 0,
        pacing_wait_ms_scheduled: 0,
        pacing_wait_ms_elapsed: 0,
      };
      this.directProviderRequests.set(key, counts);
    }
    return counts;
  }

  recordDirectProviderAttemptStarted(
    role: DirectProviderRequestRole,
    context?: SourceContext,
    source: DirectProviderSource = "essex-realty",
    shared = false,
    kind: DirectAttempt = "initial"
  ): DirectProviderAttemptToken {
    const startedMs = this.readMonotonic();
    const counts = this.directProviderCountsFor(role, context, source, shared);
    if (counts.initial_fetches !== undefined) {
      const field = kind === "initial" ? "initial_fetches" : kind === "retry" ? "retries" : "redirects";
      counts[field] = safeAdd(counts[field] ?? 0);
    }
    counts.attempts_started = safeAdd(counts.attempts_started);
    counts.active_locally_awaited = safeAdd(counts.active_locally_awaited);
    counts.max_active_locally_awaited = Math.max(
      counts.max_active_locally_awaited,
      counts.active_locally_awaited
    );
    const token = {
      key: `${counts.source}\u0000${counts.transaction}\u0000${role}`,
      startedMs,
      completed: false,
    };
    // A large detail inventory must not force a disk rewrite on every GET.
    this.flush(false, counts.initial_fetches === undefined || counts.attempts_started === 1);
    return token;
  }

  recordDirectProviderAttemptCompleted(
    token: DirectProviderAttemptToken,
    options: DirectAttemptResult
  ): void {
    if (token.completed) return;
    const elapsed = this.readMonotonic() - token.startedMs;
    const counts = this.directProviderRequests.get(token.key);
    token.completed = true;
    if (!counts) return;
    counts.attempts_completed = safeAdd(counts.attempts_completed);
    counts[options.outcome] = safeAdd(counts[options.outcome]);
    counts.active_locally_awaited = Math.max(0, counts.active_locally_awaited - 1);
    counts.summed_latency_ms = safeAdd(counts.summed_latency_ms, elapsed);
    const bucket = LATENCY_BOUNDS_MS.findIndex((bound) => elapsed <= bound);
    const bucketIndex = bucket === -1 ? LATENCY_BOUNDS_MS.length : bucket;
    counts.latency_histogram[bucketIndex] = safeAdd(
      counts.latency_histogram[bucketIndex] ?? 0
    );
    if (counts.refusals) {
      const { payloadBytes, refusal } = options;
      if (payloadBytes !== undefined && Number.isSafeInteger(payloadBytes) && payloadBytes >= 0) {
        counts.payload_bytes = safeAdd(counts.payload_bytes ?? 0, payloadBytes);
        counts.bodies_measured = safeAdd(counts.bodies_measured ?? 0);
      }
      if (refusal && Object.hasOwn(counts.refusals, refusal)) {
        counts.refusals[refusal] = safeAdd(counts.refusals[refusal]);
      }
    }
    if (typeof options.status === "number" && Number.isInteger(options.status)
      && options.status >= 100 && options.status <= 599) {
      if (counts.refusals) counts.responses_received = safeAdd(counts.responses_received ?? 0);
      const current = counts.status_counts.get(options.status);
      if (current !== undefined || counts.status_counts.size < MAX_STATUS_KEYS) {
        counts.status_counts.set(options.status, safeAdd(current ?? 0));
      } else {
        counts.other_valid_statuses = safeAdd(counts.other_valid_statuses);
      }
    }
    if (options.outcome === "failed") {
      const category = options.errorCategory
        ?? (typeof options.status === "number" && options.status >= 500 && options.status <= 599
          ? "http_5xx"
          : typeof options.status === "number" && options.status >= 400 && options.status <= 499
            ? "http_4xx"
            : classifyPerformanceError(options.error).category);
      counts.error_categories[category] = safeAdd(counts.error_categories[category]);
    }
    this.maybeFlush();
  }

  recordDirectProviderPacingWaitStarted(
    role: DirectProviderRequestRole,
    scheduledMs: number,
    context?: SourceContext,
    source: DirectProviderSource = "essex-realty",
    shared = false
  ): DirectProviderPacingToken {
    const startedMs = this.readMonotonic();
    const counts = this.directProviderCountsFor(role, context, source, shared);
    const boundedScheduledMs = Number.isFinite(scheduledMs) && scheduledMs > 0
      ? scheduledMs
      : 0;
    counts.pacing_waits_started = safeAdd(counts.pacing_waits_started);
    counts.pacing_waits_active = safeAdd(counts.pacing_waits_active);
    counts.pacing_wait_ms_scheduled = safeAdd(
      counts.pacing_wait_ms_scheduled,
      boundedScheduledMs
    );
    const token = {
      key: `${counts.source}\u0000${counts.transaction}\u0000${role}`,
      startedMs,
      scheduledMs: boundedScheduledMs,
      completed: false,
    };
    this.flush(false, source !== "matthews" || counts.pacing_waits_started === 1);
    return token;
  }

  recordDirectProviderPacingWaitCompleted(token: DirectProviderPacingToken): void {
    if (token.completed) return;
    const elapsed = this.readMonotonic() - token.startedMs;
    const counts = this.directProviderRequests.get(token.key);
    token.completed = true;
    if (!counts) return;
    counts.pacing_waits_completed = safeAdd(counts.pacing_waits_completed);
    counts.pacing_waits_active = Math.max(0, counts.pacing_waits_active - 1);
    counts.pacing_wait_ms_elapsed = safeAdd(counts.pacing_wait_ms_elapsed, elapsed);
    this.maybeFlush();
  }

  private sourceRunCountsFor(context: SourceContext): SourceRunCounts {
    const key = this.sourceKey(context);
    let counts = this.sourceRuns.get(key);
    if (!counts) {
      counts = {
        ...context,
        started: 0,
        completed: 0,
        succeeded: 0,
        failed: 0,
        listings_emitted: 0,
        elapsed_ms: 0,
        active_started_ms: null,
      };
      this.sourceRuns.set(key, counts);
    }
    return counts;
  }

  recordLogicalCall(kind: LogicalScrapeKind): void {
    this.logicalCalls[kind] = safeAdd(this.logicalCalls[kind]);
    this.maybeFlush();
  }

  recordClientAttemptStarted(freshRequested: boolean, context?: SourceContext): ClientAttemptToken {
    const startedMs = this.readMonotonic();
    this.requests.attempts_started = safeAdd(this.requests.attempts_started);
    if (freshRequested) this.requests.fresh_requested = safeAdd(this.requests.fresh_requested);
    this.activeLocallyAwaited = safeAdd(this.activeLocallyAwaited);
    this.maxActiveLocallyAwaited = Math.max(
      this.maxActiveLocallyAwaited,
      this.activeLocallyAwaited
    );
    if (context) {
      const counts = this.requestCountsFor(context);
      counts.attempts_started = safeAdd(counts.attempts_started);
      if (freshRequested) counts.fresh_requested = safeAdd(counts.fresh_requested);
    }
    const token = {
      startedMs,
      sourceContext: context,
      completed: false,
    };
    this.maybeFlush();
    return token;
  }

  recordClientAttemptCompleted(
    token: ClientAttemptToken,
    outcome: "succeeded" | "failed",
    error?: unknown
  ): void {
    if (token.completed) return;
    const elapsed = this.readMonotonic() - token.startedMs;
    token.completed = true;
    this.requests.attempts_completed = safeAdd(this.requests.attempts_completed);
    this.requests[outcome] = safeAdd(this.requests[outcome]);
    this.activeLocallyAwaited = Math.max(0, this.activeLocallyAwaited - 1);
    this.summedLatencyMs = safeAdd(this.summedLatencyMs, elapsed);
    const bucket = LATENCY_BOUNDS_MS.findIndex((bound) => elapsed <= bound);
    const bucketIndex = bucket === -1 ? LATENCY_BOUNDS_MS.length : bucket;
    this.latencyCounts[bucketIndex] = safeAdd(this.latencyCounts[bucketIndex] ?? 0);
    if (token.sourceContext) {
      const counts = this.requestCountsFor(token.sourceContext);
      counts.attempts_completed = safeAdd(counts.attempts_completed);
      counts[outcome] = safeAdd(counts[outcome]);
    }
    if (outcome === "failed") {
      const classified = classifyPerformanceError(error);
      this.errorCategories[classified.category] = safeAdd(
        this.errorCategories[classified.category]
      );
      if (classified.remoteSettlementUnknown) {
        this.timedOutRemoteSettlementUnknown = safeAdd(
          this.timedOutRemoteSettlementUnknown
        );
      }
      if (classified.status !== null) {
        const current = this.statusCounts.get(classified.status);
        if (current !== undefined || this.statusCounts.size < MAX_STATUS_KEYS) {
          this.statusCounts.set(classified.status, safeAdd(current ?? 0));
        } else {
          this.otherValidStatuses = safeAdd(this.otherValidStatuses);
        }
      }
    }
    this.maybeFlush();
  }

  recordRetry(layer: RetryLayer, backoffMs: number, willRetry: boolean): void {
    const counts = this.retries[layer];
    const boundedBackoff = Number.isFinite(backoffMs) && backoffMs > 0 ? backoffMs : 0;
    counts.backoff_ms = safeAdd(counts.backoff_ms, boundedBackoff);
    if (willRetry) {
      counts.retry_attempts = safeAdd(counts.retry_attempts);
    } else {
      counts.terminal_backoff_ms = safeAdd(
        counts.terminal_backoff_ms,
        boundedBackoff
      );
    }
    this.maybeFlush();
  }

  recordJllCache(event: JllCacheEvent): void {
    const key =
      event === "hit"
        ? "hits"
        : event === "miss"
          ? "misses"
          : "refresh_bypasses";
    this.jllCache[key] = safeAdd(this.jllCache[key]);
    this.maybeFlush();
  }

  recordSourceStarted(context: SourceContext): void {
    const startedMs = this.readMonotonic();
    const counts = this.sourceRunCountsFor(context);
    counts.started = safeAdd(counts.started);
    counts.active_started_ms = startedMs;
    this.maybeFlush();
  }

  recordSourceCompleted(
    context: SourceContext,
    outcome: "succeeded" | "failed",
    listingsEmitted?: number
  ): void {
    const counts = this.sourceRunCountsFor(context);
    const elapsed =
      counts.active_started_ms === null
        ? null
        : Math.max(
            0,
            this.readMonotonic() - counts.active_started_ms
          );
    counts.completed = safeAdd(counts.completed);
    counts[outcome] = safeAdd(counts[outcome]);
    if (outcome === "succeeded" && Number.isInteger(listingsEmitted) && listingsEmitted! >= 0) {
      counts.listings_emitted = safeAdd(counts.listings_emitted, listingsEmitted);
    }
    if (elapsed !== null) {
      counts.elapsed_ms = safeAdd(counts.elapsed_ms, elapsed);
      counts.active_started_ms = null;
    }
    this.maybeFlush();
  }

  private approximateQuantile(quantile: number): number | null {
    const total = this.latencyCounts.reduce((sum, count) => sum + count, 0);
    if (!total) return null;
    const target = Math.ceil(total * quantile);
    let cumulative = 0;
    for (let index = 0; index < this.latencyCounts.length; index++) {
      cumulative += this.latencyCounts[index] ?? 0;
      if (cumulative >= target) {
        return index < LATENCY_BOUNDS_MS.length ? LATENCY_BOUNDS_MS[index]! : null;
      }
    }
    return null;
  }

  private resourceSample(): {
    node_rss_bytes: { current: number | null; max_sampled: number | null };
    process_cpu_microseconds: {
      user_cumulative: number | null;
      system_cumulative: number | null;
    };
  } {
    const raw = this.processResources();
    const rss =
      Number.isFinite(raw.rssBytes) && raw.rssBytes >= 0 ? raw.rssBytes : null;
    const user =
      Number.isFinite(raw.cpuUserMicros) && raw.cpuUserMicros >= 0
        ? raw.cpuUserMicros
        : null;
    const system =
      Number.isFinite(raw.cpuSystemMicros) && raw.cpuSystemMicros >= 0
        ? raw.cpuSystemMicros
        : null;
    if (rss === null || user === null || system === null) this.diagnosticFailure();
    if (rss !== null) {
      this.maxSampledRssBytes = Math.max(this.maxSampledRssBytes ?? 0, rss);
    }
    return {
      node_rss_bytes: { current: rss, max_sampled: this.maxSampledRssBytes },
      process_cpu_microseconds: {
        user_cumulative: user,
        system_cumulative: system,
      },
    };
  }

  private snapshot(terminal: boolean, nowMs: number): Record<string, unknown> {
    const resources = this.resourceSample();
    const sourceRuns = [...this.sourceRuns.values()]
      .map(({ active_started_ms: _active, ...counts }) => ({ ...counts }))
      .sort((left, right) =>
        `${left.source}\u0000${left.transaction}`.localeCompare(
          `${right.source}\u0000${right.transaction}`
        )
      );
    const bySourceTransaction = [...this.sourceRequests.values()].sort((left, right) =>
      `${left.source}\u0000${left.transaction}`.localeCompare(
        `${right.source}\u0000${right.transaction}`
      )
    );
    const directProviderRequests = [...this.directProviderRequests.values()]
      .sort((left, right) =>
        `${left.source}\u0000${left.transaction}\u0000${left.role}`.localeCompare(
          `${right.source}\u0000${right.transaction}\u0000${right.role}`
        )
      )
      .map(({ status_counts: directStatuses, latency_histogram, ...counts }) => ({
        ...counts,
        latency_histogram: {
          bounds_ms: [...LATENCY_BOUNDS_MS],
          counts: [...latency_histogram],
        },
        status_counts: Object.fromEntries(
          [...directStatuses.entries()]
            .sort(([left], [right]) => left - right)
            .map(([status, count]) => [String(status), count])
        ),
      }));
    const statusCounts = Object.fromEntries(
      [...this.statusCounts.entries()]
        .sort(([left], [right]) => left - right)
        .map(([status, count]) => [String(status), count])
    );
    return {
      schema_version: PERFORMANCE_SCHEMA_VERSION,
      kind: PERFORMANCE_KIND,
      run_id: this.runId,
      command_id: this.commandId,
      process_id: this.processId,
      started_at: this.startedAt,
      updated_at: this.nowIso(),
      terminal,
      degraded: this.degraded,
      metrics: {
        elapsed_ms: Math.max(0, nowMs - this.startedMs),
        resources,
        logical_scrape_calls: { ...this.logicalCalls },
        requests: {
          ...this.requests,
          active_locally_awaited: this.activeLocallyAwaited,
          max_active_locally_awaited: this.maxActiveLocallyAwaited,
          summed_latency_ms: this.summedLatencyMs,
          latency_histogram: {
            bounds_ms: [...LATENCY_BOUNDS_MS],
            counts: [...this.latencyCounts],
          },
          approximate_p50_ms: this.approximateQuantile(0.5),
          approximate_p95_ms: this.approximateQuantile(0.95),
          timed_out_remote_settlement_unknown:
            this.timedOutRemoteSettlementUnknown,
          retry: {
            http_helper: { ...this.retries.http_helper },
            json_parse: { ...this.retries.json_parse },
          },
          error_categories: { ...this.errorCategories },
          status_counts: statusCounts,
          other_valid_statuses: this.otherValidStatuses,
          by_source_transaction: bySourceTransaction,
        },
        source_runs: sourceRuns,
        direct_provider_requests: {
          by_source_transaction_role: directProviderRequests,
        },
        cache: {
          jll_detail: { ...this.jllCache },
        },
      },
      coverage: {
        client_requests: "firecrawl_scrape_only",
        direct_provider_requests: "essex_pyramid_foundry_matthews_only_other_direct_sources_unknown",
        direct_provider_request_sources: {
          "essex-realty": "instrumented",
          "pyramid-brokerage": "instrumented",
          "foundry-commercial": "instrumented",
          matthews: "instrumented",
          other_direct_adapters: "unknown_uninstrumented",
        },
        jll_detail_cache: "instrumented",
        other_caches: "unknown_uninstrumented",
        request_concurrency: "locally_awaited_attempts_only",
        timeout_settlement: "remote_settlement_unknown_after_client_deadline",
        memory: "node_process_rss_current_and_max_sampled_not_docker_or_true_peak",
        cpu: "node_process_cpu_usage_cumulative_microseconds",
        activity: "event_driven_snapshot_may_be_stale_during_stalled_request",
        quality: "complete_quality_unknown",
      },
    };
  }

  maybeFlush(): void {
    this.flush(false);
  }

  flush(terminal: boolean, force = false): void {
    let nowMs: number;
    try {
      nowMs = this.readMonotonic();
    } catch {
      this.diagnosticFailure();
      return;
    }
    if (!terminal && !force && nowMs - this.lastFlushMs < this.flushIntervalMs) return;
    this.lastFlushMs = nowMs;
    let tmp = "";
    let ownsTmp = false;
    let openHandle: unknown;
    try {
      if (this.fs.kind(this.path) === "special") {
        throw new Error("performance snapshot target is not a regular file");
      }
      const nonce = this.randomHex();
      if (!COMMAND_ID_PATTERN.test(nonce)) {
        throw new Error("performance snapshot nonce is invalid");
      }
      tmp = `${this.path}.${this.processId}.${nonce}.tmp`;
      const json = `${JSON.stringify(this.snapshot(terminal, nowMs))}\n`;
      if (Buffer.byteLength(json, "utf8") > PERFORMANCE_MAX_SNAPSHOT_BYTES) {
        throw new Error("performance snapshot exceeds bounded size");
      }
      openHandle = this.fs.openExclusive(tmp);
      ownsTmp = true;
      try {
        this.fs.writeOpened(openHandle, json);
      } finally {
        this.fs.closeOpened(openHandle);
      }
      openHandle = undefined;
      if (this.fs.kind(this.path) === "special") {
        throw new Error("performance snapshot target became a special file");
      }
      this.fs.rename(tmp, this.path);
      ownsTmp = false;
    } catch {
      if (ownsTmp) {
        try {
          this.fs.unlink(tmp);
        } catch {
          // Diagnostic cleanup must never affect acquisition.
        }
      }
      this.diagnosticFailure();
    }
  }

  diagnosticFailure(): void {
    this.degraded = true;
    if (this.warningEmitted) return;
    this.warningEmitted = true;
    try {
      this.warn(PERFORMANCE_WARNING);
    } catch {
      // Diagnostic warning sinks must never affect acquisition.
    }
  }
}

const sourceContext = new AsyncLocalStorage<SourceContext>();
let singleton: PerformanceRecorder | null | undefined;

export function createPerformanceRecorder(
  dependencies: PerformanceDependencies = {}
): PerformanceRecorder | undefined {
  const path = dependencies.path ?? process.env.CRE_PERFORMANCE_PATH;
  if (!path) return undefined;
  const runId = dependencies.runId ?? process.env.CRE_REFRESH_GENERATION ?? "";
  const commandId =
    dependencies.commandId ?? process.env.CRE_PERFORMANCE_COMMAND_ID ?? "";
  const warn = dependencies.warn ?? ((message: string) => console.error(message));
  const processId = dependencies.processId ?? process.pid;
  const flushIntervalMs =
    dependencies.flushIntervalMs ?? PERFORMANCE_FLUSH_INTERVAL_MS;
  if (
    !validRunId(runId) ||
    !COMMAND_ID_PATTERN.test(commandId) ||
    !Number.isInteger(processId) ||
    processId <= 0 ||
    !Number.isFinite(flushIntervalMs) ||
    flushIntervalMs < PERFORMANCE_FLUSH_INTERVAL_MS
  ) {
    try {
      warn(PERFORMANCE_WARNING);
    } catch {
      // Invalid optional telemetry cannot affect acquisition.
    }
    return undefined;
  }
  try {
    return new PerformanceRecorder(
      path,
      runId,
      commandId,
      processId,
      dependencies.monotonicMs ?? (() => performance.now()),
      dependencies.nowIso ?? (() => new Date().toISOString()),
      dependencies.processResources ?? defaultResources,
      dependencies.fs ?? defaultFileSystem(),
      warn,
      flushIntervalMs,
      dependencies.randomHex ?? (() => randomBytes(16).toString("hex"))
    );
  } catch {
    try {
      warn(PERFORMANCE_WARNING);
    } catch {
      // Invalid optional telemetry cannot affect acquisition.
    }
    return undefined;
  }
}

export function performanceRecorder(): PerformanceRecorder | undefined {
  if (singleton === undefined) {
    singleton = createPerformanceRecorder() ?? null;
  }
  return singleton ?? undefined;
}

export function setPerformanceRecorderForTests(
  recorder: PerformanceRecorder | undefined
): void {
  singleton = recorder ?? null;
}

export function resetPerformanceRecorderForTests(): void {
  singleton = undefined;
}

export async function withPerformanceSource<T>(
  source: SourceKey,
  transaction: Tx,
  operation: () => Promise<T>
): Promise<T> {
  if (!performanceRecorder()) return operation();
  if (!SOURCE_KEYS.includes(source) || !["sale", "lease"].includes(transaction)) {
    return operation();
  }
  return sourceContext.run({ source, transaction }, operation);
}

export function recordLogicalScrapeCall(kind: LogicalScrapeKind): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordLogicalCall(kind);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordClientAttemptStarted(options: {
  freshRequested: boolean;
}): ClientAttemptToken | undefined {
  const recorder = performanceRecorder();
  if (!recorder) return undefined;
  try {
    return recorder.recordClientAttemptStarted(
      options.freshRequested,
      sourceContext.getStore()
    );
  } catch {
    recorder.diagnosticFailure();
    return undefined;
  }
}

export function recordClientAttemptCompleted(
  token: ClientAttemptToken | undefined,
  options: { outcome: "succeeded" | "failed"; error?: unknown }
): void {
  if (!token) return;
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordClientAttemptCompleted(token, options.outcome, options.error);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordDirectProviderAttemptStarted(
  role: DirectProviderRequestRole,
  source: DirectProviderSource = "essex-realty",
  shared = false,
  kind: DirectAttempt = "initial"
): DirectProviderAttemptToken | undefined {
  const recorder = performanceRecorder();
  if (!recorder) return undefined;
  try {
    return recorder.recordDirectProviderAttemptStarted(role, sourceContext.getStore(), source, shared, kind);
  } catch {
    recorder.diagnosticFailure();
    return undefined;
  }
}

export function recordDirectProviderAttemptCompleted(
  token: DirectProviderAttemptToken | undefined,
  options: DirectAttemptResult
): void {
  if (!token) return;
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordDirectProviderAttemptCompleted(token, options);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordDirectProviderPacingWaitStarted(
  role: DirectProviderRequestRole,
  scheduledMs: number,
  source: DirectProviderSource = "essex-realty",
  shared = false
): DirectProviderPacingToken | undefined {
  const recorder = performanceRecorder();
  if (!recorder) return undefined;
  try {
    return recorder.recordDirectProviderPacingWaitStarted(
      role,
      scheduledMs,
      sourceContext.getStore(),
      source, shared
    );
  } catch {
    recorder.diagnosticFailure();
    return undefined;
  }
}

export function recordDirectProviderPacingWaitCompleted(
  token: DirectProviderPacingToken | undefined
): void {
  if (!token) return;
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordDirectProviderPacingWaitCompleted(token);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordRetry(
  layer: RetryLayer,
  backoffMs: number,
  willRetry: boolean
): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordRetry(layer, backoffMs, willRetry);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordJllDetailCache(event: JllCacheEvent): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordJllCache(event);
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordSourceStarted(source: SourceKey, transaction: Tx): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordSourceStarted({ source, transaction });
  } catch {
    recorder.diagnosticFailure();
  }
}

export function recordSourceCompleted(
  source: SourceKey,
  transaction: Tx,
  options: { outcome: "succeeded" | "failed"; listingsEmitted?: number }
): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.recordSourceCompleted(
      { source, transaction },
      options.outcome,
      options.listingsEmitted
    );
  } catch {
    recorder.diagnosticFailure();
  }
}

export function flushPerformance(options: { terminal: boolean }): void {
  const recorder = performanceRecorder();
  if (!recorder) return;
  try {
    recorder.flush(options.terminal);
  } catch {
    recorder.diagnosticFailure();
  }
}
