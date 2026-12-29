"""Prove a guarded partial write against Cushman's reconciled inventory positions."""

import copy
import hashlib
import html
import json
import math
import re
from collections import Counter, defaultdict, deque
from pathlib import Path

SOURCE = "cushman-wakefield"
OBSERVATIONS = "cushman-inventory-holds-v1"
SCHEMA = "cushman-inventory-partial-v1"
SCOPE = "cushman_inventory_partial_v1"
VERDICT = "ok_additive_verified_subset"
_PUBLIC = "https://www.cushmanwakefield.com"
_UPGRADE = "https://cw-gbl-gws-rg-prod-upgrade-553080-cm.azurewebsites.net"
_LEASE_ROUTE = re.compile(r"/en/united-states/properties/for-lease(?:/[a-z0-9][a-z0-9-]*){5}")


def marked(data):
    """Any Cushman truncation or hold marker requires independent qualification."""
    meta = data.get("runMeta")
    fresh = meta.get("freshness") if isinstance(meta, dict) else None
    uncapped = (isinstance(fresh, dict) and fresh.get("requireFreshDetails") is True
                and meta.get("mode") == "full" and meta.get("maxItemsPerSource") is None)
    if uncapped and any(
        isinstance(row, dict) and row.get("sourceKey") == SOURCE and "cushmanInventoryPosition" in row
        for row in data.get("listings") or ()
    ):
        return True
    return any(
        isinstance(entry, dict) and entry.get("sourceKey") == SOURCE
        and (entry.get("truncated") is True or "retainedObservations" in entry
             or (uncapped and entry.get("supported") is True and not entry.get("error")
                 and type(entry.get("totalAvailableOnSource")) is int
                 and entry.get("totalAvailableOnSource") != entry.get("listingsCollected")))
        for entry in data.get("sources") or ()
    )


def provider_id(row):
    value = row.get("id") if isinstance(row, dict) else None
    if isinstance(value, str):
        return " ".join(value.split()) or None
    if type(value) in (int, float) and math.isfinite(value):
        return str(int(value)) if value == int(value) else str(value)
    return None


def identity(row):
    from cre_ingest import cushman_canonical_external_id

    if not isinstance(row, dict):
        return None
    relative, url = row.get("relative_url"), row.get("url")
    if isinstance(relative, str) and _LEASE_ROUTE.fullmatch(relative) and url == _UPGRADE + relative:
        return cushman_canonical_external_id(_PUBLIC + relative)
    url = relative if url is None else url
    if not isinstance(url, str):
        return None
    url = html.unescape(url).strip()
    if not url or url.lower().startswith("javascript:"):
        return None
    if not url.startswith("http"):
        url = _PUBLIC + (url if url.startswith("/") else "/" + url)
    return cushman_canonical_external_id(url)


def identity_keys(row):
    """Use an independently valid relative URL as hold evidence only."""
    native = provider_id(row)
    keys = {f"provider:{native}"} if native else set()
    primary = identity(row)
    if primary:
        keys.add(primary)
    relative = row.get("relative_url") if isinstance(row, dict) else None
    if isinstance(relative, str) and relative.startswith("/") and not relative.startswith("//"):
        alias = identity({"url": relative})
        if alias:
            keys.add(alias)
    return keys


def linked_peer_indices(rows, seeds):
    by_key = defaultdict(list)
    for index, row in enumerate(rows):
        for key in identity_keys(row):
            by_key[key].append(index)
    queue = deque(seeds)
    affected = set()
    visited = set()
    while queue:
        row = queue.popleft()
        for key in identity_keys(row) - visited:
            visited.add(key)
            for index in by_key[key]:
                if index not in affected:
                    affected.add(index)
                    queue.append(rows[index])
    return affected


