"""Offline checks for the terminal sample runner."""

import json
import subprocess
from pathlib import Path

import pytest

import cre_sample as sample
from reporting.fleet_watch import Feed, read_summary, render


def artifact(key):
    return {
        "runMeta": {"evidenceOnly": True, "evidencePurpose": "local_feed_sample"},
        "sources": [{"sourceKey": key}],
        "listings": [{"id": "A"}],
    }


def test_rerun_replaces_selected_feeds_and_preserves_earlier_results(
    tmp_path, monkeypatch, capsys
):
    def fake_feed(key, folder, cap):
        assert cap == 6
        rows = read_summary(tmp_path)
        assert any(row.key == key and row.state == "Running" for row in rows)
        return Feed(key, "Check" if key == "jll" else "Sample", 1, 2, "Local")

    monkeypatch.setattr(sample, "run_feed", fake_feed)
    first = tmp_path / "one"
    second = tmp_path / "two"
    args = ["--board", str(tmp_path), "--out"]
    assert sample.main([*args, str(first), "jll", "cbre"]) == 1
    assert sample.main([*args, str(second), "cbre", "cbre"]) == 0
    watch = (
        capsys.readouterr()
        .out.split("Watch with (from repository root): ")[-1]
        .splitlines()[0]
    )
    assert str(tmp_path.resolve()) in watch
    assert str(sample.ROOT) not in watch
    assert "cre-watch.command" in watch or "fleet_watch.py" in watch
    board = read_summary(tmp_path)
    assert [(r.key, r.earlier) for r in board] == [("cbre", False), ("jll", True)]
    lines = "\n".join(line for line, _ in render(board, 100)[0])
    assert "1/1 checked" in lines and "* JLL Main" in lines and "1 earlier" in lines
    assert len(read_summary(first)) == 2
    assert len(read_summary(second)) == 1
    with pytest.raises(SystemExit):
        sample.main([*args, str(first), "cbre"])


def test_bad_source_cannot_start_or_reuse_a_run(tmp_path):
    for args in ([], ["../other"], ["--all", "svn"], ["--max-items", "0", "svn"]):
        with pytest.raises(SystemExit):
            sample.main(["--board", str(tmp_path), *args])
    assert not list(tmp_path.iterdir())


def test_failures_do_not_stop_peers_or_forward_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "private-test-value")

    def fake_run(cmd, **params):
        key = next(
            v.removeprefix("--source=") for v in cmd if v.startswith("--source=")
        )
        output = Path(
            next(v.removeprefix("--out=") for v in cmd if v.startswith("--out="))
        )
        assert "SUPABASE_SERVICE_ROLE_KEY" not in params["env"]
        assert params["env"]["CRE_LOCAL_SAMPLE"] == "1"
        assert params["env"]["HOME"] == str(output.parent)
        if key == "jll":
            raise subprocess.TimeoutExpired(cmd, 10)
        if key == "kidder-mathews":
            params["stdout"].write("inventory HTTP 403 private-test-value")
            return subprocess.CompletedProcess(cmd, 93)
        output.write_text("{" if key == "cbre" else json.dumps(artifact(key)))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(sample, "sample_revision", lambda: "a" * 40)
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert (
        sample.main(["--board", str(tmp_path), "jll", "kidder-mathews", "cbre", "srs"])
        == 1
    )
    rows = {feed.key: feed for feed in read_summary(tmp_path)}
    assert rows["jll"].state == rows["cbre"].state == "Check"
    assert rows["kidder-mathews"].note == "inventory HTTP 403"
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["revision"] == "a" * 40 and summary["max_items"] == 6
    result = next(r for r in summary["feeds"] if r["key"] == "kidder-mathews")
    assert result["stage"] == "inventory" and result["http_status"] == 403
    assert result["exit_code"] == 93 and result["started_utc"]
    assert rows["srs"].state == "Sample"
    assert "private-test-value" not in (tmp_path / "summary.json").read_text()


@pytest.mark.parametrize(
    "case",
    [
        "detailError",
        "jllInvestorHeldObservations",
        "retainedObservations",
        "lease",
        "error",
        "evidence",
    ],
)
def test_partial_peers_are_counted_for_review(tmp_path, case):
    data = artifact("cbre-dealflow")
    if case == "detailError":
        data["listings"][0][case] = "HTTP 500"
    elif case == "evidence":
        data["runMeta"]["evidencePurpose"] = "held"
    elif case == "lease":
        data["sources"][0]["method"] = (
            "Complete current lease acquisition not implemented"
        )
    else:
        data["sources"][0][case] = ["held"]
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(data))
    assert sample.classify("cbre-dealflow", path, 0, tmp_path)[:2] == ("Review", 1)
    assert sample.classify("cbre", path, 0, tmp_path)[0] == "Check"


