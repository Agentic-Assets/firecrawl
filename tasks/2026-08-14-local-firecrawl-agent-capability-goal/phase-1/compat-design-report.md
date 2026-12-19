# AGENTIC-2278 Compatibility Design

Date: 2026-08-14. Scope is design only: no wrapper, runtime, `.env`, Docker,
CRE, or Linear mutation was made.

## Recommendation

Add one canonical JSON manifest at
`scripts/firecrawl-ops/firecrawl_tooling_compatibility.json`, and one opt-in,
stdlib-only `scripts/firecrawl-ops/firecrawl_compatibility_doctor.py`. The
normal manifest pins `firecrawl-cli@1.20.0` and `firecrawl-mcp@3.24.0`: these
are the versions proved in the 2026-08-13 local validation, not a claim about
today's npm `latest`. Its schema should contain only `schema_version`, each
package's name, exact semver, canonical `spec`, validation date, and the
bounded probe contract. A distinct `upgrade_probe` section may name `@latest`,
must say `HUMAN-ONLY`, and cannot feed a wrapper default. Each upgrade result
records its resolved CLI `--version` and MCP `serverInfo.version`; only a
successful, reviewed result may update the normal pins.

Both wrappers read the manifest when their package override is unset. Keep
explicit overrides only for exact `name@x.y.z` specs; reject tags/ranges,
including `@latest`, with an actionable message pointing to
`doctor --upgrade-probe`. This prevents an agent from silently recreating the
old drift. Set `NPM_CONFIG_LOGLEVEL=error` in the MCP wrapper too, but do not
add profile, Compose, healthcheck, or `.env` behavior to either normal path.

The doctor defaults to static-manifest validation. `--run` additionally accepts
only the loopback local URL, uses one `map https://example.com --limit 1
--json` CLI probe, captures child output in memory, and emits a small JSON
result with status, spec, elapsed time, and an empty body-retention count. It
never writes a response artifact or echoes child stdout/stderr. A strict
45-second overall deadline, substage deadlines, process termination/kill, and
closed pipes make it bounded. Map is preferable to scrape because an empty link
list is valid and no page body is required. MCP uses newline-delimited
JSON-RPC: initialize, `notifications/initialized`, then `tools/list`; every
nonempty stdout line must parse as JSON-RPC, response IDs must match, and the
inventory must include `firecrawl_scrape` plus one of map/search/crawl. All
diagnostics use enumerated codes (`package_resolution`, `api`, `cli_contract`,
`protocol`, `inventory`, `timeout`) and never values from stdout, stderr, or
the API key.

To preserve standalone installed skills while retaining one source of truth,
the two skill-bundle copies of the manifest and doctor should be tracked
relative symlinks to the root canonical files. `sync_agent_skills.sh` already
uses `rsync -aL`, so installed copies are self-contained without duplicated
checked-in manifest contents. The doctor/pilot must report a skipped existing
non-symlink destination as a deployment gate, not use `--force`.

## Anchors and Evidence

- `scripts/firecrawl-ops/firecrawl_cli.sh:5-11,109` and
  `scripts/firecrawl-ops/firecrawl_mcp.sh:4-11` currently select
  `@latest`; the existing wrapper model-profile path at CLI lines 64-107 must
  remain outside this issue's doctor.
- Existing mock-`npx` tests directly prove argv/default/override behavior at
  `scripts/firecrawl-ops/tests/test_firecrawl_cli_wrapper.py:81-131` and
  `scripts/firecrawl-ops/tests/test_firecrawl_mcp_wrapper.py:81-129`.
- The current MCP test already uses JSONL framing at
  `scripts/firecrawl-ops/tests/test_firecrawl_mcp_wrapper.py:132-211`.
- The last host validation resolved CLI 1.20.0, validated map without assuming
  links, and observed MCP 3.24.0 JSONL with 26 tools:
  `tasks/2026-08-13-local-firecrawl-rebuild-validation/cli-mcp-validation-report.md:38-50,66-72`.
- `sync_agent_skills.sh --dry-run` was read-only. It would skip existing
  non-symlink `~/.claude/skills/{firecrawl-ops,firecrawl-local-api}` paths;
  that is an installed-skill rollout gate, not permission to overwrite them.

## Required Tests and Decision Rule

1. Static tests load the manifest, reject `latest`/ranges, and prove unset
   wrapper defaults equal its exact specs; preserve exact-version override and
   API-URL precedence tests. Fake `npx`, Docker, profile scripts, and
   filesystem writes prove doctor `--run` invokes none of the forbidden paths.
2. Doctor fixture tests cover package-resolution, unreachable local API,
   malformed/missing CLI JSON, JSONL contamination or mismatched MCP ID, and
   missing required tool inventory. Assert JSON-only, redacted, body-free
   results and timeout cleanup in every failure case.
3. Healthy-host opt-in runs only after the bounded health preflight succeeds.
   It records the manifest digest, exact package/version observations, CLI map
   status, MCP protocol/inventory verdict, and zero persisted body bytes.
   `sync_agent_skills.sh --dry-run` is a separate installed-skill pilot.

The decision rule is fail closed: retain the prior normal pins on any failed or
incomplete doctor result. Do not test `crawl --wait`, AI formats, browser,
agent, OCR, or CRE flows here; the direct helper remains the bounded crawl
interface.

## Confirmed and Refuted Findings

**Confirmed:** `@latest` is the current normal default; the old docs show
per-command CLI flag drift; the historical MCP Content-Length failure was a
test framing defect, not wrapper failure. The live AGENTIC-2278 requirements
match this narrow manifest-and-doctor design.

**Refuted/deferred:** no parallel client, daemon, scheduler, service restart,
root `.env` rewrite, package installation at design time, or CRE change is
needed. A generic CLI capability matrix, automatic upgrade, or a raw-output
diagnostic would expand scope and weaken the agent-safety contract.
