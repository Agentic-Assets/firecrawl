"""Pure SQL and CLI contracts for the optional post-commit ingest summary."""

from __future__ import annotations

import json
import os
import sys
from functools import partial
from pathlib import Path

import pytest

import cre_ingest as ci

OBSERVED_AT = "2026-09-13T20:00:00+00:00"
SUMMARY_SEPARATOR = "\n\\echo ''\n\\echo '=== credeals.cre_listings after ingest ==='"


def _listing_row(source: str, index: int, transaction: str) -> dict:
    listing = {
        "sourceKey": source,
        "id": f"listing-{index}",
        "url": f"https://example.test/{source}/{index}",
    }
    if transaction == "sale_or_lease":
        listing["transactionType"] = "For Sale and Lease"
    else:
        listing["transactionMode"] = transaction
    row = ci.to_row(listing, {}, OBSERVED_AT)
    assert row is not None
    return row


def _job_meta(rows: list[dict]) -> list[dict]:
    return [
        {
            "slug": slug,
            "discovered": sum(row["slug"] == slug for row in rows),
            "saved": sum(row["slug"] == slug for row in rows),
            "errors": 0,
            "notes": None,
            "finished_at": OBSERVED_AT,
        }
        for slug in sorted({row["slug"] for row in rows})
    ]


@pytest.mark.parametrize(
    "source_transactions,mark_missing_slugs",
    [
        pytest.param([], set(), id="empty-stage"),
        pytest.param([("svn", "sale")], set(), id="one-sale-row"),
        pytest.param(
            [("jll", "lease"), ("cbre", "sale_or_lease")],
            set(),
            id="two-sources-two-transactions",
        ),
        pytest.param(
            [("svn", "sale"), ("svn", "lease"), ("jll", "sale_or_lease")],
            {"svn"},
            id="three-rows-mark-missing",
        ),
    ],
)
def test_summary_skip_changes_only_sql_after_commit(
    source_transactions, mark_missing_slugs
):
    rows = [
        _listing_row(source, index, transaction)
        for index, (source, transaction) in enumerate(source_transactions, start=1)
    ]
    kwargs = {
        "artifact_run_key": f"ingest:v1:{'a' * 64}",
        "finished_at": OBSERVED_AT,
    }

    default_sql = ci.build_sql(
        rows,
        _job_meta(rows),
        OBSERVED_AT,
        mark_missing_slugs,
        **kwargs,
    )
    skipped_sql = ci.build_sql(
        rows,
        _job_meta(rows),
        OBSERVED_AT,
        mark_missing_slugs,
        skip_post_commit_summary=True,
        **kwargs,
    )

    transaction_sql, separator, summary_sql = default_sql.partition(SUMMARY_SEPARATOR)
    assert separator == SUMMARY_SEPARATOR
    assert transaction_sql.endswith("COMMIT;")
    assert skipped_sql.rstrip("\n") == transaction_sql
    assert default_sql[: len(transaction_sql)] == skipped_sql[: len(transaction_sql)]
    assert "GROUP BY 1 ORDER BY 1;" in summary_sql
    assert "credeals.cre_listings after ingest" not in skipped_sql


def test_streamed_sql_matches_builder_and_survives_interrupted_replacement(tmp_path):
    path = tmp_path / "ingest.sql"
    rows = [_listing_row("svn", 1, "sale")]
    rows[0]["title"] = "Café 🏢\tSuite 2\nWest"
    generate = partial(ci.build_sql, rows, _job_meta(rows), OBSERVED_AT, set())
    expected = generate().replace("\n", os.linesep).encode()
    ci._stream_sql(path, generate)
    assert path.read_bytes() == expected
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0

    def interrupted(*, write_line):
        write_line("BEGIN;")
        raise ValueError("invalid later row")

    with pytest.raises(ValueError, match="invalid later row"):
        ci._stream_sql(path, interrupted)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == expected


def _write_artifact(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "runMeta": {
                    "mode": "full",
                    "startedAt": OBSERVED_AT,
                    "finishedAt": OBSERVED_AT,
                },
                "sources": [
                    {
                        "sourceKey": "svn",
                        "transaction": "sale",
                        "supported": True,
                        "listingsCollected": 1,
                        "truncated": False,
                    }
                ],
                "listings": [
                    {
                        "sourceKey": "svn",
                        "transactionMode": "sale",
                        "id": "cli-listing",
                        "url": "https://example.test/svn/cli-listing",
                    }
                ],
                "brokers": [],
            }
        ),
        encoding="utf-8",
    )


def test_cli_refuses_input_replaced_during_staging(tmp_path, monkeypatch):
    artifact = tmp_path / "artifact.json"
    _write_artifact(artifact)
    monkeypatch.setattr(sys, "argv", [
        "cre_ingest.py", "--in", str(artifact), "--keep-artifacts", str(tmp_path),
    ])
    readback = ci.artifact_run_identity

    def replace_then_read(paths):
        artifact.write_bytes(artifact.read_bytes() + b" ")
        return readback(paths)

    monkeypatch.setattr(ci, "artifact_run_identity", replace_then_read)
    monkeypatch.setattr(ci, "load_db_url", lambda *_: pytest.fail("unexpected database access"))
    with pytest.raises(SystemExit, match="input artifact changed during staging"):
        ci.main()
    assert not (tmp_path / "ingest.sql").exists()


def test_cli_flag_omits_only_the_post_commit_summary(tmp_path, monkeypatch):
    artifact = tmp_path / "artifact.json"
    _write_artifact(artifact)
    default_dir = tmp_path / "default"
    skipped_dir = tmp_path / "skipped"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cre_ingest.py",
            "--in",
            str(artifact),
            "--dry-run",
            "--keep-artifacts",
            str(default_dir),
        ],
    )
    ci.main()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cre_ingest.py",
            "--in",
            str(artifact),
            "--dry-run",
            "--keep-artifacts",
            str(skipped_dir),
            "--skip-post-commit-summary",
        ],
    )
    ci.main()

    default_sql = (default_dir / "ingest.sql").read_text(encoding="utf-8")
    skipped_sql = (skipped_dir / "ingest.sql").read_text(encoding="utf-8")
    transaction_sql, separator, _summary_sql = default_sql.partition(SUMMARY_SEPARATOR)
    assert separator == SUMMARY_SEPARATOR
    assert skipped_sql.rstrip("\n") == transaction_sql


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_checkpoint_ingest_ignores_psql_startup_files(tmp_path, monkeypatch, platform):
    from types import SimpleNamespace

    artifact = tmp_path / "artifact.json"
    _write_artifact(artifact)
    captured = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "argv", ["cre_ingest.py", "--in", str(artifact),
        "--checkpoint-ingest-attempt", "a" * 32, "--skip-post-commit-summary",
        "--keep-artifacts", str(tmp_path / "sql")])
    monkeypatch.setattr(ci, "load_db_url", lambda *_: ("synthetic", "synthetic.env"))
    monkeypatch.setattr(ci, "find_psql", lambda: "synthetic-psql")
    monkeypatch.setattr(ci, "psql_connection_args", lambda *_: [])
    monkeypatch.setattr(ci, "psql_connection_env", lambda *_: {})
    monkeypatch.setattr(ci.subprocess, "run", lambda argv, **kw: captured.append(argv) or SimpleNamespace(returncode=0))
    ci.main()
    assert len(captured) == 1
    assert captured[0][0] == "synthetic-psql"
    assert "-X" in captured[0]
    assert captured[0][captured[0].index("-f") + 1].endswith("ingest.sql")
