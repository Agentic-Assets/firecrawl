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
        assert bullets[2].endswith("1 total  ·  1 unknown  ·  partial inventory")
        assert bullets[3].endswith("0 total")


def test_thread_splits_once_and_preserves_notes_only_where_available():
    audit = {
        "sources": ["cbre", "jll", "savills", "srs"],
        "startupAdmission": {"elapsedMilliseconds": 2450},
    }
    result = {
        "per_source_summaries": [
            {
                "source_key": "cbre",
                "verified_listings": 20,
                "transaction_breakdown": {"sale": 16, "lease": 7, "both": 3},
                "transaction_breakdown_status": {"status": "verified"},
            },
            {
                "source_key": "savills",
                "verified_listings": 5,
                "partial": True,
                "held_count": 2,
                "receipt_warnings": ["private data"],
            },
        ],
        "failed_source_keys": ["jll"],
        "unverifiable_source_keys": ["jll"],
        "pending_source_keys": ["srs"],
        "complete": False,
    }
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    parent, issues, healthy, metrics = (card["text"] for card in cards)
    assert "25 verified brokerage listings" in parent and "CBRE" not in parent
    assert "13 sale only  ·  4 lease only  ·  3 both  ·  5 unknown" in parent
    assert "JLL Main  ·  Unverified (incomplete evidence)" in issues
    assert issues.count("• ") == 3 and "2 held for review" in issues
    assert "CBRE  ·  20 total  ·  13 sale only  ·  4 lease only  ·  3 both" in healthy
    assert "Startup checks" in metrics and "private data" not in str(cards)


@pytest.mark.parametrize(
    "values,expected",
    [
        ((2, 4, 1), (1, 3, 1, 1)),
        ((9, 1, 1), (0, 0, 0, 6)),
        ((4, 4, 1), (0, 0, 0, 6)),
        ((True, 4, 1), (0, 0, 0, 6)),
        ((6, 6, 6), (0, 0, 6, 0)),
    ],
)
def test_transaction_partition(values, expected):
    row = {
        "verified_listings": 6,
        "transaction_breakdown_status": {"status": "verified"},
        "transaction_breakdown": dict(
            zip(("sale", "lease", "both"), values, strict=True)
        ),
    }
    assert report._types(row) == expected
    row["transaction_breakdown_status"]["status"] = "unavailable"
    assert report._types(row) == (0, 0, 0, 6)


def test_chart_uses_exact_verified_rows_and_keeps_warning_in_parent(record, evidence, monkeypatch):
    support.pipeline_evidence(evidence)
    monkeypatch.setenv("MONITOR_SERVICE_RESULT", "exit-code")

    def render(rows, *, caption):
        assert "UTC" in caption and UNIT in caption
        by_key = {row.key: row for row in rows}
        assert by_key["cbre"].counts is None
        assert sum(by_key[support.SOURCE].counts) > 0
        assert by_key["jll"].state == "Not selected"
        return b"synthetic-png"

    monkeypatch.setattr(report, "render_png", render)
    notification = report.message(UNIT, chart=True)
    assert notification.png == b"synthetic-png"
    assert "Needs attention" in notification.cards[0]["text"]
    assert any("• CBRE  ·  Unverified" in card["text"] for card in notification.cards[1:])
    assert "JLL Main" in notification.cards[-1]["text"]


def test_chart_unavailable_preserves_verified_text(record, evidence, monkeypatch):
    setup = support.pipeline_evidence(evidence)
    support.qualify_pipeline_second_source(evidence, setup)

    def unavailable(*args, **kwargs):
        raise report.ChartError("private runtime error")

    monkeypatch.setattr(report, "render_png", unavailable)
    assert report.message(UNIT, chart=True) == report.message(UNIT, threaded=True)


def test_unverified_result_skips_renderer(record, evidence, monkeypatch):
    support.pipeline_evidence(evidence)
    monkeypatch.setenv("MONITOR_UNIT", "different.service")
    monkeypatch.setattr(report, "render_png", lambda *a, **kw: pytest.fail("rendered unverified evidence"))
    assert "Unverified" in report.message(UNIT, chart=True)["text"]


