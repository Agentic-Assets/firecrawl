"""Offline evidence projection from the observed JLL corporate template envelope."""

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import cre_jll_region_observation as observe


def card(native, slug, state="OH"):
    return {
        "_id": f"OLM-Property-{native}-en-us-United States",
        "_source": {
            "dataSource": "OLM",
            "country": "United States",
            "addressStateProvince": state,
            "pageUrl": f"https://property.jll.com/listings/{slug}",
            "addressStreet": "123 Main Street",
            "tenureTypes": ["rent"],
            "contactEmail": "unprojected@example.invalid",
        },
    }


def capture(*rows, offset=0):
    return {
        "method": "POST",
        "url": observe.ENDPOINT,
        "status": 200,
        "headers": {"ignore": "PRIVATE_FIXTURE"},
        "postData": {
            "id": observe.TEMPLATE,
            "params": {
                "countries": ["United States"],
                "language": "en-US",
                "geography": ["Columbus"],
                "locations": ["Columbus"],
                "size": 4,
                "from": offset,
            },
        },
        "responseBody": {
            "timed_out": False,
            "hits": {"total": {"relation": "eq", "value": 33}, "hits": rows},
        },
    }


def test_corporate_projection_keeps_scoped_peers_and_explicit_holds():
    off_market = card(102, "main-ms", "MS")
    investor = card(103, "investor")
    investor["_source"].update(
        dataSource="Investor", pageUrl="https://invest.jll.com/us/en/listings/office/p"
    )
    pages = [
        capture(card(101, "conflicted"), off_market, investor),
        capture(card(101, "other-alias"), card(104, "clean"), offset=4),
    ]
    data = observe.project(
        [json.dumps(page).encode() for page in pages], "Columbus", "OH"
    )
    assert data["runMeta"]["evidenceOnly"] is True
    assert data["listings"] == []
    (receipt,) = data["sources"][0]["retainedObservations"]
    assert receipt["coverage"] == "regional_sample_only"
    assert [page["offset"] for page in receipt["pages"]] == [0, 4]
    assert [row["holdReasons"] for row in receipt["cardOccurrences"]] == [
        ["conflicting_index_identity"],
        ["outside_requested_state"],
        ["unsupported_card"],
        ["conflicting_index_identity"],
        [],
    ]
    assert [row.get("nativeId") for row in receipt["cardOccurrences"]] == [
        "101",
        "102",
        None,
        "101",
        "104",
    ]
    assert [
        (item["capture"], item["position"]) for item in receipt["heldOccurrences"]
    ] == [
        (1, 0),
        (1, 1),
        (1, 2),
        (2, 0),
    ]
    assert "PRIVATE_FIXTURE" not in json.dumps(data)
    assert "unprojected" not in json.dumps(data)


def test_corporate_projection_refuses_wrong_template_region_and_denial():
    wrong_template = capture(card(100, "some-building"))
    wrong_template["postData"]["id"] = "another_template"
    denied = capture(card(100, "some-building"))
    denied["status"] = 403
    for page, market in [
        (wrong_template, "Columbus"),
        (denied, "Columbus"),
        (capture(card(100, "some-building")), "Richmond"),
    ]:
        with pytest.raises(ValueError):
            observe.project([json.dumps(page).encode()], market, "OH")


def test_cli_creates_private_evidence_and_refuses_overwrite(tmp_path):
    source = tmp_path / "capture.json"
    source.write_text(json.dumps(capture(card(100, "some-building"))))
    output = tmp_path / "review.json"
    argv = [
        sys.executable,
        str(Path(observe.__file__)),
        "--market",
        "Columbus",
        "--state",
        "OH",
        "--out",
        str(output),
        str(source),
    ]
    assert subprocess.run(argv, capture_output=True, check=False).returncode == 0
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    initial = output.read_bytes()
    assert subprocess.run(argv, capture_output=True, check=False).returncode != 0
    assert output.read_bytes() == initial
