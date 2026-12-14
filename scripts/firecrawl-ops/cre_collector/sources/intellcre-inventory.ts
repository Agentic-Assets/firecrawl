/** Public renderer metadata only. Never persist the bootstrap, tokens, or full HTML. */
import { createHash } from "node:crypto";
import * as cheerio from "cheerio";
import { observationNow } from "../lib/observation-clock.js";
import { cancelResponseBody, readBoundedUtf8, settleResponseBodyRead } from "../lib/response-body.js";
import { FRANKLIN_LISTING_ID } from "./franklin-street-evidence.js";

const routes = {
  "berger-commercial": { origin: "https://bergercommercial.com", base: "/property-search", org: "berger-commercial-realty" },
  sale: { origin: "https://franklinst.com", base: "/properties/for-sale", org: "franklin-street" },
  lease: { origin: "https://franklinst.com", base: "/properties/for-lease", org: "franklin-street" },
};
type Route = keyof typeof routes;
const text = (v: unknown) => typeof v === "string" && v.trim() && v.length <= 512 ? v.trim() : undefined;
const number = (v: unknown) => typeof v === "number" && Number.isFinite(v) ? v : undefined;
const label = (v: unknown) => typeof v === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(v) ? v : undefined;

export function projectIntellcreInventory(route: Route, body: string) {
  const { origin, base, org } = routes[route];
  const html = JSON.parse(body)?.html;
  if (typeof html !== "string") throw new Error("Missing public inventory HTML");
  const scripts = cheerio.load(html)('script[type="application/json"][data-intellcre-hydration="true"]');
  if (scripts.length !== 1) throw new Error("Ambiguous public inventory metadata");
  const data = JSON.parse(scripts.text());
  if (data?.basePath !== base || data.pageView?.organizationSlug !== org || data.pageView.listingSlug != null ||
      !Array.isArray(data.listings) || !data.listings.length || data.listings.length > 5000) {
    throw new Error("Invalid public inventory scope");
  }
  // A degraded renderer may send just one page with a longer UUID index.
  const indexIds = data.indexPage?.ids;
  const ids = new Map<string, number>();
  const urls = new Map<string, number>();
  const rows = (data.listings as any[]).map((row, occurrence) => {
    const id = typeof row?.listingId === "string" && FRANKLIN_LISTING_ID.test(row.listingId)
      ? row.listingId.toLowerCase() : undefined;
    const path = row?.url;
    const url = typeof path === "string" && path.startsWith(base + "/") &&
      /^[a-z0-9-]+\/?$/.test(path.slice(base.length + 1)) ? origin + path.replace(/\/$/, "") : undefined;
    if (id) ids.set(id, 1 + (ids.get(id) ?? 0));
    if (url) urls.set(url, 1 + (urls.get(url) ?? 0));
    const lat = number(row?.lat), lng = number(row?.lng);
    return {
      occurrence, id, url, name: text(row?.name), address: text(row?.address),
      ...(lat != null && lng != null && Math.abs(lat) <= 90 && Math.abs(lng) <= 180
        ? { latitude: lat, longitude: lng } : {}),
      offerType: label(row?.offerType), filterOfferType: label(row?.filter?.offerType),
      rendererFilterStatus: label(row?.filter?.status),
      // Sorting hints have no currency, units or term basis.
      sortPrice: number(row?.sort?.price), sortSize: number(row?.sort?.size),
    };
  });
  const records = [], held = [];
  for (const row of rows) {
    const offer = row.offerType;
    const sale = offer === "FOR_SALE";
    const lease = offer === "FOR_LEASE" || offer === "SUBLEASE";
    const matchesFilter = !row.filterOfferType || (sale && row.filterOfferType === offer) ||
      (lease && ["FOR_LEASE", "SUBLEASE"].includes(row.filterOfferType));
    const matchesRoute = route === "sale" ? sale : route === "lease" ? lease : sale || lease;
    const reason = !row.id || !row.url ? "invalid_identity"
      : ids.get(row.id) !== 1 || urls.get(row.url) !== 1 ? "duplicate_identity"
      : !matchesRoute || !matchesFilter ? "offer_mismatch" : undefined;
    if (reason) held.push({ reason, row });
    else records.push(row);
  }
  const indexed = Array.isArray(indexIds) ? new Set(indexIds.map((id: unknown) =>
    typeof id === "string" ? id.toLowerCase() : null)) : undefined;
  const gap = data.indexPage != null && (!indexed || indexed.size !== indexIds.length ||
    indexed.size !== ids.size || [...ids.keys()].some(id => !indexed.has(id)));
  return {
    ...(gap && { failure: "index_mismatch" }),
    schema: "intellcre-public-inventory-v1", sourceUrl: origin + base + "/?icli_inventory=1",
    observedAt: observationNow(), responseTextSha256: createHash("sha256").update(body).digest("hex"),
    records, held, wholeSourceCoverage: false,
  };
}

export async function captureIntellcreInventory(route: Route) {
  const { origin, base } = routes[route];
  const timeout = 30_000;
  const deadlineAt = performance.now() + timeout;
  const signal = AbortSignal.timeout(timeout);
  const response = await fetch(origin + base + "/?icli_inventory=1", {
    signal, redirect: "manual", cache: "no-store", headers: { Accept: "application/json" },
  });
  if (response.headers.has("retry-after") || response.headers.get("cf-mitigated") === "challenge" ||
      response.status !== 200 || !response.body ||
      !/^application\/json(?:\s*;|$)/i.test(response.headers.get("content-type") ?? "")) {
    if (!await cancelResponseBody(response.body, 1000)) throw new Error("Inventory cleanup unsettled");
    throw new Error("Inventory unavailable");
  }
  const reader = response.body.getReader();
  let body;
  try {
    body = await readBoundedUtf8(reader, { maxBytes: 8 * 1024 * 1024, signal, deadlineAt });
  } catch (error) {
    if (!await settleResponseBodyRead(reader, error, 1000)) throw new Error("Inventory read unsettled");
    throw error;
  } finally {
    reader.releaseLock();
  }
  return projectIntellcreInventory(route, body);
}