def verify_partition(data):
    """Match each emitted or held row to a provider position and identity."""
    from cre_ingest import cushman_canonical_external_id

    entries = data.get("sources")
    listings = data.get("listings")
    if not isinstance(entries, list) or len(entries) != 2 or not isinstance(listings, list):
        raise ValueError("Cushman partial requires both source transactions")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("error"):
            raise ValueError(f"Cushman partial {entry.get('transaction')} pass failed: {entry['error']}")
    if (any(not isinstance(entry, dict) or entry.get("sourceKey") != SOURCE
            or entry.get("supported") is not True for entry in entries)
            or {entry.get("transaction") for entry in entries} != {"sale", "lease"}):
        raise ValueError("Cushman partial source scope differs")
    by_tx = {"sale": [], "lease": []}
    for listing in listings:
        if (not isinstance(listing, dict) or listing.get("sourceKey") != SOURCE
                or listing.get("transactionMode") not in by_tx or listing.get("inventoryOnly") is not None):
            raise ValueError("Cushman partial listing scope differs")
        by_tx[listing["transactionMode"]].append(listing)
    held_count = 0
    peer_rows = []
    seed_holds = []
    linked_holds = []
    for entry in entries:
        rows = by_tx[entry["transaction"]]
        total = entry.get("totalAvailableOnSource")
        if type(total) is not int or total < 0 or entry.get("listingsCollected") != len(rows):
            raise ValueError("Cushman partial inventory count differs")
        observations = entry.get("retainedObservations")
        if entry.get("truncated") is False and observations is None:
            if total != len(rows) or any("cushmanInventoryPosition" in item for item in rows):
                raise ValueError("Cushman complete pass is not reconciled")
            raw_holds = []
        else:
            if (entry.get("truncated") is not True or not isinstance(observations, list)
                    or len(observations) != 1 or not isinstance(observations[0], dict)):
                raise ValueError("Cushman partial observations missing")
            proof = observations[0]
            raw_holds = proof.get("held")
            if (set(proof) != {"schema", "total", "held"} or proof["schema"] != OBSERVATIONS
                    or type(proof["total"]) is not int or proof["total"] != total
                    or not isinstance(raw_holds, list) or not raw_holds
                    or len(raw_holds) + len(rows) != total
                    or any(not isinstance(item, dict) or set(item) != {"position", "row", "reason"} for item in raw_holds)):
                raise ValueError("Cushman held inventory partition differs")
            positions = [item["position"] for item in raw_holds] + [item.get("cushmanInventoryPosition") for item in rows]
            if any(type(position) is not int for position in positions) or sorted(positions) != list(range(total)):
                raise ValueError("Cushman partial inventory positions differ")
        peers = [item.get("rawCushmanApi") for item in rows]
        seen = Counter(provider_id(row) for row in peers + [item["row"] for item in raw_holds])
        for listing, row in zip(rows, peers, strict=True):
            native = provider_id(row)
            expected = identity(row) if native else None
            if (not expected or seen[native] != 1 or listing.get("id") != expected
                    or cushman_canonical_external_id(listing.get("url")) != expected
                    or cushman_canonical_external_id(listing.get("canonicalUrl")) != expected
                    or listing.get("preserveChildCollections") is not True):
                raise ValueError("Cushman partial peer identity differs")
            peer_rows.append(row)
        for item in raw_holds:
            row = item["row"]
            native = provider_id(row)
            key = identity(row)
            expected = ("missing_provider_id" if not native else
                        "duplicate_provider_id" if seen[native] > 1 else
                        "invalid_canonical_url" if not key else "held_identity_alias")
            if item["reason"] != expected:
                raise ValueError("Cushman held identity reason differs")
            if expected == "held_identity_alias":
                linked_holds.append(row)
            else:
                seed_holds.append(row)
        held_count += len(raw_holds)
    if linked_peer_indices(peer_rows + linked_holds, seed_holds) != set(
        range(len(peer_rows), len(peer_rows) + len(linked_holds))
    ):
        raise ValueError("Cushman held canonical identity partition differs")
    if not held_count or not listings:
        raise ValueError("Cushman partial needs held evidence and valid peers")
    return held_count


