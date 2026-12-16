"""Exercise the independent verifier on parsed NIM collection artifacts."""

import copy
import json

import pytest

from cre_ingest import strict_full_source_scope, to_row
from source_fields.newmark_mirrors import validate_mirrors

_CLOCK = "2026-12-16T03:01:00.000Z"
_GENERATION = "2026-12-16T030000Z"
_URL = "https://www.nmrk.com/properties/example"
_DOCUMENT = "https://buildout.com/docs/documents/42?token=private-example"
_MARKER = "newmarkMirrorProviderId"


@pytest.fixture
def artifact():
    property_record = {
        "address": "1 Main St",
        "city": "Miami",
        "stateAbbreviation": "FL",
        "zip": "33101",
        "country": "US",
        "countryCode": "US",
        "latitude": 25.7,
        "longitude": -80.2,
        "sizeSf": 3200,
    }
    current = {
        "id": "current-id",
        "slug": "example",
        "externalWebsiteUrl": _URL,
        "name": "Example",
        "properties": [property_record],
        "isPortfolio": False,
        "externalSourceSystem": "ideal-buildout",
        "propertyListingType": 2,
        "status": 2,
        "priceSummary": "$200,000",
        "secureDocumentsUrl": _DOCUMENT,
        "createdOn": "2025-01-01T00:00:00.000",
        "modifiedOn": "2025-04-01T00:00:00.000",
        "mainImageUrl": "https://images.example.test/current",
    }
    prior = {
        **current,
        "id": "prior-id",
        "slug": "example-1",
        "externalSourceSystem": "buildout",
        "properties": [{**property_record, "country": "United States"}],
        "mainImageUrl": "https://images.example.test/prior",
        "modifiedOn": "2025-02-01T00:00:00.000",
    }
    row = {
        "sourceKey": "newmark",
        "transactionMode": "sale",
        "transactionType": "Sale",
        "id": "example",
        "url": _URL,
        "canonicalUrl": _URL,
        _MARKER: "prior-id",
        "inventoryObservedAt": _CLOCK,
        "rawNewmarkNimRecord": current,
        "newmarkNimRawRetention": {
            "schema": "newmark-nim-raw-retention-v1",
            "status": "complete",
            "sourceKey": "newmark",
            "binding": "id_and_url",
            "transactionMode": "sale",
            "listingId": "example",
            "listingUrl": _URL,
            "providerId": "current-id",
            "inventoryObservedAt": _CLOCK,
            "cacheDisposition": "live",
        },
        "freshnessProvenance": {
            "detailScope": "authoritative_inventory_feed",
            "method": "newmark_nim_public_inventory",
            "cacheDisposition": "live",
            "generationId": _GENERATION,
        },
    }
    evidence = {
        "schema": "newmark-nim-buildout-mirrors-v1",
        "transaction": "sale",
        "inventoryObservedAt": _CLOCK,
        "aliases": [
            {
                "listingId": "example",
                "providerId": "current-id",
                "rawRecord": prior,
            }
        ],
    }
    return {
        "totalListings": 2,
        "runMeta": {
            "mode": "full",
            "transactions": ["sale", "lease"],
            "startedAt": "2026-12-16T03:00:02.000Z",
            "finishedAt": "2026-12-16T03:02:00.000Z",
            "freshness": {
                "requireFreshDetails": True,
                "generationId": _GENERATION,
                "generationStartedAt": "2026-12-16T03:00:00+00:00",
            },
        },
        "listings": [row, {"sourceKey": "newmark", "transactionMode": "lease"}],
        "sources": [
            {
                "sourceKey": "newmark",
                "transaction": "sale",
                "supported": True,
                "retainedObservations": [evidence],
                "listingsCollected": 1,
            },
            {
                "sourceKey": "newmark",
                "transaction": "lease",
                "supported": True,
                "listingsCollected": 1,
            },
        ],
    }


def _observation(artifact):
    return artifact["sources"][0]["retainedObservations"][0]


