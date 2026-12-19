# AGENTIC-2278 Compatibility Contract Finder

Date: 2026-08-14
Reviewer scope: static adversarial finder pass over the uncommitted
`feat/agentic-2278-tooling-compatibility` worktree, compared with `origin/main`.
No product, runtime, Docker, `.env`, CRE, or Linear mutation was made.

## Primary sources checked

- Live [AGENTIC-2278](https://linear.app/agenticassets/issue/AGENTIC-2278/pin-and-diagnose-local-firecrawl-cli-and-mcp-compatibility): exact normal
  pins, observable package resolution, a visibly labelled human-only upgrade
  probe with recorded versions, body-free bounded diagnostics, and no mutable
  ops action.
- `tasks/2026-08-14-local-firecrawl-agent-capability-goal/phase-1/compat-design-report.md:15-40,67-85`:
  `@latest` must be a doctor upgrade probe rather than a wrapper route; every
  upgrade result must record both versions; the doctor has a strict 45-second
  overall deadline.
- The actual working-tree implementation and tests. Static checks passed:
  `python3 -m unittest -v` for the three focused suites (22 passed, 1
  intentionally skipped), `bash -n` for both wrappers, static doctor JSON, and
  `git diff --check`. Those checks do not cover the negative cases below.

## Findings

### P1 - A normal doctor pass can claim a pin is compatible after resolving a different version

- **Location:** `scripts/firecrawl-ops/firecrawl_compatibility_doctor.py:258-290`,
  `:340-344`, and `:449-457`; manifest pins at
  `scripts/firecrawl-ops/firecrawl_tooling_compatibility.json:6-7,25-26`.
- **Failure scenario:** A bad cache, registry response, wrapper regression, or
  substituted executable prints CLI `9.9.9` while the normal manifest says
  `firecrawl-cli@1.20.0`, then returns a syntactically valid map response. The
  doctor returns `status: pass` with `spec: firecrawl-cli@1.20.0` and
  `resolved_version: 9.9.9`; the MCP path likewise accepts any semantic
  `serverInfo.version`. A later reviewer can mistake that result for proof of
  the manifest pin and promote or retain the wrong package.
- **Primary evidence:** The CLI path extracts a version but never compares it
  to the normal manifest version before returning pass. The MCP transcript only
  checks that `serverInfo.version` is semver. A fixture-only direct invocation
  produced a passing CLI result with `resolved_version: '9.9.9'` and a passing
  MCP transcript with `resolved_version: '9.9.9'`; existing tests cover only
  matching versions at `test_firecrawl_compatibility_doctor.py:122-144,179-215`.
- **Required correction:** In normal mode, fail `package_resolution` when the
  observed CLI or MCP version differs from its manifest `version`; add separate
  mismatch tests. Keep `@latest` probe results versioned but do not compare them
  to a fixed normal pin.

### P1 - The wrappers still expose an unacknowledged `@latest` path outside the version-recording doctor

- **Location:** `scripts/firecrawl-ops/firecrawl_cli.sh:22-26,113-129` and
  `scripts/firecrawl-ops/firecrawl_mcp.sh:22-33`; exercised intentionally by
  `scripts/firecrawl-ops/tests/test_firecrawl_cli_wrapper.py:146-163` and
  `scripts/firecrawl-ops/tests/test_firecrawl_mcp_wrapper.py:146-163`.
- **Failure scenario:** An automated agent exports
  `FIRECRAWL_HUMAN_UPGRADE_PROBE=1` and the relevant package variable set to
  `@latest`, then calls either wrapper directly. It downloads/runs `@latest`
  after only a stderr label: it does not require the doctor's explicit
  `--upgrade-probe --acknowledge-human-upgrade-probe` route, emit the doctor
  result, record both resolved versions, or leave a body-free evidence object.
  That recreates precisely the default-drift route the design says to remove.
- **Primary evidence:** The design requires wrappers to reject tags/ranges
  including `@latest` and point to `doctor --upgrade-probe` at
  `compat-design-report.md:20-25`; it separately requires each upgrade result
  to record CLI and MCP versions at `:15-18`. The wrapper exception merely
  validates the tag and executes `npx`; the focused tests assert that this
  bypass succeeds.
- **Required correction:** Reject `@latest` in both wrappers regardless of
  environment. Reserve it for the doctor subcommand, which already requires
  explicit acknowledgement and emits the two version observations. If a
  wrapper exception must remain, make it delegate to that doctor flow and
  return its structured result instead of launching a general command.

### P2 - The advertised 45-second overall deadline excludes cleanup waits

- **Location:** `scripts/firecrawl-ops/firecrawl_compatibility_doctor.py:30`,
  `:374-385`, `:447-448`, and `:479-484`.
- **Failure scenario:** The MCP probe reaches the 45-second deadline while its
  process ignores `SIGTERM`. The `finally` handler can then wait five seconds
  after terminate and another five after kill, neither derived from the
  deadline. The command may take about 55 seconds, contradicting the strict
  45-second contract and delaying an agent workflow beyond its declared bound.
- **Primary evidence:** The design expressly requires a strict 45-second
  *overall* deadline at `compat-design-report.md:27-33`. The read/probe stages
  use `_bounded_timeout(deadline, ...)`, but `_terminate_process` uses two
  independent `PROCESS_EXIT_TIMEOUT_SECONDS` waits and is unconditionally
  called after the deadline-bearing probe.
- **Required correction:** Include termination/reaping within the absolute
  deadline, using remaining time for each wait and a nonblocking reap after a
  forced kill. Add a fake-process test that reaches the deadline and proves the
  cleanup path cannot extend it.

## Explicitly refuted candidate concerns

- The skill-bundle `scripts` links already target the whole canonical
  `scripts/firecrawl-ops` directory and `sync_agent_skills.sh` uses
  `rsync -aL`; the new doctor and manifest are therefore included in an
  installed standalone copy. No extra per-file skill symlink is needed.
- The doctor itself does not invoke profile setters, Compose, Docker, root
  `.env` writes, or CRE code. Existing CLI profile behavior predates this diff
  and is outside AGENTIC-2278's doctor path.
- The normal wrapper defaults are correctly manifest-derived and the MCP
  wrapper's `NPM_CONFIG_LOGLEVEL=error` preserves wrapper-owned stdout for the
  JSONL server.

## Finder conclusion

Three falsifiable contract findings require an independent skeptic verdict
before edits. No runtime-health claim is made: the opt-in host doctor and MCP
smoke were not run in this review.
