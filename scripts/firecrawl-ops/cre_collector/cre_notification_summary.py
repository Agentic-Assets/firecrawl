"""Read settled, owner-bound series evidence for a Windows or Linux Slack summary.

No database, provider, credential, lock mutation or recovery is performed. An
observed stdout path is only a locator; unavailable proof yields no counts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import cre_current_inventory_admission as current_inventory
import cre_stop_guarded_tier as safe
from source_fields.buildout_partition_policy import PILOT_SOURCES

COLLECTOR = Path(__file__).resolve().parent
sys.path.insert(0, str(COLLECTOR.parent))
from limits_and_budgets import CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES

SERIES_ID = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z")
RUN_ID = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z-[0-9a-f]{12}")
HEX_ID = re.compile(r"[0-9a-f]{32}")
MAX_TRANSACTION_ARTIFACT_BYTES = 16 * 1024 * 1024
TRANSACTION_BREAKDOWN_BUDGET_SECONDS = 8.0
PIPELINE_SOURCE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
MAX_VALIDATION_REPORT_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BINDING_BYTES = (1 << 63) - 1


class SummaryUnavailable(ValueError):
    """Evidence cannot support the requested notification metric."""


def require(condition):
    if not condition:
        raise SummaryUnavailable("verified summary unavailable")


def _dispatch_floor(windows_admission_ms, linux_owner, linux_dispatch_ms):
    """Require exactly one launcher binding before opening evidence."""
    if linux_owner is None:
        require(linux_dispatch_ms is None)
        require(type(windows_admission_ms) is int and windows_admission_ms > 0)
        return windows_admission_ms
    require(windows_admission_ms is None and isinstance(linux_owner, dict))
    require(type(linux_dispatch_ms) is int and linux_dispatch_ms > 0)
    return linux_dispatch_ms


def _collector_root(stack, linux_owner):
    descriptor = os.open(COLLECTOR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, descriptor)
    observed = os.fstat(descriptor)
    # Provisioning protects the Linux checkout as root. All evidence below
    # this one directory must still be owned by the unprivileged runner.
    if linux_owner is not None and observed.st_uid == 0:
        require(not observed.st_mode & 0o022)
    else:
        safe._safe_stat(descriptor, directory=True)
    return descriptor


def _linux_identity(owner):
    """Validate the full birth identity captured by safe._process_identity."""
    require(isinstance(owner, dict))
    pid, ticks, uid = owner.get("pid"), owner.get("start_ticks"), owner.get("uid")
    boot = owner.get("boot_id")
    namespace = owner.get("pid_namespace_identity")
    require(
        type(pid) is int and 1 < pid <= 2147483647
        and type(ticks) is int and ticks > 0
        and type(uid) is int and uid == os.geteuid()
        and isinstance(boot, str)
        and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot)
        and isinstance(namespace, list) and len(namespace) == 2
        and all(type(item) is int for item in namespace)
        and namespace[0] >= 0 and namespace[1] > 0
    )
    return pid, ticks, uid, boot, namespace


def _require_linux_binding(parent, owner, linux_owner, dispatch_ms):
    if linux_owner is not None:
        admission = parent["latest_invocation_admission"]
        require(admission.get("windows_scope") == "not_supplied")
        require("windows_admission_unix_ms" in admission)
        require(dispatch_ms / 1000 <= timestamp(parent["started_at"]))
        require(_linux_identity(owner) == _linux_identity(linux_owner))


def _verified_inventory_only(source, artifact, readback, started_at):
    """Qualify index entries separately; they never increase canonical counts."""
    count = artifact.get("inventory_only")
    require(type(count) is int and 0 <= count <= MAX_ARTIFACT_BINDING_BYTES)
    index = readback.get("inventory_only")
    if count == 0:
        if index is not None:
            require(
                isinstance(index, dict)
                and type(index.get("expected_active")) is int
                and index["expected_active"] == 0
                and index.get("ok") is True
            )
        return 0
    from cre_source_policy import load_source_policy

    policy = load_source_policy()[source]
    require(
        policy["inventory_only_namespace"] is not None
        and readback.get("evidence_class") == policy["evidence_class"]
        and artifact.get("path") == f"sources/{source}.json"
        and isinstance(artifact.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"])
        and type(artifact.get("bytes")) is int
        and artifact["bytes"] > 0
        and isinstance(index, dict)
        and index.get("ok") is True
        and index.get("reason") is None
    )
    require(
        all(
            type(index.get(key)) is int and index[key] == count
            for key in ("expected_active", "active", "latest_batch_active")
        )
    )
    for key in ("latest_enumerated_at", "scope_watermark_at"):
        require(
            int(timestamp(started_at)) <= timestamp(index[key]) <= time.time() + 300
        )
    return count


def _pipeline_admissions(config, selected_sources):
    """Validate the finite admitted subset without requiring every source admitted."""
    admissions = config.get("current_inventory_admissions")
    require(
        isinstance(admissions, dict)
        and set(admissions) <= set(selected_sources)
        and all(
            isinstance(source, str) and PIPELINE_SOURCE_KEY.fullmatch(source)
            for source in admissions
        )
    )
    try:
        from cre_current_inventory_admission import admission_configuration

        require(
            not admissions
            or (
                config.get("transactions") == ["sale", "lease"]
                and not config.get("admit_baseline_hold_additively", False)
                and not config.get("allow_dirty", False)
            )
        )
        require(
            all(value == admission_configuration(config, source) for source, value in admissions.items())
        )
    except (ImportError, ValueError, KeyError, TypeError, OSError, AttributeError):
        raise SummaryUnavailable("pipeline admission map unavailable") from None
    return admissions


def _subset_summary_fields(child, source, count):
    """Partial accounting is source-scoped and never grants complete-source credit."""
    from cre_current_inventory_admission import is_verified_subset, admission_configuration
    from cre_checkpoint_series import jll_partial_child, pyramid_partial_child
    from reporting.partial_qualification import interra_partial_child

    if source == "interra-realty" and interra_partial_child(child):
        proof = child["sources"][source]["readback"]["interra_identity_proof"]
        require(proof["emitted_count"] == count)
        return {"measurement": "generation_exact_verified_subset",
                "qualification": "qualified_partial_subset", "partial": True,
                "whole_source_coverage": False, "whole_lease_coverage": "proved",
                "inventory_count": proof["staged_count"], "emitted_count": count,
                "held_count": len(proof["held_external_ids"])}
    if source == "jll-investor" and jll_partial_child(child):
        checkpoint = child["sources"][source]
        binding = checkpoint["gate"]["current_inventory_proof"]
        require(binding["emitted_count"] == count
                and binding.get("excluded_source_identities") == "unknown")
        return {"measurement": "generation_exact_verified_subset",
                "qualification": "qualified_partial_subset", "partial": True,
                "whole_source_coverage": False, "whole_lease_coverage": "unknown",
                "emitted_count": count, "held_count": binding["held_count"],
                "excluded_source_identities": "unknown"}
    pyramid = source == "pyramid-brokerage" and pyramid_partial_child(child)
    if not pyramid and not is_verified_subset(child["config"], source):
        return {}
    checkpoint = child["sources"][source]
    gate = checkpoint["gate"]
    binding = gate["current_inventory_proof"]
    selected = admission_configuration(child["config"], source)
    scope = binding.get("scope") if pyramid else selected["admission_scope"]
    if pyramid:
        require(scope in ("pyramid_verified_subset_v1", "pyramid_incomplete_v2"))
    v2 = scope == "daum_verified_subset_v2"
    require(gate.get("verdict") == "ok_additive_verified_subset"
            and gate.get("raw_verdict") == "first_seen"
            and gate.get("admission_scope") == scope)
    require(binding.get("schema") == ("pyramid-incomplete-v2" if pyramid and scope == "pyramid_incomplete_v2" else "pyramid-verified-subset-v1" if pyramid else "daum-verified-subset-v2" if v2 else "daum-verified-subset-v1")
            and binding.get("scope") == scope
            and binding.get("whole_source_coverage") is False
            and binding.get("generation_id") == child["run_id"]
            and binding.get("collector_git_sha") == child["collector_git_sha"]
            and binding.get("artifact_sha256") == checkpoint["artifact"]["sha256"]
            and binding.get("database_target_sha256") == child["preflight"]["database_target"].get("value")
            and binding.get("source_policy_sha256") == (current_inventory.configuration(source) if pyramid else current_inventory.subset_configuration())["source_policy_sha256"])
    if v2:
        require(binding.get("subset_policy") == selected["subset_policy"])
    for key in ("inventory_count", "emitted_count", "held_count"):
        require(type(binding.get(key)) is int and binding[key] >= 0)
    require(binding["inventory_count"] == binding["emitted_count"] + binding["held_count"]
            and binding["emitted_count"] == count and count >= (1 if pyramid or "target_held" in binding else 100)
            and (not pyramid or binding["inventory_count"] >= 100)
            and binding.get("staged_count") == count)
    if pyramid and scope == "pyramid_incomplete_v2":
        require(type(binding.get("incomplete_count")) is int and 0 <= binding["incomplete_count"] <= count
                and type(binding.get("transition_count")) is int and 0 <= binding["transition_count"] <= count
                and binding["incomplete_count"] + binding["held_count"] + binding["transition_count"] > 0)
    if pyramid and scope == "pyramid_incomplete_v2":
        missing = binding.get("missing_field_counts")
        require(isinstance(missing, dict) and set(missing) == {"state", "city", "assetType"}
                and all(type(value) is int and 0 <= value <= binding["incomplete_count"] for value in missing.values())
                and sum(missing.values()) >= binding["incomplete_count"])
    unknown = binding.get("retained_unknown_tenure_count", 0)
    require(type(unknown) is int and 0 <= unknown <= count and (not pyramid or unknown == 0))
    excluded = binding.get("inventory_excluded_count", 0)
    if "inventory_excluded_count" in binding:
        require(v2 and binding.get("subset_policy") == current_inventory.DAUM_STABLE_POLICY
                and type(excluded) is int and excluded > 0 and count >= 100
                and type(binding.get("reported_slots")) is int
                and binding["reported_slots"] > binding["inventory_count"])
    lease_coverage = "unknown" if binding["held_count"] or excluded or unknown or (pyramid and (binding.get("incomplete_count") or binding.get("transition_count"))) else "proved"
    require(binding.get("whole_lease_coverage") == lease_coverage)
    return {"measurement": "generation_exact_verified_subset",
            "qualification": "qualified_partial_subset", "partial": True,
            "whole_source_coverage": False,
            **{key: binding[key] for key in ("inventory_count", "emitted_count", "held_count")},
            "whole_lease_coverage": lease_coverage,
            **({"inventory_excluded_count": excluded} if excluded else {}),
            **({"retained_unknown_tenure_count": unknown} if "retained_unknown_tenure_count" in binding else {}),
            **({"incomplete_count": binding["incomplete_count"], "transition_count": binding["transition_count"],
                "missing_field_counts": binding["missing_field_counts"]} if pyramid and "incomplete_count" in binding else {})}


def _matthews_updated_breakdown(checkpoint):
    """Use only the verified readback partition, never whole-candidate totals."""
    observed = checkpoint["readback"]["observation"]
    updated, held = observed["updated"], observed["held"]
    if not all(isinstance(key, str) and key for key in updated + held):
        return None
    if len(set(updated + held)) != len(updated) + len(held):
        return None
    counts = observed.get("updated_transactions")
    if not isinstance(counts, dict) or set(counts) != {"sale", "lease"}:
        return None
    if not all(type(n) is int and n >= 0 for n in counts.values()):
        return None
    if sum(counts.values()) != len(updated):
        return None
    try:
        require(0 <= time.time() - timestamp(checkpoint["artifact"].get("finished_at")) <= 86400)
    except (ValueError, OverflowError, OSError):
        return None
    return {**counts, "both": 0, "measurement": "current_staged_inventory_transaction_types"}


def _pyramid_emitted_breakdown(child, source, count):
    from cre_checkpoint_series import pyramid_partial_child

    if source != "pyramid-brokerage" or not pyramid_partial_child(child):
        return None
    binding = child["sources"][source]["gate"]["current_inventory_proof"]
    if binding.get("schema") != "pyramid-incomplete-v2":
        return None
    value = binding.get("emitted_transactions")
    require(isinstance(value, dict) and set(value) == {"sale", "lease", "both"})
    sale, lease, both = value["sale"], value["lease"], value["both"]
    require(all(type(x) is int and 0 <= x <= count for x in (sale, lease, both))
            and both <= min(sale, lease) and sale + lease - both == count)
    return {**value, "measurement": "current_staged_inventory_transaction_types"}


def _daum_unknown_breakdown(child, source, count):
    if source != "daum-commercial":
        return None
    binding = child["sources"][source].get("gate", {}).get("current_inventory_proof", {})
    if "retained_unknown_tenure_count" not in binding and "target_held" not in binding:
        return None
    require(_subset_summary_fields(child, source, count).get("partial") is True)
    sale, lease = binding.get("sale_count"), binding.get("lease_count")
    unknown = binding.get("retained_unknown_tenure_count", 0)
    require(all(type(value) is int and 0 <= value <= count for value in (sale, lease, unknown)))
    both = sale + lease + unknown - count
    require(0 <= both <= min(sale, lease))
    return {"sale": sale, "lease": lease, "both": both,
            "measurement": "current_staged_inventory_transaction_types"}


def _jll_emitted_breakdown(child, source, count):
    from cre_checkpoint_series import jll_partial_child
    if source != "jll-investor" or not jll_partial_child(child):
        return None
    binding = child["sources"][source]["gate"]["current_inventory_proof"]
    require(binding.get("emitted_count") == count)
    return {"sale": count, "lease": 0, "both": 0,
            "measurement": "current_staged_inventory_transaction_types"}


def _artifact_expected_count(child, source, count):
    from cre_checkpoint_series import jll_partial_child
    from reporting.partial_qualification import interra_partial_child

    if source == "interra-realty" and interra_partial_child(child):
        return child["sources"][source]["readback"]["interra_identity_proof"]["staged_count"]
    if source == "jll-investor" and jll_partial_child(child):
        return count + child["sources"][source]["gate"]["current_inventory_proof"]["held_count"]
    if _pyramid_emitted_breakdown(child, source, count) is not None:
        return count + child["sources"][source]["gate"]["current_inventory_proof"]["held_count"]
    if source == "daum-commercial":
        checkpoint = child["sources"][source]
        binding = checkpoint["gate"]["current_inventory_proof"]
        if "target_held" in binding:
            from cre_daum_fallback_partition import bound_held_count
            return count + bound_held_count(binding, checkpoint)
    return count


def timestamp(value):
    require(isinstance(value, str))
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.utcoffset() is not None)
    return result.timestamp()


def _derive_transaction_breakdown(data, source, expected_count, scraped_at, deadline):
    """Rebuild staged identity modes with the production ingester's functions."""
    from cre_ingest import (
        SOURCE_TO_BROKERAGE,
        merge_rows,
        to_row,
        validate_duplicate_identity_before_merge,
    )

    if (
        not isinstance(data, dict)
        or not isinstance(data.get("runMeta"), dict)
        or data["runMeta"].get("mode") != "full"
        or data["runMeta"].get("transactions") != ["sale", "lease"]
        or not isinstance(data.get("listings"), list)
        or len(data["listings"]) > 500000
        or not isinstance(data.get("brokers", []), list)
        or source not in SOURCE_TO_BROKERAGE
    ):
        raise SummaryUnavailable("transaction breakdown unavailable")

    merged = {}
    brokers_by_idx = {
        index: broker for index, broker in enumerate(data.get("brokers", []))
    }
    for index, listing in enumerate(data["listings"]):
        if index % 256 == 0 and time.monotonic() > deadline:
            raise SummaryUnavailable("transaction breakdown deadline exceeded")
        if not isinstance(listing, dict) or listing.get("sourceKey") != source:
            raise SummaryUnavailable("transaction artifact source mismatch")
        if listing.get("transactionMode") not in {"sale", "lease"}:
            raise SummaryUnavailable("transaction artifact mode is unsupported")
        row = to_row(listing, brokers_by_idx, scraped_at)
        if row is None:
            continue
        key = (row["slug"], row["external_id"])
        prior = merged.get(key)
        if prior is None:
            merged[key] = row
            continue
        validate_duplicate_identity_before_merge(prior, row)
        merged[key] = merge_rows(prior, row)

    if len(merged) != expected_count:
        raise SummaryUnavailable("transaction staged identity count mismatch")
    sale_ids = set()
    lease_ids = set()
    for identity, row in merged.items():
        modes = row.get("_modes")
        if not isinstance(modes, set) or not modes or not modes <= {"sale", "lease"}:
            raise SummaryUnavailable("transaction staged modes are unsupported")
        transaction_type = row.get("transaction_type")
        if transaction_type == "sale":
            sale_ids.add(identity)
        elif transaction_type == "lease":
            lease_ids.add(identity)
        elif transaction_type == "sale_or_lease":
            sale_ids.add(identity)
            lease_ids.add(identity)
        else:
            raise SummaryUnavailable("transaction staged type is unsupported")
    both_ids = sale_ids & lease_ids
    if len(sale_ids | lease_ids) != expected_count:
        raise SummaryUnavailable("transaction mode identity union mismatch")
    return {
        "sale": len(sale_ids),
        "lease": len(lease_ids),
        "both": len(both_ids),
        "measurement": "current_staged_inventory_transaction_types",
    }


