"""Pure stable-card verifier coverage, without transport or database activity."""

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from daum.stable_inventory import stable_members

START = datetime(2026, 12, 16, tzinfo=UTC)
OBSERVED = START + timedelta(minutes=1)
BASE = "https://daumcommercial.com/property-search/"


def url(index):
    return f"https://daumcommercial.com/property/Synthetic-{index}/"


def card(index):
    return {
        "url": url(index),
        "title": f"Synthetic {index}",
        "tenure": "sale",
        "tenureText": "Sale",
        "city": "Phoenix",
        "state": "AZ",
        "postalCode": "85001",
        "sizeText": "12,500 SF",
        "spaceCount": None,
        "assetType": None,
        "salePriceText": "$3,250,000",
        "leaseRateText": None,
        "brokerNames": [],
        "imageUrl": None,
        "latitude": 33,
        "longitude": -112,
    }


def bind(page):
    page["members"] = [
        [row["url"], row["tenure"], row["tenureText"]] for row in page["inventory"]
    ]


@pytest.fixture
def proof():
    passes = []
    for index in range(1, 4):
        cards = [card(item) for item in range(182)]
        cards[90] = card(0)  # Only a cross-page duplicate can reach fallback.
        pages = []
        for number in range(1, 4):
            page = {
                "page": number,
                "endpoint": BASE if number == 1 else BASE + f"page/{number}/",
                "method": "POST",
                "observedAt": (
                    START + timedelta(seconds=index * 3 + number)
                ).isoformat(),
                "responseTextSha256": f"{index * 3 + number:064x}",
                "reportedTotal": 182,
                "reportedPages": 3,
                "inventory": cards[(number - 1) * 90 : number * 90],
            }
            bind(page)
            pages.append(page)
        passes.append({"index": index, "total": 182, "pages": pages})
    return {
        "total": 182,
        "passes": passes,
        "stableInventory": {
            "schema": "daum-stable-cards-v1",
            "wholeSourceCoverage": False,
            "excludedUrls": [url(0)],
        },
    }


def test_rederives_exact_once_per_pass_intersection_without_mutating(proof):
    before = copy.deepcopy(proof)
    members = stable_members(proof, START, OBSERVED)
    assert members == {
        url(index): ("sale", "Sale") for index in range(1, 182) if index != 90
    }
    assert proof == before


def test_card_order_may_shift_but_any_field_drift_excludes_that_url(proof):
    page = proof["passes"][1]["pages"][0]
    page["inventory"].reverse()
    changed = next(row for row in page["inventory"] if row["url"] == url(1))
    changed["brokerNames"] = ["Publisher broker"]
    bind(page)
    proof["stableInventory"]["excludedUrls"] = sorted([url(0), url(1)])
    members = stable_members(proof, START, OBSERVED)
    assert len(members) == 179
    assert url(1) not in members and url(2) in members


def test_url_missing_from_one_pass_and_its_duplicate_are_both_excluded(proof):
    page = proof["passes"][1]["pages"][1]
    page["inventory"][0] = card(1)
    bind(page)
    proof["stableInventory"]["excludedUrls"] = sorted([url(0), url(1)])
    members = stable_members(proof, START, OBSERVED)
    assert len(members) == 179
    assert url(0) not in members and url(1) not in members


