# Firecrawl Local Development Guide

This guide describes this fork's local self-hosted setup: Docker Compose, the v2 API, local agent skills, and guarded operator handoffs for model or OCR changes. The Mac quickstart below uses OrbStack. For Windows, use the [Docker Desktop onboarding guide](docs/firecrawl-ops/references/windows-docker-desktop-onboarding.md); its host settings and PowerShell commands are separate from the Mac workflow.

To watch local CRE listing checks, run `./scripts/firecrawl-ops/cre-watch.command`
from the repository root. See [CRE terminal dashboard](scripts/firecrawl-ops/cre_collector/README.md#watch-local-feed-checks)
for candidate samples and how to follow reruns.

For CRE PostgreSQL failures from Ubuntu/WSL, use the
[Supabase connection troubleshooting guide](docs/firecrawl-ops/references/wsl-supabase-connection-troubleshooting.md):
IPv6 routing, IPv4 session pooling, verified TLS and checkpoint target identity
are separate from local Firecrawl health.

## Fresh Clone Quickstart

Use this path on a new Mac or for a business partner joining the project.

Prerequisites:
- OrbStack installed and running.
- Git installed and authenticated for this repository.
- `python3`, `curl`, and `bash` available from macOS.
- Optional but useful: Node.js/npm for the local Firecrawl CLI wrapper, and `jq` for reading JSON output.

```bash
git clone git@github.com:Agentic-Assets/firecrawl.git
cd firecrawl

# Confirm Docker is going through OrbStack.
docker context show
docker compose version

# Optional but recommended for local agents and commit reminders.
scripts/firecrawl-ops/install_git_hooks.sh
scripts/firecrawl-ops/sync_agent_skills.sh

# Build and start the five-service core stack with the PostgreSQL queue.
docker compose build api playwright-service nuq-postgres
docker compose up -d api
bash scripts/firecrawl-ops/firecrawl_healthcheck.sh
```

Expected result:
- `docker context show` prints `orbstack`.
- `http://localhost:3002/` returns the Firecrawl API message.
- `docker compose ps` shows `api`, `playwright-service`, `redis`, `rabbitmq`, and `nuq-postgres` up.

If `docker context show` does not print `orbstack`, open OrbStack and run:

```bash
docker context use orbstack
```

The root `.env` is optional for the core stack, local-only, and gitignored. Non-AI scrape, crawl, map, search, and basic PDF parse can work without model credits. For AI-backed summary, JSON extraction, query, or `/v2/extract`, follow the guarded human-owned setup in the next section rather than using a retired profile helper.

## 1. Local Runtime

Start from the repo root:

```bash
docker compose up -d api
bash scripts/firecrawl-ops/firecrawl_healthcheck.sh
```

Expected baseline:
- On macOS, OrbStack is running and `docker context show` is `orbstack`. Native Windows uses Docker Desktop with Linux containers and `desktop-linux`; Ubuntu/WSL integration may report `default` for the same Desktop engine. Verify the daemon and existing containers before changing contexts.
- API is reachable at `http://localhost:3002`.
- Core services include `api`, `playwright-service`, `redis`, `rabbitmq`, and `nuq-postgres`.
- Local auth is usually disabled with `USE_DB_AUTHENTICATION=false`.

Selecting `api` also starts its four core dependencies. Plain `docker compose up -d` starts all defined services, including the optional FoundationDB backend. Keep existing root `.env` values intact; a fresh non-AI setup does not require that file.

### Optional loopback-only API publication

The upstream Compose file publishes the API on every host interface by default,
while local authentication is usually disabled. A successful localhost request
does not establish isolation from the LAN. The fork-owned
`docker-compose.loopback.yaml` replaces that publication with
`127.0.0.1:${PORT:-3002}:${INTERNAL_PORT:-3002}` and leaves the existing browser
sidecar publication unchanged. `PORT` customizes the host port and
`INTERNAL_PORT` customizes the container port, as in the base file.

This overlay is **opt-in** and requires Docker Compose **2.24.4 or newer** for
`!override`. An ordinary merged `ports` list can retain the wildcard binding;
do not remove the tag or use this overlay with an older Compose version. The
upstream `docker-compose.yaml` remains unchanged. See Docker's
[merge rules](https://docs.docker.com/reference/compose-file/merge/) and
[port publication guidance](https://docs.docker.com/engine/network/port-publishing/).

For an existing runtime, [AGENTIC-2284](https://linear.app/agenticassets/issue/AGENTIC-2284)
owns the founder ingress decision, application and rollback approval.
Preparing or reviewing this file under
[AGENTIC-3754](https://linear.app/agenticassets/issue/AGENTIC-3754) authorizes no
container recreation, firewall change or writer cutover. Preserve any existing
untracked `docker-compose.override.yaml`, including its resource settings and
current loopback binding. Explicit `-f` flags do not automatically include it;
review the intended file order and include the local overlay before the
loopback overlay when applicable.

Review the merged configuration without starting containers. Full resolved
Compose output can contain secrets; print only API ports:

```bash
docker compose version
docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml config --format json \
  | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["services"]["api"]["ports"], indent=2))'
# If a local overlay exists, include it explicitly before the loopback overlay:
# -f docker-compose.yaml -f docker-compose.override.yaml -f docker-compose.loopback.yaml
```

For a new or existing runtime **after the separate ingress approval**, use that
same reviewed file list with `up -d api`. Keep the file list consistent on
later `up`/recreate commands so a default invocation cannot restore the wildcard
publication. Local clients still use `http://localhost:3002` at the default
port; set `FIRECRAWL_API_URL` to match a custom host port. This overlay publishes
IPv4 loopback only, so use `127.0.0.1` explicitly if a client insists on IPv6
`::1` without IPv4 fallback.

The full healthcheck now inspects actual API service publications from the
selected Docker Compose project, even when its API URL is localhost. It warns
on non-loopback IPv4/IPv6 bindings, a remote API endpoint, or unknown/malformed
Docker inspection. These warnings are recorded in evidence and do not change
the existing 4/4 functional-health result. The healthcheck still performs a
network scrape; the standalone read-only publication diagnostic is:

```bash
python3 scripts/firecrawl-ops/firecrawl_ingress_check.py --api-url http://localhost:3002
```

Docker publication is only one part of ingress posture. After an approved
application, verify the localhost request and inspect listeners (`ss -ltn` on
Linux, or `Get-NetTCPConnection -LocalPort 3002 -State Listen` in PowerShell).
On Windows, inspect active firewall profiles with
`Get-NetFirewallProfile | Select-Object Name,Enabled,DefaultInboundAction`
and have the responsible operator review applicable inbound rules; a profile
listing alone does not prove isolation. Verify refusal from a separately
authorized non-host network context as well. This guide changes no firewall
rules. Docker documents a localhost-publication caveat for Engine versions
older than 28.0.0, so record the engine version with reachability evidence.

Useful commands:

```bash
docker compose ps
docker compose logs api --tail 200
docker compose logs playwright-service --tail 200
# Stop only after active work/queues have settled; preserves containers.
docker compose stop
```

The core queue/database containers have no durable data volumes. `down`
removes containers, and recreation can discard their state. Existing live-stack
rebuilds/recreation and model/OCR changes require their operator maintenance
procedure; a docs-only pull does not require them.

## 2. Env Files

- `./.env` is the primary local env file read by Docker compose. It is gitignored; never commit secrets.
- `apps/api/.env.example` is upstream's reference list of available variables. It is not a drop-in Docker Compose contract.
- `apps/api/.env.local` is tracked upstream scaffolding and is not the Docker compose env file.

For local scrape capacity, `SELF_HOSTED_CONCURRENCY_LIMIT` optionally sets the
shared no-auth team's simultaneous scrape limit to an integer from 1 through
32. It requires explicit `USE_DB_AUTHENTICATION=false`; absent or invalid values
retain the upstream limit of 2. Hosted and preview limits are unaffected.
Compose passes this setting with a default of 2. Increasing it requires measured
browser and worker capacity; `PLAYWRIGHT_MAX_CONCURRENT_PAGES` is a separate
limit. The CRE checkpoint refresh accepts an opt-in `--source-workers 4` for
supervised collection calibration, with provider lanes and serial ingest.

For an AI-backed local setup, a human operator creates a minimal root `.env` with the provider key from the approved secret workflow and the three reversible model keys below. The handoff requires `OPENAI_BASE_URL`, `MODEL_NAME`, and `MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK` to each appear exactly once in the file, so include all three (empty values are fine). Do not copy `apps/api/.env.example` wholesale and do not commit this file:

```dotenv
OPENAI_API_KEY=<provider key>
OPENAI_BASE_URL=
MODEL_NAME=
MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK=
```

An agent may request the body-free dry-run plan after the API is healthy:

```bash
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile gateway
```

Only a human operator may perform the attested `--apply` step after reviewing
that plan. The default Gateway profile uses
`deepseek/deepseek-v4-flash-0731` and also sets
`MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK=deepseek/deepseek-v4-pro-0813`. When the
primary model's structured summary or JSON output is missing, schema-invalid, or
truncated at the output limit, the API retries once with that fallback (at most
one extra call per structured generation; never for provider, auth, quota, or
policy failures). `gateway-pro` is a separate human-selected profile using
`deepseek/deepseek-v4-pro-0813` as the primary model with no fallback. Beyond
that one bounded retry the live API does not escalate between models; see
`docs/firecrawl-ops/references/model-routing.md`.

Important fork/local vars:

| Var | Purpose |
| :--- | :--- |
| `FIRECRAWL_API_URL` | Local helper/CLI target, normally `http://localhost:3002` |
| `OPENAI_API_KEY` | Provider key for OpenRouter, Vercel AI Gateway, or OpenAI-compatible providers |
| `OPENAI_BASE_URL` | Provider base URL written only by the guarded operator handoff |
| `MODEL_NAME` | Firecrawl's internal LLM model id |
| `MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK` | Optional one-time fallback model for missing, schema-invalid, or truncated structured summary/JSON output; set by the `gateway` profile, empty for the others |
| `OPENROUTER_API_KEY` | Optional direct OpenRouter path; not the default local profile route |
| `PDF_RUST_EXTRACT_ENABLE` | Local PDF text extraction; compose defaults it to `true` |
| `FIRE_PDF_BASE_URL` / `FIRE_PDF_API_KEY` | Optional Fire PDF-compatible OCR/layout service. For the local Docling adapter, use `FIRE_PDF_BASE_URL=http://host.docker.internal:31337` and leave `FIRE_PDF_API_KEY` empty |
| `FIRE_PDF_BY_REFERENCE_ENABLE` | Upstream defaults this to `true` (GCS by-reference upload for large PDFs). Compose defaults it to `false` because the local Docling adapter has no async jobs API; leave it off |
| `RUNPOD_MU_API_KEY` / `RUNPOD_MU_POD_ID` | Optional external MinerU-style OCR/layout service |
| `SWARM_SUPABASE_URL` / `SWARM_SUPABASE_KEY` | Optional swarm telemetry destination |

Optional upstream variables that compose does not pass to the `api` service, so setting them in root `.env` does nothing until they are added to `x-common-env` in `docker-compose.yaml`:

| Var | Purpose |
| :--- | :--- |
| `HANGAR_URL` | Hangar browser service for `/v2/browser`, `/v2/interact`, and scrape interact. It replaced `BROWSER_SERVICE_URL`, `BROWSER_SERVICE_API_KEY`, and `BROWSER_SERVICE_WEBHOOK_SECRET`, which are no longer read. Unset, those routes return a 503 naming `HANGAR_URL` |
| `IMAGE_OCR_ENABLED` | Off by default. Image OCR also needs `FIRE_PDF_BASE_URL` |
| `PDF_EXTRACTION_CONCURRENCY` | Native PDF extraction concurrency (default 3) |
| `DB_POOL_PROFILE` | Postgres pool preset: `api`, `worker`, or `utility` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME` | Optional OpenTelemetry trace export. Sentry was removed upstream, so `SENTRY_DSN` is no longer read |

The playwright sidecar's `SCRAPE_START_INTERVAL_MS` pacer (opt-in, 0 to 5000 ms) is likewise not passed by compose; see `apps/playwright-service-ts/README.md`.

Available profiles for the guarded operator handoff:

```bash
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile budget        # OpenRouter DeepSeek V4 Flash
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile escalated     # OpenRouter DeepSeek V4 Pro
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile gateway       # Vercel AI Gateway DeepSeek V4 Flash 0731 (default), Pro 0813 structured-output fallback
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile gateway-pro   # Vercel AI Gateway DeepSeek V4 Pro 0813, no fallback
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile gateway-codex # Vercel AI Gateway OpenAI model
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile openai-direct # OpenAI Platform
```

Those commands are dry-run plans. The local CLI, MCP wrapper, request helper, and swarm intentionally reject model, Docker, and healthcheck mutation flags. Once a human has completed the attested transition, call AI-backed formats normally:

```bash
scripts/firecrawl-ops/firecrawl_cli.sh scrape https://example.com \
  --format summary --json --pretty

scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown --query "What is this document about?" \
  --pretty
```

The provider settings matter for summary, query, JSON extraction, and `/v2/extract`. Plain PDF markdown extraction uses the local PDF parser and does not call the LLM model.

### Playwright sidecar behavior

The `playwright-service` container is the engine behind the API's `playwright` scrape engine. Its `/scrape` route has one bounded deadline (the request `timeout`, or 15 s plus `wait_after_load` when omitted) and reports failures with distinct codes: `503 SCRAPE_ADMISSION_TIMEOUT` (queued or paced past the deadline, no browser context allocated), `504 SCRAPE_WORK_TIMEOUT` (deadline passed during navigation or reads), a retryable `503 TARGET_DNS_UNAVAILABLE` (the target host could not be resolved), and `503 SCRAPE_RESOURCE_LEAK` (a browser context could not be confirmed closed, so its page permit stays quarantined until a human operator restarts the sidecar). Targets that resolve to private or internal addresses, including IPv6 forms such as `[::7f00:1]`, return `200` with `pageStatusCode: 403`. The response includes the final landed `url`. Full table and limits: `apps/playwright-service-ts/README.md`. These changes take effect only after a human operator (Cayman, in a maintenance window) rebuilds the `playwright-service` image (`docker compose build playwright-service`) and recreates the service; agents must not rebuild or recreate the live :3002 stack.

## 3. Local API Quick Use

Prefer v2 endpoints for new local work:

```bash
curl -sS -X POST http://localhost:3002/v2/scrape \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com","formats":["markdown","links"]}'
```

PowerShell form:

```powershell
$body = @{
  url = "https://example.com"
  formats = @("markdown", "links")
} | ConvertTo-Json -Depth 10

Invoke-RestMethod -Uri "http://localhost:3002/v2/scrape" -Method Post -ContentType "application/json" -Body $body
```

Endpoint selection:
- One URL: `POST /v2/scrape`
- Search: `POST /v2/search`
- Discover URLs: `POST /v2/map`
- Crawl site: `POST /v2/crawl`, then poll `GET /v2/crawl/:id`
- Many URLs: `POST /v2/batch/scrape`, then poll status
- Local files: `POST /v2/parse`
- Structured extraction: `POST /v2/scrape` with JSON format, or `POST /v2/extract` with explicit schema

## 4. CLI And Agent Helpers

Use the upstream Firecrawl CLI through the local wrapper:

```bash
scripts/firecrawl-ops/firecrawl_cli.sh scrape https://example.com --format markdown,links --json --pretty
scripts/firecrawl-ops/firecrawl_cli.sh parse ./report.pdf --json --pretty
scripts/firecrawl-ops/firecrawl_cli.sh search "firecrawl docs" --limit 3 --json
scripts/firecrawl-ops/firecrawl_cli.sh scrape https://example.com --format markdown,links --json --pretty -o ./out/example.json
scripts/firecrawl-ops/firecrawl_cli.sh scrape https://example.com --format summary --json --pretty
```

From another codebase, use the installed skill copy:

```bash
~/.agents/skills/firecrawl-local-api/scripts/firecrawl_cli.sh parse ./report.pdf --json --pretty
```

Use the direct helper when an agent needs saved field artifacts or advanced PDF parser options:

```bash
scripts/firecrawl-ops/firecrawl_request.py scrape https://example.com \
  --formats markdown,links --pretty --out ./out/example.json \
  --save-fields ./out/example-fields --quiet --print-paths

scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown,html,images --pdf-mode auto --max-pages 25 \
  --out-dir ./out/firecrawl --save-fields ./out/report-fields --pretty --quiet
```

Use official Firecrawl SDKs in application code. The helper is for local agent runs from any codebase on this computer.

Swarm helpers are stdlib-only and can run from a clean system Python:

```bash
python3 scripts/firecrawl-ops/crawl_swarm.py \
  --seeds /path/to/seeds.txt --limit 25 --scrape-per-seed 10 --out /tmp/swarm-crawl.json

python3 scripts/firecrawl-ops/firecrawl_swarm_pipeline.py \
  --input /path/to/urls.txt --out /tmp/swarm-pipeline.json
```

`crawl_swarm.py` normalizes v2 `/map` link objects and, by default, does a capped
same-domain expansion pass from scraped page links, preferring profile/faculty
style URLs inside the cap. Use `--prefer-link-regex` to tune that preference or
`--no-expand-links` when you want only the direct `/map` results.
`firecrawl_swarm_pipeline.py` retries weak pages with broader scrape options.
It never changes model profiles; arrange any approved model transition through
the guarded operator handoff before starting a new run.

For local crawls, avoid `--wait` if it hangs; submit and poll:

```bash
ID=$(scripts/firecrawl-ops/firecrawl_cli.sh crawl https://example.com --limit 1 --pretty | jq -r '.data.jobId')
scripts/firecrawl-ops/firecrawl_cli.sh crawl "$ID" --status --pretty
```

## 5. PDF Parsing

Local PDF parsing does not spend Firecrawl cloud credits. `creditsUsed` in local responses is local accounting metadata. External OCR/layout providers can still have their own costs if configured.

Direct HTTP with parser knobs:

```bash
curl -sS -X POST http://localhost:3002/v2/parse \
  -F 'options={"formats":["markdown","html"],"parsers":[{"type":"pdf","mode":"auto","maxPages":25}]}' \
  -F "file=@./report.pdf"
```

Modes:
- `auto`: default; local Rust extraction for text PDFs, then configured OCR fallbacks, then `pdf-parse`
- `fast`: local text extraction only; avoids OCR-style work
- `ocr`: useful when the local Docling Fire PDF-compatible adapter, hosted Fire PDF, or MinerU-style services are configured

The fully local path is strongest for text PDFs. Tables, figures, scans, and complex multi-column layouts can still flatten into markdown.

Upstream PDF parser options beyond `mode` and `maxPages` are `pages` (per-page markdown in `document.pages`), `blocks` (typed layout blocks), `pageMarkers` (`<!-- page N -->` separators), and `refresh`. `pageMarkdown` was renamed to `pages`; the API still accepts it as a deprecated alias, so prefer `pages`. The local helper does not expose these, and a request for `pages`, `blocks`, or `pageMarkers` is forced through Fire PDF with no fallback, so with the local Docling adapter it fails explicitly because the adapter does not return those top-level fields (its per-page data is nested under `data.metadata.pdfOcr`). Raster image OCR (PNG, JPEG, and similar) is off unless `IMAGE_OCR_ENABLED` and `FIRE_PDF_BASE_URL` are both set, and compose does not pass `IMAGE_OCR_ENABLED`.

### Local Docling OCR adapter

This fork can run a local Fire PDF-compatible adapter backed by Docling Serve. It is local and does not spend Firecrawl cloud credits.

An agent may request these dry-run plans. A human operator performs any attested apply after reviewing its matching plan:

```bash
scripts/firecrawl-ops/firecrawl_operator_handoff.py \
  ocr-adapter --profile research-page-aware
scripts/firecrawl-ops/firecrawl_operator_handoff.py \
  ocr-lifecycle --action ensure
scripts/firecrawl-ops/local_firepdf_ocr.sh health
scripts/firecrawl-ops/local_firepdf_ocr.sh doctor
scripts/firecrawl-ops/local_firepdf_ocr.sh doctor --smoke-pdf ./report.pdf
```

For the corresponding local OCR routing change, use the same guarded handoff:

```bash
scripts/firecrawl-ops/firecrawl_operator_handoff.py \
  ocr-routing --mode local
```

Use OCR mode for scanned/image-only PDFs:

```bash
scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown,html --pdf-mode ocr --max-pages 10 --pretty
```

Operational notes:

- Docling Serve runs in OrbStack/Docker on `127.0.0.1:5001`.
- The guarded lifecycle pins the known-good Docling Serve CPU image by digest, fixes loopback bindings, and does not accept caller-provided image or runtime overrides.
- The local Fire PDF adapter runs on `127.0.0.1:31337`.
- Firecrawl's API container reaches the adapter with `FIRE_PDF_BASE_URL=http://host.docker.internal:31337`.
- `--pdf-mode fast` avoids OCR; `--pdf-mode auto` uses Firecrawl's normal PDF decision path; `--pdf-mode ocr` forces the local Docling adapter when configured.
- Mode choice is document-dependent. In a local 2026-05-23 stress test, a 40-page born-digital spec was much richer and faster in `fast`, while a 25-page encrypted slide-style market report benefited modestly from Docling OCR. Earlier scanned/image research tests succeeded through Docling OCR with `research-page-aware` page markers, but later paper batches exposed low-quality publisher-boilerplate cases. Use `fast` for dense born-digital text, `ocr` for scanned/image-only/slide-style PDFs, and benchmark unfamiliar document families.
- Named profiles live in `scripts/firecrawl-ops/pdf_ocr_profiles.json`. List them with `scripts/firecrawl-ops/local_firepdf_ocr.sh profiles`.
- Candidate profiles for a reviewed operator handoff: `default`, `research-page-aware`, `tables-accurate`, `tables-fast`, `scanned-english`, and `figure-enrichment-lab`. `qa-debug` is deliberately excluded from agent-facing and guarded lifecycle paths because it enables raw-document diagnostics.
- Request a profile plan with `scripts/firecrawl-ops/firecrawl_operator_handoff.py ocr-adapter --profile tables-accurate`; a human operator may apply the reviewed plan. The guarded lifecycle has fixed no-capture inputs.
- Raw Docling JSON capture is disabled in the guarded local lifecycle; do not use legacy capture or output flags from agent-facing paths.
- The adapter limits OCR concurrency with `LOCAL_FIREPDF_MAX_CONCURRENT_OCR` (default 2). Extra simultaneous calls return `SCRAPE_PDF_OCR_BACKPRESSURE` / HTTP 429 instead of overloading Docling.
- Docling timeouts return `SCRAPE_PDF_OCR_TIMEOUT` / HTTP 504. Raise `LOCAL_FIREPDF_TIMEOUT_SECONDS` or `LOCAL_FIREPDF_DOCLING_MAX_SYNC_WAIT` only after checking adapter and Docling logs.
- Low-quality OCR output with mostly empty pages or publisher/license boilerplate is rejected by default with `SCRAPE_PDF_LOW_QUALITY` / HTTP 422. Set `LOCAL_FIREPDF_FAIL_LOW_QUALITY=false` only when collecting diagnostics.
- OCR routing or lifecycle changes require an operator handoff. The legacy mutable aliases and caller-provided profile, capture, output, image, or runtime flags are intentionally unavailable to agents.
- Print the full tunable settings surface with `scripts/firecrawl-ops/local_firepdf_ocr.sh settings`.
- Quick OCR verification: `scripts/firecrawl-ops/local_firepdf_ocr.sh smoke ./report.pdf`.
- Repeatable PDF checks can use `scripts/firecrawl-ops/pdf_ocr_benchmark.py ./report.pdf --modes fast,auto,ocr --profiles default,research-page-aware,tables-accurate --max-pages 40 --out-dir /tmp/firecrawl-pdf-ocr-benchmark --strict`. The saved `summary.md` includes accept/reject/manual-review guidance plus a recommended mode/profile per PDF, and each case saves `fields/pages.jsonl`, `qa.json`, and `qa.md` when output is available.
- Successful local OCR responses expose stable `data.metadata.pdfOcr` fields: active profile, settings fingerprint, resolved Docling options, page-boundary source, compact per-page quality summaries, boilerplate families/scores, table/figure JSON signals, and low-quality gate settings. OCR-mode FirePDF cache is bypassed when `FIRE_PDF_BASE_URL` points at a local adapter host (`localhost`, `127.0.0.1`, `[::1]`, `host.docker.internal`), so profile/env changes cannot reuse stale OCR output.
- Direct adapter tests may include a `docling_options` object in `POST /ocr`; Firecrawl API calls use the adapter container env.
- A human operator may plan a controlled shutdown with `scripts/firecrawl-ops/firecrawl_operator_handoff.py ocr-lifecycle --action stop`.

## 6. Cross-Agent Tooling

Keep these layers separate:

1. Firecrawl local runtime: OrbStack on macOS or Docker Desktop on Windows, with Docker Compose and API at `http://localhost:3002`.
2. Reusable tool interfaces: direct HTTP API, `firecrawl_cli.sh`, `firecrawl_request.py`, and `firecrawl_mcp.sh`.
3. Agent adapters: `.cursor/mcp.json`, `.agents/skills/` (Cursor reads the synced copy at `~/.cursor/skills`), or any MCP-capable client config.
4. Agent model runtime: Cursor Composer, Codex, Claude, or another model.

For MCP-capable agents:

```bash
scripts/firecrawl-ops/firecrawl_mcp.sh
```

Cursor is one optional adapter. Cursor SDK code does not load project settings by default; pass `mcpServers` inline or use `local: { cwd: process.cwd(), settingSources: ["project"] }`. Cursor cloud agents cannot reach a workstation's `localhost:3002` without a separately reviewed reachable endpoint.

Firecrawl's own AI-backed formats still use `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and `MODEL_NAME`. Do not treat Cursor Composer as Firecrawl's internal model provider unless Cursor publishes an OpenAI-compatible endpoint.

## 7. Skill Sync

After editing repo skills or local-agent docs:

```bash
scripts/firecrawl-ops/sync_agent_skills.sh
```

It copies `firecrawl-ops` and `firecrawl-local-api` into `~/.agents/skills` and symlinks them into `~/.codex/skills`, `~/.claude/skills`, and `~/.cursor/skills`.

Enable advisory git hook reminders per clone:

```bash
scripts/firecrawl-ops/install_git_hooks.sh
```

## 8. Upstream Sync

Keep fork-owned ops assets in `.agents/`, `docs/firecrawl-ops/`, `scripts/firecrawl-ops/`, `LOCAL_DEVELOPMENT_GUIDE.md`, and `AGENTS.md`. Sync upstream on a branch:

```bash
scripts/firecrawl-ops/sync_upstream_main.sh
```

Prefer upstream for product/API/SDK/security files. Prefer this fork for local ops, skills, model-routing docs, and self-hosted workflow docs.

### Local proof instead of CI

Hosted GitHub Actions are disabled on this fork, so a green PR does not mean anything was run. Run the relevant checks locally before review and list them in the PR body: `pnpm build` (tsc typecheck) and `pnpm knip` in `apps/api`, `pnpm harness vitest run <pattern>` for the touched snips, `npx tsc --noEmit -p .` and `pnpm test` in `apps/playwright-service-ts`, and `python3 -m unittest discover -s scripts/firecrawl-ops/tests` for ops-layer changes. The `scripts/firecrawl-ops/cre_collector` suites (`npm test` and `python3 -m pytest tests/ -q`, run from that directory) must run only from a separate `git clone --no-hardlinks`, never a worktree, because their lock lookup resolves to the live checkout's `out/daily/.cre.lock`.

### Post-sync API testing (Vitest)

Upstream migrated `apps/api` from Jest to Vitest. Run snips through the harness:

```bash
cd apps/api
pnpm harness vitest run src/__tests__/snips/v2/scrape.test.ts
pnpm harness pnpm test:snips
```

### Optional FoundationDB queue backend

Upstream added an experimental NuQ backend (`NUQ_BACKEND=fdb` plus the `foundationdb` compose service). The self-hosted default remains Postgres (`nuq-postgres`); leave `NUQ_BACKEND` unset unless you are explicitly testing FDB. When using FDB, start `foundationdb` and `foundationdb-init` before the API and confirm the shared `fdb.cluster` file is present. Docker builds install the FDB client library; bare-metal `pnpm install` in `apps/api` only needs it when building the `foundationdb` native module.
