"""Offline decisions and measurements. No providers or DB."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from tests.replay_detail_refresh import AGE, ROTATION, reason, replay


def artifact(tmp_path, hour, *, truncated=False, omit=False):
    start = datetime(2026, 1, 1, hour, tzinfo=UTC)
    observed = (start + timedelta(seconds=1)).isoformat()
    ids = ["a", "b", "c", "d", "e", "f", "g", "h"] if not omit else ["a"]
    listings = []
    for key in ids:
        url = f"https://example.invalid/{key}"
        listings.append(
            {
                "sourceKey": "cbre",
                "id": key,
                "url": url,
                "canonicalUrl": url,
                "brokerIds": [0] if key == "d" else [],
                "transactionMode": "sale",
                "transactionType": "Sale",
                "inventoryObservedAt": observed,
                "detailObservedAt": observed,
                "freshnessProvenance": {
                    "method": "cbre_listings_api",
                    "cacheDisposition": "live",
                    "detailScope": "authoritative_inventory_feed",
                    "identityMethod": "Common.PrimaryKey",
                    "generationId": str(hour),
                    "sourceRevision": "unchanged",
                },
            }
        )
    if hour == 1 and not omit:
        listings[0]["salePriceUsd"] = 12345
        listings[1]["leaseRateMin"] = 20
        listings[2]["availableSf"] = 50
        listings[4]["documents"] = [{"title": "New", "url": "https://example.invalid/doc.pdf"}]
        listings[5]["url"] += "/alias"
        listings[6]["detailError"] = "retry"
    data = {
        "runMeta": {
            "startedAt": start.isoformat(),
            "finishedAt": (start + timedelta(minutes=3)).isoformat(),
            "mode": "full",
            "maxItemsPerSource": None,
            "pageCap": 0,
            "transactions": ["sale", "lease"],
            "freshness": {"generationId": str(hour)},
        },
        "sources": [
            {
                "sourceKey": "cbre",
                "transaction": t,
                "supported": True,
                "truncated": truncated,
                "listingsCollected": n,
                "totalAvailableOnSource": n,
            }
            for t, n in (("sale", len(ids)), ("lease", 0))
        ],
        "brokers": [{"name": "Broker", "phone": "555-0101" if hour == 1 else "555-0102"}],
        "listings": listings,
    }
    path = tmp_path / f"{hour}.json"
    path.write_text(json.dumps(data))
    return path


def test_same_url_and_revision_miss_every_material_group(tmp_path):
    paths = [artifact(tmp_path, h) for h in range(3)]
    first, changed, following = replay(paths, "cbre")
    assert first["actions"] == {"first": 8}
    assert changed["actions"]["identity_change"] == 1
    assert following["actions"]["retry"] == 1
    assert changed["comparable_observations"] == 6
    assert following["comparable_observations"] == 6
    assert changed["missed_fields"] == {}
    assert changed["candidate_observations"] == changed["full_observations"] == 8
    assert {"sale_price_usd", "lease_rate_min", "contacts", "available_sf", "documents"} <= changed[
        "url_only_missed_fields"
    ].keys()
    assert changed["revision_only_missed_fields"] == changed["url_only_missed_fields"]
    with pytest.raises(ValueError, match="unordered"):
        replay(paths[::-1], "cbre")
    with pytest.raises(ValueError, match="outside"):
        replay(paths, "jll")


@pytest.mark.parametrize("partial", [True, False])
def test_only_a_complete_comparison_can_identify_returning_work(tmp_path, partial):
    paths = [
        artifact(tmp_path, 0),
        artifact(tmp_path, 1, omit=True, truncated=partial),
        artifact(tmp_path, 2),
    ]
    _, middle, end = replay(paths, "cbre")
    assert end["actions"].get("returning", 0) == (0 if partial else 7)
    if partial:
        assert middle["decision"] == "full"
        assert "reuse" not in middle["actions"]


def test_rotation_age_and_missing_proof_always_force_a_full_projection():
    now = datetime.now(UTC)
    card = {"identity": "canonical", "signal": "same"}

    def action(cycle=0, **overrides):
        old = {**card, "seen": now, **overrides}
        return reason(("id", "sale"), old, card, now, cycle, complete=True)

    assert [action(i) for i in range(ROTATION)].count("audit") == 1
    assert action(seen=now - AGE) == "overdue"
    assert action(seen=None) == "unproven"
    assert action(seen=now + timedelta(seconds=1)) == "overdue"


@pytest.mark.parametrize(
    "meta",
    [
        {"maxItemsPerSource": 8},
        {"evidenceOnly": True},
        {"transactions": ["sale"]},
        {"mode": "monitor"},
    ],
)
def test_monitor_or_sample_cannot_establish_a_detail_change(tmp_path, meta):
    paths = [artifact(tmp_path, h) for h in range(3)]
    data = json.loads(paths[1].read_bytes())
    data["runMeta"].update(meta)
    paths[1].write_text(json.dumps(data))
    _, sample, following = replay(paths, "cbre")
    assert "reuse" not in sample["actions"]
    for run in (sample, following):
        assert run["url_only_missed_fields"] is run["revision_only_missed_fields"] is None


def test_page_cap_requires_provider_totals_and_never_proves_absence(tmp_path):
    paths = [artifact(tmp_path, 0), artifact(tmp_path, 1, omit=True), artifact(tmp_path, 2)]
    data = json.loads(paths[1].read_bytes())
    data["runMeta"]["pageCap"] = 400
    paths[1].write_text(json.dumps(data))
    _, capped, following = replay(paths, "cbre")
    assert capped["complete_receipts"] and not capped["uncapped_receipts"]
    assert "returning" not in following["actions"]
    data["sources"][0]["totalAvailableOnSource"] += 1
    paths[1].write_text(json.dumps(data))
    assert not replay(paths, "cbre")[1]["complete_receipts"]
