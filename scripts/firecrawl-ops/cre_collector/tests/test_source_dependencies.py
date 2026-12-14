"""Offline scraping outage admission and exact direct-only receipt tests."""

from copy import deepcopy

import pytest

import cre_checkpoint_refresh as refresh
from scheduling.source_dependencies import (
    DEPENDENCY_POLICY,
    DIRECT_HTTP_SOURCES,
    requires_scraping_stack,
    scope_requires_scraping_stack,
    scraping_stack_evidence_valid,
)


def receipt(rc=1):
    return {
        "healthcheck_rc": rc,
        "scraping_stack": {
            "policy": DEPENDENCY_POLICY,
            "status": "unavailable" if rc == 1 else "ready",
            "required_sources": ["cbre"],
        },
    }


@pytest.mark.parametrize("source", sorted(DIRECT_HTTP_SOURCES))
def test_verified_direct_paths_need_no_scraper(source):
    assert not requires_scraping_stack(source)
    assert not scope_requires_scraping_stack([source])


@pytest.mark.parametrize(
    "sources", [[], ["unknown"], ["jll"], ["svn"], ["matthews", "cbre"]]
)
def test_unknown_mixed_or_empty_scope_requires_stack(sources):
    assert scope_requires_scraping_stack(sources)


def test_certificate_requires_exact_nonprobe_direct_receipt():
    preflight = {
        "healthcheck_rc": None,
        "scraping_stack": {
            "policy": DEPENDENCY_POLICY,
            "status": "not_required",
            "required_sources": [],
        },
    }
    assert scraping_stack_evidence_valid(preflight, ["matthews"])
    assert not scraping_stack_evidence_valid(preflight, ["matthews", "cbre"])
    assert not scraping_stack_evidence_valid({}, ["matthews"])
    missing_rc = deepcopy(preflight)
    del missing_rc["healthcheck_rc"]
    assert not scraping_stack_evidence_valid(missing_rc, ["matthews"])
    assert not scraping_stack_evidence_valid(
        {"healthcheck_rc": 0, "scraping_stack": {}}, ["matthews"]
    )
    assert not scraping_stack_evidence_valid({"healthcheck_rc": False}, ["matthews"])
    for key in preflight["scraping_stack"]:
        damaged = deepcopy(preflight)
        del damaged["scraping_stack"][key]
        assert not scraping_stack_evidence_valid(damaged, ["matthews"])
    assert scraping_stack_evidence_valid({"healthcheck_rc": 0}, ["cbre"])


@pytest.mark.parametrize("cohort", [False, True])
def test_outage_holds_dependent_before_attempt_and_preserves_scope(
    tmp_path, monkeypatch, cohort
):
    sources = ["cbre", "matthews"]
    manifest = refresh.new_manifest(
        tmp_path,
        git_sha="abc",
        git_dirty=False,
        sources=sources,
        page_cap=0,
        concurrency=1,
    )
    manifest["preflight"].update(receipt())
    monkeypatch.setattr(refresh, "_manifest_checkpoint_artifact_valid", lambda *a: None)
    monkeypatch.setattr(
        refresh, "collector_runtime_dependency_error", lambda: pytest.fail("spawn")
    )
    if cohort:
        result = refresh._cohort_attempt(
            tmp_path, manifest, "cbre", collector_concurrency=1
        )
    else:
        result = refresh.collect_source(
            tmp_path,
            manifest,
            "cbre",
            transactions=["sale", "lease"],
            page_cap=0,
            concurrency=1,
            attempts_this_run=1,
        )
    assert result is None
    assert manifest["sources"]["cbre"]["state"] == "collect_infrastructure_failed"
    assert manifest["sources"]["cbre"]["attempts"] == []
    assert manifest["config"]["sources"] == sources
    assert refresh.source_dependency_ready(tmp_path, manifest, "matthews")
    manifest["preflight"].update(receipt(0))
    assert refresh.source_dependency_ready(tmp_path, manifest, "cbre")


def test_existing_artifact_is_not_reset_when_stack_is_down(tmp_path, monkeypatch):
    manifest = {
        "preflight": receipt(),
        "sources": {"cbre": {"state": "dry_run_passed"}},
    }
    existing = (tmp_path / "cbre.json", {"preserved": True})
    monkeypatch.setattr(
        refresh, "_manifest_checkpoint_artifact_valid", lambda *a: existing
    )
    assert (
        refresh.collect_source(
            tmp_path,
            manifest,
            "cbre",
            transactions=["sale", "lease"],
            page_cap=0,
            concurrency=1,
            attempts_this_run=1,
        )
        == existing
    )
    assert manifest["sources"]["cbre"]["state"] == "dry_run_passed"
