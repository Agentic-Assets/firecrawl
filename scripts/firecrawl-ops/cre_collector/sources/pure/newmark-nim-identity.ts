import { isDeepStrictEqual } from "node:util";
import { clean } from "../../lib/util.js";

export const NEWMARK_NIM_HELD_IDENTITY_SCHEMA = "newmark-nim-held-identity-v1";

/** A legacy Buildout mirror can survive alongside its replacement in NIM.
 * Match the publisher's explicit canonical URL and every deal field. A
 * shared address, similar slug or newer timestamp alone proves nothing. */
export function newmarkBuildoutMirror(prior: any, current: any, slug: string): boolean {
  if (prior.externalSourceSystem !== "buildout" || current.externalSourceSystem !== "ideal-buildout"
      || !clean(prior.id) || !clean(current.id) || clean(prior.id) === clean(current.id)
      || current.slug !== slug || prior.slug !== `${slug}-1`
      || current.externalWebsiteUrl !== `https://www.nmrk.com/properties/${slug}`
      || typeof current.secureDocumentsUrl !== "string"
      || !/^https:\/\/buildout\.com\/docs\/documents\/[1-9][0-9]*(?:\?[^#]*)?$/.test(current.secureDocumentsUrl)
      || current.propertyListingType !== 2 || current.isPortfolio !== false
      || !clean(current.name) || ![prior.createdOn, prior.modifiedOn, current.modifiedOn].every(
        value => typeof value === "string" && /^\d{4}-\d\d-\d\dT/.test(value) && Number.isFinite(Date.parse(value)))
      || Date.parse(prior.createdOn) > Date.parse(prior.modifiedOn)
      || Date.parse(prior.modifiedOn) >= Date.parse(current.modifiedOn)
      || prior.properties?.length !== 1 || current.properties?.length !== 1) return false;
  const property = current.properties[0];
  if (prior.properties[0]?.country !== "United States" || property?.country !== "US"
      || property.countryCode !== "US" || !clean(property.address) || !clean(property.city)
      || !clean(property.zip) || !clean(property.stateAbbreviation)
      || !Number.isFinite(property.latitude) || !Number.isFinite(property.longitude)
      || !Number.isFinite(property.sizeSf) || property.sizeSf <= 0) return false;
  return isDeepStrictEqual({ ...current, mainImageUrl: null }, {
    ...prior, id: current.id, externalSourceSystem: current.externalSourceSystem, mainImageUrl: null,
    slug, modifiedOn: current.modifiedOn,
    properties: [{ ...prior.properties[0], country: "US" }],
  });
}

export class NewmarkNimIdentityError extends Error {}

export class NewmarkNimStagingWebsiteUrl extends NewmarkNimIdentityError {
  constructor() {
    super("Newmark NIM externalWebsiteUrl has an unsupported host: staging.rcm1.com");
  }
}

export function newmarkNimCanonicalIdentity(record: any): {
  id: string | null;
  url: string | null;
} {
  const slug = clean(record?.slug);
  const safeSlug =
    slug
    && slug !== "."
    && slug !== ".."
    && /^[A-Za-z0-9._~-]+$/.test(slug)
      ? slug
      : null;
  const providerUrl = clean(record?.externalWebsiteUrl);
  if (!providerUrl) {
    if (slug && !safeSlug) {
      throw new NewmarkNimIdentityError("Newmark NIM fallback slug identity is unsafe");
    }
    return safeSlug
      ? {
          id: safeSlug,
          url: `https://www.nmrk.com/properties/${encodeURIComponent(safeSlug)}`,
        }
      : { id: null, url: null };
  }
  let parsed: URL;
  try {
    parsed = new URL(providerUrl);
  } catch {
    throw new NewmarkNimIdentityError("Newmark NIM externalWebsiteUrl is not a valid URL");
  }
  const hostname = parsed.hostname.toLowerCase();
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || parsed.port
  ) {
    throw new NewmarkNimIdentityError("Newmark NIM externalWebsiteUrl is not a safe HTTPS URL");
  }
  if (hostname === "staging.rcm1.com") {
    throw new NewmarkNimStagingWebsiteUrl();
  }
  if (
    hostname === "my.rcm1.com"
    || hostname === "properties.nmrk.com"
  ) {
    if (slug && !safeSlug) {
      throw new NewmarkNimIdentityError("Newmark NIM fallback slug identity is unsafe");
    }
    return safeSlug
      ? {
          id: safeSlug,
          url: `https://www.nmrk.com/properties/${encodeURIComponent(safeSlug)}`,
        }
      : { id: null, url: null };
  }
  if (
    !["www.nmrk.com", "nmrk.com"].includes(hostname)
  ) {
    throw new NewmarkNimIdentityError(
      `Newmark NIM externalWebsiteUrl has an unsupported host: ${hostname}`
    );
  }
  const match = parsed.pathname.match(/^\/properties\/([^/]+)\/?$/);
  if (!match) {
    throw new NewmarkNimIdentityError("Newmark NIM externalWebsiteUrl has an unexpected path");
  }
  let id: string;
  try {
    id = decodeURIComponent(match[1]);
  } catch (error) {
    throw new NewmarkNimIdentityError(
      `Newmark NIM canonical URL has an invalid encoded identity: ${
        error instanceof Error ? error.message : String(error)
      }`
    );
  }
  if (
    id === "."
    || id === ".."
    || !/^[A-Za-z0-9._~-]+$/.test(id)
  ) {
    throw new NewmarkNimIdentityError("Newmark NIM canonical identity is unsafe");
  }
  return {
    id,
    url: `https://www.nmrk.com/properties/${match[1]}`,
  };
}
