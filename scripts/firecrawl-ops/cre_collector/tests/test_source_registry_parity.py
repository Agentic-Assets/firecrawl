"""No-network guard for the duplicated TypeScript/Python source registries."""

import json
import re
from collections import Counter
from pathlib import Path

import cre_ingest


COLLECTOR = Path(__file__).resolve().parent.parent
RECOVERED_BUILDOUT_SOURCE_KEYS = {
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
}
REGISTERED_BUILDOUT_SOURCE_KEYS = RECOVERED_BUILDOUT_SOURCE_KEYS | {"mcgraw-commercial"}


def _typescript_source_keys():
    text = (COLLECTOR / "types.ts").read_text(encoding="utf-8")
    match = re.search(r"export const SOURCE_KEYS = \[(.*?)\] as const;", text, re.S)
    assert match, "SOURCE_KEYS tuple not found in types.ts"
    return re.findall(r'"([a-z0-9-]+)"', match.group(1))


def _registered_buildout_source_keys():
    return [
        row[0]
        for row in json.loads(
            (COLLECTOR / "data/cre-buildout-sources.json").read_text()
        )
    ]


def test_current_inventory_admission_windows_allowlists_match_shared_registry():
    from cre_buildout_current_inventory import definitions

    expected = {"interra-realty", *definitions()}
    for name in ("Invoke-CreGuardedTier.ps1", "Install-CreScheduledTask.ps1"):
        text = (COLLECTOR / "windows" / name).read_text()
        match = re.search(
            r"\[ValidateSet\(([^)]+)\)\]\[string\]\$AdmitCurrentInventorySource", text
        )
        assert match is not None
        # Pyramid and Essex are reviewed singleton one-shot extensions, not scheduler
        # installation or plural-admission rollout.
        allowed = (
            expected | {"pyramid-brokerage", "essex-realty", "daum-commercial"}
            if name == "Invoke-CreGuardedTier.ps1"
            else expected
        )
        assert set(re.findall(r"'([^']+)'", match[1])) == allowed


def test_buildout_partition_sources_match_registered_observation_sources():
    from source_fields.buildout import observation_sources
    from source_fields.buildout_partition_policy import PILOT_SOURCES

    text = (COLLECTOR / "windows" / "Invoke-CreGuardedTier.ps1").read_text()
    match = re.search(
        r"function Test-CreBuildoutIdentitySource\s*\{[^{}]*?return @\((.*?)\)\s+-ccontains",
        text,
        re.S,
    )
    assert match is not None
    assert set(re.findall(r"'([a-z0-9-]+)'", match[1])) == PILOT_SOURCES == observation_sources()


def _collector_switch_source_keys():
    text = (COLLECTOR / "collect.ts").read_text(encoding="utf-8")
    return set(re.findall(r'case "([a-z0-9-]+)":', text))


def _seeded_brokerage_slugs():
    text = (COLLECTOR.parent / "sql" / "001_cre_brokerages.sql").read_text(
        encoding="utf-8"
    )
    return set(re.findall(r"^\('[^']*(?:''[^']*)*', '([a-z0-9-]+)',", text, re.M))


def _seeded_brokerage_slug_counts():
    text = (COLLECTOR.parent / "sql" / "001_cre_brokerages.sql").read_text(
        encoding="utf-8"
    )
    return Counter(re.findall(r"^\('[^']*(?:''[^']*)*', '([a-z0-9-]+)',", text, re.M))


def test_typescript_and_ingest_source_registries_are_exactly_equal():
    ts_keys = _typescript_source_keys()
    py_keys = list(cre_ingest.SOURCE_TO_BROKERAGE)
    assert ts_keys == py_keys, (
        "Source registry drift: update types.ts and cre_ingest.SOURCE_TO_BROKERAGE together. "
        f"TypeScript={ts_keys}; Python={py_keys}"
    )
    assert len(ts_keys) == 52


def test_buildout_sources_are_known_to_the_canonical_registry():
    assert cre_ingest.BUILDOUT_SOURCE_KEYS <= set(_typescript_source_keys())


def test_every_source_has_exactly_one_collection_route():
    core_feeds = json.loads(
        (COLLECTOR / "data/cre-buildout-core-feeds.json").read_text()
    )
    # Franklin's pair of transaction-specific feeds routes through its own adapter.
    default_feeds = set(_registered_buildout_source_keys()) | {
        source for source, _, _, _, _, feed in core_feeds if source == feed
    }
    adapter_keys = _collector_switch_source_keys()
    assert adapter_keys.isdisjoint(default_feeds)
    assert "franklin-street" in adapter_keys
    assert set(_typescript_source_keys()) == adapter_keys | default_feeds


def test_registered_buildout_registry_keeps_the_historical_firms_and_adds_mcgraw():
    registered = _registered_buildout_source_keys()
    assert len(registered) == len(REGISTERED_BUILDOUT_SOURCE_KEYS)
    assert set(registered) == REGISTERED_BUILDOUT_SOURCE_KEYS


def test_registered_buildout_sources_share_strict_ingest_and_seed_contracts():
    assert cre_ingest.BUILDOUT_SOURCE_KEYS == REGISTERED_BUILDOUT_SOURCE_KEYS | {
        "svn",
        "lee-associates",
        "franklin-street",
    }
    assert REGISTERED_BUILDOUT_SOURCE_KEYS <= cre_ingest.STRICT_FRESHNESS_SOURCE_KEYS
    assert REGISTERED_BUILDOUT_SOURCE_KEYS <= (
        cre_ingest.CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS
    )
    assert REGISTERED_BUILDOUT_SOURCE_KEYS <= _seeded_brokerage_slugs()


def test_source_freshness_and_lifecycle_classes_are_exact():
    all_sources = set(cre_ingest.SOURCE_TO_BROKERAGE)
    assert cre_ingest.STRICT_FRESHNESS_SOURCE_KEYS == all_sources - {
        "avison-young",
    }
    assert cre_ingest.AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS == (
        cre_ingest.BUILDOUT_SOURCE_KEYS
        | {
            "cbre",
            "cbre-dealflow",
            "cushman-wakefield",
            "srs",
            "hanley",
            "kidder-mathews",
            "newmark",
            "interra-realty",
        }
    )
    assert cre_ingest.CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS == (
        cre_ingest.AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS - {"cbre"}
    )
    assert set(cre_ingest.STATUS_SOURCE_PATHS) == all_sources


def test_every_brokerage_mapping_has_one_sql_seed():
    expected_slugs = {slug for slug, _prefix in cre_ingest.SOURCE_TO_BROKERAGE.values()}
    counts = _seeded_brokerage_slug_counts()
    assert set(counts) == expected_slugs
    assert set(counts.values()) == {1}
