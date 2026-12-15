import json
import subprocess
import sys
from pathlib import Path

import cre_refresh_report as report
import cre_validate
import pytest


def test_validate_since_normalizes_z_suffix():
    assert report.validate_since("2026-07-18T13:00:00Z") == "2026-07-18T13:00:00+00:00"


def test_validate_since_rejects_naive_timestamp():
    with pytest.raises(ValueError, match="timezone"):
        report.validate_since("2026-07-18T13:00:00")


def test_build_queries_keeps_since_parameter_out_of_sql_literal():
    queries = report.build_queries()
    assert ":since" in queries["inventory"]
    assert "2026-" not in "\n".join(queries.values())
    query = queries["inventory_by_source"]
    assert "supported_active" in query
    assert "'cbre-dealflow'" in query
    assert "$.**.detailError" in query
    assert "GROUP BY GROUPING SETS ((active.source_key), ())" in query
    assert query.count("FROM credeals.cre_listings") == 1
    assert "ORDER BY GROUPING(active.source_key), active.source_key" in query
    assert "ORDER BY pending DESC, q.source_key" in queries["queue_by_source"]


def test_render_markdown_includes_inventory_and_queue():
    data = {
        "since": "2026-07-18T13:00:00+00:00",
        "generated_at": "2026-07-18T14:00:00+00:00",
        "inventory": [{"active_total": "10", "created_since": "2"}],
        "inventory_by_source": [{"source_key": "svn", "active": "7"}],
        "registry_coverage": [{"supported_active": "7", "unsupported_active": "3"}],
        "events_by_type": [{"event_type": "new", "count": "2"}],
        "source_index": [{"seen_since": "8"}],
        "queue_by_source": [
            {"source_key": "svn", "pending": "4"},
            {"source_key": "legacy|broker\r\narchive\u2028née", "pending": "1"},
        ],
        "details": [{"contacts": "5"}],
        "ownership_invariants": [{"om_facts": "12", "market_index": "3"}],
    }
    text = report.render_markdown(data)
    assert "## Inventory" in text
    assert "| 10 | 2 |" in text
    assert "| svn | 4 |" in text
    assert "| legacy\\|broker archive née | 1 |" in text


def test_report_uses_one_read_only_snapshot_and_preserves_registry_shape(monkeypatch):
    calls = []
    inventory_header = (
        "registry_summary\tsource_key\tactive\tcreated_since\trefreshed_since\trefreshed_pct"
        "\tdetail_error_rows\tlatest_scraped_at\tsupported_active\tunsupported_active"
        "\tsupported_pct\tunsupported_pct"
    )
    unknown_key = "other\tbroker\r\nname\u2028née"
    inventory_rows = [
        f"0\t{unknown_key.encode().hex()}\t1\t0\t0\t0.00\t1\t\t0\t1\t0.00\t100.00",
        f"0\t{b'svn'.hex()}\t1\t0\t0\t0.00\t0\t\t1\t0\t100.00\t0.00",
        "0\t\t1\t0\t0\t0.00\t0\t\t0\t0\t0.00\t0.00",
        "1\t\t3\t0\t0\t0.00\t1\t\t1\t1\t33.33\t33.33",
    ]
    frames = {name: "empty" for name in report.build_queries()}
    frames["inventory"] = "active_total\n3"
    frames["inventory_by_source"] = "\n".join((inventory_header, *inventory_rows))
    frames["queue_by_source"] = (
        f"source_key\tpending\tclaimed\tdead\n{unknown_key.encode().hex()}\t1\t0\t0\n\t0\t0\t1"
    )

    def fake_run(argv, **kwargs):
        script = Path(argv[argv.index("-f") + 1]).read_text()
        calls.append((argv, script, kwargs["env"]))
        result_path = next(arg for arg in argv if arg.startswith("CRE_VALIDATION_RESULTS="))
        Path(result_path.split("=", 1)[1]).write_text(
            "".join(
                f"__CRE_VALIDATION_QUERY_BEGIN__:{index:03d}:{name}\n{body}\n"
                f"__CRE_VALIDATION_QUERY_END__:{index:03d}:{name}\n"
                for index, (name, body) in enumerate(frames.items())
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(argv, 0, "", "fixture warning")

    monkeypatch.setattr(cre_validate.subprocess, "run", fake_run)
    result = report.run_report_queries(
        "psql",
        "postgres://user:secret@db.test/cre",
        "2026-07-18T13:00:00+00:00",
    )

    [(argv, script, env)] = calls
    assert script.count("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;") == 1
    assert script.count("ROLLBACK;") == 1
    assert "'2026-07-18T13:00:00+00:00'::timestamptz" in script
    assert ":since" not in script
    assert all("secret" not in arg for arg in argv)
    assert env["PGHOST"] == "db.test"
    assert env["PGDATABASE"] == "cre"
    assert env["PGPASSWORD"] == "secret"
    assert result["inventory"] == [{"active_total": "3"}]
    assert [row["source_key"] for row in result["inventory_by_source"]] == [unknown_key, "svn", ""]
    assert result["queue_by_source"] == [
        {"source_key": unknown_key, "pending": "1", "claimed": "0", "dead": "0"},
        {"source_key": "", "pending": "0", "claimed": "0", "dead": "1"},
    ]
    assert all("registry_summary" not in row for row in result["inventory_by_source"])
    assert all("supported_active" not in row for row in result["inventory_by_source"])
    assert result["registry_coverage"] == [{
        "supported_active": "1", "unsupported_active": "1",
        "supported_pct": "33.33", "unsupported_pct": "33.33",
    }]


def test_empty_inventory_still_has_one_coverage_row(monkeypatch):
    coverage = {
        "supported_active": "0",
        "unsupported_active": "0",
        "supported_pct": "",
        "unsupported_pct": "",
    }
    monkeypatch.setattr(report, "run_queries", lambda *_args: (
        {"inventory_by_source": [{"registry_summary": "1", **coverage}], "queue_by_source": []}, ""
    ))

    result = report.run_report_queries("psql", "fixture", "2026-07-18T13:00:00+00:00")

    assert result == {"inventory_by_source": [], "registry_coverage": [coverage], "queue_by_source": []}


def test_main_writes_json_without_credentials(monkeypatch, tmp_path):
    out = tmp_path / "report.json"
    monkeypatch.setattr(report, "load_db_url", lambda _path: ("postgres://secret", "/tmp/env"))
    monkeypatch.setattr(report, "find_psql", lambda: "psql")
    results = {name: [] for name in (*report.build_queries(), "registry_coverage")}
    monkeypatch.setattr(report, "run_report_queries", lambda *_args: results)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cre_refresh_report.py",
            "--since",
            "2026-07-18T13:00:00Z",
            "--out",
            str(out),
        ],
    )
    report.main()
    payload = json.loads(out.read_text())
    assert payload["since"] == "2026-07-18T13:00:00+00:00"
    assert set(payload) == set(results) | {"since", "generated_at"}
    assert "secret" not in out.read_text()
