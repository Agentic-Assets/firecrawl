// lib/config.ts - extracted verbatim from collect.ts (see tasks/tmp backup)
import { parseArgs } from "node:util";

export const API_URL = process.env.FIRECRAWL_API_URL ?? "http://localhost:3002";

export const { values: flags } = parseArgs({
  strict: true,
  options: {
    source: { type: "string" }, // all | comma-separated keys
    transaction: { type: "string" }, // sale | lease | both (default both)
    "max-items": { type: "string" }, // per source per transaction; 0 = unlimited
    "page-cap": { type: "string" }, // page-scrape sources: max rendered pages per tx
    out: { type: "string" }, // output JSON path (default stdout)
    concurrency: { type: "string" }, // concurrent page fetches within a source
    monitor: { type: "boolean" }, // cheap-enumeration-only pass: skip detail render/enrichment
    "enrich-input": { type: "string" }, // path to a claim.json; targeted-detail (enrich) mode
    "observe-input": { type: "string" }, // private source-page observation input
    "matthews-targeted-refresh": { type: "boolean" }, // caller-bound partial Matthews refresh
  },
});
const pageCapText = flags["page-cap"] ?? (flags.monitor ? "60" : "0");
export const PAGE_CAP = Number(pageCapText);
if (!/^\+?\d+$/.test(pageCapText) || !Number.isSafeInteger(PAGE_CAP) || PAGE_CAP < 0) {
  throw new Error("page-cap must be a nonnegative safe integer (0 means unlimited)");
}
export const CONCURRENCY = Math.max(1, Math.min(6, Number(flags.concurrency ?? "3")));
export const OUT_PATH = flags.out ?? null;

// Retain the overlapping Transwestern detail responses between tenure passes.
// A full cache forces live refetches and never limits listing coverage.
export const TRANSWESTERN_DETAIL_REUSE_MAX_BYTES = 64 * 1024 * 1024;

// Foundry sustained about 40 details/minute only with repeated 429s.
// Leave headroom at 36 starts/minute across its workers and request types.
export const FOUNDRY_REQUEST_INTERVAL_MS = 1_667;

// Only the strict private NAI office path can retry a settled read-only timeout.
export const NAI_OFFICE_TIMEOUT_RETRIES = 1;
export const NAI_OFFICE_TIMEOUT_RETRY_DELAY_MS = 1_000;
export const NAI_OFFICE_CLEANUP_TIMEOUT_MS = 1_000;

// Matthews recovers only transient interval penalties after sustained clean details.
export const MATTHEWS_MIN_REQUEST_INTERVAL_MS = 1_800;
export const MATTHEWS_MAX_REQUEST_INTERVAL_MS = 7_000;
export const MATTHEWS_INTERVAL_STEP_MS = 700;
export const MATTHEWS_CLEAN_DETAIL_RECOVERY_COUNT = 60;
export const MATTHEWS_MAX_PROVIDER_WAIT_MS = 120_000;