def admit(artifact, manifest, report, *, code_sha, dirty, phase):
    """Authenticate the same source artifact at the source and aggregate gates."""
    from cre_current_inventory_admission import validate_report_scope
    from cre_gate import count_artifacts
    from source_evidence.automatic import _read_private

    config = manifest["config"]
    if (phase not in ("source", "aggregate") or config.get("pipeline") is not True or config.get("additive") is not True
            or config.get("mark_missing") is not False or config.get("status_activation") is not False
            or config.get("transactions") != ["sale", "lease"] or config.get("max_items") != 0
            or SOURCE not in config["sources"] or dirty is not False
            or manifest.get("collector_git_dirty") is not False or manifest.get("collector_git_sha") != code_sha
            or not re.fullmatch(r"[a-f0-9]{40}", code_sha or "")):
        raise ValueError("Cushman partial owner or configuration differs")
    checkpoint = manifest["sources"][SOURCE]
    info = checkpoint["artifact"]
    path = Path(artifact)
    raw = _read_private(path, info["bytes"])
    sha = hashlib.sha256(raw).hexdigest()
    if len(raw) != info["bytes"] or sha != info["sha256"]:
        raise ValueError("Cushman partial evidence changed")
    data = json.loads(raw)
    meta = data["runMeta"]
    fresh = meta["freshness"]
    target = manifest["preflight"]["database_target"]
    if (meta.get("mode") != "full" or meta.get("transactions") != config["transactions"]
            or meta.get("maxItemsPerSource") is not None or meta.get("pageCap") not in (None, 0)
            or fresh.get("requireFreshDetails") is not True or fresh.get("generationId") != manifest["run_id"]
            or fresh.get("generationStartedAt") != manifest["started_at"]
            or target.get("algorithm") != "sha256" or not re.fullmatch(r"[a-f0-9]{64}", target.get("value") or "")):
        raise ValueError("Cushman partial generation or target differs")
    held_count = verify_partition(data)
    current, errors, sources, _, rejects = count_artifacts([str(path)], True)
    count = current.get(SOURCE)
    if (sources != {SOURCE} or errors.get(SOURCE) != "source pass truncated" or rejects
            or count != len(data["listings"]) or not 0 < info["staged_unique"] <= count):
        raise ValueError("Cushman partial staged count differs")
    validate_report_scope(report, manifest, SOURCE, path)
    summary, gate = report["summary"], report["per_source"][SOURCE]
    if (summary.get("mode") != "live" or summary.get("torow_errors") != 0
            or summary.get("baseline_updated") is not False or summary.get("baseline_update_sources") != []
            or gate.get("current_active") != count or gate.get("mark_missing_safe") is not False):
        raise ValueError("Cushman partial gate scope differs")
    pair = ((gate.get("raw_verdict"), gate.get("raw_reason")) if gate.get("verdict") == VERDICT
            else (gate.get("verdict"), gate.get("reason")))
    if pair not in {("hold", "source pass error: source pass truncated"),
                    ("first_seen", "no baseline row; cannot gate (first sight); a source pass also errored this run")}:
        raise ValueError("Cushman partial gate reason differs")
    binding = {
        "schema": SCHEMA, "scope": SCOPE, "source_key": SOURCE, "artifact_sha256": sha,
        "producer_sha": code_sha, "database_target_sha256": target["value"],
        "generation_id": manifest["run_id"], "generation_started_at": manifest["started_at"],
        "emitted_count": info["staged_unique"], "held_count": held_count, "whole_source_coverage": False,
    }
    if phase == "aggregate" and (checkpoint.get("gate") or {}).get("current_inventory_proof") != binding:
        raise ValueError("Cushman partial source gate changed")
    gate.update(raw_verdict=pair[0], raw_reason=pair[1], verdict=VERDICT, mark_missing_safe=False,
                reason="verified Cushman inventory peers admitted additively", admission_scope=SCOPE,
                current_inventory_proof=binding)
    for key in ("hold_sources", "mark_missing_safe_sources", "mark_missing_safe_brokerages"):
        if isinstance(summary.get(key), list):
            summary[key] = [value for value in summary[key] if value != SOURCE]
    if isinstance((report.get("per_brokerage") or {}).get(SOURCE), dict):
        report["per_brokerage"][SOURCE]["mark_missing_safe"] = False
    if isinstance(summary.get("verdict_counts"), dict):
        summary["verdict_counts"] = dict(Counter(item["verdict"] for item in report["per_source"].values()))
    report["scope"] = {"kind": SCOPE, "transactions": ["sale", "lease"], "whole_source_coverage": False}
    manifest["scope"].update(kind="collector_registry_verified_subset", whole_source_coverage=False)
    return binding


