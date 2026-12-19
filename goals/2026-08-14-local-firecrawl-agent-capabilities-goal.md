# Codex Goal - Local Firecrawl Agent Capabilities

## Goal

Deliver and forward-test a small, dependable local Firecrawl interface for agents across AGENTIC-2277 through AGENTIC-2284 under AGENTIC-2253. The end state is evidence-backed capability discovery, pinned CLI/MCP interoperability, bounded recipes, protected model/OCR operations, and redacted handoffs. Stay local-first, reuse upstream API/SDK/CLI/MCP and existing wrappers, and preserve the governed commercial-real-estate collector and data flows.

## Boundaries

Work in order: 2277 preflight; 2278 pins/doctor; 2279 interface ladder/pilots; 2280 operator model/OCR handoff; 2281 receipts. Start 2282 only after a merged structured-output fallback and named consumer. Treat 2283 sandbox and 2284 ingress as founder-reviewed decision packets, not build authority. Do not add a parallel client, daemon, scheduler, telemetry/database service, remote runner, tunnel, cloud access, or automatic escalation. Do not change CRE collectors/adapters/SQL, EQUIRE, Supabase/Postgres, launchd, OM-fact flows, or root `.env` without separately authorized operator action. Never push or merge `main`; preserve unrelated work and do not claim stale host health.

## Iteration Policy

Before each issue, read its live Linear record, repo instructions, branch state, and existing implementation. Use subagents in every phase: independent reconnaissance/design, narrow implementation, adversarial review, and separate verification. The primary agent owns integration; every subagent saves a concise task-specific Markdown report. Work one issue or coupled pair at a time, fix confirmed findings, and retain refuted findings with evidence. Use `firecrawl-ops`, `firecrawl-local-api`, and `cli-for-agents`; official SDKs for application code; and the existing helper only for bounded automation. For Python use `ruff`, `pytest-patterns`, `pytest-coverage`, and testing guidance; use `branch-closeout`, `adversarial-pr-review`, Linear CLI/plugin, Git/GitHub CLI, and bounded OrbStack/Docker Compose checks. Use `codex-security:threat-model` only after the 2283/2284 founder gate. Never use fast-tier models.

## Verification

Prove acceptance criteria at the smallest effective surface: schema/negative fixtures (2277); exact-version wrapper and JSONL protocol tests (2278); bounded public/synthetic scrape, map, crawl-poll, and PDF pilots (2279); byte-identical `.env`, no-Docker rejection tests, and a queue-aware operator canary (2280); secret-injection and terminal receipt tests (2281). Run Ruff, `py_compile`, focused tests, and API snips/harness when API code changes. Host tests begin with time-bounded health preflight, use strict limits and body-free artifacts, and stop before POST if prerequisites fail. AI/OCR tests require an authorized configured host and distinguish readiness from valid output. Recheck `git diff --check`, SHA, PR review, Linear state, and reports before claiming completion.

## Deliverables

For each issue, deliver a narrow branch commit, verification log, subagent/reviewer reports, body-free artifacts, and a Linear evidence comment with branch, SHA, checks, rollback/deferred gate, without changing routing, labels, assignee, or Done state. Update interface/operator docs beside existing ops tools. For 2282-2284, deliver only a conditional design, threat model, or go/no-go record until stated prerequisites and founder approvals are evidenced. Close verified branches with separate closeout and forward-queue artifacts; use draft PRs unless review-ready.

## Blocked Stop Condition

Stop and report missing evidence if preflight is unhealthy/stale, bounded tests cannot run, compatibility fails, provider capability is unavailable, queue state is active/unknown, a fixture is unauthorized, a finding lacks a safe fix, or a founder gate is absent. Do not turn a blocked decision into a runtime change. Budget exhaustion requires a status summary, reports, and next safe decision, never a completion claim.