def bound_staged_transaction_breakdown(artifact, source, expected_count, generation_id):
    """Validate producer-computed transaction counts bound to this artifact."""
    breakdown = artifact.get("transaction_breakdown")
    if breakdown is None:
        return None
    require(
        isinstance(breakdown, dict)
        and set(breakdown)
        == {
            "sale",
            "lease",
            "both",
            "measurement",
            "source_key",
            "artifact_sha256",
            "artifact_bytes",
            "generation_id",
        }
    )
    artifact_sha = artifact.get("sha256")
    artifact_bytes = artifact.get("bytes")
    require(
        isinstance(artifact_sha, str)
        and re.fullmatch(r"[0-9a-f]{64}", artifact_sha)
        and type(artifact_bytes) is int
        and 0 < artifact_bytes <= MAX_ARTIFACT_BINDING_BYTES
    )
    require(
        artifact.get("freshness_generation_id") == generation_id
        and breakdown.get("source_key") == source
        and breakdown.get("artifact_sha256") == artifact_sha
        and breakdown.get("artifact_bytes") == artifact_bytes
        and breakdown.get("generation_id") == generation_id
        and breakdown.get("measurement") == "current_staged_inventory_transaction_types"
    )
    sale, lease, both = (
        breakdown.get("sale"),
        breakdown.get("lease"),
        breakdown.get("both"),
    )
    require(
        type(sale) is int
        and type(lease) is int
        and type(both) is int
        and 0 <= sale <= expected_count
        and 0 <= lease <= expected_count
        and 0 <= both <= min(sale, lease)
        and sale + lease - both == expected_count
    )
    return {
        "sale": sale,
        "lease": lease,
        "both": both,
        "measurement": "current_staged_inventory_transaction_types",
    }


def _staged_transaction_breakdown(artifact, source, expected_count, generation_id):
    breakdown = bound_staged_transaction_breakdown(
        artifact, source, expected_count, generation_id
    )
    if breakdown is not None:
        require(0 <= time.time() - timestamp(artifact.get("finished_at")) <= 86400)
    return breakdown


def _breakdown_status(breakdown, basis, reason, started):
    return {
        "status": "verified" if breakdown is not None else "unavailable",
        "basis": basis,
        "reason": reason,
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
    }


