#!/usr/bin/env python3
"""
cre_ingest.py: load collect.ts output JSON into the Supabase `credeals` schema.

Python stdlib only. Connects with psql (Homebrew libpq or PATH) using
POSTGRES_URL_NON_POOLING / POSTGRES_URL read from an env file at runtime.
Credential values are never printed and never written into artifacts.

Pipeline per run:
  1. Read one or more collector JSON files (collect.ts --out artifacts).
  2. Normalize each listing to cre_listings columns; merge duplicate
     (brokerage, external_id) rows within the batch (a property collected in
     both the sale and the lease pass becomes transaction_type=sale_or_lease).
  3. Emit a single SQL script: temp staging tables loaded via inline COPY,
     then an upsert merge into credeals.cre_listings keyed on
     (brokerage_id, external_id), child-table refresh (contacts, documents,
     images), and a cre_scrape_jobs row per brokerage.
  4. Run it with psql -v ON_ERROR_STOP=1 inside one transaction.

Usage:
  python3 cre_ingest.py --in ./out/run.json
  python3 cre_ingest.py --in run1.json --in run2.json --dry-run
  python3 cre_ingest.py --in ./out/run.json --mark-missing   # full runs only

Source-to-brokerage mapping: sub-sources fold into their parent brokerage with
a prefixed external_id (cbre-dealflow -> cbre, "dealflow:<id>"; jll-investor ->
jll, "investor:<id>"; colliers-main -> colliers, "main:<id>"). `savills`
requires the savills seed row in credeals.cre_brokerages
(sql/001_cre_brokerages.sql).
"""

import argparse
import csv
import glob
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Optional  # used in the "Optional[str]" string return annotations
from urllib.parse import parse_qsl, quote, unquote_to_bytes, urlsplit, urlunsplit

import cre_avison_lease_facts as avison_leases
import cre_avison_price_visibility as avison_prices
import cre_geo

# Phase-2 data-lift: the shared text parsers live in cre_parse.py (the Python
# mirror of lib/parse.ts), so the ingest, the monitor, and the WS2 backfill all
# share ONE implementation proven identical to TS via the golden test vectors.
# cre_parse is import-safe (stdlib only, no I/O). The existing ingest helpers
# below (parse_lease_rates, parse_money, parse_size_text, is_sale_psf_text)
# delegate to it without changing their observable to_row()-level behavior.
import cre_parse
from cre_artifact_scope import require_canonical_artifact
from cre_document_boilerplate import document_boilerplate_sql
from source_fields import rcm as rcm_fields
from source_fields.image_refresh_sql import ordinary_image_refresh_sql
from source_fields.postgres_input import (
    has_invalid_json_text,
    has_invalid_text,
    normalized_display_changes,
    project_stage_display_fields,
    replace_invalid_text,
)
from source_fields.sql import RESERVED_KEY, build_field_updates

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Default search paths for the EQUIRE env file that holds POSTGRES_URL*.
# These assume the standard ~/Documents layout. On any other machine (or when
# the EQUIRE repo lives elsewhere), set CRE_ENV_FILE or pass --env-file instead
# of editing this list; both are tried before these defaults (see load_db_url).
ENV_FILE_CANDIDATES = [
    "~/Documents/GitHub/agentic-assets/dynamically-display-cre-listing-data/.env.local",
    "~/Documents/GitHub/agentic-assets/CRE_EQUIRE/.env.local",
]

PSQL_CANDIDATES = [
    os.environ.get("PSQL_BIN") or "",
    "/opt/homebrew/opt/libpq/bin/psql",
    "/usr/local/opt/libpq/bin/psql",
    "/usr/bin/psql",
    *sorted(glob.glob("/usr/lib/postgresql/*/bin/psql"), reverse=True),
]

_RUN_UUID_NAMESPACE = uuid.UUID("c245ab8a-7397-5c20-920e-3bd852242c72")
LIFECYCLE_TRANSACTION_LOCK_NAME = "credeals:listing-lifecycle:v1"
# Limit normalized storage to hard validation acceptance; retain raw source prices.
MAX_NORMALIZED_SALE_PRICE_USD = 20_000_000_000


def lifecycle_transaction_lock_sql():
    """Serialize generated lifecycle transactions across all identity phases."""
    return (
        "SELECT pg_advisory_xact_lock(hashtextextended("
        f"{sql_lit(LIFECYCLE_TRANSACTION_LOCK_NAME)}, 0));"
    )


def lifecycle_advisory_lock_key_sql(brokerage_expr, external_expr):
    """Return the shared transaction-lock key for one lifecycle identity."""
    return (
        "hashtextextended(concat_ws(chr(31), "
        f"({brokerage_expr})::text, ({external_expr})::text), 0)"
    )


def artifact_run_identity_from_digests(member_digests, *, lane="ingest"):
    """Stable content identity from canonically ordered artifact digests."""
    members = list(member_digests)
    if not members or any(
        not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        for digest in members
    ):
        raise ValueError("artifact identity requires lowercase SHA-256 digests")
    key = f"{lane}:v1:" + hashlib.sha256("\n".join(members).encode()).hexdigest()
    return key, str(uuid.uuid5(_RUN_UUID_NAMESPACE, key))


def artifact_run_identity(paths, *, lane="ingest"):
    """Stable content identity used for replay-safe job and event rows."""
    members = []
    for path in sorted(paths):
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        members.append(digest.hexdigest())
    return artifact_run_identity_from_digests(members, lane=lane)


# sourceKey -> (brokerage slug, external_id prefix)
SOURCE_TO_BROKERAGE = {
    "cbre": ("cbre", ""),
    "cbre-dealflow": ("cbre", "dealflow:"),
    "jll": ("jll", ""),
    "jll-investor": ("jll", "investor:"),
    "cushman-wakefield": ("cushman-wakefield", ""),
    "colliers": ("colliers", ""),
    "colliers-main": ("colliers", "main:"),
    "newmark": ("newmark", ""),
    "marcus-millichap": ("marcus-millichap", ""),
    "avison-young": ("avison-young", ""),
    "savills": ("savills", ""),
    "svn": ("svn", ""),
    "nai-global": ("nai-global", ""),
    "lee-associates": ("lee-associates", ""),
    "transwestern": ("transwestern", ""),
    "matthews": ("matthews", ""),
    "franklin-street": ("franklin-street", ""),
    "srs": ("srs", ""),
    "hanley": ("hanley", ""),
    "kidder-mathews": ("kidder-mathews", ""),
    "interra-realty": ("interra-realty", ""),
    "essex-realty": ("essex-realty", ""),
    "pyramid-brokerage": ("pyramid-brokerage", ""),
    "daum-commercial": ("daum-commercial", ""),
    "foundry-commercial": ("foundry-commercial", ""),
    "lyon-stahl": ("lyon-stahl", ""),
    "faris-lee": ("faris-lee", ""),
    "fortis-net-lease": ("fortis-net-lease", ""),
    "unique-properties": ("unique-properties", ""),
    "kiser-group": ("kiser-group", ""),
    "pinnacle-rea": ("pinnacle-rea", ""),
    "cawley-chicago": ("cawley-chicago", ""),
    "bradford-allen": ("bradford-allen", ""),
    "hudson-peters": ("hudson-peters", ""),
    "gibson-commercial": ("gibson-commercial", ""),
    "leibsohn": ("leibsohn", ""),
    "nai-hiffman": ("nai-hiffman", ""),
    "nai-martens": ("nai-martens", ""),
    "bull-realty": ("bull-realty", ""),
    "tri-commercial": ("tri-commercial", ""),
    "berger-commercial": ("berger-commercial", ""),
    "nai-bergman": ("nai-bergman", ""),
    "nai-isaac": ("nai-isaac", ""),
    "trinity-partners": ("trinity-partners", ""),
    "metro-commercial": ("metro-commercial", ""),
    "33-realty": ("33-realty", ""),
    "nai-hallmark": ("nai-hallmark", ""),
    "nai-plotkin": ("nai-plotkin", ""),
    "greysteel": ("greysteel", ""),
    "nai-talcor": ("nai-talcor", ""),
    "nai-dominion": ("nai-dominion", ""),
    "mcgraw-commercial": ("mcgraw-commercial", ""),
}

# Provider cards that cannot yet prove a canonical listing identity are kept in
# cre_source_index under an explicitly provisional namespace.  Reconciliation
# is source-specific: each namespace has its own full-scope watermark so a
# newer empty snapshot for one provider cannot block or authorize another.
INVENTORY_ONLY_SOURCE_DEFINITIONS = {
    "cbre-dealflow": {
        "slug": "cbre",
        "external_id_like": "dealflow:card:%",
        "watermark_external_id": "dealflow:scope:inventory-only-watermark",
        "watermark_url": "https://www.cbredealflow.com/",
        "watermark_fingerprint": "inventory-only-scope-watermark-v1",
    },
    "colliers": {
        "slug": "colliers",
        "external_id_like": "salestracker:card:%",
        "watermark_external_id": "salestracker:scope:inventory-only-watermark",
        "watermark_url": "https://sales.colliers.com/",
        "watermark_fingerprint": (
            "inventory-only-scope-watermark-v1:colliers-salestracker"
        ),
    },
}

BUILDOUT_SOURCE_KEYS = {
    "svn",
    "lee-associates",
    "franklin-street",
    "faris-lee",
    "fortis-net-lease",
    "unique-properties",
    "kiser-group",
    "pinnacle-rea",
    "cawley-chicago",
    "bradford-allen",
    "hudson-peters",
    "gibson-commercial",
    "leibsohn",
    "nai-hiffman",
    "nai-martens",
    "bull-realty",
    "tri-commercial",
    "berger-commercial",
    "nai-bergman",
    "nai-isaac",
    "trinity-partners",
    "metro-commercial",
    "33-realty",
    "nai-hallmark",
    "nai-plotkin",
    "greysteel",
    "nai-talcor",
    "nai-dominion",
    "mcgraw-commercial",
}
CUSHMAN_SOURCE_KEY = "cushman-wakefield"
CUSHMAN_CANONICAL_HOST = "www.cushmanwakefield.com"
CUSHMAN_ONECAP_HOST = "onecap.cushmanwakefield.com"
CUSHMAN_AZURE_HOST = "cw-prod-gblgws-a-cm.azurewebsites.net"
CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS = BUILDOUT_SOURCE_KEYS | {
    "cbre-dealflow",
    "cushman-wakefield",
    "srs",
    "hanley",
    "kidder-mathews",
    "newmark",
    "interra-realty",
}
CHILD_PRESERVING_STRICT_DETAIL_SOURCE_KEYS = {"jll-investor"}
AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS = (
    BUILDOUT_SOURCE_KEYS | CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS | {"cbre"}
)
STRICT_FRESHNESS_SOURCE_KEYS = {
    "cbre",
    "cbre-dealflow",
    "colliers",
    "jll",
    "jll-investor",
    "colliers-main",
    "cushman-wakefield",
    "svn",
    "lee-associates",
    "franklin-street",
    "newmark",
    "savills",
    "transwestern",
    "marcus-millichap",
    "nai-global",
    "matthews",
    "srs",
    "hanley",
    "kidder-mathews",
    "interra-realty",
    "essex-realty",
    "pyramid-brokerage",
    "daum-commercial",
    "foundry-commercial",
    "lyon-stahl",
    "faris-lee",
    "fortis-net-lease",
    "unique-properties",
    "kiser-group",
    "pinnacle-rea",
    "cawley-chicago",
    "bradford-allen",
    "hudson-peters",
    "gibson-commercial",
    "leibsohn",
    "nai-hiffman",
    "nai-martens",
    "bull-realty",
    "tri-commercial",
    "berger-commercial",
    "nai-bergman",
    "nai-isaac",
    "trinity-partners",
    "metro-commercial",
    "33-realty",
    "nai-hallmark",
    "nai-plotkin",
    "greysteel",
    "nai-talcor",
    "nai-dominion",
    "mcgraw-commercial",
}


def colliers_contact_preservation_is_valid(listing):
    """Admit only the audited Colliers missing-expert contact exception."""
    if listing.get("preserveContactCollections") is not True:
        return False
    if listing.get("sourceKey") != "colliers-main":
        return False
    provenance = listing.get("freshnessProvenance")
    if not isinstance(provenance, dict):
        return False
    if provenance.get("detailScope") != "first_party_detail_api":
        return False
    if listing.get("detailObservedWithContactPreservation") is not True:
        return False
    colliers = listing.get("colliersMain")
    if not isinstance(colliers, dict):
        return False
    unresolved = colliers.get("unresolvedExpertIds")
    return (
        isinstance(unresolved, list)
        and bool(unresolved)
        and len(unresolved) == len(set(unresolved))
        and all(
            isinstance(expert_id, str)
            and re.fullmatch(r"[a-z0-9]+", expert_id) is not None
            for expert_id in unresolved
        )
    )


MAX_FUTURE_CLOCK_SKEW = timedelta(minutes=5)
COLLIERS_TRANSITION_MAX_AGE = timedelta(hours=24)
CHILD_COUNT_MIN_BASE = 10
CHILD_COUNT_RETAIN_NUMERATOR = 7
CHILD_COUNT_RETAIN_DENOMINATOR = 10

SOURCE_KEYS_BY_SLUG = {}
for _source_key, (_slug, _prefix) in SOURCE_TO_BROKERAGE.items():
    SOURCE_KEYS_BY_SLUG.setdefault(_slug, set()).add(_source_key)


FOLDED_SOURCE_PREFIXES = (
    ("cbre", "dealflow:", "cbre-dealflow"),
    ("jll", "investor:", "jll-investor"),
    ("colliers", "main:", "colliers-main"),
)
SOURCE_KEY_JSON_PATHS = (
    ("latestInventoryObservation", "sourceKey"),
    ("latestInventoryObservation", "primary", "sourceKey"),
    ("latestInventoryObservation", "secondary_pass", "sourceKey"),
    ("sourceKey",),
    ("primary", "sourceKey"),
    ("secondary_pass", "sourceKey"),
)


def source_key_from_values(raw_data, brokerage_slug, external_id):
    """Resolve the canonical source key for fixtures and non-SQL callers."""
    normalized_slug = (
        brokerage_slug.strip() if isinstance(brokerage_slug, str) else None
    )
    for slug, prefix, source_key in FOLDED_SOURCE_PREFIXES:
        if (
            normalized_slug == slug
            and isinstance(external_id, str)
            and external_id.startswith(prefix)
        ):
            return source_key

    for path in SOURCE_KEY_JSON_PATHS:
        value = raw_data
        for key in path:
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(key)
        if isinstance(value, str):
            candidate = value.strip()
            mapping = SOURCE_TO_BROKERAGE.get(candidate)
            if candidate and mapping is not None and mapping[0] == normalized_slug:
                return candidate
    fallback = SOURCE_TO_BROKERAGE.get(normalized_slug)
    return (
        normalized_slug
        if fallback is not None and fallback[0] == normalized_slug
        else None
    )


def _json_text_sql(listing_alias, path):
    if len(path) == 1:
        return f"{listing_alias}.raw_data->>'{path[0]}'"
    return f"{listing_alias}.raw_data #>> '{{{','.join(path)}}}'"


def source_key_sql(listing_alias="l", brokerage_alias="b", *, raw_data_decoded=False):
    """Return the canonical source-key expression shared by ingest validation.

    Pass raw_data_decoded=True when listing_alias already exposes a decoded
    (OFFSET 0) copy of raw_data, so no second projection is added.
    """
    folded = "\n".join(
        f"  WHEN {brokerage_alias}.slug = '{slug}'\n"
        f"    AND {listing_alias}.external_id LIKE '{prefix}%' THEN '{source_key}'"
        for slug, prefix, source_key in FOLDED_SOURCE_PREFIXES
    )
    # A singleton's admissible raw candidates and legacy fallback are identical.
    # Avoid detoasting raw_data just to rediscover that one canonical source.
    folded_slugs = {slug for slug, _prefix, _source_key in FOLDED_SOURCE_PREFIXES}
    singleton_slugs = sorted(
        slug
        for slug, keys in SOURCE_KEYS_BY_SLUG.items()
        if keys == {slug} and slug not in folded_slugs
    )
    singleton_slugs_sql = ", ".join(f"'{slug}'" for slug in singleton_slugs)
    singleton = (
        f"  WHEN {brokerage_alias}.slug IN ({singleton_slugs_sql}) "
        f"THEN {brokerage_alias}.slug\n"
        if singleton_slugs
        else ""
    )
    governed_slugs = sorted({slug for slug, _prefix in SOURCE_TO_BROKERAGE.values()})
    governed_slugs_sql = ", ".join(f"'{slug}'" for slug in governed_slugs)
    folded_pairs = "\n".join(
        f"          OR ({brokerage_alias}.slug = '{slug}' "
        f"AND btrim(candidate.source_key) = '{source_key}')"
        for slug, _prefix, source_key in FOLDED_SOURCE_PREFIXES
    )
    # Decode raw_data once per row. Each candidate path read from the column
    # itself detoasts the whole value again (six times for every folded-slug
    # row); one OFFSET 0 projection keeps a single in-memory copy (AGENTIC-6390).
    json_alias = listing_alias if raw_data_decoded else "sk_decoded"
    raw_candidates = ",\n".join(
        f"         ({priority}, {_json_text_sql(json_alias, path)})"
        for priority, path in enumerate(SOURCE_KEY_JSON_PATHS, start=1)
    )
    candidate_from = (
        "       FROM (VALUES\n"
        if raw_data_decoded
        else f"       FROM (SELECT {listing_alias}.raw_data #> '{{}}'::text[] AS raw_data OFFSET 0) AS sk_decoded\n"
        "       CROSS JOIN LATERAL (VALUES\n"
    )
    raw_source = (
        "(SELECT btrim(candidate.source_key)\n"
        f"{candidate_from}"
        f"{raw_candidates}\n"
        "       ) AS candidate(priority, source_key)\n"
        "       WHERE NULLIF(btrim(candidate.source_key), '') IS NOT NULL\n"
        f"         AND {brokerage_alias}.slug IN ({governed_slugs_sql})\n"
        "         AND (\n"
        f"          btrim(candidate.source_key) = {brokerage_alias}.slug\n"
        f"{folded_pairs}\n"
        "         )\n"
        "       ORDER BY candidate.priority\n"
        "       LIMIT 1)"
    )
    return (
        "\nCASE\n"
        f"{folded}\n"
        f"{singleton}"
        "  ELSE COALESCE(\n"
        f"    {raw_source},\n"
        f"    CASE WHEN {brokerage_alias}.slug IN ({governed_slugs_sql}) "
        f"THEN {brokerage_alias}.slug END\n"
        "  )\n"
        "END\n"
    )


def child_count_regressed(before, after):
    """Match the checkpoint quality gate for severe aggregate child loss."""
    retained_threshold = (
        before * CHILD_COUNT_RETAIN_NUMERATOR // CHILD_COUNT_RETAIN_DENOMINATOR
    )
    return before >= CHILD_COUNT_MIN_BASE and after < retained_threshold


# Ordered keyword -> property_type enum. First match wins.
PROPERTY_TYPE_RULES = [
    ("mixed", "mixed_use"),
    ("multifamily", "multifamily"),
    ("multi-family", "multifamily"),
    ("apartment", "multifamily"),
    ("residential income", "multifamily"),
    ("senior", "multifamily"),
    ("student housing", "multifamily"),
    ("hotel", "hospitality"),
    ("hospitality", "hospitality"),
    ("motel", "hospitality"),
    ("resort", "hospitality"),
    ("medical", "office"),
    ("office", "office"),
    ("coworking", "office"),
    ("retail", "retail"),
    ("restaurant", "retail"),
    ("storefront", "retail"),
    ("shopping", "retail"),
    ("strip center", "retail"),
    ("industrial", "industrial"),
    ("warehouse", "industrial"),
    ("flex", "industrial"),
    ("manufacturing", "industrial"),
    ("distribution", "industrial"),
    ("logistics", "industrial"),
    ("r&d", "industrial"),
    ("land", "land"),
    ("development site", "land"),
    ("lot", "land"),
    ("self storage", "special_purpose"),
    ("self-storage", "special_purpose"),
    ("church", "special_purpose"),
    ("school", "special_purpose"),
    ("data center", "special_purpose"),
    ("special", "special_purpose"),
    ("healthcare", "special_purpose"),
    ("automotive", "special_purpose"),
    ("car wash", "special_purpose"),
    ("gas station", "special_purpose"),
]

US_STATES = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
    "district of columbia": "DC",
    "puerto rico": "PR",
}
STATE_CODES = set(US_STATES.values())

SQFT_PER_ACRE = 43560

# ---------------------------------------------------------------------------
# Field normalizers
# ---------------------------------------------------------------------------


def norm_state(v):
    if not v or not isinstance(v, str):
        return None
    s = v.strip()
    if len(s) == 2 and s.upper() in STATE_CODES:
        return s.upper()
    return US_STATES.get(s.lower())


def http_url_or_none(v, *, allow_query=True, allow_fragment=True):
    if not isinstance(v, str):
        return None
    s = v.strip()
    # Do not normalize embedded whitespace or controls into a different asset
    # identity.  ``urlsplit`` tolerates some of them in an authority, path, or
    # query; retaining those strings would create a malformed child URL even
    # though its scheme and hostname look superficially valid.
    if not s or any(char.isspace() or unicodedata.category(char) == "Cc" for char in s):
        return None
    try:
        parsed = urlsplit(s)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    if (
        parsed.username is not None
        or parsed.password is not None
        or (port is not None and port != default_port)
        or (parsed.query and not allow_query)
        or (parsed.fragment and not allow_fragment)
    ):
        return None
    return s


def norm_property_type(asset_type):
    if not asset_type or not isinstance(asset_type, str):
        return None
    low = asset_type.lower()
    for kw, enum in PROPERTY_TYPE_RULES:
        if kw in low:
            return enum
    return "other"


# A listed cap rate under 2% is a placeholder or a parse slip (68 Marcus &
# Millichap rows stored 0.01 from a raw "1%"), not a yield.
MIN_PLAUSIBLE_CAP_RATE = 0.02


def norm_cap_rate(v):
    """capRatePct is usually a percent (6.5); occasionally already a fraction.

    Returns a fraction in [MIN_PLAUSIBLE_CAP_RATE, 0.5), else None."""
    if not isinstance(v, (int, float)) or v <= 0:
        return None
    if v <= 1:
        frac = float(v)
    elif v < 30:
        frac = v / 100.0
    else:
        return None
    return round(frac, 6) if MIN_PLAUSIBLE_CAP_RATE <= frac < 0.5 else None


def parse_lease_rates(text):
    """Conservative $/SF/year (min, max) from free-text lease rates.

    Thin shim over cre_parse.parse_lease_rate (the golden-vector source of
    truth). Drops the basis-type third element so the existing two-tuple call
    sites (to_row, merge_rows neighbors) are unchanged. cre_parse.parse_lease_rate
    SUPERSEDES the prior inline logic (contract C.1): it additionally trusts a
    bare "$N" per-SF field (M&M / Cushman "Rent Per SF") and keeps the first
    per-SF value of a dual "$19 ($10/SF NNN)" rate.
    """
    lo, hi, _type = cre_parse.parse_lease_rate(text)
    return lo, hi


def parse_money(text):
    return cre_parse.parse_money(text)


def is_sale_psf_text(text):
    return cre_parse.is_per_sf_text(text)


def parse_size_text(text):
    """(size_sf, lot_size_sf) parsed from a free-text size summary.

    Delegates to cre_parse.parse_size_text (identical to lib/parse.ts)."""
    return cre_parse.parse_size_text(text)


# Sources whose generic area field holds land area on a land listing (CBRE
# Dynamic.TotalArea, JLL surfaceArea).
LAND_AREA_SIZE_SOURCE_KEYS = frozenset({"cbre", "jll"})
# A building size this close to the lot is the same land area stated twice.
LAND_AREA_DUPLICATE_TOLERANCE = 0.01


def land_area_to_lot(source_key, property_type, size_sf, lot_size_sf):
    """(size_sf, lot_size_sf) with land area moved out of building size.

    On a land listing from a LAND_AREA_SIZE_SOURCE_KEYS source the stated area
    is land area: it fills lot_size_sf when that is empty, and size_sf is never
    left equal to it. Every other row passes through unchanged.
    """
    if size_sf is None or property_type != "land" or source_key not in LAND_AREA_SIZE_SOURCE_KEYS:
        return size_sf, lot_size_sf
    if lot_size_sf is None:
        return None, round(size_sf, 2)
    if abs(size_sf - lot_size_sf) <= LAND_AREA_DUPLICATE_TOLERANCE * lot_size_sf:
        return None, lot_size_sf
    return size_sf, lot_size_sf


def num_or_none(v, lo=0, hi=None):
    if not isinstance(v, (int, float)):
        return None
    if v <= lo:
        return None
    if hi is not None and v > hi:
        return None
    return float(v)


def coordinate_or_none(v, limit):
    """Accept only finite numeric coordinates within inclusive geographic bounds."""
    if isinstance(v, str):
        value = v.strip()
        if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            return None
        v = float(value)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if -limit <= v <= limit else None


def iso_date_or_none(v):
    """YYYY-MM-DD prefix of ``v`` when it is a real calendar date, else None.

    The prefix is staged into a timestamptz column, so a shape-only match such
    as ``0000-00-00`` or ``2024-02-30`` would abort the whole ingest
    transaction. Python's date range (years 1 to 9999) lies inside
    PostgreSQL's, so every date accepted here is one PostgreSQL accepts.
    """
    if not v or not isinstance(v, str):
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", v.strip())
    if not m:
        return None
    try:
        datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return m.group(0)


def clean_text(v, limit=None):
    """Trimmed non-empty string, or None. Optional length cap."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    return s[:limit] if limit else s


def str_array_or_none(v, limit=200):
    """List of trimmed non-empty strings (deduped, order-preserving), or None.

    Used for highlights[] / amenities[] lift into cre_listings text[] columns. A
    non-list, or a list with no usable strings, yields None so COALESCE-keep in
    the upsert never blanks a prior good array.
    """
    if not isinstance(v, list):
        return None
    out = []
    seen = set()
    for item in v:
        s = item.strip() if isinstance(item, str) else None
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s[:limit])
    return out or None


def norm_occupancy_rate(v):
    """Occupancy as a fraction in (0, 1], or None. Accepts 0-100 percent or a
    fraction; mirrors norm_cap_rate's percent-or-fraction tolerance."""
    if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
        return None
    frac = float(v) if v <= 1 else v / 100.0
    return round(frac, 6) if 0 < frac <= 1 else None


def norm_lease_rate_type(v):
    """Map a free-text lease-rate type to one of the four enum tokens allowed by
    the cre_listings.lease_rate_type CHECK ('nnn','modified_gross','gross',
    'full_service'), or None for anything unrecognized.

    Clamping unknowns to None (not 'other', which is NOT in this CHECK) keeps the
    COALESCE-keep upsert from clobbering a prior good value and guarantees the
    CHECK never trips. Mirrors norm_property_type / the doc_type CASE-map clamp."""
    if not isinstance(v, str):
        return None
    low = v.strip().lower()
    if not low:
        return None
    # Order matters: check the more specific variants before the bare "gross".
    if "modified gross" in low or "mod gross" in low or "modified_gross" in low:
        return "modified_gross"
    if (
        "full service" in low
        or "full-service" in low
        or "fsg" in low
        or "full_service" in low
    ):
        return "full_service"
    if "nnn" in low or "triple net" in low or "triple-net" in low:
        return "nnn"
    if "gross" in low:
        return "gross"
    return None


# Forward geo derivation (AGENTIC-5133). cre_geo.derive_geo is the one
# resolver shared with cre_geo_backfill.py; the committed crosswalk loads once
# per process, on the first row that needs it.
GEO_COLS = ("county", "cbsa_code", "cbsa_name", "geo_source")
# Private row keys carrying the source's own county/country into merge_rows,
# which re-derives geo on the merged row; main() drops them before staging.
GEO_INPUT_KEYS = ("_geo_source_county", "_geo_country")
# Country spellings treated as the crosswalk's coverage (US ZCTAs incl. PR).
_GEO_US_COUNTRIES = {"US", "USA", "UNITEDSTATES", "UNITEDSTATESOFAMERICA", "PR", "PUERTORICO"}
_GEO_CROSSWALK = None


def _geo_crosswalk():
    global _GEO_CROSSWALK
    if _GEO_CROSSWALK is None:
        _GEO_CROSSWALK = cre_geo.ZipCbsaCrosswalk()
        if not len(_GEO_CROSSWALK):
            # Ingest still runs (geo is additive), but say so: an empty
            # crosswalk stages no county/CBSA for any row.
            print(
                "[cre geo] WARNING: data/zip_cbsa_crosswalk.csv is missing or "
                "empty; rows will be staged without county/CBSA.",
                file=sys.stderr,
            )
    return _GEO_CROSSWALK


def guard_row_coordinates(row):
    """Drop lat/lng that place the listing in another state or on a provider
    default pin (AGENTIC-5133).

    The upsert writes lat/lng with the new value winning, and the map and
    lat/lng-derived county/CBSA trust them, so a coordinate the source attached
    to the wrong listing must not be staged. cre_geo decides the conflict from
    the crosswalk centroids (positive evidence only; a border point, a non-US
    state or a ZIP agreeing with the point keeps it). The rejected pair and the
    reason ride extra_facts.coordinates_rejected; raw_data keeps the source
    values. Call before derive_row_geo so geo never derives from the dropped
    point.
    """
    lat, lng, state = row.get("lat"), row.get("lng"), row.get("state")
    if lat is None or lng is None:
        return
    rejected = None
    if cre_geo.is_placeholder_point(lat, lng):
        rejected = {"reason": "placeholder_point"}
    elif state:
        other = _geo_crosswalk().coordinate_state_conflict(lat, lng, state, postal=row.get("zip"))
        if other:
            rejected = {
                "reason": "outside_listing_state",
                "listing_state": state,
                "coordinates_state": other,
            }
    if not rejected:
        return
    row["lat"] = None
    row["lng"] = None
    row["extra_facts"] = {
        **(row.get("extra_facts") or {}),
        "coordinates_rejected": {"latitude": lat, "longitude": lng, **rejected},
    }


def partial_postal_geo(row, listing):
    """Only use a ZIP retained intact on the parent. Native fields can veto it."""
    postal = row.get("zip")
    if (not postal or str(listing.get("postalCode")) != postal
            or (listing.get("state") and not row.get("state"))):
        return dict.fromkeys(GEO_COLS)
    return partial_insert_geo({"zip": postal, "state": row.get("state"), "country": listing.get("country")})


def partial_insert_geo(row):
    """Derive only from the location a partial writer admits for a new parent.

    Never trust derived fields carried in an observation. Do not mutate the
    source projection, which also binds identity and history checks.
    """
    state = norm_state(row.get("state"))
    if row.get("state") and not state:
        return dict.fromkeys(GEO_COLS)
    for country in (row.get("country"), row.get("_geo_country")):
        if country is None or country == "":
            continue
        code = re.sub(r"[^A-Z]", "", country.upper()) if isinstance(country, str) else ""
        if code not in _GEO_US_COUNTRIES:
            return dict.fromkeys(GEO_COLS)
        if code in {"PR", "PUERTORICO"}:
            if state and state != "PR":
                return dict.fromkeys(GEO_COLS)
            state = "PR"
    postal = row.get("zip")
    if not postal and row.get("lat") is None:
        return dict.fromkeys(GEO_COLS)
    if postal and (not isinstance(postal, str) or not re.fullmatch(r"[0-9]{5}(?:-?[0-9]{4})?", postal.strip())):
        return dict.fromkeys(GEO_COLS)
    match = _geo_crosswalk().by_zip(postal) if postal else None
    if match and state and match["state"] != state:
        return dict.fromkeys(GEO_COLS)
    location = {
        "state": state or (match and match["state"]),
        "zip": postal,
        "lat": coordinate_or_none(row.get("lat"), 90),
        "lng": coordinate_or_none(row.get("lng"), 180),
    }
    guard_row_coordinates(location)
    if location.get("extra_facts", {}).get("coordinates_rejected", {}).get("reason") == "outside_listing_state":
        return dict.fromkeys(GEO_COLS)
    return derive_row_geo(location)


def derive_row_geo(row):
    """Return the staged geo bundle for one row: county, CBSA and geo_source.

    Inputs are the row's normalized zip/lat/lng/state plus the source-verbatim
    county (Newmark, Pyramid) kept in a private key. derive_geo keeps its
    precedence: source county, then ZIP crosswalk, then lat/lng nearest
    centroid; all None when none apply, or when the source names a country
    outside the crosswalk's US coverage. The upsert writes these keep-wins, so a
    value already stored is never overwritten.
    """
    country = row.get("_geo_country")
    if country and re.sub(r"[^A-Z]", "", country.upper()) not in _GEO_US_COUNTRIES:
        return dict.fromkeys(GEO_COLS)
    county, cbsa_code, cbsa_name, _submarket, geo_source = cre_geo.derive_geo(
        {
            "county": row.get("_geo_source_county"),
            "state": row.get("state"),
            "postal_code": row.get("zip"),
            "latitude": row.get("lat"),
            "longitude": row.get("lng"),
        },
        _geo_crosswalk(),
    )
    return {
        "county": county,
        "cbsa_code": cbsa_code,
        "cbsa_name": cbsa_name,
        "geo_source": geo_source,
    }


# Phase-2 data-lift institutional-field normalizers (contract Section B). Each
# clamps to None on anything unparseable so the COALESCE-keep upsert never
# clobbers a prior good value and the DB CHECKs (sql/012) never trip.


def norm_building_class(v):
    """Map a source class/subtype string to 'A'|'B'|'C'|'D' or None. Delegates to
    cre_parse.norm_building_class (identical to lib/parse.ts). Never infers a
    class from a property subtype with no class token."""
    return cre_parse.norm_building_class(v)


def int_or_none(v, lo=0, hi=None):
    """num_or_none then truncated to int. For dock_doors / drive_in_doors /
    num_rooms, which are integer columns (sql/012). None passes through."""
    n = num_or_none(v, lo=lo, hi=hi)
    return int(n) if n is not None else None


def bool_or_none(v):
    """True/False passthrough; anything else (including a truthy/falsy non-bool)
    is None so a missing flag never writes a definitive False (rail_served)."""
    return v if isinstance(v, bool) else None


def extra_facts_or_none(v):
    """A dict of snake_case-keyed long-tail facts, or None (contract A.1 / B).

    Drops null/empty values and non-string keys; coerces keys to stable
    snake_case strings. Returns None for a non-dict or an all-empty dict so the
    jsonb `||` merge in the upsert keeps the prior blob on an empty pass
    (COALESCE/merge-keep, invariant H). Never raises on odd input.
    """
    if not isinstance(v, dict):
        return None
    out = {}
    for k, val in v.items():
        if not isinstance(k, str):
            continue
        key = k.strip()
        if key == RESERVED_KEY:
            continue
        if not key:
            continue
        if val is None:
            continue
        if isinstance(val, str):
            sval = val.strip()
            if not sval:
                continue
            out[key] = sval
        elif isinstance(val, bool):
            out[key] = val
        elif isinstance(val, (int, float)):
            out[key] = val
        elif isinstance(val, (list, dict)):
            if val:
                out[key] = val
        # other types are skipped
    return out or None


_OM_FACT_GROUPS = {"scalar", "unit_mix", "rent_roll"}

# The retired Firecrawl OM parser writes review-only artifacts.  They must never
# be treated as collector input: GetCREdata is the sole production OM writer.
# Keep this marker at the envelope level so the CLI can reject the whole file,
# and retain the row-shape guard below for pre-marker artifacts that may already
# exist on an operator machine.
RETIRED_OM_PARSE_ARTIFACT_KIND = "retired_om_parse_dry_run"


def om_facts_rows(v):
    """Legacy OM-facts serializer retained only for regression contracts.

    GetCREdata is the sole production OM writer. Firecrawl ingestion discards
    this payload in both to_row() and build_sql(). This pure helper remains so
    migration and parser-regression tests can validate the historical
    provenance shape without restoring a writer path.
    """
    if not isinstance(v, list):
        return []
    out = []
    for f in v:
        if not isinstance(f, dict):
            continue
        fact_key = clean_text(f.get("factKey") or f.get("fact_key"), 128)
        source_doc_url = http_url_or_none(
            f.get("sourceDocUrl") or f.get("source_doc_url")
        )
        parser_version = clean_text(
            f.get("parserVersion") or f.get("parser_version"), 64
        )
        if not fact_key or not source_doc_url or not parser_version:
            continue  # provenance is required on every OM-derived row
        group = f.get("factGroup") or f.get("fact_group") or "scalar"
        group = group if group in _OM_FACT_GROUPS else "scalar"
        conf = num_or_none(f.get("confidence"), lo=-0.0001, hi=1)
        if conf is not None and not (0 <= conf <= 1):
            conf = None
        out.append(
            {
                "factGroup": group,
                "factKey": fact_key,
                "factValueText": clean_text(
                    f.get("factValueText") or f.get("fact_value_text"), 2000
                ),
                "factValueNum": num_or_none(
                    f.get("factValueNum") or f.get("fact_value_num"), lo=-1e15, hi=1e15
                ),
                "unitCount": int_or_none(
                    f.get("unitCount") or f.get("unit_count"), lo=-1, hi=1e6
                ),
                "sourceDocUrl": source_doc_url,
                "parserVersion": parser_version,
                "confidence": conf,
            }
        )
    return out


def is_retired_om_parse_listing(listing):
    """Return true for the legacy OM-parser artifact row shape.

    Normal collector listings carry a native ``id``.  The retired parser emits
    ``externalId`` and an ``omFacts`` payload instead.  Rejecting that exact
    shape prevents both its OM-promoted parent scalars and the URL-hash fallback
    identity from reaching the staging table.  Enrichment queue items may carry
    ``externalId`` before TypeScript turns them into normal listings, but they
    never carry ``omFacts`` and therefore remain unaffected.
    """
    return (
        isinstance(listing, dict) and "externalId" in listing and "omFacts" in listing
    )


# ---------------------------------------------------------------------------
# Listing transformation
# ---------------------------------------------------------------------------


def to_inventory_only_row(listing, observed_at):
    """Map a current provider card that lacks a canonical listing URL.

    These rows belong in ``cre_source_index`` as enumeration evidence, not in
    ``cre_listings``. Their external IDs are explicitly provisional and never
    support automatic history continuity.
    """
    marker = listing.get("inventoryOnly")
    if not isinstance(marker, dict):
        return None
    source_key = listing.get("sourceKey")
    definition = INVENTORY_ONLY_SOURCE_DEFINITIONS.get(source_key)
    mapping = SOURCE_TO_BROKERAGE.get(source_key)
    raw_id = listing.get("id")
    index_url = marker.get("indexUrl")
    if (
        not definition
        or not mapping
        or raw_id is None
        or not str(raw_id).strip()
        or not isinstance(index_url, str)
        or index_url != definition["watermark_url"]
    ):
        return None
    slug, prefix = mapping
    external_id = prefix + str(raw_id).strip()
    expected_prefix = definition["external_id_like"].removesuffix("%")
    if slug != definition["slug"] or not external_id.startswith(expected_prefix):
        return None
    evidence = {
        "title": listing.get("name") or listing.get("title"),
        "city": listing.get("city"),
        "state": listing.get("state"),
        "assetType": listing.get("assetType"),
        "sizeText": listing.get("sizeText"),
        "status": listing.get("status") or listing.get("statusBadge"),
        "provisionalIdentity": listing.get("provisionalIdentity"),
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            evidence, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()
    supporting_url = http_url_or_none(listing.get("url"))
    return {
        "slug": slug,
        "external_id": external_id,
        "source_key": source_key,
        # Preserve a provider-supplied agreement or brochure URL as supporting
        # inventory evidence. It is not promoted to cre_listings.canonical_url.
        "url": supporting_url or index_url,
        "fingerprint": fingerprint,
        "observed_status": clean_text(
            listing.get("status") or listing.get("statusBadge"), 128
        ),
        "observed_at": observed_at,
    }


def colliers_main_retains_observations(entries):
    return any(
        isinstance(entry, dict) and entry.get("sourceKey") == "colliers-main"
        and entry.get("retainedObservations")
        for entry in entries
    )


def strict_full_source_scope(
    data, source_key, *, required_transactions=("sale", "lease"),
    allow_colliers_main_unavailable=False,
):
    """Validate one unlimited, exact, successful full-source enumeration.

    This is the shared absence-authority contract for inventory-only cleanup,
    canonical lifecycle reconciliation, and any future full-snapshot consumer.
    It raises a stable ``ValueError`` reason instead of allowing each caller to
    grow a weaker interpretation of a collector artifact.
    """
    if not isinstance(data, dict):
        raise ValueError("missing_run_metadata")
    run_meta = data.get("runMeta")
    if not isinstance(run_meta, dict):
        raise ValueError("missing_run_metadata")
    started_raw = run_meta.get("startedAt")
    finished_raw = run_meta.get("finishedAt")
    try:
        started = datetime.fromisoformat(str(started_raw).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(finished_raw).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_run_timestamps") from exc
    if started.tzinfo is None or finished.tzinfo is None or finished < started:
        raise ValueError("invalid_run_timestamps")
    expected_transactions = list(required_transactions)
    if (
        run_meta.get("mode") != "full"
        or run_meta.get("transactions") != expected_transactions
        or run_meta.get("maxItemsPerSource") is not None
    ):
        raise ValueError("not_unlimited_full_required_transactions")
    entries = data.get("sources")
    listings = data.get("listings")
    total_listings = data.get("totalListings")
    if (
        not isinstance(entries, list)
        or not isinstance(listings, list)
        or isinstance(total_listings, bool)
        or not isinstance(total_listings, int)
        or total_listings < 0
        or total_listings != len(listings)
    ):
        raise ValueError("artifact_count_mismatch")

    matching = [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("sourceKey") == source_key
    ]
    source_listings = [
        listing
        for listing in listings
        if isinstance(listing, dict) and listing.get("sourceKey") == source_key
    ]
    if (source_key == "colliers-main" and not allow_colliers_main_unavailable
            and colliers_main_retains_observations(matching)):
        raise ValueError("colliers_main_retained_unavailable_members")
    if source_key == "newmark":
        from source_fields.newmark_mirrors import validate_mirrors

        if validate_mirrors(data):
            raise ValueError("newmark_mirrors_additive_only")
    transactions = [entry.get("transaction") for entry in matching]
    if (
        len(matching) != len(expected_transactions)
        or not all(isinstance(transaction, str) for transaction in transactions)
        or sorted(transactions) != sorted(expected_transactions)
    ):
        raise ValueError("source_pass_coverage_mismatch")
    if any(entry.get("supported") is not True for entry in matching):
        raise ValueError("source_pass_unsupported")
    if any(entry.get("error") is not None for entry in matching):
        raise ValueError("source_pass_error")
    if any(entry.get("truncated") is not False for entry in matching):
        raise ValueError("source_pass_truncated")
    if any(
        isinstance(entry.get("listingsCollected"), bool)
        or not isinstance(entry.get("listingsCollected"), int)
        or entry["listingsCollected"] < 0
        for entry in matching
    ):
        raise ValueError("source_pass_invalid_count")
    if any(
        listing.get("transactionMode") not in set(expected_transactions)
        for listing in source_listings
    ):
        raise ValueError("source_listing_transaction_mismatch")
    if any(
        sum(
            listing.get("transactionMode") == entry["transaction"]
            for listing in source_listings
        )
        != entry["listingsCollected"]
        for entry in matching
    ):
        raise ValueError("source_pass_count_mismatch")
    return {
        "observed_at": finished.astimezone(timezone.utc).isoformat(),
        "entries": matching,
        "listings": source_listings,
    }


def trusted_colliers_first_party_transition(
    data,
    *,
    require_strict_freshness,
    now=None,
):
    """Return true only for a validated-shape, exact full Colliers transition."""
    if not require_strict_freshness:
        return False
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        # Keep this predicate self-contained: callers must not be able to
        # activate destructive replacement/clearing semantics merely by
        # passing a truthy CLI flag and a full-looking source summary.
        validate_strict_artifact_freshness(
            data,
            require_strict_freshness=True,
            now=current,
        )
        # The transition affects only staged, positively proven listings.
        scope = strict_full_source_scope(data, "colliers-main", allow_colliers_main_unavailable=True)
    except ValueError:
        return False
    finished = parse_strict_freshness_timestamp(
        scope["observed_at"],
        field="runMeta.finishedAt",
    )
    if current - finished > COLLIERS_TRANSITION_MAX_AGE:
        return False
    observation_cutoff = finished - COLLIERS_TRANSITION_MAX_AGE
    listings = scope["listings"]
    return bool(listings) and all(
        not listing.get("detailError")
        and isinstance(listing.get("freshnessProvenance"), dict)
        and listing["freshnessProvenance"].get("detailScope")
        == "first_party_detail_api"
        and parse_strict_freshness_timestamp(
            listing.get("inventoryObservedAt"),
            field="listing.inventoryObservedAt",
        )
        >= observation_cutoff
        and parse_strict_freshness_timestamp(
            listing.get("detailObservedAt"),
            field="listing.detailObservedAt",
        )
        >= observation_cutoff
        for listing in listings
    )


def inventory_only_full_scopes(data):
    """Return strictly complete inventory-only namespaces safe to reconcile.

    A namespace is included only when the artifact proves an unlimited,
    error-free sale+lease full enumeration.  This makes absence meaningful:
    provisional rows missing from that exact run may be retired from
    ``cre_source_index`` without making any claim about canonical listings.
    """

    scopes = []
    for source_key, definition in INVENTORY_ONLY_SOURCE_DEFINITIONS.items():
        try:
            scope = strict_full_source_scope(data, source_key)
        except ValueError:
            continue
        if any(
            listing.get("inventoryOnly") is not None
            and to_inventory_only_row(listing, scope["observed_at"]) is None
            for listing in scope["listings"]
        ):
            continue
        scopes.append(
            {
                **definition,
                "source_key": source_key,
                "observed_at": scope["observed_at"],
            }
        )
    return scopes


def is_daum_unknown_tenure(listing):
    evidence = listing.get("daumTenureEvidence")
    return (
        listing.get("sourceKey") == "daum-commercial"
        and listing.get("daumUnknownTenure") is True
        and isinstance(evidence, dict)
        and all(evidence.get(key) == "unknown" for key in ("inventory", "detail", "resolved"))
    )


def is_daum_title_fallback(listing):
    """Identify a source-corroborated sparse detail; admission still binds its proof."""
    if not isinstance(listing, dict) or listing.get("sourceKey") != "daum-commercial":
        return False
    if any(key in listing for key in ("daumTitleFallbackHistory", "latestDaumTitleFallbackObservation",
                                      "daumFreshnessOwner")):
        return False
    evidence, card = listing.get("daumTitleFallback"), listing.get("daumSearchCard")
    detail = listing.get("daumTitleFallbackDetail")
    if not isinstance(evidence, dict) or set(evidence) != {"cardTitle", "documentTitle"} or not isinstance(card, dict) or not isinstance(detail, dict):
        return False
    title = evidence.get("cardTitle")
    return (isinstance(title, str) and bool(title.strip()) and title == title.strip()
            and evidence.get("documentTitle") == f"{title} – Daum Commercial"
            and detail.get("titleFallback") == evidence
            and str(detail.get("postId")) == listing.get("daumPostId")
            and detail.get("observedCanonicalUrl") == listing.get("url")
            and detail.get("availableSpaceObservations") == listing.get("daumAvailableSpaceObservations")
            and detail.get("facts") == listing.get("detailFacts")
            and card.get("title") == listing.get("name") == title
            and listing.get("street") is None
            and card.get("url") == listing.get("url") == listing.get("canonicalUrl") == listing.get("daumObservedCanonicalUrl")
            and all(listing.get(key) is None for key in ("city", "state", "postalCode"))
            and listing.get("preserveChildCollections") is True
            and listing.get("detailObservedWithChildPreservation") is True)


def transaction_type_of(listing):
    if is_daum_unknown_tenure(listing):
        return None
    tt = (listing.get("transactionType") or "").lower()
    if "sale" in tt and ("lease" in tt or "let" in tt):
        return "sale_or_lease"
    mode = listing.get("transactionMode")
    return mode if mode in ("sale", "lease") else None


# ---------------------------------------------------------------------------
# Status normalization (change-tracking core; PURE-ADDITIVE)
#
# These symbols are imported by the change-tracking / monitor layer AND, since
# Phase-2 status activation (2026-06-13), by the production upsert path itself:
# to_row()/build_sql() now stage status, source_lastmod, and canonical_key.
# Design: cre-intelligence-system-design.md sections 6 and 12.5; board impact:
# cre-phase2-board-impact-2026-06-13.md.
#
# Two-tier read, modeled on transaction_type_of (read-explicit-then-fallback):
#   1. STATUS_SOURCE_PATHS gives an ordered list of dotted paths to each
#      source's native status signal, covering BOTH the flat listing dict and
#      the {primary, secondary_pass} dual shape produced by merge_rows().
#   2. STATUS_RULES is a conservative word-boundary TEXT fallback over only
#      title/name/headline/url-slug.
#
# Invariant: never default to "active". collect.ts prune() drops false/null
# (e.g. underContract:false, absent marcusFlags), so absence is NOT a status;
# norm_status() returns None when there is no signal. The INSERT path defaults
# to 'active' (COALESCE(status,'active')); the upsert UPDATE keeps existing
# status sticky (resetting only resurrected rows to 'active'); and a separate
# targeted UPDATE upgrades a row to its real signal when this run carries one.
# So a None here reads as "no opinion", never a downgrade to active (Choice a).
# ---------------------------------------------------------------------------

# Ordered word-boundary text -> canonical status. First match wins. Never
# produces "active" (active is the default elsewhere, never inferred here).
# Canonical statuses match the widened DB CHECK:
#   sold, under_contract, pending, leased, off_market.
STATUS_RULES = [
    (re.compile(r"\b(?:sold|closed)\b", re.I), "sold"),
    (
        re.compile(r"\b(?:under\s+contract|in\s+contract|under\s+offer)\b", re.I),
        "under_contract",
    ),
    (re.compile(r"\b(?:sale\s+pending|pending)\b", re.I), "pending"),
    (re.compile(r"\bleased\b", re.I), "leased"),
    (re.compile(r"\b(?:withdrawn|off\s+market)\b", re.I), "off_market"),
]

# Terminal statuses (a value here from EITHER dual pass wins over a
# non-terminal / None signal from the other pass).
_TERMINAL_STATUSES = {"sold", "under_contract", "pending", "leased", "off_market"}

# Explicit per-(sourceKey x raw_data-shape) status signal map (design 12.5).
# Each value is an ordered list of dotted paths into a single (flat) listing
# dict. norm_status() applies these paths to the flat dict AND to each of the
# {primary, secondary_pass} sub-passes. A path may resolve to a string (mapped
# through STATUS_RULES) or to a boolean signal (handled by _STATUS_BOOL_PATHS).
# Sources with NO native status get an empty list -> disappearance-only tier
# (norm_status returns None) so their rows are never mislabeled (notably CBRE's
# ~19k rows, which emit no status field).
STATUS_SOURCE_PATHS = {
    # Status-transition tier (native signal present in raw_data).
    "jll-investor": [
        "status",
        "jllInvestorSearchRow.status",
        "jllInvestorDetail.stageName",
    ],
    "nai-global": ["listingStatus"],
    "svn": ["closed", "underContract"],
    "lee-associates": ["closed", "underContract"],
    "faris-lee": ["closed", "underContract"],
    "fortis-net-lease": ["closed", "underContract"],
    "unique-properties": ["closed", "underContract"],
    "kiser-group": ["closed", "underContract"],
    "pinnacle-rea": ["closed", "underContract"],
    "cawley-chicago": ["closed", "underContract"],
    "bradford-allen": ["closed", "underContract"],
    "hudson-peters": ["closed", "underContract"],
    "gibson-commercial": ["closed", "underContract"],
    "leibsohn": ["closed", "underContract"],
    "nai-hiffman": ["closed", "underContract"],
    "nai-martens": ["closed", "underContract"],
    "bull-realty": ["closed", "underContract"],
    "tri-commercial": ["closed", "underContract"],
    "berger-commercial": ["closed", "underContract"],
    "nai-bergman": ["closed", "underContract"],
    "nai-isaac": ["closed", "underContract"],
    "trinity-partners": ["closed", "underContract"],
    "metro-commercial": ["closed", "underContract"],
    "33-realty": ["closed", "underContract"],
    "nai-hallmark": ["closed", "underContract"],
    "nai-plotkin": ["closed", "underContract"],
    "greysteel": ["closed", "underContract"],
    "nai-talcor": ["closed", "underContract"],
    "nai-dominion": ["closed", "underContract"],
    "mcgraw-commercial": ["closed", "underContract"],
    "colliers": ["status"],
    "cbre-dealflow": ["status", "cbreDealflowCard.status", "cbreDealflowDetail.status"],
    "cushman-wakefield": ["listingStatus", "rawCushmanApi.listing_status"],
    "colliers-main": ["status", "colliersMain.propertyStatus"],
    "matthews": ["statusBadge"],
    "franklin-street": ["rawBuildout.closed", "rawBuildout.under_contract"],
    "srs": ["statusBadge"],
    "hanley": ["statusBadge"],
    # Freshness-only flags, NOT terminal -> explicitly map to no signal.
    "marcus-millichap": [],
    # Disappearance-only tier (no native status field; lifecycle = vanishing).
    "cbre": [],
    "jll": [],
    "newmark": [],
    "avison-young": [],
    "savills": [],
    "transwestern": [],
    "kidder-mathews": [],
    "interra-realty": ["statusBadge"],
    "essex-realty": ["statusBadge"],
    "pyramid-brokerage": [],
    "daum-commercial": [],
    "foundry-commercial": ["statusBadge"],
    "lyon-stahl": ["statusBadge"],
}

# Phase-2 data-lift: a UNIVERSAL leading status path read for EVERY source
# before its per-source STATUS_SOURCE_PATHS list. Adapters surface a source
# status badge as `statusBadge`. Monitor enumeration stays byte-identical for a
# per-source reason, NOT a single blanket gate: newmark emits statusBadge only on
# the full path (gated behind `!monitor`, like its media/links promotion);
# buildout's badge is derived from the native `underContract` field that already
# drove norm_status pre-diff, so the monitor artifact's status value is unchanged;
# colliers-main monitor emits a sparse {id,url,lastmod} object that never carries
# the badge; jll / jll-investor / colliers-ST monitor return []. norm_status maps
# the badge through STATUS_RULES; the value is STILL subject to the OPT-IN,
# default-OFF activation gate (apply_status_activation_gate), so a badge NEVER
# auto-activates and is NEVER written directly to cre_listings.status. Kept
# SEPARATE from STATUS_SOURCE_PATHS (rather than prepended to every list) so the
# disappearance-only sources keep their literal [] classification (a source with
# no badge contributes no signal, exactly as before).
_STATUS_UNIVERSAL_PATHS = ["statusBadge"]

# Boolean status signals: a path that resolves to True maps to this canonical
# token (then run through STATUS_RULES); False/None contributes no signal
# (prune() has already stripped False, so absence is normal).
_STATUS_BOOL_PATHS = {
    "closed": "closed",
    "underContract": "under contract",
}

# Text fields scanned by the conservative fallback. Never the whole blob.
_STATUS_TEXT_FIELDS = ("title", "name", "headline")


def _dig(obj, dotted_path):
    """Resolve a dotted path against a dict, returning None if any hop misses."""
    cur = obj
    for part in dotted_path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def _status_from_signal(value):
    """Map one resolved string signal to a canonical status, or None.

    Boolean source signals (closed/underContract) are coerced to their
    canonical token by the caller before reaching here.
    """
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, str):
        value = str(value)
    s = value.strip()
    if not s:
        return None
    for rx, canonical in STATUS_RULES:
        if rx.search(s):
            return canonical
    return None


def _explicit_status_from_pass(sub, paths):
    """Best canonical status from one flat sub-pass given its source paths.

    A terminal status wins immediately; otherwise keep scanning the ordered
    paths. Boolean paths (closed/underContract) are coerced to their canonical
    token before STATUS_RULES.
    """
    if not isinstance(sub, dict):
        return None
    best = None
    for path in paths:
        raw = _dig(sub, path)
        if raw is None:
            continue
        if isinstance(raw, bool):
            if not raw:
                continue
            raw = _STATUS_BOOL_PATHS.get(path.split(".")[-1])
            if raw is None:
                continue
        status = _status_from_signal(raw)
        if status in _TERMINAL_STATUSES:
            return status
        if status and best is None:
            best = status
    return best


def _text_status_from_pass(sub):
    """Conservative word-boundary status scan of only title/name/headline/slug."""
    if not isinstance(sub, dict):
        return None
    for field in _STATUS_TEXT_FIELDS:
        v = sub.get(field)
        if isinstance(v, str) and v.strip():
            status = _status_from_signal(v)
            if status:
                return status
    url = sub.get("url")
    if isinstance(url, str) and url:
        slug = url.rsplit("/", 1)[-1].split("?")[0].replace("-", " ").replace("_", " ")
        status = _status_from_signal(slug)
        if status:
            return status
    return None


def norm_status(listing) -> "Optional[str]":
    """Canonical listing status, or None when there is no signal.

    Mirrors transaction_type_of's read-explicit-then-fallback shape:
      (a) read the source's native status via STATUS_SOURCE_PATHS, handling
          both the flat dict and the {primary, secondary_pass} dual shape; a
          terminal status from EITHER pass wins;
      (b) otherwise a conservative word-boundary scan of title/name/headline/
          url-slug only (never the whole blob);
      (c) otherwise None.

    Never returns "active": absence is no opinion, not a downgrade. prune()
    drops false/null upstream, so a missing flag must not be read as a status.
    """
    if not isinstance(listing, dict):
        return None
    source_key = listing.get("sourceKey")
    # The universal `statusBadge` path is read first for EVERY source (Phase-2
    # data-lift), then the source's native paths. A disappearance-only source
    # with no badge yields the same result as before (paths effectively empty).
    paths = _STATUS_UNIVERSAL_PATHS + STATUS_SOURCE_PATHS.get(source_key, [])

    # Both raw_data shapes: flat listing, plus dual {primary, secondary_pass}.
    subs = [listing]
    for nested_key in ("primary", "secondary_pass"):
        nested = listing.get(nested_key)
        if isinstance(nested, dict):
            subs.append(nested)

    # (a) Explicit native status. Terminal from any pass wins immediately.
    best_explicit = None
    if paths:
        for sub in subs:
            status = _explicit_status_from_pass(sub, paths)
            if status in _TERMINAL_STATUSES:
                return status
            if status and best_explicit is None:
                best_explicit = status
        if best_explicit is not None:
            return best_explicit

    # (b) Conservative text fallback over scoped fields only.
    for sub in subs:
        status = _text_status_from_pass(sub)
        if status:
            return status

    # (c) No signal: None, never "active".
    return None


def _canonical_key(listing) -> "Optional[str]":
    """Advisory re-listing key: lower(address)|state[|round(lat,4)].

    Geo-bearing rows use lower(trimmed address)|state|round(lat,4); geoless
    rows (e.g. all jll-investor) degrade to lower(address)|state only. Returns
    None when there is no address. Advisory only (design section 6, item 5).
    """
    if not isinstance(listing, dict):
        return None
    address = listing.get("address") or listing.get("street")
    if not isinstance(address, str) or not address.strip():
        return None
    addr = address.strip().lower()
    state = listing.get("state")
    state_part = state.strip().lower() if isinstance(state, str) else ""
    key = f"{addr}|{state_part}"
    lat = listing.get("lat")
    if lat is None:
        lat = listing.get("latitude")
    if isinstance(lat, (int, float)) and not isinstance(lat, bool):
        key = f"{key}|{round(float(lat), 4)}"
    return key


# PostgreSQL timestamptz input accepts a UTC offset of whole seconds up to
# 15:59:59 either way; Python's fromisoformat accepts up to 23:59:59.999999.
POSTGRES_MAX_UTC_OFFSET = timedelta(hours=15, minutes=59, seconds=59)


def _postgres_accepts_utc_offset(parsed):
    offset = parsed.utcoffset()
    return offset is None or (
        offset.microseconds == 0 and abs(offset) <= POSTGRES_MAX_UTC_OFFSET
    )


def parse_source_lastmod(value):
    """Parse a source lastmod / dateModified string to a full-precision ISO-8601
    string (timestamptz-castable), or None. Never day-truncates: whatever
    precision the source carries is preserved. Returns None when unparseable or
    when its UTC offset is one PostgreSQL timestamptz input rejects.

    Single source of truth for source_lastmod across the ingest upsert and the
    observe-only monitor (cre_monitor imports this so the two agree exactly).
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    candidate = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        pass
    else:
        return parsed.isoformat() if _postgres_accepts_utc_offset(parsed) else None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?", s)
    if m:
        cand = m.group(0).replace(" ", "T")
        try:
            datetime.fromisoformat(
                cand
            )  # reject out-of-range month/day/hour (e.g. 2024-13-45)
            return cand
        except ValueError:
            return None
    return None


def parse_strict_freshness_timestamp(value, *, field):
    """Parse a strict freshness timestamp as an absolute UTC instant."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty ISO-8601 timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} is not valid ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def validate_matthews_targeted_claims(claims, *, now=None):
    """Validate a caller-owned batch, never treating queue time as observation."""
    current = now or datetime.now(timezone.utc)
    context = (
        claims.get("matthewsTargetedRefresh") if isinstance(claims, dict) else None
    )
    if (
        not isinstance(context, dict)
        or set(context) != {"sourceKey", "generationId", "generationStartedAt"}
        or context["sourceKey"] != "matthews"
    ):
        raise ValueError("targeted Matthews caller context is invalid")
    if not re.fullmatch(
        r"matthews-targeted-[0-9a-f]{32}", context["generationId"] or ""
    ):
        raise ValueError("targeted Matthews caller generation is invalid")
    boundary = parse_strict_freshness_timestamp(
        context["generationStartedAt"], field="targeted generation start"
    )
    if not 0 <= (current - boundary).total_seconds() <= 600:
        raise ValueError("targeted Matthews caller boundary is stale or future")
    items = claims.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise ValueError("targeted Matthews caller selection is invalid")
    identities, urls, claim_ids = set(), set(), set()
    for item in items:
        if not isinstance(item, dict) or item.get("sourceKey") != "matthews":
            raise ValueError("targeted Matthews caller source is invalid")
        identity, url = item.get("externalId"), item.get("url")
        if not isinstance(identity, str) or not isinstance(url, str):
            raise ValueError("targeted Matthews caller identity is invalid")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "www.matthews.com"
            or parsed.query
            or parsed.fragment
            or not re.fullmatch(r"/properties/[^/]+", parsed.path)
            or re.sub(r"%[0-9A-Fa-f]{2}", lambda m: m[0].lower(), parsed.path[12:])
            != identity
            or any(ord(c) < 33 or ord(c) == 127 for c in url)
        ):
            raise ValueError("targeted Matthews caller URL is invalid")
        try:
            claim_id = str(uuid.UUID(item.get("claimId", "")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("targeted Matthews claim witness is invalid") from exc
        claimed = parse_strict_freshness_timestamp(
            item.get("claimedAt"), field="claim witness"
        )
        if (
            not -MAX_FUTURE_CLOCK_SKEW.total_seconds()
            <= (current - claimed).total_seconds()
            < 3600
        ):
            raise ValueError("targeted Matthews claim witness is expired")
        if (
            identity in identities
            or url in urls
            or claim_id in claim_ids
            or item.get("transaction") not in (None, "sale", "lease")
        ):
            raise ValueError("targeted Matthews caller selection is ambiguous")
        identities.add(identity)
        urls.add(url)
        claim_ids.add(claim_id)
    return context


def validate_matthews_targeted_artifact(data, claims, *, now=None):
    """Bind strict partial output to the worker's actual selection and boundary."""
    context = validate_matthews_targeted_claims(claims, now=now)
    meta = data.get("runMeta") if isinstance(data, dict) else None
    if (
        not isinstance(meta, dict)
        or meta.get("mode") != "enrich"
        or meta.get("matthewsTargetedRefresh") != context
    ):
        raise ValueError("targeted Matthews artifact is not caller-bound")
    freshness = meta.get("freshness")
    if (
        not isinstance(freshness, dict)
        or freshness.get("generationId") != context["generationId"]
        or freshness.get("generationStartedAt") != context["generationStartedAt"]
    ):
        raise ValueError("targeted Matthews freshness is not caller-bound")
    validate_strict_artifact_freshness(data, require_strict_freshness=True, now=now)
    listings, sources = data.get("listings"), data.get("sources")
    if (
        not isinstance(listings, list)
        or not isinstance(sources, list)
        or len(sources) != 1
    ):
        raise ValueError("targeted Matthews source receipt is invalid")
    source = sources[0]
    if (
        not isinstance(source, dict)
        or source.get("sourceKey") != "matthews"
        or source.get("supported") is not True
        or source.get("enricher") != "bespoke"
        or source.get("error")
        or source.get("truncated")
        or type(source.get("requested")) is not int
        or source["requested"] != len(claims["items"])
        or type(source.get("listingsCollected")) is not int
        or source["listingsCollected"] != len(listings)
    ):
        raise ValueError("targeted Matthews source counts are invalid")
    selected = {item["externalId"]: item for item in claims["items"]}
    seen = set()
    for listing in listings:
        identity = listing.get("id")
        item = selected.get(identity)
        if (
            item is None
            or identity in seen
            or listing.get("sourceKey") != "matthews"
            or listing.get("url") != item["url"]
            or listing.get("canonicalUrl") != item["url"]
        ):
            raise ValueError("targeted Matthews emitted identity is invalid")
        tenure = (
            "lease" if re.search(r"/properties/leasing-", item["url"], re.I) else "sale"
        )
        if (
            listing.get("transactionMode") != tenure
            or listing.get("transactionType")
            != ("Lease" if tenure == "lease" else "Sale")
            or item.get("transaction") not in (None, tenure)
        ):
            raise ValueError("targeted Matthews emitted tenure is invalid")
        provenance = listing["freshnessProvenance"]
        if (
            provenance.get("method") != "matthews_canonical_detail"
            or provenance.get("identityMethod") != "canonical_property_url"
        ):
            raise ValueError("targeted Matthews provider identity proof is invalid")
        if parse_strict_freshness_timestamp(
            listing["inventoryObservedAt"], field="inventory"
        ) > parse_strict_freshness_timestamp(
            listing["detailObservedAt"], field="detail"
        ):
            raise ValueError(
                "targeted Matthews inventory follows its detail observation"
            )
        seen.add(identity)
    return listings


def matthews_targeted_sql_context(data, claims, *, now=None):
    listings = validate_matthews_targeted_artifact(data, claims, now=now)
    selected = {item["externalId"]: item for item in claims["items"]}
    return [
        {
            **selected[row["id"]],
            "inventoryObservedAt": row["inventoryObservedAt"],
            "detailObservedAt": row["detailObservedAt"],
            "canonicalUrl": row["canonicalUrl"],
            "transactionMode": row["transactionMode"],
            "generationId": claims["matthewsTargetedRefresh"]["generationId"],
        }
        for row in listings
    ]


def _matthews_enrichment_preserves_collections(listing):
    """Match the SQL's recursive true/string-true preservation markers."""
    pending = [(listing, False)]
    while pending:
        value, marker = pending.pop()
        if marker and (value is True or value == "true"):
            return True
        if isinstance(value, dict):
            pending.extend(
                (
                    child,
                    key in {"preserveChildCollections", "preserveContactCollections"},
                )
                for key, child in value.items()
            )
        elif isinstance(value, list):
            # Lax JSONPath comparisons also unwrap arrays at the marker value.
            pending.extend((child, marker) for child in value)
    return False


def validate_hanley_enrichment_artifact(data, *, now=None):
    """Ordinary Hanley refreshes retain children and source-backed identity.

    This is not a strict-generation/full-source completion certificate.
    """
    run_meta = data.get("runMeta")
    if not isinstance(run_meta, dict) or run_meta.get("mode") != "enrich":
        return
    latest_allowed = (now or datetime.now(timezone.utc)) + MAX_FUTURE_CLOCK_SKEW
    for listing in data.get("listings") or []:
        if not isinstance(listing, dict) or listing.get("sourceKey") != "hanley":
            continue
        raw = listing.get("rawHanley")
        raw_id = raw.get("id") if isinstance(raw, dict) else None
        identity = (
            str(raw_id).strip()
            if isinstance(raw_id, (str, int, float)) and not isinstance(raw_id, bool)
            else ""
        )
        url = f"https://hanleyinvestmentgroup.com/listings/?id={identity}"
        provenance = listing.get("freshnessProvenance")
        if (
            listing.get("preserveChildCollections") is not True
            or not identity
            or listing.get("id") != identity
            or listing.get("url") != url
            or listing.get("canonicalUrl") != url
            or not str(raw.get("visibility") or "").strip().lower().startswith("public")
            or not isinstance(provenance, dict)
            or provenance.get("detailScope") != "authoritative_inventory_feed"
            or provenance.get("method") != "hanley_embedded_inventory_feed"
        ):
            raise ValueError(
                "Hanley enrichment requires child-preserving authoritative feed identity"
            )
        try:
            observed = parse_strict_freshness_timestamp(
                listing.get("inventoryObservedAt"),
                field="Hanley enrichment inventoryObservedAt",
            )
        except ValueError as exc:
            raise ValueError(
                f"Hanley enrichment requires an actual inventory observation: {exc}"
            ) from exc
        if observed > latest_allowed:
            raise ValueError(
                "Hanley enrichment inventory observation exceeds clock-skew allowance"
            )


def validate_strict_artifact_freshness(
    data,
    *,
    require_strict_freshness=False,
    now=None,
    pyramid_incomplete_ids=frozenset(),
):
    """Reject a strict refresh artifact whose rows do not prove observation time.

    Artifact completion time is intentionally not evidence that a detail page
    was observed. Buildout is the one explicit exception because its paginated
    inventory feed is the authoritative listing payload.
    """
    require_canonical_artifact(data)
    run_meta = data.get("runMeta")
    freshness = run_meta.get("freshness") if isinstance(run_meta, dict) else None
    matthews_enrichment = (
        isinstance(run_meta, dict)
        and run_meta.get("mode") == "enrich"
        and any(
            isinstance(listing, dict) and listing.get("sourceKey") == "matthews"
            for listing in (data.get("listings") or [])
        )
    )
    # A successful partial detail replaces raw_data. Do not admit a Matthews
    # queue result that would discard inventory/generation proof on that path.
    require_strict_freshness = require_strict_freshness or matthews_enrichment
    artifact_is_strict = (
        isinstance(freshness, dict) and freshness.get("requireFreshDetails") is True
    )
    if require_strict_freshness and not artifact_is_strict:
        raise ValueError(
            "strict freshness is explicitly required but the artifact "
            "does not assert requireFreshDetails=true"
        )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    validate_hanley_enrichment_artifact(data, now=current)
    latest_allowed = current + MAX_FUTURE_CLOCK_SKEW
    for field in ("startedAt", "finishedAt"):
        value = run_meta.get(field) if isinstance(run_meta, dict) else None
        if value is None:
            continue
        artifact_timestamp = parse_strict_freshness_timestamp(
            value,
            field=f"runMeta.{field}",
        )
        if artifact_timestamp > latest_allowed:
            raise ValueError(
                f"runMeta.{field} exceeds the 5-minute clock-skew allowance"
            )
    for index, listing in enumerate(data.get("listings") or []):
        if not isinstance(listing, dict):
            continue
        observation_fields = [
            ("inventoryObservedAt", listing.get("inventoryObservedAt")),
            ("detailObservedAt", listing.get("detailObservedAt")),
        ]
        provenance = listing.get("freshnessProvenance")
        if isinstance(provenance, dict):
            observation_fields.append(
                (
                    "freshnessProvenance.validatedAt",
                    provenance.get("validatedAt"),
                )
            )
        for field, value in observation_fields:
            if value is None:
                continue
            observed = parse_strict_freshness_timestamp(
                value,
                field=f"listings[{index}].{field}",
            )
            if observed > latest_allowed:
                raise ValueError(
                    f"listings[{index}].{field} exceeds "
                    "the 5-minute clock-skew allowance"
                )
    if not artifact_is_strict:
        return
    generation_id = freshness.get("generationId")
    if not isinstance(generation_id, str) or not generation_id.strip():
        raise ValueError("strict freshness artifact lacks a valid generation id/start")
    boundary = parse_strict_freshness_timestamp(
        freshness.get("generationStartedAt"),
        field="runMeta.freshness.generationStartedAt",
    )
    if boundary > latest_allowed:
        raise ValueError(
            "runMeta.freshness.generationStartedAt exceeds "
            "the 5-minute clock-skew allowance"
        )
    for index, listing in enumerate(data.get("listings") or []):
        if not isinstance(listing, dict):
            raise ValueError(f"strict freshness listings[{index}] is not an object")
        # Provider cards in an explicit inventory-only namespace are not
        # canonical listing rows. Their full-scope reconciliation is proved in
        # the source-index lane, not by canonical detail evidence.
        if (
            matthews_enrichment
            and listing.get("sourceKey") == "matthews"
            and listing.get("inventoryOnly") is not None
        ):
            raise ValueError(
                f"Matthews enrichment listings[{index}] must be canonical detail"
            )
        if (
            matthews_enrichment
            and listing.get("sourceKey") == "matthews"
            and _matthews_enrichment_preserves_collections(listing)
        ):
            raise ValueError(
                f"Matthews enrichment listings[{index}] must not preserve collections"
            )
        if listing.get("inventoryOnly") is not None:
            continue
        provenance = listing.get("freshnessProvenance")
        if not isinstance(provenance, dict):
            raise ValueError(f"strict freshness listings[{index}] lacks provenance")
        if (
            matthews_enrichment
            and listing.get("sourceKey") == "matthews"
            and provenance.get("detailScope") != "detail_page"
        ):
            raise ValueError(
                f"Matthews enrichment listings[{index}] lacks detail_page scope"
            )
        if (
            matthews_enrichment
            and listing.get("sourceKey") == "matthews"
            and provenance.get("cacheDisposition") != "live"
        ):
            raise ValueError(
                f"Matthews enrichment listings[{index}] lacks live detail evidence"
            )
        if provenance.get("generationId") != generation_id:
            raise ValueError(
                f"strict freshness listings[{index}] has the wrong generation"
            )
        if listing.get("detailError"):
            raise ValueError(
                f"strict freshness listings[{index}] has incomplete detail"
            )
        inventory_observed = parse_strict_freshness_timestamp(
            listing.get("inventoryObservedAt"),
            field=f"listings[{index}].inventoryObservedAt",
        )
        if inventory_observed < boundary:
            raise ValueError(f"strict freshness listings[{index}] has stale inventory")
        if inventory_observed > latest_allowed:
            raise ValueError(
                f"strict freshness listings[{index}] inventory observation "
                "exceeds the 5-minute clock-skew allowance"
            )
        source_key = listing.get("sourceKey")
        preserves_children = listing.get("preserveChildCollections") is True
        preserves_contacts = listing.get("preserveContactCollections") is True
        if source_key in AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS:
            if provenance.get("detailScope") != "authoritative_inventory_feed":
                raise ValueError(
                    f"strict freshness listings[{index}] lacks authoritative feed provenance"
                )
            if source_key in CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS:
                if not preserves_children:
                    raise ValueError(
                        f"strict freshness listings[{index}] must preserve child collections"
                    )
            elif preserves_children:
                raise ValueError(
                    f"strict freshness listings[{index}] must not preserve child collections"
                )
            continue
        if source_key in CHILD_PRESERVING_STRICT_DETAIL_SOURCE_KEYS:
            if not jll_structured_child_preservation_is_valid(listing):
                raise ValueError(
                    f"strict freshness listings[{index}] must preserve child collections"
                )
        elif preserves_children and not (
            source_key == "pyramid-brokerage"
            and (listing.get("wordpressRecord") or {}).get("id") in pyramid_incomplete_ids
            and listing.get("detailObservedWithChildPreservation") is True
            and bool((listing.get("missingFieldEvidence") or {}).get("fields"))
        ) and not (
            is_daum_unknown_tenure(listing)
            and listing.get("detailObservedWithChildPreservation") is True
        ) and not (
            is_daum_title_fallback(listing)
        ):
            raise ValueError(
                f"strict freshness listings[{index}] must not preserve child collections"
            )
        if preserves_contacts and not colliers_contact_preservation_is_valid(listing):
            raise ValueError(
                f"strict freshness listings[{index}] has invalid contact preservation"
            )
        detail_value = listing.get("detailObservedAt")
        if provenance.get("cacheDisposition") == "source_revision_cache":
            detail_value = provenance.get("validatedAt")
        if not detail_value:
            raise ValueError(f"strict freshness listings[{index}] has stale detail")
        detail_observed = parse_strict_freshness_timestamp(
            detail_value,
            field=(
                f"listings[{index}].freshnessProvenance.validatedAt"
                if provenance.get("cacheDisposition") == "source_revision_cache"
                else f"listings[{index}].detailObservedAt"
            ),
        )
        if detail_observed < boundary:
            raise ValueError(f"strict freshness listings[{index}] has stale detail")
        if detail_observed > latest_allowed:
            raise ValueError(
                f"strict freshness listings[{index}] detail observation "
                "exceeds the 5-minute clock-skew allowance"
            )


def jll_structured_child_preservation_is_valid(listing):
    """Validate the narrow live JLL structured-detail preservation contract."""
    if not isinstance(listing, dict):
        return False
    if listing.get("sourceKey") != "jll-investor":
        return False
    if listing.get("preserveChildCollections") is not True:
        return False
    if listing.get("detailObservedWithChildPreservation") is not True:
        return False
    provenance = listing.get("freshnessProvenance")
    detail = listing.get("jllInvestorDetail")
    scrape = detail.get("scrape") if isinstance(detail, dict) else None
    photos = listing.get("photos")
    external_id = listing.get("id")
    if photos is None:
        photos = []
    elif not isinstance(photos, list):
        return False
    for url in photos:
        if not isinstance(url, str):
            return False
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                return False
        except ValueError:
            return False
    return (
        isinstance(provenance, dict)
        and provenance.get("detailScope") == "detail_page"
        and provenance.get("method") == "jll_investor_next_data_detail"
        and provenance.get("cacheDisposition") == "live"
        and isinstance(detail, dict)
        and detail.get("id") == external_id
        and isinstance(external_id, str)
        and re.fullmatch(r"006[A-Za-z0-9]{15}", external_id) is not None
        and isinstance(scrape, dict)
        and scrape.get("rawHtmlLength") == 0
        and scrape.get("markdownLength") == 0
        and scrape.get("linkCount") == 0
    )


def group_source_lastmod(flat_listings):
    """First non-None parsed lastmod across a group's FLAT listings, preferring
    lastUpdated then dateModified. Mirrors the first-non-None rule used for
    canonical_key (within a sale+lease group these values agree)."""
    for listing in flat_listings:
        for field in ("lastUpdated", "dateModified"):
            parsed = parse_source_lastmod(listing.get(field))
            if parsed:
                return parsed
    return None


def canonical_cushman_identity_url(url):
    """Return the URL-v1 identity input for one Cushman property.

    Cushman's public search API GUID rotates independently of the public
    property URL. Identity therefore uses the normalized HTTPS property URL,
    while the GUID remains in raw_data as provider provenance.
    """
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").lower()
        if host in {"sitecore-www.cushmanwakefield.com", CUSHMAN_AZURE_HOST}:
            host = CUSHMAN_CANONICAL_HOST
        if (
            parsed.scheme.lower() != "https"
            or host not in {CUSHMAN_CANONICAL_HOST, CUSHMAN_ONECAP_HOST}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
        ):
            return None
    except ValueError:
        return None
    path = parsed.path.rstrip("/") or "/"
    query = ""
    if host == CUSHMAN_ONECAP_HOST:
        record_ids = [
            re.sub(r"\s+", " ", value).strip()
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key == "recordId"
        ]
        if len(record_ids) != 1:
            return None
        record_id = record_ids[0]
        if not record_id:
            return None
        # Use an explicit byte-level encoding shared with TypeScript. Python's
        # urllib and WHATWG URLSearchParams disagree about whether "~" is
        # escaped, which would otherwise produce different identity hashes.
        encoded_record_id = "".join(
            chr(byte)
            if (
                ord("A") <= byte <= ord("Z")
                or ord("a") <= byte <= ord("z")
                or ord("0") <= byte <= ord("9")
                or byte in {ord("-"), ord("_"), ord(".")}
            )
            else f"%{byte:02X}"
            for byte in record_id.encode("utf-8")
        )
        query = f"recordId={encoded_record_id}"
    return urlunsplit(("https", host, path, query, ""))


def cushman_canonical_external_id(url):
    identity_url = canonical_cushman_identity_url(url)
    if identity_url is None:
        return None
    digest = hashlib.sha256(identity_url.encode("utf-8")).hexdigest()[:32]
    return f"url:v1:{digest}"


_JLL_PRICE_CONTROL_CLASSES = {"absent", "visible", "withheld", "unknown"}
_JLL_PRICE_SOURCE_SHAPES = {
    "absent",
    "legacy_string",
    "numeric_string",
    "bare_number",
    "structured",
    "unsupported",
}
_JLL_WITHHELD_MARKER = "jllPriceWithheld"
_JLL_PRICE_DERIVED_STAGING_COLUMNS = frozenset(
    {
        "sale_price_usd",
        "sale_price_per_sf",
        "lease_rate_min",
        "lease_rate_max",
        "lease_rate_type",
        "cap_rate",
        "noi",
        "gross_revenue",
        "price_per_unit",
        "grm",
        "price_per_acre",
        "revpar",
    }
)
_JLL_SAFE_CONTROL_KEYS = frozenset(
    {"hideprice", "pricewithholdingcontrol", _JLL_WITHHELD_MARKER.casefold()}
)
_JLL_DIRECT_PRICE_KEYS = frozenset(
    {
        "askingprice",
        "leaseratemax",
        "leaseratemin",
        "leaseratetext",
        "leaseratetype",
        "price",
        "priceperacre",
        "priceperunit",
        "pricing",
        "saleprice",
        "salepricepersf",
        "salepricetext",
        "salepriceusd",
    }
)
_JLL_FREE_TEXT_KEYS = frozenset({"description", "highlights", "markdown", "summary"})
_JLL_SENSITIVE_PARENT_CHILDREN = {
    "financials": frozenset({"amount"}),
    "futureeconomics": frozenset({"consideration"}),
    "dealeconomics": frozenset({"amount"}),
}
_JLL_MONEY_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_JLL_CURRENCY_CODE = (
    r"usd|cad|eur|gbp|jpy|aud|nzd|chf|hkd|sgd|cny|rmb|inr|mxn|brl|"
    r"krw|rub|aed|sar|sek|nok|dkk|pln|try|zar"
)
_JLL_MONEY_UNIT = r"(?:mm|million(?:s)?|k|m|b)"
_JLL_MONEY_TOKEN = re.compile(
    rf"(?i)(?:(?:\b(?:{_JLL_CURRENCY_CODE})\b\s*)|(?:us\$|c\$|a\$)|[$€£¥])\s*{_JLL_MONEY_AMOUNT}"
    rf"(?:\s*{_JLL_MONEY_UNIT})?(?:\s*/\s*[a-z. ]+)?"
)
_JLL_MONEY_SUFFIX = re.compile(
    rf"(?i)\b{_JLL_MONEY_AMOUNT}(?:\s*{_JLL_MONEY_UNIT})?\s*"
    rf"(?:\b(?:{_JLL_CURRENCY_CODE})\b|(?:us\$|c\$|a\$)|[$€£¥])"
)
_JLL_LABELLED_PRICE = re.compile(
    r"(?i)(\b(?:asking(?:\s+(?:price|rate|rent|consideration))?|"
    r"(?:list|sale|lease|rental)\s*(?:price|rate|rent|consideration)|"
    r"price|rate|rent|consideration)\s*[:=\-]?\s*)"
    rf"(?:(?:\b(?:{_JLL_CURRENCY_CODE})\b\s*|(?:us\$|c\$|a\$)|[$€£¥])?\s*"
    rf"{_JLL_MONEY_AMOUNT}(?:\s*{_JLL_MONEY_UNIT})?"
    rf"(?:\s*(?:\b(?:{_JLL_CURRENCY_CODE})\b|[$€£¥]))?(?:\s*/\s*[a-z. ]+)?)"
)

# PostgreSQL's ARE dialect differs from Python's regex dialect, so the
# additive child cleanup uses this deliberately small equivalent rather than
# interpolating the Python patterns.  It recognizes the same three disclosure
# shapes: a currency-prefixed amount, an amount with a currency suffix, or an
# explicitly labelled amount.  It deliberately does not treat bare ``3M``,
# ``3B``, or ``500K SF`` as money.
_JLL_SQL_MONEY_AMOUNT = r"[0-9][0-9,]*([.][0-9]+)?"
_JLL_SQL_CURRENCY_CODE = (
    r"(usd|cad|eur|gbp|jpy|aud|nzd|chf|hkd|sgd|cny|rmb|inr|mxn|brl|"
    r"krw|rub|aed|sar|sek|nok|dkk|pln|try|zar)"
)
_JLL_SQL_CURRENCY_PREFIX = (
    rf"({_JLL_SQL_CURRENCY_CODE}($|[^[:alnum:]_])[[:space:]]*|us[$]|c[$]|a[$]|[$€£¥])"
)
_JLL_SQL_CURRENCY_SUFFIX = (
    rf"({_JLL_SQL_CURRENCY_CODE}($|[^[:alnum:]_])|us[$]|c[$]|a[$]|[$€£¥])"
)
_JLL_SQL_MONEY_UNIT = r"(mm|millions?|k|m|b)"
_JLL_SQL_PRICE_LABEL = (
    r"(asking([[:space:]]+(price|rate|rent|consideration))?|"
    r"(list|sale|lease|rental)[[:space:]]*(price|rate|rent|consideration)|"
    r"price|rate|rent|consideration)"
)
_JLL_SQL_HIDDEN_LABEL_DISCLOSURE = (
    rf"(^|[^[:alnum:]_]){_JLL_SQL_CURRENCY_PREFIX}[[:space:]]*"
    rf"{_JLL_SQL_MONEY_AMOUNT}[[:space:]]*{_JLL_SQL_MONEY_UNIT}?"
    rf"|(^|[^[:alnum:]_]){_JLL_SQL_MONEY_AMOUNT}[[:space:]]*{_JLL_SQL_MONEY_UNIT}?"
    rf"[[:space:]]*{_JLL_SQL_CURRENCY_SUFFIX}"
    rf"|(^|[^[:alnum:]_]){_JLL_SQL_PRICE_LABEL}[[:space:]]*[:=-]?[[:space:]]*"
    rf"{_JLL_SQL_CURRENCY_PREFIX}?[[:space:]]*{_JLL_SQL_MONEY_AMOUNT}"
    rf"[[:space:]]*{_JLL_SQL_MONEY_UNIT}?"
)


def _jll_hidden_label_sql(column):
    """Return the SQL-ARE predicate for a persisted JLL display label."""
    return f"({column} ~* {sql_lit(_JLL_SQL_HIDDEN_LABEL_DISCLOSURE)})"


def _safe_jll_pricing(value):
    """Retain JLL price provenance without storing withheld price values."""
    if not isinstance(value, dict):
        return None
    visibility = value.get("visibility")
    if visibility not in {"visible", "withheld"}:
        return None
    controls = {
        key: value.get(key)
        for key in ("searchWithholdingControl", "detailWithholdingControl")
    }
    if not all(control in _JLL_PRICE_CONTROL_CLASSES for control in controls.values()):
        return None
    # A visible envelope cannot coexist with a hidden or unparseable control.
    # Treat that contradictory provider state as unsafe rather than admitting a
    # numeric value into staging on the basis of its self-declared visibility.
    if visibility == "visible" and any(
        control in {"withheld", "unknown"} for control in controls.values()
    ):
        return None
    safe = {"visibility": visibility, **controls}
    for side in ("sale", "lease"):
        candidate = value.get(side)
        if not isinstance(candidate, dict):
            return None
        source_shape = candidate.get("sourceShape")
        normalization = candidate.get("normalization")
        if source_shape not in _JLL_PRICE_SOURCE_SHAPES or normalization not in {
            "available",
            "unavailable",
            "redacted",
        }:
            return None
        item = {"sourceShape": source_shape}
        if visibility == "withheld":
            item["normalization"] = "redacted"
        elif normalization == "available":
            text = clean_text(candidate.get("normalizedText"), 256)
            amount = num_or_none(candidate.get("normalizedAmount"), lo=0, hi=1e11)
            if text is None or amount is None:
                return None
            item.update(
                {
                    "normalization": "available",
                    "normalizedText": text,
                    "normalizedAmount": amount,
                    "currency": clean_text(candidate.get("currency"), 16),
                    "unit": clean_text(candidate.get("unit"), 64),
                }
            )
        else:
            item["normalization"] = "unavailable"
        safe[side] = item
    return safe


def _redact_jll_free_text(value):
    """Keep prose but remove explicit monetary and labelled price disclosures."""
    if not isinstance(value, str):
        return value
    value = _JLL_MONEY_TOKEN.sub("[redacted]", value)
    value = _JLL_LABELLED_PRICE.sub(r"\1[redacted]", value)
    return _JLL_MONEY_SUFFIX.sub("[redacted]", value)


def _jll_text_has_monetary_disclosure(value):
    return isinstance(value, str) and bool(
        _JLL_MONEY_TOKEN.search(value) or _JLL_MONEY_SUFFIX.search(value)
    )


def _redact_jll_price_values(value, *, parent_key=None):
    """Apply the narrow JLL withheld-price raw-retention contract.

    Withholding removes known price schema fields and money disclosures in the
    documented prose fields.  It deliberately does not use substring matching:
    a field such as ``currentTenants`` is unrelated provenance and must survive.
    ``financials.amount`` is explicitly treated as a price payload because that
    shape is emitted by legacy JLL detail records.
    """
    if isinstance(value, list):
        return [_redact_jll_price_values(item, parent_key=parent_key) for item in value]
    if not isinstance(value, dict):
        return value
    redacted = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        normalized_key = key.casefold()
        normalized_parent = (
            parent_key.casefold() if isinstance(parent_key, str) else None
        )
        if (
            normalized_key in _JLL_DIRECT_PRICE_KEYS
            and normalized_key not in _JLL_SAFE_CONTROL_KEYS
        ):
            continue
        if normalized_key in _JLL_SENSITIVE_PARENT_CHILDREN.get(
            normalized_parent, frozenset()
        ):
            continue
        if normalized_key in _JLL_FREE_TEXT_KEYS:
            redacted[key] = _redact_jll_free_text(item)
            continue
        redacted[key] = _redact_jll_price_values(item, parent_key=normalized_key)
    return redacted


def _jll_raw_payload_withheld(value):
    """Find the safe withheld marker in direct or merged JLL raw payloads."""
    if not isinstance(value, dict):
        return False
    if value.get("sourceKey") == "jll":
        return value.get(_JLL_WITHHELD_MARKER) is True or _jll_pricing_is_withheld(
            value
        )
    # A direct source payload is authoritative about its own source only.  Do
    # not descend into arbitrary nested provider data from an SVN/other row:
    # it cannot establish JLL's destructive withholding transition.
    if value.get("sourceKey") is not None:
        return False
    return any(
        _jll_raw_payload_withheld(value.get(key))
        for key in ("primary", "secondary_pass")
    )


def _raw_payload_source_keys(value):
    """Return direct provider source keys from a raw or dual-pass payload."""
    if not isinstance(value, dict):
        return frozenset()
    source_key = value.get("sourceKey")
    if isinstance(source_key, str):
        return frozenset({source_key})
    return frozenset().union(
        *(
            _raw_payload_source_keys(value.get(key))
            for key in ("primary", "secondary_pass")
        )
    )


def _is_canonical_jll_staged_row(row):
    """Require the staged row and every direct pass to be canonical JLL."""
    if not isinstance(row, dict) or row.get("slug") != SOURCE_TO_BROKERAGE["jll"][0]:
        return False
    return _raw_payload_source_keys(row.get("raw_data")) == frozenset({"jll"})


_JLL_WITHHELD_TOP_LEVEL = frozenset(
    {
        "sourceKey",
        "id",
        "url",
        "canonicalUrl",
        "transactionType",
        "assetType",
        "street",
        "city",
        "state",
        "postalCode",
        "country",
        "latitude",
        "longitude",
        "sizeText",
        "buildingSizeSqft",
        "lastUpdated",
        "inventoryObservedAt",
        "detailObservedAt",
        "freshnessProvenance",
        "currentTenants",
        "contactsDetailed",
        "brochures",
        "documents",
        "media",
        "photos",
        "jllSearchResult",
        _JLL_WITHHELD_MARKER,
    }
)
_JLL_WITHHELD_SEARCH_RESULT = frozenset(
    {
        "propertyTypes",
        "tenureTypes",
        "surfaceAreas",
        "priceWithholdingControl",
        "hidePrice",
    }
)

_JLL_SAFE_FRESHNESS_VALUES = {
    "detailScope": frozenset({"detail_page"}),
    "method": frozenset({"jll_detail"}),
    "cacheDisposition": frozenset({"live", "generation_cache"}),
}

_JLL_HIDDEN_ARTIFACT_LABEL_KEYS = frozenset(
    {"name", "title", "label", "description", "caption", "headline"}
)
_JLL_HIDDEN_BROKER_LABEL_KEYS = frozenset(
    {
        "title",
        "office",
        "license",
        "licenses",
        "label",
        "description",
        "caption",
        "headline",
    }
)


def _safe_jll_hidden_child_metadata(value, *, broker=False):
    """Remove only explicit money-bearing child labels from withheld JLL data.

    URLs, identifiers, classifications, and broker identity fields remain
    useful operational evidence.  This is deliberately narrower than the old
    suffix matcher: a child label is withheld only for an explicit currency
    token or labelled asking-price disclosure.
    """
    label_keys = (
        _JLL_HIDDEN_BROKER_LABEL_KEYS if broker else _JLL_HIDDEN_ARTIFACT_LABEL_KEYS
    )
    if isinstance(value, list):
        safe = []
        for item in value:
            if isinstance(item, str):
                if not (
                    _JLL_MONEY_TOKEN.search(item)
                    or _JLL_MONEY_SUFFIX.search(item)
                    or _JLL_LABELLED_PRICE.search(item)
                ):
                    safe.append(item)
            else:
                safe.append(_safe_jll_hidden_child_metadata(item, broker=broker))
        return safe
    if not isinstance(value, dict):
        return value
    safe = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if key.casefold() in label_keys:
            if isinstance(item, str):
                if not (
                    _JLL_MONEY_TOKEN.search(item)
                    or _JLL_MONEY_SUFFIX.search(item)
                    or _JLL_LABELLED_PRICE.search(item)
                ):
                    safe[key] = item
            elif isinstance(item, list):
                labels = _safe_jll_hidden_child_metadata(item, broker=broker)
                if labels:
                    safe[key] = labels
            continue
        safe[key] = _safe_jll_hidden_child_metadata(item, broker=broker)
    return safe


def _safe_jll_tenant_identities(value):
    """Retain only a non-monetary tenant identity from hidden JLL detail."""
    if not isinstance(value, list):
        return []
    tenants = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = clean_text(item.get("name") or item.get("tenantName"), 256)
        if (
            not name
            or _jll_text_has_monetary_disclosure(name)
            or _JLL_LABELLED_PRICE.search(name)
        ):
            continue
        tenants.append({"name": name})
    return tenants


def _safe_jll_generation_id(value):
    """Retain bounded opaque run tokens, never monetary labels or prose."""
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", value) is None
    ):
        return None
    # Token delimiters cannot hide an otherwise explicit monetary disclosure.
    text = re.sub(r"[._:-]+", " ", value)
    text = re.sub(r"(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])", " ", text)
    if _jll_text_has_monetary_disclosure(text) or _JLL_LABELLED_PRICE.search(text):
        return None
    return value


def _safe_jll_inventory_observation(value):
    """Validate the original absolute observation without rewriting its clock."""
    if (
        not isinstance(value, str)
        or len(value) > 64
        or re.fullmatch(r"[0-9TtZz:+. -]+", value) is None
    ):
        return None
    try:
        parse_strict_freshness_timestamp(value, field="inventoryObservedAt")
    except (ValueError, OverflowError):
        return None
    return value


def _safe_jll_freshness_provenance(value):
    """Project trusted JLL freshness leaves, never arbitrary detail prose."""
    if not isinstance(value, dict):
        return None
    projected = {}
    for key, allowed in _JLL_SAFE_FRESHNESS_VALUES.items():
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate in allowed:
            projected[key] = candidate
    generation = _safe_jll_generation_id(value.get("generationId"))
    if generation is not None:
        projected["generationId"] = generation
    return projected or None


def _redacted_jll_pricing(pricing):
    """Convert valid public price provenance to a non-numeric hidden envelope."""
    if not isinstance(pricing, dict):
        return None
    redacted = {
        "visibility": "withheld",
        "searchWithholdingControl": pricing.get("searchWithholdingControl"),
        "detailWithholdingControl": pricing.get("detailWithholdingControl"),
    }
    for side in ("sale", "lease"):
        item = pricing.get(side)
        if not isinstance(item, dict):
            return None
        source_shape = item.get("sourceShape")
        if source_shape not in _JLL_PRICE_SOURCE_SHAPES:
            return None
        redacted[side] = {"sourceShape": source_shape, "normalization": "redacted"}
    return redacted


def _safe_jll_withheld_projection(value, pricing):
    """Keep a small documented envelope, not arbitrary hidden provider detail."""
    raw = _redact_jll_price_values(value)
    projected = {
        key: item for key, item in raw.items() if key in _JLL_WITHHELD_TOP_LEVEL
    }
    # The writer needs these markers to protect prior children and detail time.
    # Provider error messages can disclose prices, so retain only booleans.
    if "detailError" in raw:
        projected["detailError"] = True
    if raw.get("preserveChildCollections") is True or raw.get("preserveChildCollections") == "true":
        projected["preserveChildCollections"] = True
    sparse = "detailError" in projected or projected.get("preserveChildCollections")
    if sparse:
        projected.pop("detailObservedAt", None)
    inventory = _safe_jll_inventory_observation(raw.get("inventoryObservedAt"))
    if inventory is None:
        projected.pop("inventoryObservedAt", None)
    else:
        projected["inventoryObservedAt"] = inventory
    search = projected.get("jllSearchResult")
    if isinstance(search, dict):
        projected["jllSearchResult"] = {
            key: item
            for key, item in search.items()
            if key in _JLL_WITHHELD_SEARCH_RESULT
        }
        # Raw provider controls can occur in duplicate case variants.  Preserve
        # one derived, non-sensitive classification rather than an arbitrary
        # source object whose insertion order could be misleading.
        projected["jllSearchResult"] = {
            "priceWithholdingControl": _jll_withholding_control(search)
        }
    tenants = _safe_jll_tenant_identities(raw.get("currentTenants"))
    if tenants:
        projected["currentTenants"] = tenants
    else:
        projected.pop("currentTenants", None)
    for key, broker in (
        ("contactsDetailed", True),
        ("brochures", False),
        ("documents", False),
        ("media", False),
    ):
        children = raw.get(key)
        if isinstance(children, list):
            projected[key] = [
                _safe_jll_hidden_child_metadata(item, broker=broker)
                for item in children
                if isinstance(item, (dict, str))
            ]
        else:
            projected.pop(key, None)
    freshness = _safe_jll_freshness_provenance(raw.get("freshnessProvenance"))
    if sparse and freshness:
        # Keep the inventory's run identity, without claiming successful detail.
        freshness = {k: v for k, v in freshness.items() if k == "generationId"}
    if freshness:
        projected["freshnessProvenance"] = freshness
    else:
        projected.pop("freshnessProvenance", None)
    projected["jllDetail"] = {"pricing": pricing} if pricing else {}
    detail = raw.get("jllDetail")
    if isinstance(detail, dict) and isinstance(detail.get("isSubleaseOnly"), bool):
        projected["jllDetail"]["isSubleaseOnly"] = detail["isSubleaseOnly"]
    return projected


def _safe_jll_raw_data(listing):
    """Copy only validated, redacted JLL pricing into raw_data staging."""
    if not isinstance(listing, dict) or listing.get("sourceKey") != "jll":
        return listing
    detail = listing.get("jllDetail")
    has_pricing = isinstance(detail, dict) and "pricing" in detail
    safe_pricing = _safe_jll_pricing(detail.get("pricing")) if has_pricing else None
    must_redact = _jll_pricing_is_withheld(listing) or (
        has_pricing
        and (safe_pricing is None or safe_pricing["visibility"] == "withheld")
    )
    if not has_pricing and not must_redact:
        return listing
    raw = (
        _safe_jll_withheld_projection(
            listing,
            _redacted_jll_pricing(safe_pricing) if must_redact else safe_pricing,
        )
        if must_redact
        else dict(listing)
    )
    if isinstance(detail, dict) and not must_redact:
        raw_detail = dict(raw.get("jllDetail", {}))
        if safe_pricing is None:
            raw_detail.pop("pricing", None)
        else:
            raw_detail["pricing"] = safe_pricing
        raw["jllDetail"] = raw_detail
    if safe_pricing is None or safe_pricing["visibility"] == "withheld":
        for key in (
            "salePriceUsd",
            "salePriceText",
            "salePricePerSf",
            "leaseRateText",
            "leaseRateMin",
            "leaseRateMax",
            "leaseRateType",
        ):
            raw.pop(key, None)
    if must_redact:
        # This non-sensitive marker survives the sale/lease merge and is the
        # only upsert authority to clear a previously public price.
        raw[_JLL_WITHHELD_MARKER] = True
    return raw


def _force_jll_raw_payload_withheld(value):
    """Redact every direct JLL child when a merged row has any hidden pass."""
    if not isinstance(value, dict):
        return value
    if value.get("sourceKey") == "jll":
        detail = value.get("jllDetail")
        pricing = detail.get("pricing") if isinstance(detail, dict) else None
        safe_pricing = _safe_jll_pricing(pricing)
        redacted = _safe_jll_withheld_projection(
            value, _redacted_jll_pricing(safe_pricing)
        )
        redacted[_JLL_WITHHELD_MARKER] = True
        return redacted
    return {
        key: _force_jll_raw_payload_withheld(item)
        if key in {"primary", "secondary_pass"}
        else item
        for key, item in value.items()
    }


def _jll_withholding_control(value):
    """Reconcile every case-insensitive legacy and normalized control.

    Provider objects can contain duplicate case variants after merge.  Reading
    the first one is unsafe: any explicit withholding wins; all remaining
    malformed or contradictory values fail closed.
    """
    if not isinstance(value, dict):
        return "absent"
    controls = []
    for candidate_key, candidate in value.items():
        if not isinstance(candidate_key, str):
            continue
        key = candidate_key.casefold()
        if key == "hideprice":
            controls.append(
                "withheld"
                if candidate is True
                else "visible"
                if candidate is False
                else "unknown"
            )
        elif key == "pricewithholdingcontrol":
            controls.append(
                candidate
                if isinstance(candidate, str)
                and candidate in _JLL_PRICE_CONTROL_CLASSES
                else "unknown"
            )
    if not controls:
        return "absent"
    if "withheld" in controls:
        return "withheld"
    if "unknown" in controls:
        return "unknown"
    if all(control == "visible" for control in controls):
        return "visible"
    if all(control == "absent" for control in controls):
        return "absent"
    return "unknown"


def _jll_pricing_is_withheld(listing):
    if not isinstance(listing, dict) or listing.get("sourceKey") != "jll":
        return False
    detail = listing.get("jllDetail")
    pricing = detail.get("pricing") if isinstance(detail, dict) else None
    safe = _safe_jll_pricing(pricing)
    if (
        isinstance(detail, dict)
        and "pricing" in detail
        and (safe is None or safe["visibility"] == "withheld")
    ):
        return True
    search = listing.get("jllSearchResult")
    for value in (listing, detail, search):
        if not isinstance(value, dict):
            continue
        if _jll_withholding_control(value) in {"withheld", "unknown"}:
            return True
    return False


def _jll_pricing_has_foreign_lease_currency(listing):
    """Fail closed before staging a currency-free JLL lease column.

    The public JLL provenance envelope deliberately retains a non-USD currency
    label for auditability.  The relational lease columns have no currency
    dimension, though, so accepting the accompanying numeric value would
    falsely label CAD/EUR (or another currency) as USD.  Legacy records with no
    validated pricing envelope retain their normal parsing path; this guard is
    only authority when the normalized JLL detail explicitly says otherwise.
    """
    if not isinstance(listing, dict) or listing.get("sourceKey") != "jll":
        return False
    detail = listing.get("jllDetail")
    pricing = detail.get("pricing") if isinstance(detail, dict) else None
    safe = _safe_jll_pricing(pricing)
    if not isinstance(safe, dict) or safe.get("visibility") != "visible":
        return False
    lease = safe.get("lease")
    if not isinstance(lease, dict) or lease.get("normalization") != "available":
        return False
    currency = lease.get("currency")
    return isinstance(currency, str) and currency.upper() != "USD"


def generic_enrichment_substantive(listing):
    """Require a mapped generic detail value, not just a URL or identity."""
    for key in ("name", "description", "salePriceText"):
        value = listing.get(key)
        if isinstance(value, str) and value.strip():
            return True
    for key in ("salePriceUsd", "latitude", "longitude"):
        value = listing.get(key)
        if type(value) is int:
            return True
        if type(value) is float and math.isfinite(value):
            return True
    return False


def to_row(listing, brokers_by_idx, scraped_at, field_candidates=None, building_candidates=None, *, allow_newmark_nim=False):
    """Map one collector listing to a staging row dict, or None to skip."""
    # Qualification maps are bound to the input artifact object, before any
    # source-specific staging projection creates a sanitized copy.
    input_listing_identity = id(listing)
    input_listing = listing
    if is_retired_om_parse_listing(listing):
        return None
    # Inventory-only cards intentionally have no canonical listing identity or
    # URL. Keep this guard ahead of URL/id derivation so a future adapter change
    # cannot accidentally promote the shared provider index URL into
    # cre_listings. main() routes the row to cre_source_index instead.
    if listing.get("inventoryOnly") is not None:
        return None
    source_key = listing.get("sourceKey")
    if source_key == "newmark":
        from source_fields.newmark_nim_public_facts import _safe_url, attach
        marker = listing.get("newmarkNimRawRetention")
        if (isinstance(marker, dict) and marker.get("schema") == "newmark-nim-raw-retention-v1"
                and listing.get("url") and _safe_url(listing["url"]) is None):
            return None
        listing, brokers_by_idx = attach(listing, brokers_by_idx, publish=allow_newmark_nim)
    if source_key == "srs":
        from source_fields.srs_public_facts import _safe_url, attach
        marker = listing.get("srsRawRetention")
        if (isinstance(marker, dict) and marker.get("schema") == "srs-raw-retention-v1"
                and listing.get("url") and _safe_url(listing["url"]) is None):
            return None
        listing, brokers_by_idx = attach(listing, brokers_by_idx)
    if source_key == "kidder-mathews":
        from source_fields.kidder_public_facts import _safe_url, attach
        marker = listing.get("kidderRawRetention")
        if (isinstance(marker, dict) and marker.get("schema") == "kidder-raw-retention-v1"
                and listing.get("url") and _safe_url(listing["url"]) is None):
            return None
        listing, brokers_by_idx = attach(listing, brokers_by_idx)
    if source_key in BUILDOUT_SOURCE_KEYS:
        from source_fields.buildout_public_facts import attach, safe_url
        marker = listing.get("buildoutRawRetention")
        if (isinstance(marker, dict) and marker.get("schema") == "buildout-raw-retention-v1"
                and listing.get("url") and safe_url(listing["url"]) is None):
            return None
        listing, brokers_by_idx = attach(listing, brokers_by_idx)
    mapping = SOURCE_TO_BROKERAGE.get(source_key)
    if not mapping:
        return None
    provenance = listing.get("freshnessProvenance")
    observation_scraped_at = parse_source_lastmod(listing.get("detailObservedAt"))
    if (
        isinstance(provenance, dict)
        and provenance.get("cacheDisposition") == "source_revision_cache"
    ):
        observation_scraped_at = (
            parse_source_lastmod(provenance.get("validatedAt"))
            or observation_scraped_at
        )
    if (
        observation_scraped_at is None
        and isinstance(provenance, dict)
        and provenance.get("detailScope") == "authoritative_inventory_feed"
    ):
        observation_scraped_at = parse_source_lastmod(
            listing.get("inventoryObservedAt")
        )
    slug, prefix = mapping
    jll_pricing_withheld = _jll_pricing_is_withheld(listing)
    jll_foreign_lease_currency = _jll_pricing_has_foreign_lease_currency(listing)

    url = listing.get("url")
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return None  # source_url is NOT NULL; un-linked rows aren't actionable

    raw_id = listing.get("id")
    # Buildout sources list a dual-mode property twice
    # with distinct inventory ids; the URL propertyId base ("1614726-sale" /
    # "1614726-lease") is the stable per-property key, so the pair merges.
    buildout_pid = None
    if source_key in BUILDOUT_SOURCE_KEYS:
        m = re.search(r"[?&]propertyId=([^&#]+)", url)
        if m:
            buildout_pid = re.sub(r"-(sale|lease)$", "", m.group(1))
    if source_key == CUSHMAN_SOURCE_KEY:
        external_id = cushman_canonical_external_id(url)
        if external_id is None:
            return None
    elif buildout_pid:
        external_id = prefix + buildout_pid
    elif raw_id is not None and str(raw_id).strip():
        external_id = prefix + str(raw_id).strip()
    else:
        external_id = prefix + "url:" + hashlib.sha1(url.encode()).hexdigest()[:16]

    size_sf = num_or_none(listing.get("buildingSizeSqft"), hi=1e9)
    lot_acres = num_or_none(listing.get("lotSizeAcres"), hi=1e6)
    lot_size_sf = lot_acres * SQFT_PER_ACRE if lot_acres else None
    if size_sf is None or lot_size_sf is None:
        t_size, t_lot = parse_size_text(listing.get("sizeText"))
        size_sf = size_sf if size_sf is not None else t_size
        lot_size_sf = lot_size_sf if lot_size_sf is not None else t_lot
    property_type = norm_property_type(listing.get("assetType"))
    size_sf, lot_size_sf = land_area_to_lot(source_key, property_type, size_sf, lot_size_sf)

    sale_price_text = listing.get("salePriceText")
    sale_price = num_or_none(
        listing.get("salePriceUsd"), lo=100, hi=MAX_NORMALIZED_SALE_PRICE_USD
    )
    price_per_sf = num_or_none(listing.get("salePricePerSf"), lo=0, hi=10000)
    if jll_pricing_withheld:
        sale_price_text = None
        sale_price = None
        price_per_sf = None
    # (DQ guard 1) NAI 'POUND '-labeled price: the value is really USD with a wrong
    # currency LABEL (RAW_DATA_GAP doc). When salePriceUsd is absent/zero but the
    # text carries a stripped currency label, recover the numeric as USD. Scoped
    # to nai-global and only used as a fallback so a clean numeric is never altered.
    if (
        sale_price is None
        and source_key == "nai-global"
        and isinstance(sale_price_text, str)
    ):
        sale_price = num_or_none(
            cre_parse.parse_amount_ignoring_currency_label(sale_price_text),
            lo=100,
            hi=MAX_NORMALIZED_SALE_PRICE_USD,
        )
    # (DQ guard 6) Newmark 'Subject to Offer' / non-numeric price: num_or_none
    # already drops a non-numeric salePriceUsd, and parse_money only matches a real
    # "$N" token, so a phrase like "Subject to Offer" never promotes to a number.
    # No extra branch needed; the existing numeric clamps cover it.
    newmark_ambiguous_price = (
        source_key == "newmark"
        and listing.get("newmarkNimPriceRejected") == "ambiguous_price_basis"
    )
    if newmark_ambiguous_price:
        # Do not re-promote a rejected NIM range/rate through the shared
        # salePriceText per-square-foot fallback. Keep the text in raw_data.
        sale_price = None
        price_per_sf = None
    elif is_sale_psf_text(sale_price_text):
        # The new CBRE source-price context may retain a dollar symbol whose
        # currency is unverified. Preserve its text without inventing USD/SF.
        if rcm_fields.permits_psf_inference(source_key, listing, sale_price_text):
            price_per_sf = price_per_sf or num_or_none(
                parse_money(sale_price_text), lo=0, hi=10000
            )
        sale_price = None
    if price_per_sf is None and sale_price and size_sf and size_sf > 100:
        # Apply the same economic bound to a derived value that we apply to an
        # explicit provider value above. Some feeds expose unit counts or other
        # measures under a generic "Size" label; dividing an asking price by
        # that value can otherwise manufacture an impossible $/SF value and
        # overwrite a correctly rejected explicit value.
        price_per_sf = num_or_none(round(sale_price / size_sf, 2), lo=0, hi=10000)

    # (DQ guard 3) AY $5000/SF/YR anomaly + the >500 $/SF/yr cap live in
    # cre_parse.parse_lease_rate, so parse_lease_rates returns (None, None) for them.
    lease_min, lease_max = ((None, None) if source_key == "avison-young"
                            else parse_lease_rates(listing.get("leaseRateText")))
    # An adapter may pre-parse a cleaner lease rate than leaseRateText; prefer the
    # explicit leaseRateMin/Max when present (contract B), COALESCE-style.
    lease_min = (
        lease_min
        if lease_min is not None
        else None if source_key == "avison-young"
        else num_or_none(listing.get("leaseRateMin"), lo=0, hi=500)
    )
    lease_max = (
        lease_max
        if lease_max is not None
        else None if source_key == "avison-young"
        else num_or_none(listing.get("leaseRateMax"), lo=0, hi=500)
    )
    if jll_pricing_withheld or jll_foreign_lease_currency:
        lease_min = None
        lease_max = None

    contacts = []
    source_contacts = listing.get("contactsDetailed") or []
    if jll_pricing_withheld:
        source_contacts = _safe_jll_hidden_child_metadata(source_contacts, broker=True)
    if source_contacts:
        for i, c in enumerate(source_contacts):
            if rcm_fields.source_contact(source_key, c) and not (c.get("name") or c.get("email")):
                # No stable child identity for additive refresh; preserve it in source facts below.
                continue
            if not isinstance(c, dict) or not (
                c.get("name")
                or c.get("email")
                or c.get("phone")
                or c.get("profileUrl")
                or c.get("avatarUrl")
                or c.get("vcardUrl")
            ):
                continue
            contacts.append(
                {
                    "name": c.get("name"),
                    "title": c.get("title"),
                    # Broker real-estate license string as printed (sql/012
                    # cre_listing_contacts.license). M&M emits it; others may not.
                    "license": clean_text(c.get("license"), 64),
                    "email": c.get("email"),
                    "phone": c.get("phone"),
                    "company": (c.get("company") if rcm_fields.source_contact(source_key, c)
                                else c.get("company") or listing.get("sourceCompany")),
                    "profileUrl": http_url_or_none(c.get("profileUrl")),
                    "avatarUrl": http_url_or_none(c.get("avatarUrl")),
                    "vcardUrl": http_url_or_none(c.get("vcardUrl")),
                    "isPrimary": not contacts,
                }
            )
        if not contacts:
            source_contacts = []
    if not source_contacts:
        for i, bid in enumerate(listing.get("brokerIds") or []):
            b = brokers_by_idx.get(bid)
            if jll_pricing_withheld:
                b = _safe_jll_hidden_child_metadata(b, broker=True)
            if not b or not (b.get("name") or b.get("email")):
                continue
            contacts.append(
                {
                    "name": b.get("name"),
                    "title": b.get("title"),
                    "license": clean_text(b.get("license"), 64),
                    "email": b.get("email"),
                    "phone": b.get("phone"),
                    "company": b.get("company") or listing.get("sourceCompany"),
                    "avatarUrl": http_url_or_none(b.get("avatarUrl")),
                    "isPrimary": not contacts,
                }
            )

    documents = []
    source_brochures = listing.get("brochures") or []
    source_documents = listing.get("documents") or []
    source_media = listing.get("media") or []
    if jll_pricing_withheld:
        source_brochures = _safe_jll_hidden_child_metadata(source_brochures)
        source_documents = _safe_jll_hidden_child_metadata(source_documents)
        source_media = _safe_jll_hidden_child_metadata(source_media)
    for d in source_brochures:
        if isinstance(d, dict):
            doc_url = http_url_or_none(
                d.get("url"),
                allow_query=source_key != "jll",
                allow_fragment=False,
            )
            if doc_url:
                documents.append(
                    {
                        "title": d.get("name"),
                        "url": doc_url,
                        "docType": d.get("docType") or "brochure",
                    }
                )
    # Harvested DocItems (lib/harvest.ts classified docs) ride the same documents
    # channel; honor the per-doc docType (default 'brochure'), http-url filtered.
    # doc_type classification on the forward path is the adapter's job (lib/
    # harvest.classifyDoc, already shipped); to_row honors the source docType
    # verbatim. The Python classify_doc mirror (cre_parse) is for the WS2
    # backfill / doc-reclassification scripts (contract Section D), not re-run here.
    for d in source_documents:
        if isinstance(d, dict):
            doc_url = http_url_or_none(
                d.get("url"),
                allow_query=source_key != "jll",
                allow_fragment=False,
            )
            if doc_url:
                documents.append(
                    {
                        "title": d.get("title"),
                        "url": doc_url,
                        "docType": d.get("docType") or "brochure",
                    }
                )

    images = []
    for i, p in enumerate(listing.get("photos") or []):
        photo_url = http_url_or_none(p)
        if photo_url:
            images.append({"url": photo_url, "isPrimary": i == 0, "order": i})

    # DAUM orders these arrays, but that ordering is not an explicit primary
    # witness. Preserve an existing primary while retaining observed children.
    if is_daum_unknown_tenure(listing) or is_daum_title_fallback(listing):
        for child in contacts + images:
            child.pop("isPrimary", None)

    # Media (video / virtual-tour / matterport / 360) and outbound links harvested
    # from detail pages (lib/harvest.ts). Bare strings normalize to the default
    # 'other' type; everything is http-url filtered so non-URL noise never stages.
    media = []
    for m in source_media:
        if isinstance(m, str):
            mu = http_url_or_none(m)
            if mu:
                media.append(
                    {
                        "mediaType": "other",
                        "provider": None,
                        "url": mu,
                        "embedUrl": None,
                        "title": None,
                    }
                )
        elif isinstance(m, dict):
            mu = http_url_or_none(m.get("url"))
            if mu:
                media.append(
                    {
                        "mediaType": m.get("mediaType") or "other",
                        "provider": m.get("provider"),
                        "url": mu,
                        "embedUrl": http_url_or_none(m.get("embedUrl")),
                        "title": m.get("title"),
                    }
                )

    links = []
    for ln in listing.get("links") or []:
        if isinstance(ln, str):
            lu = http_url_or_none(ln)
            if lu:
                links.append({"url": lu, "rel": None, "linkType": "other"})
        elif isinstance(ln, dict):
            lu = http_url_or_none(ln.get("url"))
            if lu:
                links.append(
                    {
                        "url": lu,
                        "rel": ln.get("rel"),
                        "linkType": ln.get("linkType") or "other",
                    }
                )

    # GetCREdata is the sole production OM writer. An `omFacts` payload in a
    # Firecrawl collector artifact is never read, so a legacy or manually supplied
    # artifact cannot write cre_listing_om_facts through this ingestor.

    title = (
        clean_text(listing.get("name"))
        or clean_text(listing.get("headline"))
        or clean_text(listing.get("street"))
    )
    desc = listing.get("description")
    markdown = listing.get("markdown")
    highlights = str_array_or_none(listing.get("highlights"))
    extra_facts = extra_facts_or_none(listing.get("extraFacts"))
    if source_key in rcm_fields.CONTACT_SOURCES:
        source_contacts_for_facts = listing.get("contactsDetailed")
        if isinstance(source_contacts_for_facts, list):
            unbound_contacts = [c for c in source_contacts_for_facts if rcm_fields.source_contact(source_key, c)
                                and not (c.get("name") or c.get("email"))]
            if unbound_contacts:
                extra_facts = {**(extra_facts or {}), "rcm_unidentified_source_contacts": unbound_contacts}
    if jll_pricing_withheld:
        # A legacy/manual JLL artifact cannot prove that prose is free of an
        # asking-price disclosure. Omit it rather than attempting a future
        # blacklist. Likewise, no present source contract proves NOI or gross
        # revenue independent from the withheld asking-price context, so both
        # stay unstaged until such a source-specific proof is introduced.
        title = _redact_jll_free_text(title)
        highlights = None
        # The free-form extra-facts object has no source-specific independent
        # operating-fact proof. Do not retain arbitrary numeric or prose leaves
        # while price visibility is withheld/unknown.
        extra_facts = None
        desc = None
        markdown = None

    building_decision = (building_candidates or {}).get(input_listing_identity, {})
    count_decision = (field_candidates or {}).get(input_listing_identity, {})
    if count_decision and listing is not input_listing:
        from source_fields.buildout import rebind_count_decision
        count_decision = rebind_count_decision(input_listing, listing, count_decision)
    row = {
        "slug": slug,
        "external_id": external_id,
        "source_url": url,
        "canonical_url": http_url_or_none(listing.get("canonicalUrl")),
        "transaction_type": transaction_type_of(listing),
        "property_type": property_type,
        "title": title[:500] if isinstance(title, str) else None,
        "address": listing.get("street"),
        "city": listing.get("city"),
        "state": norm_state(listing.get("state")),
        "zip": str(listing.get("postalCode"))[:12]
        if listing.get("postalCode")
        else None,
        "lat": coordinate_or_none(listing.get("latitude"), 90),
        "lng": coordinate_or_none(listing.get("longitude"), 180),
        "size_sf": size_sf,
        "lot_size_sf": lot_size_sf,
        "year_built": (
            int(listing["yearBuilt"])
            if isinstance(listing.get("yearBuilt"), (int, float))
            and 1700 < listing["yearBuilt"] < 2100
            else None
        ),
        "sale_price_usd": sale_price,
        "sale_price_per_sf": price_per_sf,
        "cap_rate": (
            None if jll_pricing_withheld else norm_cap_rate(listing.get("capRatePct"))
        ),
        "noi": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("noi"), lo=0, hi=1e12)
        ),
        "gross_revenue": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("grossRevenue"), lo=0, hi=1e12)
        ),
        "occupancy_rate": norm_occupancy_rate(listing.get("occupancyRate")),
        "units": (
            num_or_none(listing.get("units"), lo=0, hi=1e6)
            or num_or_none(cre_parse.parse_units_text(listing.get("sizeText")), lo=0, hi=1e6)
        ),
        "floors": num_or_none(listing.get("floors"), lo=0, hi=1e4),
        "parking_spaces": num_or_none(listing.get("parkingSpaces"), lo=0, hi=1e6),
        "parking_ratio": num_or_none(listing.get("parkingRatio"), lo=0, hi=1e4),
        "available_sf": num_or_none(listing.get("availableSf"), lo=0, hi=1e9),
        "min_divisible_sf": num_or_none(listing.get("minDivisibleSf"), lo=0, hi=1e9),
        "max_divisible_sf": num_or_none(listing.get("maxDivisibleSf"), lo=0, hi=1e9),
        "term_min_months": num_or_none(listing.get("termMinMonths"), lo=0, hi=1e4),
        "term_max_months": num_or_none(listing.get("termMaxMonths"), lo=0, hi=1e4),
        "lease_rate_min": lease_min,
        "lease_rate_max": lease_max,
        "lease_rate_type": (
            None
            if jll_pricing_withheld
            else norm_lease_rate_type(listing.get("leaseRateType"))
        ),
        "zoning": clean_text(listing.get("zoning"), 128),
        "market": clean_text(listing.get("market"), 128),
        "submarket": clean_text(listing.get("submarket"), 128),
        # Phase-2 data-lift institutional columns (sql/012). Each clamps to None
        # so the COALESCE-keep upsert never blanks a fuller prior capture.
        "building_class": norm_building_class(listing.get("buildingClass")),
        "property_subtype": clean_text(listing.get("propertySubtype"), 96),
        "apn": clean_text(listing.get("apn"), 64),
        "tenant_name": clean_text(listing.get("tenantName"), 256),
        "guarantor": clean_text(listing.get("guarantor"), 256),
        "lease_years_remaining": num_or_none(
            listing.get("leaseYearsRemaining"), lo=0, hi=99
        ),
        "price_per_unit": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("pricePerUnit"), lo=0, hi=1e9)
        ),
        "grm": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("grm"), lo=0, hi=100)
        ),
        "price_per_acre": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("pricePerAcre"), lo=0, hi=1e9)
        ),
        "num_rooms": int_or_none(listing.get("numRooms"), lo=0, hi=1e5),
        "revpar": (
            None
            if jll_pricing_withheld
            else num_or_none(listing.get("revpar"), lo=0, hi=1e5)
        ),
        "clear_height_ft": num_or_none(listing.get("clearHeightFt"), lo=0, hi=200),
        "dock_doors": int_or_none(listing.get("dockDoors"), lo=-1, hi=1e4),
        "drive_in_doors": int_or_none(listing.get("driveInDoors"), lo=-1, hi=1e4),
        "power_service": clean_text(listing.get("powerService"), 128),
        "rail_served": bool_or_none(listing.get("railServed")),
        "extra_facts": extra_facts,
        "source_field_count": count_decision.get("values", {}).get("available_space_count"),
        "_source_field_conflict": "available_space_count" in count_decision.get("blocked", []),
        "source_field_building": building_decision.get("values") or None,
        "_source_building_conflicts": building_decision.get("blocked", []),
        "highlights": highlights,
        "amenities": str_array_or_none(listing.get("amenities")),
        "description": desc[:20000] if isinstance(desc, str) else None,
        "markdown": clean_text(markdown),
        "updated_date": iso_date_or_none(listing.get("lastUpdated")),
        "status": norm_status(listing),
        "source_lastmod": group_source_lastmod([listing]),
        "canonical_key": _canonical_key(listing),
        # Prefer the source observation timestamp. runMeta.finishedAt is only a
        # compatibility fallback for legacy/non-strict artifacts and must not
        # manufacture current detail freshness.
        "scraped_at": observation_scraped_at or scraped_at,
        "raw_data": _safe_jll_raw_data(listing),
        "contacts": contacts,
        "documents": documents,
        "images": images,
        "media": media,
        "links": links,
        "_modes": {listing.get("transactionMode")},
        "_geo_source_county": clean_text(listing.get("county"), 128),
        "_geo_country": clean_text(listing.get("country"), 64),
    }
    guard_row_coordinates(row)
    row.update(derive_row_geo(row))
    return avison_leases.project_row(avison_prices.project_row(row))


def _contact_aliases(item):
    """Return every SQL-equivalent identity for one staged contact."""
    aliases = set()
    email = clean_text(item.get("email"))
    if email:
        aliases.add(("email", email.lower()))
    name = (clean_text(item.get("name")) or "").lower()
    if name:
        aliases.add(("name_phone", name, clean_text(item.get("phone")) or ""))
    return aliases


def _child_identity(collection, item):
    """Return the database-aligned identity for one non-contact child row."""
    if not isinstance(item, dict):
        return ("value", json.dumps(item, sort_keys=True, default=str))
    if collection in {"documents", "images"}:
        url = clean_text(item.get("url"))
        if url:
            return ("url", url)
    elif collection == "media":
        url = clean_text(item.get("url"))
        if url:
            return ("media", item.get("mediaType") or "other", url)
    elif collection == "links":
        url = clean_text(item.get("url"))
        if url:
            return ("link", item.get("linkType") or "other", url)
    return ("row", json.dumps(item, sort_keys=True, default=str))


def _merge_child_values(prior, item):
    if not isinstance(prior, dict) or not isinstance(item, dict):
        return
    for key, value in item.items():
        if key == "isPrimary":
            prior[key] = bool(prior.get(key)) or bool(value)
        elif (
            (prior.get(key) is None or prior.get(key) == "")
            and value is not None
            and value != ""
        ):
            prior[key] = value


def _merge_contact_collections(primary, secondary):
    components = []
    for item in [*(primary or []), *(secondary or [])]:
        candidate = dict(item) if isinstance(item, dict) else item
        aliases = _contact_aliases(candidate) if isinstance(candidate, dict) else set()
        matches = [
            index
            for index, component in enumerate(components)
            if aliases and aliases.intersection(component["aliases"])
        ]
        if not matches:
            components.append({"row": candidate, "aliases": set(aliases)})
            continue
        target = components[matches[0]]
        _merge_child_values(target["row"], candidate)
        target["aliases"].update(aliases)
        target["aliases"].update(_contact_aliases(target["row"]))
        while True:
            absorbed_components = [
                component
                for component in components
                if component is not target
                and target["aliases"].intersection(component["aliases"])
            ]
            if not absorbed_components:
                break
            for absorbed in absorbed_components:
                _merge_child_values(target["row"], absorbed["row"])
                target["aliases"].update(absorbed["aliases"])
                target["aliases"].update(_contact_aliases(target["row"]))
                components.remove(absorbed)
    return [component["row"] for component in components]


def _merge_child_collections(collection, primary, secondary):
    """Union staged child rows without losing sale/lease-only observations."""
    if collection == "contacts":
        merged = _merge_contact_collections(primary, secondary)
    else:
        merged = []
        positions = {}
        for item in [*(primary or []), *(secondary or [])]:
            identity = _child_identity(collection, item)
            prior_index = positions.get(identity)
            if prior_index is None:
                positions[identity] = len(merged)
                merged.append(dict(item) if isinstance(item, dict) else item)
                continue
            _merge_child_values(merged[prior_index], item)
    if collection in {"contacts", "images"} and merged:
        primary_index = next(
            (
                index
                for index, item in enumerate(merged)
                if isinstance(item, dict) and bool(item.get("isPrimary"))
            ),
            0,
        )
        for index, item in enumerate(merged):
            if isinstance(item, dict):
                item["isPrimary"] = index == primary_index
    return merged


def merge_rows(a, b):
    """Merge two staged rows for the same (slug, external_id) within a batch."""
    from source_fields.merge import merge_building_candidates

    # Choose among writable display fields before the first-pass/longest-value
    # rules. Keep the original observations for the raw-data merge below.
    a.update(normalized_display_changes(a))
    if incoming_changes := normalized_display_changes(b):
        b = {**b, **incoming_changes}
    avison_prose = avison_prices.mixed_prose_snapshot(a, b)
    a["source_field_building"], a["_source_building_conflicts"] = merge_building_candidates(a, b)
    prior_candidate, incoming_candidate = a.get("source_field_count"), b.get("source_field_count")
    if a.get("_source_field_conflict") or b.get("_source_field_conflict"):
        a["source_field_count"], a["_source_field_conflict"] = None, True
    elif prior_candidate is not None and incoming_candidate is not None and prior_candidate != incoming_candidate:
        a["source_field_count"], a["_source_field_conflict"] = None, True
    elif prior_candidate is None:
        a["source_field_count"] = incoming_candidate
    a["_modes"] |= b["_modes"]
    if a["_modes"] >= {"sale", "lease"}:
        a["transaction_type"] = "sale_or_lease"
    elif b["transaction_type"] == "sale_or_lease":
        a["transaction_type"] = "sale_or_lease"
    elif a["slug"] in {"svn", "newmark"} and a["transaction_type"] is None:
        a["transaction_type"] = b["transaction_type"]
    for k in (
        "property_type",
        "title",
        "address",
        "city",
        "state",
        "zip",
        "size_sf",
        "lot_size_sf",
        "year_built",
        "sale_price_usd",
        "sale_price_per_sf",
        "cap_rate",
        "noi",
        "gross_revenue",
        "occupancy_rate",
        "units",
        "floors",
        "parking_spaces",
        "parking_ratio",
        "available_sf",
        "min_divisible_sf",
        "max_divisible_sf",
        "term_min_months",
        "term_max_months",
        "lease_rate_min",
        "lease_rate_max",
        "lease_rate_type",
        "zoning",
        "market",
        "submarket",
        "highlights",
        "amenities",
        "description",
        "updated_date",
        "source_lastmod",
        "canonical_key",
        "canonical_url",
        # Phase-2 data-lift institutional fields: first non-None wins across the
        # sale+lease passes (a sparse pass never blanks a fuller capture).
        "building_class",
        "property_subtype",
        "apn",
        "tenant_name",
        "guarantor",
        "lease_years_remaining",
        "price_per_unit",
        "grm",
        "price_per_acre",
        "num_rooms",
        "revpar",
        "clear_height_ft",
        "dock_doors",
        "drive_in_doors",
        "power_service",
        "rail_served",
    ):
        if a[k] is None and b[k] is not None:
            a[k] = b[k]
        elif (
            k in STAGE_VALUE_DOMAINS
            and b[k] is not None
            and not stage_value_in_domain(a[k], STAGE_VALUE_DOMAINS[k])
            and stage_value_in_domain(b[k], STAGE_VALUE_DOMAINS[k])
        ):
            # A value the database would reject is cleared before COPY, so it
            # must not shadow a valid value from the other pass.
            a[k] = b[k]
    # Coordinates are one observation: never assemble a point from two passes.
    # A complete incoming pair beats an incomplete first pass; otherwise retain
    # the first available observation, including a single available component.
    if ((a["lat"] is None or a["lng"] is None)
            and b["lat"] is not None and b["lng"] is not None):
        a["lat"], a["lng"] = b["lat"], b["lng"]
    elif a["lat"] is None and a["lng"] is None:
        a["lat"], a["lng"] = b["lat"], b["lng"]
    # Geo is derived, not merged: re-derive from the merged location fields so
    # the bundle follows ZIP-over-lat/lng precedence and the state guard on the
    # fullest inputs either pass supplied.
    for k in GEO_INPUT_KEYS:
        if a.get(k) is None:
            a[k] = b.get(k)
    guard_row_coordinates(a)
    a.update(derive_row_geo(a))
    for k in ("contacts", "documents", "images", "media", "links"):
        a[k] = _merge_child_collections(k, a[k], b[k])
    from source_fields.buildout_public_facts import merge_public_facts
    merge_public_facts(a, b)
    from source_fields.kidder_public_facts import merge_public_facts as merge_kidder_public_facts
    merge_kidder_public_facts(a, b)
    # extra_facts: merge the two long-tail blobs (union; the first pass wins a key
    # collision) so neither pass's facts are lost. Mirrors the jsonb `||` merge in
    # the upsert (a missing/empty pass keeps the other's blob).
    ea, eb = a.get("extra_facts"), b.get("extra_facts")
    if eb:
        merged_extra = dict(eb)
        if ea:
            merged_extra.update(ea)  # a (primary) overrides b on key collision
        a["extra_facts"] = merged_extra or None
    # markdown: prefer the longer non-empty capture across the sale+lease passes
    # (a detail pass with a fuller page wins over a sparse one); never blanks a
    # prior good capture.
    am, bm = a.get("markdown") or "", b.get("markdown") or ""
    a["markdown"] = (am if len(am) >= len(bm) else bm) or None
    # status: a real DROP signal (sold/leased/off_market) from EITHER pass wins
    # over a transitional/None one; otherwise keep the first non-None signal
    # (mirrors norm_status terminal-wins across the sale+lease passes).
    _DROP = {"sold", "leased", "off_market"}
    sa, sb = a.get("status"), b.get("status")
    if sa not in _DROP and sb in _DROP:
        a["status"] = sb
    elif sa is None:
        a["status"] = sb
    # Keep distinct prose from a retained pass and a legacy projected pass.
    # Raw source passes remain separately bound below; do not infer that a
    # longer or newer text includes the facts in the other one.
    avison_prices.merge_mixed_prose(a, b, avison_prose)
    # Keep both raw payloads when the passes differ.  The top-level marker is
    # deliberately carried outside that wrapper so SQL does not need to infer
    # a price-withholding state from nested, malformed, or legacy provider data.
    # A raw marker alone is not sufficient: non-JLL providers can surface the
    # same arbitrary key.  The destructive merge-time transition applies only
    # when both normalized passes are canonically JLL, including their direct
    # raw source keys.  This mirrors the source-key guards in generated SQL.
    jll_price_withheld = (
        _is_canonical_jll_staged_row(a)
        and _is_canonical_jll_staged_row(b)
        and (
            _jll_raw_payload_withheld(a["raw_data"])
            or _jll_raw_payload_withheld(b["raw_data"])
        )
    )
    if b["raw_data"] is not a["raw_data"]:
        a["raw_data"] = {"primary": a["raw_data"], "secondary_pass": b["raw_data"]}
    if jll_price_withheld:
        if isinstance(a["raw_data"], dict):
            a["raw_data"][_JLL_WITHHELD_MARKER] = True
        # SQL clearing handles an existing listing, but a first-seen dual-mode
        # row takes INSERT ... SELECT without entering DO UPDATE.  Clear the
        # staged provider price fields before either path so a visible sale pass
        # cannot leak through a withheld/unknown lease pass.
        a["raw_data"] = _force_jll_raw_payload_withheld(a["raw_data"])
        for key in _JLL_PRICE_DERIVED_STAGING_COLUMNS:
            a[key] = None
        # The final row, rather than the individual source pass, is the
        # withholding boundary.  A visible sibling may have won these sparse
        # fields before the hidden pass was observed, so erase unbounded prose
        # and facts here as well.  Title is identity-bearing and only has its
        # explicit monetary disclosure redacted.
        a["title"] = _redact_jll_free_text(a.get("title"))
        a["highlights"] = None
        a["extra_facts"] = None
        a["description"] = None
        a["markdown"] = None
        # Merge happens after each individual pass has already constructed its
        # staged children. A visible sibling can therefore contribute a title,
        # caption, broker license, or other label after the hidden pass was
        # sanitized. Reapply the same narrow label projection to the final
        # row, preserving URLs, identifiers, types, and ordinary names.
        a["contacts"] = _safe_jll_hidden_child_metadata(a["contacts"], broker=True)
        for key in ("documents", "images", "media", "links"):
            a[key] = _safe_jll_hidden_child_metadata(a[key])
    return avison_leases.project_row(avison_prices.project_row(a))


def validate_duplicate_identity_before_merge(a, b):
    """Fail closed when a source contract requires one row per identity.

    Colliers SalesTracker is sale-only and the collector proves a one-to-one
    card-to-ProjectId mapping. Any repeated canonical ID therefore violates the
    source contract. Newmark's NIM adapter likewise proves unique output slugs
    across its disjoint sale and lease feeds. Other providers retain the
    existing sale/lease merge behavior because their adapters intentionally
    normalize dual-mode rows to one external ID.
    """

    def contains_source(payload, source_key):
        if not isinstance(payload, dict):
            return False
        if payload.get("sourceKey") == source_key:
            return True
        return any(
            contains_source(payload.get(key), source_key)
            for key in ("primary", "secondary_pass")
        )

    source_name = next(
        (
            name
            for key, name in (
                ("colliers", "Colliers"),
                ("newmark", "Newmark"),
            )
            if contains_source(a.get("raw_data"), key)
            and contains_source(b.get("raw_data"), key)
        ),
        None,
    )
    if source_name is None:
        return

    conflicts = []
    for field in ("source_url", "canonical_url", "title"):
        value_a = a.get(field)
        value_b = b.get(field)
        if value_a and value_b and value_a != value_b:
            conflicts.append(field)
    detail = f": incompatible {', '.join(conflicts)}" if conflicts else ""
    identity_label = (
        "canonical ProjectId" if source_name == "Colliers" else "canonical identity"
    )
    raise ValueError(
        f"duplicate {source_name} {identity_label} {a.get('external_id')!r}{detail}"
    )


# ---------------------------------------------------------------------------
# COPY encoding + SQL generation
# ---------------------------------------------------------------------------


def copy_field(v):
    """Encode one value for PostgreSQL COPY text format."""
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "t" if v else "f"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, (dict, list)):
        encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        if "\\u0000" in encoded and has_invalid_json_text(v):
            raise ValueError("unrepresentable PostgreSQL JSON text in staged input")
        v = encoded
    s = str(v)
    if has_invalid_text(s):
        raise ValueError("unrepresentable PostgreSQL text in staged input")
    return (
        s.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


STAGE_COLS = [
    "slug",
    "external_id",
    "source_url",
    "transaction_type",
    "property_type",
    "title",
    "address",
    "city",
    "state",
    "zip",
    "lat",
    "lng",
    "size_sf",
    "lot_size_sf",
    "year_built",
    "sale_price_usd",
    "sale_price_per_sf",
    "cap_rate",
    "noi",
    "gross_revenue",
    "occupancy_rate",
    "units",
    "floors",
    "parking_spaces",
    "parking_ratio",
    "available_sf",
    "min_divisible_sf",
    "max_divisible_sf",
    "term_min_months",
    "term_max_months",
    "lease_rate_min",
    "lease_rate_max",
    "lease_rate_type",
    "zoning",
    "market",
    "submarket",
    "highlights",
    "amenities",
    "description",
    "markdown",
    "updated_date",
    "scraped_at",
    "raw_data",
    "contacts",
    "documents",
    "images",
    "media",
    "links",
    "status",
    "source_lastmod",
    "canonical_key",
    # Phase-2 data-lift (sql/012): canonical_url + discrete institutional columns
    # + extra_facts jsonb. OM facts are not staged (GetCREdata is the sole writer).
    "canonical_url",
    "building_class",
    "property_subtype",
    "apn",
    "tenant_name",
    "guarantor",
    "lease_years_remaining",
    "price_per_unit",
    "grm",
    "price_per_acre",
    "num_rooms",
    "revpar",
    "clear_height_ft",
    "dock_doors",
    "drive_in_doors",
    "power_service",
    "rail_served",
    "extra_facts",
    "source_field_count",
    "source_field_building",
    # Forward geo (AGENTIC-5133): derive_row_geo bundle, written COALESCE-keep.
    *GEO_COLS,
]

# Value domains the database enforces on staged cre_listings columns. One value
# outside its domain makes PostgreSQL reject the COPY or the upsert and abort
# the whole ingest transaction, losing every source's rows for the run.
#   integer: the column is `integer` in ../sql/002_cre_listings.sql or
#            ../sql/012_cre_listing_institutional_cols.sql (and in the _stage
#            temp table in build_sql), so the value must be a whole int4.
#   low/high: the column's CHECK bounds in those files, as (bound, inclusive).
# tests/test_ingest_stage_contract.py parses sql/ and fails when this table
# drifts from the DDL. Keep every bound here; do not repeat them at call sites.
STAGE_VALUE_DOMAINS = {
    "year_built": {"integer": True},
    "units": {"integer": True},
    "floors": {"integer": True},
    "parking_spaces": {"integer": True},
    "term_min_months": {"integer": True},
    "term_max_months": {"integer": True},
    "cap_rate": {"low": (0, False), "high": (0.5, False)},
    "occupancy_rate": {"low": (0, True), "high": (1, True)},
    "lease_years_remaining": {"low": (0, True), "high": (99, True)},
    "price_per_unit": {"low": (0, False)},
    "grm": {"low": (0, False), "high": (100, False)},
    "price_per_acre": {"low": (0, False)},
    "num_rooms": {"integer": True, "low": (0, False)},
    "revpar": {"low": (0, False)},
    "clear_height_ft": {"low": (0, False), "high": (200, False)},
    "dock_doors": {"integer": True, "low": (0, True)},
    "drive_in_doors": {"integer": True, "low": (0, True)},
}
INT4_RANGE = (-(2**31), 2**31 - 1)


def stage_value_in_domain(value, domain):
    """True when PostgreSQL accepts ``value`` for a column with ``domain``."""
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    if domain.get("integer"):
        if isinstance(value, float) and not value.is_integer():
            return False
        if not INT4_RANGE[0] <= value <= INT4_RANGE[1]:
            return False
    low, high = domain.get("low"), domain.get("high")
    if low is not None and not (value >= low[0] if low[1] else value > low[0]):
        return False
    if high is not None and not (value <= high[0] if high[1] else value < high[0]):
        return False
    return True


def clear_out_of_domain_stage_values(rows):
    """Clear staged values the database would reject to NULL, in place.

    The row is kept and every other field is unchanged; the source value stays
    in raw_data, and the COALESCE upsert keeps any stored value. A fractional
    value for an integer column is cleared, never rounded. Returns
    ``{source_key: {column: cleared_count}}`` for the caller to log.
    """
    cleared = {}
    for row in rows:
        for column, domain in STAGE_VALUE_DOMAINS.items():
            if stage_value_in_domain(row.get(column), domain):
                continue
            row[column] = None
            source_key = (
                source_key_from_values(row.get("raw_data"), row.get("slug"), row.get("external_id"))
                or row.get("slug")
                or "unknown"
            )
            per_source = cleared.setdefault(source_key, {})
            per_source[column] = per_source.get(column, 0) + 1
    return cleared


def stage_json_value(column, value):
    """Return ``value`` as a guarded jsonb payload may carry it for ``column``.

    For the partial and subset paths that send rows through
    ``jsonb_to_recordset`` instead of COPY. The domain comes from
    STAGE_VALUE_DOMAINS, so no call site repeats a bound. A value outside the
    domain becomes None (never rounded). A whole float for an integer column
    becomes an int: COPY accepts the text ``5`` that copy_field writes, but a
    jsonb ``5.0`` fails the ``integer`` cast and would abort the transaction.
    """
    domain = STAGE_VALUE_DOMAINS[column]
    if not stage_value_in_domain(value, domain):
        return None
    if domain.get("integer") and isinstance(value, float):
        return int(value)
    return value


def stage_json_row(row):
    """Return a staged row with domain fields ready for PostgreSQL JSON casts."""
    return {
        column: stage_json_value(column, value) if column in STAGE_VALUE_DOMAINS else value
        for column, value in row.items()
    }


INVENTORY_ONLY_COLS = [
    "slug",
    "external_id",
    "source_key",
    "url",
    "fingerprint",
    "observed_status",
    "observed_at",
]

INVENTORY_ONLY_SCOPE_COLS = [
    "slug",
    "source_key",
    "external_id_like",
    "watermark_external_id",
    "watermark_url",
    "watermark_fingerprint",
    "observed_at",
]


def _flip_circuit_breaker():
    """Optional Phase-2 status-flip guard (board-impact doc 2026-06-13, finding 4).

    Default OFF so the unattended daily ingest is never blocked by it. Set
    CRE_STATUS_FLIP_MAX_FRACTION to a fraction in (0, 1] to abort the whole ingest
    transaction when any one source would move more than that share of its
    currently-active rows to a non-active status in a single run (the signature of
    a source parsing regression). CRE_STATUS_FLIP_MIN_BASE (default 200) suppresses
    the check for small-inventory sources where the ratio is noisy. Returns
    (fraction, min_base) when enabled, else None.
    """
    raw = os.environ.get("CRE_STATUS_FLIP_MAX_FRACTION")
    if not raw:
        return None
    try:
        frac = float(raw)
    except ValueError:
        return None
    if not (0 < frac <= 1):
        return None
    try:
        min_base = int(os.environ.get("CRE_STATUS_FLIP_MIN_BASE", "200"))
    except ValueError:
        min_base = 200
    return frac, max(1, min_base)


def _status_activation_enabled(cli_flag=False):
    """Phase-2 source-derived status activation is OPT-IN (default OFF).

    Writing a real sold / under_contract / pending / leased / off_market signal
    onto cre_listings.status is the board-coupled Phase-2 feature. It must not
    run until the EQUIRE consumer board-gate (Option B) and the widened 005
    views are live, or non-active rows silently drop off an 'active'-only board
    (cre-phase2-board-impact-2026-06-13.md). Default OFF so routine and
    scheduled ingests refresh listing data (prices, children, dedup, resurrect,
    new inventory) without ever flipping board state. Enable deliberately with
    --activate-status or CRE_ACTIVATE_STATUS=1 once the consumer layer ships.
    """
    if cli_flag:
        return True
    return os.environ.get("CRE_ACTIVATE_STATUS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def apply_status_activation_gate(rows, activate_status):
    """Suppress source-derived status unless activation is explicitly enabled.

    When OFF (default), strip the staged status so the upsert inserts
    COALESCE(NULL,'active') -> 'active' for new rows and the targeted activation
    UPDATE is a no-op (its ``s.status IS NOT NULL`` filter matches nothing), so
    no existing row is flipped to a non-active status. Returns the number of
    rows whose non-null status signal was suppressed (observability). When ON,
    rows are left untouched and normal Phase-2 activation runs.
    """
    if activate_status:
        return 0
    suppressed = 0
    for r in rows:
        if r.get("status") is not None:
            r["status"] = None
            suppressed += 1
    return suppressed


def _matthews_targeted_sql_parts(targets):
    """Transaction-local input; no persistent schema or lifecycle permission."""
    values = ",\n".join(
        "("
        + ",".join(
            sql_lit(t[key])
            for key in (
                "claimId",
                "claimedAt",
                "externalId",
                "url",
                "inventoryObservedAt",
                "detailObservedAt",
                "canonicalUrl",
                "transactionMode",
            )
        )
        + ")"
        for t in targets
    )
    queue = f"""
CREATE TEMP TABLE _matthews_targets ON COMMIT DROP AS
SELECT claim_id::uuid, claimed_at::timestamptz, external_id,url,
 inventory_at::timestamptz,detail_at::timestamptz,canonical_url,tenure
FROM (VALUES {values}) v(claim_id,claimed_at,external_id,url,inventory_at,detail_at,canonical_url,tenure);
"""
    guard = """
CREATE TEMP TABLE _matthews_queue_locks ON COMMIT DROP AS
SELECT q.id FROM credeals.cre_enrichment_queue q
JOIN _matthews_targets e ON e.claim_id=q.id ORDER BY q.id FOR UPDATE OF q;
DO $$ BEGIN
 IF (SELECT count(*) FROM _src) != (SELECT count(*) FROM _matthews_targets)
 OR (SELECT count(*) FROM _src s
 JOIN credeals.cre_brokerages b ON b.id=s.brokerage_id AND b.slug='matthews'
 JOIN _matthews_targets e ON e.external_id=s.external_id AND e.url=s.source_url
 JOIN credeals.cre_enrichment_queue q ON q.id=e.claim_id AND q.brokerage_id=s.brokerage_id
 JOIN credeals.cre_listings l ON l.brokerage_id=s.brokerage_id AND l.external_id=s.external_id
 JOIN credeals.cre_source_index si ON si.brokerage_id=s.brokerage_id AND si.external_id=s.external_id
 WHERE q.source_key='matthews' AND q.external_id=e.external_id AND q.url=e.url
   AND q.claimed_at IS NOT DISTINCT FROM e.claimed_at AND q.done_at IS NULL
   AND q.attempts<5 AND q.claimed_at>now()-interval '1 hour'
   AND l.status='active' AND l.deleted_at IS NULL AND l.source_url=e.url
   AND (l.scraped_at IS NULL OR (isfinite(l.scraped_at) AND l.scraped_at<=e.detail_at))
   AND si.source_key='matthews' AND si.url=e.url AND si.observation_present IS TRUE
   AND si.soft_deleted IS FALSE AND si.last_seen IS NOT NULL AND si.last_enumerated_at IS NOT NULL
   AND isfinite(si.last_seen) AND isfinite(si.last_enumerated_at)
   AND si.last_seen<=e.inventory_at AND si.last_enumerated_at<=e.inventory_at
   AND s.scraped_at=e.detail_at AND s.transaction_type=e.tenure AND s.canonical_url=e.canonical_url
 ) != (SELECT count(*) FROM _matthews_targets) THEN
   RAISE EXCEPTION 'targeted Matthews identity, eligibility or claim tenure changed';
 END IF;
END $$;
"""
    observation = """
-- Selected current observations update clocks only; no presence/lifecycle transition.
UPDATE credeals.cre_source_index si SET last_seen=e.inventory_at,last_enumerated_at=e.inventory_at
FROM _matthews_targets e JOIN _src s ON s.external_id=e.external_id
WHERE si.brokerage_id=s.brokerage_id AND si.external_id=s.external_id;
"""
    return queue, guard, observation


def build_sql(
    rows,
    job_meta,
    started_at,
    mark_missing_slugs,
    history_guard=True,
    inventory_only_rows=(),
    inventory_only_scopes=(),
    artifact_run_key=None,
    finished_at=None,
    colliers_first_party_transition=False,
    skip_post_commit_summary=False,
    matthews_targeted_targets=None,
    image_transition_binding=None,
    daum_verified_subset_claims=None,
    pyramid_verified_subset_claims=None,
    transwestern_image_transition_binding=None,
    pyramid_guard_binding=None,
    jll_guard_binding=None,
    svn_enrichment_ids=(),
    inventory_preserve_enrichment_ids=(),
    jll_partial_ids=(),
    jll_partial_claims=None,
    newmark_page_attempt=None,
    newmark_page_claim=None,
    newmark_page_requires_witness=True,
    buildout_observation_context=None,
    interra_identity_binding=None,
    buildout_partial_attempt=None,
    essex_positive_claims=None,
    *,
    write_line=None,
):
    def daum_marker(payload):
        if not isinstance(payload, dict):
            return False
        return ("daumTitleFallback" in payload
                or any(daum_marker(payload.get(key)) for key in ("primary", "secondary_pass")))

    if (any(row.get("slug") == "daum-commercial" and daum_marker(row.get("raw_data")) for row in rows)
            and not (isinstance(daum_verified_subset_claims, dict)
                     and daum_verified_subset_claims.get("fallbackMembers"))):
        raise ValueError("DAUM title fallback requires guarded partial persistence")
    from cre_essex_identity import (
        historical_claims_sql,
        historical_conflicts_sql,
        incoming_claims_sql,
        invalid_incoming_sql,
        positive_partition_sql,
        positive_tail_sql,
    )

    # Defense in depth for direct callers of this builder. Normal ingestion
    # reaches here through to_row(), which never reads `omFacts`; no staging
    # column or writer exists for OM facts, so a manually constructed row's
    # `om_facts` key is ignored.
    rows = [
        {
            **avison_prices.project_row(row),
            "source_field_count": row.get("source_field_count"),
            "source_field_building": row.get("source_field_building"),
            "extra_facts": (
                {k: v for k, v in row["extra_facts"].items() if k != RESERVED_KEY}
                if isinstance(row.get("extra_facts"), dict)
                else row.get("extra_facts")
            ),
        }
        for row in rows
    ]
    avison_price_sql = avison_prices.sql_policy(rows)
    targeted = matthews_targeted_targets is not None
    if targeted and (not matthews_targeted_targets or mark_missing_slugs
                     or inventory_only_rows or inventory_only_scopes):
        raise ValueError("targeted Matthews SQL scope is invalid")
    targeted_queue, targeted_guard, targeted_observation = (
        _matthews_targeted_sql_parts(matthews_targeted_targets) if targeted else ("", "", "")
    )
    from daum.identity_sql import historical_conflict_sql

    daum_historical_conflict = historical_conflict_sql(
        source_alias="s", target_alias="t", native_sql="s.native_ids[1]"
    )
    daum_subset_guard = ""
    daum_identity_guard = ""
    if daum_verified_subset_claims is not None:
        from daum.identity_sql import transaction_partition_sql
        daum_identity_guard = transaction_partition_sql(
            daum_verified_subset_claims["identityMembers"],
            daum_verified_subset_claims["identityPartition"])
    if daum_verified_subset_claims is not None:
        if targeted or mark_missing_slugs or inventory_only_rows or inventory_only_scopes:
            raise ValueError("DAUM subset cannot change lifecycle or inventory-only scope")
        from cre_daum_subset_sql import guard_sql
        daum_subset_guard = guard_sql(daum_verified_subset_claims)
    daum_fallback_guard = ""
    if daum_verified_subset_claims and daum_verified_subset_claims.get("fallbackMembers"):
        from cre_daum_fallback_partition import transaction_guard_sql
        daum_fallback_guard = transaction_guard_sql(
            daum_verified_subset_claims["fallbackMembers"],
            daum_verified_subset_claims["fallbackPartition"], filter_src=True,
            identity_held=bool(daum_identity_guard))
    daum_fallback_update = ""
    if daum_fallback_guard:
        daum_fallback_update = """
DO $$
DECLARE updated_count bigint;
BEGIN
 IF EXISTS (
   SELECT 1 FROM _daum_fallback_apply a JOIN credeals.cre_listings t
     ON t.brokerage_id=a.brokerage_id AND t.external_id=a.external_id
   WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object'
      OR (t.raw_data ? 'daumTitleFallbackHistory'
          AND jsonb_typeof(t.raw_data->'daumTitleFallbackHistory') IS DISTINCT FROM 'array')
      OR jsonb_typeof(jsonb_path_query_first(a.raw_data, '$.**.freshnessProvenance')) IS DISTINCT FROM 'object'
 ) THEN RAISE EXCEPTION 'DAUM fallback evidence parent or provenance invalid'; END IF;
 UPDATE credeals.cre_listings t SET raw_data =
   t.raw_data || jsonb_build_object(
     'daumTitleFallbackHistory',
       COALESCE(t.raw_data->'daumTitleFallbackHistory', '[]'::jsonb) ||
       CASE WHEN EXISTS (
         SELECT 1 FROM jsonb_array_elements(COALESCE(t.raw_data->'daumTitleFallbackHistory', '[]'::jsonb)) prior
         WHERE prior->>'rawSha256' = encode(sha256(convert_to(a.raw_data::text, 'UTF8')), 'hex')
           AND prior->>'rawBase64' = encode(convert_to(a.raw_data::text, 'UTF8'), 'base64')
       ) THEN '[]'::jsonb ELSE jsonb_build_array(jsonb_build_object(
         'inventoryObservedAt', a.fallback_inventory_at,
         'detailObservedAt', a.fallback_detail_at,
         'rawBase64', encode(convert_to(a.raw_data::text, 'UTF8'), 'base64'),
         'rawSha256', encode(sha256(convert_to(a.raw_data::text, 'UTF8')), 'hex'),
         'priorLatestMetadata', t.raw_data->'latestDaumTitleFallbackObservation',
         'priorFreshnessOwner', t.raw_data->'daumFreshnessOwner')) END,
     'latestDaumTitleFallbackObservation', jsonb_build_object(
       'sourceKey', 'daum-commercial',
       'inventoryObservedAt', a.fallback_inventory_at,
       'detailObservedAt', a.fallback_detail_at,
       'freshnessProvenance', jsonb_path_query_first(a.raw_data, '$.**.freshnessProvenance')),
     'daumFreshnessOwner', 'title_fallback')
 FROM _daum_fallback_apply a
 WHERE t.brokerage_id=a.brokerage_id AND t.external_id=a.external_id;
 GET DIAGNOSTICS updated_count = ROW_COUNT;
 IF updated_count <> (SELECT count(*) FROM _daum_fallback_apply)
 THEN RAISE EXCEPTION 'DAUM fallback evidence targets changed'; END IF;
END $$;
"""
    if daum_identity_guard:
        fallback_held = ("UNION SELECT brokerage_id, external_id FROM _daum_fallback_held"
                         if daum_fallback_guard else "")
        daum_fallback_update += f"""
UPDATE credeals.cre_scrape_jobs j
 SET status='partial', listings_saved=jm.saved-(
   SELECT count(*) FROM (
     SELECT brokerage_id, external_id FROM _daum_identity_emitted_held
     {fallback_held}
   ) held)
 FROM _jobmeta jm
 WHERE jm.slug='daum-commercial' AND j.id=jm.job_id
   AND ({'TRUE' if daum_fallback_guard else 'EXISTS (SELECT 1 FROM _daum_identity_emitted_held)'});
"""
    pyramid_subset_guard = ""
    if pyramid_verified_subset_claims is not None:
        if targeted or daum_verified_subset_claims is not None or mark_missing_slugs or inventory_only_rows or inventory_only_scopes:
            raise ValueError("Pyramid subset cannot change lifecycle or inventory-only scope")
        from cre_pyramid_subset_sql import guard_sql
        pyramid_subset_guard = guard_sql(pyramid_verified_subset_claims, mark_missing=False,
                                         status_activation=False, inventory_only=False)
    else:
        from cre_pyramid_subset_sql import unclassified_complete_guard_sql
        pyramid_subset_guard = unclassified_complete_guard_sql()
    from cre_pyramid_subset_sql import historical_conflict_rows_sql
    pyramid_historical_rows = historical_conflict_rows_sql()
    pyramid_guard_sql = ""
    if pyramid_guard_binding is not None:
        from cre_pyramid_rollback_result import build_guard_sql
        pyramid_guard_sql = build_guard_sql(pyramid_guard_binding)
    finished_at = finished_at or started_at
    if artifact_run_key is None:
        identity_payload = json.dumps(
            {"rows": rows, "jobs": job_meta, "started_at": started_at},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        artifact_run_key = (
            "ingest:v1:" + hashlib.sha256(identity_payload.encode()).hexdigest()
        )
    if pyramid_guard_binding is not None and pyramid_guard_binding.get("artifact_run_key") != artifact_run_key:
        raise ValueError("Pyramid guard artifact run key changed")
    tw_parts = None
    if transwestern_image_transition_binding is not None:
        if (not isinstance(transwestern_image_transition_binding, dict)
                or colliers_first_party_transition or image_transition_binding is not None
                or targeted or daum_verified_subset_claims is not None or pyramid_verified_subset_claims is not None
                or mark_missing_slugs or inventory_only_rows or inventory_only_scopes
                or transwestern_image_transition_binding.get("artifact_run_key") != artifact_run_key):
            raise ValueError("invalid Transwestern image transition scope")
        from cre_transwestern_image_sql import build_parts
        tw_parts = build_parts(rows, transwestern_image_transition_binding)
    jll_guard_sql = ""
    if jll_guard_binding is not None:
        if (jll_guard_binding.get("artifact_run_key") != artifact_run_key
                or transwestern_image_transition_binding is not None
                or pyramid_guard_binding is not None or image_transition_binding is not None
                or targeted or daum_verified_subset_claims is not None
                or pyramid_verified_subset_claims is not None or jll_partial_claims is not None
                or mark_missing_slugs or inventory_only_rows or inventory_only_scopes):
            raise ValueError("invalid JLL guard scope")
        from cre_jll_guard_result import result_sql
        jll_guard_sql = (
            "SELECT EXISTS (SELECT 1 FROM _child_counts_before b "
            "LEFT JOIN _child_counts_after a USING (source_key, child_type) "
            "WHERE b.source_key = 'jll' AND b.child_type = 'images' "
            f"AND b.child_count >= {CHILD_COUNT_MIN_BASE} "
            f"AND COALESCE(a.child_count, 0) < b.child_count * {CHILD_COUNT_RETAIN_NUMERATOR} / {CHILD_COUNT_RETAIN_DENOMINATOR}) AS jll_image_refused \\gset\n"
            "\\if :jll_image_refused\nROLLBACK;\n"
            + result_sql(jll_guard_binding, "image_loss_refused") + "\\quit\n\\endif\n"
        )
    tw_verify_sql = tw_parts["verify"] if tw_parts else ""
    tw_retention_sql = (
        "    AND NOT (prior_counts.source_key = 'transwestern' AND prior_counts.child_type = 'images')\n"
        if tw_parts else ""
    )
    tw_alt_column = ", alt_text" if tw_parts else ""
    tw_alt_value = ", x->>'altText'" if tw_parts else ""
    tw_alt_update = ",\n  alt_text = incoming.x->>'altText'" if tw_parts else ""
    tw_image_primary = "(x->>'isPrimary')::boolean" if tw_parts else "COALESCE((x->>'isPrimary')::boolean, false)"
    tw_image_order = "(x->>'order')::integer" if tw_parts else "COALESCE((x->>'order')::integer, 0)"
    tw_additive_filter = " AND s.slug <> 'transwestern'" if tw_parts else ""
    tw_additive_image_sql = """-- Preserve physical image identities for additive Transwestern parents.
UPDATE credeals.cre_listing_images i
SET is_primary=p.is_primary,display_order=p.display_order,alt_text=p.alt_text
FROM _tw_image_projection p JOIN _src s ON s.external_id=p.external_id
JOIN _up u ON u.brokerage_id=s.brokerage_id AND u.external_id=s.external_id
JOIN _child_additive a ON a.id=u.id
WHERE p.image_id=i.id AND i.listing_id=u.id;
INSERT INTO credeals.cre_listing_images (listing_id,url,is_primary,display_order,alt_text)
SELECT u.id,p.url,p.is_primary,p.display_order,p.alt_text
FROM _tw_image_projection p JOIN _src s ON s.external_id=p.external_id
JOIN _up u ON u.brokerage_id=s.brokerage_id AND u.external_id=s.external_id
JOIN _child_additive a ON a.id=u.id
WHERE p.image_id IS NULL;
""" if tw_parts else ""
    job_meta = [
        {
            **jm,
            "job_id": str(
                uuid.uuid5(_RUN_UUID_NAMESPACE, f"{artifact_run_key}:{jm['slug']}")
            ),
            "artifact_run_key": artifact_run_key,
        }
        for jm in job_meta
    ]
    buildout_observation_fragment = ""
    partition_before_job = partition_before_guard = partition_held = partition_receipt = ""
    from source_fields.buildout_partial_receipt import PILOT_SOURCES, partition_sql, replay_fence_sql

    buildout_pilot_jobs = {job["slug"] for job in job_meta} & PILOT_SOURCES
    if buildout_partial_attempt is not None and buildout_observation_context is None:
        raise ValueError("Buildout partition requires its admitted observation")
    if buildout_observation_context is not None:
        # The checkpoint caller binds its owner, target and sealed source proof.
        scope = buildout_observation_context.get("scope")
        prior = buildout_observation_context.get("prior")
        if not isinstance(scope, dict) or (prior is not None and not isinstance(prior, list)):
            raise ValueError("invalid Buildout observation context")
        mapping = SOURCE_TO_BROKERAGE.get(scope.get("source_key"))
        if (mapping is None or len(job_meta) != 1 or job_meta[0]["slug"] != mapping[0]
                or any(row.get("slug") != mapping[0] for row in rows)
                or sorted(row.get("external_id") for row in rows) != scope.get("staged_external_ids")
                or mark_missing_slugs or targeted or inventory_only_rows or inventory_only_scopes):
            raise ValueError("Buildout observation context does not match ingest scope")
        from source_fields.buildout_observation_sql import sql_fragment
        buildout_observation_fragment = sql_fragment(scope, prior, job_meta[0]["job_id"], artifact_run_key)
        if buildout_partial_attempt is not None:
            partition_before_job, partition_before_guard, partition_held, partition_receipt = (
                partition_sql(scope, buildout_partial_attempt)
            )
    svn_enrichment_ids = set(svn_enrichment_ids)
    if any(not isinstance(value, str) or not value for value in svn_enrichment_ids):
        raise ValueError("invalid SVN enrichment identity")
    # Only source contracts reviewed for inventory/detail separation belong here.
    # JLL visibility and Matthews targeted freshness have separate policies.
    inventory_preserve_enrichment_ids = set(inventory_preserve_enrichment_ids)
    inventory_preserve_enrichment_ids.update(("svn", value) for value in svn_enrichment_ids)
    jll_partial_ids = set(jll_partial_ids)
    jll_partial_guard = ""
    jll_partial_held = []
    if jll_partial_claims is not None:
        if (targeted or daum_verified_subset_claims is not None or pyramid_verified_subset_claims is not None
                or image_transition_binding is not None or transwestern_image_transition_binding is not None
                or pyramid_guard_binding is not None or colliers_first_party_transition
                or mark_missing_slugs or inventory_only_rows or inventory_only_scopes):
            raise ValueError("JLL partial scope is not isolated")
        from cre_jll_partial import transaction_guard_sql
        staged, jll_partial_held = jll_partial_claims["staged"], jll_partial_claims["held"]
        if jll_partial_ids != {row["external_id"] for row in staged}:
            raise ValueError("JLL partial staged identities differ")
        jll_partial_guard = transaction_guard_sql(
            staged, jll_partial_held,
            complete_capture=jll_partial_claims.get("binding", {}).get("complete_capture") is True,
        )
    if any(not isinstance(value, str) or not re.fullmatch(r"investor:006[A-Za-z0-9]{15}", value)
           for value in jll_partial_ids):
        raise ValueError("invalid JLL Investor partial identity")
    jll_partial_held_sql = (
        "s.external_id IN (" + ", ".join(sql_lit(value) for value in jll_partial_held) + ")"
        if jll_partial_held else "FALSE"
    )
    if any(not isinstance(pair, tuple) or len(pair) != 2
           or pair[0] not in {"svn", "newmark"} or not isinstance(pair[1], str) or not pair[1]
           for pair in inventory_preserve_enrichment_ids):
        raise ValueError("invalid inventory-preserving enrichment identity")
    inventory_preserve_enrichment_ids.update(("jll", value) for value in jll_partial_ids)
    jll_partial_target_sql = (
        "EXCLUDED.external_id IN (" + ", ".join(sql_lit(value) for value in sorted(jll_partial_ids)) + ")"
        if jll_partial_ids else "FALSE"
    )
    jll_partial_source_sql = (
        "s.external_id IN (" + ", ".join(sql_lit(value) for value in sorted(jll_partial_ids)) + ")"
        if jll_partial_ids else "FALSE"
    )
    essex_positive_guard = ""
    source_lock_selector = "JOIN _src s ON s.brokerage_id = si.brokerage_id AND s.external_id = si.external_id"
    listing_lock_selector = "JOIN _src s ON s.brokerage_id = t.brokerage_id AND s.external_id = t.external_id"
    essex_positive_ids = set()
    if essex_positive_claims is not None:
        if (targeted or mark_missing_slugs or inventory_only_rows or inventory_only_scopes
                or jll_partial_ids or inventory_preserve_enrichment_ids or daum_verified_subset_claims
                or pyramid_verified_subset_claims or image_transition_binding or transwestern_image_transition_binding
                or pyramid_guard_binding or jll_guard_binding or newmark_page_attempt or colliers_first_party_transition
                or interra_identity_binding or buildout_partial_attempt or buildout_observation_context):
            raise ValueError("Essex positive write scope is not isolated")
        essex_positive_guard = positive_partition_sql(essex_positive_claims)
        essex_positive_ids = {row["external_id"] for row in essex_positive_claims["rows"]}
        inventory_preserve_enrichment_ids.update(("essex-realty", key) for key in essex_positive_ids)
        historical_ids = ", ".join(sql_lit(w["historical_id"]) + "::uuid"
                                   for w in essex_positive_claims["witnesses"])
        source_lock_selector = (
            "WHERE EXISTS (SELECT 1 FROM _src s WHERE s.brokerage_id=si.brokerage_id AND s.external_id=si.external_id)"
            " OR EXISTS (SELECT 1 FROM credeals.cre_listings lt WHERE lt.id IN ("
            + historical_ids + ") AND lt.brokerage_id=si.brokerage_id AND lt.external_id=si.external_id)"
        )
        listing_lock_selector = (
            "WHERE EXISTS (SELECT 1 FROM _src s WHERE s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id)"
            " OR t.id IN (" + historical_ids + ")"
        )
    essex_id_list = ", ".join(sql_lit(key) for key in sorted(essex_positive_ids))
    essex_positive_source = (f"s.slug='essex-realty' AND s.external_id IN ({essex_id_list})"
                             if essex_positive_ids else "FALSE")
    additive_children = essex_positive_source
    preserve_existing_assets = ""
    if daum_verified_subset_claims and "inventory_excluded_count" in daum_verified_subset_claims["binding"]:
        # Stable cards prove positive observations only. Retain prior children,
        # primary images and contact details even when today's detail succeeded.
        additive_children = "s.slug='daum-commercial'"
        # A repeated card is no authority to rewrite an existing asset label,
        # order or observation clock. The insert paths still add new URLs.
        preserve_existing_assets = " AND s.slug <> 'daum-commercial'"
    essex_positive_target = (f"EXCLUDED.external_id IN ({essex_id_list}) AND "
                             "EXISTS (SELECT 1 FROM credeals.cre_brokerages WHERE id=EXCLUDED.brokerage_id "
                             "AND slug='essex-realty')" if essex_positive_ids else "FALSE")
    # The source detail proof is exact and deliberately checks only a
    # top-level failure marker. A provider's nested field named detailError
    # is not evidence that the collector failed.
    def jll_clean_detail_sql(raw, external, brokerage):
        return f"""(
          {raw}->>'sourceKey' = 'jll-investor'
          AND NOT ({raw} ? 'detailError')
          AND {raw}->'preserveChildCollections' = 'true'::jsonb
          AND {raw}->'detailObservedWithChildPreservation' = 'true'::jsonb
          AND {raw}#>>'{{freshnessProvenance,method}}' = 'jll_investor_next_data_detail'
          AND {raw}#>>'{{freshnessProvenance,cacheDisposition}}' = 'live'
          AND {raw}#>>'{{freshnessProvenance,identityMethod}}' = 'provider_listing_id'
          AND {raw}#>>'{{freshnessProvenance,detailScope}}' = 'detail_page'
          AND {raw}#>'{{jllInvestorDetail,scrape,rawHtmlLength}}' = '0'::jsonb
          AND {raw}#>'{{jllInvestorDetail,scrape,markdownLength}}' = '0'::jsonb
          AND {raw}#>'{{jllInvestorDetail,scrape,linkCount}}' = '0'::jsonb
          AND {external} = 'investor:' || ({raw}#>>'{{jllInvestorDetail,id}}')
          AND EXISTS (SELECT 1 FROM credeals.cre_brokerages jb WHERE jb.id={brokerage} AND jb.slug='jll')
        )"""
    jll_clean_source = jll_clean_detail_sql("s.raw_data", "s.external_id", "s.brokerage_id")
    jll_clean_target = jll_clean_detail_sql("EXCLUDED.raw_data", "EXCLUDED.external_id", "EXCLUDED.brokerage_id")
    jll_prior_partial_source_sql = f"""(
      {jll_clean_source} AND EXISTS (
        SELECT 1 FROM credeals.cre_listings jp
        WHERE jp.brokerage_id=s.brokerage_id AND jp.external_id=s.external_id
          AND jp.raw_data->'latestJllPartialObservation'->>'sourceKey'='jll-investor'
      )
    )"""
    jll_prior_partial_target_sql = f"""(
      {jll_clean_target}
      AND t.raw_data->'latestJllPartialObservation'->>'sourceKey'='jll-investor'
    )"""
    newmark_enrichment_ids = sorted(value for slug, value in inventory_preserve_enrichment_ids if slug == "newmark")
    newmark_enrichment_sql = (
        "EXCLUDED.external_id IN (" + ", ".join(sql_lit(value) for value in newmark_enrichment_ids) + ")"
        if newmark_enrichment_ids else "FALSE"
    )
    def newmark_context_sql(incoming):
        # Keep the latest report without asserting inventory freshness.
        # Longer history requires the separate source-evidence retention path.
        return f"""CASE WHEN {incoming} ?| ARRAY['inventoryObservedAt', 'latestInventoryObservation',
                                                   'newmarkUnqualifiedInventoryContext']
          THEN jsonb_build_object('newmarkUnqualifiedInventoryContext',
            CASE WHEN t.raw_data->'newmarkUnqualifiedInventoryContext'->'reported' =
                  (SELECT jsonb_object_agg(key,value) FROM jsonb_each({incoming})
                   WHERE key IN ('inventoryObservedAt','latestInventoryObservation',
                                 'newmarkUnqualifiedInventoryContext'))
              THEN t.raw_data->'newmarkUnqualifiedInventoryContext'
              WHEN t.raw_data ? 'newmarkUnqualifiedInventoryContext'
              THEN jsonb_build_object(
                'reported', (SELECT jsonb_object_agg(key,value) FROM jsonb_each({incoming})
                  WHERE key IN ('inventoryObservedAt','latestInventoryObservation',
                                'newmarkUnqualifiedInventoryContext')),
                'olderContextNotRetained', true)
              ELSE jsonb_build_object('reported', (SELECT jsonb_object_agg(key,value) FROM jsonb_each({incoming})
                   WHERE key IN ('inventoryObservedAt','latestInventoryObservation',
                                 'newmarkUnqualifiedInventoryContext')))
            END)
          ELSE '{{}}'::jsonb END"""
    inventory_preserve_sql = (
        "(sb.slug, EXCLUDED.external_id) IN (" +
        ", ".join("(" + sql_lit(slug) + ", " + sql_lit(value) + ")"
                  for slug, value in sorted(inventory_preserve_enrichment_ids)) + ")"
        if inventory_preserve_enrichment_ids else "FALSE"
    )
    svn_enrichment_ids.update(value for slug, value in inventory_preserve_enrichment_ids if slug == "svn")
    svn_enrichment_sql = (
        "EXCLUDED.external_id IN (" + ", ".join(sql_lit(value) for value in sorted(svn_enrichment_ids)) + ")"
        if svn_enrichment_ids else "FALSE"
    )
    svn_enrichment_source_sql = (
        "s.external_id IN (" + ", ".join(sql_lit(value) for value in sorted(svn_enrichment_ids)) + ")"
        if svn_enrichment_ids else "FALSE"
    )
    detail_source_sql = (
        "(b.slug, s.external_id) IN (" +
        ", ".join("(" + sql_lit(slug) + ", " + sql_lit(value) + ")"
                  for slug, value in sorted(inventory_preserve_enrichment_ids)) + ")"
        if inventory_preserve_enrichment_ids else "FALSE"
    )
    detail_source_insert_sql = (
        "EXISTS (SELECT 1 FROM credeals.cre_brokerages b WHERE b.id=s.brokerage_id AND " +
        detail_source_sql + ")"
    )
    detail_target_sql = (
        "EXISTS (SELECT 1 FROM credeals.cre_brokerages sb WHERE sb.id=EXCLUDED.brokerage_id AND " +
        inventory_preserve_sql + ")"
    )
    ordinary_image_refresh = not any((
        targeted, inventory_preserve_enrichment_ids, mark_missing_slugs,
        inventory_only_rows, inventory_only_scopes, colliers_first_party_transition,
        image_transition_binding, transwestern_image_transition_binding,
        daum_verified_subset_claims, pyramid_verified_subset_claims,
        pyramid_guard_binding, jll_guard_binding, newmark_page_attempt,
        buildout_observation_context, interra_identity_binding,
    )) and any(row["slug"] != "jll" and row.get("images") for row in rows)
    lines = []
    w = lines.append if write_line is None else write_line
    staged_source_key_sql = source_key_sql("s", "b")
    buildout_source_keys_sql = ", ".join(f"'{key}'" for key in sorted(BUILDOUT_SOURCE_KEYS))
    live_source_key_sql = source_key_sql("l", "b")
    # Site boilerplate documents (AGENTIC-5143) do not count toward the child-loss guard on
    # either side, so removing them is not read as a parser collapse of real documents.
    boilerplate_document_sql = document_boilerplate_sql("d.url")
    if image_transition_binding is not None:
        from cre_colliers_image_transition import valid_binding
        if not colliers_first_party_transition or not valid_binding(image_transition_binding):
            raise ValueError("invalid Colliers transition binding")
    image_outcome_table_sql = (
        "CREATE TEMP TABLE _colliers_image_outcome (payload jsonb) ON COMMIT PRESERVE ROWS;"
        if image_transition_binding is not None else ""
    )
    image_outcome_sql = ""
    if image_transition_binding is not None:
        image_outcome_sql = f"""
    INSERT INTO _colliers_image_outcome
    SELECT jsonb_build_object(
      'schema', 'colliers-image-transition-v1', 'source_key', 'colliers-main',
      'binding', {sql_lit(json.dumps(image_transition_binding))}::jsonb,
      'semantic_before', colliers_images_before,
      'semantic_retained_after', colliers_images_after,
      'raw_before', (SELECT coalesce(sum(child_count),0) FROM _child_counts_by_listing_before
                    WHERE source_key='colliers-main' AND child_type='images'),
      'raw_retained_after', (SELECT coalesce(sum(child_count),0) FROM _child_counts_after
                            WHERE source_key='colliers-main' AND child_type='images'),
      'raw_after', whole.image_count,
      'raw_new_after', whole.image_count -
                    (SELECT coalesce(sum(child_count),0) FROM _child_counts_after
                     WHERE source_key='colliers-main' AND child_type='images'),
      'raw_retired_before', (SELECT coalesce(sum(old.child_count),0)
                            FROM _child_counts_by_listing_before old
                            WHERE old.source_key='colliers-main' AND old.child_type='images'
                              AND NOT EXISTS (SELECT 1 FROM _retained_child_scope_after kept
                                              WHERE kept.listing_id=old.listing_id)),
      'staged_current', (SELECT count(*) FROM _src s
                        JOIN credeals.cre_brokerages b ON b.id=s.brokerage_id
                        WHERE {staged_source_key_sql}='colliers-main'),
      'current_without_images', 0
    )
    FROM (SELECT count(i.id) AS image_count
          FROM credeals.cre_listings l
          JOIN credeals.cre_brokerages b ON b.id=l.brokerage_id
          JOIN credeals.cre_listing_images i ON i.listing_id=l.id
          WHERE l.deleted_at IS NULL AND {live_source_key_sql}='colliers-main') whole;
"""

    colliers_transition_sql = "true" if colliers_first_party_transition else "false"
    colliers_transition_row_sql = f"""(
      {colliers_transition_sql}
      AND jsonb_path_exists(
        EXCLUDED.raw_data,
        '$.**.sourceKey ? (@ == "colliers-main")'
      )
      AND jsonb_path_exists(
        EXCLUDED.raw_data,
        '$.**.freshnessProvenance.detailScope ? (@ == "first_party_detail_api")'
      )
    )"""
    # Price visibility is an explicit, canonical-JLL provider fact, unlike a
    # sparse ordinary update. ``jllPriceWithheld`` is staged by
    # _safe_jll_raw_data and carried above a dual sale/lease raw wrapper by
    # merge_rows. Scope it to the resolved JLL source as well as the target
    # brokerage: an arbitrary non-JLL raw payload must not be able to trigger
    # JLL's destructive privacy transition merely by using the same key.
    jll_price_withheld_row_sql = f"""(
      EXCLUDED.raw_data->>'jllPriceWithheld' = 'true'
      AND EXISTS (
        SELECT 1
        FROM credeals.cre_brokerages b_jll
        WHERE b_jll.id = t.brokerage_id
          AND {source_key_sql("EXCLUDED", "b_jll")} = 'jll'
      )
    )"""
    jll_price_withheld_stage_sql = f"""(
      s.raw_data->>'jllPriceWithheld' = 'true'
      AND {staged_source_key_sql} = 'jll'
    )"""
    jll_contact_title_clear_sql = _jll_hidden_label_sql("c.title")
    jll_contact_license_clear_sql = _jll_hidden_label_sql("c.license")
    jll_document_title_clear_sql = _jll_hidden_label_sql("d.title")
    jll_media_title_clear_sql = _jll_hidden_label_sql("m.title")
    w("\\set ON_ERROR_STOP on")
    w("BEGIN;")
    has_interra = any(job["slug"] == "interra-realty" for job in job_meta)
    if has_interra or buildout_pilot_jobs:
        w("SET TRANSACTION ISOLATION LEVEL READ COMMITTED;")
    w(avison_price_sql["definitions"])
    # Large complete-source artifacts (CBRE is ~80 MB of inline COPY data) can
    # legitimately take more than ten minutes to traverse the Supavisor
    # connection. Bound the data load separately, then restore the tighter
    # mutation timeout after all four transaction-local COPY stages.
    w("SET LOCAL statement_timeout = '1800s';")
    if targeted:
        w("SELECT pg_advisory_xact_lock(1687068469);")
    w("-- Intentionally serialize all generated lifecycle mutation transactions.")
    w(lifecycle_transaction_lock_sql())
    # Pin standard_conforming_strings so sql_lit()'s quote-doubling is provably
    # sufficient regardless of the server/role default: with it ON, a backslash
    # inside a '...' literal is literal, so a doubled single quote is the only
    # escape a scraped value can need. Set before any literal- or COPY-bearing
    # statement below. (Never wrap an interpolated value in an E'...' literal:
    # E-strings reprocess backslashes and would defeat sql_lit.)
    w("SET LOCAL standard_conforming_strings = on;")
    _cb = _flip_circuit_breaker()
    if _cb is not None:
        w(f"SET LOCAL cre.flip_max_fraction = '{_cb[0]}';")
        w(f"SET LOCAL cre.flip_min_base = '{_cb[1]}';")
    w("""
CREATE TEMP TABLE _stage (
    slug text, external_id text, source_url text, transaction_type text,
    property_type text, title text, address text, city text, state text,
    zip text, lat double precision, lng double precision, size_sf numeric,
    lot_size_sf numeric, year_built integer, sale_price_usd numeric,
    sale_price_per_sf numeric, cap_rate numeric, noi numeric,
    gross_revenue numeric, occupancy_rate numeric, units integer, floors integer,
    parking_spaces integer, parking_ratio numeric, available_sf numeric,
    min_divisible_sf numeric, max_divisible_sf numeric, term_min_months integer,
    term_max_months integer, lease_rate_min numeric, lease_rate_max numeric,
    lease_rate_type text, zoning text, market text, submarket text,
    highlights jsonb, amenities jsonb, description text, markdown text,
    updated_date timestamptz,
    scraped_at timestamptz, raw_data jsonb, contacts jsonb, documents jsonb,
    images jsonb, media jsonb, links jsonb,
    status text, source_lastmod timestamptz, canonical_key text,
    canonical_url text,
    building_class text, property_subtype text, apn text, tenant_name text,
    guarantor text, lease_years_remaining numeric, price_per_unit numeric,
    grm numeric, price_per_acre numeric, num_rooms integer, revpar numeric,
    clear_height_ft numeric, dock_doors integer, drive_in_doors integer,
    power_service text, rail_served boolean, extra_facts jsonb, source_field_count jsonb,
    source_field_building jsonb,
    county text, cbsa_code text, cbsa_name text, geo_source text
) ON COMMIT DROP;""")
    w(f"COPY _stage ({', '.join(STAGE_COLS)}) FROM stdin;")
    projected_fields = {}
    for row in rows:
        projected = project_stage_display_fields(row)
        for column in STAGE_COLS:
            if projected[column] is not row[column]:
                projected_fields[column] = projected_fields.get(column, 0) + 1
        w("\t".join(copy_field(projected[c]) for c in STAGE_COLS))
    if projected_fields:
        fields = ", ".join(f"{field}={count}" for field, count in sorted(projected_fields.items()))
        print(f"warning: projected optional PostgreSQL text; source artifact retains originals ({fields})",
              file=sys.stderr)
    w("\\.")

    w("""
CREATE TEMP TABLE _inventory_only (
    slug text, external_id text, source_key text, url text,
    fingerprint text, observed_status text, observed_at timestamptz
) ON COMMIT DROP;""")
    w(f"COPY _inventory_only ({', '.join(INVENTORY_ONLY_COLS)}) FROM stdin;")
    for r in inventory_only_rows:
        w("\t".join(copy_field(r[c]) for c in INVENTORY_ONLY_COLS))
    w("\\.")

    w("""
CREATE TEMP TABLE _inventory_only_scope (
    slug text, source_key text, external_id_like text,
    watermark_external_id text, watermark_url text,
    watermark_fingerprint text,
    observed_at timestamptz
) ON COMMIT DROP;""")
    w(
        f"COPY _inventory_only_scope "
        f"({', '.join(INVENTORY_ONLY_SCOPE_COLS)}) FROM stdin;"
    )
    for r in inventory_only_scopes:
        w("\t".join(copy_field(r[c]) for c in INVENTORY_ONLY_SCOPE_COLS))
    w("\\.")

    w("""
CREATE TEMP TABLE _jobmeta (
    slug text, discovered integer, saved integer, errors integer, notes text,
    job_id uuid, artifact_run_key text, started_at timestamptz,
    finished_at timestamptz
) ON COMMIT DROP;""")
    w(
        "COPY _jobmeta (slug, discovered, saved, errors, notes, job_id, artifact_run_key, started_at, finished_at) FROM stdin;"
    )
    for jm in job_meta:
        w(
            "\t".join(
                copy_field(v)
                for v in (
                    jm["slug"],
                    jm["discovered"],
                    jm["saved"],
                    jm["errors"],
                    replace_invalid_text(jm["notes"]) if isinstance(jm["notes"], str) else jm["notes"],
                    jm["job_id"],
                    jm["artifact_run_key"],
                    started_at,
                    jm.get("finished_at") or finished_at,
                )
            )
        )
    w("\\.")
    w("SET LOCAL statement_timeout = '600s';")
    if daum_fallback_guard:
        w("""
-- A committed immutable fallback artifact must be resolved by readback, not
-- re-probed and replayed with a potentially different held partition.
DO $$ BEGIN
 IF EXISTS (
   SELECT 1 FROM _jobmeta jm JOIN credeals.cre_brokerages b ON b.slug=jm.slug
   JOIN credeals.cre_scrape_jobs j
     ON j.id=jm.job_id OR (j.brokerage_id=b.id AND j.artifact_run_key=jm.artifact_run_key)
   WHERE jm.slug='daum-commercial'
 ) THEN RAISE EXCEPTION 'DAUM fallback artifact already committed; use exact readback'; END IF;
END $$;
""")
    if has_interra:
        from interra.identity_sql import replay_guard_sql

        w(replay_guard_sql(interra_identity_binding))
    if buildout_pilot_jobs:
        w(replay_fence_sql(buildout_pilot_jobs))
    if partition_before_job:
        w(partition_before_job)

    w("""
-- Fail loudly if a sourceKey maps to a brokerage slug that is not seeded.
DO $$
DECLARE missing text;
BEGIN
    SELECT string_agg(DISTINCT s.slug, ', ') INTO missing
    FROM (
      SELECT slug FROM _stage
      UNION ALL
      SELECT slug FROM _inventory_only
      UNION ALL
      SELECT slug FROM _inventory_only_scope
    ) s
    LEFT JOIN credeals.cre_brokerages b ON b.slug = s.slug
    WHERE b.id IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'unseeded brokerage slug(s): % (run sql/001_cre_brokerages.sql)', missing;
    END IF;
END $$;

-- Create stable per-brokerage jobs before lifecycle events reference them.
-- Replaying the same immutable artifact resolves to the same job id/key.
INSERT INTO credeals.cre_scrape_jobs
    (id, brokerage_id, status, started_at, completed_at,
     listings_discovered, listings_scraped, listings_saved, errors_count, notes,
     artifact_run_key)
SELECT jm.job_id, b.id,
       CASE WHEN jm.errors > 0 THEN 'partial' ELSE 'completed' END,
       jm.started_at, jm.finished_at,
       jm.discovered, jm.saved, jm.saved, jm.errors, jm.notes,
       jm.artifact_run_key
FROM _jobmeta jm JOIN credeals.cre_brokerages b ON b.slug = jm.slug
ON CONFLICT DO NOTHING;""")
    if buildout_pilot_jobs:
        w(replay_fence_sql(buildout_pilot_jobs))

    w("""
-- Provider cards without a stable listing URL are enumeration evidence only.
-- Keep them out of canonical cre_listings (no fake URL or stable-history
-- claim), but persist their provisional identity in cre_source_index so the
-- current inventory is not silently discarded.
-- This table is a required production migration. Fail the transaction loudly
-- if it is absent rather than silently dropping enumeration evidence.
DO $$
DECLARE stale_source text;
BEGIN
  SELECT scope.source_key INTO stale_source
  FROM _inventory_only_scope scope
  JOIN credeals.cre_brokerages b ON b.slug = scope.slug
  WHERE EXISTS (
    SELECT 1
    FROM credeals.cre_source_index prior
    WHERE prior.brokerage_id = b.id
      AND prior.source_key = scope.source_key
      AND (
        prior.external_id LIKE scope.external_id_like
        OR prior.external_id = scope.watermark_external_id
      )
      AND prior.last_enumerated_at > scope.observed_at
  )
  LIMIT 1;
  IF stale_source IS NOT NULL THEN
    RAISE EXCEPTION
      'refusing stale inventory-only replay for source %', stale_source;
  END IF;
END $$;

INSERT INTO credeals.cre_source_index AS si (
  brokerage_id, external_id, source_key, url, fingerprint,
  soft_deleted, observed_status, observation_present, presence_generation,
  presence_changed_at, first_seen, last_seen, last_enumerated_at
)
SELECT b.id, i.external_id, i.source_key, i.url, i.fingerprint,
       false, i.observed_status, true, 0, i.observed_at,
       i.observed_at, i.observed_at, i.observed_at
FROM _inventory_only i
JOIN credeals.cre_brokerages b ON b.slug = i.slug
ON CONFLICT (brokerage_id, external_id) DO UPDATE SET
  source_key = EXCLUDED.source_key,
  url = EXCLUDED.url,
  fingerprint = EXCLUDED.fingerprint,
  soft_deleted = false,
  observed_status = EXCLUDED.observed_status,
  presence_generation = CASE
    WHEN si.observation_present IS DISTINCT FROM true
    THEN si.presence_generation + 1 ELSE si.presence_generation END,
  presence_changed_at = CASE
    WHEN si.observation_present IS DISTINCT FROM true
    THEN EXCLUDED.last_enumerated_at ELSE si.presence_changed_at END,
  observation_present = true,
  last_seen = EXCLUDED.last_seen,
  last_enumerated_at = EXCLUDED.last_enumerated_at
WHERE EXCLUDED.last_enumerated_at > si.last_enumerated_at;

-- A strict full source enumeration makes absence meaningful for the
-- provisional namespace. Retire vanished cards in the monitor index only;
-- never infer a canonical listing disappearance from these mutable card IDs.
UPDATE credeals.cre_source_index si
SET soft_deleted = true,
    presence_generation = CASE
      WHEN si.observation_present IS DISTINCT FROM false
      THEN si.presence_generation + 1 ELSE si.presence_generation END,
    presence_changed_at = CASE
      WHEN si.observation_present IS DISTINCT FROM false
      THEN scope.observed_at ELSE si.presence_changed_at END,
    observation_present = false,
    last_enumerated_at = scope.observed_at
FROM _inventory_only_scope scope
JOIN credeals.cre_brokerages b ON b.slug = scope.slug
WHERE si.brokerage_id = b.id
  AND si.source_key = scope.source_key
  AND si.external_id LIKE scope.external_id_like
  AND si.soft_deleted = false
  AND si.last_enumerated_at < scope.observed_at
  AND NOT EXISTS (
    SELECT 1
    FROM _inventory_only current
    WHERE current.slug = scope.slug
      AND current.source_key = scope.source_key
      AND current.external_id = si.external_id
  );

-- Persist a namespace-level high-water mark even when a valid full run
-- contains zero provisional cards. Without this sentinel, replaying an older
-- nonempty artifact after a newer empty snapshot could resurrect stale cards.
-- The sentinel is always soft-deleted and uses a non-card external-id prefix,
-- so current inventory queries and monitor disappearance logic exclude it.
INSERT INTO credeals.cre_source_index AS si (
  brokerage_id, external_id, source_key, url, fingerprint,
  soft_deleted, observed_status, observation_present, presence_generation,
  presence_changed_at, first_seen, last_seen, last_enumerated_at
)
SELECT b.id,
       scope.watermark_external_id,
       scope.source_key,
       scope.watermark_url,
       scope.watermark_fingerprint,
       true,
       NULL,
       false,
       0,
       scope.observed_at,
       scope.observed_at,
       scope.observed_at,
       scope.observed_at
FROM _inventory_only_scope scope
JOIN credeals.cre_brokerages b ON b.slug = scope.slug
ON CONFLICT (brokerage_id, external_id) DO UPDATE SET
  source_key = EXCLUDED.source_key,
  url = EXCLUDED.url,
  fingerprint = EXCLUDED.fingerprint,
  soft_deleted = true,
  observed_status = NULL,
  presence_generation = CASE
    WHEN si.observation_present IS DISTINCT FROM false
    THEN si.presence_generation + 1 ELSE si.presence_generation END,
  presence_changed_at = CASE
    WHEN si.observation_present IS DISTINCT FROM false
    THEN EXCLUDED.last_enumerated_at ELSE si.presence_changed_at END,
  observation_present = false,
  last_seen = EXCLUDED.last_seen,
  last_enumerated_at = EXCLUDED.last_enumerated_at
WHERE EXCLUDED.last_enumerated_at > si.last_enumerated_at;
""")

    if any(row["slug"] == "cbre" for row in rows):
        w("""
-- CBRE Deal Flow may expose the same provider `pv` token under agreement,
-- brochure, legacy landing, and modern landing paths. Reconcile by the
-- provider token rather than the full URL. Prefer one active identity; when no
-- active row exists, one unique historical identity is reused and resurrected.
-- Ambiguous relevant identities fail the transaction and must be explicitly
-- consolidated, never guessed.
CREATE TEMP TABLE _dealflow_pv_identity ON COMMIT DROP AS
SELECT b.slug,
       substring(t.source_url from '[?&]pv=([^&#]+)') AS provider_pv,
       COALESCE(
         min(t.external_id) FILTER (WHERE t.deleted_at IS NULL),
         min(t.external_id)
       ) AS external_id,
       count(*) FILTER (WHERE t.deleted_at IS NULL) AS active_count,
       count(*) AS total_count
  FROM credeals.cre_listings t
  JOIN credeals.cre_brokerages b ON b.id = t.brokerage_id
  WHERE b.slug = 'cbre'
    AND t.external_id LIKE 'dealflow:%'
    AND t.source_url IS NOT NULL
    AND substring(t.source_url from '[?&]pv=([^&#]+)') IS NOT NULL
  GROUP BY b.slug, substring(t.source_url from '[?&]pv=([^&#]+)');

DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM _dealflow_pv_identity e
    JOIN _stage s
      ON s.slug = e.slug
     AND substring(s.source_url from '[?&]pv=([^&#]+)') = e.provider_pv
    WHERE (
        e.active_count > 1
        OR (e.active_count = 0 AND e.total_count > 1)
      )
      AND jsonb_path_exists(s.raw_data, '$.**.sourceKey ? (@ == "cbre-dealflow")')
  ) THEN
    RAISE EXCEPTION
      'ambiguous active CBRE Deal Flow provider pv identity; consolidate duplicates before ingest';
  END IF;
END $$;

UPDATE _stage s
SET external_id = e.external_id
FROM _dealflow_pv_identity e
WHERE s.slug = e.slug
  AND substring(s.source_url from '[?&]pv=([^&#]+)') = e.provider_pv
  AND (
    e.active_count = 1
    OR (e.active_count = 0 AND e.total_count = 1)
  )
  AND jsonb_path_exists(s.raw_data, '$.**.sourceKey ? (@ == "cbre-dealflow")')
  AND s.external_id IS DISTINCT FROM e.external_id;
""")

    w("""
CREATE TEMP TABLE _src ON COMMIT DROP AS
SELECT b.id AS brokerage_id, s.*
FROM _stage s JOIN credeals.cre_brokerages b ON b.slug = s.slug;""")
    if interra_identity_binding is not None:
        if (mark_missing_slugs or inventory_only_rows or inventory_only_scopes
                or len(job_meta) != 1 or job_meta[0]["slug"] != "interra-realty"):
            raise ValueError("Interra identity holds require additive Interra-only staging")
        from interra.identity_sql import build_guard_sql, build_receipt_sql

        w(build_guard_sql(rows, interra_identity_binding))
    if daum_identity_guard:
        w(daum_identity_guard)
        w("""
CREATE TEMP TABLE _daum_identity_emitted_held ON COMMIT DROP AS
SELECT h.brokerage_id, h.external_id FROM _daum_identity_held h
JOIN _src s USING (brokerage_id, external_id);
""")
    if daum_fallback_guard:
        w(daum_fallback_guard)
    if daum_identity_guard:
        w("""
DELETE FROM _src s USING _daum_identity_held h
 WHERE s.brokerage_id=h.brokerage_id AND s.external_id=h.external_id;
""")

    from source_fields.buildout import observation_sources
    observation_slugs = {job["slug"] for job in job_meta} & observation_sources()
    if observation_slugs:
        from source_fields.buildout_observation_sql import identity_guard_sql
        if partition_before_guard:
            w(partition_before_guard)
        w(identity_guard_sql(observation_slugs))
        if partition_held:
            w(partition_held)

    w(f"""
-- Capture the checkpoint-quality baseline before any listing or child mutation.
-- Scope it to canonical source keys present in this ingest, not the folded
-- brokerage slug, so a child regression in one source cannot be hidden by a
-- sibling source sharing the brokerage.
CREATE TEMP TABLE _ingest_child_sources ON COMMIT DROP AS
SELECT DISTINCT brokerage_id, source_key
FROM (
  SELECT s.brokerage_id, {staged_source_key_sql} AS source_key
  FROM _src s
  JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
) staged_sources
WHERE source_key IS NOT NULL;
-- Temporary tables start without statistics. Give the planner the actual
-- feed size before it chooses between scoped probes and a full child scan.
ANALYZE _ingest_child_sources;

-- Each canonical source key belongs to one brokerage. Restrict by that ID
-- before resolving source keys, then keep the exact folded-feed comparison.
CREATE TEMP TABLE _active_child_scope_before ON COMMIT DROP AS
SELECT l.id AS listing_id, ingest_scope.source_key
FROM _ingest_child_sources ingest_scope
JOIN credeals.cre_listings l ON l.brokerage_id = ingest_scope.brokerage_id
JOIN credeals.cre_brokerages b ON b.id = l.brokerage_id
WHERE l.deleted_at IS NULL AND {live_source_key_sql} = ingest_scope.source_key;
ANALYZE _active_child_scope_before;

-- Snapshot per-listing counts before mutation. The final guard compares only
-- parents that remain active after reconciliation: a legitimately retired
-- parent must not look like destructive child loss, while a parser collapse on
-- a retained parent must still fail the whole transaction.
CREATE TEMP TABLE _child_counts_by_listing_before ON COMMIT DROP AS
SELECT a.listing_id, a.source_key, 'contacts'::text AS child_type,
       count(c.listing_id)::bigint AS child_count
FROM _active_child_scope_before a
LEFT JOIN credeals.cre_listing_contacts c ON c.listing_id = a.listing_id
GROUP BY a.listing_id, a.source_key
UNION ALL
SELECT a.listing_id, a.source_key, 'documents'::text, count(d.listing_id)::bigint
FROM _active_child_scope_before a
LEFT JOIN credeals.cre_listing_documents d ON d.listing_id = a.listing_id
  AND NOT {boilerplate_document_sql}
GROUP BY a.listing_id, a.source_key
UNION ALL
SELECT a.listing_id, a.source_key, 'images'::text, count(i.listing_id)::bigint
FROM _active_child_scope_before a
LEFT JOIN credeals.cre_listing_images i ON i.listing_id = a.listing_id
GROUP BY a.listing_id, a.source_key;
""")

    if colliers_first_party_transition:
        w(f"""
-- Colliers' legacy renderer captured image size variants, malformed entity
-- suffixes, and recommendation-carousel images on unrelated parents. Preserve
-- the distinct underlying asset baseline before any child replacement so the
-- one reviewed first-party transition can reject real asset loss without
-- protecting known row-multiplication defects.
{image_outcome_table_sql}
CREATE TEMP TABLE _colliers_semantic_images_before ON COMMIT DROP AS
SELECT count(DISTINCT regexp_replace(
         regexp_replace(lower(i.url), '&quot;+$', ''),
         '-(?:w|672-404)$', ''
       ))::bigint AS semantic_count
FROM _active_child_scope_before a
JOIN credeals.cre_listing_images i ON i.listing_id = a.listing_id
WHERE a.source_key = 'colliers-main';
""")

    w("""
DO $$ BEGIN
  IF EXISTS (
    SELECT 1
    WHERE to_regclass('credeals.cre_listing_media') IS NOT NULL
  ) THEN
    INSERT INTO _child_counts_by_listing_before
    SELECT a.listing_id, a.source_key, 'media', count(m.listing_id)
    FROM _active_child_scope_before a
    LEFT JOIN credeals.cre_listing_media m ON m.listing_id = a.listing_id
    GROUP BY a.listing_id, a.source_key;
  END IF;
  IF EXISTS (
    SELECT 1
    WHERE to_regclass('credeals.cre_listing_links') IS NOT NULL
  ) THEN
    INSERT INTO _child_counts_by_listing_before
    SELECT a.listing_id, a.source_key, 'links', count(k.listing_id)
    FROM _active_child_scope_before a
    LEFT JOIN credeals.cre_listing_links k ON k.listing_id = a.listing_id
    GROUP BY a.listing_id, a.source_key;
  END IF;
END $$;""")
    if tw_parts:
        w(tw_parts["before"])
        w(tw_parts["project"])

    w(
        """
-- Cushman's provider GUID is not a durable property identity. Fixed artifacts
-- stage URL-v1 identities, but inserting one beside an active legacy GUID row
-- would grow the exact duplicate-URL defect this repair is intended to stop.
-- Fail closed until the one-time identity migration has renamed/merged the
-- active legacy row while preserving its UUID, detail, and children.
DO $$
DECLARE
    legacy_rows bigint;
BEGIN
    SELECT count(*) INTO legacy_rows
    FROM credeals.cre_listings t
    WHERE t.deleted_at IS NULL
      AND (
        t.external_id IS NULL
        OR t.external_id !~ '^url:v1:[0-9a-f]{32}$'
      )
      AND EXISTS (
        SELECT 1
        FROM _src s
        WHERE s.brokerage_id = t.brokerage_id
          AND jsonb_path_exists(
            s.raw_data,
            '$.**.sourceKey ? (@ == "cushman-wakefield")'
          )
      );
    IF legacy_rows > 0 THEN
      RAISE EXCEPTION
        'Cushman URL-v1 identity repair required for % active legacy identity row(s); refusing duplicate growth',
        legacy_rows;
    END IF;
END $$;

""")
    w(f"""
-- JLL Investor prospective URL collision pairs include every live brokerage
-- counterpart. Staged rows replace prior URL/deleted state exactly as the upsert
-- does; unchanged historical pairs are not a new collision or a repair waiver.
DO $$
DECLARE
    conflicting_rows bigint;
BEGIN
    WITH investor_brokerages AS MATERIALIZED (
      SELECT DISTINCT s.brokerage_id
      FROM _src s JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
      WHERE {staged_source_key_sql} = 'jll-investor'
    ), before_rows AS MATERIALIZED (
      SELECT t.brokerage_id, t.external_id, t.source_url,
             'stored:' || t.id::text AS row_key
      FROM credeals.cre_listings t
      JOIN investor_brokerages ib ON ib.brokerage_id = t.brokerage_id
      WHERE t.deleted_at IS NULL
    ), prospective_rows AS MATERIALIZED (
      SELECT t.brokerage_id, t.source_url, t.row_key, false AS investor_stage
      FROM before_rows t
      WHERE NOT EXISTS (
        SELECT 1 FROM _src s
        WHERE s.brokerage_id = t.brokerage_id AND s.external_id = t.external_id
      )
      UNION ALL
      SELECT s.brokerage_id, s.source_url,
             COALESCE('stored:' || t.id::text, 'new:' || s.external_id),
             {staged_source_key_sql} = 'jll-investor'
      FROM _src s JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
      JOIN investor_brokerages ib ON ib.brokerage_id = s.brokerage_id
      LEFT JOIN credeals.cre_listings t
        ON t.brokerage_id = s.brokerage_id AND t.external_id = s.external_id
      WHERE NOT ({jll_partial_source_sql}
                 AND {staged_source_key_sql} = 'jll-investor'
                 AND t.id IS NOT NULL AND t.deleted_at IS NOT NULL)
        AND NOT ({jll_partial_held_sql} AND {staged_source_key_sql} = 'jll-investor')
    )
    SELECT count(*) INTO conflicting_rows FROM (
      SELECT a.brokerage_id, a.source_url, a.row_key, b.row_key
      FROM prospective_rows a JOIN prospective_rows b
        ON b.brokerage_id = a.brokerage_id AND b.source_url = a.source_url
       AND a.row_key < b.row_key
      WHERE a.investor_stage OR b.investor_stage
      EXCEPT
      SELECT a.brokerage_id, a.source_url, a.row_key, b.row_key
      FROM before_rows a JOIN before_rows b
        ON b.brokerage_id = a.brokerage_id AND b.source_url = a.source_url
       AND a.row_key < b.row_key
    ) added_pairs;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION
        'JLL Investor URL collision growth (% new pair(s)); reviewed identity reconciliation required',
        conflicting_rows;
    END IF;
END $$;

""")
    w("""
-- Interra switched from legacy listing/<slug> keys to native WordPress IDs.
-- Exact URL overlap across those namespaces requires a reviewed identity repair,
-- not an additive INSERT beside the existing row. Match the validator's exact
-- source_url/non-soft-deleted scope without guessing aliases or changing IDs.
DO $$
DECLARE
    conflicting_rows bigint;
BEGIN
    SELECT count(*) INTO conflicting_rows
    FROM _src s
    JOIN credeals.cre_listings t
      ON t.brokerage_id = s.brokerage_id
     AND t.source_url = s.source_url
     AND t.external_id IS DISTINCT FROM s.external_id
    WHERE t.deleted_at IS NULL
      AND jsonb_path_exists(
        s.raw_data, '$.**.sourceKey ? (@ == "interra-realty")'
      );
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION
        'Interra identity repair required for % existing URL collision(s); refusing duplicate growth',
        conflicting_rows;
    END IF;
    -- Also refuse conflicting incoming IDs before either can become an existing
    -- row. Preserve exact source and brokerage scope; do not invent aliases.
    WITH incoming_interra AS MATERIALIZED (
      SELECT s.brokerage_id, s.external_id, s.source_url
      FROM _src s
      WHERE jsonb_path_exists(
        s.raw_data, '$.**.sourceKey ? (@ == "interra-realty")'
      )
    )
    SELECT count(*) INTO conflicting_rows
    FROM incoming_interra s
    JOIN incoming_interra other
      ON other.brokerage_id = s.brokerage_id
     AND other.source_url = s.source_url
     AND other.external_id IS DISTINCT FROM s.external_id;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION
        'Interra incoming inventory contains conflicting identities for the same URL; refusing duplicate growth';
    END IF;
END $$;


-- DAUM keeps historical literal property-path keys. Refuse contradictory
-- staged/historical associations before DML, including soft-deleted parents.
-- Only explicitly preserved positive WordPress IDs are comparable. Missing old
-- native IDs remain unknown; no historical identity is inferred or repaired.
DO $$
DECLARE
    conflicting_rows bigint;
BEGIN
    CREATE TEMP TABLE _daum_identity_claims ON COMMIT DROP AS
    SELECT s.brokerage_id, s.external_id, s.source_url,
           ARRAY(SELECT DISTINCT n.value #>> '{}'
                 FROM jsonb_path_query(s.raw_data, '$.**.daumPostId') n(value)) AS native_ids
    FROM _src s
    WHERE jsonb_path_exists(s.raw_data, '$.**.sourceKey ? (@ == "daum-commercial")');

    SELECT count(*) INTO conflicting_rows
    FROM _daum_identity_claims s
    WHERE s.source_url IS NULL OR s.external_id IS NULL
       OR s.source_url !~ '^https://daumcommercial[.]com/property/[^/?#]+/$'
       OR s.external_id IS DISTINCT FROM substr(
           s.source_url, length('https://daumcommercial.com/') + 1,
           length(s.source_url) - length('https://daumcommercial.com/') - 1)
       OR cardinality(s.native_ids) <> 1
       OR CASE WHEN s.native_ids[1] ~ '^[1-9][0-9]{0,15}$'
               THEN s.native_ids[1]::numeric > 9007199254740991
               ELSE true END;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION 'DAUM identity contradiction in incoming URL/path/native claims; refusing mutation';
    END IF;

    CREATE TEMP TABLE _daum_historical_identity_claims ON COMMIT DROP AS
    SELECT t.brokerage_id, t.external_id, t.source_url,
           ARRAY(SELECT DISTINCT n.value #>> '{}'
                 FROM jsonb_path_query(t.raw_data, '$.**.daumPostId') n(value)
                 WHERE n.value <> 'null'::jsonb) AS native_ids
    FROM credeals.cre_listings t
    WHERE EXISTS (
      SELECT 1 FROM _daum_identity_claims s WHERE s.brokerage_id = t.brokerage_id
    );

    SELECT count(*) INTO conflicting_rows
    FROM _daum_identity_claims s
    JOIN _daum_historical_identity_claims t ON t.brokerage_id = s.brokerage_id
    WHERE """ + daum_historical_conflict + """;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION 'DAUM identity contradiction in historical rows; refusing mutation';
    END IF;

    SELECT count(*) INTO conflicting_rows
    FROM _daum_identity_claims s
    JOIN _daum_identity_claims other ON other.brokerage_id = s.brokerage_id
    WHERE (other.source_url = s.source_url AND other.external_id IS DISTINCT FROM s.external_id)
       OR (other.external_id = s.external_id AND other.source_url IS DISTINCT FROM s.source_url)
       OR (other.native_ids[1] = s.native_ids[1]
           AND (other.source_url IS DISTINCT FROM s.source_url OR other.external_id IS DISTINCT FROM s.external_id))
       OR ((other.source_url = s.source_url OR other.external_id = s.external_id)
           AND other.native_ids[1] IS DISTINCT FROM s.native_ids[1]);
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION 'DAUM identity contradiction within incoming cohort; refusing mutation';
    END IF;
END $$;

-- The transaction-wide lifecycle advisory lock above serializes every generated
-- bulk ingest and reviewed reconciliation. Do not also retain one advisory lock
-- per identity: a complete high-volume source can exceed PostgreSQL's shared
-- lock table before reaching the upsert. Lock existing lifecycle rows in the
-- canonical source-index-then-listing order; the unique identity constraints
-- serialize new-row conflicts.
-- Lock present source-index rows after the transaction-wide lifecycle lock.
""" + targeted_queue + """CREATE TEMP TABLE _present_source_locks ON COMMIT DROP AS
SELECT si.id
FROM credeals.cre_source_index si
""" + source_lock_selector + """
ORDER BY si.id
FOR UPDATE OF si;

-- Lock present canonical listing rows after the corresponding source rows.
CREATE TEMP TABLE _present_listing_locks ON COMMIT DROP AS
SELECT t.id
FROM credeals.cre_listings t
""" + listing_lock_selector + """
ORDER BY t.id
FOR UPDATE OF t;

-- Essex keeps historical literal property-path keys. Refuse contradictory
-- staged/historical associations before DML, including soft-deleted parents.
-- Only typed WordPress page claims are comparable. Old currentPropertyId variables
-- remain observed metadata; missing old page IDs are unknown, never inferred.
DO $$
DECLARE
    conflicting_rows bigint;
BEGIN
    CREATE TEMP TABLE _essex_identity_claims ON COMMIT DROP AS
    """ + incoming_claims_sql() + """;

    SELECT count(*) INTO conflicting_rows
    FROM (""" + invalid_incoming_sql() + """) AS invalid_claims;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION 'Essex identity contradiction in incoming URL/path/native claims; refusing mutation';
    END IF;

    CREATE TEMP TABLE _essex_historical_identity_claims ON COMMIT DROP AS
    """ + historical_claims_sql() + """;

    SELECT count(*) INTO conflicting_rows
    FROM (""" + historical_conflicts_sql() + """) AS historical_conflicts;
    IF conflicting_rows > 0{essex_positive_historical_exception} THEN
      RAISE EXCEPTION 'Essex identity contradiction in historical rows; refusing mutation';
    END IF;

    SELECT count(*) INTO conflicting_rows
    FROM _essex_identity_claims s
    JOIN _essex_identity_claims other ON other.brokerage_id = s.brokerage_id
    WHERE (other.source_url = s.source_url AND other.external_id IS DISTINCT FROM s.external_id)
       OR (other.external_id = s.external_id AND other.source_url IS DISTINCT FROM s.source_url)
       OR (other.native_ids[1] = s.native_ids[1]
           AND (other.source_url IS DISTINCT FROM s.source_url OR other.external_id IS DISTINCT FROM s.external_id))
       OR ((other.source_url = s.source_url OR other.external_id = s.external_id)
           AND other.native_ids[1] IS DISTINCT FROM s.native_ids[1]);
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION 'Essex identity contradiction within incoming cohort; refusing mutation';
    END IF;
END $$;
{essex_positive_guard}

CREATE TEMP TABLE _pyramid_native_transitions (
  brokerage_id uuid NOT NULL, external_id text NOT NULL,
  PRIMARY KEY (brokerage_id, external_id)
) ON COMMIT DROP;
{daum_subset_guard}{pyramid_subset_guard}{pyramid_guard_sql}{jll_partial_guard}{newmark_page_guard_sql}
-- Pyramid preserves historical literal path identities. Inspect the actual
-- staged cohort and every historical parent, including soft-deleted rows,
-- before an upsert can overwrite a contradictory URL or create a duplicate.
-- Literal comparisons deliberately do not invent aliases or repair old keys.
DO $$
DECLARE
    conflicting_rows bigint;
BEGIN
    SELECT count(*) INTO conflicting_rows FROM (
{pyramid_historical_rows}
    ) AS pyramid_historical_conflicts;
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION
        'Pyramid identity contradiction in % historical row(s); refusing mutation',
        conflicting_rows;
    END IF;
    WITH incoming_pyramid AS MATERIALIZED (
      SELECT s.brokerage_id, s.external_id, s.source_url
      FROM _src s
      WHERE jsonb_path_exists(
        s.raw_data, '$.**.sourceKey ? (@ == "pyramid-brokerage")'
      )
    )
    SELECT count(*) INTO conflicting_rows
    FROM incoming_pyramid s
    JOIN incoming_pyramid other
      ON other.brokerage_id = s.brokerage_id
     AND (
       (other.source_url = s.source_url AND other.external_id IS DISTINCT FROM s.external_id)
       OR (other.external_id = s.external_id AND other.source_url IS DISTINCT FROM s.source_url)
     );
    IF conflicting_rows > 0 THEN
      RAISE EXCEPTION
        'Pyramid identity contradiction within incoming cohort; refusing mutation';
    END IF;
END $$;

-- Carry the transition's additive policy into subsequent refreshes. A later
-- native ID match alone cannot establish continuity for the older children.
UPDATE _src s SET raw_data = s.raw_data || jsonb_build_object(
  'pyramidNativeTransitionPreserve', true,
  'pyramidTransitionPrior', COALESCE(t.raw_data->'pyramidTransitionPrior', to_jsonb(t.raw_data::text)),
  'preserveChildCollections', true,
  'detailObservedWithChildPreservation', true)
FROM credeals.cre_listings t
WHERE t.brokerage_id = s.brokerage_id AND t.external_id = s.external_id
  AND t.source_url = s.source_url
  AND s.raw_data->>'sourceKey' = 'pyramid-brokerage'
  AND (t.raw_data->'pyramidNativeTransitionPreserve' = 'true'::jsonb
       OR (s.raw_data#>>'{missingFieldEvidence,method}' = 'source_detail_and_taxonomy'
           AND s.raw_data->'preserveChildCollections' = 'true'::jsonb)
       OR EXISTS (SELECT 1 FROM _pyramid_native_transitions x
                  WHERE x.brokerage_id = s.brokerage_id AND x.external_id = s.external_id));
-- (H4a) Capture prior watched values AFTER both lifecycle rows are locked but
-- BEFORE the upsert mutates them, so history and presence snapshots cannot be
-- stale relative to a concurrent retirement.
CREATE TEMP TABLE _prior_vals ON COMMIT DROP AS
SELECT t.id, t.brokerage_id, t.external_id,
       t.sale_price_usd, t.sale_price_per_sf, t.lease_rate_min, t.lease_rate_max,
       t.status, t.cap_rate, t.deleted_at{avison_price_sql["prior_select"]}
FROM credeals.cre_listings t
JOIN _src s ON s.brokerage_id = t.brokerage_id AND s.external_id = t.external_id;

{avison_price_sql.get("transition_sql", "")}

CREATE TEMP TABLE _prior_source_presence ON COMMIT DROP AS
SELECT s.brokerage_id, s.external_id,
       si.observation_present, COALESCE(si.presence_generation, 0) AS presence_generation
FROM _src s
LEFT JOIN credeals.cre_source_index si
  ON si.brokerage_id = s.brokerage_id AND si.external_id = s.external_id;

-- Preserve DAUM fallback native observations across later ordinary upserts.
CREATE TEMP TABLE _daum_fallback_prior ON COMMIT DROP AS
SELECT t.id, t.raw_data->'daumTitleFallbackHistory' AS evidence,
       t.raw_data->'latestDaumTitleFallbackObservation' AS latest
FROM credeals.cre_listings t JOIN _src s
 ON s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id
WHERE s.slug='daum-commercial' AND jsonb_typeof(t.raw_data)='object'
 AND t.raw_data ? 'daumTitleFallbackHistory';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s WHERE s.slug='daum-commercial'
    AND (s.raw_data ? 'daumTitleFallbackHistory'
         OR s.raw_data ? 'latestDaumTitleFallbackObservation'
         OR s.raw_data ? 'daumFreshnessOwner'))
 THEN RAISE EXCEPTION 'DAUM fallback evidence key collision'; END IF;
END $$;

-- Preserve source-native Colliers evidence across later full upserts. The
-- source-specific bounded partial path reserves this member; any incoming
-- collision is ambiguous and must roll back instead of overwriting either.
CREATE TEMP TABLE _colliers_native_prior ON COMMIT DROP AS
SELECT t.id, t.raw_data->'colliersNativeObservations' AS evidence
FROM credeals.cre_listings t JOIN _src s
 ON s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id
WHERE s.slug='colliers' AND t.external_id NOT LIKE 'main:%'
 AND jsonb_typeof(t.raw_data)='object' AND t.raw_data ? 'colliersNativeObservations';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s WHERE s.slug='colliers' AND s.external_id NOT LIKE 'main:%'
    AND s.raw_data ? 'colliersNativeObservations')
 THEN RAISE EXCEPTION 'Colliers native evidence key collision'; END IF;
END $$;
-- Preserve private Lyon search history when an ordinary full source upsert
-- refreshes raw_data. Existing evidence is opaque; incoming collisions refuse.
CREATE TEMP TABLE _lyon_search_prior ON COMMIT DROP AS
SELECT t.id, t.external_id, t.raw_data->'lyonSearchObservations' AS evidence
FROM credeals.cre_listings t JOIN _src s
 ON s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id
WHERE s.slug='lyon-stahl' AND jsonb_typeof(t.raw_data)='object'
 AND t.raw_data ? 'lyonSearchObservations';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s WHERE s.slug='lyon-stahl' AND s.raw_data ? 'lyonSearchObservations')
 THEN RAISE EXCEPTION 'Lyon search evidence key collision'; END IF;
END $$;
-- Preserve the opaque positive-only Deal Flow history after a full refresh.
CREATE TEMP TABLE _dealflow_shortfall_prior ON COMMIT DROP AS
SELECT t.id, t.raw_data->'cbreDealflowShortfallObservations' AS evidence
FROM credeals.cre_listings t JOIN _src s
 ON s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id
WHERE s.slug='cbre' AND s.external_id LIKE 'dealflow:%' AND s.external_id NOT LIKE 'dealflow:card:%'
 AND jsonb_typeof(t.raw_data)='object' AND t.raw_data ? 'cbreDealflowShortfallObservations';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s WHERE s.slug='cbre' AND s.external_id LIKE 'dealflow:%'
    AND s.external_id NOT LIKE 'dealflow:card:%'
    AND jsonb_path_exists(s.raw_data, '$.**.cbreDealflowShortfallObservations'))
 THEN RAISE EXCEPTION 'Deal Flow shortfall evidence key collision'; END IF;
END $$;
-- Retain source-post observations when a later complete NAI ingest refreshes
-- the parent. An incoming reserved key is ambiguous and cannot replace them.
CREATE TEMP TABLE _nai_post_prior ON COMMIT DROP AS
SELECT t.id, t.raw_data->'naiPublicPostHistory' AS evidence
FROM credeals.cre_listings t JOIN _src s
 ON s.brokerage_id=t.brokerage_id AND s.external_id=t.external_id
WHERE s.slug='nai-global' AND t.external_id LIKE 'infabode:%'
 AND jsonb_typeof(t.raw_data)='object' AND t.raw_data ? 'naiPublicPostHistory';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _src s WHERE s.slug='nai-global'
    AND s.external_id LIKE 'infabode:%' AND s.raw_data ? 'naiPublicPostHistory')
 THEN RAISE EXCEPTION 'NAI post evidence key collision'; END IF;
END $$;
{targeted_guard}CREATE TEMP TABLE _up ON COMMIT DROP AS
WITH ins AS (
    INSERT INTO credeals.cre_listings AS t (
        brokerage_id, external_id, source_url, status, transaction_type,
        property_type, title, address, city, state, zip, lat, lng, market, submarket,
        size_sf, lot_size_sf, available_sf, min_divisible_sf, max_divisible_sf,
        floors, year_built, units, parking_spaces, parking_ratio,
        sale_price_usd, sale_price_per_sf, cap_rate, noi, gross_revenue, occupancy_rate,
        lease_rate_min, lease_rate_max, lease_rate_type, term_min_months, term_max_months,
        description, highlights, amenities, zoning, markdown,
        updated_date, scraped_at, raw_data, source_lastmod, canonical_key
    )
    SELECT brokerage_id, external_id, source_url,
           CASE WHEN {detail_source_insert_sql}
                THEN NULL ELSE COALESCE(status, 'active') END,
           CASE WHEN {detail_source_insert_sql} AND NOT (
                  ({essex_positive_source}) OR {jll_partial_source_sql} AND EXISTS
                    (SELECT 1 FROM credeals.cre_brokerages jb WHERE jb.id=s.brokerage_id AND jb.slug='jll'))
                THEN NULL ELSE transaction_type END,
           property_type, title, address, city, state, zip, lat, lng, market, submarket,
           size_sf, lot_size_sf, available_sf, min_divisible_sf, max_divisible_sf,
           floors, year_built, units, parking_spaces, parking_ratio,
           sale_price_usd, sale_price_per_sf, cap_rate, noi, gross_revenue, occupancy_rate,
           lease_rate_min, lease_rate_max, lease_rate_type, term_min_months, term_max_months,
           description,
           CASE WHEN jsonb_typeof(highlights) = 'array'
                THEN ARRAY(SELECT jsonb_array_elements_text(highlights)) END,
           CASE WHEN jsonb_typeof(amenities) = 'array'
                THEN ARRAY(SELECT jsonb_array_elements_text(amenities)) END,
           zoning, NULLIF(markdown, ''),
           updated_date,
           CASE
             WHEN {jll_partial_source_sql} AND EXISTS
                    (SELECT 1 FROM credeals.cre_brokerages jb WHERE jb.id=s.brokerage_id AND jb.slug='jll') THEN scraped_at
             WHEN {jll_prior_partial_source_sql} THEN scraped_at
             WHEN jsonb_path_exists(raw_data, '$.**.detailError')
               OR (
                 jsonb_path_exists(
                   raw_data,
                   '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                 )
                 AND NOT jsonb_path_exists(
                   raw_data,
                   '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                 )
               )
             THEN NULL
             ELSE scraped_at
           END,
           CASE
             WHEN {jll_partial_source_sql} AND EXISTS
                    (SELECT 1 FROM credeals.cre_brokerages jb WHERE jb.id=s.brokerage_id AND jb.slug='jll')
               THEN raw_data || jsonb_build_object('latestJllPartialObservation', raw_data)
             WHEN {essex_positive_source}
               THEN raw_data || jsonb_build_object('latestEssexPositiveObservation', raw_data::text)
             WHEN {jll_prior_partial_source_sql} THEN raw_data
             -- Keep the canonical privacy marker above any sparse observation.
             WHEN s.slug='jll' AND EXISTS (
               SELECT 1 FROM credeals.cre_brokerages b
               WHERE b.id=s.brokerage_id AND {jll_price_withheld_stage_sql}
             ) THEN raw_data
             -- A first-seen Newmark detail is not an inventory observation.
             -- Preserve its sparse source facts without manufacturing a feed
             -- clock or nesting them under latestInventoryObservation. Existing
             -- parents retain the established conflict/update reconciliation.
             WHEN {detail_source_insert_sql}
               AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                           WHERE nb.id=s.brokerage_id AND nb.slug='newmark')
               AND NOT EXISTS (SELECT 1 FROM _prior_vals prior
                               WHERE prior.brokerage_id=s.brokerage_id
                                 AND prior.external_id=s.external_id)
               THEN (raw_data - 'inventoryObservedAt' - 'latestInventoryObservation'
                            - 'newmarkUnqualifiedInventoryContext')
                    || CASE WHEN raw_data ?| ARRAY['inventoryObservedAt', 'latestInventoryObservation',
                                                   'newmarkUnqualifiedInventoryContext']
                         THEN jsonb_build_object('newmarkUnqualifiedInventoryContext',
                           jsonb_build_object('reported', (SELECT jsonb_object_agg(key, value)
                             FROM jsonb_each(raw_data)
                             WHERE key IN ('inventoryObservedAt', 'latestInventoryObservation',
                                           'newmarkUnqualifiedInventoryContext'))))
                         ELSE '{}'::jsonb END
                    || jsonb_build_object('newmarkEnrichmentRetained', true)
             WHEN jsonb_path_exists(raw_data, '$.**.detailError')
               OR (
                 jsonb_path_exists(
                   raw_data,
                   '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                 )
                 AND NOT jsonb_path_exists(
                   raw_data,
                   '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                 )
               )
             THEN jsonb_build_object(
                    'sourceKey', COALESCE(
                      raw_data->'sourceKey',
                      raw_data#>'{primary,sourceKey}',
                      raw_data#>'{secondary_pass,sourceKey}'
                    ),
                    'latestInventoryObservation', raw_data,
                    'inventoryObservedAt', to_jsonb(scraped_at)
                  )
             ELSE raw_data
           END,
           source_lastmod, canonical_key
    FROM _src s
    ON CONFLICT (brokerage_id, external_id) WHERE external_id IS NOT NULL
    DO UPDATE SET
        source_url        = EXCLUDED.source_url,
        -- (M5) Revival resets to 'active' only when the prior status was 'inactive'
        -- (a mark-missing soft-delete marker), not a real terminal (sold/leased/
        -- off_market) that flickered back into the feed. A terminal-bearing row that
        -- reappears stays with its terminal label; the board gate excludes it.
        status            = CASE
                              WHEN {detail_target_sql}
                                THEN t.status
                              WHEN t.status IS NULL
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages sb
                                            WHERE sb.id=EXCLUDED.brokerage_id AND sb.slug IN ('svn','newmark'))
                                THEN EXCLUDED.status
                              WHEN t.deleted_at IS NOT NULL AND t.status = 'inactive'
                                THEN 'active' ELSE t.status END,
        -- transaction_type NEVER narrows a known type. A partial/generic re-ingest
        -- (the generic enricher emits no transactionType, and the enrichment queue
        -- has no transaction column so cre_enrich tags every claimed row "sale")
        -- must not flip an existing 'lease'/'sale_or_lease' row to 'sale' and drop
        -- it off the for-lease board (v_cre_active_for_lease filters
        -- transaction_type IN ('lease','sale_or_lease')). Rules, mirroring
        -- merge_rows() across the sale+lease passes:
        --   existing 'sale_or_lease'                  -> keep (never narrow)
        --   incoming 'sale_or_lease'                  -> take (upgrade)
        --   existing NULL                             -> take incoming
        --   existing/incoming differ (sale vs lease)  -> 'sale_or_lease' (serves both)
        --   same single mode, or incoming NULL        -> keep existing
        transaction_type  = CASE
                              WHEN {essex_positive_target}
                                THEN COALESCE(t.transaction_type, EXCLUDED.transaction_type)
                              WHEN {jll_partial_target_sql} AND EXISTS
                                   (SELECT 1 FROM credeals.cre_brokerages jb
                                    WHERE jb.id=EXCLUDED.brokerage_id AND jb.slug='jll')
                                THEN COALESCE(t.transaction_type, EXCLUDED.transaction_type)
                              WHEN {detail_target_sql}
                                THEN t.transaction_type
                              WHEN t.transaction_type = 'sale_or_lease' THEN 'sale_or_lease'
                              WHEN EXCLUDED.transaction_type = 'sale_or_lease' THEN 'sale_or_lease'
                              WHEN t.transaction_type IS NULL THEN EXCLUDED.transaction_type
                              WHEN EXCLUDED.transaction_type IS NOT NULL
                                   AND EXCLUDED.transaction_type IS DISTINCT FROM t.transaction_type
                                   THEN 'sale_or_lease'
                              ELSE t.transaction_type
                            END,
        property_type     = COALESCE(EXCLUDED.property_type, t.property_type),
        -- A newly withheld JLL observation is an explicit visibility change,
        -- not an ordinary sparse field.  Its final staged projection is the
        -- sole authority: never retain a prior title/highlight when a sparse
        -- withheld pass omits it, because the row builder has already applied
        -- the narrow title redaction and omitted all highlights.
        title             = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN EXCLUDED.title
                                 {newmark_generic_title_case}ELSE COALESCE(EXCLUDED.title, t.title) END,
        address           = COALESCE(EXCLUDED.address, t.address),
        city              = COALESCE(EXCLUDED.city, t.city),
        state             = COALESCE(EXCLUDED.state, t.state),
        zip               = COALESCE(EXCLUDED.zip, t.zip),
        -- Treat coordinates as a single observation; retain partial values
        -- only if no prior component exists, never mix observations.
        lat               = CASE WHEN (EXCLUDED.lat IS NOT NULL AND EXCLUDED.lng IS NOT NULL)
                                      OR (t.lat IS NULL AND t.lng IS NULL)
                                 THEN EXCLUDED.lat ELSE t.lat END,
        lng               = CASE WHEN (EXCLUDED.lat IS NOT NULL AND EXCLUDED.lng IS NOT NULL)
                                      OR (t.lat IS NULL AND t.lng IS NULL)
                                 THEN EXCLUDED.lng ELSE t.lng END,
        size_sf           = CASE
                              WHEN {colliers_transition_row_sql} THEN EXCLUDED.size_sf
                              WHEN EXCLUDED.size_sf > 0 AND EXCLUDED.size_sf <= 1000000000
                                THEN EXCLUDED.size_sf
                              ELSE t.size_sf
                            END,
        market            = COALESCE(EXCLUDED.market, t.market),
        submarket         = COALESCE(EXCLUDED.submarket, t.submarket),
        lot_size_sf       = CASE WHEN {colliers_transition_row_sql}
                                 THEN EXCLUDED.lot_size_sf
                                 ELSE COALESCE(EXCLUDED.lot_size_sf, t.lot_size_sf) END,
        available_sf      = CASE WHEN {colliers_transition_row_sql}
                                 THEN EXCLUDED.available_sf
                                 ELSE COALESCE(EXCLUDED.available_sf, t.available_sf) END,
        min_divisible_sf  = CASE WHEN {colliers_transition_row_sql}
                                 THEN EXCLUDED.min_divisible_sf
                                 ELSE COALESCE(EXCLUDED.min_divisible_sf, t.min_divisible_sf) END,
        max_divisible_sf  = CASE WHEN {colliers_transition_row_sql}
                                 THEN EXCLUDED.max_divisible_sf
                                 ELSE COALESCE(EXCLUDED.max_divisible_sf, t.max_divisible_sf) END,
        floors            = COALESCE(EXCLUDED.floors, t.floors),
        year_built        = COALESCE(EXCLUDED.year_built, t.year_built),
        units             = CASE WHEN {colliers_transition_row_sql}
                                 THEN EXCLUDED.units
                                 ELSE COALESCE(EXCLUDED.units, t.units) END,
        parking_spaces    = COALESCE(EXCLUDED.parking_spaces, t.parking_spaces),
        parking_ratio     = COALESCE(EXCLUDED.parking_ratio, t.parking_ratio),
        -- (L1) COALESCE-keep: a transient parse miss (regex miss, "Call for offer")
        -- keeps the prior good numeric value rather than overwriting with NULL.
        -- A real new numeric value still overwrites because COALESCE picks the first
        -- non-NULL, which is EXCLUDED when present. Mirrors cap_rate, property_type,
        -- and other neighbors that already use COALESCE-keep. The lifted structured
        -- columns (noi/gross_revenue/occupancy_rate/divisible/term/parking/...) follow
        -- the same rule so a sparse detail pass never clobbers a fuller prior capture.
        sale_price_usd    = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 WHEN {colliers_transition_row_sql}
                                 THEN NULL
                                 ELSE COALESCE(EXCLUDED.sale_price_usd, t.sale_price_usd) END,
        -- Sparse updates retain prior values; only new values must meet forward bounds.
        sale_price_per_sf = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 WHEN {colliers_transition_row_sql}
                                 THEN NULL
                                 WHEN EXCLUDED.sale_price_per_sf > 0 AND EXCLUDED.sale_price_per_sf <= 10000
                                 THEN EXCLUDED.sale_price_per_sf
                                 ELSE t.sale_price_per_sf END,
        cap_rate          = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 ELSE COALESCE(EXCLUDED.cap_rate, t.cap_rate) END,
        noi               = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 ELSE COALESCE(EXCLUDED.noi, t.noi) END,
        gross_revenue     = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 ELSE COALESCE(EXCLUDED.gross_revenue, t.gross_revenue) END,
        occupancy_rate    = COALESCE(EXCLUDED.occupancy_rate, t.occupancy_rate),
        lease_rate_min    = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 WHEN {colliers_transition_row_sql}
                                 THEN NULL
                                 WHEN EXCLUDED.lease_rate_min > 0 AND EXCLUDED.lease_rate_min <= 500
                                 THEN EXCLUDED.lease_rate_min
                                 ELSE t.lease_rate_min END,
        lease_rate_max    = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 WHEN {colliers_transition_row_sql}
                                 THEN NULL
                                 WHEN EXCLUDED.lease_rate_max > 0 AND EXCLUDED.lease_rate_max <= 500
                                 THEN EXCLUDED.lease_rate_max
                                 ELSE t.lease_rate_max END,
        lease_rate_type   = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 WHEN {colliers_transition_row_sql}
                                 THEN NULL
                                 ELSE COALESCE(EXCLUDED.lease_rate_type, t.lease_rate_type) END,
        term_min_months   = COALESCE(EXCLUDED.term_min_months, t.term_min_months),
        term_max_months   = COALESCE(EXCLUDED.term_max_months, t.term_max_months),
        zoning            = COALESCE(EXCLUDED.zoning, t.zoning),
        highlights        = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN EXCLUDED.highlights
                                 ELSE COALESCE(EXCLUDED.highlights, t.highlights) END,
        amenities         = COALESCE(EXCLUDED.amenities, t.amenities),
        description       = CASE WHEN {jll_price_withheld_row_sql}
                                 THEN NULL
                                 {newmark_generic_description_case}ELSE COALESCE(EXCLUDED.description, t.description) END,
        -- markdown reuses the existing (currently-empty) column; NULLIF guards a
        -- sparse/empty pass from clobbering a fuller prior capture (COALESCE-keep).
        markdown          = CASE
                              WHEN {jll_price_withheld_row_sql} THEN NULL
                              WHEN jsonb_path_exists(
                                EXCLUDED.raw_data,
                                '$.**.preserveExistingMarkdown ? (@ == true || @ == "true")'
                              )
                                THEN COALESCE(
                                  NULLIF(t.markdown, ''),
                                  NULLIF(EXCLUDED.markdown, '')
                                )
                              ELSE COALESCE(NULLIF(EXCLUDED.markdown, ''), t.markdown)
                            END,
        updated_date      = COALESCE(EXCLUDED.updated_date, t.updated_date),
        -- `scraped_at` is detail-observation time. A detailError, or a
        -- preserveChildCollections row without an explicit
        -- detailObservedWithChildPreservation proof establishes inventory/card
        -- observation only. Avison can record a current property-detail page
        -- while preserving children when its supplemental team feed is degraded;
        -- child refresh remains additive below.
        scraped_at        = CASE
                              WHEN {jll_partial_target_sql} AND EXISTS
                                   (SELECT 1 FROM credeals.cre_brokerages jb
                                    WHERE jb.id=EXCLUDED.brokerage_id AND jb.slug='jll')
                                THEN EXCLUDED.scraped_at
                              WHEN {jll_prior_partial_target_sql} THEN EXCLUDED.scraped_at
                              WHEN EXCLUDED.scraped_at IS NULL AND {jll_price_withheld_row_sql}
                                THEN t.scraped_at
                              WHEN EXCLUDED.raw_data#>>'{avisonRetainedPrior,state}' = 'snapshot_limit'
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages avb WHERE avb.id=EXCLUDED.brokerage_id AND avb.slug='avison-young')
                                THEN t.scraped_at
                              WHEN jsonb_path_exists(EXCLUDED.raw_data, '$.**.detailError')
                                OR (
                                  jsonb_path_exists(
                                    EXCLUDED.raw_data,
                                    '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                                  )
                                  AND NOT jsonb_path_exists(
                                    EXCLUDED.raw_data,
                                    '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                                  )
                                )
                              THEN CASE
                                     WHEN jsonb_path_exists(t.raw_data, '$.detailError')
                                       OR jsonb_path_exists(t.raw_data, '$.detailUnavailable')
                                       OR jsonb_path_exists(t.raw_data, '$.primary.detailError')
                                       OR jsonb_path_exists(t.raw_data, '$.secondary_pass.detailError')
                                       OR (
                                         jsonb_path_exists(
                                           t.raw_data,
                                           '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                                         )
                                         AND NOT jsonb_path_exists(
                                           t.raw_data,
                                           '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                                         )
                                       )
                                     THEN NULL
                                     ELSE t.scraped_at
                                   END
                              ELSE EXCLUDED.scraped_at
                            END,
        raw_data          = CASE
                              -- Prior public prices must not survive a sparse withheld observation.
                              WHEN {jll_price_withheld_row_sql} THEN EXCLUDED.raw_data
                              WHEN {essex_positive_target}
                                THEN COALESCE(t.raw_data, '{}'::jsonb) || jsonb_build_object(
                                  'latestEssexPositiveObservation', EXCLUDED.raw_data->'latestEssexPositiveObservation')
                              WHEN jsonb_path_exists(EXCLUDED.raw_data, '$.**.daumUnknownTenure ? (@ == true)')
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages db WHERE db.id=EXCLUDED.brokerage_id AND db.slug='daum-commercial')
                                THEN COALESCE(t.raw_data, '{}'::jsonb) || jsonb_build_object(
                                  'latestDaumUnknownTenureObservation', EXCLUDED.raw_data)
                                  || CASE WHEN t.raw_data ? 'daumTitleFallbackHistory'
                                     THEN jsonb_build_object('daumFreshnessOwner', 'unknown_tenure')
                                     ELSE '{}'::jsonb END
                              WHEN EXCLUDED.raw_data#>>'{avisonRetainedPrior,state}' = 'snapshot_limit'
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages avb WHERE avb.id=EXCLUDED.brokerage_id AND avb.slug='avison-young')
                                THEN COALESCE(t.raw_data, '{}'::jsonb) || jsonb_build_object(
                                     'avisonRetainedPrior', EXCLUDED.raw_data->'avisonRetainedPrior')
                              -- Published Newmark detail preserves child collections but does not
                              -- establish a new inventory observation. Unwrap that detail without
                              -- replacing the prior inventory clock or its paired observation.
                              WHEN {newmark_enrichment_sql}
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                                            WHERE nb.id=EXCLUDED.brokerage_id AND nb.slug='newmark')
                                AND jsonb_typeof(EXCLUDED.raw_data->'latestInventoryObservation') = 'object'
                                AND EXCLUDED.raw_data#>>'{latestInventoryObservation,preserveChildCollections}' = 'true'
                                AND NOT jsonb_path_exists(EXCLUDED.raw_data, '$.**.detailError')
                                THEN (
                                  CASE WHEN jsonb_typeof(t.raw_data) = 'object'
                                    THEN t.raw_data ELSE '{}'::jsonb END
                                  || ((EXCLUDED.raw_data->'latestInventoryObservation')
                                      - 'inventoryObservedAt' - 'latestInventoryObservation'
                                      - 'newmarkUnqualifiedInventoryContext')
                                  || {newmark_partial_context_sql}
                                  || jsonb_build_object('newmarkEnrichmentRetained', true)
                                )
                              WHEN {jll_partial_target_sql}
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages jb
                                            WHERE jb.id=EXCLUDED.brokerage_id AND jb.slug='jll')
                                THEN (CASE WHEN jsonb_typeof(t.raw_data) = 'object'
                                           THEN t.raw_data ELSE '{}'::jsonb END)
                                     || jsonb_build_object('latestJllPartialObservation', EXCLUDED.raw_data->'latestJllPartialObservation')
                              WHEN {jll_prior_partial_target_sql}
                                THEN EXCLUDED.raw_data || jsonb_build_object(
                                  'latestJllPartialObservation', t.raw_data->'latestJllPartialObservation')
                              WHEN jsonb_path_exists(EXCLUDED.raw_data, '$.**.detailError')
                                OR (
                                  jsonb_path_exists(
                                    EXCLUDED.raw_data,
                                    '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                                  )
                                  AND NOT jsonb_path_exists(
                                    EXCLUDED.raw_data,
                                    '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                                  )
                                )
                              THEN (
                                     CASE
                                       WHEN jsonb_path_exists(t.raw_data, '$.detailError')
                                         OR jsonb_path_exists(t.raw_data, '$.detailUnavailable')
                                         OR jsonb_path_exists(t.raw_data, '$.primary.detailError')
                                         OR jsonb_path_exists(t.raw_data, '$.secondary_pass.detailError')
                                         OR (
                                           jsonb_path_exists(
                                             t.raw_data,
                                             '$.**.preserveChildCollections ? (@ == true || @ == "true")'
                                           )
                                           AND NOT jsonb_path_exists(
                                             t.raw_data,
                                             '$.**.detailObservedWithChildPreservation ? (@ == true || @ == "true")'
                                           )
                                           AND NOT (
                                             COALESCE(t.raw_data->'newmarkEnrichmentRetained' = 'true'::jsonb, false)
                                             AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb_prior
                                                         WHERE nb_prior.id=t.brokerage_id AND nb_prior.slug='newmark')
                                           )
                                         )
                                       THEN '{}'::jsonb
                                       ELSE COALESCE(t.raw_data, '{}'::jsonb)
                                     END
                                   )
                                   || CASE WHEN EXCLUDED.raw_data->>'sourceKey' = 'jll-investor'
                                     AND t.raw_data->'latestJllPartialObservation'->>'sourceKey' = 'jll-investor'
                                     AND EXISTS (SELECT 1 FROM credeals.cre_brokerages jb
                                                 WHERE jb.id=EXCLUDED.brokerage_id AND jb.slug='jll')
                                     THEN jsonb_build_object('latestJllPartialObservation', t.raw_data->'latestJllPartialObservation')
                                     ELSE '{}'::jsonb END
                                   || jsonb_build_object(
                                        'sourceKey', COALESCE(
                                          EXCLUDED.raw_data->'sourceKey',
                                          EXCLUDED.raw_data#>'{primary,sourceKey}',
                                          EXCLUDED.raw_data#>'{secondary_pass,sourceKey}',
                                          t.raw_data->'sourceKey',
                                          t.raw_data#>'{primary,sourceKey}',
                                          t.raw_data#>'{secondary_pass,sourceKey}'
                                        ),
                                        'latestInventoryObservation', COALESCE(
                                          EXCLUDED.raw_data->'latestInventoryObservation',
                                          EXCLUDED.raw_data
                                        ),
                                        'inventoryObservedAt', COALESCE(
                                          EXCLUDED.raw_data->'inventoryObservedAt',
                                          to_jsonb(EXCLUDED.scraped_at)
                                        )
                                      )
                              WHEN jsonb_typeof(EXCLUDED.raw_data) = 'object'
                                AND EXISTS (SELECT 1 FROM credeals.cre_brokerages sb
                                            WHERE sb.id=EXCLUDED.brokerage_id AND {inventory_preserve_sql})
                                THEN (
                                  CASE WHEN {newmark_enrichment_sql}
                                    AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                                                WHERE nb.id=EXCLUDED.brokerage_id AND nb.slug='newmark')
                                    AND jsonb_typeof(t.raw_data) = 'object'
                                    THEN t.raw_data ELSE '{}'::jsonb END
                                  || CASE WHEN {newmark_enrichment_sql}
                                    AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                                                WHERE nb.id=EXCLUDED.brokerage_id AND nb.slug='newmark')
                                    THEN EXCLUDED.raw_data - 'inventoryObservedAt' - 'latestInventoryObservation'
                                         - 'newmarkUnqualifiedInventoryContext'
                                    ELSE EXCLUDED.raw_data - 'inventoryObservedAt' - 'latestInventoryObservation' END
                                  || CASE WHEN {newmark_enrichment_sql}
                                    AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                                                WHERE nb.id=EXCLUDED.brokerage_id AND nb.slug='newmark')
                                    THEN {newmark_generic_context_sql} ELSE '{}'::jsonb END
                                  || CASE WHEN jsonb_typeof(t.raw_data) = 'object'
                                    AND t.raw_data ? 'inventoryObservedAt'
                                    THEN jsonb_build_object('inventoryObservedAt', t.raw_data->'inventoryObservedAt')
                                    ELSE '{}'::jsonb END
                                  || CASE WHEN jsonb_typeof(t.raw_data) = 'object'
                                    AND t.raw_data ? 'latestInventoryObservation'
                                    THEN jsonb_build_object('latestInventoryObservation', t.raw_data->'latestInventoryObservation')
                                    ELSE '{}'::jsonb END
                                  || CASE WHEN {newmark_enrichment_sql}
                                    AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb
                                                WHERE nb.id=EXCLUDED.brokerage_id AND nb.slug='newmark')
                                    THEN jsonb_build_object('newmarkEnrichmentRetained', true)
                                    ELSE '{}'::jsonb END
                                )
                              WHEN EXCLUDED.raw_data->>'sourceKey' = 'essex-realty'
                                AND jsonb_typeof(t.raw_data->'latestEssexPositiveObservation') = 'string'
                                THEN EXCLUDED.raw_data || jsonb_build_object(
                                  'latestEssexPositiveObservation', t.raw_data->'latestEssexPositiveObservation')
                              ELSE EXCLUDED.raw_data
                            END
                            || CASE WHEN jsonb_typeof(t.raw_data->'avisonPositiveObservations') = 'array'
                                 AND EXISTS (SELECT 1 FROM credeals.cre_brokerages b
                                             WHERE b.id=t.brokerage_id AND b.slug='avison-young')
                                 THEN jsonb_build_object('avisonPositiveObservations', t.raw_data->'avisonPositiveObservations')
                                 ELSE '{}'::jsonb END
                            || CASE WHEN jsonb_typeof(t.raw_data->'foundryActivePeerObservations') = 'array'
                                 AND EXISTS (SELECT 1 FROM credeals.cre_brokerages b
                                             WHERE b.id=t.brokerage_id AND b.slug='foundry-commercial')
                                 THEN jsonb_build_object('foundryActivePeerObservations', t.raw_data->'foundryActivePeerObservations')
                                 ELSE '{}'::jsonb END,
        source_lastmod    = COALESCE(EXCLUDED.source_lastmod, t.source_lastmod),
        canonical_key     = COALESCE(EXCLUDED.canonical_key, t.canonical_key),
        deleted_at        = CASE
                              WHEN {detail_target_sql}
                                THEN t.deleted_at ELSE NULL END,
        updated_at        = now()
    RETURNING t.id, t.brokerage_id, t.external_id
)
SELECT * FROM ins;

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _colliers_native_prior p JOIN _up u ON u.id=p.id
             JOIN credeals.cre_listings t ON t.id=p.id WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object')
 THEN RAISE EXCEPTION 'Colliers native evidence parent is not an object'; END IF;
END $$;
UPDATE credeals.cre_listings t
 SET raw_data=t.raw_data || jsonb_build_object('colliersNativeObservations',p.evidence)
FROM _colliers_native_prior p JOIN _up u ON u.id=p.id WHERE t.id=p.id;

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _daum_fallback_prior p JOIN _up u ON u.id=p.id
             JOIN credeals.cre_listings t ON t.id=p.id WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object')
 THEN RAISE EXCEPTION 'DAUM fallback evidence parent is not an object'; END IF;
END $$;
UPDATE credeals.cre_listings t
 SET raw_data=t.raw_data || jsonb_build_object(
   'daumTitleFallbackHistory', p.evidence,
   'latestDaumTitleFallbackObservation', p.latest)
FROM _daum_fallback_prior p JOIN _up u ON u.id=p.id WHERE t.id=p.id;
{daum_fallback_update}

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _lyon_search_prior p JOIN _up u ON u.id=p.id
             JOIN credeals.cre_listings t ON t.id=p.id WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object')
 THEN RAISE EXCEPTION 'Lyon search evidence parent is not an object'; END IF;
END $$;
UPDATE credeals.cre_listings t
 SET raw_data=t.raw_data || jsonb_build_object('lyonSearchObservations',p.evidence)
FROM _lyon_search_prior p JOIN _up u ON u.id=p.id WHERE t.id=p.id;

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _dealflow_shortfall_prior p JOIN _up u ON u.id=p.id
             JOIN credeals.cre_listings t ON t.id=p.id WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object')
 THEN RAISE EXCEPTION 'Deal Flow shortfall evidence parent is not an object'; END IF;
END $$;
UPDATE credeals.cre_listings t
 SET raw_data=t.raw_data || jsonb_build_object('cbreDealflowShortfallObservations',p.evidence)
FROM _dealflow_shortfall_prior p JOIN _up u ON u.id=p.id WHERE t.id=p.id;

DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM _nai_post_prior p JOIN _up u ON u.id=p.id
             JOIN credeals.cre_listings t ON t.id=p.id WHERE jsonb_typeof(t.raw_data) IS DISTINCT FROM 'object')
 THEN RAISE EXCEPTION 'NAI post evidence parent is not an object'; END IF;
END $$;
UPDATE credeals.cre_listings t
 SET raw_data=t.raw_data || jsonb_build_object('naiPublicPostHistory',p.evidence)
FROM _nai_post_prior p JOIN _up u ON u.id=p.id WHERE t.id=p.id;

-- Phase-2 status-flip pre-flight (board-impact doc 2026-06-13, finding 4):
-- per-source observability plus an optional circuit breaker. Reads the
-- cre.flip_max_fraction / cre.flip_min_base GUCs set above from
-- CRE_STATUS_FLIP_MAX_FRACTION (unset => breaker disabled, NOTICE-only). The
-- breaker raises (rolling back the whole transaction under ON_ERROR_STOP, so
-- nothing is written) when any one source would move more than that fraction of
-- its active inventory to a non-active status this run -- the signature of a
-- source parsing regression. NOTICE lines make the per-source flip counts of the
-- first monitored activation run inspectable. Default disabled so the unattended
-- daily ingest is never blocked.
-- (L4a) leaving_active counts ANY non-active reclassification this run, not only
-- departures from 'active'. This catches under_contract -> sold and other
-- non-active transitions that the prior active-only filter missed, giving a
-- better signal of a source regression. The trip denominator (active_base) is
-- unchanged; the terminal-guard clause preserves the intentional exemption for
-- normal sold/leased progression out of under_contract/pending.
DO $$
DECLARE
    rec record;
    v_total bigint := 0;
    v_cap numeric := NULLIF(current_setting('cre.flip_max_fraction', true), '')::numeric;
    v_min_base int := COALESCE(NULLIF(current_setting('cre.flip_min_base', true), '')::int, 200);
    v_tripped text := NULL;
BEGIN
    FOR rec IN
        SELECT b.slug AS slug,
               count(*) FILTER (
                   WHERE s.status IS NOT NULL
                     AND t.status IS DISTINCT FROM s.status
                     AND NOT (t.status IN ('sold','leased','off_market')
                              AND s.status IN ('under_contract','pending'))
               ) AS changes,
               count(*) FILTER (
                   WHERE s.status IS NOT NULL
                     AND t.status IS DISTINCT FROM s.status
                     AND s.status <> 'active'
                     AND NOT (t.status IN ('sold','leased','off_market')
                              AND s.status IN ('under_contract','pending'))
               ) AS leaving_active,
               count(*) FILTER (WHERE t.status = 'active') AS active_base
        FROM _src s
        JOIN credeals.cre_listings t
          ON t.brokerage_id = s.brokerage_id AND t.external_id = s.external_id
        JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
        GROUP BY b.slug
        HAVING count(*) FILTER (
                   WHERE s.status IS NOT NULL
                     AND t.status IS DISTINCT FROM s.status
                     AND NOT (t.status IN ('sold','leased','off_market')
                              AND s.status IN ('under_contract','pending'))
               ) > 0
    LOOP
        v_total := v_total + rec.changes;
        RAISE NOTICE 'status-flip %: % change(s), % leaving active of % active base',
            rec.slug, rec.changes, rec.leaving_active, rec.active_base;
        IF v_cap IS NOT NULL AND rec.active_base >= v_min_base
           AND rec.leaving_active::numeric / rec.active_base > v_cap THEN
            v_tripped := COALESCE(v_tripped || ', ', '') ||
                format('%s (%s/%s)', rec.slug, rec.leaving_active, rec.active_base);
        END IF;
    END LOOP;
    IF v_total > 0 THEN
        RAISE NOTICE 'status-flip TOTAL: % row(s) change status this run', v_total;
    END IF;
    IF v_tripped IS NOT NULL THEN
        RAISE EXCEPTION 'status-flip circuit breaker tripped (max fraction %): %', v_cap, v_tripped;
    END IF;
END $$;

-- Phase-2 status activation (design 12.5; Choice a COALESCE, board-impact doc
-- 2026-06-13): upgrade a row to the source's real terminal / under_contract /
-- pending signal when this run carries one. The upsert above keeps existing
-- status sticky (only resurrected rows reset to 'active'), and norm_status never
-- yields 'active', so a no-signal pass can never downgrade a prior real signal.
-- No-signal rows stay 'active'; their lifecycle stays governed by disappearance
-- / --mark-missing, not by a NULL status (no coverage cliff). _src is one row
-- per (brokerage_id, external_id), so this join is 1:1.
--
-- Terminal stickiness (guard clause below): a terminal label
-- (sold/leased/off_market) is never overwritten by a transitional
-- (under_contract/pending) re-signal across runs, matching the "only ever
-- upgraded" invariant (sold > under_contract). A truly re-listed terminal row
-- recovers via the disappear -> reappear resurrection path (the ON CONFLICT CASE
-- resets deleted_at-bearing rows to 'active'), not in place: norm_status never
-- emits 'active', so a continuously-present row keeps its terminal label. This is
-- the accepted recovery semantics (board-impact doc; not an oversight).
UPDATE credeals.cre_listings t
SET status = s.status
FROM _src s
WHERE t.brokerage_id = s.brokerage_id
  AND t.external_id = s.external_id
  AND s.status IS NOT NULL
{targeted_status_allowed}  AND t.status IS DISTINCT FROM s.status
  AND NOT (t.status IN ('sold','leased','off_market')
           AND s.status IN ('under_contract','pending'));

-- Phase-2 data-lift: write the new institutional columns + canonical_url +
-- extra_facts with COALESCE-keep (a sparse/backfill pass NEVER clobbers a fuller
-- prior value). These columns ship in sql/012, so the whole UPDATE is guarded on
-- the presence of a representative new column (the 012 ALTER adds them together):
-- a pre-012 ingest is a clean no-op, exactly like the to_regclass guards for new
-- tables. extra_facts merges (jsonb ||) so neither pass's long-tail facts are
-- lost; a NULL/empty staged blob keeps the prior blob. _src is one row per
-- (brokerage_id, external_id), so the join is 1:1.
DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'credeals' AND table_name = 'cre_listings'
      AND column_name = 'building_class'
  ) THEN
    UPDATE credeals.cre_listings t SET
        canonical_url         = COALESCE(s.canonical_url, t.canonical_url),
        building_class        = COALESCE(s.building_class, t.building_class),
        property_subtype      = COALESCE(s.property_subtype, t.property_subtype),
        apn                   = COALESCE(s.apn, t.apn),
        tenant_name           = COALESCE(s.tenant_name, t.tenant_name),
        guarantor             = COALESCE(s.guarantor, t.guarantor),
        lease_years_remaining = COALESCE(s.lease_years_remaining, t.lease_years_remaining),
        price_per_unit        = CASE WHEN {jll_price_withheld_stage_sql}
                                     THEN NULL
                                     ELSE COALESCE(s.price_per_unit, t.price_per_unit) END,
        grm                   = CASE WHEN {jll_price_withheld_stage_sql}
                                     THEN NULL
                                     ELSE COALESCE(s.grm, t.grm) END,
        price_per_acre        = CASE WHEN {jll_price_withheld_stage_sql}
                                     THEN NULL
                                     ELSE COALESCE(s.price_per_acre, t.price_per_acre) END,
        num_rooms             = COALESCE(s.num_rooms, t.num_rooms),
        revpar                = CASE WHEN {jll_price_withheld_stage_sql}
                                     THEN NULL
                                     ELSE COALESCE(s.revpar, t.revpar) END,
        clear_height_ft       = COALESCE(s.clear_height_ft, t.clear_height_ft),
        dock_doors            = COALESCE(s.dock_doors, t.dock_doors),
        drive_in_doors        = COALESCE(s.drive_in_doors, t.drive_in_doors),
        power_service         = COALESCE(s.power_service, t.power_service),
        rail_served           = COALESCE(s.rail_served, t.rail_served),
        -- Forward geo (AGENTIC-5133): keep-wins like cre_geo_backfill.py. A
        -- stored county/CBSA, including a source value, is never overwritten;
        -- only NULL columns are filled, and the CBSA code and name only as a
        -- pair so one row never mixes two CBSAs. Geo comes from this pass's
        -- location fields; a later ZIP correction does not re-derive it.
        county                = COALESCE(t.county, s.county),
        cbsa_code             = CASE WHEN t.cbsa_code IS NULL AND t.cbsa_name IS NULL
                                     THEN s.cbsa_code ELSE t.cbsa_code END,
        cbsa_name             = CASE WHEN t.cbsa_code IS NULL AND t.cbsa_name IS NULL
                                     THEN s.cbsa_name ELSE t.cbsa_name END,
        geo_source            = COALESCE(t.geo_source, s.geo_source),
        -- extra_facts: jsonb merge, keeping prior keys; a NULL/empty staged blob
        -- (no new facts this pass) leaves the prior blob untouched.
        extra_facts           = CASE
                                  WHEN {jll_price_withheld_stage_sql} THEN NULL
                                  WHEN s.extra_facts IS NULL
                                       OR s.extra_facts = '{}'::jsonb THEN COALESCE(t.extra_facts, '{}'::jsonb)
                                  ELSE COALESCE(t.extra_facts, '{}'::jsonb) || (s.extra_facts - '_source_field_provenance')
                                END
    FROM _src s
    JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
    WHERE t.brokerage_id = s.brokerage_id
      AND t.external_id = s.external_id;
  END IF;
END $$;

""".replace("{newmark_generic_title_case}", "WHEN t.title ~ '[^[:space:]]' THEN t.title " if newmark_page_attempt and not newmark_page_requires_witness else "")
        .replace("{newmark_generic_description_case}", "WHEN t.description ~ '[^[:space:]]' THEN t.description " if newmark_page_attempt and not newmark_page_requires_witness else "")
        .replace("{newmark_enrichment_sql}", newmark_enrichment_sql)
        .replace("{newmark_partial_context_sql}", newmark_context_sql("(EXCLUDED.raw_data->'latestInventoryObservation')"))
        .replace("{newmark_generic_context_sql}", newmark_context_sql("EXCLUDED.raw_data"))
        .replace("{inventory_preserve_sql}", inventory_preserve_sql)
        .replace("{svn_enrichment_sql}", svn_enrichment_sql)
        .replace("{svn_enrichment_source_sql}", svn_enrichment_source_sql)
        .replace("{detail_source_insert_sql}", detail_source_insert_sql)
        .replace("{detail_target_sql}", detail_target_sql)
        .replace("{jll_partial_target_sql}", jll_partial_target_sql)
        .replace("{jll_partial_source_sql}", jll_partial_source_sql)
        .replace("{jll_prior_partial_source_sql}", jll_prior_partial_source_sql)
        .replace("{jll_prior_partial_target_sql}", jll_prior_partial_target_sql)
        .replace("{colliers_transition_row_sql}", colliers_transition_row_sql)
        .replace("{jll_price_withheld_row_sql}", jll_price_withheld_row_sql)
        .replace("{jll_price_withheld_stage_sql}", jll_price_withheld_stage_sql)
        .replace("{daum_subset_guard}", daum_subset_guard)
        .replace("{daum_fallback_update}", daum_fallback_update)
        .replace("{pyramid_subset_guard}", pyramid_subset_guard)
        .replace("{pyramid_guard_sql}", pyramid_guard_sql)
        .replace("{jll_partial_guard}", jll_partial_guard)
        .replace("{essex_positive_historical_exception}", " AND false" if essex_positive_guard else "")
        .replace("{essex_positive_guard}", essex_positive_guard)
        .replace("{essex_positive_source}", essex_positive_source)
        .replace("{essex_positive_target}", essex_positive_target)
        .replace("{newmark_page_guard_sql}", __import__("cre_newmark_page_guard").guard_sql(newmark_page_attempt, newmark_page_claim, require_page=newmark_page_requires_witness) if newmark_page_attempt else "")
        .replace("{pyramid_historical_rows}", pyramid_historical_rows)
        .replace('{avison_price_sql["prior_select"]}', avison_price_sql["prior_select"])
        .replace('{avison_price_sql.get("transition_sql", "")}', avison_price_sql.get("transition_sql", ""))
        .replace("{targeted_guard}", targeted_guard)
        .replace("{targeted_status_allowed}", "  AND false\n" if targeted else "")
    )

    w(build_field_updates())

    w(targeted_observation if targeted else f"""
-- Canonical full ingest synchronizes source observation and lifecycle mirror
-- in the same transaction as the cre_listings upsert.
INSERT INTO credeals.cre_source_index AS si
    (brokerage_id, external_id, source_key, url, soft_deleted,
     observed_status, observation_present, presence_generation,
     presence_changed_at, first_seen, last_seen, last_enumerated_at)
SELECT s.brokerage_id, s.external_id, {staged_source_key_sql}, s.source_url, false,
       s.status, true, 0, s.scraped_at, s.scraped_at, s.scraped_at, s.scraped_at
FROM _src s
JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
-- A detail-only SVN observation is not a fresh inventory enumeration.
WHERE NOT ({detail_source_sql})
ON CONFLICT (brokerage_id, external_id) DO UPDATE SET
    source_key = COALESCE(EXCLUDED.source_key, si.source_key),
    url = EXCLUDED.url,
    soft_deleted = false,
    observed_status = COALESCE(EXCLUDED.observed_status, si.observed_status),
    presence_generation = CASE
      WHEN si.observation_present IS DISTINCT FROM true
      THEN si.presence_generation + 1 ELSE si.presence_generation END,
    presence_changed_at = CASE
      WHEN si.observation_present IS DISTINCT FROM true
      THEN EXCLUDED.last_enumerated_at ELSE si.presence_changed_at END,
    observation_present = true,
    last_seen = EXCLUDED.last_seen,
    last_enumerated_at = EXCLUDED.last_enumerated_at;

INSERT INTO credeals.cre_listing_events
    (listing_id, brokerage_id, scrape_job_id, event_type, source_value,
     source_url, presence_generation, detected_at)
SELECT u.id, u.brokerage_id, jm.job_id, 'reappeared', 'full_ingest_present',
       s.source_url, si.presence_generation, s.scraped_at
FROM _up u
JOIN _src s
  ON s.brokerage_id = u.brokerage_id AND s.external_id = u.external_id
JOIN _prior_source_presence p
  ON p.brokerage_id = u.brokerage_id AND p.external_id = u.external_id
LEFT JOIN _prior_vals pv ON pv.id = u.id
-- Keep this join explicit. The preceding LEFT JOIN adds pv.brokerage_id and
-- pv.external_id to the joined row, so another USING clause sees duplicate
-- names on its left side and PostgreSQL rejects the statement as ambiguous.
JOIN credeals.cre_source_index si
  ON si.brokerage_id = u.brokerage_id AND si.external_id = u.external_id
JOIN credeals.cre_brokerages b ON b.id = u.brokerage_id
JOIN _jobmeta jm ON jm.slug = b.slug
WHERE (p.observation_present = false OR pv.deleted_at IS NOT NULL)
  AND NOT ({detail_source_sql})
ON CONFLICT DO NOTHING;
""")
    if buildout_observation_fragment:
        w(buildout_observation_fragment)

    image_comparison = (
        ordinary_image_refresh_sql(tw_image_primary, tw_image_order)
        if ordinary_image_refresh else ""
    )
    image_refresh = "_image_replacements" if image_comparison else "_child_refresh"
    image_comparison_inputs = ", s.slug, s.images" if image_comparison else ""
    w(f"""-- Children: refresh wholesale only when the latest source row completed a
-- detail pass. This protects previously good documents/images/contacts from
-- transient errors and from deliberate API-only/base refresh modes.
CREATE TEMP TABLE _child_refresh ON COMMIT DROP AS
SELECT DISTINCT u.id{image_comparison_inputs}
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
WHERE NOT jsonb_path_exists(s.raw_data, '$.**.detailError')
  AND NOT ({avison_price_sql.get('transition_predicate', 'false')})
  AND (
    (NOT ({additive_children}) AND NOT jsonb_path_exists(
      s.raw_data,
      '$.**.preserveChildCollections ? (@ == true || @ == "true")'
    ))
    OR NOT EXISTS (
      SELECT 1
      FROM _prior_vals p
      WHERE p.brokerage_id = s.brokerage_id
        AND p.external_id = s.external_id
    )
  );

-- Existing sparse/detail-unavailable rows retain their last-good child
-- collections, but current public-card contacts/images/documents must still be
-- visible. Add those current card children idempotently below without deleting
-- older detail-derived rows whose continued availability cannot be rechecked.
CREATE TEMP TABLE _child_additive ON COMMIT DROP AS
SELECT DISTINCT u.id
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
LEFT JOIN _prior_vals p
  ON p.brokerage_id = s.brokerage_id
 AND p.external_id = s.external_id
-- A first-seen, withheld JLL card with a detail error is excluded from
-- wholesale refresh. Its sanitized card children still belong to the new row.
WHERE (p.id IS NOT NULL OR (
          s.slug='jll' AND jsonb_path_exists(s.raw_data, '$.**.detailError')
          AND EXISTS (SELECT 1 FROM credeals.cre_brokerages b
                      WHERE b.id=s.brokerage_id AND {jll_price_withheld_stage_sql})
      ))
  AND (({avison_price_sql.get('transition_predicate', 'false')})
   OR ({additive_children})
   OR jsonb_path_exists(s.raw_data, '$.**.detailError')
   OR jsonb_path_exists(
        s.raw_data,
        '$.**.preserveChildCollections ? (@ == true || @ == "true")'
      ));

-- A current JLL withholding control is a privacy boundary even when the
-- detail request failed.  Such rows take the additive path above, which
-- normally preserves old child labels via COALESCE/ON CONFLICT.  Keep every
-- child identity, URL, and non-price display label, but clear persisted labels
-- matching the withholding redaction contract so an earlier public asking-
-- price label cannot survive this observation.
CREATE TEMP TABLE _jll_withheld_child_label_clear ON COMMIT DROP AS
SELECT DISTINCT u.id
FROM _child_additive additive
JOIN _up u ON u.id = additive.id
JOIN _src s USING (brokerage_id, external_id)
JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
WHERE {jll_price_withheld_stage_sql};

-- Colliers' first-party property record can reference an expert whose public
-- expert profile is no longer returned. Preserve only the prior contacts for
-- those explicitly marked rows. Documents, images, media, and links still use
-- the normal wholesale detail refresh, avoiding legacy carousel contamination.
CREATE TEMP TABLE _contact_preserve ON COMMIT DROP AS
SELECT DISTINCT u.id
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
WHERE {colliers_transition_sql}
  AND {staged_source_key_sql} = 'colliers-main'
  AND jsonb_path_exists(
    s.raw_data,
    '$.**.freshnessProvenance.detailScope ? (@ == "first_party_detail_api")'
  )
  AND jsonb_path_exists(
    s.raw_data,
    '$.**.detailObservedWithContactPreservation ? (@ == true || @ == "true")'
  )
  AND jsonb_path_exists(
    s.raw_data,
    '$.**.preserveContactCollections ? (@ == true || @ == "true")'
  )
  AND jsonb_path_exists(
    s.raw_data,
    '$.**.colliersMain.unresolvedExpertIds[*] ? (@ != "")'
  )
UNION
-- An empty Buildout detail contact set does not establish that existing
-- contacts disappeared. Preserve them without changing other child refreshes.
SELECT DISTINCT u.id
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
JOIN _prior_vals p
  ON p.brokerage_id = s.brokerage_id AND p.external_id = s.external_id
WHERE {staged_source_key_sql} IN ({buildout_source_keys_sql})
  AND s.contacts = '[]'::jsonb;

-- Ordered JLL partial photos do not independently identify a primary.
-- Keep existing primaries and retain the new image observations.
UPDATE _src s
SET images = (SELECT COALESCE(jsonb_agg(x - 'isPrimary' ORDER BY ord), '[]'::jsonb)
              FROM jsonb_array_elements(s.images) WITH ORDINALITY AS image(x, ord))
FROM _up u
JOIN credeals.cre_brokerages b ON b.id=u.brokerage_id
WHERE u.brokerage_id=s.brokerage_id AND u.external_id=s.external_id
  AND ((b.slug='jll' AND {jll_partial_source_sql} AND s.raw_data->>'sourceKey'='jll-investor')
       OR ({additive_children}))
  AND jsonb_typeof(s.images)='array';

-- Partial observations retain prior contact facts when they conflict; the new
-- observation remains in raw_data, and missing fields/new contacts are added.
CREATE TEMP TABLE _partial_preserve_contacts ON COMMIT DROP AS
SELECT DISTINCT u.id
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
WHERE (b.slug = 'daum-commercial'
       AND s.raw_data->>'sourceKey' = 'daum-commercial'
       AND s.raw_data->'daumUnknownTenure' = 'true'::jsonb)
   OR (b.slug = 'jll' AND s.raw_data->>'sourceKey' = 'jll-investor'
       AND {jll_partial_source_sql})
   OR ({additive_children});

-- Preserve every observed contact in raw_data; choose the first matching
-- identity for canonical child writes so duplicates in one batch cannot race
-- the pre-existing-row check. Existing duplicate rows are never deleted.
UPDATE _src s
SET contacts = (
  WITH RECURSIVE scan(position, retained) AS (
    SELECT 0, '[]'::jsonb
    UNION ALL
    SELECT scan.position + 1,
      CASE WHEN EXISTS (
        SELECT 1 FROM jsonb_array_elements(scan.retained) AS prior(x)
        WHERE (
          (NULLIF(lower((s.contacts->scan.position)->>'email'), '') IS NOT NULL
           AND lower(prior.x->>'email') = lower((s.contacts->scan.position)->>'email'))
          OR
          (NULLIF(lower((s.contacts->scan.position)->>'name'), '') IS NOT NULL
           AND lower(prior.x->>'name') = lower((s.contacts->scan.position)->>'name')
           AND COALESCE(prior.x->>'phone', '') = COALESCE((s.contacts->scan.position)->>'phone', ''))
        )
      ) THEN scan.retained
        ELSE scan.retained || jsonb_build_array(s.contacts->scan.position)
      END
    FROM scan
    WHERE scan.position < jsonb_array_length(s.contacts)
  )
  SELECT retained FROM scan ORDER BY position DESC LIMIT 1
)
FROM _up u
WHERE u.brokerage_id = s.brokerage_id AND u.external_id = s.external_id
  AND u.id IN (SELECT id FROM _partial_preserve_contacts)
  AND jsonb_typeof(s.contacts) = 'array';

CREATE TEMP TABLE _contact_refresh ON COMMIT DROP AS
SELECT id FROM _child_refresh
EXCEPT
SELECT id FROM _contact_preserve;

CREATE TEMP TABLE _contact_additive ON COMMIT DROP AS
SELECT id FROM _child_additive
UNION
SELECT id FROM _contact_preserve;

{image_comparison}DELETE FROM credeals.cre_listing_contacts  WHERE listing_id IN (SELECT id FROM _contact_refresh);
DELETE FROM credeals.cre_listing_documents WHERE listing_id IN (SELECT id FROM _child_refresh);
DELETE FROM credeals.cre_listing_images    WHERE listing_id IN (SELECT id FROM {image_refresh});

DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'credeals' AND table_name = 'cre_listing_contacts'
      AND column_name = 'license'
  ) THEN
    UPDATE credeals.cre_listing_contacts AS c
    SET title = CASE WHEN {jll_contact_title_clear_sql} THEN NULL ELSE c.title END,
        license = CASE WHEN {jll_contact_license_clear_sql} THEN NULL ELSE c.license END
    WHERE c.listing_id IN (SELECT id FROM _jll_withheld_child_label_clear)
      AND ({jll_contact_title_clear_sql} OR {jll_contact_license_clear_sql});
  ELSE
    UPDATE credeals.cre_listing_contacts AS c
    SET title = CASE WHEN {jll_contact_title_clear_sql} THEN NULL ELSE c.title END
    WHERE c.listing_id IN (SELECT id FROM _jll_withheld_child_label_clear)
      AND {jll_contact_title_clear_sql};
  END IF;
END $$;

UPDATE credeals.cre_listing_documents AS d
SET title = CASE WHEN {jll_document_title_clear_sql} THEN NULL ELSE d.title END
WHERE d.listing_id IN (SELECT id FROM _jll_withheld_child_label_clear)
  AND {jll_document_title_clear_sql};

-- Contacts refresh. The `license` column ships in sql/012, so the INSERT is
-- column-existence-guarded: when present, license rides along; when absent
-- (pre-012), the exact prior column list is used so the ingest is unchanged.
-- Both branches are otherwise byte-identical to the prior INSERT.
DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'credeals' AND table_name = 'cre_listing_contacts'
      AND column_name = 'license'
  ) THEN
    INSERT INTO credeals.cre_listing_contacts (
        listing_id, name, title, license, email, phone, brokerage_name,
        profile_url, avatar_url, vcard_url, is_primary
    )
    SELECT u.id, x->>'name', x->>'title', x->>'license', x->>'email', x->>'phone', x->>'company',
           x->>'profileUrl', x->>'avatarUrl', x->>'vcardUrl',
           CASE WHEN u.id IN (SELECT id FROM _partial_preserve_contacts)
                THEN false ELSE COALESCE((x->>'isPrimary')::boolean, false) END
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
    WHERE u.id IN (SELECT id FROM _contact_refresh)
      AND jsonb_typeof(s.contacts) = 'array';
  ELSE
    INSERT INTO credeals.cre_listing_contacts (
        listing_id, name, title, email, phone, brokerage_name,
        profile_url, avatar_url, vcard_url, is_primary
    )
    SELECT u.id, x->>'name', x->>'title', x->>'email', x->>'phone', x->>'company',
           x->>'profileUrl', x->>'avatarUrl', x->>'vcardUrl',
           CASE WHEN u.id IN (SELECT id FROM _partial_preserve_contacts)
                THEN false ELSE COALESCE((x->>'isPrimary')::boolean, false) END
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
    WHERE u.id IN (SELECT id FROM _contact_refresh)
      AND jsonb_typeof(s.contacts) = 'array';
  END IF;
END $$;

INSERT INTO credeals.cre_listing_documents (listing_id, doc_type, title, url)
SELECT u.id,
       CASE WHEN x->>'docType' IN ('brochure','om','flyer','floor_plan','financials','rent_roll')
            THEN x->>'docType' ELSE 'other' END,
       x->>'title', x->>'url'
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.documents) x
WHERE u.id IN (SELECT id FROM _child_refresh)
  AND jsonb_typeof(s.documents) = 'array' AND x->>'url' IS NOT NULL;

INSERT INTO credeals.cre_listing_images (listing_id, url, is_primary, display_order{tw_alt_column})
SELECT u.id, x->>'url', {tw_image_primary},
       {tw_image_order}{tw_alt_value}
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.images) x
WHERE u.id IN (SELECT id FROM {image_refresh})
  AND jsonb_typeof(s.images) = 'array' AND x->>'url' IS NOT NULL;

-- Sparse existing rows: upsert the contacts and images that were observed on
-- the current public card, without deleting last-good detail children.
UPDATE credeals.cre_listing_contacts c
SET is_primary = false
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
WHERE u.id IN (SELECT id FROM _contact_additive)
  AND c.listing_id = u.id
  AND u.id NOT IN (SELECT id FROM _partial_preserve_contacts)
  AND jsonb_typeof(s.contacts) = 'array'
  AND COALESCE((x->>'isPrimary')::boolean, false);

DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'credeals' AND table_name = 'cre_listing_contacts'
      AND column_name = 'license'
  ) THEN
    WITH incoming AS (
      SELECT u.id AS listing_id, x,
             jsonb_path_exists(
               s.raw_data,
               '$.**.preserveContactCollections ? (@ == true || @ == "true")'
             ) AS preserve_contact,
             {avison_price_sql.get('transition_predicate', 'false')} AS avison_transition,
             u.id IN (SELECT id FROM _partial_preserve_contacts) AS preserve_partial_contact,
             (s.raw_data ? 'newmarkPageObservation'
              AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb WHERE nb.id=s.brokerage_id AND nb.slug='newmark')) AS newmark_page
      FROM _up u
      JOIN _src s USING (brokerage_id, external_id)
      CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
      WHERE u.id IN (SELECT id FROM _contact_additive)
        AND jsonb_typeof(s.contacts) = 'array'
    )
    UPDATE credeals.cre_listing_contacts c SET
      name = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.name, i.x->>'name') ELSE COALESCE(i.x->>'name', c.name) END,
      title = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.title, i.x->>'title')
                   WHEN i.avison_transition AND c.title IS NOT NULL AND i.x->>'title' IS NOT NULL
                   THEN CASE WHEN position(i.x->>'title' in c.title)>0 THEN c.title
                             WHEN position(c.title in i.x->>'title')>0 THEN i.x->>'title'
                             ELSE c.title || E'\\n\\n' || (i.x->>'title') END
                   ELSE COALESCE(i.x->>'title', c.title) END,
      license = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.license, i.x->>'license') ELSE COALESCE(i.x->>'license', c.license) END,
      email = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.email, i.x->>'email') ELSE COALESCE(i.x->>'email', c.email) END,
      phone = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.phone, i.x->>'phone') ELSE COALESCE(i.x->>'phone', c.phone) END,
      brokerage_name = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.brokerage_name, i.x->>'company') ELSE COALESCE(i.x->>'company', c.brokerage_name) END,
      profile_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.profile_url, i.x->>'profileUrl') ELSE COALESCE(i.x->>'profileUrl', c.profile_url) END,
      avatar_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.avatar_url, i.x->>'avatarUrl') ELSE COALESCE(i.x->>'avatarUrl', c.avatar_url) END,
      vcard_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.vcard_url, i.x->>'vcardUrl') ELSE COALESCE(i.x->>'vcardUrl', c.vcard_url) END,
      is_primary = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN c.is_primary ELSE COALESCE((i.x->>'isPrimary')::boolean, c.is_primary) END
    FROM incoming i
    WHERE c.listing_id = i.listing_id
      AND (
        (NULLIF(lower(i.x->>'email'), '') IS NOT NULL
         AND lower(c.email) = lower(i.x->>'email'))
        OR
        (NULLIF(lower(i.x->>'name'), '') IS NOT NULL
         AND lower(c.name) = lower(i.x->>'name')
         AND COALESCE(c.phone, '') = COALESCE(i.x->>'phone', '')
         AND (NOT i.newmark_page OR NULLIF(lower(c.email), '') IS NULL
              OR NULLIF(lower(i.x->>'email'), '') IS NULL
              OR lower(c.email) = lower(i.x->>'email')))
        OR
        (i.preserve_contact
         AND NULLIF(lower(i.x->>'email'), '') IS NULL
         AND NULLIF(i.x->>'phone', '') IS NULL
         AND NULLIF(lower(i.x->>'name'), '') IS NOT NULL
         AND lower(c.name) = lower(i.x->>'name'))
      );

    INSERT INTO credeals.cre_listing_contacts (
      listing_id, name, title, license, email, phone, brokerage_name,
      profile_url, avatar_url, vcard_url, is_primary
    )
    SELECT u.id, x->>'name', x->>'title', x->>'license', x->>'email', x->>'phone',
           x->>'company', x->>'profileUrl', x->>'avatarUrl', x->>'vcardUrl',
           CASE WHEN u.id IN (SELECT id FROM _partial_preserve_contacts)
                THEN false ELSE COALESCE((x->>'isPrimary')::boolean, false) END
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
    WHERE u.id IN (SELECT id FROM _contact_additive)
      AND jsonb_typeof(s.contacts) = 'array'
      AND NOT EXISTS (
        SELECT 1 FROM credeals.cre_listing_contacts c
        WHERE c.listing_id = u.id
          AND (
            (NULLIF(lower(x->>'email'), '') IS NOT NULL
             AND lower(c.email) = lower(x->>'email'))
            OR
            (NULLIF(lower(x->>'name'), '') IS NOT NULL
             AND lower(c.name) = lower(x->>'name')
             AND COALESCE(c.phone, '') = COALESCE(x->>'phone', '')
             AND (NOT (s.raw_data ? 'newmarkPageObservation'
                       AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb WHERE nb.id=s.brokerage_id AND nb.slug='newmark'))
                  OR NULLIF(lower(c.email), '') IS NULL OR NULLIF(lower(x->>'email'), '') IS NULL
                  OR lower(c.email) = lower(x->>'email')))
            OR
            (jsonb_path_exists(
               s.raw_data,
               '$.**.preserveContactCollections ? (@ == true || @ == "true")'
             )
             AND NULLIF(lower(x->>'email'), '') IS NULL
             AND NULLIF(x->>'phone', '') IS NULL
             AND NULLIF(lower(x->>'name'), '') IS NOT NULL
             AND lower(c.name) = lower(x->>'name'))
          )
      );
  ELSE
    WITH incoming AS (
      SELECT u.id AS listing_id, x,
             jsonb_path_exists(
               s.raw_data,
               '$.**.preserveContactCollections ? (@ == true || @ == "true")'
             ) AS preserve_contact,
             {avison_price_sql.get('transition_predicate', 'false')} AS avison_transition,
             u.id IN (SELECT id FROM _partial_preserve_contacts) AS preserve_partial_contact,
             (s.raw_data ? 'newmarkPageObservation'
              AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb WHERE nb.id=s.brokerage_id AND nb.slug='newmark')) AS newmark_page
      FROM _up u
      JOIN _src s USING (brokerage_id, external_id)
      CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
      WHERE u.id IN (SELECT id FROM _contact_additive)
        AND jsonb_typeof(s.contacts) = 'array'
    )
    UPDATE credeals.cre_listing_contacts c SET
      name = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.name, i.x->>'name') ELSE COALESCE(i.x->>'name', c.name) END,
      title = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.title, i.x->>'title')
                   WHEN i.avison_transition AND c.title IS NOT NULL AND i.x->>'title' IS NOT NULL
                   THEN CASE WHEN position(i.x->>'title' in c.title)>0 THEN c.title
                             WHEN position(c.title in i.x->>'title')>0 THEN i.x->>'title'
                             ELSE c.title || E'\\n\\n' || (i.x->>'title') END
                   ELSE COALESCE(i.x->>'title', c.title) END,
      email = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.email, i.x->>'email') ELSE COALESCE(i.x->>'email', c.email) END,
      phone = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.phone, i.x->>'phone') ELSE COALESCE(i.x->>'phone', c.phone) END,
      brokerage_name = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.brokerage_name, i.x->>'company') ELSE COALESCE(i.x->>'company', c.brokerage_name) END,
      profile_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.profile_url, i.x->>'profileUrl') ELSE COALESCE(i.x->>'profileUrl', c.profile_url) END,
      avatar_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.avatar_url, i.x->>'avatarUrl') ELSE COALESCE(i.x->>'avatarUrl', c.avatar_url) END,
      vcard_url = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN COALESCE(c.vcard_url, i.x->>'vcardUrl') ELSE COALESCE(i.x->>'vcardUrl', c.vcard_url) END,
      is_primary = CASE WHEN i.preserve_partial_contact OR i.newmark_page THEN c.is_primary ELSE COALESCE((i.x->>'isPrimary')::boolean, c.is_primary) END
    FROM incoming i
    WHERE c.listing_id = i.listing_id
      AND (
        (NULLIF(lower(i.x->>'email'), '') IS NOT NULL
         AND lower(c.email) = lower(i.x->>'email'))
        OR
        (NULLIF(lower(i.x->>'name'), '') IS NOT NULL
         AND lower(c.name) = lower(i.x->>'name')
         AND COALESCE(c.phone, '') = COALESCE(i.x->>'phone', '')
         AND (NOT i.newmark_page OR NULLIF(lower(c.email), '') IS NULL
              OR NULLIF(lower(i.x->>'email'), '') IS NULL
              OR lower(c.email) = lower(i.x->>'email')))
        OR
        (i.preserve_contact
         AND NULLIF(lower(i.x->>'email'), '') IS NULL
         AND NULLIF(i.x->>'phone', '') IS NULL
         AND NULLIF(lower(i.x->>'name'), '') IS NOT NULL
         AND lower(c.name) = lower(i.x->>'name'))
      );

    INSERT INTO credeals.cre_listing_contacts (
      listing_id, name, title, email, phone, brokerage_name,
      profile_url, avatar_url, vcard_url, is_primary
    )
    SELECT u.id, x->>'name', x->>'title', x->>'email', x->>'phone',
           x->>'company', x->>'profileUrl', x->>'avatarUrl', x->>'vcardUrl',
           CASE WHEN u.id IN (SELECT id FROM _partial_preserve_contacts)
                THEN false ELSE COALESCE((x->>'isPrimary')::boolean, false) END
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.contacts) x
    WHERE u.id IN (SELECT id FROM _contact_additive)
      AND jsonb_typeof(s.contacts) = 'array'
      AND NOT EXISTS (
        SELECT 1 FROM credeals.cre_listing_contacts c
        WHERE c.listing_id = u.id
          AND (
            (NULLIF(lower(x->>'email'), '') IS NOT NULL
             AND lower(c.email) = lower(x->>'email'))
            OR
            (NULLIF(lower(x->>'name'), '') IS NOT NULL
             AND lower(c.name) = lower(x->>'name')
             AND COALESCE(c.phone, '') = COALESCE(x->>'phone', '')
             AND (NOT (s.raw_data ? 'newmarkPageObservation'
                       AND EXISTS (SELECT 1 FROM credeals.cre_brokerages nb WHERE nb.id=s.brokerage_id AND nb.slug='newmark'))
                  OR NULLIF(lower(c.email), '') IS NULL OR NULLIF(lower(x->>'email'), '') IS NULL
                  OR lower(c.email) = lower(x->>'email')))
            OR
            (jsonb_path_exists(
               s.raw_data,
               '$.**.preserveContactCollections ? (@ == true || @ == "true")'
             )
             AND NULLIF(lower(x->>'email'), '') IS NULL
             AND NULLIF(x->>'phone', '') IS NULL
             AND NULLIF(lower(x->>'name'), '') IS NOT NULL
             AND lower(c.name) = lower(x->>'name'))
          )
      );
  END IF;
END $$;

-- `is_primary` is singular. Legacy duplicate match keys can cause an additive
-- UPDATE to touch more than one existing contact; deterministically retain one
-- primary on every listing touched by this ingest.
WITH ranked_primary_contacts AS (
  SELECT
    c.id,
    row_number() OVER (PARTITION BY c.listing_id ORDER BY c.id) AS ordinal
  FROM credeals.cre_listing_contacts c
  JOIN _up u ON u.id = c.listing_id
  WHERE c.is_primary
    AND c.listing_id NOT IN (SELECT id FROM _partial_preserve_contacts)
)
UPDATE credeals.cre_listing_contacts c
SET is_primary = false
FROM ranked_primary_contacts ranked
WHERE c.id = ranked.id
  AND ranked.ordinal > 1;

UPDATE credeals.cre_listing_images i
SET is_primary = false
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.images) x
WHERE u.id IN (SELECT id FROM _child_additive)
  {tw_additive_filter}{preserve_existing_assets}
  AND i.listing_id = u.id
  AND jsonb_typeof(s.images) = 'array'
  AND COALESCE((x->>'isPrimary')::boolean, false);

WITH incoming AS (
  SELECT u.id AS listing_id, x
  FROM _up u
  JOIN _src s USING (brokerage_id, external_id)
  CROSS JOIN LATERAL jsonb_array_elements(s.images) x
  WHERE u.id IN (SELECT id FROM _child_additive)
    {tw_additive_filter}{preserve_existing_assets}
    AND jsonb_typeof(s.images) = 'array'
    AND x->>'url' IS NOT NULL
)
UPDATE credeals.cre_listing_images i SET
  is_primary = COALESCE((incoming.x->>'isPrimary')::boolean, i.is_primary),
  display_order = COALESCE((incoming.x->>'order')::integer, i.display_order){tw_alt_update}
FROM incoming
WHERE i.listing_id = incoming.listing_id
  AND i.url = incoming.x->>'url';

INSERT INTO credeals.cre_listing_images (listing_id, url, is_primary, display_order{tw_alt_column})
SELECT u.id, x->>'url', {tw_image_primary},
       {tw_image_order}{tw_alt_value}
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.images) x
WHERE u.id IN (SELECT id FROM _child_additive)
  {tw_additive_filter}
  AND jsonb_typeof(s.images) = 'array'
  AND x->>'url' IS NOT NULL
  AND NOT EXISTS (
    SELECT 1 FROM credeals.cre_listing_images i
    WHERE i.listing_id = u.id AND i.url = x->>'url'
  );

{tw_additive_image_sql}

WITH incoming AS (
  SELECT u.id AS listing_id, x, {avison_price_sql.get('transition_predicate', 'false')} AS avison_transition
  FROM _up u
  JOIN _src s USING (brokerage_id, external_id)
  CROSS JOIN LATERAL jsonb_array_elements(s.documents) x
  WHERE u.id IN (SELECT id FROM _child_additive){preserve_existing_assets}
    AND jsonb_typeof(s.documents) = 'array'
    AND x->>'url' IS NOT NULL
)
UPDATE credeals.cre_listing_documents d SET
  doc_type = CASE
               WHEN incoming.x->>'docType' IN (
                 'brochure','om','flyer','floor_plan','financials','rent_roll'
               ) THEN incoming.x->>'docType'
               ELSE d.doc_type
             END,
  title = CASE WHEN incoming.avison_transition AND d.title IS NOT NULL AND incoming.x->>'title' IS NOT NULL
               THEN CASE WHEN position(incoming.x->>'title' in d.title)>0 THEN d.title
                         WHEN position(d.title in incoming.x->>'title')>0 THEN incoming.x->>'title'
                         ELSE d.title || E'\\n\\n' || (incoming.x->>'title') END
               ELSE COALESCE(incoming.x->>'title', d.title) END,
  scraped_at = now()
FROM incoming
WHERE d.listing_id = incoming.listing_id
  AND d.url = incoming.x->>'url';

INSERT INTO credeals.cre_listing_documents (listing_id, doc_type, title, url)
SELECT u.id,
       CASE WHEN x->>'docType' IN ('brochure','om','flyer','floor_plan','financials','rent_roll')
            THEN x->>'docType' ELSE 'other' END,
       x->>'title', x->>'url'
FROM _up u
JOIN _src s USING (brokerage_id, external_id)
CROSS JOIN LATERAL jsonb_array_elements(s.documents) x
WHERE u.id IN (SELECT id FROM _child_additive)
  AND jsonb_typeof(s.documents) = 'array'
  AND x->>'url' IS NOT NULL
  AND NOT EXISTS (
    SELECT 1 FROM credeals.cre_listing_documents d
    WHERE d.listing_id = u.id AND d.url = x->>'url'
  );

-- Media + links (sql/011 tables). Existence-guarded so a pre-011 ingest is a
-- no-op (mirrors the 009 to_regclass guard pattern): the DELETE and re-INSERT
-- are wrapped together per table, since a DELETE with no table to refill would
-- be harmful. The _child_refresh set already excludes detailError rows, so the
-- wholesale-replace fires only on a CLEAN detail touch (mirrors images exactly).
-- media_type/link_type participate in the unique key because one url can
-- legitimately appear once per type; ON CONFLICT ... DO NOTHING dedups in-batch.
-- Existing child-preserving rows also add newly observed media/links without
-- deleting last-good rows. This rides the generic _child_additive contract, not
-- a source-specific branch, and uses the sql/011 unique keys for idempotence.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_media') IS NOT NULL THEN
    UPDATE credeals.cre_listing_media AS m
    SET title = CASE WHEN {jll_media_title_clear_sql} THEN NULL ELSE m.title END
    WHERE m.listing_id IN (SELECT id FROM _jll_withheld_child_label_clear)
      AND {jll_media_title_clear_sql};

    DELETE FROM credeals.cre_listing_media WHERE listing_id IN (SELECT id FROM _child_refresh);
    INSERT INTO credeals.cre_listing_media (listing_id, media_type, provider, url, embed_url, title)
    SELECT u.id, COALESCE(x->>'mediaType','other'), x->>'provider', x->>'url',
           x->>'embedUrl', x->>'title'
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.media) x
    WHERE u.id IN (SELECT id FROM _child_refresh)
      AND jsonb_typeof(s.media) = 'array' AND x->>'url' IS NOT NULL
    ON CONFLICT (listing_id, media_type, url) DO NOTHING;

    INSERT INTO credeals.cre_listing_media (listing_id, media_type, provider, url, embed_url, title)
    SELECT u.id, COALESCE(x->>'mediaType','other'), x->>'provider', x->>'url',
           x->>'embedUrl', x->>'title'
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.media) x
    WHERE u.id IN (SELECT id FROM _child_additive)
      AND jsonb_typeof(s.media) = 'array' AND x->>'url' IS NOT NULL
    ON CONFLICT (listing_id, media_type, url) DO NOTHING;
  END IF;
END $$;

DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_links') IS NOT NULL THEN
    DELETE FROM credeals.cre_listing_links WHERE listing_id IN (SELECT id FROM _child_refresh);
    INSERT INTO credeals.cre_listing_links (listing_id, link_type, url, rel)
    SELECT u.id, COALESCE(x->>'linkType','other'), x->>'url', x->>'rel'
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.links) x
    WHERE u.id IN (SELECT id FROM _child_refresh)
      AND jsonb_typeof(s.links) = 'array' AND x->>'url' IS NOT NULL
    ON CONFLICT (listing_id, link_type, url) DO NOTHING;

    INSERT INTO credeals.cre_listing_links (listing_id, link_type, url, rel)
    SELECT u.id, COALESCE(x->>'linkType','other'), x->>'url', x->>'rel'
    FROM _up u
    JOIN _src s USING (brokerage_id, external_id)
    CROSS JOIN LATERAL jsonb_array_elements(s.links) x
    WHERE u.id IN (SELECT id FROM _child_additive)
      AND jsonb_typeof(s.links) = 'array' AND x->>'url' IS NOT NULL
    ON CONFLICT (listing_id, link_type, url) DO NOTHING;
  END IF;
END $$;

{avison_price_sql["post_sql"]}
-- OM-parsed facts (sql/013 cre_listing_om_facts) are not written here. GetCREdata
-- is the sole OM writer (credeals.write_cre_listing_om_facts_v1) and this ingestor
-- stages no OM facts. The former insert-only upsert was
-- removed (AGENTIC-5136/5137): it carried ON CONFLICT on the five-column key,
-- which Postgres resolves at plan time even for zero rows, so it would fail every
-- ingest once the five-column unique index is replaced by the run-lineage key.
""".replace('{avison_price_sql["post_sql"]}', avison_price_sql["post_sql"]))

    # (H4a) Append-only price/status history: one row per listing whose watched
    # value actually changed this run. The diff is computed from the new effective
    # values (post-upsert, post-activation) vs _prior_vals (pre-upsert snapshot).
    # When history_guard=True (real apply), the INSERT is wrapped in a DO $$ IF
    # to_regclass(...) IS NOT NULL $$ block so a pre-apply prod ingest is a no-op.
    # When history_guard=False (--dry-run path), the INSERT is emitted as a plain
    # top-level statement so offline tests can assert on it directly.
    _history_col_list = (
        "(listing_id, observed_at, sale_price_usd, sale_price_per_sf,\n"
        "     lease_rate_min, lease_rate_max, status, cap_rate, source_lastmod, transaction_type)"
    )
    _history_insert_body = f"""INSERT INTO credeals.cre_listing_price_history
    {_history_col_list}
SELECT t.id, now(), t.sale_price_usd, t.sale_price_per_sf,
       t.lease_rate_min, t.lease_rate_max, t.status, t.cap_rate, t.source_lastmod, t.transaction_type
FROM credeals.cre_listings t
JOIN _prior_vals p ON p.id = t.id
WHERE t.sale_price_usd    IS DISTINCT FROM p.sale_price_usd
   OR t.sale_price_per_sf IS DISTINCT FROM p.sale_price_per_sf
   OR t.lease_rate_min    IS DISTINCT FROM p.lease_rate_min
   OR t.lease_rate_max    IS DISTINCT FROM p.lease_rate_max
   OR t.status            IS DISTINCT FROM p.status
   OR t.cap_rate          IS DISTINCT FROM p.cap_rate;"""
    if mark_missing_slugs:
        slug_list = ", ".join(
            "'" + s.replace("'", "''") + "'" for s in sorted(mark_missing_slugs)
        )
        # (M3) Capture the soon-to-be-retired listings BEFORE the UPDATE overwrites
        # status, so the disappeared event can record the prior status as old_value.
        # The _retired temp table also drives the M2 archive INSERTs below.
        w(f"""
-- Full-run reconciliation: soft-delete listings this clean full run no longer
-- sees. Capture the retired set FIRST (with prior status) so the disappeared
-- event and the contact/document archive snapshot reference the same rows in
-- this one transaction.
CREATE TEMP TABLE _retired_candidates ON COMMIT DROP AS
SELECT l.id, l.brokerage_id, l.external_id
FROM credeals.cre_listings l
JOIN credeals.cre_brokerages b ON l.brokerage_id = b.id
WHERE b.slug IN ({slug_list})
  AND l.deleted_at IS NULL
  AND l.external_id IS NOT NULL
  -- Buildout absence does not establish disappearance of site-card identities.
  AND NOT (b.slug = 'franklin-street' AND l.external_id LIKE 'franklin-site:%')
  AND NOT EXISTS (SELECT 1 FROM _up u WHERE u.id = l.id);

-- The transaction-wide lifecycle advisory lock serializes retirement against
-- every generated ingest and reviewed reconciliation. Lock retirement rows in
-- the same source-index-then-listing order used by present observations.
-- Lock retirement source-index rows after the transaction-wide lifecycle lock.
CREATE TEMP TABLE _retired_source_locks ON COMMIT DROP AS
SELECT si.id
FROM credeals.cre_source_index si
JOIN _retired_candidates c
  ON c.brokerage_id = si.brokerage_id AND c.external_id = si.external_id
ORDER BY si.id
FOR UPDATE OF si;

-- Lock retirement canonical listing rows after the corresponding source rows.
CREATE TEMP TABLE _retired_listing_locks ON COMMIT DROP AS
SELECT l.id
FROM credeals.cre_listings l
JOIN _retired_candidates c ON c.id = l.id
ORDER BY l.id
FOR UPDATE OF l;

CREATE TEMP TABLE _retired ON COMMIT DROP AS
SELECT l.id, l.brokerage_id, l.external_id, l.source_url,
       l.status AS prior_status, l.sale_price_usd, l.sale_price_per_sf,
       l.lease_rate_min, l.lease_rate_max, l.cap_rate,
       si.source_key, si.observed_status
FROM _retired_candidates c
JOIN credeals.cre_listings l ON l.id = c.id
JOIN credeals.cre_brokerages b ON b.id = l.brokerage_id
JOIN _jobmeta jm ON jm.slug = b.slug
LEFT JOIN credeals.cre_source_index si
  ON si.brokerage_id = l.brokerage_id AND si.external_id = l.external_id
WHERE l.deleted_at IS NULL
  AND (si.id IS NULL OR si.last_enumerated_at < jm.finished_at);

-- Include retirement before-values in the same history diff used for present
-- rows. History is appended only after every current-row mutation below.
INSERT INTO _prior_vals
    (id, brokerage_id, external_id, sale_price_usd, sale_price_per_sf,
     lease_rate_min, lease_rate_max, status, cap_rate, deleted_at)
SELECT id, brokerage_id, external_id, sale_price_usd, sale_price_per_sf,
       lease_rate_min, lease_rate_max, prior_status, cap_rate, NULL
FROM _retired;

CREATE TEMP TABLE _retired_applied ON COMMIT DROP AS
WITH transitioned AS (
  INSERT INTO credeals.cre_source_index AS si
      (brokerage_id, external_id, source_key, url, soft_deleted,
       observed_status, observation_present, presence_generation,
       presence_changed_at, first_seen, last_seen, last_enumerated_at)
  SELECT r.brokerage_id, r.external_id, COALESCE(r.source_key, b.slug), r.source_url,
         true, r.observed_status, false, 1,
         jm.finished_at, jm.finished_at, jm.finished_at, jm.finished_at
  FROM _retired r
  JOIN credeals.cre_brokerages b ON b.id = r.brokerage_id
  JOIN _jobmeta jm ON jm.slug = b.slug
  ON CONFLICT (brokerage_id, external_id) DO UPDATE SET
      soft_deleted = true,
      presence_generation = CASE
        WHEN si.observation_present IS DISTINCT FROM false
        THEN si.presence_generation + 1 ELSE si.presence_generation END,
      presence_changed_at = CASE
        WHEN si.observation_present IS DISTINCT FROM false
        THEN EXCLUDED.last_enumerated_at ELSE si.presence_changed_at END,
      observation_present = false,
      last_enumerated_at = EXCLUDED.last_enumerated_at
  WHERE si.last_enumerated_at IS NULL
     OR si.last_enumerated_at < EXCLUDED.last_enumerated_at
  RETURNING brokerage_id, external_id, presence_generation
)
SELECT * FROM transitioned;

-- A source-index insert can race only when the legacy row was missing and
-- therefore had nothing to lock. Retire canonical rows and archive children
-- only for source transitions that actually won the observation-time compare.
DELETE FROM _retired r
WHERE NOT EXISTS (
  SELECT 1 FROM _retired_applied applied
  WHERE applied.brokerage_id = r.brokerage_id
    AND applied.external_id = r.external_id
);

UPDATE credeals.cre_listings l
SET deleted_at = now(), status = 'inactive', updated_at = now()
FROM _retired r
JOIN credeals.cre_brokerages b ON b.id = r.brokerage_id
WHERE l.id = r.id
  AND b.slug IN ({slug_list});

INSERT INTO credeals.cre_listing_events
    (listing_id, brokerage_id, scrape_job_id, event_type, field, old_value, new_value,
     source_value, presence_generation, detected_at)
SELECT r.id, r.brokerage_id, jm.job_id, 'disappeared', 'status', r.prior_status, 'inactive',
       'mark_missing', applied.presence_generation, jm.finished_at
FROM _retired r
JOIN _retired_applied applied
  ON applied.brokerage_id = r.brokerage_id AND applied.external_id = r.external_id
JOIN credeals.cre_brokerages b ON b.id = r.brokerage_id
JOIN _jobmeta jm ON jm.slug = b.slug
ON CONFLICT DO NOTHING;""")
        # (M2) Snapshot contacts and documents of the retired listings into the
        # append-only archives. Images are excluded (high volume, low historical
        # value). Guarded so a pre-apply ingest is a no-op. Column lists are
        # verbatim from spec section 2.5 / 3.4 so both sides of the contract agree.
        _contacts_insert = """INSERT INTO credeals.cre_listing_contacts_archive
    (source_listing_id, name, title, email, phone, brokerage_name,
     profile_url, avatar_url, vcard_url, is_primary)
SELECT c.listing_id, c.name, c.title, c.email, c.phone, c.brokerage_name,
       c.profile_url, c.avatar_url, c.vcard_url, c.is_primary
FROM credeals.cre_listing_contacts c
JOIN _retired r ON r.id = c.listing_id;"""
        _documents_insert = """INSERT INTO credeals.cre_listing_documents_archive
    (source_listing_id, doc_type, title, url)
SELECT d.listing_id, d.doc_type, d.title, d.url
FROM credeals.cre_listing_documents d
JOIN _retired r ON r.id = d.listing_id;"""
        # (011) Snapshot media + links of the retired listings into their archive
        # mirrors. These tables ship in sql/011, so the INSERTs are ALWAYS
        # to_regclass-guarded (even in the dry-run path) -- 011 may not be applied
        # yet, unlike the 009 contacts/documents archives above.
        _media_archive_insert = """
-- (011) Archive final media of retired listings. Existence-guarded.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_media_archive') IS NOT NULL
     AND to_regclass('credeals.cre_listing_media') IS NOT NULL THEN
    INSERT INTO credeals.cre_listing_media_archive
        (source_listing_id, media_type, provider, url, embed_url, title)
    SELECT m.listing_id, m.media_type, m.provider, m.url, m.embed_url, m.title
    FROM credeals.cre_listing_media m
    JOIN _retired r ON r.id = m.listing_id;
  END IF;
END $$;

-- (011) Archive final links of retired listings. Existence-guarded.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_links_archive') IS NOT NULL
     AND to_regclass('credeals.cre_listing_links') IS NOT NULL THEN
    INSERT INTO credeals.cre_listing_links_archive
        (source_listing_id, link_type, url, rel)
    SELECT lk.listing_id, lk.link_type, lk.url, lk.rel
    FROM credeals.cre_listing_links lk
    JOIN _retired r ON r.id = lk.listing_id;
  END IF;
END $$;

-- (013) Archive final OM facts of retired listings. Existence-guarded (013 may
-- not be applied yet), mirroring the 011 media/links archive snapshot. GetCREdata
-- owns the run-lineage DDL (AGENTIC-5136/5137) that adds extraction_run_id to
-- both tables. The column is carried only once it exists on BOTH, so a retired
-- listing's archive rows keep their lineage and this block runs unchanged before
-- and after that DDL is applied. The statement is dynamic because a static column
-- list naming a missing column fails at plan time.
DO $$
DECLARE
  _lineage text := '';
  _lineage_src text := '';
BEGIN
  IF to_regclass('credeals.cre_listing_om_facts_archive') IS NOT NULL
     AND to_regclass('credeals.cre_listing_om_facts') IS NOT NULL THEN
    IF EXISTS (SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass('credeals.cre_listing_om_facts_archive')
                  AND attname = 'extraction_run_id' AND NOT attisdropped)
       AND EXISTS (SELECT 1 FROM pg_attribute
                    WHERE attrelid = to_regclass('credeals.cre_listing_om_facts')
                      AND attname = 'extraction_run_id' AND NOT attisdropped) THEN
      _lineage := ', extraction_run_id';
      _lineage_src := ', f.extraction_run_id';
    END IF;
    EXECUTE 'INSERT INTO credeals.cre_listing_om_facts_archive
        (source_listing_id, fact_group, fact_key, fact_value_text, fact_value_num,
         unit_count, source_doc_url, parsed_at, parser_version, confidence'
        || _lineage || ')
    SELECT f.listing_id, f.fact_group, f.fact_key, f.fact_value_text, f.fact_value_num,
           f.unit_count, f.source_doc_url, f.parsed_at, f.parser_version, f.confidence'
        || _lineage_src || '
    FROM credeals.cre_listing_om_facts f
    JOIN _retired r ON r.id = f.listing_id';
  END IF;
END $$;"""
        if history_guard:
            w(f"""
-- (M2) Archive final contacts of retired listings. Existence-guarded.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_contacts_archive') IS NOT NULL THEN
    {_contacts_insert}
  END IF;
END $$;

-- (M2) Archive final documents of retired listings. Existence-guarded.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_documents_archive') IS NOT NULL THEN
    {_documents_insert}
  END IF;
END $$;
{_media_archive_insert}""")
        else:
            w(f"""
-- (M2) Archive final contacts of retired listings (unguarded for dry-run).
{_contacts_insert}

-- (M2) Archive final documents of retired listings (unguarded for dry-run).
{_documents_insert}
{_media_archive_insert}""")

    if history_guard:
        w(f"""
-- (H4a) Final append-only history runs after present, revival, and retirement
-- mutations so latest history always agrees with current cre_listings state.
DO $$ BEGIN
  IF to_regclass('credeals.cre_listing_price_history') IS NOT NULL THEN
    {_history_insert_body}
  END IF;
END $$;""")
    else:
        w(f"""
-- (H4a) Final append-only history (unguarded for dry-run/offline tests).
{_history_insert_body}""")

    w(f"""
-- Enforce the severe child-loss predicate before COMMIT so a parser collapse
-- rolls back listings, children, history, and the scrape-job row atomically.
-- Compare the same pre-existing parents on both sides. Mark-missing may retire
-- parents and archive their children without constituting a child parser
-- regression; removing children from parents that remain active is guarded.
CREATE TEMP TABLE _retained_child_scope_after ON COMMIT DROP AS
SELECT before.listing_id, before.source_key
FROM _active_child_scope_before before
JOIN credeals.cre_listings l ON l.id = before.listing_id
WHERE l.deleted_at IS NULL;
ANALYZE _retained_child_scope_after;

CREATE TEMP TABLE _child_counts_before (
  source_key text NOT NULL,
  child_type text NOT NULL,
  child_count bigint NOT NULL,
  PRIMARY KEY (source_key, child_type)
) ON COMMIT DROP;

INSERT INTO _child_counts_before
SELECT snapshot.source_key, snapshot.child_type, sum(snapshot.child_count)
FROM _child_counts_by_listing_before snapshot
JOIN _retained_child_scope_after retained
  USING (listing_id, source_key)
GROUP BY snapshot.source_key, snapshot.child_type;

CREATE TEMP TABLE _child_counts_after (
  source_key text NOT NULL,
  child_type text NOT NULL,
  child_count bigint NOT NULL,
  PRIMARY KEY (source_key, child_type)
) ON COMMIT DROP;

INSERT INTO _child_counts_after
SELECT a.source_key, 'contacts', count(c.listing_id)
FROM _retained_child_scope_after a
LEFT JOIN credeals.cre_listing_contacts c ON c.listing_id = a.listing_id
GROUP BY a.source_key
UNION ALL
SELECT a.source_key, 'documents', count(d.listing_id)
FROM _retained_child_scope_after a
LEFT JOIN credeals.cre_listing_documents d ON d.listing_id = a.listing_id
  AND NOT {boilerplate_document_sql}
GROUP BY a.source_key
UNION ALL
SELECT a.source_key, 'images', count(i.listing_id)
FROM _retained_child_scope_after a
LEFT JOIN credeals.cre_listing_images i ON i.listing_id = a.listing_id
GROUP BY a.source_key;

DO $$ BEGIN
  IF EXISTS (
    SELECT 1
    WHERE to_regclass('credeals.cre_listing_media') IS NOT NULL
  ) THEN
    INSERT INTO _child_counts_after
    SELECT a.source_key, 'media', count(m.listing_id)
    FROM _retained_child_scope_after a
    LEFT JOIN credeals.cre_listing_media m ON m.listing_id = a.listing_id
    GROUP BY a.source_key;
  END IF;
  IF EXISTS (
    SELECT 1
    WHERE to_regclass('credeals.cre_listing_links') IS NOT NULL
  ) THEN
    INSERT INTO _child_counts_after
    SELECT a.source_key, 'links', count(k.listing_id)
    FROM _retained_child_scope_after a
    LEFT JOIN credeals.cre_listing_links k ON k.listing_id = a.listing_id
    GROUP BY a.source_key;
  END IF;
END $$;

{jll_guard_sql}{tw_verify_sql}DO $$
DECLARE
  regressions text;
  colliers_coveo_image_transition boolean := {colliers_transition_sql};
  colliers_images_before bigint := 0;
  colliers_images_after bigint := 0;
BEGIN
  SELECT string_agg(
    format(
      '%s/%s fell more than 30%%: %s->%s',
      prior_counts.source_key,
      prior_counts.child_type,
      prior_counts.child_count,
      COALESCE(current_counts.child_count, 0)
    ),
    '; ' ORDER BY prior_counts.source_key, prior_counts.child_type
  )
  INTO regressions
  FROM _child_counts_before prior_counts
  LEFT JOIN _child_counts_after current_counts
    USING (source_key, child_type)
  WHERE prior_counts.child_count >= {CHILD_COUNT_MIN_BASE}
    AND NOT (
      colliers_coveo_image_transition
      AND prior_counts.source_key = 'colliers-main'
      AND prior_counts.child_type = 'images'
    )
{tw_retention_sql}    AND COALESCE(current_counts.child_count, 0)
      < (
        prior_counts.child_count * {CHILD_COUNT_RETAIN_NUMERATOR}
        / {CHILD_COUNT_RETAIN_DENOMINATOR}
      );

  IF regressions IS NOT NULL THEN
    RAISE EXCEPTION
      'checkpoint child quality regression before commit: %',
      regressions;
  END IF;
""")

    if colliers_first_party_transition:
        w(f"""
  -- The retired rendered-page parser attached recommendation-carousel images,
  -- size variants, and malformed &quot; suffixes to unrelated Colliers parents.
  -- A fully reconciled first-party record transition therefore compares unique
  -- underlying assets, not contaminated parent/image row multiplicity. This is
  -- deliberately source- and evidence-scope-specific; every current staged
  -- property must still retain at least one exact first-party image.
  IF colliers_coveo_image_transition THEN
    SELECT count(DISTINCT regexp_replace(
             regexp_replace(lower(i.url), '&quot;+$', ''),
             '-(?:w|672-404)$', ''
           ))
    INTO colliers_images_after
    FROM _retained_child_scope_after a
    JOIN credeals.cre_listing_images i ON i.listing_id = a.listing_id
    WHERE a.source_key = 'colliers-main';

    -- Reconstruct the pre-mutation semantic count from the immutable snapshot.
    -- _child_counts_by_listing_before intentionally stores only cardinality, so
    -- use the still-transactional archive of preexisting rows captured before
    -- replacement through a dedicated temp table created below.
    SELECT semantic_count INTO colliers_images_before
    FROM _colliers_semantic_images_before;

    IF colliers_images_before >= {CHILD_COUNT_MIN_BASE}
       AND colliers_images_after
         < (colliers_images_before * {CHILD_COUNT_RETAIN_NUMERATOR}
            / {CHILD_COUNT_RETAIN_DENOMINATOR}) THEN
      RAISE EXCEPTION
        'checkpoint Colliers semantic image regression before commit: %->%',
        colliers_images_before,
        colliers_images_after;
    END IF;

    IF EXISTS (
      SELECT 1
      FROM _src s
      JOIN credeals.cre_brokerages b ON b.id = s.brokerage_id
      JOIN credeals.cre_listings l
        ON l.brokerage_id = s.brokerage_id
       AND l.external_id = s.external_id
      LEFT JOIN credeals.cre_listing_images i ON i.listing_id = l.id
      WHERE {staged_source_key_sql} = 'colliers-main'
      GROUP BY l.id
      HAVING count(i.id) = 0
    ) THEN
      RAISE EXCEPTION
        'checkpoint Colliers first-party image transition left a current property without an image';
    END IF;
{image_outcome_sql}
  END IF;
""")
    w("""
END $$;
""")
    if interra_identity_binding is not None:
        w(build_receipt_sql(interra_identity_binding))
    if partition_receipt:
        w(partition_receipt)
    if essex_positive_guard:
        w(positive_tail_sql())
    w("COMMIT;")
    if jll_guard_binding is not None:
        from cre_jll_guard_result import result_sql
        w(result_sql(jll_guard_binding, "committed"))
    if newmark_page_attempt:
        from cre_newmark_page_guard import commit_sql
        w(commit_sql(newmark_page_attempt))
    if pyramid_guard_binding is not None:
        from cre_pyramid_rollback_result import build_commit_sql
        w(build_commit_sql(pyramid_guard_binding))
    if tw_parts:
        w(tw_parts["emit"])
    if image_transition_binding is not None:
        # The temp table is created in this transaction: ROLLBACK removes it,
        # so no successful post-COMMIT outcome can be emitted after rollback.
        w(r"""\pset format unaligned
\pset tuples_only on
SELECT 'CRE_COLLIERS_IMAGE_TRANSITION ' || payload::text
FROM _colliers_image_outcome;
\pset format aligned
\pset tuples_only off""")
    if not skip_post_commit_summary:
        w("""\\echo ''
\\echo '=== credeals.cre_listings after ingest ==='
SELECT b.slug,
       count(*) FILTER (WHERE l.deleted_at IS NULL)                                   AS active,
       count(*) FILTER (WHERE l.deleted_at IS NULL AND l.transaction_type = 'sale')   AS sale,
       count(*) FILTER (WHERE l.deleted_at IS NULL AND l.transaction_type = 'lease')  AS lease,
       count(*) FILTER (WHERE l.deleted_at IS NULL AND l.transaction_type = 'sale_or_lease') AS both,
       count(*) FILTER (WHERE l.deleted_at IS NOT NULL)                               AS soft_deleted
FROM credeals.cre_listings l
JOIN credeals.cre_brokerages b ON b.id = l.brokerage_id
GROUP BY 1 ORDER BY 1;
""")
    if write_line is None:
        return "\n".join(lines)


def _stream_sql(path, generate):
    """Publish only complete SQL, matching the in-memory builder's newline join."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as staging:
        with tempfile.NamedTemporaryFile("w", dir=staging, encoding="utf-8", delete=False) as output:
            first = True

            def write_line(line):
                nonlocal first
                if not first:
                    output.write("\n")
                first = False
                output.write(line)

            generate(write_line=write_line)
        os.replace(output.name, path)


def sql_lit(s):
    return "'" + str(s).replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Environment / psql plumbing
# ---------------------------------------------------------------------------


def load_db_url(env_file):
    using_legacy_fallback = False
    if env_file:
        # Expand ~ for parity with the CRE_ENV_FILE / defaults branches below,
        # so a --env-file value that was not shell-expanded still resolves.
        candidates = [os.path.expanduser(env_file)]
    else:
        # CRE_ENV_FILE (if set) takes precedence over the hardcoded ~/Documents
        # defaults so the pipeline is portable to any clone location / machine.
        candidates = []
        env_override = os.environ.get("CRE_ENV_FILE")
        if env_override:
            candidates.append(os.path.expanduser(env_override))
        else:
            using_legacy_fallback = True
        candidates.extend(os.path.expanduser(p) for p in ENV_FILE_CANDIDATES)
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        env = {}
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
        url = env.get("POSTGRES_URL_NON_POOLING") or env.get("POSTGRES_URL")
        if url:
            if using_legacy_fallback:
                print(
                    "WARNING: using legacy CRE env-file fallback. Set CRE_ENV_FILE "
                    "or pass --env-file before a real ingest; the selected path is "
                    f"{path} (database URL omitted).",
                    file=sys.stderr,
                )
            return url, path
    sys.exit(
        "No POSTGRES_URL_NON_POOLING/POSTGRES_URL found. Set CRE_ENV_FILE or pass "
        "--env-file pointing at an env file that has one (values are never printed)."
    )


DATABASE_TARGET_OVERRIDE_QUERY_KEYS = {
    "dbname",
    "host",
    "hostaddr",
    "port",
    "service",
    "servicefile",
}


def strict_uri_unquote(value, *, label):
    """Decode one URI component as strict UTF-8 after validating every escape."""
    invalid_escape = re.search(r"%(?![0-9A-Fa-f]{2})", value)
    if invalid_escape is not None:
        raise ValueError(f"{label} contains an invalid percent escape")
    try:
        return unquote_to_bytes(value).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8") from exc


def parse_postgres_uri_query(query):
    """Strictly decode a PostgreSQL URI query without form-style ``+`` folding."""
    if not query:
        return []
    pairs = []
    for component in query.split("&"):
        raw_key, separator, raw_value = component.partition("=")
        if not separator:
            raw_value = ""
        pairs.append(
            (
                strict_uri_unquote(raw_key, label="PostgreSQL URL query key"),
                strict_uri_unquote(raw_value, label="PostgreSQL URL query value"),
            )
        )
    return pairs


def _postgres_uri_hostname(parsed, db_url):
    """Keep abstract socket names opaque instead of relying on DNS case folding."""
    host = strict_uri_unquote(parsed.hostname or "", label="PostgreSQL URL host")
    if host.startswith("@"):
        # hostname is documented as lowercase. Recover the original encoded
        # host, excluding userinfo and the port, for this case-sensitive name.
        authority = parsed.netloc.rsplit("@", 1)[-1]
        host = strict_uri_unquote(
            authority.split(":", 1)[0], label="PostgreSQL URL host"
        )
        # urlsplit strips literal tabs/newlines; never silently route such a
        # URI to a different abstract name. Diagnostics omit the URI entirely.
        if any(
            ord(character) < 32 or ord(character) == 127
            for value in (host, db_url)
            for character in value
        ):
            raise ValueError("abstract PostgreSQL socket URI contains a control character")
    return host


def _supabase_pooler_tenant(parsed, query_pairs):
    """Bind the project selected by Supavisor, independently of role/password."""
    # Supavisor can route through startup options.reference or .cluster. users.
    # These alternate routes are outside this single-project checkpoint contract.
    if any(key.lower() == "options" and value for key, value in query_pairs):
        raise ValueError("Supabase pooler startup options may override project routing")
    users = []
    if parsed.username is not None:
        users.append(strict_uri_unquote(parsed.username, label="PostgreSQL URL username"))
    query_users = [value for key, value in query_pairs if key.lower() == "user"]
    if len(query_users) > 1:
        raise ValueError("Supabase pooler URL has repeated user routing parameters")
    users.extend(query_users)
    if not users:
        raise ValueError("Supabase pooler URL requires an explicit project-qualified user")
    tenants = set()
    for user in users:
        if ".cluster." in user.lower():
            raise ValueError("Supabase pooler cluster routing is not supported")
        role, separator, tenant = user.rpartition(".")
        if not role or not separator or not re.fullmatch(r"[a-z]{20}", tenant):
            raise ValueError("Supabase pooler user must end with a valid project reference")
        if any(ord(character) < 32 or ord(character) == 127 for character in user):
            raise ValueError("Supabase pooler user contains a control character")
        tenants.add(tenant)
    if len(tenants) != 1:
        raise ValueError("Supabase pooler URL contains conflicting project routing")
    return tenants.pop()


def database_target_fingerprint_from_url(db_url):
    """Return a credential-free hash for one unambiguous PostgreSQL URI target."""
    parsed = urlsplit(db_url)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ValueError("selected database URL has no usable PostgreSQL host")
    authority = parsed.netloc.rsplit("@", 1)[-1]
    decoded_hostname = _postgres_uri_hostname(parsed, db_url)
    if "," in authority or "," in decoded_hostname:
        raise ValueError("multi-host PostgreSQL URLs are not supported")
    query_pairs = parse_postgres_uri_query(parsed.query)
    override_keys = {
        key.lower()
        for key, _value in query_pairs
        if key.lower() in DATABASE_TARGET_OVERRIDE_QUERY_KEYS
    }
    if override_keys:
        raise ValueError(
            "database URL query parameters may override the target: "
            + ", ".join(sorted(override_keys))
        )
    try:
        port = parsed.port or 5432
    except ValueError as exc:
        raise ValueError("selected database URL has an invalid port") from exc
    database = strict_uri_unquote(
        parsed.path.lstrip("/"), label="PostgreSQL URL database"
    )
    if not database or "/" in database:
        raise ValueError("selected database URL has no usable database name")
    if decoded_hostname.startswith(("/", "@")) or ":" in decoded_hostname:
        fingerprint_host = decoded_hostname
    else:
        fingerprint_host = decoded_hostname.lower().rstrip(".")
    target = f"{fingerprint_host}:{port}/{database}"
    if (
        not fingerprint_host.startswith(("/", "@"))
        and ":" not in fingerprint_host
        and fingerprint_host.endswith(".pooler.supabase.com")
    ):
        # A shared host/database does not identify a project: Supavisor routes
        # role.PROJECT_REF to the tenant. Keep legacy direct-target hashes intact.
        tenant = _supabase_pooler_tenant(parsed, query_pairs)
        target = json.dumps(
            ["supabase-pooler-v1", fingerprint_host, port, database, tenant],
            separators=(",", ":"),
        )
    return {
        "algorithm": "sha256",
        "value": hashlib.sha256(target.encode("utf-8")).hexdigest(),
    }


def assert_expected_database_target(db_url, expected_sha256):
    """Fail before DB access when an operational parent bound a different target."""
    if expected_sha256 is None:
        return
    if not isinstance(expected_sha256, str) or not re.fullmatch(
        r"[0-9a-f]{64}", expected_sha256
    ):
        raise SystemExit(
            "expected database target fingerprint must be 64 lowercase hex"
        )
    try:
        actual = database_target_fingerprint_from_url(db_url)["value"]
    except ValueError as exc:
        raise SystemExit(f"refusing ambiguous database target: {exc}") from exc
    if actual != expected_sha256:
        raise SystemExit(
            "refusing database access: selected target does not match "
            "the checkpoint fingerprint"
        )


def find_psql():
    for p in PSQL_CANDIDATES:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    p = shutil.which("psql")
    if p:
        return p
    sys.exit("psql not found. Install a PostgreSQL client (apt install postgresql-client on Ubuntu; "
             "brew install libpq on macOS), or set PSQL_BIN.")


PSQL_QUERY_ENV = {
    "application_name": "PGAPPNAME",
    "channel_binding": "PGCHANNELBINDING",
    "client_encoding": "PGCLIENTENCODING",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "gssencmode": "PGGSSENCMODE",
    "gsslib": "PGGSSLIB",
    "gssdelegation": "PGGSSDELEGATION",
    "krbsrvname": "PGKRBSRVNAME",
    "load_balance_hosts": "PGLOADBALANCEHOSTS",
    "max_protocol_version": "PGMAXPROTOCOLVERSION",
    "min_protocol_version": "PGMINPROTOCOLVERSION",
    "options": "PGOPTIONS",
    "passfile": "PGPASSFILE",
    "password": "PGPASSWORD",
    "require_auth": "PGREQUIREAUTH",
    "requirepeer": "PGREQUIREPEER",
    "requiressl": "PGREQUIRESSL",
    "sslcert": "PGSSLCERT",
    "sslcertmode": "PGSSLCERTMODE",
    "sslcompression": "PGSSLCOMPRESSION",
    "sslcrl": "PGSSLCRL",
    "sslcrldir": "PGSSLCRLDIR",
    "sslkey": "PGSSLKEY",
    "ssl_max_protocol_version": "PGSSLMAXPROTOCOLVERSION",
    "ssl_min_protocol_version": "PGSSLMINPROTOCOLVERSION",
    "sslmode": "PGSSLMODE",
    "sslnegotiation": "PGSSLNEGOTIATION",
    "sslrootcert": "PGSSLROOTCERT",
    "sslsni": "PGSSLSNI",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "user": "PGUSER",
}

PSQL_URI_ONLY_QUERY_KEYS = {
    "fallback_application_name",
    "keepalives",
    "keepalives_count",
    "keepalives_idle",
    "keepalives_interval",
    "oauth_client_id",
    "oauth_issuer",
    "oauth_scope",
    "replication",
    "sslkeylogfile",
    "tcp_user_timeout",
}

PSQL_UNSUPPORTED_SECRET_QUERY_KEYS = {
    "oauth_client_secret",
    "scram_client_key",
    "scram_server_key",
    "sslpassword",
}

PSQL_TARGET_ENV_KEYS = {
    "PGDATABASE",
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGSERVICE",
    "PGSERVICEFILE",
    *PSQL_QUERY_ENV.values(),
}


def psql_connection_env(db_url):
    """Bind libpq through the child environment, never the process argv.

    Clear inherited target/credential variables, then decompose the already
    fingerprinted URI into libpq's dedicated environment variables. This keeps
    credentials out of ``ps`` output without losing SSL/query settings.
    """
    parsed = urlsplit(db_url)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ValueError("selected database URL has no usable PostgreSQL host")
    env = os.environ.copy()
    for key in PSQL_TARGET_ENV_KEYS:
        env.pop(key, None)
    env["PGHOST"] = _postgres_uri_hostname(parsed, db_url)
    try:
        env["PGPORT"] = str(parsed.port or 5432)
    except ValueError as exc:
        raise ValueError("selected database URL has an invalid port") from exc
    database = strict_uri_unquote(
        parsed.path.lstrip("/"), label="PostgreSQL URL database"
    )
    if database:
        env["PGDATABASE"] = database
    if parsed.username is not None:
        env["PGUSER"] = strict_uri_unquote(
            parsed.username, label="PostgreSQL URL username"
        )
    if parsed.password is not None:
        env["PGPASSWORD"] = strict_uri_unquote(
            parsed.password, label="PostgreSQL URL password"
        )
    for key, value in parse_postgres_uri_query(parsed.query):
        normalized = key.lower()
        target = PSQL_QUERY_ENV.get(normalized)
        if target is not None:
            env[target] = value
        elif normalized in PSQL_URI_ONLY_QUERY_KEYS:
            continue
        elif normalized in PSQL_UNSUPPORTED_SECRET_QUERY_KEYS:
            raise ValueError(
                f"PostgreSQL URL query parameter cannot be moved out of process argv safely: {key}"
            )
        else:
            raise ValueError(
                f"unsupported PostgreSQL URL query parameter for psql: {key}"
            )
    return env


def psql_connection_args(db_url):
    """Return a credential-free ``--dbname`` URI only when URI-only options exist."""
    parsed = urlsplit(db_url)
    uri_only = [
        (key, value)
        for key, value in parse_postgres_uri_query(parsed.query)
        if key.lower() in PSQL_URI_ONLY_QUERY_KEYS
    ]
    if not uri_only:
        return []
    hostname = _postgres_uri_hostname(parsed, db_url)
    if ":" in hostname and not hostname.startswith("@"):
        rendered_host = f"[{quote(hostname, safe=':')}]"
    else:
        rendered_host = quote(hostname, safe="-._~")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("selected database URL has an invalid port") from exc
    authority = rendered_host + (f":{port}" if port is not None else "")
    database = strict_uri_unquote(
        parsed.path.lstrip("/"), label="PostgreSQL URL database"
    )
    rendered_path = "/" + quote(database, safe="-._~")
    query = "&".join(
        f"{quote(key, safe='-._~')}={quote(value, safe='-._~')}"
        for key, value in uri_only
    )
    safe_uri = urlunsplit((parsed.scheme, authority, rendered_path, query, ""))
    return ["--dbname", safe_uri]


# ---------------------------------------------------------------------------
# Read-back: stream rows out of Postgres as JSON, robustly.
#
# The backfill / classify scripts read existing rows via
#   COPY (SELECT jsonb_build_object(...) ) TO STDOUT
# The DEFAULT (text) COPY format doubles every backslash, which corrupts any
# JSON string carrying an escape (HTML with \" , a Windows path, a regex). The
# round-trip then fails json.loads and a naive `except: continue` would SILENTLY
# DROP the row -- e.g. 100% of Marcus & Millichap rows (their raw_data embeds
# escaped-quote HTML) vanished with no error. CSV COPY format does not
# backslash-escape, so it round-trips JSON intact; csv.reader unquotes it.
# A decode failure here ABORTS (never a silent skip) so a malformed row can
# never disappear unnoticed.
# ---------------------------------------------------------------------------


def _raise_csv_field_limit():
    """csv.reader rejects a field over 131072 bytes by default; a large raw_data
    JSON object easily exceeds that. Raise the limit as high as the platform's C
    long allows (halving down from sys.maxsize on a narrow-long platform)."""
    limit = sys.maxsize
    while True:
        try:
            csv.field_size_limit(limit)
            return
        except OverflowError:
            limit = int(limit // 10)


def _csv_cells(stdout_text):
    """Yield each CSV row's first (JSON) cell from COPY-CSV output, stripped and
    non-empty. Raises the csv field-size limit first so a large raw_data object
    is not rejected."""
    _raise_csv_field_limit()
    for row in csv.reader(io.StringIO(stdout_text)):
        if not row:
            continue
        cell = row[0].strip()
        if cell:
            yield cell


def parse_copy_csv_json(stdout_text, *, label="read"):
    """STRICT decoder for `COPY (...) TO STDOUT WITH (FORMAT csv)` output where
    each CSV row's first field holds one JSON object. Yields decoded objects and
    RAISES ValueError on the first undecodable row (never silently drops it).

    Pure (no DB): the unit tests feed synthetic CSV (including a backslash-bearing
    JSON value and an oversized field) to lock the round-trip.
    """
    for cell in _csv_cells(stdout_text):
        try:
            yield json.loads(cell)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"[{label}] undecodable COPY row (first 120 chars: {cell[:120]!r}): {exc}"
            ) from exc


def iter_copy_json_rows(psql, db_url, inner_select, *, label="read"):
    """Run `COPY (<inner_select>) TO STDOUT WITH (FORMAT csv)` and yield decoded
    dicts. `inner_select` must return exactly ONE column per row holding a JSON
    object (jsonb or its ::text). CSV format (see module note above) round-trips
    JSON containing backslash escapes intact.

    A row that fails to decode is SKIPPED but COUNTED and reported LOUDLY at the
    end (never silently): a non-silent skip keeps one pathological row from
    blocking a large additive backfill while still surfacing any loss for
    investigation before an --apply. A psql error still aborts.
    """
    sql = f"COPY ({inner_select}) TO STDOUT WITH (FORMAT csv)"
    proc = subprocess.run(
        [
            psql,
            *psql_connection_args(db_url),
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ],
        env=psql_connection_env(db_url),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        sys.exit(f"[{label}] psql read exited {proc.returncode}")
    bad = 0
    seen = 0
    for cell in _csv_cells(proc.stdout):
        seen += 1
        try:
            yield json.loads(cell)
        except json.JSONDecodeError as exc:
            bad += 1
            if bad <= 5:
                sys.stderr.write(
                    f"[{label}] WARN skipped undecodable row "
                    f"(first 120 chars: {cell[:120]!r}): {exc}\n"
                )
    if bad:
        sys.stderr.write(
            f"[{label}] WARNING: {bad}/{seen} row(s) FAILED JSON decode and were "
            f"SKIPPED (not silently). Investigate before --apply.\n"
        )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def transwestern_checkpoint_binding(args, data, original_bytes, artifact_run_key):
    """Bind only the complete fresh source input to its actual clean collector."""
    from pathlib import Path
    from cre_checkpoint_refresh import git_identity
    from cre_transwestern_image_outcome import valid_binding

    if (len(args.inputs) != 1 or not args.checkpoint_ingest_attempt
            or not args.expected_db_target_sha256 or not args.require_strict_freshness
            or args.mark_missing or _status_activation_enabled(args.activate_status)
            or args.daum_verified_subset_claims or args.pyramid_verified_subset_claims
            or getattr(args, "jll_partial_claims", None) or args.matthews_targeted_claims):
        raise ValueError("unbound Transwestern image transition")
    validate_strict_artifact_freshness(data, require_strict_freshness=True)
    scope = strict_full_source_scope(data, "transwestern")
    if (len(scope["entries"]) != len(data["sources"])
            or len(scope["listings"]) != len(data["listings"])):
        raise ValueError("mixed Transwestern image transition scope")
    code_sha, dirty = git_identity()
    if dirty or code_sha != args.checkpoint_collector_git_sha:
        raise ValueError("Transwestern collector code changed")
    input_bytes = Path(args.inputs[0]).read_bytes()
    digest = hashlib.sha256(input_bytes).hexdigest()
    if (input_bytes != original_bytes
            or artifact_run_key != artifact_run_identity_from_digests([digest])[0]):
        raise ValueError("Transwestern transition input changed")
    generation = data["runMeta"]["freshness"]
    binding = {
        "artifact_sha256": digest, "artifact_bytes": len(input_bytes),
        "artifact_run_key": artifact_run_key,
        "generation_id": generation["generationId"],
        "generation_started_at": generation["generationStartedAt"],
        "database_target_sha256": args.expected_db_target_sha256,
        "attempt_id": args.checkpoint_ingest_attempt, "collector_git_sha": code_sha,
    }
    if not valid_binding(binding):
        raise ValueError("invalid Transwestern image transition binding")
    return binding

def jll_checkpoint_binding(args, data, original_bytes, artifact_run_key):
    """Bind only the complete fresh source input to its actual clean collector."""
    from pathlib import Path
    from cre_checkpoint_refresh import git_identity
    from cre_image_transition_log import valid_binding

    if (len(args.inputs) != 1 or not args.checkpoint_ingest_attempt
            or not args.expected_db_target_sha256 or not args.require_strict_freshness
            or args.mark_missing or _status_activation_enabled(args.activate_status)
            or args.daum_verified_subset_claims or args.pyramid_verified_subset_claims
            or args.checkpoint_pyramid_code_sha or args.checkpoint_collector_git_sha
            or getattr(args, "jll_partial_claims", None) or args.matthews_targeted_claims):
        raise ValueError("unbound JLL image transition")
    validate_strict_artifact_freshness(data, require_strict_freshness=True)
    scope = strict_full_source_scope(data, "jll", required_transactions=tuple(args.checkpoint_jll_transactions.split(",")))
    if (len(scope["entries"]) != len(data["sources"])
            or len(scope["listings"]) != len(data["listings"])):
        raise ValueError("mixed JLL image transition scope")
    code_sha, dirty = git_identity()
    if dirty or code_sha != args.checkpoint_jll_code_sha:
        raise ValueError("JLL collector code changed")
    input_bytes = Path(args.inputs[0]).read_bytes()
    digest = hashlib.sha256(input_bytes).hexdigest()
    if (input_bytes != original_bytes
            or artifact_run_key != artifact_run_identity_from_digests([digest])[0]):
        raise ValueError("JLL transition input changed")
    generation = data["runMeta"]["freshness"]
    binding = {
        "artifact_sha256": digest, "artifact_bytes": len(input_bytes),
        "artifact_run_key": artifact_run_key,
        "generation_id": generation["generationId"],
        "generation_started_at": generation["generationStartedAt"],
        "database_target_sha256": args.expected_db_target_sha256,
        "attempt_id": args.checkpoint_ingest_attempt, "collector_git_sha": code_sha,
    }
    if not valid_binding(binding, require_collector_git_sha=True):
        raise ValueError("invalid JLL image transition binding")
    return binding


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--in",
        dest="inputs",
        action="append",
        required=True,
        help="collect.ts output JSON (repeatable)",
    )
    ap.add_argument("--env-file", default=None, help="env file holding POSTGRES_URL*")
    ap.add_argument("--daum-verified-subset-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--pyramid-verified-subset-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--jll-partial-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--cushman-partial-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--franklin-site-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--dealflow-shortfall-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--foundry-active-peers-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--avison-positive-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--nai-post-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--essex-positive-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--colliers-partial-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--lyon-partial-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--matthews-targeted-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--matthews-partial-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--matthews-partial-claims-sha256", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-ingest-attempt", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-interra-identity-holds", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--newmark-page-attempt", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--newmark-page-claims", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-collector-git-sha", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-pyramid-code-sha", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-jll-code-sha", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-buildout-observation", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-buildout-observation-sha256", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-buildout-partition", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--checkpoint-jll-transactions", choices=("sale", "lease", "sale,lease"), default=None, help=argparse.SUPPRESS)
    ap.add_argument(
        "--expected-db-target-sha256",
        default=None,
        help=argparse.SUPPRESS,
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="build SQL, print stats, don't connect"
    )
    ap.add_argument(
        "--require-strict-freshness",
        action="store_true",
        help=(
            "require every input artifact to carry and satisfy the strict "
            "freshness contract; checkpoint refresh passes this for strict sources"
        ),
    )
    ap.add_argument(
        "--mark-missing",
        action="store_true",
        help="soft-delete listings not present in this run (full runs only); "
        "applies only to brokerages whose every source pass ran error-free "
        "and staged >= --mark-missing-floor rows",
    )
    ap.add_argument("--mark-missing-floor", type=int, default=100)
    ap.add_argument(
        "--activate-status",
        action="store_true",
        help="enable Phase-2 source-derived status activation "
        "(default OFF; also via CRE_ACTIVATE_STATUS=1). Only use once "
        "the EQUIRE consumer board-gate is deployed, or non-active rows "
        "silently drop off the 'active'-only board",
    )
    ap.add_argument(
        "--keep-artifacts", default=None, help="dir to keep the generated SQL in"
    )
    ap.add_argument(
        "--skip-post-commit-summary",
        action="store_true",
        help=(
            "omit the informational full-registry listing-count query after COMMIT; "
            "the guarded write transaction is unchanged"
        ),
    )
    args = ap.parse_args()
    if args.matthews_partial_claims:
        try:
            from matthews_partial.worker import run_ingest
            run_ingest(args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            sys.exit(f"refusing Matthews partial ingest: {exc}")
        return
    if args.matthews_partial_claims_sha256:
        sys.exit("refusing Matthews partial claims digest without claims")
    essex_positive_claims = None
    essex_inherited_fds = ()
    if args.essex_positive_claims:
        from cre_essex_identity import read_positive_claims

        essex_positive_claims, essex_inherited_fds = read_positive_claims(args)
    if args.foundry_active_peers_claims:
        try:
            from foundry.admission import run_ingest as run_foundry_ingest
            run_foundry_ingest(args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            sys.exit(f"refusing Foundry positive ingest: {exc}")
        return
    if args.dealflow_shortfall_claims:
        try:
            from source_fields.cbre_dealflow_checkpoint import run_ingest

            run_ingest(args)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
            sys.exit(f"refusing Deal Flow shortfall ingest: {exc}")
        return
    interra_binding = None
    inherited_fds = essex_inherited_fds
    cushman_partial_claims = None
    if args.cushman_partial_claims:
        from cushman.partial import authorize_ingest as authorize_cushman_ingest
        cushman_partial_claims, inherited_fds = authorize_cushman_ingest(args)
    if args.checkpoint_interra_identity_holds:
        from interra.checkpoint import require_active_ingest

        interra_binding, inherited_fds = require_active_ingest(args)
    if args.avison_positive_claims:
        try:
            from avison.admission import run_ingest as run_avison_ingest
            run_avison_ingest(args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            sys.exit(f"refusing Avison positive ingest: {exc}")
        return
    if args.nai_post_claims:
        try:
            from nai_partial.admission import run_ingest
            run_ingest(args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            sys.exit(f"refusing NAI post partial ingest: {exc}")
        return
    if args.franklin_site_claims and args.lyon_partial_claims:
        sys.exit("refusing mixed Franklin and Lyon partial claims")
    if args.franklin_site_claims:
        try:
            from cre_franklin_site_admission import run_ingest
            run_ingest(args)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            sys.exit(f"refusing Franklin site partial ingest: {exc}")
        return
    if (args.checkpoint_collector_git_sha is not None or args.checkpoint_jll_code_sha is not None) and not args.checkpoint_ingest_attempt:
        ap.error("collector code binding requires a checkpoint ingest attempt")

    if (args.checkpoint_jll_code_sha is None) != (args.checkpoint_jll_transactions is None):
        ap.error("JLL checkpoint code and transaction scope must be bound together")

    merged = {}  # (slug, external_id) -> row
    inventory_only_merged = {}  # (slug, external_id) -> source-index row
    inventory_only_scopes_merged = {}  # source_key -> proven full scope
    skipped_no_url = 0
    per_source_counts = {}
    source_entries = []  # all sources[] entries across files
    full_scope_proven = set()  # source keys with a strict full-scope input
    full_scope_refusals = {}  # source key -> strict_full_source_scope reasons
    started_at = None
    finished_at = None
    finished_at_by_slug = {}
    colliers_transition_inputs = []
    inventory_enrichment_ids = set()
    inventory_non_enrichment_ids = set()

    lyon_partial_claims = None
    if args.lyon_partial_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.colliers_partial_claims or args.matthews_targeted_claims
                or args.daum_verified_subset_claims or args.pyramid_verified_subset_claims or args.jll_partial_claims
                or args.checkpoint_collector_git_sha or args.checkpoint_pyramid_code_sha or args.checkpoint_jll_code_sha
                or args.newmark_page_attempt or args.newmark_page_claims or _status_activation_enabled(args.activate_status)
                or not args.require_strict_freshness or not args.expected_db_target_sha256 or not args.checkpoint_ingest_attempt):
            sys.exit("refusing unbound Lyon partial ingest")
        from pathlib import Path

        from cre_checkpoint_refresh import git_identity
        from cre_lyon_partial_checkpoint import ingest_subset_context
        from cre_stop_guarded_tier import _read_at, _safe_stat

        claim_path = Path(args.lyon_partial_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=64 * 1024 * 1024)
            envelope = json.loads(raw)
        finally:
            os.close(directory)
        code_sha, dirty = git_identity()
        lyon_partial_claims = ingest_subset_context(
            Path(args.inputs[0]), envelope, current_code_sha=code_sha, current_git_dirty=dirty,
            expected_database_target_sha256=args.expected_db_target_sha256, attempt_id=args.checkpoint_ingest_attempt)

    colliers_partial_claims = None
    if args.colliers_partial_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.matthews_targeted_claims
                or args.daum_verified_subset_claims or args.pyramid_verified_subset_claims or args.jll_partial_claims
                or args.checkpoint_collector_git_sha or args.checkpoint_pyramid_code_sha or args.checkpoint_jll_code_sha
                or args.newmark_page_attempt or args.newmark_page_claims or _status_activation_enabled(args.activate_status)
                or not args.require_strict_freshness or not args.expected_db_target_sha256 or not args.checkpoint_ingest_attempt):
            sys.exit("refusing unbound Colliers partial ingest")
        from pathlib import Path

        from cre_checkpoint_refresh import git_identity
        from cre_colliers_partial_checkpoint import ingest_subset_context
        from cre_stop_guarded_tier import _read_at, _safe_stat

        claim_path = Path(args.colliers_partial_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=64 * 1024 * 1024)
            envelope = json.loads(raw)
        finally:
            os.close(directory)
        code_sha, dirty = git_identity()
        colliers_partial_claims = ingest_subset_context(
            Path(args.inputs[0]), envelope, current_code_sha=code_sha, current_git_dirty=dirty,
            expected_database_target_sha256=args.expected_db_target_sha256, attempt_id=args.checkpoint_ingest_attempt)

    jll_partial_claims = None
    if args.jll_partial_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.matthews_targeted_claims
                or args.daum_verified_subset_claims or args.pyramid_verified_subset_claims
                or args.checkpoint_collector_git_sha or args.checkpoint_pyramid_code_sha or args.checkpoint_jll_code_sha
                or _status_activation_enabled(args.activate_status) or not args.require_strict_freshness
                or not args.expected_db_target_sha256 or not args.checkpoint_ingest_attempt):
            sys.exit("refusing unbound JLL partial ingest")
        from pathlib import Path
        from cre_stop_guarded_tier import _read_at, _safe_stat
        from cre_jll_partial import ingest_subset_context
        from cre_checkpoint_refresh import git_identity
        claim_path = Path(args.jll_partial_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=64 * 1024 * 1024)
            envelope = json.loads(raw)
        finally:
            os.close(directory)
        code_sha, dirty = git_identity()
        jll_partial_claims = ingest_subset_context(
            Path(args.inputs[0]), envelope, current_code_sha=code_sha, current_git_dirty=dirty,
            expected_database_target_sha256=args.expected_db_target_sha256,
            attempt_id=args.checkpoint_ingest_attempt)
    daum_subset_claims = None
    if args.daum_verified_subset_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.matthews_targeted_claims or args.pyramid_verified_subset_claims
                or _status_activation_enabled(args.activate_status)
                or not args.require_strict_freshness or not args.expected_db_target_sha256
                or not args.checkpoint_ingest_attempt):
            sys.exit("refusing unbound DAUM subset ingest")
        from pathlib import Path
        from cre_stop_guarded_tier import _read_at, _safe_stat
        from cre_daum_current_inventory import ingest_subset_context
        from cre_checkpoint_refresh import git_identity
        claim_path = Path(args.daum_verified_subset_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=64 * 1024 * 1024)
            envelope = json.loads(raw)
        finally:
            os.close(directory)
        code_sha, dirty = git_identity()
        daum_subset_claims = ingest_subset_context(
            Path(args.inputs[0]), envelope, current_code_sha=code_sha,
            current_git_dirty=dirty,
            expected_database_target_sha256=args.expected_db_target_sha256,
            attempt_id=args.checkpoint_ingest_attempt)
    pyramid_subset_claims = None
    if args.pyramid_verified_subset_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.matthews_targeted_claims
                or args.daum_verified_subset_claims or _status_activation_enabled(args.activate_status)
                or not args.require_strict_freshness or not args.expected_db_target_sha256
                or not args.checkpoint_ingest_attempt):
            sys.exit("refusing unbound Pyramid subset ingest")
        from pathlib import Path
        from cre_stop_guarded_tier import _read_at, _safe_stat
        from cre_pyramid_current_inventory import ingest_subset_context
        from cre_checkpoint_refresh import git_identity
        claim_path = Path(args.pyramid_verified_subset_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=64 * 1024 * 1024)
            envelope = json.loads(raw)
        finally:
            os.close(directory)
        code_sha, dirty = git_identity()
        pyramid_subset_claims = ingest_subset_context(
            Path(args.inputs[0]), envelope, current_code_sha=code_sha, current_git_dirty=dirty,
            expected_database_target_sha256=args.expected_db_target_sha256,
            attempt_id=args.checkpoint_ingest_attempt)
    targeted_claims, targeted_targets = None, None
    if args.matthews_targeted_claims:
        if (len(args.inputs) != 1 or args.mark_missing or args.activate_status
            or args.pyramid_verified_subset_claims or _status_activation_enabled(args.activate_status)
            or not args.expected_db_target_sha256):
            sys.exit("refusing unbound targeted Matthews ingest")
        from pathlib import Path
        from cre_stop_guarded_tier import _read_at, _safe_stat

        claim_path = Path(args.matthews_targeted_claims)
        directory = os.open(claim_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _safe_stat(directory, directory=True, private=True)
            raw, _ = _read_at(directory, claim_path.name, limit=128 * 1024)
            targeted_claims = json.loads(raw)
            validate_matthews_targeted_claims(targeted_claims)
            from cre_stop_guarded_tier import require_guarded_matthews_parent
            guarded = targeted_claims.get("matthewsGuardedWorker")
            if not isinstance(guarded, dict) or not isinstance(guarded.get("workerIdentity"), dict):
                sys.exit("refusing targeted Matthews without guarded worker identity")
            require_guarded_matthews_parent(
                guarded.get("runId"), args.expected_db_target_sha256,
                len(targeted_claims["items"]), worker_identity=guarded["workerIdentity"])
        finally:
            os.close(directory)
    newmark_page_claim = None
    if bool(args.newmark_page_attempt) != bool(args.newmark_page_claims):
        sys.exit("refusing unbound Newmark page claim")
    if args.newmark_page_claims:
        with open(args.newmark_page_claims, "rb") as f:
            claim_data = json.load(f)
        items = claim_data.get("items") if isinstance(claim_data, dict) else None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            sys.exit("refusing invalid Newmark page claim")
        item = items[0]
        page_claim = item.get("sourcePageClaim")
        if (item.get("sourceKey") != "newmark" or not isinstance(page_claim, dict)
                or set(page_claim) != {"id", "claimedAt", "attempts", "brokerageId"}):
            sys.exit("refusing invalid Newmark page claim")
        newmark_page_claim = {**page_claim, "externalId": item.get("externalId"), "url": item.get("url")}
    staged_inputs = []
    for path in args.inputs:
        with open(path, "rb") as f:
            image_transition_input = f.read()
        input_digest = hashlib.sha256(image_transition_input).hexdigest()
        staged_inputs.append((path, input_digest))
        if (interra_binding is not None
                and input_digest != interra_binding["artifact_sha256"]):
            raise ValueError("Interra checkpoint artifact changed before staging")
        data = json.loads(image_transition_input)
        # Franklin card subsets require a future, exact guarded claims lane.
        # Never let the regular full/enrichment CLI turn them into lifecycle authority.
        artifact_meta = data.get("runMeta") if isinstance(data, dict) else None
        if isinstance(artifact_meta, dict) and artifact_meta.get("franklinSitePartial") is not None:
            sys.exit("refusing Franklin site partial without guarded checkpoint admission")
        try:
            require_canonical_artifact(data)
        except ValueError as exc:
            sys.exit(str(exc))
        is_lyon_partial = data.get("schema") == "lyon-search-partial/v1"
        from cushman.partial import marked as cushman_partial_marked
        if cushman_partial_marked(data) != (cushman_partial_claims is not None):
            sys.exit("refusing Cushman partial artifact without guarded checkpoint admission")
        if (cushman_partial_claims is not None
                and input_digest != cushman_partial_claims["artifact_sha256"]):
            sys.exit("Cushman partial artifact changed after gate revalidation")
        if data.get("schema") == "foundry-existing-active-peers/v1":
            sys.exit("refusing Foundry positive artifact without guarded checkpoint admission")
        if data.get("schema") == "avison-young-verified-peers-v1":
            sys.exit("refusing Avison positive artifact without guarded checkpoint admission")
        if data.get("schema") in {"nai-post-inventory-recovery/v1", "nai-post-coverage-partial/v1"}:
            sys.exit("refusing NAI partial artifact without guarded checkpoint admission")
        if is_lyon_partial != (lyon_partial_claims is not None):
            sys.exit("refusing Lyon partial artifact without guarded checkpoint admission")
        if (lyon_partial_claims is not None and
                input_digest != lyon_partial_claims["binding"]["artifact_sha256"]):
            sys.exit("Lyon partial artifact changed after gate revalidation")
        is_colliers_partial = data.get("schema") == "colliers-partial-window/v1"
        if is_colliers_partial != (colliers_partial_claims is not None):
            sys.exit("refusing Colliers partial artifact without guarded checkpoint admission")
        if (colliers_partial_claims is not None and
                input_digest != colliers_partial_claims["binding"]["artifact_sha256"]):
            sys.exit("Colliers partial artifact changed after gate revalidation")
        if data.get("artifactKind") == RETIRED_OM_PARSE_ARTIFACT_KIND:
            sys.exit(
                "refusing retired om_parse dry-run artifact: GetCREdata is the "
                "sole production OM extraction writer"
            )
        is_jll_partial = any(
            isinstance(entry, dict) and entry.get("sourceKey") == "jll-investor"
            and entry.get("transaction") == "sale" and entry.get("truncated") is True
            for entry in data.get("sources", []))
        complete_jll_capture = (jll_partial_claims is not None
                                and jll_partial_claims["binding"].get("complete_capture") is True)
        if is_jll_partial != (jll_partial_claims is not None and not complete_jll_capture):
            sys.exit("refusing JLL partial artifact without its guarded claims")
        if (jll_partial_claims is not None
                and input_digest != jll_partial_claims["binding"]["artifact_sha256"]):
            sys.exit("JLL partial artifact changed after gate revalidation")
        is_pyramid_subset = any(
            isinstance(entry, dict) and isinstance(entry.get("currentInventoryProof"), dict)
            and entry["currentInventoryProof"].get("schema") in ("pyramid-verified-subset-v1", "pyramid-incomplete-v2")
            for entry in data.get("sources", []))
        # Validated claims can also partition a complete source artifact when
        # the target identity probe finds holds or native identity transitions.
        if is_pyramid_subset and pyramid_subset_claims is None:
            sys.exit("refusing Pyramid subset without its guarded claims")
        if pyramid_subset_claims is not None and input_digest != pyramid_subset_claims["binding"]["artifact_sha256"]:
            sys.exit("Pyramid subset artifact changed after gate revalidation")
        is_daum_subset = any(
            isinstance(entry, dict) and isinstance(entry.get("currentInventoryProof"), dict)
            and entry["currentInventoryProof"].get("schema") in {"daum-verified-subset-v1", "daum-verified-subset-v2"}
            for entry in data.get("sources", []))
        if is_daum_subset != (daum_subset_claims is not None):
            sys.exit("refusing DAUM subset without its explicit guarded claims")
        if daum_subset_claims is not None:
            from pathlib import Path
            if input_digest != daum_subset_claims["binding"]["artifact_sha256"]:
                sys.exit("DAUM subset artifact changed after gate revalidation")
        run_meta = data.get("runMeta") or {}
        is_matthews_enrich = run_meta.get("mode") == "enrich" and any(
            isinstance(row, dict) and row.get("sourceKey") == "matthews"
            for row in data.get("listings", [])
        )
        if targeted_claims is not None:
            try:
                targeted_targets = matthews_targeted_sql_context(data, targeted_claims)
            except (ValueError, TypeError, KeyError):
                sys.exit("refusing caller-unbound targeted Matthews artifact")
        try:
            # The guarded Colliers transaction deliberately preserves every
            # existing child. Validate all other freshness fields with the
            # generic validator after suppressing only that already-proven flag.
            freshness_data = data
            if colliers_partial_claims is not None:
                freshness_data = {**data, "listings": [
                    {key: value for key, value in listing.items() if key != "preserveChildCollections"}
                    for listing in data["listings"]
                ]}
            validate_strict_artifact_freshness(
                freshness_data,
                require_strict_freshness=args.require_strict_freshness and lyon_partial_claims is None,
                pyramid_incomplete_ids=frozenset(
                    m["native_id"] for m in (pyramid_subset_claims or {}).get("members", [])
                    if m.get("incomplete") is True
                ),
            )
        except ValueError as exc:
            sys.exit(f"refusing strict freshness artifact: {exc}")
        from source_fields.buildout import qualified_counts
        field_candidates = qualified_counts(data, input_digest)
        from source_fields.transwestern import qualified_building_fields
        building_candidates = qualified_building_fields(data, input_digest)
        if is_matthews_enrich and targeted_claims is None:
            sys.exit("refusing strict freshness Matthews enrichment without caller-bound targeted claims")
        has_colliers_main = any(
            isinstance(entry, dict) and entry.get("sourceKey") == "colliers-main"
            for entry in (data.get("sources") or [])
        ) or any(
            isinstance(listing, dict) and listing.get("sourceKey") == "colliers-main"
            for listing in (data.get("listings") or [])
        )
        if has_colliers_main:
            colliers_transition_inputs.append(
                trusted_colliers_first_party_transition(
                    data,
                    require_strict_freshness=args.require_strict_freshness,
                )
            )
        mode = run_meta.get("mode")
        page_rows = [x for x in data.get("listings", []) if isinstance(x, dict) and "newmarkPageObservation" in x]
        if page_rows or args.newmark_page_attempt:
            listings = data.get("listings", [])
            if (not args.newmark_page_attempt or len(args.inputs) != 1 or mode != "enrich"
                    or len(listings) != 1 or not isinstance(listings[0], dict)
                    or listings[0].get("sourceKey") != "newmark"
                    or listings[0].get("id") != newmark_page_claim.get("externalId")
                    or listings[0].get("url") != newmark_page_claim.get("url")
                    or not args.expected_db_target_sha256 or args.mark_missing or _status_activation_enabled(args.activate_status)):
                sys.exit("refusing unbound or mixed Newmark page ingest")
        if not args.dry_run and mode not in {"full", "enrich"} and not (mode == "partial" and (colliers_partial_claims or lyon_partial_claims)):
            sys.exit(
                f"refusing live ingest for artifact mode {mode!r}: "
                "expected runMeta.mode to be 'full' or 'enrich'"
            )
        started_at = started_at or run_meta.get("startedAt")
        artifact_finished_at = run_meta.get("finishedAt")
        if args.mark_missing and not artifact_finished_at:
            sys.exit(
                "refusing --mark-missing artifact without runMeta.finishedAt; "
                "absence transitions must use a completed crawl timestamp"
            )
        scraped_at = artifact_finished_at or datetime.now(timezone.utc).isoformat()
        if artifact_finished_at and (
            finished_at is None
            or parse_strict_freshness_timestamp(
                artifact_finished_at, field="runMeta.finishedAt"
            )
            > parse_strict_freshness_timestamp(finished_at, field="runMeta.finishedAt")
        ):
            finished_at = artifact_finished_at
        brokers_by_idx = {i: b for i, b in enumerate(data.get("brokers") or [])}
        artifact_source_entries = data.get("sources") or []
        source_entries.extend(artifact_source_entries)
        if args.mark_missing:
            # Absence retires listings only after an unlimited, exact,
            # error-free sale+lease enumeration of every pass of the source,
            # the contract the strict absence consumers share. Every input
            # that carries a source key must prove it.
            for source_key in {
                entry.get("sourceKey")
                for entry in artifact_source_entries
                if isinstance(entry, dict) and entry.get("sourceKey") in SOURCE_TO_BROKERAGE
            }:
                try:
                    strict_full_source_scope(data, source_key)
                except ValueError as exc:
                    full_scope_refusals.setdefault(source_key, set()).add(str(exc))
                else:
                    full_scope_proven.add(source_key)
        if artifact_finished_at:
            for entry in artifact_source_entries:
                mapping = SOURCE_TO_BROKERAGE.get(entry.get("sourceKey"))
                if not mapping:
                    continue
                slug = mapping[0]
                prior_finished_at = finished_at_by_slug.get(slug)
                if prior_finished_at is None or parse_strict_freshness_timestamp(
                    artifact_finished_at, field="runMeta.finishedAt"
                ) > parse_strict_freshness_timestamp(
                    prior_finished_at, field="runMeta.finishedAt"
                ):
                    finished_at_by_slug[slug] = artifact_finished_at
        artifact_scopes = inventory_only_full_scopes(data)
        artifact_scope_sources = {scope["source_key"] for scope in artifact_scopes}
        artifact_inventory_sources = {
            listing.get("sourceKey")
            for listing in (data.get("listings") or [])
            if isinstance(listing, dict) and listing.get("inventoryOnly") is not None
        }
        artifact_unscoped_inventory = (
            artifact_inventory_sources - artifact_scope_sources
        )
        if artifact_unscoped_inventory:
            sys.exit(
                "refusing inventory-only rows without a strict complete full "
                "scope in the same artifact: "
                f"{sorted(artifact_unscoped_inventory)}"
            )
        for scope in artifact_scopes:
            if scope["source_key"] in inventory_only_scopes_merged:
                sys.exit(
                    "refusing duplicate complete inventory-only scopes for "
                    f"{scope['source_key']!r}; provide exactly one current "
                    "full snapshot for that source"
                )
            inventory_only_scopes_merged[scope["source_key"]] = scope
        newmark_public_facts = {}
        if (mode == "enrich" and len(artifact_source_entries) == 1
                and isinstance(artifact_source_entries[0], dict)
                and artifact_source_entries[0].get("sourceKey") == "newmark"
                and isinstance(artifact_source_entries[0].get("retainedObservations"), list)
                and any(isinstance(o, dict) and o.get("newmarkRcmObservation") is True
                        for o in artifact_source_entries[0]["retainedObservations"])):
            from source_fields.newmark_public_facts import qualified
            try:
                newmark_public_facts = qualified(image_transition_input)
            except (ValueError, TypeError, KeyError) as exc:
                sys.exit(f"refusing Newmark public facts projection: {exc}")
        for listing in data.get("listings") or []:
            if args.newmark_page_attempt and not page_rows and isinstance(listing, dict):
                listing = {**listing, "newmarkGenericPageObservation": {
                    key: listing[key] for key in ("url", "name", "description", "genericEnrich")
                    if key in listing
                }}
            if newmark_public_facts:
                from source_fields.newmark_public_facts import attach
                listing = attach(listing, newmark_public_facts)
            if (mode == "enrich" and isinstance(listing, dict) and "genericEnrich" in listing
                    and not generic_enrichment_substantive(listing)):
                continue
            inventory_row = to_inventory_only_row(listing, scraped_at)
            if inventory_row is not None:
                inventory_key = (
                    inventory_row["slug"],
                    inventory_row["external_id"],
                )
                if (
                    listing.get("sourceKey") == "colliers"
                    and inventory_key in inventory_only_merged
                ):
                    sys.exit(
                        "refusing duplicate Colliers provisional inventory "
                        f"identity {inventory_key[1]!r}"
                    )
                inventory_only_merged[inventory_key] = inventory_row
                continue
            row = to_row(listing, brokers_by_idx, scraped_at, field_candidates, building_candidates,
                         allow_newmark_nim=mode == "full")
            if row is None:
                skipped_no_url += 1
                continue
            key = (row["slug"], row["external_id"])
            if row["slug"] in {"svn", "newmark"}:
                identity = (row["slug"], row["external_id"])
                if mode == "enrich":
                    # These detail-only producers do not establish sale/lease.
                    row["transaction_type"] = None
                    row["_modes"] = set()
                    inventory_enrichment_ids.add(identity)
                else:
                    inventory_non_enrichment_ids.add(identity)
            if key in merged:
                try:
                    validate_duplicate_identity_before_merge(merged[key], row)
                except ValueError as exc:
                    sys.exit(f"refusing duplicate canonical identity: {exc}")
                merged[key] = merge_rows(merged[key], row)
            else:
                merged[key] = row
            sk = listing.get("sourceKey")
            per_source_counts[sk] = per_source_counts.get(sk, 0) + 1

    rows = list(merged.values())
    inventory_only_rows = list(inventory_only_merged.values())
    inventory_only_scopes = list(inventory_only_scopes_merged.values())
    unscoped_inventory_sources = {
        row["source_key"] for row in inventory_only_rows
    } - set(inventory_only_scopes_merged)
    if unscoped_inventory_sources:
        sys.exit(
            "refusing inventory-only ingest without a strict complete full "
            f"enumeration scope: {sorted(unscoped_inventory_sources)}"
        )
    if not rows and not inventory_only_rows and not inventory_only_scopes:
        sys.exit("nothing to ingest (0 usable listings or inventory-only rows)")
    for r in rows:
        r.pop("_modes", None)
        for k in GEO_INPUT_KEYS:
            r.pop(k, None)
    for source_key, columns in sorted(clear_out_of_domain_stage_values(rows).items()):
        detail = ", ".join(f"{column}={count}" for column, count in sorted(columns.items()))
        print(
            f"warning: {source_key}: cleared {sum(columns.values())} staged value(s) "
            f"outside their database domain to NULL ({detail})",
            file=sys.stderr,
        )
    started_at = started_at or datetime.now(timezone.utc).isoformat()
    finished_at = finished_at or started_at

    # Phase-2 status activation is opt-in (default OFF). With it off, suppress
    # source-derived statuses so this ingest refreshes listing data without
    # flipping board state (no non-active row reaches the 'active'-only board).
    activate_status = _status_activation_enabled(args.activate_status)
    suppressed = apply_status_activation_gate(rows, activate_status)
    if activate_status:
        print(
            "status activation: ENABLED (Phase-2 source statuses will be written)",
            file=sys.stderr,
        )
    else:
        print(
            f"status activation: OFF (default) -- suppressed {suppressed} source status "
            "signal(s); rows stay 'active'. Enable with --activate-status / CRE_ACTIVATE_STATUS=1.",
            file=sys.stderr,
        )

    # Per-brokerage job stats + mark-missing eligibility.
    # (M1) Build a per-source-key discovered count so the folded-coverage check
    # can require a nonzero contribution from EVERY folded key, not just presence.
    # A folded source (e.g. colliers-main) that returned zero rows without an error
    # would otherwise satisfy the key-presence check while contributing nothing,
    # which could cause the whole brokerage's rows to be soft-deleted.
    slug_stats = {}
    source_keys_by_slug_seen = {}
    discovered_by_source_key = {}
    for e in source_entries:
        source_key = e.get("sourceKey")
        mapping = SOURCE_TO_BROKERAGE.get(source_key)
        if not mapping:
            continue
        slug = mapping[0]
        source_keys_by_slug_seen.setdefault(slug, set()).add(source_key)
        st = slug_stats.setdefault(slug, {"discovered": 0, "errors": 0, "notes": []})
        collected = e.get("listingsCollected") or 0
        st["discovered"] += collected
        discovered_by_source_key[source_key] = (
            discovered_by_source_key.get(source_key, 0) + collected
        )
        if e.get("error"):
            st["errors"] += 1
            st["notes"].append(
                f"{e.get('sourceKey')}/{e.get('transaction')}: {e['error'][:160]}"
            )
        if e.get("truncated"):
            st["errors"] += 1
            st["notes"].append(
                f"{e.get('sourceKey')}/{e.get('transaction')}: source pass truncated"
            )
    slug_saved = {}
    for r in rows:
        slug_saved[r["slug"]] = slug_saved.get(r["slug"], 0) + 1
    mark_missing_slugs = set()
    mark_missing_refusals = {}
    if args.mark_missing:
        for slug, st in slug_stats.items():
            known_keys = SOURCE_KEYS_BY_SLUG.get(slug, {slug})
            seen_keys = source_keys_by_slug_seen.get(slug, set())
            # (M1) Count-aware folded coverage: every folded key must have a nonzero
            # discovered count this run. Singletons (len == 1) skip the count check
            # because the --mark-missing-floor staged-count check already covers them.
            has_complete_folded_coverage = len(known_keys) == 1 or (
                known_keys <= seen_keys
                and all(discovered_by_source_key.get(k, 0) > 0 for k in known_keys)
            )
            # Every source key seen for the brokerage needs a strict full-scope
            # input (strict_full_source_scope) and no input that fails it.
            scope_refusals = sorted(
                f"{key}: {reason}"
                for key in seen_keys
                for reason in (
                    full_scope_refusals.get(key)
                    or (() if key in full_scope_proven else ("no_full_scope_input",))
                )
            )
            # An empty pass never proves absence, whatever --mark-missing-floor
            # says: the strict refresh gate also holds a zero-row source.
            staged = slug_saved.get(slug, 0)
            refusals = []
            if st["errors"] != 0:
                refusals.append(f"{st['errors']} errored or truncated source pass(es)")
            if staged == 0:
                refusals.append("zero staged rows")
            elif staged < args.mark_missing_floor:
                refusals.append(
                    f"{staged} staged row(s) below --mark-missing-floor "
                    f"{args.mark_missing_floor}"
                )
            if not has_complete_folded_coverage:
                refusals.append("folded source coverage incomplete")
            if scope_refusals:
                refusals.append(f"not a full-scope run ({'; '.join(scope_refusals)})")
            if not refusals:
                mark_missing_slugs.add(slug)
                continue
            mark_missing_refusals[slug] = refusals
            if len(known_keys) > 1 and not has_complete_folded_coverage:
                st["notes"].append(
                    "mark-missing skipped: folded source coverage incomplete "
                    f"(saw {sorted(seen_keys)}, need {sorted(known_keys)}; "
                    f"zero-count keys: {sorted(k for k in known_keys if discovered_by_source_key.get(k, 0) == 0)})"
                )
            elif st["errors"] == 0 and staged == 0:
                st["notes"].append("mark-missing skipped: zero staged rows")
            elif st["errors"] == 0 and scope_refusals:
                st["notes"].append(
                    "mark-missing skipped: not a full-scope run "
                    f"({'; '.join(scope_refusals)})"
                )
        ineligible = set(slug_stats) - mark_missing_slugs
        if ineligible:
            print(
                "mark-missing skipped for (errors, zero or below-floor staged rows, "
                "not a full-scope run, or incomplete folded source coverage): "
                f"{sorted(ineligible)}",
                file=sys.stderr,
            )
            # Each reason is printed here as well as in the brokerage's job
            # notes, because a brokerage that staged, discovered and errored
            # nothing gets no _jobmeta row to carry its note.
            for slug in sorted(ineligible):
                print(
                    f"mark-missing skipped: {slug}: "
                    f"{', '.join(mark_missing_refusals[slug])}",
                    file=sys.stderr,
                )

    job_meta = [
        {
            "slug": slug,
            "discovered": st["discovered"],
            "saved": slug_saved.get(slug, 0),
            "errors": st["errors"],
            "notes": "; ".join(st["notes"]) or None,
            "finished_at": finished_at_by_slug.get(slug, finished_at),
        }
        for slug, st in sorted(slug_stats.items())
        if (
            slug_saved.get(slug, 0) > 0
            or st["discovered"] > 0
            or st["errors"] > 0
            or slug in {scope["slug"] for scope in inventory_only_scopes}
        )
    ]

    # Bind the independent disk readback to the bytes used to build these rows.
    artifact_run_key, _ = artifact_run_identity(args.inputs)
    staged_key, _ = artifact_run_identity_from_digests(digest for _, digest in sorted(staged_inputs))
    if artifact_run_key != staged_key:
        sys.exit("refusing ingest: input artifact changed during staging")
    if (interra_binding is not None
            and artifact_run_key != artifact_run_identity_from_digests([interra_binding["artifact_sha256"]])[0]):
        raise ValueError("Interra checkpoint job identity differs")
    colliers_first_party_transition = bool(colliers_transition_inputs) and all(
        colliers_transition_inputs
    )
    print(
        "Colliers first-party canonical transition: "
        f"{'ENABLED' if colliers_first_party_transition else 'OFF'}",
        file=sys.stderr,
    )
    image_transition_binding = None
    if args.checkpoint_ingest_attempt is not None and colliers_first_party_transition:
        if (len(args.inputs) != 1
                or not args.expected_db_target_sha256 or args.mark_missing
                or activate_status):
            sys.exit("refusing unbound Colliers image transition")
        from cre_colliers_image_transition import valid_binding
        from pathlib import Path
        input_bytes = Path(args.inputs[0]).read_bytes()
        if (input_bytes != image_transition_input
                or artifact_run_key != artifact_run_identity_from_digests(
                    [hashlib.sha256(input_bytes).hexdigest()])[0]):
            sys.exit("Colliers transition input changed")
        generation = data["runMeta"]["freshness"]
        image_transition_binding = {
            "artifact_sha256": hashlib.sha256(input_bytes).hexdigest(),
            "artifact_bytes": len(input_bytes), "artifact_run_key": artifact_run_key,
            "generation_id": generation["generationId"],
            "generation_started_at": generation["generationStartedAt"],
            "database_target_sha256": args.expected_db_target_sha256,
            "attempt_id": args.checkpoint_ingest_attempt,
        }
        if not valid_binding(image_transition_binding):
            sys.exit("invalid Colliers image transition binding")
    transwestern_image_transition_binding = None
    if args.checkpoint_collector_git_sha is not None:
        try:
            transwestern_image_transition_binding = transwestern_checkpoint_binding(
                args, data, image_transition_input, artifact_run_key
            )
        except (ValueError, KeyError, TypeError, OSError) as exc:
            sys.exit(f"refusing Transwestern image transition: {exc}")
    jll_guard_binding = None
    if args.checkpoint_jll_code_sha is not None:
        try:
            jll_guard_binding = jll_checkpoint_binding(args, data, image_transition_input, artifact_run_key)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            sys.exit(f"refusing JLL guard binding: {exc}")
    pyramid_guard_binding = None
    if args.checkpoint_pyramid_code_sha is not None:
        from cre_pyramid_rollback_result import bind_input
        try:
            pyramid_guard_binding = bind_input(
                args, data, image_transition_input, artifact_run_key,
                activate_status=activate_status,
            )
        except (ValueError, KeyError, TypeError, OSError) as exc:
            sys.exit(f"refusing Pyramid guard outcome: {exc}")
    buildout_observation_context = None
    if args.checkpoint_buildout_observation is not None:
        from pathlib import Path

        from cre_checkpoint_refresh import git_identity
        from source_fields.buildout import (
            observation_sources,
            prepare_inventory_observation_scope,
        )
        try:
            claim_path = Path(args.checkpoint_buildout_observation)
            if (len(args.inputs) != 1 or args.dry_run or args.mark_missing or activate_status
                    or not args.expected_db_target_sha256 or claim_path.is_symlink()):
                raise ValueError("invalid observation invocation")
            raw_claim = claim_path.read_bytes()
            if hashlib.sha256(raw_claim).hexdigest() != args.checkpoint_buildout_observation_sha256:
                raise ValueError("observation envelope changed")
            claim = json.loads(raw_claim)
            if claim.get("source") not in observation_sources():
                raise ValueError("unsupported observation source")
            db_url, _ = load_db_url(args.env_file)
            assert_expected_database_target(db_url, args.expected_db_target_sha256)
            sha, dirty = git_identity()
            artifact_bytes = Path(args.inputs[0]).read_bytes()
            if artifact_bytes != image_transition_input:
                raise ValueError("observation artifact changed during staging")
            scope = prepare_inventory_observation_scope(
                artifact_bytes, claim["manifest"], claim["source"],
                current_code_sha=sha, current_git_dirty=dirty,
                current_target_sha256=args.expected_db_target_sha256)
            buildout_observation_context = {"scope": scope, "prior": None}
            if args.checkpoint_buildout_partition:
                from source_fields.buildout_checkpoint_partition import require_active_ingest as require_buildout_ingest

                inherited_fds = require_buildout_ingest(args, scope)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            sys.exit(f"refusing Buildout observation: {exc}")
    elif args.checkpoint_buildout_observation_sha256 is not None or args.checkpoint_buildout_partition:
        sys.exit("refusing observation hash without envelope")
    if lyon_partial_claims is not None:
        from cre_lyon_partial import build_partial_sql

        context = lyon_partial_claims
        source = context["source"]
        sql = build_partial_sql(context["staged"], context["held"], context["preimage"], context["job_id"],
                                source["started_at"], source["finished_at"])
    elif colliers_partial_claims is not None:
        from cre_colliers_partial import build_partial_sql

        context = colliers_partial_claims
        source = context["source_receipt"]
        sql, history_holds = build_partial_sql(
            context["records"], context["staged"], context["held"], context["preimage"],
            source["generation"], source["attempt"], source["started_at"], source["finished_at"],
            context["artifact_finished_at"], context["job_id"])
        if history_holds != context["history_holds"]:
            sys.exit("Colliers partial history partition changed")
    else:
        generate = partial(
            build_sql,
            rows,
            job_meta,
            started_at,
            mark_missing_slugs,
            history_guard=not args.dry_run,
            inventory_only_rows=inventory_only_rows,
            inventory_only_scopes=inventory_only_scopes,
            artifact_run_key=artifact_run_key,
            finished_at=finished_at,
            colliers_first_party_transition=colliers_first_party_transition,
            skip_post_commit_summary=args.skip_post_commit_summary,
            matthews_targeted_targets=targeted_targets,
            image_transition_binding=image_transition_binding,
            daum_verified_subset_claims=daum_subset_claims,
            pyramid_verified_subset_claims=pyramid_subset_claims,
            jll_partial_ids=tuple(row["external_id"] for row in jll_partial_claims["staged"]) if jll_partial_claims else (),
            jll_partial_claims=jll_partial_claims,
            essex_positive_claims=essex_positive_claims,
            transwestern_image_transition_binding=transwestern_image_transition_binding,
            pyramid_guard_binding=pyramid_guard_binding,
            jll_guard_binding=jll_guard_binding,
            inventory_preserve_enrichment_ids=inventory_enrichment_ids - inventory_non_enrichment_ids,
            newmark_page_attempt=args.newmark_page_attempt,
            newmark_page_claim=newmark_page_claim,
            newmark_page_requires_witness=bool(page_rows),
            buildout_observation_context=buildout_observation_context,
            interra_identity_binding=interra_binding,
            buildout_partial_attempt=(args.checkpoint_ingest_attempt
                                     if args.checkpoint_buildout_partition else None),
        )
        if cushman_partial_claims is not None:
            sql = generate()

    print(
        f"staged listings: {len(rows)}; inventory-only index rows: "
        f"{len(inventory_only_rows)} (skipped, unusable: {skipped_no_url})",
        file=sys.stderr,
    )
    for sk in sorted(per_source_counts):
        print(f"  {sk}: {per_source_counts[sk]}", file=sys.stderr)
    if mark_missing_slugs:
        print(f"mark-missing active for: {sorted(mark_missing_slugs)}", file=sys.stderr)

    out_dir = args.keep_artifacts or tempfile.mkdtemp(prefix="cre_ingest_")
    os.makedirs(out_dir, exist_ok=True)
    sql_path = os.path.join(out_dir, "ingest.sql")
    if colliers_partial_claims is not None or lyon_partial_claims is not None or cushman_partial_claims is not None:
        descriptor = os.open(sql_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as f:
            f.write(sql)
    else:
        try:
            _stream_sql(sql_path, generate)
        except BaseException:
            if not args.keep_artifacts:
                with suppress(OSError):
                    os.rmdir(out_dir)  # Only our own empty staging directory.
            raise
    print(
        f"sql: {sql_path} ({os.path.getsize(sql_path) / 1e6:.1f} MB)", file=sys.stderr
    )

    if args.dry_run:
        print("dry run: not connecting", file=sys.stderr)
        return

    db_url, env_path = load_db_url(args.env_file)
    assert_expected_database_target(db_url, args.expected_db_target_sha256)
    if (essex_positive_claims is not None
            and read_positive_claims(args) != (essex_positive_claims, inherited_fds)):
        sys.exit("Essex authority or sealed claims changed before database execution")
    if interra_binding is not None and require_active_ingest(args) != (interra_binding, inherited_fds):
        raise ValueError("Interra checkpoint inputs changed before dispatch")
    if args.checkpoint_buildout_partition and require_buildout_ingest(args, scope) != inherited_fds:
        raise ValueError("Buildout checkpoint inputs changed before dispatch")
    if (cushman_partial_claims is not None
            and authorize_cushman_ingest(args) != (cushman_partial_claims, inherited_fds)):
        raise ValueError("Cushman partial checkpoint inputs changed before dispatch")
    print(f"credentials: {env_path}", file=sys.stderr)
    psql = find_psql()
    from recovery.settlement_retry import run_psql_with_connect_retry

    proc = run_psql_with_connect_retry(
        [
            psql,
            *psql_connection_args(db_url),
            *(["-X"] if args.checkpoint_ingest_attempt is not None or pyramid_guard_binding is not None or transwestern_image_transition_binding is not None or jll_guard_binding is not None or args.newmark_page_attempt else []),
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-f",
            sql_path,
        ],
        env=psql_connection_env(db_url),
        stdout=sys.stdout,
        stderr=sys.stderr,
        **({"pass_fds": inherited_fds} if inherited_fds else {}),
    )
    if not args.keep_artifacts:
        shutil.rmtree(out_dir, ignore_errors=pyramid_guard_binding is None and transwestern_image_transition_binding is None and jll_guard_binding is None)
    if proc.returncode != 0:
        sys.exit(f"psql exited {proc.returncode}")
    print("psql finished; checkpoint outcome receipt required" if pyramid_guard_binding is not None
          else "psql finished; bound Newmark page outcome required" if args.newmark_page_attempt
          else "ingest complete", file=sys.stderr)


if __name__ == "__main__":
    main()