def test_first_page_never_counts_provider_total(tmp_path):
    data = artifact("svn")
    data["listings"] = []
    page = {
        "samples": [{"id": 1}],
        "heldOccurrences": [],
        "passes": [{"combinedProviderTotal": 99}],
    }
    data["sources"][0]["retainedObservations"] = [page]
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(data))
    assert sample.classify("svn", path, 0, tmp_path)[:2] == ("Sample", 1)
    page["heldOccurrences"].append({"reason": "incomplete"})
    path.write_text(json.dumps(data))
    assert sample.classify("svn", path, 0, tmp_path)[:2] == ("Review", 1)


def test_shared_rate_limit_does_not_block_unrelated_feed(tmp_path, monkeypatch):
    attempted = []

    def fake_feed(key, folder, _cap):
        attempted.append(key)
        if key == "svn":
            folder.mkdir()
            log = folder / "log"
            log.write_text("direct GET 429 (Buildout requested a retry delay)")
            state, count, note = sample.classify(key, folder / "missing", 1, log)
            return Feed(key, state, count, 1, note)
        return Feed(key, "Sample", 1, 1, "Local")

    monkeypatch.setattr(sample, "run_feed", fake_feed)
    assert sample.main(["--board", str(tmp_path), "svn", "lee-associates", "srs"]) == 1
    assert sorted(attempted) == ["srs", "svn"]
    rows = {row.key: row for row in read_summary(tmp_path)}
    assert rows["lee-associates"].note == "Deferred by Buildout rate limit"
    assert rows["srs"].state == "Sample"


@pytest.mark.parametrize(
    "sisters", [("cbre", "cbre-dealflow"), ("cbre-dealflow", "cbre")]
)
def test_independent_feeds_overlap_while_sister_feeds_are_serial(
    tmp_path, monkeypatch, sisters
):
    import threading

    # Two browser-backed, two direct, and one shared-provider job must all
    # start before any is released. Sister feeds cannot race their predecessor.
    together = threading.Barrier(5, timeout=5)
    completed = threading.Event()

    def fake_feed(key, folder, cap):
        if key == sisters[1]:
            assert completed.is_set()
        else:
            together.wait()
            if key == sisters[0]:
                completed.set()
        return Feed(key, "Sample", 1, 1, "Local")

    monkeypatch.setattr(sample, "run_feed", fake_feed)
    keys = [*sisters, "savills", "colliers", "marcus-millichap", "svn"]
    assert sample.main(["--board", str(tmp_path), *keys]) == 0
    assert sorted(row.key for row in read_summary(tmp_path)) == sorted(keys)


def test_staging_link_count_is_separate_from_sample_size(tmp_path):
    data = artifact("newmark")
    data["sources"][0]["retainedObservations"] = [
        {"schema": "newmark-nim-held-identity-v1", "heldCount": 149}
    ]
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(data))
    assert sample.classify("newmark", path, 0, tmp_path) == (
        "Review",
        1,
        "149 staging links held",
    )


def test_inventory_mode_is_opt_in_and_limited_to_known_sources(tmp_path):
    for args in (["--all"], ["jll"], ["--max-items", "1", "newmark"]):
        with pytest.raises(SystemExit):
            sample.main(["--board", str(tmp_path), "--inventory", *args])
    assert not list(tmp_path.iterdir())
    for key in sample.INVENTORY:
        command, out = sample.command(key, tmp_path, None)
        assert out == tmp_path / "inventory.json"
        assert ("collect.ts" in command) == (key == "newmark")


def test_inventory_summary_never_treats_a_union_as_one_clean_pass(tmp_path):
    path = tmp_path / "inventory.json"
    data = artifact("daum-commercial")
    data["runMeta"]["evidencePurpose"] = "inventory_sample"
    data["listings"] = []
    outcome = {
        "distinctUrls": 99,
        "passes": [{"failure": "hold", "repeated": 1, "reportedTotal": 100}],
    }
    data["sources"][0]["retainedObservations"] = [outcome]
    path.write_text(json.dumps(data))
    assert sample.classify("daum-commercial", path, 0, path)[:2] == ("Review", 99)
    outcome["passes"].append({"repeated": 0, "reportedTotal": 100})
    outcome["distinctUrls"] = 100
    path.write_text(json.dumps(data))
    assert sample.classify("daum-commercial", path, 0, path)[:2] == ("Review", 100)


def test_index_summary_distinguishes_partial_inventory_and_legacy_ids(tmp_path):
    path = tmp_path / "inventory.json"
    data = artifact("franklin-street")
    data["runMeta"]["evidencePurpose"] = "inventory_sample"
    data["listings"] = []
    passes = [{"records": [{"id": "sale"}]}, {"failure": "unavailable"}]
    data["sources"][0]["retainedObservations"] = passes
    path.write_text(json.dumps(data))
    assert sample.classify("franklin-street", path, 0, path)[:2] == ("Review", 1)
    passes[1] = {"records": [{"id": "lease"}]}
    path.write_text(json.dumps(data))
    assert sample.classify("franklin-street", path, 0, path)[:2] == ("Sample", 2)
    data["sources"][0]["sourceKey"] = "berger-commercial"
    passes.pop()
    path.write_text(json.dumps(data))
    assert sample.classify("berger-commercial", path, 0, path)[:2] == ("Review", 1)


