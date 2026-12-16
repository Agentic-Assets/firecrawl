"""Verify the partial path from private capture through sealed SQL and reporting."""

import pytest
import test_essex_current_inventory as helpers
from test_daum_current_inventory import produce
from test_daum_verified_subset import context, envelope

import cre_current_inventory_admission as admission
import cre_daum_current_inventory as daum
from cre_ingest import build_sql, strict_full_source_scope, to_row
from cre_notification_summary import _subset_summary_fields
from linux.cre_run_notes import broker_note


def test_stable_subset_excludes_repeated_card_and_never_authorizes_absence(
    tmp_path, monkeypatch
):
    generated = produce(
        tmp_path,
        total=103,
        all_sale=True,
        subset_policy=admission.DAUM_STABLE_POLICY,
        persistent_duplicate=True,
    )
    monkeypatch.setattr(helpers, "SOURCE", daum.SOURCE)
    prepared = helpers.setup(tmp_path, generated)
    _, _, artifact, manifest, _ = prepared
    manifest["config"].update(
        page_cap=0,
        current_inventory_admission=admission.subset_configuration(
            admission.DAUM_STABLE_POLICY
        ),
    )
    with pytest.raises(ValueError, match="truncated"):
        strict_full_source_scope(artifact, daum.SOURCE)
    sealed = envelope(prepared)
    claims = context(prepared, sealed)
    binding = claims["binding"]
    assert binding["inventory_count"] == binding["emitted_count"] == 101
    assert binding["reported_slots"] == 103 and binding["held_count"] == 0
    assert binding["inventory_excluded_count"] == 1
    fields = _subset_summary_fields(manifest, daum.SOURCE, 101)
    assert fields["partial"] and fields["whole_source_coverage"] is False
    assert fields["whole_lease_coverage"] == "unknown"
    assert "1 unstable inventory" in broker_note(dict(fields, source_key=daum.SOURCE))
    rows = [
        to_row(row, {}, artifact["runMeta"]["finishedAt"])
        for row in artifact["listings"]
    ]
    sql = build_sql(
        rows, [], manifest["started_at"], set(), daum_verified_subset_claims=claims
    )
    assert "_daum_historical_identity_claims" in sql
    assert (
        "NOT (s.slug='daum-commercial')"
        in sql.split("CREATE TEMP TABLE _child_refresh")[1]
    )
    assert (
        "OR (s.slug='daum-commercial')"
        in sql.split("CREATE TEMP TABLE _child_additive")[1]
    )
    manifest["config"]["current_inventory_admission"] = admission.subset_configuration(
        "tenure-and-empty-title-v2"
    )
    with pytest.raises(ValueError):
        context(prepared, sealed)