@pytest.mark.parametrize(
    "fault",
    [
        "marker_missing",
        "marker_schema",
        "whole_source",
        "marker_extra",
        "excluded_missing",
        "excluded_extra",
        "excluded_duplicate",
        "not_three",
        "not_consecutive",
        "pass_extra",
        "pass_total",
        "advertised_bool",
        "page_missing",
        "page_order",
        "endpoint",
        "method",
        "hash",
        "clock_early",
        "clock_late",
        "clock_order",
        "reported_total",
        "reported_pages",
        "omitted_inventory",
        "omitted_members",
        "page_extra",
        "short_page",
        "same_page_duplicate",
        "clean_pass",
        "wrong_member",
        "card_missing",
        "card_extra",
        "empty_title",
        "bool_number",
        "nonfinite",
        "overflow",
        "malformed_brokers",
        "bad_url_on_excluded",
        "unrecognized_tenure",
        "unmarked_drift",
        "too_few_candidates",
    ],
)
def test_refuses_incomplete_or_inconsistent_original_evidence(proof, fault):
    marker = proof["stableInventory"]
    snapshot = proof["passes"][1]
    page = snapshot["pages"][0]
    row = page["inventory"][1]
    before = copy.deepcopy(proof)
    if fault == "marker_missing":
        del proof["stableInventory"]
    elif fault == "marker_schema":
        marker["schema"] = "unknown"
    elif fault == "whole_source":
        marker["wholeSourceCoverage"] = 0
    elif fault == "marker_extra":
        marker["omitted"] = False
    elif fault == "excluded_missing":
        marker["excludedUrls"] = []
    elif fault == "excluded_extra":
        marker["excludedUrls"].append(url(1))
    elif fault == "excluded_duplicate":
        marker["excludedUrls"] *= 2
    elif fault == "not_three":
        proof["passes"].pop()
    elif fault == "not_consecutive":
        snapshot["index"] = 4
    elif fault == "pass_extra":
        snapshot["omittedPages"] = 0
    elif fault == "pass_total":
        snapshot["total"] += 1
    elif fault == "advertised_bool":
        proof["total"] = True
    elif fault == "page_missing":
        snapshot["pages"].pop()
    elif fault == "page_order":
        snapshot["pages"].reverse()
    elif fault == "endpoint":
        page["endpoint"] += "?page=1"
    elif fault == "method":
        page["method"] = "GET"
    elif fault == "hash":
        page["responseTextSha256"] = "unbound"
    elif fault.startswith("clock_"):
        delta = {"clock_early": -1, "clock_late": 61, "clock_order": 1}[fault]
        page["observedAt"] = (START + timedelta(seconds=delta)).isoformat()
    elif fault == "reported_total":
        page["reportedTotal"] += 1
    elif fault == "reported_pages":
        page["reportedPages"] += 1
    elif fault in {"omitted_inventory", "omitted_members"}:
        name = fault.removeprefix("omitted_")
        page["omitted" + name.title()] = len(page.pop(name))
    elif fault == "page_extra":
        page["omittedInventory"] = 0
    elif fault == "short_page":
        page["inventory"].pop()
        bind(page)
    elif fault == "same_page_duplicate":
        page["inventory"][1] = copy.deepcopy(page["inventory"][0])
        bind(page)
    elif fault == "clean_pass":
        snapshot["pages"][1]["inventory"][0] = card(90)
        bind(snapshot["pages"][1])
    elif fault == "wrong_member":
        page["members"][1][2] = "Lease"
    elif fault == "card_missing":
        del row["imageUrl"]
    elif fault == "card_extra":
        row["invented"] = None
    elif fault == "empty_title":
        row["title"] = " \t"
    elif fault == "bool_number":
        row["latitude"] = True
    elif fault == "nonfinite":
        row["latitude"] = float("inf")
    elif fault == "overflow":
        row["latitude"] = 10**400
    elif fault == "malformed_brokers":
        row["brokerNames"] = [None]
    elif fault == "bad_url_on_excluded":
        page["inventory"][0]["url"] += "?secret=value"
        bind(page)
    elif fault == "unrecognized_tenure":
        row["tenureText"] = "Unrecognized transaction"
        bind(page)
    elif fault == "unmarked_drift":
        row["title"] += " changed"
    else:
        for item in page["inventory"]:
            item["title"] += " changed"
        marker["excludedUrls"] = sorted(url(index) for index in range(90))
    assert json.dumps(proof) != json.dumps(before)
    with pytest.raises(ValueError):
        stable_members(proof, START, OBSERVED)
