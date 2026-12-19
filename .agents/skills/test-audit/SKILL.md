---
name: test-audit
description: "Writing/changing/reviewing/sweeping tests: reject duplicate or implementation-coupled proof; remove test-only production seams."
---

# Test Audit

- Review-only: report findings. With edit authority, remove low-value tests by owner, not by quota.
- Whole-subsystem campaign: read [CAMPAIGN.md](CAMPAIGN.md) first.

## Authoring gate

A new function alone needs no new test. Name a credible failure existing coverage misses. Extend an existing test first. Skip runtime assertions that only repeat a type guarantee.

If a helper passes with a broken caller, test the caller. If a test needs many internal mocks, try the next public interface or reconsider the design before adding scaffolding. Avoid test-only exports, flags, wrappers and injection hooks.

- Follow this repository's testing guidance in its root and subsystem `AGENTS.md` files.
- Regressions must fail pre-fix for intended reason, pass after repair; report
  unavailable baseline proof.
- If a refactor breaks a test, check for a real behavior change first. If the contract still holds, fix the test rather than preserving the old implementation.

## Junk patterns

Reject assertions that copy the subject, mocks or fixtures that supply the result, implementation coupling, duplicate proof and test-only seams. Check names and negative controls against the intended behavior. For audits use the [full checklist](references/audit.md#junk-patterns).

## Retention bar

- Keep independent API, SDK, protocol, config, migration, storage, security,
  platform, default, prompt-byte, generated-language, package, release,
  architecture, observable-ordering contracts. Static/slow ≠ disposable.
- Source inspection must survive identifier-only refactors and guard independent
  user-facing contract.
- Baseline failures may be bugs to repair, not tests to delete.

## Audit and validation

- Before audit edit: read [candidate evidence and workflow](references/audit.md#candidate-evidence);
  inspect full owners/callers/history; record remaining proof before deletion.
- Delete obsolete production seams with their tests.
- Follow the proof commands in this repository's `AGENTS.md`; never edit a checkout
  while its test run is active; run owner/sibling proof and changed checks.
- For publication, follow this repository's local review and PR rules in `AGENTS.md`.
- Report causes, retained contracts, proof/cost, production versus test LOC,
  follow-ups. Commit/push/land only with task authority.
