"""Verify retained Newmark Buildout mirror pairs before canonical staging."""

import math
import re
from collections import Counter
from datetime import UTC, datetime

from source_evidence import events

SCHEMA = "newmark-nim-buildout-mirrors-v1"
MARKER = "newmarkMirrorProviderId"
_SLUG = re.compile(r"[A-Za-z0-9._~-]+")
_DOCUMENT = re.compile(
    r"https://buildout[.]com/docs/documents/[1-9][0-9]*(?:[?][^#]*)?"
)
_ERROR = "Newmark mirror evidence is incomplete or inconsistent"


def _require(condition):
    if not condition:
        raise ValueError(_ERROR)


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _provider_clock(value):
    _require(isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\dT", value))
    clock = datetime.fromisoformat(value)
    return clock if clock.tzinfo is not None else clock.replace(tzinfo=UTC)


def _check_pair(prior, current, slug):
    _require(isinstance(prior, dict) and isinstance(current, dict))
    old_id, new_id = prior.get("id"), current.get("id")
    _require(
        _nonempty(old_id) and _nonempty(new_id) and old_id.strip() != new_id.strip()
    )
    _require(
        prior.get("externalSourceSystem") == "buildout"
        and current.get("externalSourceSystem") == "ideal-buildout"
        and current.get("slug") == slug
        and prior.get("slug") == f"{slug}-1"
        and current.get("externalWebsiteUrl")
        == f"https://www.nmrk.com/properties/{slug}"
        and current.get("propertyListingType") == 2
        and current.get("isPortfolio") is False
        and _nonempty(current.get("name"))
    )
    document = current.get("secureDocumentsUrl")
    _require(
        isinstance(document, str)
        and _DOCUMENT.fullmatch(document)
        and not any(
            ord(character) < 32 or ord(character) == 127 for character in document
        )
        and prior.get("secureDocumentsUrl") == document
    )
    created, old_modified, new_modified = map(
        _provider_clock,
        (prior.get("createdOn"), prior.get("modifiedOn"), current.get("modifiedOn")),
    )
    _require(created <= old_modified < new_modified)
    properties = [record.get("properties") for record in (prior, current)]
    _require(
        all(
            isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
            for items in properties
        )
    )
    old_property, new_property = (items[0] for items in properties)
    _require(
        old_property.get("country") == "United States"
        and new_property.get("country") == new_property.get("countryCode") == "US"
        and all(
            _nonempty(new_property.get(key))
            for key in ("address", "city", "zip", "stateAbbreviation")
        )
        and all(
            _number(new_property.get(key))
            for key in ("latitude", "longitude", "sizeSf")
        )
        and new_property["sizeSf"] > 0
    )
    normalized = {
        **prior,
        "id": new_id,
        "externalSourceSystem": "ideal-buildout",
        "mainImageUrl": None,
        "slug": slug,
        "modifiedOn": current["modifiedOn"],
        "properties": [{**old_property, "country": "US"}],
    }
    _require(
        events.encoded(normalized) == events.encoded({**current, "mainImageUrl": None})
    )


def _listing_owners(listing):
    raw = listing.get("rawNewmarkNimRecord")
    receipt = listing.get("newmarkNimRawRetention")
    return {
        owner.strip()
        for owner in (
            raw.get("id") if isinstance(raw, dict) else None,
            receipt.get("providerId") if isinstance(receipt, dict) else None,
            listing.get(MARKER),
        )
        if _nonempty(owner)
    }


def validate_mirrors(data):
    """Return whether a parsed artifact has independently validated mirror evidence."""
    _require(isinstance(data, dict))
    sources = data.get("sources", [])
    listings = data.get("listings", [])
    _require(isinstance(sources, list) and isinstance(listings, list))
    sales = [
        source
        for source in sources
        if isinstance(source, dict)
        and source.get("sourceKey") == "newmark"
        and source.get("transaction") == "sale"
    ]
    observations = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        retained = source.get("retainedObservations", [])
        if isinstance(retained, dict) and retained.get("schema") == SCHEMA:
            raise ValueError(_ERROR)
        if isinstance(retained, list):
            observations.extend(
                (source, entry)
                for entry in retained
                if isinstance(entry, dict) and entry.get("schema") == SCHEMA
            )
    marked = [
        listing
        for listing in listings
        if isinstance(listing, dict) and MARKER in listing
    ]
    if not observations and not marked:
        return False
    _require(len(observations) == len(sales) == 1)
    source, observation = observations[0]
    _require(
        sales[0] is source
        and source.get("supported") is True
        and not source.get("error")
    )
    aliases = observation.get("aliases")
    _require(
        set(observation) == {"schema", "transaction", "inventoryObservedAt", "aliases"}
        and observation["transaction"] == "sale"
        and isinstance(aliases, list)
        and len(aliases) == len(marked) > 0
    )
    clock = observation["inventoryObservedAt"]
    meta = data.get("runMeta")
    _require(isinstance(meta, dict) and meta.get("mode") == "full")
    freshness = meta.get("freshness")
    _require(
        isinstance(freshness, dict)
        and freshness.get("requireFreshDetails") is True
        and _nonempty(freshness.get("generationId"))
    )
    transactions = meta.get("transactions")
    _require(isinstance(transactions, list) and transactions.count("sale") == 1)
    sale_rows = [
        row
        for row in listings
        if isinstance(row, dict)
        and row.get("sourceKey") == "newmark"
        and row.get("transactionMode") == "sale"
    ]
    _require(
        type(source.get("listingsCollected")) is int
        and source["listingsCollected"] == len(sale_rows)
    )
    _require(
        all(_nonempty(row.get("id")) and _nonempty(row.get("url")) for row in marked)
    )
    by_id = {row["id"]: row for row in marked}
    _require(len(by_id) == len(marked))
    from source_fields.newmark_nim_public_facts import _identity

    owners = Counter(owner for row in sale_rows for owner in _listing_owners(row))
    identifiers = Counter()
    for row in sale_rows:
        identities = {
            _identity(row.get("rawNewmarkNimRecord"))[0],
            _identity({"externalWebsiteUrl": row.get("url")})[0],
            _identity({"externalWebsiteUrl": row.get("canonicalUrl")})[0],
        }
        if isinstance(row.get("id"), str):
            identities.add(row["id"])
        identifiers.update(identities - {None})
    for hold in source["retainedObservations"]:
        if (
            isinstance(hold, dict)
            and hold.get("schema") == "newmark-nim-held-identity-v1"
        ):
            held_rows = hold.get("heldRecords")
            _require(hold.get("transaction") == "sale" and isinstance(held_rows, list))
            owners.update(
                item["providerId"].strip()
                for item in held_rows
                if isinstance(item, dict) and _nonempty(item.get("providerId"))
            )
    try:
        generation_start = freshness.get("generationStartedAt")
        if isinstance(generation_start, str) and generation_start.endswith("+00:00"):
            generation_start = generation_start[:-6] + "Z"
        times = [
            datetime.fromisoformat(events.timestamp(value))
            for value in (
                generation_start,
                meta.get("startedAt"),
                clock,
                meta.get("finishedAt"),
            )
        ]
        _require(times == sorted(times))
        for alias in aliases:
            _require(
                isinstance(alias, dict)
                and set(alias) == {"listingId", "providerId", "rawRecord"}
            )
            slug, provider = alias["listingId"], alias["providerId"]
            _require(
                isinstance(slug, str)
                and slug not in (".", "..")
                and _SLUG.fullmatch(slug)
                and slug in by_id
            )
            row = by_id.pop(slug)
            prior, current = alias["rawRecord"], row.get("rawNewmarkNimRecord")
            _check_pair(prior, current, slug)
            url = current["externalWebsiteUrl"]
            _require(
                provider == current["id"]
                and row[MARKER] == prior["id"]
                and row.get("sourceKey") == "newmark"
                and row.get("transactionMode") == "sale"
                and row.get("transactionType") == "Sale"
                and row.get("url") == row.get("canonicalUrl") == url
                and row.get("inventoryObservedAt") == clock
                and identifiers[slug]
                == owners[provider.strip()]
                == owners[prior["id"].strip()]
                == 1
            )
            _require(
                row.get("newmarkNimRawRetention")
                == {
                    "schema": "newmark-nim-raw-retention-v1",
                    "status": "complete",
                    "sourceKey": "newmark",
                    "binding": "id_and_url",
                    "transactionMode": "sale",
                    "listingId": slug,
                    "listingUrl": url,
                    "providerId": provider,
                    "inventoryObservedAt": clock,
                    "cacheDisposition": "live",
                }
            )
            _require(
                row.get("freshnessProvenance")
                == {
                    "detailScope": "authoritative_inventory_feed",
                    "generationId": freshness["generationId"],
                    "method": "newmark_nim_public_inventory",
                    "cacheDisposition": "live",
                }
            )
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError(_ERROR) from None
    return True
