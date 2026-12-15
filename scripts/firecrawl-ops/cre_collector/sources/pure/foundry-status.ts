import type { Tx } from "../../types.js";
import { clean } from "../../lib/util.js";

export type FoundryStatusDecision = { disposition: "active" | "terminal" | "held"; status: string | null; tenures: Tx[]; reason: string; };

const FOUNDRY_TERMINAL_STATUSES = new Set(["closed", "discontinued", "leased", "off market", "sold", "unavailable", "withdrawn"]);

export function normalizedFoundryStatus(value: string | null): string | null {
  return clean(value)?.toLowerCase().replace(/[_-]+/g, " ").replace(/\s*[/|]\s*/g, " or ").replace(/\s+/g, " ").trim() ?? null;
}

/** Explicit provider taxonomy, default-deny for unreviewed statuses. */
export function classifyFoundryStatus(value: string | null): FoundryStatusDecision {
  const status = normalizedFoundryStatus(value);
  if (!status) return { disposition: "held", status: null, tenures: [], reason: "missing explicit Foundry property status" };
  if (FOUNDRY_TERMINAL_STATUSES.has(status)) return { disposition: "terminal", status, tenures: [], reason: `terminal Foundry property status: ${status}` };
  if (status === "for sale") return { disposition: "active", status, tenures: ["sale"], reason: "explicit for-sale status" };
  if (status === "for lease" || status === "sublease") return { disposition: "active", status, tenures: ["lease"], reason: `explicit ${status} status` };
  if (
    status === "for sale or lease"
    || status === "for lease or sale"
    || status === "sale and lease"
    || status === "sale or lease"
    || status === "lease or sale"
  ) {
    return { disposition: "active", status, tenures: ["sale", "lease"], reason: "explicit dual-tenure status" };
  }
  if (status === "available" || status === "coming soon" || status === "proposed" || status === "under contract") return { disposition: "active", status, tenures: [], reason: `active status ${status} requires a separate explicit transaction token` };
  return { disposition: "held", status, tenures: [], reason: `unknown Foundry property status: ${status}` };
}

/** Extract explicit sale/lease tenure tokens from provider-owned property notes. */
export function explicitFoundryTenures(notes: readonly string[]): Tx[] {
  const tenures = new Set<Tx>();
  for (const note of notes) {
    const decision = classifyFoundryStatus(note);
    if (decision.disposition !== "active") continue;
    for (const tenure of decision.tenures) {
      tenures.add(tenure);
    }
  }
  return [...tenures];
}

/** An explicit tenure phrase, optionally followed by the subject property's locality. */
export function foundryTitleTenure(
  title: string,
  notes: readonly string[],
  locality: { city: string | null; state: string | null },
): Tx | null {
  const marker = /\bfor\s+(sale|lease|sublease)(?:\s+in\s+([^,]+),\s*([a-z]{2}))?$/i.exec(title);
  if (!marker) return null;
  if (marker[2] && (clean(marker[2])?.toLowerCase() !== locality.city?.toLowerCase()
    || marker[3].toLowerCase() !== locality.state?.toLowerCase())) {
    return null;
  }
  const prefix = title.slice(0, marker.index);
  if (/\b(?:sale|lease|sublease|sold|leased|closed|withdrawn|unavailable|not|no|formerly|previously)\b/i.test(prefix)) {
    return null;
  }

  const tenure: Tx = marker[1].toLowerCase() === "sale" ? "sale" : "lease";
  const contrary = tenure === "sale" ? /\bfor\s+(?:lease|sublease)\b/i : /\bfor\s+sale\b/i;
  return notes.some((note) => contrary.test(note)) ? null : tenure;
}

/** The current property banner also publishes complete offer labels in notes and titles. */
export function foundryAvailableOffer(title: string, notes: readonly string[]) {
  const prefix = /^(for (?:sale|lease|sublease)(?: or (?:sale|lease))?|available for sublease)\s*[:|]\s*\S/i.exec(title);
  const suffix = /\S\s+[–—-]\s+(sublease)$/i.exec(title);
  const titleLabel = prefix?.[1] ?? suffix?.[1];
  const evidence = notes.slice(1)
    .filter(note => /^available for (?:sale|lease|sublease)$/i.test(note))
    .map(text => ({ text, source: "property_notes" as const }));
  const offers = [...evidence, ...(titleLabel ? [{ text: titleLabel, source: "property_title" as const }] : [])]
    .map(offer => {
      const status = offer.text.replace(/^available /i, "").replace(/^for sublease$/i, "sublease");
      return { ...offer, tenures: classifyFoundryStatus(status).tenures };
    });
  const offer = offers[0];
  if (!offer?.tenures.length || offers.some(other => other.tenures.join() !== offer.tenures.join())) return null;

  // Preserve the hold if the same title or notes mention a competing offer or a closed deal.
  const bannerText = [title, ...notes].join(" ");
  if (/\b(?:sold|leased|closed|withdrawn|pending|under contract|unavailable|off.market|not|no|formerly|previously)\b/i.test(bannerText)
    || (!offer.tenures.includes("sale") && /\bsale\b/i.test(bannerText))
    || (!offer.tenures.includes("lease") && /\b(?:lease|sublease)\b/i.test(bannerText))) return null;

  return offer;
}
