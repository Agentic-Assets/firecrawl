# Firecrawl Docker Tools and Capabilities

## Core endpoints (self-hosted API)

Verified locally on 2026-08-13 after rebuilding the OrbStack Docker stack and testing the API, CLI/MCP wrappers, and parser canaries.

See the standalone service compatibility notes below for changes after the upstream service split.

### `POST /v2/scrape`
- Best for: current typed scrape surface
- Typical output: markdown, html/rawHtml, links, images, summary, JSON, attributes/query
- Works locally for markdown, links, and metadata without model env
- Summary, JSON, query, and schema extraction need a valid model profile
- The bundled engines do not provide scrape actions or screenshots

### `POST /v2/parse`
- Best for: local file upload parsing
- Typical output: markdown, HTML, links, images, summary, JSON, metadata
- Works locally for HTML/PDF/DOCX/DOC/ODT/RTF/XLSX/XLS
- PDF markdown parsing verified with a 1-page fixture and a 25-page CRE market report
- Summary and JSON parse formats need valid model env
- PDF parser options: `parsers:[{"type":"pdf","mode":"auto|fast|ocr","maxPages":25}]`
- `PDF_RUST_EXTRACT_ENABLE=true` is the local default through compose; it improves simple text PDFs without credits
- `maxPages` constrains returned fallback text as well as metadata. Use a public fixture or the parser canary when verifying a page-boundary-sensitive workflow.
- Figure-heavy, table-heavy, scanned, or multi-column PDFs may still flatten on the default path
- Stronger local OCR/layout output is available through the fork's guarded Docling-backed Fire PDF adapter. Agents may request an `ocr-adapter` dry-run plan, while only a human operator may execute the attested apply before parsing with `mode:"ocr"`.
- Upstream per-page PDF parser options are intentionally not exposed by the local helper yet: `pages` (physical page markdown in `document.pages`; `pageMarkdown` is a deprecated alias of it), `blocks` (typed layout blocks), and `pageMarkers` (`<!-- page N -->` separators). Each one forces the request through Fire PDF with no fallback and needs a matching Fire PDF response, while the local Docling adapter currently returns document-level markdown and QA metadata only; requests fail explicitly rather than silently approximating page output. `refresh` (skip the Fire PDF cache) is also an upstream parser option.
- Raster image OCR in `/v2/parse` requires a service extension with an enabled image engine.
- External Fire PDF or RunPod MinerU env can also be used, but those may spend that provider's budget

### Multiple-page structured extraction