def verified_summary(
    series_directory, source, expected_sha, windows_admission_ms,
    *, linux_owner=None, linux_dispatch_ms=None,
):
    """Return only a completed single-source generation; never infer success."""
    summary_started = time.monotonic()
    require(
        isinstance(source, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", source)
    )
    require(
        isinstance(expected_sha, str) and re.fullmatch(r"[0-9a-f]{40}", expected_sha)
    )
    dispatch_ms = _dispatch_floor(windows_admission_ms, linux_owner, linux_dispatch_ms)
    selected = Path(series_directory)
    require(selected.parent == COLLECTOR / "out/checkpoint-series")
    require(SERIES_ID.fullmatch(selected.name))
    snapshots = []
    with ExitStack() as stack:

        def directory(parent, name):
            descriptor = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            stack.callback(os.close, descriptor)
            safe._safe_stat(descriptor, directory=True)
            return descriptor

        def read(parent, name, limit=1048576):
            raw, _ = safe._read_at(parent, name, limit)
            value = json.loads(raw)
            require(isinstance(value, dict))
            snapshots.append((parent, name, limit, raw))
            return value

        root = _collector_root(stack, linux_owner)
        output = directory(root, "out")
        series_root = directory(output, "checkpoint-series")
        series_fd = directory(series_root, selected.name)
        parent = read(series_fd, "manifest.json")
        require(
            type(parent.get("schema_version")) is int
            and parent["schema_version"] == 1
            and parent.get("series_id") == selected.name
        )
        require(parent.get("status") in {"complete", "qualified_partial_subset"} and parent.get("error") is None)
        require(parent.get("collector_git_sha") == expected_sha)
        require(parent.get("collector_git_dirty") is False)
        config = parent["config"]
        require(
            config.get("sources") == [source]
            and config.get("transactions") == ["sale", "lease"]
        )
        admission = parent["latest_invocation_admission"]
        require(admission.get("expected_sha") == expected_sha)
        require(admission.get("windows_admission_unix_ms") == windows_admission_ms)
        invocation = parent["latest_invocation_control"]["invocation_id"]
        require(isinstance(invocation, str) and HEX_ID.fullmatch(invocation))
        require(
            parent["latest_invocation_control"].get("receipt")
            == f".series-control/{invocation}.json"
        )
        private = directory(series_fd, ".series-control")
        safe._safe_stat(private, directory=True, private=True)
        control = read(private, invocation + ".json", 16384)
        owner = control["stop_owner"]
        _require_linux_binding(parent, owner, linux_owner, dispatch_ms)
        require(
            type(owner.get("schema_version")) is int and owner["schema_version"] == 1
        )
        require(owner.get("uid") == os.geteuid())
        require(owner.get("owner_role") == "checkpoint_series_one_shot_cli")
        require(owner.get("invocation_id") == invocation)
        require(
            owner.get("series_directory_identity")
            == safe._identity(os.fstat(series_fd))
        )
        require(
            owner.get("control_directory_identity") == safe._identity(os.fstat(private))
        )
        require(
            control.get("status") == ("qualified_partial_subset" if parent.get("status") == "qualified_partial_subset" else "complete")
            and control.get("local_settlement") == "confirmed"
        )
        started, finished = control["started_unix_ms"], control["finished_unix_ms"]
        require(type(started) is int and type(finished) is int)
        require(
            dispatch_ms
            <= started
            <= finished
            <= int(time.time() * 1000) + 60000
        )
        require(0 <= int(time.time() * 1000) - finished <= 300000)
        parent_start, parent_finish = (
            timestamp(parent["started_at"]),
            timestamp(parent["finished_at"]),
        )
        require(parent_start <= started / 1000 <= parent_finish <= finished / 1000)
        selected_source = parent["sources"][source]
        require(
            set(parent["sources"]) == {source}
            and selected_source.get("state") == ("qualified_partial_subset" if parent.get("status") == "qualified_partial_subset" else "complete")
        )
        attempt = selected_source["attempts"][-1]
        require(type(attempt.get("rc")) is int and attempt["rc"] == 0)
        child_id = attempt["series_control_child_id"]
        require(isinstance(child_id, str) and HEX_ID.fullmatch(child_id))
        run_relative = selected_source["checkpoint_run"]
        require(isinstance(run_relative, str) and run_relative.startswith("runs/"))
        run_id = run_relative[5:]
        require(RUN_ID.fullmatch(run_id))
        require(control.get("last_checkpoint", {}).get("run_id") == run_id)
        require(control["last_checkpoint"].get("child_invocation_id") == child_id)
        runs = directory(series_fd, "runs")
        child_fd = directory(runs, run_id)
        child = read(child_fd, "manifest.json", CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES)
        require(
            type(child.get("schema_version")) is int
            and child["schema_version"] == 2
            and child.get("run_id") == run_id
        )
        require(
            child.get("collector_git_sha") == expected_sha
            and child.get("collector_git_dirty") is False
        )
        require(
            child.get("error") is None
            and selected_source.get("checkpoint_status") == child.get("status")
        )
        from cre_checkpoint_series import _child_succeeded

        require(_child_succeeded(child, config))
        require(
            parent_start
            <= timestamp(child["started_at"])
            <= timestamp(child["finished_at"])
            <= parent_finish
        )
        child_private = directory(child_fd, ".series-control")
        safe._safe_stat(child_private, directory=True, private=True)
        settlement = read(child_private, child_id + ".json", 16384)
        require(
            type(settlement.get("schema_version")) is int
            and settlement["schema_version"] == 1
        )
        require(
            settlement.get("invocation_id") == invocation
            and settlement.get("child_invocation_id") == child_id
        )
        require(
            settlement.get("run_id") == run_id
            and settlement.get("collector_git_sha") == expected_sha
        )
        require(
            type(settlement.get("pid")) is int
            and settlement["pid"] > 1
            and settlement["pid"] == control["last_checkpoint"].get("pid")
        )
        require(
            all(
                settlement.get(key) is True
                for key in (
                    "guards_stopped",
                    "nested_cleanup_confirmed",
                    "terminal_evidence_saved",
                )
            )
        )
        require(child.get("config", {}).get("sources") == [source])
        require(child["config"].get("transactions") == ["sale", "lease"])
        require(
            child.get("preflight", {}).get("database_target")
            == parent.get("database_target")
            and bool(parent.get("database_target"))
        )
        validation = child["validation"]
        require(type(validation.get("rc")) is int and validation["rc"] == 0)
        require(
            all(
                validation.get(key) is True
                for key in (
                    "query_execution_ok",
                    "quality_no_regression",
                    "readback_ok",
                )
            )
        )
        require(validation.get("failed_readback_sources") == [])
        checkpoint = child["sources"][source]
        require(
            set(child["sources"]) == {source} and checkpoint.get("state") == "ingested"
        )
        from reporting.partial_qualification import matthews_partial_child, partial_member_report_matches

        if source == "matthews" and matthews_partial_child(child):
            ingest = checkpoint.get("ingest") or {}
            recovery = checkpoint.get("ingest_recovery") or {}
            require(type(ingest.get("rc")) is int and
                    (ingest["rc"] == 0 or
                     (recovery.get("outcome") == "exact_commit" and recovery.get("readback_ok") is True)))
            require(validation.get("path") == "validation.json")
            report = read(child_fd, "validation.json", MAX_VALIDATION_REPORT_BYTES)
            from cre_validate import require_full_validation_report
            require_full_validation_report(report)
            require(report.get("ok") is True)
            require(partial_member_report_matches(report, checkpoint, source, run_id) is True)
            observed = report["matthews_partial_readback"]
            held, updated = observed.get("held"), observed.get("updated")
            require(isinstance(held, list) and isinstance(updated, list))
            require(len(held) + len(updated) <= observed["candidate_count"])
            for descriptor, name, limit, raw in snapshots:
                require(safe._read_at(descriptor, name, limit)[0] == raw)
            transaction_started = time.monotonic()
            breakdown = _matthews_updated_breakdown(checkpoint)
            result = {"schema_version": 1, "verified": True, "source": source,
                "collector_git_sha": expected_sha, "windows_admission_unix_ms": windows_admission_ms,
                "series_id": selected.name, "invocation_id": invocation, "run_id": run_id,
                "verified_listings": len(updated), "transaction_scope": ["sale", "lease"],
                "measurement": "existing_parents_fields_filled", "quality_no_regression": True,
                "local_settlement": "confirmed", "qualification": "qualified_partial_subset",
                "partial": True, "whole_source_coverage": False, "emitted_count": len(updated),
                "held_count": len(held), "source_held_count": observed["source_held_count"],
                "candidate_count": observed["candidate_count"],
                "receipt_warnings": checkpoint["gate"]["current_inventory_proof"].get("receipt_warnings", []),
                "visibility_limitation": "active existing parents only; fills 12 fields; pricing, new children and unsupported fields are not saved; new listing IDs and ambiguous or stale identities are held; private source evidence is not a durable history"}

            if breakdown is not None:
                result["transaction_breakdown"] = breakdown
            result["transaction_breakdown_status"] = _breakdown_status(
                breakdown, "bound_emitted_partition" if breakdown else "none",
                None if breakdown else "updated_transactions_unavailable", transaction_started,
            )
            return result

        from reporting.partial_qualification import interra_partial_child

        ingest = checkpoint["ingest"]
        recovery = checkpoint.get("ingest_recovery") or {}
        from avison.reporting import avison_positive_candidate, avison_positive_summary

        avison_peer = source == "avison-young" and avison_positive_candidate(checkpoint)
        require(
            type(ingest.get("rc")) is int
            and (ingest["rc"] == 0 or avison_peer or (
                source == "interra-realty" and interra_partial_child(child)
                and ingest.get("recovered_from_exact_readback") is True
                and recovery.get("artifact_run_job_match_ok") is True
                and recovery.get("readback_ok") is True
            ))
        )
        readback, artifact = checkpoint["readback"], checkpoint["artifact"]
        from foundry.reporting import foundry_active_peers_candidate, foundry_active_peers_summary

        active_peer_summary = None
        foundry_peer = source == "foundry-commercial" and foundry_active_peers_candidate(checkpoint)
        if avison_peer or foundry_peer:
            summarize = avison_positive_summary if avison_peer else foundry_active_peers_summary
            active_peer_summary = summarize(checkpoint, run_id)
            require(active_peer_summary is not None)
            validation_relative = validation["path"]
            require(isinstance(validation_relative, str) and "/" not in validation_relative)
            report = read(child_fd, validation_relative)
            from cre_checkpoint_series import _pipeline_member_report_matches

            require(_pipeline_member_report_matches(report, checkpoint, source, run_id))
            count = active_peer_summary["emitted_count"]
        else:
            count = readback["expected_staged_unique"]
        require(type(count) is int and 0 <= count <= 500000)
        if active_peer_summary is None:
            require(count > 0)
            require(
                readback.get("ok") is True
                and (readback.get("latest_inventory_batch_active") == count
                     or (source == "jll-investor" and readback.get("kind") == "jll_investor_partial"
                         and readback.get("observation", {}).get("expected") == count))
            )
            require(artifact.get("staged_unique") == _artifact_expected_count(child, source, count))
            require(artifact.get("rejected_by_ingest") == 0)
            require(
                isinstance(readback.get("generation_id"), str)
                and readback["generation_id"] == run_id
            )
            inventory_only = _verified_inventory_only(
                source, artifact, readback, child["started_at"]
            )
        else:
            inventory_only = 0
        transaction_started = time.monotonic()
        transaction_breakdown = None
        breakdown_basis = "none"
        breakdown_reason = "staging_stats_absent"
        staged_stats = artifact.get("transaction_breakdown")
        if active_peer_summary is not None:
            transaction_breakdown = {**active_peer_summary.pop("transaction_counts"),
                                     "measurement": "database_readback_transaction_types"}
            breakdown_basis = "bound_emitted_partition"
            breakdown_reason = None
        elif source == "interra-realty" and interra_partial_child(child):
            transaction_breakdown = {
                "sale": count, "lease": 0, "both": 0,
                "measurement": "current_staged_inventory_transaction_types",
            }
            breakdown_basis = "bound_emitted_partition"
            breakdown_reason = None
        elif _jll_emitted_breakdown(child, source, count) is not None:
            transaction_breakdown = _jll_emitted_breakdown(child, source, count)
            breakdown_basis = "bound_emitted_partition"
            breakdown_reason = None
        elif _daum_unknown_breakdown(child, source, count) is not None:
            transaction_breakdown = _daum_unknown_breakdown(child, source, count)
            breakdown_basis = "bound_emitted_partition"
            breakdown_reason = None
        elif _pyramid_emitted_breakdown(child, source, count) is not None:
            transaction_breakdown = _pyramid_emitted_breakdown(child, source, count)
            breakdown_basis = "bound_emitted_partition"
            breakdown_reason = None
        elif staged_stats is not None:
            try:
                transaction_breakdown = _staged_transaction_breakdown(
                    artifact, source, count, run_id
                )
                breakdown_basis = "artifact_staging_statistics"
                breakdown_reason = None
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                AttributeError,
                safe.StopRefused,
            ):
                breakdown_reason = "staging_stats_invalid"
        else:
            try:
                artifact_path = artifact.get("path")
                artifact_sha = artifact.get("sha256")
                artifact_bytes = artifact.get("bytes")
                require(artifact_path == f"sources/{source}.json")
                require(
                    isinstance(artifact_sha, str)
                    and re.fullmatch(r"[0-9a-f]{64}", artifact_sha)
                )
                require(
                    type(artifact_bytes) is int
                    and 0 < artifact_bytes <= MAX_TRANSACTION_ARTIFACT_BYTES
                )
                sources_fd = directory(child_fd, "sources")
                raw, observed = safe._read_at(
                    sources_fd,
                    f"{source}.json",
                    limit=MAX_TRANSACTION_ARTIFACT_BYTES,
                )
                snapshots.append(
                    (sources_fd, f"{source}.json", MAX_TRANSACTION_ARTIFACT_BYTES, raw)
                )
                require(observed.st_size == artifact_bytes)
                require(hashlib.sha256(raw).hexdigest() == artifact_sha)
                data = json.loads(raw)
                freshness = data.get("runMeta", {}).get("freshness")
                require(
                    isinstance(freshness, dict)
                    and freshness.get("generationId") == run_id
                    and readback["generation_id"] == freshness["generationId"]
                    and 0
                    <= time.time() - timestamp(data["runMeta"]["finishedAt"])
                    <= 86400
                )
                require(
                    time.monotonic() - summary_started
                    <= TRANSACTION_BREAKDOWN_BUDGET_SECONDS
                )
                transaction_breakdown = _derive_transaction_breakdown(
                    data,
                    source,
                    count,
                    data.get("runMeta", {}).get("finishedAt"),
                    summary_started + TRANSACTION_BREAKDOWN_BUDGET_SECONDS,
                )
                require(
                    transaction_breakdown["sale"]
                    + transaction_breakdown["lease"]
                    - transaction_breakdown["both"]
                    == count
                )
                breakdown_basis = "bounded_artifact_read"
                breakdown_reason = None
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                AttributeError,
                safe.StopRefused,
            ):
                breakdown_reason = "bounded_artifact_unavailable"
        for descriptor, name, limit, raw in snapshots:
            require(safe._read_at(descriptor, name, limit)[0] == raw)
        result = {
            "schema_version": 1,
            "verified": True,
            "source": source,
            "collector_git_sha": expected_sha,
            "windows_admission_unix_ms": windows_admission_ms,
            "series_id": selected.name,
            "invocation_id": invocation,
            "run_id": run_id,
            "verified_listings": count,
            "transaction_scope": ["sale", "lease"],
            "measurement": "generation_exact_current_inventory",
            "quality_no_regression": True,
            "local_settlement": "confirmed",
            "transaction_breakdown_status": _breakdown_status(
                transaction_breakdown,
                breakdown_basis,
                breakdown_reason,
                transaction_started,
            ),
        }
        subset_fields = active_peer_summary or _subset_summary_fields(child, source, count)
        if subset_fields:
            require(transaction_breakdown is not None)
        result.update(subset_fields)
        if inventory_only:
            result["verified_inventory_only"] = inventory_only
        if config.get("admit_baseline_hold_additively") is True:
            result["whole_source_coverage"] = False
            result["baseline_hold_retained"] = (
                child.get("status") == "additive_scope_complete_coverage_hold"
            )
        if transaction_breakdown is not None:
            result["transaction_breakdown"] = transaction_breakdown
        return result


