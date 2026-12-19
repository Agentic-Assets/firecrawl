import type { DaumInventoryRow, DaumStableInventory, DaumStableInventoryPass } from "../../types.js";
import { canonicalDaumPropertyUrl, daumListingId, daumPageUrl, daumTenure } from "./daum-identity.js";

function requireStable(value: unknown): asserts value {
  if (!value) throw new Error("DAUM stable-card inventory witnesses are incomplete");
}

const exactKeys = (value: object, expected: string[]) =>
  Object.keys(value).sort().join("\n") === expected.sort().join("\n");
const cardKeys = ["url", "title", "tenure", "tenureText", "city", "state", "postalCode", "sizeText",
  "spaceCount", "assetType", "salePriceText", "leaseRateText", "brokerNames", "imageUrl", "latitude", "longitude"];
const signature = (row: DaumInventoryRow) => JSON.stringify(cardKeys.map(key => row[key as keyof DaumInventoryRow]));

/** A duplicate inventory can prove exact positive cards, never its advertised universe. */
export function daumStableInventory(
  observations: readonly unknown[], context: { generationId: string; generationStartedAt: string }, observedAt: string,
): {
  total: number; observedAt: string; rows: DaumInventoryRow[]; lifecycleExact: false;
  reportedTotals: number[]; passes: DaumStableInventoryPass[]; stableInventory: DaumStableInventory;
} | null {
  try {
    requireStable(observations.length === 3);
    const end = Date.parse(observedAt);
    let clock = Date.parse(context.generationStartedAt);
    requireStable(Number.isFinite(clock) && Number.isFinite(end) && clock <= end);
    const passes: DaumStableInventoryPass[] = [], cohorts: Map<string, DaumInventoryRow[]>[] = [];
    const union = new Set<string>(), identities = new Map<string, string>();
    let total = 0;
    for (const [offset, raw] of observations.entries()) {
      const pass = raw as Record<string, any>;
      requireStable(pass && exactKeys(pass, ["schema", "sourceKey", "generationId", "generationStartedAt",
        "pass", "wholeSourceCoverage", "duplicate", "pages"]));
      requireStable(pass.schema === "daum-rejected-duplicate-inventory-pass-v2"
        && pass.sourceKey === "daum-commercial" && pass.generationId === context.generationId
        && pass.generationStartedAt === context.generationStartedAt && pass.pass === offset + 1
        && pass.wholeSourceCoverage === false && Array.isArray(pass.pages) && pass.pages.length > 0);
      const advertised = pass.pages[0].reportedTotal;
      requireStable(Number.isSafeInteger(advertised) && advertised >= 100 && (!total || advertised === total));
      total = advertised;
      requireStable(pass.pages.length === Math.ceil(total / 90));
      const members = new Map<string, DaumInventoryRow[]>(), positions = new Map<string, { page: number; row: number }>();
      let duplicate: { url: string; first: { page: number; row: number }; repeat: { page: number; row: number } } | undefined;
      for (const [pageIndex, page] of pass.pages.entries()) {
        requireStable(page && exactKeys(page, ["page", "endpoint", "method", "observedAt", "responseTextSha256",
          "reportedTotal", "reportedPages", "members", "inventory"]));
        requireStable(page.page === pageIndex + 1 && page.endpoint === daumPageUrl(pageIndex + 1)
          && page.method === "POST" && page.reportedTotal === total && page.reportedPages === pass.pages.length
          && typeof page.responseTextSha256 === "string" && /^[a-f0-9]{64}$/.test(page.responseTextSha256));
        const at = Date.parse(page.observedAt);
        requireStable(typeof page.observedAt === "string" && Number.isFinite(at) && clock <= at && at <= end);
        clock = at;
        const count = Math.min(90, total - pageIndex * 90);
        requireStable(Array.isArray(page.members) && Array.isArray(page.inventory)
          && page.members.length === count && page.inventory.length === count);
        const pageUrls = new Set<string>();
        for (const [rowIndex, card] of (page.inventory as DaumInventoryRow[]).entries()) {
          requireStable(card && exactKeys(card, [...cardKeys]) && canonicalDaumPropertyUrl(card.url) === card.url
            && typeof card.title === "string" && card.title.trim() && card.tenure === daumTenure(card.tenureText));
          requireStable(["tenureText", "city", "state", "postalCode", "sizeText", "assetType", "salePriceText",
            "leaseRateText", "imageUrl"].every(key => card[key as keyof DaumInventoryRow] === null
              || typeof card[key as keyof DaumInventoryRow] === "string")
            && [card.spaceCount, card.latitude, card.longitude].every(value => value === null
              || (typeof value === "number" && Number.isFinite(value)))
            && Array.isArray(card.brokerNames) && card.brokerNames.every(name => typeof name === "string"));
          requireStable(!pageUrls.has(card.url));
          pageUrls.add(card.url);
          const key = daumListingId(card.url);
          requireStable(![".", "..", "%2e", ".%2e", "%2e.", "%2e%2e"].includes(key.split("/")[1].toLowerCase())
            && (!identities.has(key) || identities.get(key) === card.url));
          identities.set(key, card.url);
          requireStable(JSON.stringify(page.members[rowIndex]) === JSON.stringify([card.url, card.tenure, card.tenureText]));
          const position = { page: pageIndex + 1, row: rowIndex + 1 }, first = positions.get(card.url);
          if (first && !duplicate) duplicate = { url: card.url, first, repeat: position };
          if (!first) positions.set(card.url, position);
          members.set(card.url, [...(members.get(card.url) ?? []), card]);
          union.add(card.url);
        }
      }
      requireStable(duplicate && pass.duplicate && exactKeys(pass.duplicate, ["url", "first", "repeat"])
        && pass.duplicate.url === duplicate.url && exactKeys(pass.duplicate.first, ["page", "row"])
        && exactKeys(pass.duplicate.repeat, ["page", "row"])
        && pass.duplicate.first.page === duplicate.first.page && pass.duplicate.first.row === duplicate.first.row
        && pass.duplicate.repeat.page === duplicate.repeat.page && pass.duplicate.repeat.row === duplicate.repeat.row);
      cohorts.push(members);
      passes.push({ index: pass.pass, total, pages: structuredClone(pass.pages) });
    }
    const rows = [...cohorts[2].values()].filter(items => items.length === 1).map(items => items[0])
      .filter(card => cohorts.every(members => {
        const items = members.get(card.url);
        return items?.length === 1 && signature(items[0]) === signature(card);
      }));
    requireStable(rows.length >= 100);
    const selected = new Set(rows.map(row => row.url));
    return { total, observedAt, rows: structuredClone(rows), lifecycleExact: false,
      reportedTotals: passes[2].pages.map(page => page.reportedTotal), passes,
      stableInventory: { schema: "daum-stable-cards-v1", wholeSourceCoverage: false,
        excludedUrls: [...union].filter(url => !selected.has(url)).sort() } };
  } catch {
    return null;
  }
}