The default service does not register the old async extract submission or polling routes. See [standalone service compatibility](#standalone-service-compatibility).

### `POST /v2/crawl/params-preview`
- Best for: converting a natural-language crawl instruction into crawl options
- LLM-backed; works locally with a valid LLM profile

### `GET /v2/team/queue-status` and `GET /v2/crawl/active`
- Best for: lightweight local runtime visibility
- Work with auth disabled

## CLI wrapper

Prefer:
```bash
scripts/firecrawl-ops/firecrawl_cli.sh <command> ...
```

From another repo or installed user-level skill, use:
```bash
~/.agents/skills/firecrawl-local-api/scripts/firecrawl_cli.sh <command> ...
```

The wrapper reads the checked-in compatibility manifest and normally runs `firecrawl-cli@1.20.0` against `http://localhost:3002`; it preserves the caller's current directory, so `parse ./report.pdf` resolves relative to where the agent is working. Verified commands:
- `scrape`
- `parse`
- `map`
- `search`
- `crawl` interactive submit and explicit status polling

`FIRECRAWL_CLI_PACKAGE` accepts an explicit exact semver only. Do not use a tag or range in an agent workflow. The static, body-free compatibility diagnostic reports the normal pins without resolving packages:

```bash
python3 scripts/firecrawl-ops/firecrawl_compatibility_doctor.py
```

`--run` is an explicit loopback-only operator check that probes map plus MCP JSONL initialize/tools-list without retaining source bodies. A `--upgrade-probe --acknowledge-human-upgrade-probe` run is visibly HUMAN-ONLY and never updates the normal pins itself.

## Agent HTTP helper

The repo also includes a small dependency-free helper:

```bash
scripts/firecrawl-ops/firecrawl_request.py <health|scrape|search|map|crawl|crawl-status|parse|post> ...
```

Use it for local agent workflows, not app code. It fills gaps around predictable artifact saving and direct API options:

```bash
scripts/firecrawl-ops/firecrawl_request.py scrape https://example.com \
  --formats markdown,links --out ./out/example.json \
  --save-fields ./out/example-fields --quiet --print-paths

scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown,html,images --pdf-mode auto --max-pages 25 \
  --out-dir ./out/firecrawl --save-fields ./out/report-fields --quiet

# Optional content-safety filtering for exploratory search. Omit --safe for the API default.
scripts/firecrawl-ops/firecrawl_request.py search "commercial real estate listings" \
  --limit 5 --safe true --scrape-formats markdown,links --out ./out/search.json

# Bounded agent automation without source bodies in the log.
scripts/firecrawl-ops/firecrawl_request.py health --metrics-only
scripts/firecrawl-ops/firecrawl_request.py crawl https://example.com \
  --limit 1 --scrape-formats markdown,links --wait --metrics-only
```

Do not duplicate official SDK behavior in production code. Use JS/Python/Go/Ruby/Rust/PHP/etc. SDKs there. Use the helper when an agent needs a shell-stable way to call the local API from another codebase. It preserves API envelopes by default, exposes payload-only output with `--unwrap`, and prevents source-body output with `--metrics-only`. `parse --max-pages` accepts only a positive cap. `crawl-status` and bounded `crawl --wait` exit nonzero on failed, cancelled, or timed-out jobs and save their final state when an output target is supplied.

`--safe` is deliberately opt-in. It is useful for exploratory agent searches but can reduce recall, so the governed CRE collector retains its source-specific acquisition paths and does not set it.

## Local verification tools

Use these when changing the local ops layer or proving the stack is ready:

```bash
scripts/firecrawl-ops/firecrawl_healthcheck.sh --evidence-dir tasks/tmp/firecrawl-healthcheck
scripts/firecrawl-ops/local_api_smoke_matrix.py
scripts/firecrawl-ops/local_capability_matrix.py
scripts/firecrawl-ops/pdf_parse_canary.py
scripts/firecrawl-ops/check_pnpm_docker_config.py
```

### Agent capability preflight

Before an agent submits local work, use the read-only preflight:

```bash
python3 scripts/firecrawl-ops/local_agent_preflight.py --require base_http
```

It emits one compact versioned JSON document for `base_http`, `async_jobs`,
`cli`, `mcp`, `ai_formats`, and `pdf_ocr`. It reads static evidence and makes
only loopback `GET` requests to the API root, queue status, and active-crawl
status. It never starts a scrape, resolves a package, changes a model profile,
or prints response bodies, headers, tokens, or `.env` values. A requested
capability must be `ready`; `degraded`, `unknown`, `stale`, and `unavailable`
fail closed. Use `--offline` to inspect static/evidence state without HTTP.

Current smoke artifacts without a valid RFC3339 `observed_at` timestamp are
reported as `unknown`, not fresh. Supply immutable package declarations only
as evidence (for example, `--cli-package-spec firecrawl-cli@1.18.0`); the
preflight never resolves them. Until a separately authorized, versioned,
body-free smoke producer contract exists, even fresh local smoke leaves
`async_jobs` `degraded`; a nonzero active-crawl count also fails closed.

- `firecrawl_healthcheck.sh --evidence-dir` writes JSON and Markdown evidence with Docker status, API root response, scrape smoke output, image id, and pass/fail state.
- `local_api_smoke_matrix.py` probes the core local routes and writes JSON/Markdown under `tasks/tmp/local-api-smoke/`.
- `local_capability_matrix.py` compares `apps/api/src/routes/v2.ts`, this reference doc, and the latest smoke matrix to regenerate `local-capability-matrix.md`.
- `pdf_parse_canary.py` runs repeatable PDF parse canaries. Defaults to `fast,auto`; pass `--include-ocr` only when local OCR is configured.
- `check_pnpm_docker_config.py` is a CI-safe static guard for pnpm workspace config and Docker native dependency assumptions.

## Local Docling OCR adapter

For scanned/image-only PDFs or harder table/layout PDFs, agents may request a
dry-run plan for the local Fire PDF-compatible adapter:

```bash
# Agent-safe planning only. A human performs any attested apply.
scripts/firecrawl-ops/firecrawl_operator_handoff.py \
  ocr-adapter --profile research-page-aware
scripts/firecrawl-ops/local_firepdf_ocr.sh health
scripts/firecrawl-ops/local_firepdf_ocr.sh doctor
scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown,html --pdf-mode ocr --max-pages 10 --pretty
```

The adapter listens on `127.0.0.1:31337`, Docling Serve listens on
`127.0.0.1:5001`, and the Firecrawl API container calls the adapter through
`http://host.docker.internal:31337`. This does not use Firecrawl cloud credits.
Earlier local tests had scanned/image PDFs succeed through `ocr` with the
`research-page-aware` profile, but agents should benchmark unfamiliar PDFs and
trust 422 quality failures or QA reports over blanket success claims. Profiles
in `scripts/firecrawl-ops/pdf_ocr_profiles.json` expose common OCR/layout
choices. List them with `local_firepdf_ocr.sh profiles`; propose a safe
non-capture profile through `ocr-adapter`, never through a lifecycle alias.

The local adapter returns explicit failure signals: `SCRAPE_PDF_OCR_BACKPRESSURE` / HTTP 429 when `LOCAL_FIREPDF_MAX_CONCURRENT_OCR` capacity is full, `SCRAPE_PDF_OCR_TIMEOUT` / HTTP 504 when Docling times out, and `SCRAPE_PDF_LOW_QUALITY` / HTTP 422 for mostly-empty or publisher-boilerplate OCR output. Successful Firecrawl parses can include `data.metadata.pdfOcr` with total chars, chars per page, empty-page ratio, and boilerplate ratios.

`local_firepdf_ocr.sh settings` may display historical tuning information, but
agent-facing helpers must not export it, apply it, or enable raw JSON capture.
`qa-debug`, `--capture-json`, and arbitrary output paths are intentionally
rejected at the guarded public boundary.

Use `fast` for dense born-digital text PDFs when it succeeds; it can preserve more text than OCR and is much faster. Use `ocr` for scanned/image-only/slide-style PDFs. For unfamiliar document families, run the benchmark and read its `Recommended Mode` section.

For repeatable comparisons:

```bash
scripts/firecrawl-ops/pdf_ocr_benchmark.py ./report.pdf \
  --modes fast,auto,ocr \
  --profiles default,research-page-aware,tables-accurate \
  --max-pages 40 \
  --out-dir /tmp/firecrawl-pdf-ocr-benchmark \
  --strict
```

The benchmark now saves `fields/pages.jsonl`, `qa.json`, and `qa.md` per case when markdown is available, then recommends a mode/profile in root `summary.md`.

## Standalone service compatibility

These changes apply to the fork after integrating upstream `e60c2bec8`. Check the target image version before migrating callers.

- The default service returns HTTP 404 for legacy v0/v1, async extract, agent, browser, interact, scrape-interact, and support-proxy routes. The Playwright sidecar still supplies the API's page scrape engine. Older images may return a configuration error for routes they still register.
- For one-page structured extraction, use the `json` format on `POST /v2/scrape` with an explicit schema. Multi-page extract clients need the earlier release or a separately tested service extension.
- The default service uses open authentication and has no hosted billing or job logging modules. Starting it with `USE_DB_AUTHENTICATION=true` fails with an explicit authentication-module error.
- The default service has no URL index. Existing `maxAge: 0` and `storeInCache: false` requests remain valid. Positive `maxAge` does not provide a URL index hit. Scrapes verify TLS by default, and callers can still set an explicit `skipTlsVerification`.
- The bundled engines lack scrape actions, screenshots, and raster image OCR. PDF OCR remains available through the configured PDF provider.
- CLI `crawl --wait` may hang locally. Use `firecrawl_request.py crawl --wait`, which polls `/v2/crawl/:id` with an explicit timeout.

## Upstream-only (not verified self-hosted)

- `POST /v2/monitor` and related monitor endpoints: page-change monitoring with optional LLM judgment; requires cloud billing and judge configuration. Not part of the local ops stack yet.

## Practical selection guide

- Need one page quickly -> `v2/scrape`
- Need candidate URLs first -> `v2/map` or `v2/search`; map first for JS/news hubs
- Need many pages -> `v2/crawl`, then poll status through an SDK or `firecrawl_request.py crawl --wait`
- Need a local file parsed -> `v2/parse` or CLI `parse`
- Need structured fields/entities from one page -> `v2/scrape` with `json`
- Need RSS/Atom items -> native HTTP plus an XML feed parser, not generic scrape

Search backend selection is SearXNG when configured, then DuckDuckGo HTML. Search is discovery only: hit ranks can vary and must not be treated as reproducible source evidence. The CRE collector remains governed by its source-specific SDK/API contracts and does not use the generic helper as a collection path.

## Runtime stack (docker compose)

Typical services:
- `api`
- `playwright-service`
- `redis`
- `rabbitmq`
- `nuq-postgres`

Health check baseline:
- API reachable at `http://localhost:3002/`
- smoke scrape returns `success: true`
- Optional evidence mode writes to `tasks/tmp/firecrawl-healthcheck/`
- Queue status is the authority for effective local concurrency. The upstream fallback is `maxConcurrency: 2`; do not raise it without a separate OrbStack resource proof.
