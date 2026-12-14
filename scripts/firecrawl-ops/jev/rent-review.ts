import { type createJev, rentLanguage } from "./index.js";
import { maxExcerptChars, maxReviewRows } from "./limits.generated.js";

// Keep existing collector leaseRateText fields entirely local. Even an explicit
// period is only a textual observation, never permission to annualize a rate.
function reviewField(value: unknown) {
  if (typeof value !== "string" || !value.trim() || value.length > maxExcerptChars) {
    return { ok: false, reason: "invalid_input" };
  }
  const text = value.trim().replace(/^\*\*(.+?)\*\*( USD)?$/i, "$1$2");
  const quote = text.match(/^\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s*-\s*\$?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?))?(?:\s*\/?\s*(?:RSF|SF))?(\s*\/\s*(?:mo|month|yr|year)|\s*\((?:annual|monthly)\))?(?:\s*\(([a-z ,]+)\))?(?:\s+USD)?$/i);
  const basis = quote?.[4]?.split(",").every(term =>
    /^(?:NNN|net|modified gross|gross|full service)$/i.test(term.trim()));
  if (!quote || basis === false) return { ok: true, route: "local", review: "unparsed_field" };
  return {
    ok: true, route: "local", review: "numeric_quote",
    explicitPeriod: Boolean(quote[3]),
  };
}

/** Post-collection advice only. The input index stays local, as do all rate fields. */
export async function reviewRents(input: unknown, run?: ReturnType<typeof createJev>) {
  if (!Array.isArray(input) || !input.length || input.length > maxReviewRows) {
    return { ok: false, reason: "invalid_batch" };
  }
  const results = [];
  const seen = new Map<string, number>();
  for (const [index, item] of input.entries()) {
    try {
      if (!item || typeof item !== "object" || Array.isArray(item) || Object.keys(item).length !== 1) throw new TypeError();
      if (Object.hasOwn(item, "leaseRateText")) {
        results.push({ index, ...reviewField(item.leaseRateText) });
        continue;
      }
      if (!Object.hasOwn(item, "approvedExcerpt")) throw new TypeError();
      const projected = rentLanguage.project(item);
      const duplicateOf = seen.get(projected.approvedExcerpt);
      if (duplicateOf !== undefined) {
        results.push({ index, ok: results[duplicateOf].ok, duplicateOf });
        continue;
      }
      seen.set(projected.approvedExcerpt, index);
      const result = run ? await run(rentLanguage, projected) : { ok: true };
      results.push({ index, route: "jev", ...result });
    } catch {
      results.push({ index, ok: false, reason: "invalid_input" });
    }
  }
  return { ok: results.every(row => row.ok), dryRun: !run, uniqueExcerpts: seen.size, results };
}
