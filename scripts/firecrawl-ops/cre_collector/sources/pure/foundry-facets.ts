import { createHash } from "node:crypto";
import { load } from "cheerio";
import type { Tx } from "../../types.js";
import { FOUNDRY_HOST } from "./foundry-identity.js";

const OPTIONS = {
  sale: ["sale"], lease: ["lease"], "sale-and-lease": ["sale", "lease"], sublease: ["lease"],
} as const;
type Option = keyof typeof OPTIONS;
const options = Object.keys(OPTIONS) as Option[];
const urlFor = (option: Option) => `${FOUNDRY_HOST}/properties/?_salelease_options=${option}`;

export type FoundryFacet = {
  option: Option;
  postId: string;
  sourceUrl: string;
  observedAt: string;
  responseSha256: string;
};

export function isFoundryFacetUrl(url: string): boolean {
  return options.some(option => url === urlFor(option));
}

// Read the published FacetWP payload as data. Never execute page scripts.
function members(html: string, option: Option, total: number): string[] {
  const $ = load(html);
  const scripts = $("script").toArray().map(node => $(node).text().trim());
  const payload = (name: "FWP_HTTP" | "FWP_JSON") => {
    const prefix = new RegExp(`^window\\.${name}\\s*=\\s*`);
    const matches = scripts.filter(text => prefix.test(text));
    if (matches.length !== 1) throw new Error("ambiguous Foundry filter payload");
    return JSON.parse(matches[0].replace(prefix, "").replace(/;$/, ""));
  };
  const request = payload("FWP_HTTP");
  const { settings, facets } = payload("FWP_JSON").preload_data;
  const selected = load(facets.salelease_options)("option[selected]");
  const ids = settings.map.locations.map((location: { post_id: number }) => location.post_id);
  const count = settings.pager.total_rows;
  if (request.uri !== "properties" || request.get?._salelease_options !== option
    || Object.keys(request.get).length !== 1 || selected.length !== 1 || selected.val() !== option
    || settings.pager.total_rows_unfiltered !== total || !Number.isSafeInteger(count)
    || count < 1 || count > total || !ids.length || ids.length > count
    || ids.some((id: number) => !Number.isSafeInteger(id) || id <= 0) || new Set(ids).size !== ids.length) {
    throw new Error("Foundry filter and property map disagree");
  }
  // Properties without a map pin supply no evidence, even when the filter count is larger.
  return ids.map(String);
}

export async function readFoundryFacets(
  total: number, read: (url: string) => Promise<string>, now: () => string,
): Promise<Map<string, FoundryFacet | null>> {
  const result = new Map<string, FoundryFacet | null>();
  for (const option of options) {
    const sourceUrl = urlFor(option);
    const html = await read(sourceUrl);
    const observedAt = now();
    const responseSha256 = createHash("sha256").update(html).digest("hex");
    for (const postId of members(html, option, total)) {
      // An explicit dual offer has its own option. Never infer it from conflicting filters.
      result.set(postId, result.has(postId) ? null : { option, postId, sourceUrl, observedAt, responseSha256 });
    }
  }
  return result;
}

export function facetTenures(facet: FoundryFacet): readonly Tx[] {
  return OPTIONS[facet.option];
}
