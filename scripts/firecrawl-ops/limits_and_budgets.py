"""Shared owner for newly introduced Firecrawl ops limits and budgets."""
# Fixed cohort size for this paired experiment, including failed and unrun cells.
DOCUMENT_BENCH_MAX_DOCUMENTS = 30
# Configurable native-PDF trials may use larger explicitly selected corpora.
# This does not change the original experiment's fixed thirty-document contract.
NATIVE_PDF_BENCH_MAX_DOCUMENTS = 1000
NATIVE_PDF_BENCH_PROBE_MAX_OUTPUT_TOKENS = 4096
# Large original PDFs fit locally; a narrower provider limit remains a visible error.
DOCUMENT_BENCH_MAX_PDF_BYTES = 100 * 1024 * 1024
# Bound local text/reference allocation without silently slicing the document.
DOCUMENT_BENCH_MAX_TEXT_BYTES = 16 * 1024 * 1024
# Bound one API response; excess is an explicit failed outcome.
DOCUMENT_BENCH_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# Common generous ceiling below the tested providers' live output capabilities.
DOCUMENT_BENCH_MAX_OUTPUT_TOKENS = 65536
# Give long documents time; failures and uncertain billing remain recorded.
DOCUMENT_BENCH_TIMEOUT_SECONDS = 600
# Bound provider/host concurrency; the default leaves room for other work.
DOCUMENT_BENCH_MAX_WORKERS = 6
DOCUMENT_BENCH_DEFAULT_WORKERS = 4
# Absolute client budget override ceiling, with a smaller supervised-run default.
DOCUMENT_BENCH_BUDGET_USD = 75.0
DOCUMENT_BENCH_DEFAULT_BUDGET_USD = 50.0
# Planning hold exceeds catalog-based standard-tier input/output exposure here.
# Unknown/BYOK outcomes retain the hold; this is not a provider-enforced cap.
DOCUMENT_BENCH_CALL_RESERVATION_USD = 3.50
# Diagnostics should fit easily without retaining an unbounded provider error body.
DOCUMENT_BENCH_MAX_ERROR_BYTES = 64 * 1024
# Small private metadata inputs: credential references and qualification receipts.
DOCUMENT_BENCH_MAX_METADATA_BYTES = 1024 * 1024
# Filesystem-safe abstract identifiers, independent of source property names.
DOCUMENT_BENCH_MAX_ID_CHARS = 80

# A single NAI identity preimage exceeded 6 MiB. Allow a broad child to retain
# multiple proofs without widening parent, validation, artifact or log limits.
CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES = 32 * 1024 * 1024
# An admission request also carries the other feeds and a gate report. Keep
# NAI's escaped, compact evidence below half the worker's 8 MiB envelope.
CRE_NAI_PROBE_MAX_BYTES = 4 * 1024 * 1024
# Dec 15 full validation reports reached 797,116 bytes. A 52-feed singleton
# series plus an initial report needs about 40.3 MiB after reused-file dedup;
# 64 MiB leaves headroom for report growth and retries without unbounded reads.
CRE_PERFORMANCE_VALIDATION_MAX_TOTAL_BYTES = 64 * 1024 * 1024

# Scope watch-mode reads and limit the age of host samples shown as current.
CRE_SERIES_ACTIVITY_FILE_MAX_BYTES = 16 * 1024 * 1024
CRE_SERIES_ACTIVITY_LOG_TAIL_BYTES = 64 * 1024
CRE_SERIES_HOST_SAMPLE_MAX_AGE_SECONDS = 60
# Local timing evidence for one fresh series, never an authority for ingestion.
CRE_DISPATCH_HISTORY_DAYS = 14
CRE_DISPATCH_HISTORY_RUNS = 3

# Time one more Colliers window needs before the work deadline: in a batch, two
# brokerage checks, the write, then the batch's full audit. Audits averaged 133
# seconds on 2026-12-15 and the write about 36, so three audits bound the total.
CRE_COLLIERS_WRITE_RESERVE_SECONDS = 450

# Observe short Linux comparison runs without spawning a process per poll.
CRE_TRIAL_SAMPLE_SECONDS = 0.1
# A single instantaneous observation cannot qualify a source.
CRE_TRIAL_MIN_MEMORY_SAMPLES = 2

# Additional collection slots on native Linux only. Keep the 4 GiB trial
# reserve plus 1 GiB and 10 CPU percentage points per extra slot.
CRE_EXTRA_SLOT_RESERVES = ((4, 6 * 1024**3, 20), (3, 5 * 1024**3, 10))

