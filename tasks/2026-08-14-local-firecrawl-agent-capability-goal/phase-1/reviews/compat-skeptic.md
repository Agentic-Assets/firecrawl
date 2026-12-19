# AGENTIC-2278 Compatibility Skeptic Review

Date: 2026-08-14

## Scope and method

This independent skeptic pass reviewed the uncommitted
`/private/tmp/firecrawl-tooling-compatibility` implementation against live
[AGENTIC-2278](https://linear.app/agenticassets/issue/AGENTIC-2278/pin-and-diagnose-local-firecrawl-cli-and-mcp-compatibility),
the active goal, and the finder report. It tried to disprove each candidate
against the implementation, its fixture tests, the checked-in compatibility
design, the cached pinned `firecrawl-cli@1.20.0` package, and CPython's
redirect handler. No runtime, Docker, `.env`, CRE, source, or Linear change was
made. The focused static suite passed 22 tests with one opt-in MCP smoke
skipped; that result does not exercise the failures below.

## Verdicts

### 1. Normal doctor accepts a pin-version mismatch

**Verdict: CONFIRMED**

**Attempted refutation:** The result records both the manifest spec and the
resolved version, so a reader could notice a mismatch. That is insufficient:
the doctor returns `status: pass`, while the design's fail-closed rule says a
normal pin is retained only after complete evidence and requires exact
package/version observations.

**Primary evidence:** `run_cli_probe` extracts a version but never compares it
to `normal.cli.version` before returning pass
(`/private/tmp/firecrawl-tooling-compatibility/scripts/firecrawl-ops/firecrawl_compatibility_doctor.py:258-291`).
`validate_mcp_transcript` accepts any semantic `serverInfo.version`
(`:340-344`). A direct fixture run returned a passing normal result with
`spec: firecrawl-cli@1.20.0` and `resolved_version: 9.9.9`. The design calls
the normal versions pins and requires exact package/version observations
(`tasks/2026-08-14-local-firecrawl-agent-capability-goal/phase-1/compat-design-report.md:8-18,77-83`).

**Narrow remediation:** In normal mode, compare the CLI and MCP observed
versions to their respective manifest `version` fields and fail
`package_resolution` on either mismatch. Keep upgrade-probe versions recorded
but not fixed-pin compared. Add one mismatch fixture for each tool.

### 2. `FIRECRAWL_HUMAN_UPGRADE_PROBE=1` is a direct `@latest` bypass

**Verdict: CONFIRMED**

**Attempted refutation:** The stderr label says `HUMAN-ONLY`, and the doctor's
own upgrade path requires `--run --upgrade-probe
--acknowledge-human-upgrade-probe`. Neither applies to a direct wrapper call:
any caller can set the environment marker and invoke an arbitrary command
through `npx ...@latest`.

**Primary evidence:** Both wrappers accept the marker, validate `@latest`, and
then `exec npx` (`firecrawl_cli.sh:14-29,114-129` and
`firecrawl_mcp.sh:14-33`). Their tests explicitly assert that direct bypass
works (`test_firecrawl_cli_wrapper.py:146-163` and
`test_firecrawl_mcp_wrapper.py:146-163`). The approved design says wrappers
must reject `@latest` and point users to the doctor, because an upgrade probe
cannot feed a wrapper route (`compat-design-report.md:15-24`).

**Narrow remediation:** Reject `@latest` in both general wrappers regardless
of environment. Make the acknowledged doctor upgrade-probe the sole execution
surface for it, with its structured result recording both observed versions;
do not add a second wrapper escape hatch.

### 3. MCP cleanup can exceed the claimed 45-second deadline

**Verdict: CONFIRMED**

**Attempted refutation:** Probe I/O is deadline-aware, but the unconditional
`finally` cleanup runs after that deadline and waits independently. A child
that ignores termination therefore extends the caller-visible runtime.

**Primary evidence:** `doctor_result` creates one 45-second deadline
(`firecrawl_compatibility_doctor.py:478-484`), but `_terminate_process` waits
up to five seconds after `terminate()` and another five seconds after `kill()`
without receiving or consulting that deadline (`:374-385,447-448`). The design
requires process termination and kill within a strict 45-second overall bound
(`compat-design-report.md:27-39`).

**Narrow remediation:** Pass the absolute deadline into cleanup and cap every
wait to remaining time. After that time, issue a nonblocking forced kill/reap
without extending the command's reported deadline. Add a fake process that
ignores termination and proves total elapsed time remains bounded.

### 4. CLI map assertion assumes the wrong JSON envelope

**Verdict: CONFIRMED**

**Attempted refutation:** The implementation's fixture does return top-level
`links`, but that is a test-only shape, not the pinned upstream CLI's output.

**Primary evidence:** The doctor requires top-level `payload.links`
(`firecrawl_compatibility_doctor.py:281-283`) and its positive fixture encodes
that shape (`test_firecrawl_compatibility_doctor.py:122-144`). The cached
`firecrawl-cli@1.20.0` primary source instead builds
`{success: true, data: {links: ...}}` and serializes that exact envelope for
`map --json` (`/Users/caymanseagraves/.npm/_npx/163f850e229e6fc0/node_modules/firecrawl-cli/dist/commands/map.js:39-50,71-91`). A healthy host using the declared pin would be falsely diagnosed as
`cli_contract` failure.

**Narrow remediation:** Validate `success is true` and `data.links` is a list;
update the manifest's declared expected fields and fixtures to the upstream
envelope, including a negative missing-`data.links` case.

### 5. API preflight can follow a redirect off loopback

**Verdict: CONFIRMED**

**Attempted refutation:** Initial URL validation correctly restricts the input
to loopback port 3002, but it does not constrain redirect targets after the
request begins.

**Primary evidence:** `validate_loopback_api_url` runs before `urlopen`, while
`preflight_api` calls `urlopen` with its default redirect behavior
(`firecrawl_compatibility_doctor.py:164-193,478-482`). CPython's default
`HTTPRedirectHandler.http_error_302` accepts redirects to `http`, `https`, or
`ftp`, builds the new URL, and opens it
(`/opt/homebrew/Cellar/python@3.14/3.14.5/Frameworks/Python.framework/Versions/3.14/lib/python3.14/urllib/request.py:660-712`). Thus a loopback service that returns an external Location can cause the
doctor's health preflight to contact a non-loopback endpoint.

**Narrow remediation:** Use a redirect handler that rejects every redirect, or
validate each redirect target with the same loopback URL policy before opening
it. Add a local fixture server whose redirect points off loopback and assert
`api` failure without following it.

## Conclusion

All three finder candidates and both requested additional protocol checks are
confirmed. Fix only these five narrow defects before accepting a healthy-host
doctor result as compatibility proof. The normal exact-version override policy
itself remains in scope and was not challenged here.