def verified_pipeline_summary(
    series_directory, source_keys, expected_sha, windows_admission_ms,
    *, linux_owner=None, linux_dispatch_ms=None,
):
    """Return independently qualified source rows from one settled pipeline child.

    Counts are deliberately source-keyed. They are not additive because the same
    property may occur in more than one brokerage inventory.
    """
    summary_started = time.monotonic()
    selected_sources = list(source_keys)
    require(
        selected_sources
        and len(selected_sources) <= 52
        and len(set(selected_sources)) == len(selected_sources)
        and all(PIPELINE_SOURCE_KEY.fullmatch(source) for source in selected_sources)
    )
    require(
        isinstance(expected_sha, str) and re.fullmatch(r"[0-9a-f]{40}", expected_sha)
    )
    dispatch_ms = _dispatch_floor(windows_admission_ms, linux_owner, linux_dispatch_ms)
    selected = Path(series_directory)
    require(selected.parent == COLLECTOR / "out/checkpoint-series")
    require(SERIES_ID.fullmatch(selected.name))
    snapshots = []
    with ExitStack() as stack:

        def directory(parent, name):
            descriptor = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            stack.callback(os.close, descriptor)
            safe._safe_stat(descriptor, directory=True)
            return descriptor

        def read(parent, name, limit=1048576):
            raw, _ = safe._read_at(parent, name, limit)
            value = json.loads(raw)
            require(isinstance(value, dict))
            snapshots.append((parent, name, limit, raw))
            return value

        root = _collector_root(stack, linux_owner)
        output = directory(root, "out")
        series_root = directory(output, "checkpoint-series")
        series_fd = directory(series_root, selected.name)
        parent = read(series_fd, "manifest.json")
        require(
            type(parent.get("schema_version")) is int
            and parent["schema_version"] == 1
            and parent.get("series_id") == selected.name
            and parent.get("status") in {"complete", "qualified_partial_subset", "failed", "interrupted"}
            and parent.get("collector_git_sha") == expected_sha
            and parent.get("collector_git_dirty") is False
        )
        config = parent["config"]
        require(
            config.get("pipeline") is True
            and config.get("sources") == selected_sources
            and config.get("transactions") == ["sale", "lease"]
        )
        admissions = _pipeline_admissions(config, selected_sources)
        admission = parent["latest_invocation_admission"]
        require(admission.get("expected_sha") == expected_sha)
        require(admission.get("windows_admission_unix_ms") == windows_admission_ms)
        invocation = parent["latest_invocation_control"]["invocation_id"]
        require(isinstance(invocation, str) and HEX_ID.fullmatch(invocation))
        require(
            parent["latest_invocation_control"].get("receipt")
            == f".series-control/{invocation}.json"
        )
        private = directory(series_fd, ".series-control")
        safe._safe_stat(private, directory=True, private=True)
        control = read(private, invocation + ".json", 16384)
        interrupted = parent.get("status") == "interrupted"
        interruption_rc = None
        if interrupted:
            # Controlled stops leave parent attempts unreconciled. They bind the
            # child only; verified units below remain the sole count authority.
            interruption_rc = {"deadline_interrupted": 124, "interrupted": 130}.get(
                control.get("status")
            )
            require(interruption_rc is not None)
            require(parent.get("error") == (
                "series work deadline expired" if interruption_rc == 124
                else "operator interruption"
            ))
        owner = control["stop_owner"]
        _require_linux_binding(parent, owner, linux_owner, dispatch_ms)
        require(
            type(owner.get("schema_version")) is int
            and owner["schema_version"] == 1
            and owner.get("uid") == os.geteuid()
            and owner.get("owner_role") == "checkpoint_series_one_shot_cli"
            and owner.get("invocation_id") == invocation
            and owner.get("series_directory_identity")
            == safe._identity(os.fstat(series_fd))
            and owner.get("control_directory_identity")
            == safe._identity(os.fstat(private))
        )
        require(
            (interrupted or control.get("status") == (
                "failed" if parent.get("status") == "failed" else
                "qualified_partial_subset" if parent.get("status") == "qualified_partial_subset" else "complete"
            ))
            and control.get("local_settlement") == "confirmed"
        )
        started, finished = control["started_unix_ms"], control["finished_unix_ms"]
        require(type(started) is int and type(finished) is int)
        now_ms = int(time.time() * 1000)
        require(dispatch_ms <= started <= finished <= now_ms + 60000)
        require(0 <= now_ms - finished <= 300000)
        parent_start, parent_finish = (
            timestamp(parent["started_at"]),
            timestamp(parent["finished_at"]),
        )
        require(parent_start <= started / 1000 <= parent_finish <= finished / 1000)
        parent_sources = parent["sources"]
        require(isinstance(parent_sources, dict) and set(parent_sources) == set(selected_sources))
        locators = set()
        child_ids = set()
        for source in selected_sources:
            entry = parent_sources[source]
            require(isinstance(entry, dict))
            locator = entry.get("checkpoint_run")
            require(isinstance(locator, str) and re.fullmatch(r"runs/[0-9TZ-]+-[0-9a-f]{12}", locator))
            locators.add(locator)
            attempts = entry.get("attempts")
            require(isinstance(attempts, list) and attempts)
            attempt = attempts[-1]
            require(attempt.get("checkpoint_run") == locator)
            if interrupted:
                require(
                    entry.get("state") == "interrupted"
                    and type(attempt.get("rc")) is int
                    and attempt["rc"] == interruption_rc
                )
            child_id = attempt.get("series_control_child_id")
            require(isinstance(child_id, str) and HEX_ID.fullmatch(child_id))
            child_ids.add(child_id)
        require(len(locators) == 1 and len(child_ids) == 1)
        run_relative = locators.pop()
        run_id = run_relative[5:]
        require(RUN_ID.fullmatch(run_id))
        child_id = child_ids.pop()
        last_checkpoint = control.get("last_checkpoint", {})
        require(
            last_checkpoint.get("run_id") == run_id
            and last_checkpoint.get("child_invocation_id") == child_id
        )
        runs = directory(series_fd, "runs")
        child_fd = directory(runs, run_id)
        child = read(
            child_fd, "manifest.json", CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES
        )
        require(
            type(child.get("schema_version")) is int
            and child["schema_version"] == 2
            and child.get("run_id") == run_id
            and child.get("collector_git_sha") == expected_sha
            and child.get("collector_git_dirty") is False
            and child.get("status") in ({"interrupted"} if interrupted else {
                "supported_scope_complete",
                "additive_scope_complete_current_inventory",
                "qualified_partial_subset",
                "selected_transaction_scope_complete",
                "additive_scope_complete_coverage_hold",
                "failed",
            })
            and child.get("config", {}).get("pipeline") is True
            and child["config"].get("sources") == selected_sources
            and child["config"].get("transactions") == ["sale", "lease"]
            and child["config"].get("current_inventory_admissions") == admissions
            and child.get("preflight", {}).get("database_target")
            == parent.get("database_target")
            and bool(parent.get("database_target"))
        )
        require(
            parent_start
            <= timestamp(child["started_at"])
            <= timestamp(child["finished_at"])
            <= parent_finish
        )
        child_private = directory(child_fd, ".series-control")
        safe._safe_stat(child_private, directory=True, private=True)
        settlement = read(child_private, child_id + ".json", 16384)
        require(
            type(settlement.get("schema_version")) is int
            and settlement["schema_version"] == 1
            and settlement.get("invocation_id") == invocation
            and settlement.get("child_invocation_id") == child_id
            and settlement.get("run_id") == run_id
            and settlement.get("collector_git_sha") == expected_sha
            and type(settlement.get("pid")) is int
            and settlement["pid"] > 1
            and settlement["pid"] == last_checkpoint.get("pid")
            and all(
                settlement.get(key) is True
                for key in (
                    "guards_stopped",
                    "nested_cleanup_confirmed",
                    "terminal_evidence_saved",
                )
            )
        )
        pipeline = child.get("pipeline")
        require(isinstance(pipeline, dict))
        pipeline_status = pipeline.get("status")
        require(pipeline_status in {"complete", "partial", "failed", "reconciliation_required"})
        if interrupted:
            require(pipeline_status == "reconciliation_required")
        # A global pre-write failure also requests reconciliation. Only settled,
        # known-outcome units can supply notification counts; never run-wide success.
        if pipeline_status == "reconciliation_required":
            require(interrupted or (parent.get("status") == "failed" and child.get("status") == "failed"))
            require(pipeline.get("commit_outcome_unknown") is False)
        else:
            require(pipeline.get("commit_outcome_unknown", False) is False)
        require(pipeline.get("active_unit") is None)
        source_results = pipeline.get("source_results")
        units = pipeline.get("units")
        require(isinstance(source_results, dict) and isinstance(units, list))
        require(set(source_results) <= set(selected_sources))
        checkpoints = child.get("sources")
        require(isinstance(checkpoints, dict) and set(checkpoints) == set(selected_sources))
        require(all(
            isinstance(checkpoint, dict)
            and checkpoint.get("state") not in {"ingesting", "ingest_recovery_required"}
            for checkpoint in checkpoints.values()
        ))
        units_by_id = {}
        unit_memberships = {source: [] for source in selected_sources}
        colliers_journal_valid = True
        for unit in units:
            require(isinstance(unit, dict))
            unit_id = unit.get("unit_id")
            require(
                isinstance(unit_id, str)
                and re.fullmatch(r"unit-[0-9]{4,6}", unit_id)
                and unit_id not in units_by_id
            )
            members = unit.get("sources")
            require(
                isinstance(members, list)
                and members
                and len(members) == len(set(members))
                and set(members) <= set(selected_sources)
            )
            if unit.get("state") == "verified":
                for member in members:
                    member_result = source_results.get(member)
                    windows = (checkpoints.get("colliers") or {}).get("partial_windows") if member == "colliers" else None
                    if isinstance(windows, list) and windows:
                        matching = [entry for entry in windows if isinstance(entry, dict)
                                    and entry.get("state") == "verified" and entry.get("unit_id") == unit_id]
                        if (len(members) != 1 or len(matching) != 1
                                or not isinstance(matching[0].get("result"), dict)
                                or matching[0]["result"].get("state") != "verified"
                                or matching[0]["result"].get("unit_id") != unit_id):
                            colliers_journal_valid = False
                    else:
                        require(
                            isinstance(member_result, dict)
                            and member_result.get("state") == "verified"
                            and member_result.get("unit_id") == unit_id
                        )
                    unit_memberships[member].append(unit_id)

            units_by_id[unit_id] = unit

        qualified = []
        failed = []
        pending = []
        unverifiable = []
        validated_unit_id = None
        validation = None
        validation_snapshots = []

        def recheck_evidence():
            for descriptor, digest in validation_snapshots:
                raw, _ = safe._read_at(descriptor, "validation.json", MAX_VALIDATION_REPORT_BYTES)
                require(hashlib.sha256(raw).hexdigest() == digest)
            for descriptor, name, limit, original in snapshots:
                require(safe._read_at(descriptor, name, limit)[0] == original)

        # Each load of a batch checked one brokerage; the batch's full audit covers them all.
        from recovery.batch_audit import batch_load_report, passed_audit

        batch_unaudited = False
        if "batch_audit" in pipeline:
            try:
                passed_audit(selected / run_relative, child)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                batch_unaudited = True

        for source in selected_sources:
            result = source_results.get(source)
            checkpoint = checkpoints[source]
            parent_entry = parent_sources[source]
            require(parent_entry.get("checkpoint_run") == run_relative)
            require(parent_entry.get("attempts", [])[-1].get("series_control_child_id") == child_id)
            state = result.get("state") if isinstance(result, dict) else None
            if state == "failed":
                # A command may have returned successfully before its independent
                # validation failed. Never count that unit or authorize a replay.
                # The settled owner and all sibling proofs are still mandatory.
                if (checkpoint.get("state") == "ingested"
                        and parent_entry.get("state") == "failed_global"):
                    ingest = checkpoint.get("ingest")
                    require(parent.get("status") == child.get("status") == "failed"
                            and pipeline_status == "reconciliation_required"
                            and result.get("reason") == "global pipeline stop"
                            and checkpoint.get("pipeline_stage") == "failed"
                            and isinstance(ingest, dict)
                            and type(ingest.get("rc")) is int and ingest["rc"] == 0
                            and not checkpoint.get("ingest_recovery")
                            and [u["state"] for u in units if source in u["sources"]] == ["failed"])
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                settled_global_stop = (
                    parent.get("status") == child.get("status") == "failed"
                    and pipeline.get("status") == "reconciliation_required"
                    and result.get("reason") == "global pipeline stop"
                    and parent_entry.get("state") == "pending"
                    and checkpoint.get("state") in {
                        "pending", "collecting", "candidate", "validated", "gated",
                        "dry_run_passed",
                    }
                )
                require(interrupted or settled_global_stop
                        or parent_entry.get("state") in {"failed_source", "failed"})
                require(checkpoint.get("state") not in {"ingested", "complete"})
                if not settled_global_stop:
                    failed.append(source)
                elif checkpoint.get("ingest") is None and checkpoint.get("ingest_recovery") is None:
                    # Prepared members can also be dry_run_passed without a write.
                    pending.append(source)
                else:
                    from cre_ingest import artifact_run_identity_from_digests

                    ingest = checkpoint.get("ingest")
                    recovery = checkpoint.get("ingest_recovery")
                    require(checkpoint.get("state") == "dry_run_passed"
                            and isinstance(ingest, dict) and bool(ingest)
                            and isinstance(recovery, dict))
                    artifact_key, _ = artifact_run_identity_from_digests(
                        [(checkpoint.get("artifact") or {}).get("sha256")]
                    )
                    require(recovery.get("outcome") == "exact_rollback"
                            and type(recovery.get("rc")) is int and recovery["rc"] == 0
                            and recovery.get("replay_safe") is True
                            and recovery.get("generation_id") == run_id
                            and recovery.get("artifact_run_key_sha256")
                            == hashlib.sha256(artifact_key.encode("utf-8")).hexdigest())
                    failed.append(source)
                continue
            if result is None:
                # Failed global cleanup records a result for every unverified
                # member; absence cannot downgrade an attempted write to pending.
                require(not (parent.get("status") == child.get("status") == "failed"
                             and pipeline.get("status") == "reconciliation_required"))
                require(
                    interrupted or parent_entry.get("state")
                    in {
                        "pending",
                        "collecting",
                        "candidate",
                        "validated",
                        "gated",
                        "dry_run_passed",
                    }
                )
                require(checkpoint.get("state") not in {"ingested", "complete"})
                pending.append(source)
                continue
            require(state == "verified")
            if batch_unaudited:
                failed.append(source)
                unverifiable.append(source)
                continue
            from reporting.partial_qualification import (
                colliers_main_held_candidate,
                colliers_main_held_summary,
            )

            colliers_main_candidate = source == "colliers-main" and (
                parent_entry.get("state") == "qualified_partial_subset"
                or colliers_main_held_candidate(checkpoint, result)
            )
            if colliers_main_candidate and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            source_artifact = checkpoint.get("artifact")
            source_readback = checkpoint.get("readback")
            source_ingest = checkpoint.get("ingest")
            interra_partial_candidate = source == "interra-realty" and (
                parent_entry.get("state") == "qualified_partial_subset"
                or result.get("partial") is True
                or (isinstance(source_readback, dict)
                    and source_readback.get("kind") == "interra_identity_partial")
            )
            if (
                interra_partial_candidate
                and not interrupted
                and parent_entry.get("state") != "qualified_partial_subset"
            ):
                failed.append(source)
                unverifiable.append(source)
                continue
            buildout_partition_candidate = (
                (isinstance(source_ingest, dict) and source_ingest.get("buildout_partial_readback") is not None)
                or (isinstance(source_readback, dict) and source_readback.get("kind") == "buildout_identity_partial")
                or (source in PILOT_SOURCES
                    and parent_entry.get("state") == "qualified_partial_subset")
            )
            source_gate = checkpoint.get("gate")
            source_binding = source_gate.get("current_inventory_proof") if isinstance(source_gate, dict) else None
            from cushman.partial import SCHEMA as CUSHMAN_SCHEMA, SCOPE as CUSHMAN_SCOPE

            cushman_partial_candidate = source == "cushman-wakefield" and (
                parent_entry.get("state") == "qualified_partial_subset"
                or result.get("partial") is True
                or (isinstance(source_artifact, dict) and source_artifact.get("cushman_partial") is True)
                or (isinstance(source_readback, dict) and source_readback.get("kind") == CUSHMAN_SCOPE)
                or (isinstance(source_binding, dict) and (
                    source_binding.get("schema") == CUSHMAN_SCHEMA or source_binding.get("scope") == CUSHMAN_SCOPE
                ))
            )
            if cushman_partial_candidate and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            from source_fields.cbre_dealflow_checkpoint import REPORT_KEY as DEALFLOW_REPORT, SCOPE as DEALFLOW_SCOPE
            dealflow_marker = ((isinstance(source_artifact, dict) and source_artifact.get("dealflow_shortfall") is True)
                or (isinstance(source_binding, dict) and source_binding.get("schema") == DEALFLOW_SCOPE)
                or (isinstance(source_readback, dict) and source_readback.get("kind") == DEALFLOW_SCOPE))
            if source != "cbre-dealflow" and dealflow_marker:
                failed.append(source)
                unverifiable.append(source)
                continue
            dealflow_partial = source == "cbre-dealflow" and (dealflow_marker or parent_entry.get("state") == "qualified_partial_subset")
            if dealflow_partial and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            from avison.reporting import avison_positive_candidate, avison_positive_summary

            avison_candidate = source == "avison-young" and avison_positive_candidate(checkpoint)
            if avison_candidate and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            from foundry.reporting import foundry_active_peers_candidate, foundry_active_peers_summary

            foundry_candidate = source == "foundry-commercial" and foundry_active_peers_candidate(checkpoint)
            if foundry_candidate and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            if source != "nai-global" and ((isinstance(source_artifact, dict) and source_artifact.get("nai_post_partial") is True)
                    or (isinstance(source_binding, dict) and (source_binding.get("schema") == "nai-public-post-partial-v1"
                        or source_binding.get("scope") == "nai_public_post_partial_v1"))):
                failed.append(source)
                unverifiable.append(source)
                continue
            nai_partial_candidate = (source == "nai-global" and (
                parent_entry.get("state") == "qualified_partial_subset"
                or (isinstance(source_artifact, dict) and source_artifact.get("nai_post_partial") is True)
                or (isinstance(source_readback, dict) and source_readback.get("kind") == "nai_public_post_partial")
                or (isinstance(source_binding, dict) and (source_binding.get("schema") == "nai-public-post-partial-v1"
                    or source_binding.get("scope") == "nai_public_post_partial_v1"))))
            if source != "lyon-stahl" and ((isinstance(source_artifact, dict) and source_artifact.get("lyon_partial") is True)
                    or (isinstance(source_binding, dict) and (source_binding.get("schema") == "lyon-search-partial-v1"
                        or source_binding.get("scope") == "lyon_partial_search_v1"))):
                failed.append(source)
                unverifiable.append(source)
                continue
            lyon_partial_candidate = (
                source == "lyon-stahl" and (
                    parent_entry.get("state") == "qualified_partial_subset"
                    or (isinstance(source_artifact, dict) and source_artifact.get("lyon_partial") is True)
                    or (isinstance(source_readback, dict) and source_readback.get("kind") == "lyon_partial_search")
                    or (isinstance(source_binding, dict) and (
                        source_binding.get("schema") == "lyon-search-partial-v1"
                        or source_binding.get("scope") == "lyon_partial_search_v1"))))
            if source != "colliers" and ((isinstance(source_artifact, dict) and source_artifact.get("colliers_partial") is True)
                    or (isinstance(source_binding, dict) and (source_binding.get("schema") == "colliers-partial-window-v1"
                        or source_binding.get("scope") == "colliers_partial_window_v1"))):
                failed.append(source)
                unverifiable.append(source)
                continue
            colliers_partial_candidate = (
                source == "colliers" and (
                    parent_entry.get("state") == "qualified_partial_subset"
                    or (isinstance(source_artifact, dict) and source_artifact.get("colliers_partial") is True)
                    or (isinstance(source_readback, dict) and source_readback.get("kind") == "colliers_partial_window")
                    or (isinstance(source_binding, dict) and (
                        source_binding.get("schema") == "colliers-partial-window-v1"
                        or source_binding.get("scope") == "colliers_partial_window_v1"))))
            if source != "franklin-street" and (
                (isinstance(source_artifact, dict) and source_artifact.get("franklin_partial") is True)
                or (isinstance(source_binding, dict) and (
                    source_binding.get("schema") == "franklin-site-partial-v1"
                    or source_binding.get("scope") == "franklin_site_partial_v1"))
            ):
                failed.append(source)
                unverifiable.append(source)
                continue
            if source != "matthews" and ((isinstance(source_artifact, dict) and source_artifact.get("matthews_partial") is True)
                    or (isinstance(source_binding, dict) and (source_binding.get("schema") == "matthews-existing-parent-partial-v1"
                        or source_binding.get("scope") == "matthews_existing_parent_partial_v1"))):
                failed.append(source)
                unverifiable.append(source)
                continue
            matthews_partial_candidate = (source == "matthews" and (
                parent_entry.get("state") == "qualified_partial_subset"
                or (isinstance(source_artifact, dict) and source_artifact.get("matthews_partial") is True)
                or (isinstance(source_readback, dict) and source_readback.get("kind") == "matthews_existing_parent_partial")
                or (isinstance(source_binding, dict) and (source_binding.get("schema") == "matthews-existing-parent-partial-v1"
                    or source_binding.get("scope") == "matthews_existing_parent_partial_v1"))))
            franklin_partial_candidate = (
                source == "franklin-street" and (
                    parent_entry.get("state") == "qualified_partial_subset"
                    or (isinstance(source_artifact, dict) and source_artifact.get("franklin_partial") is True)
                    or (isinstance(source_readback, dict) and source_readback.get("kind") == "franklin_site_partial")
                    or (isinstance(source_binding, dict) and (
                        source_binding.get("schema") == "franklin-site-partial-v1"
                        or source_binding.get("scope") == "franklin_site_partial_v1"))))
            from cre_essex_identity import POSITIVE_SCHEMA, POSITIVE_SCOPE

            essex_marked = ((isinstance(source_artifact, dict) and source_artifact.get("essex_positive_partial") is True)
                            or (isinstance(source_binding, dict) and (source_binding.get("schema") == POSITIVE_SCHEMA
                                or source_binding.get("scope") == POSITIVE_SCOPE)))
            if essex_marked and source != "essex-realty":
                failed.append(source)
                unverifiable.append(source)
                continue
            essex_partial_candidate = source == "essex-realty" and (
                essex_marked or parent_entry.get("state") == "qualified_partial_subset"
            )
            if essex_partial_candidate and parent_entry.get("state") != "qualified_partial_subset":
                failed.append(source)
                unverifiable.append(source)
                continue
            jll_partial_candidate = (
                source == "jll-investor"
                and (parent_entry.get("state") == "qualified_partial_subset"
                     or (isinstance(source_artifact, dict) and source_artifact.get("jll_partial") is True)
                     or (isinstance(source_readback, dict) and source_readback.get("kind") == "jll_investor_partial")
                     or (isinstance(source_gate, dict) and (
                         source_gate.get("verdict") == "ok_additive_verified_subset"
                         or source_gate.get("admission_scope") == "jll_investor_partial_v1"
                         or source_gate.get("qualification") == "qualified_partial_subset"))
                     or (isinstance(source_binding, dict) and (
                         source_binding.get("schema") == "jll-investor-partial-v1"
                         or source_binding.get("scope") == "jll_investor_partial_v1"
                         or source_binding.get("qualification") == "qualified_partial_subset")))
            )
            require(
                interrupted or ((jll_partial_candidate and parent_entry.get("state") in {"complete", "qualified_partial_subset"}
                    or parent_entry.get("state") == ("qualified_partial_subset" if (current_inventory.is_verified_subset(child["config"], source)
                    or (source == "pyramid-brokerage" and __import__("cre_checkpoint_series").pyramid_partial_child(child))
                    or jll_partial_candidate or colliers_partial_candidate or lyon_partial_candidate
                    or franklin_partial_candidate or matthews_partial_candidate or nai_partial_candidate
                    or interra_partial_candidate
                    or buildout_partition_candidate or colliers_main_candidate
                    or cushman_partial_candidate or dealflow_partial or avison_candidate or foundry_candidate or essex_partial_candidate) else "complete"))
                and parent_entry.get("pipeline_result") == result
                and parent_entry.get("checkpoint_status") == child.get("status"))
            )
            unit_id = result.get("unit_id")
            unit = units_by_id.get(unit_id)
            if colliers_partial_candidate and checkpoint.get("partial_windows") and not colliers_journal_valid:
                failed.append(source)
                unverifiable.append(source)
                continue
            require(
                isinstance(unit, dict)
                and unit.get("state") == "verified"
                and source in unit.get("sources", [])
                and (unit_memberships[source] == [unit_id]
                     or (source == "colliers" and colliers_journal_valid
                         and unit_id in unit_memberships[source]
                         and bool(checkpoint.get("partial_windows"))))
                and result.get("readback_ok") is True
                and result.get("generation_id") == run_id
            )
            validation_path = result.get("validation_path")
            validation_sha = result.get("validation_sha256")
            require(
                isinstance(validation_path, str)
                and validation_path == unit.get("validation_path")
                and isinstance(validation_sha, str)
                and validation_sha == unit.get("validation_sha256")
                and re.fullmatch(r"[0-9a-f]{64}", validation_sha)
                and validation_path == f"pipeline/{unit_id}/validation.json"
            )
            if unit_id != validated_unit_id:
                # Keep only the current parsed report, including for legacy
                # grouped units. Retain hashes for both final custody checks.
                validation = None
                pipeline_fd = directory(child_fd, "pipeline")
                unit_fd = directory(pipeline_fd, unit_id)
                validation_raw, _ = safe._read_at(
                    unit_fd, "validation.json", limit=MAX_VALIDATION_REPORT_BYTES
                )
                require(hashlib.sha256(validation_raw).hexdigest() == validation_sha)
                validation_snapshots.append((unit_fd, validation_sha))
                validation = json.loads(validation_raw)
                del validation_raw
                from cre_validate import require_full_validation_report

                if batch_load_report(validation, unit["sources"]):
                    require("batch_audit" in pipeline)
                else:
                    require(
                        validation.get("validation_profile") == "full"
                        and validation.get("audit_scope")
                        == "full_standalone_post_ingest_or_recovery"
                    )
                    require_full_validation_report(validation)
                require(validation.get("ok") is True)
                validated_unit_id = unit_id
            if source == "jll-investor" and "jll_partial_readback" in validation:
                jll_partial_candidate = True
            checkpoint = checkpoints[source]
            if source == "colliers" and "colliers_partial_readback" in validation:
                colliers_partial_candidate = True
            if source == "lyon-stahl" and "lyon_partial_readback" in validation:
                lyon_partial_candidate = True
            if source == "matthews" and "matthews_partial_readback" in validation:
                matthews_partial_candidate = True
            if source == "franklin-street" and "franklin_partial_readback" in validation:
                franklin_partial_candidate = True
            if source == "nai-global" and "nai_post_partial_readback" in validation:
                nai_partial_candidate = True
            interra_proven = False
            if source == "interra-realty" and (
                interra_partial_candidate
                or "interra_identity_readback" in validation
                or (isinstance(source_ingest, dict) and "interra_identity_binding" in source_ingest)
                or (isinstance(source_readback, dict) and "interra_identity_proof" in source_readback)
            ):
                from cre_checkpoint_series import _interra_unit_gates_match
                from reporting.partial_qualification import (
                    _exact_json_equal,
                    interra_ingest_settled,
                    interra_partial_child,
                    interra_readback_matches,
                )

                proof = validation.get("interra_identity_readback")
                try:
                    interra_proven = (
                        unit["sources"] == [source]
                        and interra_ingest_settled(checkpoint)
                        and interra_readback_matches(child, proof)
                        and isinstance(source_readback, dict)
                        and _exact_json_equal(proof, source_readback.get("interra_identity_proof"))
                        and bool(proof["held_external_ids"]) == interra_partial_candidate
                        and (not interra_partial_candidate or interra_partial_child(child, result=result))
                        and _interra_unit_gates_match(child_fd, unit, checkpoint)
                    )
                except (OSError, AttributeError, KeyError, TypeError, ValueError):
                    interra_proven = False
                if not interra_proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
            if dealflow_partial or (source == "cbre-dealflow" and DEALFLOW_REPORT in validation):
                from cre_checkpoint_series import _pipeline_member_report_matches
                from source_fields.cbre_dealflow_checkpoint import qualified_summary

                summary = qualified_summary(checkpoint, run_id, result=result)
                if (summary is None or checkpoint.get("state") != "ingested"
                        or parent_entry.get("state") != "qualified_partial_subset"
                        or type(source_ingest.get("rc")) is not int
                        or (source_ingest["rc"] != 0 and source_ingest.get("recovered_from_exact_readback") is not True)
                        or not _pipeline_member_report_matches(validation, checkpoint, source, run_id)):
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                observed = source_readback["observation"]
                breakdown = {key: observed[key] for key in ("sale", "lease", "both")}
                breakdown["measurement"] = "current_staged_inventory_transaction_types"
                summary = {**summary, "measurement": "generation_exact_verified_subset",
                           "inventory_count": observed["expected"] + observed["provisional_held"]}
                qualified.append((source, observed["emitted"], checkpoint, unit, 0, summary, breakdown))
                continue
            if avison_candidate or foundry_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches

                summarize = avison_positive_summary if avison_candidate else foundry_active_peers_summary
                summary = summarize(checkpoint, run_id, result=result)
                if (summary is None or parent_entry.get("state") != "qualified_partial_subset"
                        or not _pipeline_member_report_matches(validation, checkpoint, source, run_id)):
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                breakdown = {**summary.pop("transaction_counts"), "measurement": "database_readback_transaction_types"}
                qualified.append((source, summary["emitted_count"], checkpoint, unit, 0, summary, breakdown))
                continue
            if nai_partial_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches, nai_post_partial_child

                binding = source_binding if isinstance(source_binding, dict) else {}
                artifact = source_artifact if isinstance(source_artifact, dict) else {}
                ingest = checkpoint.get("ingest")
                ingest = ingest if isinstance(ingest, dict) else {}
                count = binding.get("emitted_count")
                proven = (checkpoint.get("state") == "ingested" and type(ingest.get("rc")) is int
                          and ingest["rc"] == 0 and parent_entry.get("state") == "qualified_partial_subset"
                          and nai_post_partial_child(child)
                          and _pipeline_member_report_matches(validation, checkpoint, source, run_id)
                          and result.get("qualification") == "qualified_partial_subset"
                          and result.get("partial") is True and result.get("whole_source_coverage") is False
                          and type(count) is int and count >= 0
                          and type(result.get("emitted_count")) is int and type(result.get("held_count")) is int
                          and result.get("emitted_count") == count and result.get("held_count") == binding.get("held_count")
                          and result.get("artifact_sha256") == artifact.get("sha256")
                          and type(artifact.get("bytes")) is int and 0 < artifact["bytes"] <= MAX_ARTIFACT_BINDING_BYTES)
                if not proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "generation_exact_verified_subset", "qualification": "qualified_partial_subset",
                           "partial": True, "whole_source_coverage": False, "emitted_count": count,
                           "held_count": binding["held_count"],
                           "visibility_limitation": "new post rows with unknown status are excluded from active listing views"}
                qualified.append((source, count, checkpoint, unit, 0, summary, None))
                continue
            if matthews_partial_candidate:
                from reporting.partial_qualification import matthews_partial_child, partial_member_report_matches

                binding = source_binding if isinstance(source_binding, dict) else {}
                artifact = source_artifact if isinstance(source_artifact, dict) else {}
                ingest = checkpoint.get("ingest") or {}
                recovery = checkpoint.get("ingest_recovery") or {}
                observed = validation.get("matthews_partial_readback") or {}
                held, updated = observed.get("held"), observed.get("updated")
                proven = (checkpoint.get("state") == "ingested" and type(ingest.get("rc")) is int
                    and (ingest["rc"] == 0 or (recovery.get("outcome") == "exact_commit" and recovery.get("readback_ok") is True))
                    and parent_entry.get("state") == "qualified_partial_subset" and matthews_partial_child(child)
                    and partial_member_report_matches(validation, checkpoint, source, run_id)
                    and result.get("qualification") == "qualified_partial_subset" and result.get("partial") is True
                    and result.get("whole_source_coverage") is False and isinstance(held, list) and isinstance(updated, list)
                    and len(held) + len(updated) <= binding["candidate_count"]
                    and type(result.get("emitted_count")) is int and result["emitted_count"] == len(updated)
                    and type(result.get("held_count")) is int and result["held_count"] == len(held)
                    and result.get("source_held_count") == binding.get("source_held_count")
                    and result.get("candidate_count") == binding.get("candidate_count")
                    and result.get("receipt_warnings", []) == binding.get("receipt_warnings", [])
                    and result.get("artifact_sha256") == artifact.get("sha256"))
                if not proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "existing_parents_fields_filled", "qualification": "qualified_partial_subset",
                    "partial": True, "whole_source_coverage": False, "emitted_count": len(updated),
                    "held_count": len(held), "source_held_count": binding["source_held_count"],
                    "candidate_count": binding["candidate_count"],
                    "receipt_warnings": binding.get("receipt_warnings", []),
                    "visibility_limitation": "active existing parents only; fills 12 fields; pricing, new children and unsupported fields are not saved; new listing IDs and ambiguous or stale identities are held; private source evidence is not a durable history"}
                qualified.append((source, len(updated), checkpoint, unit, 0, summary, None))
                continue
            if franklin_partial_candidate:
                from reporting.partial_qualification import partial_member_report_matches, franklin_partial_child

                binding = source_binding if isinstance(source_binding, dict) else {}
                artifact = source_artifact if isinstance(source_artifact, dict) else {}
                ingest = checkpoint.get("ingest")
                ingest = ingest if isinstance(ingest, dict) else {}
                count = binding.get("emitted_count")
                proven = (checkpoint.get("state") == "ingested"
                        and type(ingest.get("rc")) is int
                        and ingest["rc"] == 0
                        and parent_entry.get("state") == "qualified_partial_subset"
                        and franklin_partial_child(child)
                        and partial_member_report_matches(validation, checkpoint, source, run_id)
                        and result.get("qualification") == "qualified_partial_subset"
                        and result.get("partial") is True and result.get("whole_source_coverage") is False
                        and type(count) is int and 0 <= count <= 500000
                        and type(result.get("emitted_count")) is int and type(result.get("held_count")) is int
                        and result.get("emitted_count") == count and result.get("held_count") == binding.get("held_count")
                        and result.get("buildout_pending") == binding.get("buildout_pending")
                        and result.get("held_observations") == binding.get("held_observations")
                        and result.get("identity_uncertainty") == binding.get("identity_uncertainty")
                        and result.get("artifact_sha256") == artifact.get("sha256")
                        and type(artifact.get("bytes")) is int and 0 < artifact["bytes"] <= MAX_ARTIFACT_BINDING_BYTES)
                if not proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "generation_exact_verified_subset", "qualification": "qualified_partial_subset",
                           "partial": True, "whole_source_coverage": False, "emitted_count": count,
                           "held_count": binding["held_count"], "buildout_pending": binding["buildout_pending"],
                           "held_observations": binding["held_observations"],
                           "identity_uncertainty": binding["identity_uncertainty"]}
                qualified.append((source, count, checkpoint, unit, 0, summary, None))
                continue
            if lyon_partial_candidate:
                from reporting.partial_qualification import partial_member_report_matches, lyon_partial_child

                binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
                artifact = checkpoint.get("artifact") or {}
                count = binding.get("emitted_count")
                proven = (checkpoint.get("state") == "ingested"
                        and type((checkpoint.get("ingest") or {}).get("rc")) is int
                        and checkpoint["ingest"]["rc"] == 0
                        and parent_entry.get("state") == "qualified_partial_subset"
                        and lyon_partial_child(child)
                        and partial_member_report_matches(validation, checkpoint, source, run_id)
                        and result.get("qualification") == "qualified_partial_subset"
                        and result.get("partial") is True and result.get("whole_source_coverage") is False
                        and type(count) is int and 0 <= count <= 500000
                        and type(result.get("emitted_count")) is int and type(result.get("held_count")) is int
                        and result.get("emitted_count") == count and result.get("held_count") == binding.get("held_count")
                        and result.get("artifact_sha256") == artifact.get("sha256")
                        and type(artifact.get("bytes")) is int and 0 < artifact["bytes"] <= MAX_ARTIFACT_BINDING_BYTES)
                if not proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "generation_exact_verified_subset", "qualification": "qualified_partial_subset",
                           "partial": True, "whole_source_coverage": False,
                           "emitted_count": count, "held_count": binding["held_count"]}
                qualified.append((source, count, checkpoint, unit, 0, summary, None))
                continue
            if colliers_partial_candidate:
                from reporting.partial_qualification import partial_member_report_matches, colliers_partial_child


                binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
                artifact = checkpoint.get("artifact") or {}
                readback = checkpoint.get("readback") or {}
                count = binding.get("emitted_count")
                proven = (checkpoint.get("state") == "ingested"
                        and type((checkpoint.get("ingest") or {}).get("rc")) is int
                        and checkpoint["ingest"]["rc"] == 0
                        and parent_entry.get("state") == "qualified_partial_subset"
                        and colliers_partial_child(child)
                        and partial_member_report_matches(validation, checkpoint, source, run_id)
                        and result.get("qualification") == "qualified_partial_subset"
                        and result.get("partial") is True and result.get("whole_source_coverage") is False
                        and type(count) is int and 0 <= count <= 500000
                        and type(result.get("emitted_count")) is int and type(result.get("held_count")) is int
                        and result.get("emitted_count") == count
                        and result.get("held_count") == binding.get("held_count")
                        and result.get("artifact_sha256") == artifact.get("sha256")
                        and type(artifact.get("bytes")) is int and 0 < artifact["bytes"] <= MAX_ARTIFACT_BINDING_BYTES
                        and readback.get("kind") == "colliers_partial_window")
                held_count = binding["held_count"] if proven else None
                windows = checkpoint.get("partial_windows")
                if proven and isinstance(windows, list) and windows:

                    from cre_checkpoint_series import pipeline_source_qualified

                    verified_windows = [entry for entry in windows if entry.get("state") == "verified"]
                    proven = (colliers_journal_valid
                        and unit_memberships[source] == [entry.get("unit_id") for entry in verified_windows]
                        and pipeline_source_qualified(child, source, run_dir=selected / run_relative,
                            parent_started_at=parent["started_at"], parent_finished_at=parent["finished_at"],
                            parent_attempts=parent_entry["attempts"]))
                    if proven:
                        count = sum(entry["result"]["emitted_count"] for entry in verified_windows)
                        held_count = sum(entry["result"]["held_count"] if entry["state"] == "verified"
                            else entry["checkpoint"]["colliers_partial_worker"]["completion"]["held"]
                            for entry in windows)
                if not proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                from cre_colliers_partial_checkpoint import partial_window_terminal_stop
                terminal_stop = partial_window_terminal_stop(checkpoint)
                if terminal_stop != result.get("terminal_stop"):
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "generation_exact_verified_subset", "qualification": "qualified_partial_subset",
                           "partial": True, "whole_source_coverage": False,
                           "emitted_count": count, "held_count": held_count,
                           **({"terminal_stop": terminal_stop} if terminal_stop else {})}
                breakdown = {"sale": count, "lease": 0, "both": 0,
                             "measurement": "current_staged_inventory_transaction_types"}
                qualified.append((source, count, checkpoint, unit, 0, summary, breakdown))
                continue
            if buildout_partition_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches
                from reporting.partial_qualification import buildout_partial_child

                partition = source_readback.get("buildout_partition_proof") if isinstance(source_readback, dict) else None
                recovery = checkpoint.get("ingest_recovery")
                if not (
                    buildout_partial_child(child, source)
                    and checkpoint.get("state") == "ingested"
                    and type(source_ingest.get("rc")) is int
                    and (source_ingest["rc"] == 0 or (
                        source_ingest.get("recovered_from_exact_readback") is True
                        and isinstance(recovery, dict)
                        and recovery.get("readback_ok") is True
                        and recovery.get("artifact_run_job_match_ok") is True
                    ))
                    and result.get("qualification") == "qualified_partial_subset"
                    and result.get("partial") is True and result.get("whole_source_coverage") is False
                    and result.get("emitted_count") == partition["emitted_count"]
                    and result.get("held_count") == partition["held_count"]
                    and source_artifact.get("path") == f"sources/{source}.json"
                    and source_artifact.get("rejected_by_ingest") == 0
                    and result.get("artifact_sha256") == partition["artifact_sha256"]
                    and _pipeline_member_report_matches(validation, checkpoint, source, run_id)
                ):
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {
                    "measurement": "generation_exact_verified_subset",
                    "qualification": "qualified_partial_subset",
                    "partial": True, "whole_source_coverage": False,
                    "inventory_count": partition["staged_count"],
                    "emitted_count": partition["emitted_count"], "held_count": partition["held_count"],
                }
                breakdown = {name: partition[f"{name}_count"] for name in ("sale", "lease", "both")}
                breakdown["measurement"] = "current_staged_inventory_transaction_types"
                qualified.append((source, partition["emitted_count"], checkpoint, unit, 0, summary, breakdown))
                continue
            if essex_partial_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches
                from cre_essex_identity import positive_child

                try:
                    proof = checkpoint["gate"]["current_inventory_proof"]
                    count = proof["emitted_count"]
                    proved = (positive_child(child) and checkpoint.get("state") == "ingested"
                              and type(checkpoint["ingest"]["rc"]) is int and checkpoint["ingest"]["rc"] == 0
                              and parent_entry.get("state") == "qualified_partial_subset"
                              and result.get("qualification") == "qualified_partial_subset"
                              and result.get("partial") is True and result.get("whole_source_coverage") is False
                              and all(result.get(key) == proof[key] for key in ("held_count", "emitted_count"))
                              and type(count) is int and 0 < count <= 500000
                              and _pipeline_member_report_matches(validation, checkpoint, source, run_id))
                except (KeyError, TypeError, ValueError, AttributeError):
                    proved = False
                if not proved:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                summary = {"measurement": "generation_exact_verified_subset", "qualification": "qualified_partial_subset",
                           "partial": True, "whole_source_coverage": False, "whole_lease_coverage": "proved",
                           "inventory_count": proof["staged_count"], "emitted_count": count, "held_count": proof["held_count"]}
                breakdown = {"sale": count, "lease": 0, "both": 0,
                             "measurement": "current_staged_inventory_transaction_types"}
                qualified.append((source, count, checkpoint, unit, 0, summary, breakdown))
                continue
            source_summary = jll_breakdown = None
            if jll_partial_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches, jll_partial_child

                try:
                    artifact, readback = checkpoint["artifact"], checkpoint["readback"]
                    count = readback["expected_staged_unique"]
                    jll_proven = (
                        checkpoint.get("state") == "ingested"
                        and isinstance(checkpoint.get("ingest"), dict)
                        and type(checkpoint["ingest"].get("rc")) is int
                        and checkpoint["ingest"]["rc"] == 0
                        and parent_entry.get("state") == "qualified_partial_subset"
                        and jll_partial_child(child)
                        and checkpoint["gate"]["current_inventory_proof"].get("excluded_source_identities") == "unknown"
                        and _pipeline_member_report_matches(validation, checkpoint, source, run_id)
                        and type(count) is int and 0 < count <= 500000
                        and isinstance(artifact.get("sha256"), str)
                        and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"])
                        and type(artifact.get("bytes")) is int
                        and 0 < artifact["bytes"] <= MAX_ARTIFACT_BINDING_BYTES
                        and result.get("artifact_sha256") == artifact["sha256"]
                        and readback.get("kind") == "jll_investor_partial"
                        and artifact.get("path") == f"sources/{source}.json"
                        and artifact.get("rejected_by_ingest") == 0
                    )
                    if jll_proven:
                        inventory_only = _verified_inventory_only(source, artifact, readback, child["started_at"])
                        source_summary = _subset_summary_fields(child, source, count)
                        jll_breakdown = _jll_emitted_breakdown(child, source, count)
                        require(source_summary.get("partial") is True and jll_breakdown is not None)
                        require(artifact["staged_unique"] == _artifact_expected_count(child, source, count))
                except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                    jll_proven = False
                if not jll_proven:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
            else:
                require(checkpoint.get("state") == "ingested")
                require(interra_proven or (
                    type(checkpoint.get("ingest", {}).get("rc")) is int and checkpoint["ingest"]["rc"] == 0
                ))
                artifact, readback = checkpoint["artifact"], checkpoint["readback"]
            count = readback["expected_staged_unique"]
            artifact_sha = artifact.get("sha256")
            artifact_bytes = artifact.get("bytes")
            require(type(count) is int and 0 < count <= 500000)
            require(
                isinstance(artifact_sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", artifact_sha)
                and type(artifact_bytes) is int
                and 0 < artifact_bytes <= MAX_ARTIFACT_BINDING_BYTES
                and result.get("artifact_sha256") == artifact_sha
            )
            try:
                expected_artifact_count = _artifact_expected_count(child, source, count)
            except (KeyError, TypeError, ValueError):
                failed.append(source)
                unverifiable.append(source)
                continue
            require(
                readback.get("ok") is True
                and (readback.get("latest_inventory_batch_active") == count
                 or (source == "jll-investor" and readback.get("kind") == "jll_investor_partial"
                     and readback.get("observation", {}).get("expected") == count))
                and readback.get("generation_id") == run_id
                and artifact.get("path") == f"sources/{source}.json"
                and artifact.get("staged_unique") == expected_artifact_count
                and artifact.get("rejected_by_ingest") == 0
            )
            if colliers_main_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches

                held = colliers_main_held_summary(checkpoint, run_id, result=result)
                try:
                    proved = held is not None and _pipeline_member_report_matches(
                        validation, checkpoint, source, run_id,
                    )
                except (AttributeError, KeyError, TypeError, ValueError):
                    proved = False
                if not proved:
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                source_summary = {"measurement": "generation_exact_verified_subset", **held}
            if cushman_partial_candidate:
                from cre_checkpoint_series import _pipeline_member_report_matches
                from cushman.partial import qualified_summary

                partial = qualified_summary(checkpoint, run_id, result=result)
                if (parent_entry.get("state") != "qualified_partial_subset" or partial is None
                        or not _pipeline_member_report_matches(validation, checkpoint, source, run_id)):
                    failed.append(source)
                    unverifiable.append(source)
                    continue
                source_summary = {"measurement": "generation_exact_verified_subset", **partial}
            if not jll_partial_candidate:
                inventory_only = _verified_inventory_only(
                    source, artifact, readback, child["started_at"]
                )
            qualified.append((source, count, checkpoint, unit, inventory_only, source_summary, jll_breakdown))

        recheck_evidence()

        result_rows = []
        total_artifact_bytes = 0
        for source, count, checkpoint, unit, inventory_only, source_summary, jll_breakdown in qualified:
            row = {"source_key": source, "verified_listings": count}
            row.update(source_summary if source_summary is not None else _subset_summary_fields(child, source, count))
            if inventory_only:
                row["verified_inventory_only"] = inventory_only
            breakdown = None
            started_breakdown = time.monotonic()
            artifact = checkpoint["artifact"]
            breakdown_basis = "none"
            breakdown_reason = "staging_stats_absent"
            staged_stats = artifact.get("transaction_breakdown")
            if source in {"lyon-stahl", "franklin-street", "nai-global"} and row.get("partial") is True:
                breakdown_reason = "source_membership_not_transaction_authority"
            elif source == "interra-realty" and row.get("partial") is True:
                breakdown = {
                    "sale": count, "lease": 0, "both": 0,
                    "measurement": "current_staged_inventory_transaction_types",
                }
                breakdown_basis = "bound_emitted_partition"
                breakdown_reason = None
            elif source == "matthews" and row.get("partial") is True:
                breakdown = _matthews_updated_breakdown(checkpoint)
                breakdown_basis = "bound_emitted_partition" if breakdown else "none"
                breakdown_reason = None if breakdown else "updated_transactions_unavailable"
            elif jll_breakdown is not None:
                breakdown = jll_breakdown
                breakdown_basis = "bound_emitted_partition"
                breakdown_reason = None
            elif _daum_unknown_breakdown(child, source, count) is not None:
                breakdown = _daum_unknown_breakdown(child, source, count)
                breakdown_basis = "bound_emitted_partition"
                breakdown_reason = None
            elif _pyramid_emitted_breakdown(child, source, count) is not None:
                breakdown = _pyramid_emitted_breakdown(child, source, count)
                breakdown_basis = "bound_emitted_partition"
                breakdown_reason = None
            elif staged_stats is not None:
                try:
                    breakdown = _staged_transaction_breakdown(
                        artifact, source, count, run_id
                    )
                    breakdown_basis = "artifact_staging_statistics"
                    breakdown_reason = None
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    IndexError,
                    AttributeError,
                    safe.StopRefused,
                ):
                    breakdown_reason = "staging_stats_invalid"
            else:
                try:
                    artifact_bytes = artifact.get("bytes")
                    artifact_sha = artifact.get("sha256")
                    require(
                        type(artifact_bytes) is int
                        and 0 < artifact_bytes <= MAX_TRANSACTION_ARTIFACT_BYTES
                        and isinstance(artifact_sha, str)
                        and re.fullmatch(r"[0-9a-f]{64}", artifact_sha)
                    )
                    total_artifact_bytes += artifact_bytes
                    require(total_artifact_bytes <= MAX_TRANSACTION_ARTIFACT_BYTES)
                    require(
                        time.monotonic() - summary_started
                        <= TRANSACTION_BREAKDOWN_BUDGET_SECONDS
                    )
                    sources_fd = directory(child_fd, "sources")
                    raw, observed = safe._read_at(
                        sources_fd,
                        f"{source}.json",
                        limit=MAX_TRANSACTION_ARTIFACT_BYTES,
                    )
                    snapshots.append(
                        (
                            sources_fd,
                            f"{source}.json",
                            MAX_TRANSACTION_ARTIFACT_BYTES,
                            raw,
                        )
                    )
                    require(observed.st_size == artifact_bytes)
                    require(hashlib.sha256(raw).hexdigest() == artifact_sha)
                    data = json.loads(raw)
                    freshness = data.get("runMeta", {}).get("freshness")
                    require(
                        isinstance(freshness, dict)
                        and freshness.get("generationId") == run_id
                        and 0
                        <= time.time() - timestamp(data["runMeta"]["finishedAt"])
                        <= 86400
                    )
                    breakdown = _derive_transaction_breakdown(
                        data,
                        source,
                        count,
                        data.get("runMeta", {}).get("finishedAt"),
                        summary_started + TRANSACTION_BREAKDOWN_BUDGET_SECONDS,
                    )
                    require(
                        breakdown["sale"] + breakdown["lease"] - breakdown["both"]
                        == count
                    )
                    breakdown_basis = "bounded_artifact_read"
                    breakdown_reason = None
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    IndexError,
                    AttributeError,
                    safe.StopRefused,
                ):
                    breakdown_reason = "bounded_artifact_unavailable"
            row["transaction_breakdown_status"] = _breakdown_status(
                breakdown, breakdown_basis, breakdown_reason, started_breakdown
            )
            if breakdown is not None:
                row["transaction_breakdown"] = breakdown
            if row.get("partial") is True and source not in {
                "lyon-stahl", "franklin-street", "nai-global", "cushman-wakefield", "matthews",
            }:
                require(breakdown is not None)
            result_rows.append(row)
        recheck_evidence()
        failed_sources = [s for s in selected_sources if s in set(failed)]
        pending_sources = [s for s in selected_sources if s in set(pending)]
        qualified_subset_sources = [row["source_key"] for row in result_rows if row.get("partial") is True]
        complete = (
            not qualified_subset_sources
            and             pipeline_status == "complete"
            and not failed_sources
            and not pending_sources
            and len(qualified) == len(selected_sources)
            and parent.get("status") == "complete"
        )
        return {
            "schema_version": 1,
            "verified": True,
            "collector_git_sha": expected_sha,
            "windows_admission_unix_ms": windows_admission_ms,
            "series_id": selected.name,
            "invocation_id": invocation,
            "run_id": run_id,
            "selected_source_keys": selected_sources,
            "per_source_summaries": result_rows,
            "qualified_subset_source_keys": qualified_subset_sources,
            "failed_source_keys": failed_sources,
            "unverifiable_source_keys": [s for s in selected_sources if s in set(unverifiable)],
            "pending_source_keys": pending_sources,
            "complete": complete,
            "local_settlement": "confirmed",
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series-directory", required=True)
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--source")
    source_group.add_argument("--pipeline-source-keys")
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--windows-admission-unix-ms", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        if args.pipeline_source_keys is not None:
            result = verified_pipeline_summary(
                args.series_directory,
                args.pipeline_source_keys.split(","),
                args.expected_sha,
                args.windows_admission_unix_ms,
            )
        else:
            result = verified_summary(
                args.series_directory,
                args.source,
                args.expected_sha,
                args.windows_admission_unix_ms,
            )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        safe.StopRefused,
    ):
        result = {"schema_version": 1, "verified": False}
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