def test_lyon_detail_observations_count_once_and_do_not_prove_offers(tmp_path):
    data = artifact("lyon-stahl")
    data["listings"] = []
    page = {
        "samples": [],
        "passes": [
            {
                "transaction": tx,
                "sampleCount": 0,
                "filterEvidence": {"detailObservations": [{"lyonStahlPostId": "10"}]},
            }
            for tx in ("sale", "lease")
        ],
        "heldOccurrences": [{"reason": "detail_not_qualified"}],
    }
    data["sources"][0]["retainedObservations"] = [page]
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(data))
    state, count, note = sample.classify("lyon-stahl", path, 0, path)
    assert (state, count) == ("Review", 1)
    assert "0 verified offers" in note


def test_public_candidates_require_explicit_opt_in(tmp_path, monkeypatch):
    def fake_feed(key, folder, cap):
        cmd, output = sample.command(key, folder, cap)
        assert "sources/first-page-sample.ts" in cmd
        assert output.name == "sample.json"
        return Feed(key, "Sample", 6, 1, "Candidate")

    monkeypatch.setattr(sample, "run_feed", fake_feed)
    args = ["--board", str(tmp_path), "tok-commercial"]
    with pytest.raises(SystemExit):
        sample.main(args)
    with pytest.raises(SystemExit):
        sample.main(["--candidates", "--inventory", *args])
    assert not list(tmp_path.iterdir())
    assert sample.main(["--candidates", *args]) == 0
    assert sample.CANDIDATES.isdisjoint(sample.SOURCES)
    assert [row.key for row in read_summary(tmp_path)] == ["tok-commercial"]
    with pytest.raises(SystemExit, match="2"):
        sample.main(["--board", str(tmp_path), "svn"])
    assert [row.key for row in read_summary(tmp_path)] == ["tok-commercial"]


def test_external_output_keeps_run_only_history(tmp_path, monkeypatch):
    board = tmp_path / "board"
    monkeypatch.setattr(
        sample, "run_feed", lambda k, *_: Feed(k, "Sample", 2, 1, "Local")
    )
    for key in ("srs", "jll"):
        assert (
            sample.main(["--board", str(board), "--out", str(tmp_path / key), key]) == 0
        )
    archived = [read_summary(p) for p in board.iterdir() if p.is_dir()]
    assert sorted([r.key for r in run] for run in archived) == [["jll"], ["srs"]]
    assert len(read_summary(board)) == 2


def test_sitemap_events_distinguish_denial_from_recovered_delay(tmp_path):
    log = tmp_path / "log"
    event = {
        "event": "colliers_sitemap_request_failed",
        "stage": "properties",
        "status": 503,
        "retry_ms": 30000,
    }
    retry = json.dumps(event, separators=(",", ":")) + "\n"
    recovered = '{"event":"colliers_sitemap_recovered"}\n'
    log.write_text(retry + recovered)
    stage, status, retries, note = sample.sample_diagnostics(
        log, "colliers-main", "Sample", "1 marked sold"
    )
    assert (stage, status, retries) == ("sitemap properties", 503, 1)
    assert "recovered" in note and "sold" in note
    assert sample.sample_diagnostics(
        log, "colliers-main", "Review", "Listing details failed"
    )[:3] == ("details", None, 1)
    log.write_text(
        retry
        + json.dumps(dict(event, status=403, retry_ms=None), separators=(",", ":"))
        + "\nsecret"
    )
    assert sample.sample_diagnostics(log, "colliers-main", "Check", "HTTP 503") == (
        "sitemap properties",
        403,
        1,
        "sitemap properties HTTP 403",
    )


def test_buildout_connection_timeout_diagnostics(tmp_path):
    log = tmp_path / "log"
    log.write_text("Buildout connection timed out, retrying once\n")
    assert sample.sample_diagnostics(log, "svn", "Sample", "First page") == (
        "inventory",
        None,
        1,
        "First page, recovered after connection timeout",
    )
    log.write_text(
        "Buildout connection timed out, retrying once\ncode: 'UND_ERR_CONNECT_TIMEOUT'"
    )
    assert sample.sample_diagnostics(
        log, "svn", "Check", "No output, see local log"
    ) == ("inventory", None, 1, "Buildout connection timed out")
    log.write_text("Buildout connection timed out, retrying once\nAbortError")
    assert sample.sample_diagnostics(
        log, "svn", "Check", "No output, see local log"
    ) == ("inventory", None, 1, "Buildout retry did not recover")
    assert sample.sample_diagnostics(log, "svn", "Check", "HTTP 403")[1:] == (
        403,
        1,
        "HTTP 403",
    )
    assert (
        sample.sample_diagnostics(log, "svn", "Check", sample.BUILDOUT_DELAY)[-1]
        == sample.BUILDOUT_DELAY
    )
