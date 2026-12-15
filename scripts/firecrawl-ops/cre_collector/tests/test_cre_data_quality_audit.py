import json
import subprocess
from argparse import Namespace

import cre_data_quality_audit as audit
import pytest


def test_build_findings_flags_failures_and_warnings():
    results = {
        "object_health": [{"check_name": "missing_tables", "count": 1, "detail": ["x"]}],
        "orphans": [{"check_name": "contacts_without_parent", "count": 2}],
        "queue_health": [{"dead_rows": 1, "stale_claimed_rows": 0}],
        "duplicate_external_ids": [{"source_key": "cbre", "external_id": "x"}],
        "listing_quality_by_source": [
            {
                "source_key": "cbre",
                "rows_checked": 10,
                "bad_source_url": 1,
                "bad_canonical_url": 0,
                "missing_title": 0,
                "missing_raw_data": 0,
                "missing_transaction_type": 0,
                "missing_property_type": 0,
                "invalid_state": 0,
                "impossible_lat": 0,
                "impossible_lng": 0,
                "missing_state": 1,
                "missing_coords": 9,
            }
        ],
        "numeric_anomalies": [{"field_name": "lease_rate_min"}],
        "bad_child_urls": [{"issue": "avatar_url"}],
        "duplicate_source_urls": [{"source_key": "cbre"}],
        "source_index_health": [{"source_key": "cbre", "stale_last_enumerated": 3}],
        "recent_jobs": [{"brokerage_slug": "cbre", "status": "failed", "errors_count": 1}],
        "search_smoke": [{"smoke_name": "x", "result_rows": 0}],
    }

    findings = audit.build_findings(results)
    severities = [item["severity"] for item in findings]

    assert "FAIL" in severities
    assert "WARN" in severities
    assert "INFO" in severities


def test_markdown_table_escapes_pipes_and_limits_rows():
    rows = [{"name": "a|b", "value": "one\ntwo"}, {"name": "c", "value": "d"}]

    rendered = audit.markdown_table(rows, max_rows=1)

    assert "a\\|b" in rendered
    assert "one two" in rendered
    assert "Showing 1 of 2 rows" in rendered


def test_audit_reads_all_checks_with_one_secret_safe_psql_connection(monkeypatch):
    password = "fixture-only-password"
    db_url = f"postgresql://audit:{password}@database.test/cre?sslmode=verify-full&connect_timeout=3&keepalives=1"
    results = {name: [] for name in audit.QUERIES}
    results["object_health"] = [{"check_name": "missing_tables", "count": 1}]
    results["source_summary"] = [{"source_key": "broker", "sample": "x\t\ny\u2028z", "raw": {"active": True}}]
    stdout = "".join(
        json.dumps({"check": name, "rows": rows}, ensure_ascii=False) + "\n"
        for name, rows in results.items()
    )
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs["env"], kwargs["stdin"].read(), kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, stdout, "WARNING: collation version mismatch")

    monkeypatch.setattr(audit, "find_psql", lambda: "fixture-psql")
    monkeypatch.setattr(audit, "load_db_url", lambda _path: (db_url, "fixture.env"))
    monkeypatch.setattr(audit.subprocess, "run", run)

    report = audit.run_audit(Namespace(env_file="fixture.env", statement_timeout_ms=2300))

    [(argv, env, sql, timeout)] = calls
    assert all(password not in argument for argument in argv)
    assert "postgresql://database.test/cre?keepalives=1" in argv
    assert "ON_ERROR_STOP=1" in argv
    assert env["PGPASSWORD"] == password
    assert env["PGSSLMODE"] == "verify-full"
    assert env["PGCONNECT_TIMEOUT"] == "3"
    assert "default_transaction_read_only=on" in env["PGOPTIONS"]
    assert sql.count("BEGIN READ ONLY;") == len(audit.QUERIES)
    assert sql.count("SET LOCAL statement_timeout = 2300;") == len(audit.QUERIES)
    assert sql.count("ROLLBACK;") == len(audit.QUERIES)
    assert timeout == 12 * len(audit.QUERIES)
    assert report["results"] == results
    assert report["env_file"] == "fixture.env"
    assert report["findings"][0]["severity"] == "FAIL"
    assert report["psql_warnings"] == [
        "database collation version mismatch warning (known project-level warning; read-only audit still completed)"
    ]


@pytest.mark.parametrize(
    ("returncode", "stdout", "message"),
    [
        (3, '{"check":"first","rows":[]}\n', "psql exited 3"),
        (0, '{"check":"first","rows":[]}\n', "wrong number of results"),
        (0, '{"check":"first","rows":[]}\n{"check":"first","rows":[]}\n', "invalid result for second"),
        (0, '{"check":"first","rows":[]}\ninvalid\n', "invalid JSON for second"),
    ],
)
def test_audit_rejects_partial_or_invalid_results(monkeypatch, capsys, returncode, stdout, message):
    backend_diagnostic = "query error includes private backend data"
    monkeypatch.setattr(
        audit.subprocess, "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, returncode, stdout, backend_diagnostic),
    )
    queries = {name: audit.AuditQuery(name, "SELECT 1") for name in ("first", "second")}

    with pytest.raises(SystemExit, match=message):
        audit.run_json_queries("fixture-psql", "postgresql://audit@database.test/cre", queries, 5000)

    assert capsys.readouterr().err == ""
