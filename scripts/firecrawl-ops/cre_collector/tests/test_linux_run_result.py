"""Linux terminal results must be bound to the exact launcher and its child."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import test_linux_notification_binding as fixtures
import test_notification_summary as support

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "linux"))
import cre_run_result as report

evidence = support.evidence
binding = fixtures.binding
UNIT = "cre-series-test.service"
AUDIT = "20261015T172000Z-" + "a" * 32 + ".json"


@pytest.fixture
def record(evidence, binding, monkeypatch):
    root = report.proof.COLLECTOR
    monkeypatch.setattr(report, "COLLECTOR", root)
    monkeypatch.setenv("MONITOR_INVOCATION_ID", "b" * 32)
    monkeypatch.setenv("MONITOR_UNIT", UNIT)
    monkeypatch.setenv("MONITOR_SERVICE_RESULT", "success")
    directory = root / "out/linux-launcher"
    directory.mkdir(mode=0o700)
    path = directory / AUDIT
    data = {
        "schemaVersion": 1,
        "launcher": "linux_checkpoint_series",
        "systemdInvocationId": "b" * 32,
        "status": "returned",
        "dispatch": "returned",
        "wrapperExitCode": 0,
        "dispatchUnixMs": binding["linux_dispatch_ms"],
        "returnedAt": datetime.now(timezone.utc).isoformat(),
        "runnerOwner": binding["linux_owner"],
        "pipeline": True,
        "sources": [support.SOURCE, "cbre"],
        "expectedSha": support.SHA,
        "cloudBlockedOverride": "never print this",
    }
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return path


def test_exact_success(record, evidence):
    setup = support.pipeline_evidence(evidence)
    support.qualify_pipeline_second_source(evidence, setup)
    for filename in [None, AUDIT]:
        message = report.message(UNIT, filename)
        assert "2 of 2" in message["text"] and "Complete" in message["text"]
        if filename:
            assert "Manual review" in message["text"] and UNIT not in message["text"]
            assert "Oct 15 17:20 UTC" in message["text"]
        assert "CBRE" in message["text"] and "never print" not in str(message)


def test_good_peer_survives_failure(record, evidence, monkeypatch):
    support.pipeline_evidence(evidence)
    monkeypatch.setenv("MONITOR_SERVICE_RESULT", "exit-code")
    message = report.message(UNIT)
    assert "1 of 2" in message["text"] and "• CBRE  ·  Unverified" in message["text"]
    assert "Complete" not in message["text"]


@pytest.mark.parametrize(
    "damage", ["unit", "invocation", "duplicate", "receipt", "permissions"]
)
def test_no_counts_from_mismatched_evidence(record, evidence, monkeypatch, damage):
    support.pipeline_evidence(evidence)
    if damage == "unit":
        monkeypatch.setenv("MONITOR_UNIT", "different.service")
    elif damage == "invocation":
        monkeypatch.setenv("MONITOR_INVOCATION_ID", "f" * 32)
    elif damage == "duplicate":
        copy = record.with_name(AUDIT.replace("a" * 32, "c" * 32))
        copy.write_bytes(record.read_bytes())
        copy.chmod(0o600)
    elif damage == "permissions":
        record.chmod(0o644)
    else:
        evidence["values"]["control"]["stop_owner"]["pid"] += 1
        evidence["save"]()
    message = report.message(UNIT)
    assert "Unverified" in message["text"] and "CBRE" not in str(message)


def test_refusal_without_raw_diagnostics(record):
    data = json.loads(record.read_text())
    data.update(dispatch="not_attempted", status="local_api_not_ready_no_dispatch")
    record.write_text(json.dumps(data))
    message = report.message(UNIT)
    assert "Did not start" in message["text"] and "Firecrawl" in message["text"]
    assert "never print" not in str(message)


@pytest.mark.parametrize(
    "flags",
    [
        {"whole_source_coverage": False},
        {"baseline_hold_retained": True},
        {"partial": True},
    ],
)
def test_held_inventory_is_never_green(flags):
    result = {
        "per_source_summaries": [
            {"source_key": "savills", "verified_listings": 42, **flags}
        ],
        "failed_source_keys": [],
        "pending_source_keys": [],
        "complete": True,
    }
    card = report._result({"sources": ["savills"]}, result, False, "Cloud")
    assert "partial inventory" in card["text"] and "Complete" not in card["text"]


def test_serial_multi_source_is_explicit(record):
    data = json.loads(record.read_text())
    data["pipeline"] = False
    record.write_text(json.dumps(data))
    assert "individual readback" in report.message(UNIT)["text"]


def test_full_fleet_has_one_bullet_per_feed_in_blocks_and_fallback():
    keys = [f"feed-{i:02}-" + "a" * 65 for i in range(52)]
    result = {
        "per_source_summaries": [
            {"source_key": key, "verified_listings": i, "partial": i == 1}
            for i, key in enumerate(keys[:50])
        ],
        "failed_source_keys": [keys[50]],
        "pending_source_keys": [keys[51]],
        "complete": False,
    }
    card = report._result({"sources": keys}, result, False, "Cloud")
    sections = [b["text"]["text"] for b in card["blocks"] if b["type"] == "section"]
    assert len(sections) > 1 and all(len(body) <= 3000 for body in sections)
    for text in ("\n".join(sections), card["text"]):
        bullets = [line for line in text.splitlines() if line.startswith("• ")]
        assert len(bullets) == 52
        assert all(line.count("•") == 1 for line in bullets)
        assert len({line.split("  ·  ")[0] for line in bullets}) == 52
        assert bullets[0].endswith("Unverified") and bullets[1].endswith("Pending")
        assert bullets[2].endswith("1 listing (partial inventory)")
        assert bullets[3].endswith("0 listings")
