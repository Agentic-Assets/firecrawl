import { NativeEvidenceTerminalError } from "./source-evidence/terminal-error.js";

// These codes cross the process boundary to the guarded checkpoint coordinator.
export const SETTLED_PROVIDER_STOP_EXIT = 104;
export const PROVIDER_CLEANUP_UNKNOWN_EXIT = 105;

export class ProviderDeferred extends Error {}
export class ProviderCleanupUnknown extends NativeEvidenceTerminalError {}

export function providerOutcome(error: unknown) {
  const seen = new Set<Error>();
  while (error instanceof Error && !seen.has(error)) {
    if (error instanceof ProviderCleanupUnknown || error instanceof ProviderDeferred) return error;
    seen.add(error);
    error = error.cause;
  }
  return null;
}

/** Only an explicit access wall can stop the feed. A 200 "not found" page is local to a listing. */
export function isProviderAccessWall(body: string): boolean {
  return /<title\b[^>]*>\s*(?:access denied|forbidden|captcha|just a moment|attention required)\b/i.test(body)
    || /(?:verify you are human|checking your browser|cf-chl-|captcha challenge)/i.test(body.slice(0, 12_000));
}