def test_verified_pair_preserves_the_input(artifact):
    before = copy.deepcopy(artifact)
    assert validate_mirrors(artifact) is True
    assert artifact == before
    with pytest.raises(ValueError, match="newmark_mirrors_additive_only"):
        strict_full_source_scope(artifact, "newmark")
    staged = to_row(artifact["listings"][0], {}, _CLOCK, allow_newmark_nim=True)
    assert staged and "private-example" not in json.dumps(staged, default=str)


def test_unmarked_ordinary_artifacts_keep_their_existing_shape():
    assert (
        validate_mirrors({"listings": [{"sourceKey": "newmark", "id": "legacy"}]})
        is False
    )
    assert (
        validate_mirrors(
            {"listings": [{"sourceKey": "svn"}], "sources": [{"sourceKey": "svn"}]}
        )
        is False
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_marker",
        "missing_observation",
        "repeat_source",
        "wrong_source",
        "wrong_transaction",
        "wrong_listings_count",
        "repeat_alias",
        "wrong_alias_provider",
        "wrong_prior_provider",
        "wrong_observed_time",
        "wrong_provider_clock",
        "wrong_generation",
        "bad_retention",
        "competing_provider",
        "competing_listing",
        "competing_url",
        "held_provider",
        "missing_document",
        "unsafe_document",
        "different_document",
        "different_terms",
        "boolean_instead_of_number",
        "changed_url",
    ],
)
def test_refuses_missing_conflicting_or_unbound_evidence(artifact, fault):
    row = artifact["listings"][0]
    source = artifact["sources"][0]
    observation = _observation(artifact)
    alias = observation["aliases"][0]
    current = row["rawNewmarkNimRecord"]
    prior = alias["rawRecord"]
    if fault == "missing_marker":
        del row[_MARKER]
    elif fault == "missing_observation":
        source["retainedObservations"].clear()
    elif fault == "repeat_source":
        artifact["sources"].append({**source, "retainedObservations": []})
    elif fault == "wrong_source":
        source["sourceKey"] = "other"
    elif fault == "wrong_transaction":
        observation["transaction"] = "lease"
    elif fault == "wrong_listings_count":
        source["listingsCollected"] += 1
    elif fault == "repeat_alias":
        observation["aliases"].append(alias.copy())
    elif fault == "wrong_alias_provider":
        alias["providerId"] = "unexpected"
    elif fault == "wrong_prior_provider":
        row[_MARKER] = "unexpected"
    elif fault == "wrong_observed_time":
        observation["inventoryObservedAt"] = "2026-12-16T02:59:00.000Z"
    elif fault == "wrong_provider_clock":
        prior["modifiedOn"] = current["modifiedOn"]
    elif fault == "wrong_generation":
        row["freshnessProvenance"]["generationId"] = "stale"
    elif fault == "bad_retention":
        row["newmarkNimRawRetention"]["status"] = "omitted"
    elif fault in ("competing_provider", "competing_listing", "competing_url"):
        artifact["listings"].append(
            {
                "sourceKey": "newmark",
                "transactionMode": "sale",
                "id": "example" if fault == "competing_listing" else "another",
                "url": _URL + "/"
                if fault == "competing_url"
                else "https://www.nmrk.com/properties/another",
                "rawNewmarkNimRecord": {
                    "id": "prior-id" if fault == "competing_provider" else "unrelated"
                },
            }
        )
        source["listingsCollected"] += 1
    elif fault == "held_provider":
        source["retainedObservations"].append(
            {
                "schema": "newmark-nim-held-identity-v1",
                "transaction": "sale",
                "heldRecords": [{"providerId": "prior-id"}],
            }
        )
    elif fault == "missing_document":
        del prior["secureDocumentsUrl"]
    elif fault == "unsafe_document":
        prior["secureDocumentsUrl"] = current["secureDocumentsUrl"] = (
            _DOCUMENT + "#private"
        )
    elif fault == "different_document":
        prior["secureDocumentsUrl"] = _DOCUMENT.replace("/42?", "/43?")
    elif fault == "different_terms":
        prior["priceSummary"] = "$300,000"
    elif fault == "boolean_instead_of_number":
        prior["status"], current["status"] = True, 1
    else:
        prior["externalWebsiteUrl"] += "/"
    with pytest.raises(
        ValueError, match="^Newmark mirror evidence is incomplete or inconsistent$"
    ):
        validate_mirrors(artifact)