def ingest_context(artifact, envelope, *, code_sha, dirty, target, attempt):
    """Reprove immutable claims before the standard positive Cushman writer."""
    if (not isinstance(envelope, dict)
            or set(envelope) != {"manifest", "source_report", "aggregate_report", "binding", "attempt_id"}
            or not re.fullmatch(r"[a-f0-9]{32}", attempt or "") or envelope["attempt_id"] != attempt):
        raise ValueError("Cushman partial claims invalid")
    manifest = copy.deepcopy(envelope["manifest"])
    binding = envelope["binding"]
    if (binding.get("database_target_sha256") != target
            or manifest["sources"][SOURCE].get("subset_ingest_attempt_id") != attempt):
        raise ValueError("Cushman partial writer binding differs")
    for phase in ("source", "aggregate"):
        report = copy.deepcopy(envelope[f"{phase}_report"])
        if (report["per_source"][SOURCE].get("current_inventory_proof") != binding
                or admit(artifact, manifest, report, code_sha=code_sha, dirty=dirty, phase=phase) != binding):
            raise ValueError("Cushman partial gate claims changed")
    return binding


def authorize_ingest(args):
    """Require the running checkpoint and its actual inherited writer authority."""
    from cre_checkpoint_refresh import git_identity
    from cre_ingest import _status_activation_enabled
    from nai_partial.admission import _require_active_checkpoint
    from source_evidence.automatic import _read_private

    other_claims = (
        "nai_post_claims", "franklin_site_claims", "lyon_partial_claims", "colliers_partial_claims",
        "jll_partial_claims", "daum_verified_subset_claims", "pyramid_verified_subset_claims",
        "matthews_targeted_claims", "newmark_page_attempt", "newmark_page_claims",
        "checkpoint_interra_identity_holds", "checkpoint_buildout_partition",
        "checkpoint_collector_git_sha", "checkpoint_pyramid_code_sha", "checkpoint_jll_code_sha",
        "checkpoint_jll_transactions",
    )
    if (len(args.inputs) != 1 or args.mark_missing or _status_activation_enabled(args.activate_status)
            or not args.require_strict_freshness or not args.expected_db_target_sha256
            or not args.checkpoint_ingest_attempt or any(getattr(args, key, None) for key in other_claims)):
        raise ValueError("unbound Cushman partial ingest")
    raw = _read_private(Path(args.cushman_partial_claims), 64 * 1024 * 1024)
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("Cushman partial claims exceed custody bound")
    envelope = json.loads(raw)
    fds = _require_active_checkpoint(args, raw, envelope, source_key=SOURCE, claims_key="cushman_partial_claims")
    code_sha, dirty = git_identity()
    binding = ingest_context(Path(args.inputs[0]), envelope, code_sha=code_sha, dirty=dirty,
                             target=args.expected_db_target_sha256, attempt=args.checkpoint_ingest_attempt)
    return binding, fds


def qualified_summary(checkpoint, generation, *, result=None):
    """Derive reported counts only from matching artifact, gates and readback."""
    from collections.abc import Mapping

    if not isinstance(checkpoint, Mapping):
        return None
    artifact = checkpoint.get("artifact") or {}
    gate = checkpoint.get("gate") or {}
    proof = gate.get("current_inventory_proof") or {}
    readback = checkpoint.get("readback") or {}
    emitted, held = proof.get("emitted_count"), proof.get("held_count")
    digest = proof.get("artifact_sha256")
    if (artifact.get("cushman_partial") is not True or gate.get("verdict") != VERDICT
            or gate.get("admission_scope") != SCOPE or gate.get("mark_missing_safe") is not False
            or proof.get("schema") != SCHEMA or proof.get("scope") != SCOPE
            or proof.get("source_key") != SOURCE or proof.get("whole_source_coverage") is not False
            or not re.fullmatch(r"[a-f0-9]{64}", digest or "") or artifact.get("sha256") != digest
            or proof.get("generation_id") != generation or artifact.get("freshness_generation_id") != generation
            or type(emitted) is not int or type(held) is not int or min(emitted, held) <= 0
            or artifact.get("staged_unique") != emitted or readback.get("ok") is not True
            or readback.get("kind") != SCOPE or readback.get("generation_id") != generation
            or readback.get("whole_source_coverage") is not False
            or readback.get("expected_staged_unique") != emitted or readback.get("latest_inventory_batch_active") != emitted
            or (readback.get("inventory_fingerprint") or {}).get("publicationStatus") != "partial"):
        return None
    summary = {
        "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
        "emitted_count": emitted, "held_count": held,
    }
    if result is not None and (
        result.get("generation_id") != generation or result.get("artifact_sha256") != digest
        or result.get("readback_ok") is not True
        or any(type(result.get(key)) is not type(value) or result[key] != value for key, value in summary.items())
    ):
        return None
    return summary