# One wall-clock recheck for small database/checker clock differences.
CRE_INDEPENDENT_FRESHNESS_CLOCK_RECHECK_MAX_SECONDS = 1

# Jev handles one short advisory decision at a time. Leave room for Gateway
# latency, never replay a potentially billed call, and reject oversized input
# explicitly. The byte bound is a local safety ceiling, not a token estimate.
JEV_TIMEOUT_MS = 30_000
JEV_MAX_RETRIES = 0
JEV_MAX_INPUT_BYTES = 512 * 1024
# Keep an explicitly reviewed excerpt to a short passage, never a full document.
JEV_REVIEW_EXCERPT_MAX_CHARS = 2_000
# Bound unique paid decisions and the size of the local per-item report.
JEV_REVIEW_BATCH_MAX_ROWS = 256

# Shared API pilot. The generated client and gateway settings share these bounds.
SHARED_API = {
    "requestBytes": 8192,
    "resultBytes": 2_000_000,
    "engineBytes": 8_000_000,
    "maxUrl": 2048,
    "mapLinks": 100,
    "crawlPages": 5,
    "requestsPerMinute": 12,
    "requestsPerDay": 200,
    "maxPending": 6,
    "leaseMs": 180_000,
    "requestTimeoutMs": 15_000,
    "engineTimeoutMs": 20_000,
    "attempts": 2,
    "retryMs": 30_000,
    "retentionMs": 3_600_000,
    "idleMs": 5_000,
    "pollMs": 2_000,
    "clientWaitMs": 150_000,
    "toolBytes": 100_000,
}

# Result charts use a bounded raster surface and leave time for text delivery.
CRE_CHART_MAX_FEEDS = 100
CRE_CHART_MAX_PIXELS = 32_000_000
CRE_CHART_MAX_CAPTION_CHARS = 160
CRE_CHART_MAX_COUNT = 99_999_999
CRE_CHART_MAX_WIDTH = 12_000
CRE_CHART_MAX_PNG_BYTES = 8 * 1024 * 1024
CRE_CHART_RENDER_SECONDS = 4
CRE_CHART_UPLOAD_SECONDS = 12
CRE_CHART_UPLOAD_URL_MAX_CHARS = 4096
CRE_CHART_INDEX_RETRY_SECONDS = (2, 4)

# Read local CRE progress at most once a minute. Only changed activity or a
# 15-minute check-in warrant an edit to the existing Slack start message.
CRE_PROGRESS_VISIBLE_FEEDS = 2
CRE_PROGRESS_POLL_SECONDS = 60
CRE_PROGRESS_CHECKIN_SECONDS = 15 * 60
CRE_PROGRESS_UNIT_QUERY_SECONDS = 2
CRE_PROGRESS_BIND_ATTEMPTS = 6
CRE_PROGRESS_BIND_DELAY_SECONDS = 0.25

# Disposable CRE SQL probes. Bound work per input rather than elapsed time on one host.
CRE_DB_BENCH_TIMEOUT_SECONDS = 180
CRE_DB_BENCH_REPEATS = 3
CRE_DB_BENCH_MAX_REPEATS = 10
CRE_DB_BENCH_MAX_MATCH_WORK_PER_ROW = 128

# Hourly off-host CRE monitoring. The daily run queues feeds behind four workers.
CRE_MONITOR_HOST_TIMEOUT_SECONDS = 90
CRE_MONITOR_DB_TIMEOUT_SECONDS = 20
CRE_MONITOR_START_GRACE_SECONDS = 3600
CRE_MONITOR_QUEUE_GRACE_SECONDS = 20 * 3600
CRE_MONITOR_DISK_MIN_SECONDS = 15 * 60
CRE_MONITOR_DISK_MAX_SECONDS = 24 * 3600
CRE_MONITOR_HISTORY_DAYS = 14
CRE_MONITOR_VALIDATION_BYTES = 32 * 1024 * 1024

# AGENTIC-7238: a live owner whose write outcome is unknown waits out a database
# it cannot reach, then reads the outcome back exactly. Longer than a managed
# database failover or restart; past it the lock still latches for review.
CRE_DATABASE_OUTAGE_PATIENCE_SECONDS = 30 * 60
CRE_DATABASE_OUTAGE_POLL_SECONDS = 60