def test_trial_snapshot_preserves_verified_totals_and_shows_failed_check():
    rows = [
        {"source_key": key, "verified_listings": total,
         "transaction_breakdown_status": {"status": "verified"},
         "transaction_breakdown": {"sale": sale, "lease": lease, "both": both}}
        for key, total, sale, lease, both in [
            ("cbre", 50607, 19029, 34903, 3325), ("savills", 8726, 4338, 4812, 650)
        ]
    ]
    result = {"per_source_summaries": rows, "failed_source_keys": ["matthews"],
              "unverifiable_source_keys": ["matthews"], "pending_source_keys": [], "complete": False}
    audit = {"sources": ["cbre", "savills", "matthews"], "wrapperExitCode": 1}
    cards = report._result(audit, result, True, "Synthetic trial", threaded=True)
    assert "59,333 verified" in cards[0]["text"]
    assert "19,392 sale only  ·  35,740 lease only  ·  3,975 both  ·  226 unknown" in cards[0]["text"]
    assert "Matthews  ·  Unverified" in cards[1]["text"]
    rows.append({"source_key": "matthews", "verified_listings": 0, "partial": True,
                 "measurement": "existing_parents_fields_filled", "candidate_count": 4820, "held_count": 4820,
                 "source_held_count": 7})
    result.update(failed_source_keys=[], unverifiable_source_keys=[])
    cards = report._result(audit, result, False, "Reconciled trial", threaded=True)
    assert "59,333 verified" in cards[0]["text"] and "Needs attention" in cards[0]["text"]
    assert "0 updated, 0 unchanged, 4,820 held for review" in cards[1]["text"]
    assert "7 source observations held before staging" in cards[1]["text"]
    rows[-1]["verified_listings"] = 12
    audit["wrapperExitCode"] = 0
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    assert "Finished with partial coverage" in cards[0]["text"]
    assert "Needs attention" not in cards[0]["text"]
    assert "retrying" not in str(cards)
    assert "Needs attention" in report._result(audit, result, True, "Cloud")["text"]


def _matthews_row(updated, held, candidates=4873):
    return {"source_key": "matthews", "verified_listings": updated, "partial": True,
            "measurement": "existing_parents_fields_filled", "candidate_count": candidates,
            "held_count": held, "source_held_count": 2}


def test_fields_fill_feed_with_everything_current_is_not_an_alert():
    # Dec 21 and 22: Matthews 0 updated, 2,834 unchanged, 2,039 held. Every other feed
    # verified rows and the run exited 0, yet the title said "Needs attention".
    rows = [{"source_key": "savills", "verified_listings": 26, "partial": True},
            _matthews_row(updated=0, held=2039)]
    result = {"per_source_summaries": rows, "failed_source_keys": [],
              "pending_source_keys": [], "complete": False}
    audit = {"sources": ["savills", "matthews"], "wrapperExitCode": 0}
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    assert "Finished with partial coverage" in cards[0]["text"]
    assert "Needs attention" not in str(cards)
    assert "0 updated, 2,834 unchanged, 2,039 held for review" in cards[1]["text"]


def test_fields_fill_feed_that_held_everything_still_needs_attention():
    rows = [{"source_key": "savills", "verified_listings": 26, "partial": True},
            _matthews_row(updated=0, held=4873)]
    result = {"per_source_summaries": rows, "failed_source_keys": [],
              "pending_source_keys": [], "complete": False}
    audit = {"sources": ["savills", "matthews"], "wrapperExitCode": 0}
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    assert "Needs attention" in cards[0]["text"]


