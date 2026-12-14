"""Reprove a sealed Deal Flow count hold without granting coverage authority."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from cre_code_handoff_git import read_file
from cre_current_inventory_admission import validate_report_scope
from cre_gate import verdict_for
from cre_ingest import (
    inventory_only_full_scopes,
    strict_full_source_scope,
    to_inventory_only_row,
    to_row,
    validate_strict_artifact_freshness,
)

SOURCE = "cbre-dealflow"
SCOPE = "cbre_dealflow_canonical_shortfall_v1"
VERDICT = "ok_additive_verified_subset"
DETAIL_REQUEST_FAILED = "detail_request_failed"
_LANDING_URL = "https://www.cbredealflow.com/handler/landing.aspx?pv="


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _gate_pair(report, row_count):
    summary = report["summary"]
    gate = report["per_source"][SOURCE]
    floor, drop, median = gate["effective_floor"], summary["drop_threshold"], gate["baseline_median"]
    if (summary.get("mode") != "live" or type(summary.get("torow_errors")) is not int
            or summary["torow_errors"] != 0 or summary.get("baseline_updated") is not False
            or summary.get("baseline_update_sources") != [] or type(row_count) is not int
            or type(gate.get("current_active")) is not int or gate["current_active"] != row_count
            or type(floor) is not int or floor < 0 or type(drop) not in (float, int) or not 0 < drop < 1
            or type(median) is not int or median <= 0):
        raise ValueError("Deal Flow count-only gate differs from canonical partition")
    verdict, reason, safe, _ = verdict_for(row_count, False, None, {"median": median}, floor, drop)
    wrapped = gate.get("verdict") == VERDICT
    pair = (gate.get("raw_verdict"), gate.get("raw_reason")) if wrapped else (gate.get("verdict"), gate.get("reason"))
    if pair != (verdict, reason) or gate.get("mark_missing_safe") is not (False if wrapped else safe):
        raise ValueError("Deal Flow count-only gate differs from canonical partition")
    return pair


def eligible_configuration(config):
    return (config.get("pipeline") is True and config.get("additive") is True
            and config.get("mark_missing") is False and config.get("status_activation") is False
            and config.get("transactions") == ["sale", "lease"] and SOURCE in config["sources"]
            and type(config.get("max_items")) is int and config["max_items"] == 0)


def count_only_gate(report, row_count):
    try:
        return set(report["per_source"]) == {SOURCE} and _gate_pair(report, row_count)[0] == "hold"
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _canonical_member(listing, brokers, observed_at):
    pv = listing.get("listingPv")
    card = listing.get("cbreDealflowCard")
    unavailable = listing.get("detailUnavailable")
    if unavailable is not None:
        if not isinstance(unavailable, dict) or unavailable.get("publicCardObserved") is not True:
            raise ValueError("Deal Flow detail availability is not independently bounded")
        reason, page_observed = unavailable.get("reason"), unavailable.get("publicPageObserved")
        observed_page = reason in ("landing_not_setup", "public_html_only") and page_observed is True
        failed_request = reason == DETAIL_REQUEST_FAILED and (page_observed is None or page_observed is False)
        if not (observed_page or failed_request):
            raise ValueError("Deal Flow detail availability is not independently bounded")
    if (not isinstance(pv, str) or not re.fullmatch(r"[A-Za-z0-9_-]{64}", pv)
            or listing["id"] != pv or listing.get("urlKind") != "detail"
            or listing.get("url") != _LANDING_URL + pv or listing.get("canonicalUrl") != listing["url"]
            or not isinstance(card, dict) or card.get("listingPv") != pv
            or not listing.get("inventoryObservedAt") or listing.get("detailError") is not None
            or listing.get("preserveChildCollections") is not True
            or "cbreDealflowShortfallObservations" in listing):
        raise ValueError("Deal Flow canonical source identity differs")
    row = to_row(listing, brokers, observed_at)
    if (row is None or row["slug"] != "cbre" or row["external_id"] != f"dealflow:{pv}"
            or row["source_url"] != listing["url"] or row["canonical_url"] != listing["url"]
            or row["transaction_type"] not in {"sale", "lease", "sale_or_lease"}):
        raise ValueError("Deal Flow canonical staging differs")
    return row


def project_artifact(artifact_path: Path, manifest: dict, *, producer_sha: str, now=None):
    """Reprove the current complete-shaped capture without transferring its authority."""
    run_dir = artifact_path.parent.parent
    artifact = manifest["sources"][SOURCE]["artifact"]
    target = manifest["preflight"]["database_target"]
    if (manifest.get("run_id") != run_dir.name or manifest.get("collector_git_dirty") is not False
            or manifest.get("collector_git_sha") != producer_sha or not re.fullmatch(r"[a-f0-9]{40}", producer_sha)
            or target.get("algorithm") != "sha256" or not re.fullmatch(r"[a-f0-9]{64}", target.get("value", ""))
            or not eligible_configuration(manifest["config"])
            or artifact_path != run_dir / f"sources/{SOURCE}.json"
            or artifact.get("path") != str(artifact_path.relative_to(run_dir))
            or artifact.get("strict_freshness") is not True or artifact.get("detail_errors") != 0
            or artifact.get("rejected_by_ingest") != 0):
        raise ValueError("Deal Flow shortfall owner or scope differs")
    expected = {"collector_git_sha": producer_sha, "artifact_sha256": artifact["sha256"],
                "database_target_sha256": target["value"], "generation_id": run_dir.name}
    artifact_raw = read_file(artifact_path)
    if len(artifact_raw) != artifact["bytes"] or _digest(artifact_raw) != artifact["sha256"]:
        raise ValueError("Deal Flow shortfall input bytes changed")
    data = json.loads(artifact_raw)
    scope = strict_full_source_scope(data, SOURCE)
    validate_strict_artifact_freshness(data, require_strict_freshness=True, now=now)
    meta = data["runMeta"]
    freshness = meta["freshness"]
    if (len(scope["listings"]) != len(data["listings"]) or len(scope["entries"]) != len(data["sources"])
            or meta.get("pageCap") not in (None, 0) or freshness.get("requireFreshDetails") is not True
            or freshness.get("generationId") != run_dir.name
            or freshness.get("generationStartedAt") != manifest["started_at"]
            or artifact.get("freshness_generation_id") != run_dir.name
            or artifact.get("freshness_generation_started_at") != manifest["started_at"]
            or not any(value["source_key"] == SOURCE for value in inventory_only_full_scopes(data))):
        raise ValueError("Deal Flow collection scope or freshness generation differs")
    brokers = {int(broker["id"]): broker for broker in data.get("brokers", []) if broker.get("id") is not None}
    rows, provisional = {}, set()
    for listing in scope["listings"]:
        if listing.get("inventoryOnly") is None:
            row = _canonical_member(listing, brokers, scope["observed_at"])
            row_id = row["external_id"]
            if row_id in rows:
                raise ValueError("duplicate Deal Flow canonical identity")
            rows[row_id] = row
        else:
            row = to_inventory_only_row(listing, scope["observed_at"])
            if not row or row["external_id"] in provisional:
                raise ValueError("invalid or duplicate Deal Flow provisional identity")
            provisional.add(row["external_id"])
    if not rows or len(rows) != artifact.get("staged_unique"):
        raise ValueError("Deal Flow canonical partition differs")
    return {
        "binding": {**expected, "schema": SCOPE, "scope": SCOPE, "source_key": SOURCE,
                    "started_at": data["runMeta"]["startedAt"], "finished_at": scope["observed_at"],
                    "canonical_count": len(rows), "provisional_count": len(provisional),
                    "whole_source_coverage": False},
        "rows": [rows[key] for key in sorted(rows)],
    }


def admit(artifact, manifest, report, *, producer_sha, dirty, phase, now=None):
    """Require the source count hold and a clean, exact second gate."""
    if dirty is not False or phase not in ("source", "aggregate"):
        raise ValueError("Deal Flow partial admission owner or phase differs")
    projection = project_artifact(Path(artifact), manifest, producer_sha=producer_sha, now=now)
    binding = projection["binding"]
    gate, summary = report["per_source"][SOURCE], report["summary"]
    validate_report_scope(report, manifest, SOURCE, Path(artifact))
    pair = _gate_pair(report, binding["canonical_count"])
    if (phase == "source" and (set(report["per_source"]) != {SOURCE} or pair[0] != "hold")):
        raise ValueError("Deal Flow partial requires the original count-only source hold")
    if phase == "aggregate":
        original = manifest["sources"][SOURCE]["gate"]["current_inventory_proof"]
        if original != binding or pair[0] not in {"hold", "ok"}:
            raise ValueError("Deal Flow original source hold or aggregate gate differs")
    if gate.get("verdict") == VERDICT and gate.get("current_inventory_proof") != binding:
        raise ValueError("Deal Flow existing gate binding differs")
    gate.update(raw_verdict=pair[0], raw_reason=pair[1], verdict=VERDICT, mark_missing_safe=False,
                reason="Deal Flow source count below its baseline; canonical positives only",
                admission_scope=SCOPE, current_inventory_proof=binding)
    for key, value in (("hold_sources", SOURCE), ("mark_missing_safe_sources", SOURCE),
                       ("mark_missing_safe_brokerages", "cbre")):
        if isinstance(summary.get(key), list):
            summary[key] = [item for item in summary[key] if item != value]
    if isinstance(report.get("per_brokerage", {}).get("cbre"), dict):
        report["per_brokerage"]["cbre"]["mark_missing_safe"] = False
    if isinstance(summary.get("verdict_counts"), dict):
        summary["verdict_counts"] = dict(Counter(row["verdict"] for row in report["per_source"].values()))
    report["scope"] = {"kind": SCOPE if phase == "source" else "collector_registry_verified_subset",
                       "transactions": ["sale", "lease"], "whole_source_coverage": False}
    manifest["scope"].update(kind="collector_registry_verified_subset", whole_source_coverage=False)
    return projection


def project_settled_source(run_dir: Path, manifest: dict, *, producer_sha: str, now=None):
    """Reprove the historical preseal hold for offline inspection, without dispatch."""
    checkpoint = manifest["sources"][SOURCE]
    artifact, gate = checkpoint["artifact"], checkpoint["gate"]
    artifact_path, gate_path = run_dir / f"sources/{SOURCE}.json", run_dir / f"gates/{SOURCE}.json"
    if (gate.get("path") != str(gate_path.relative_to(run_dir)) or gate.get("rc") != 2
            or gate.get("verdict") != "hold" or gate.get("mark_missing_safe") is not False
            or gate.get("admission_scope") is not None):
        raise ValueError("Deal Flow original count hold differs")
    projection = project_artifact(artifact_path, manifest, producer_sha=producer_sha, now=now)
    expected = {key: projection["binding"][key] for key in (
        "collector_git_sha", "artifact_sha256", "database_target_sha256", "generation_id")}
    gate_raw = read_file(gate_path)
    if gate.get("preseal_binding") != expected or _digest(gate_raw) != gate["sha256"]:
        raise ValueError("Deal Flow shortfall preseal binding or bytes differ")
    report = json.loads(gate_raw)
    validate_report_scope(report, manifest, SOURCE, artifact_path)
    if (not count_only_gate(report, artifact["staged_unique"])
            or report["per_source"][SOURCE]["reason"] != gate["reason"]):
        raise ValueError("Deal Flow count-only gate differs from canonical partition")
    return projection