def test_rejected_feed_names_its_state_and_reason_without_links():
    rows = [{"source_key": "savills", "verified_listings": 26}]
    result = {"per_source_summaries": rows, "failed_source_keys": ["nai-global"],
              "pending_source_keys": [], "complete": False,
              "failed_reasons": {"nai-global": report.failure_reason(
                  "artifact_rejected",
                  "runMeta.mode <bad> see https://example.com/x?y=1\n\tdetail")}}
    audit = {"sources": ["savills", "nai-global"], "wrapperExitCode": 1}
    cards = report._result(audit, result, True, "Cloud", threaded=True)
    line = cards[1]["text"]
    assert "NAI Global  ·  Unverified  ·  artifact rejected: runMeta.mode bad see detail" in line
    assert "http" not in line and "<" not in line


@pytest.mark.parametrize("state, error, expected", [
    ("collect_failed", None, "collect failed"),
    ("Bad State!", "boom", "boom"),
    ("artifact_rejected",
     "nai-global/lease reported an error: NAI Infabode office page timed out after settled cleanup "
     "in office batch 12 at offset 400",
     "artifact rejected: nai-global/lease reported an error: NAI Infabode office page timed out after "
     "settled cleanup in office batch 12 at offset 400"),
    (None, "HTTP 401 Authorization: Bearer made-up api_key=made-up2 token: made-up3 denied", "HTTP 401 denied"),
    (None, "refused Authorization=Basic bWFkZQ== by host", "refused by host"),
    (None, "refused " + "a1" * 20 + " by host", "refused by host"),
    (None, "Unexpected token in JSON", "Unexpected token in JSON"),
    (None, "x" * 500, "x" * 140),
])
def test_failure_reason_is_allowlisted_and_capped(state, error, expected):
    assert report.failure_reason(state, error) == expected


def test_failed_reasons_read_the_latest_run_manifest(tmp_path):
    runs = tmp_path / "runs"
    for name, error in (("2026-12-21T041523Z-aaaa", "old"), ("2026-12-22T030011Z-bbbb", "newest problem")):
        (runs / name).mkdir(parents=True)
        (runs / name / "manifest.json").write_text(json.dumps({"sources": {
            "nai-global": {"state": "artifact_rejected", "attempts": [{"error": "first"}, {"error": error}]},
            "savills": {"state": "ingested", "attempts": []}}}))
        (runs / name / "manifest.json").chmod(0o600)  # the safe reader requires private evidence
    assert report._failed_reasons(tmp_path, ["nai-global"]) == {
        "nai-global": "artifact rejected: newest problem"}
    assert report._failed_reasons(tmp_path, ["unknown-feed"]) == {}
    assert report._failed_reasons(tmp_path / "missing", ["nai-global"]) == {}


def test_partial_feed_shows_why_its_whole_source_artifact_was_refused():
    rows = [{"source_key": "foundry-commercial", "verified_listings": 299, "partial": True, "held_count": 508},
            {"source_key": "savills", "verified_listings": 26, "partial": True, "held_count": 1}]
    result = {"per_source_summaries": rows, "failed_source_keys": [], "pending_source_keys": [],
              "complete": False,
              "partial_reasons": {"foundry-commercial": report.failure_reason(None, "runMeta.mode must be 'full'")}}
    result["partial_reasons"]["savills"] = "same reason"
    audit = {"sources": ["foundry-commercial", "savills"], "wrapperExitCode": 0}
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    assert "whole-source check refused: runMeta.mode must be 'full'" in cards[1]["text"]
    assert "same reason" not in str(cards)  # one held listing is not a structural hold
    result["partial_reasons"] = {}
    cards = report._result(audit, result, False, "Cloud", threaded=True)
    assert "whole-source check" not in str(cards)


def test_partial_reasons_keep_the_error_but_not_the_state(tmp_path):
    run = tmp_path / "runs" / "2026-12-22T030011Z-bbbb"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"sources": {
        "foundry-commercial": {"state": "ingested", "attempts": [{"error": "artifact too small"}]},
        "savills": {"state": "ingested", "attempts": [{}]}}}))
    (run / "manifest.json").chmod(0o600)
    assert report._failed_reasons(tmp_path, ["foundry-commercial", "savills"], error_only=True) == {
        "foundry-commercial": "artifact too small"}
