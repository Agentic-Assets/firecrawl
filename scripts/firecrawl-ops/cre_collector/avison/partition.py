"""Qualify exact Avison collector observations for positive-only persistence."""

import copy
import hashlib
import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from cre_ingest import (
    STAGE_VALUE_DOMAINS,
    merge_rows,
    parse_strict_freshness_timestamp,
    stage_json_value,
    to_row,
)

from avison.settled_rate_limit import RATE_LIMIT_EXITS, recover_capture

SOURCE = "avison-young"
SCHEMA = "avison-young-verified-peers-v1"
SCOPE = "avison_positive_only_v1"
VERDICT = "ok_additive_verified_subset"
PRIVATE_LIMIT = 256 * 1024 * 1024
TENURES = ("sale", "lease")


def _id(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) <= 9007199254740991 else None


def _owned_url(value):
    if not isinstance(value, str) or not value.startswith("https://") or any(ord(c) < 33 for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.username is not None or parsed.password is not None or parsed.port is not None:
            return None
    except ValueError:
        # A malformed URL cannot establish ownership. Other aliases and the
        # row's native ID still participate, and the held evidence stays intact.
        return None
    host = parsed.hostname or ""
    path = parsed.path.rstrip("/")
    if host.endswith(".sharplaunch.com") or (host == "www.avisonyoung.us" and path.startswith("/properties/")):
        # URL roles may be linked with tracking suffixes on the active feed.
        # This key identifies potential ownership conflicts, never a rewrite.
        return "https://" + host + path
    return None


def _urls(row):
    return {key for value in (row.get("url"), row.get("external_url")) if (key := _owned_url(value))}


def _clock(value):
    return parse_strict_freshness_timestamp(value, field="Avison observation clock")


def _sealed_attempt(manifest, attempt, *, rate_limited):
    config = manifest["config"]
    if (config.get("additive") is not True or config.get("mark_missing") is not False
            or config.get("status_activation") is not False or config.get("transactions") != list(TENURES)
            or config.get("max_items") != 0 or SOURCE not in config.get("sources", [])
            or manifest.get("collector_git_dirty") is not False
            or not re.fullmatch(r"[0-9a-f]{40}", manifest.get("collector_git_sha", ""))
            or type(attempt.get("rc")) is not int or attempt["rc"] not in (RATE_LIMIT_EXITS if rate_limited else (72, 102))
            or attempt.get("rejected_artifact") != f"rejected/{SOURCE}-attempt-{attempt.get('number')}.json"
            or type(attempt.get("number")) is not int or attempt["number"] < 1 or not attempt.get("finished_at")):
        raise ValueError("Avison unsettled or incompatible checkpoint")
    return _clock(manifest["started_at"]), _clock(attempt["started_at"]), _clock(attempt["finished_at"])


def project(raw, manifest, attempt, *, now=None, spool=None):
    """From a settled private producer result, exclude all conflicted IDs and URL peers."""
    rate_limited = spool is not None
    generation, start, finish = _sealed_attempt(manifest, attempt, rate_limited=rate_limited)
    digest = hashlib.sha256(raw).hexdigest()
    if digest != attempt.get("rejected_artifact_sha256") or len(raw) > PRIVATE_LIMIT:
        raise ValueError("Avison rejected producer bytes changed")
    data = json.loads(raw)
    meta = data["runMeta"]
    fresh = meta["freshness"]
    started, finished = _clock(meta["startedAt"]), _clock(meta["finishedAt"])
    now = now or datetime.now(UTC)
    if (meta.get("mode") != "partial" or meta.get("evidenceOnly") is not True
            or meta.get("evidencePurpose") != "avison_young_inventory_holds"
            or meta.get("terminalCaptureFailure") or meta.get("transactions") != list(TENURES)
            or meta.get("maxItemsPerSource") is not None or fresh.get("requireFreshDetails") is not False
            or fresh.get("requireFreshPropertyDetails") is not True
            or fresh.get("generationId") != manifest["run_id"]
            or _clock(fresh["generationStartedAt"]) != generation
            or not generation <= start <= started <= finished
            or not start <= finish <= now + timedelta(minutes=5)
            or finished > finish + timedelta(seconds=1)
            or finished < now - timedelta(hours=24)):
        raise ValueError("Avison producer scope, clock or freshness differs")
    if rate_limited:
        data = recover_capture(data, spool, manifest, attempt, started=started, finished=finished)
    entries = data["sources"]
    if (not isinstance(entries, list) or len(entries) != len(TENURES)
            or any(not isinstance(item, dict) or item.get("sourceKey") != SOURCE
                   or item.get("supported") is not True or item.get("error") for item in entries)
            or [item.get("transaction") for item in entries] != list(TENURES)):
        raise ValueError("Avison source pass failed or is missing")
    rows = data["listings"]
    if not isinstance(rows, list) or not rows or data.get("totalListings") != len(rows) or not isinstance(data["brokers"], list):
        raise ValueError("Avison listing or broker collection differs")
    by_tx = defaultdict(list)
    by_id = defaultdict(list)
    owners = defaultdict(set)
    held_ids, held_urls, held_positions = set(), set(), set()
    held_states = {"failed", "required_detail_404"}
    if rate_limited:
        held_states.add("unattempted")
    validated_positions = {}
    for row in rows:
        tx = row.get("transactionMode")
        raw_row = row.get("rawSharpLaunch")
        provenance = row.get("freshnessProvenance", {})
        native = _id(row.get("id"))
        inventory, detail = _clock(row.get("inventoryObservedAt")), _clock(row.get("detailObservedAt"))
        if (row.get("sourceKey") != SOURCE or tx not in TENURES or native is None or not isinstance(raw_row, dict)
                or _id(raw_row.get("id")) != native or raw_row.get("status") != "active"
                or row.get("inventoryOnly") is not None or row.get("detailError") or row.get("detailUnavailable")
                or provenance.get("generationId") != manifest["run_id"]
                or provenance.get("cacheDisposition") != "live" or provenance.get("detailScope") != "detail_page"
                or not started <= inventory <= detail <= finished):
            raise ValueError("Avison emitted listing lacks current detail identity")
        owned_urls = _urls(raw_row)
        if _owned_url(row.get("url")) not in owned_urls or _owned_url(row.get("canonicalUrl")) not in owned_urls:
            held_ids.add(native)
        for url in owned_urls:
            owners[url].add(native)
        by_tx[tx].append(row)
        by_id[native].append(row)
    for entry in entries:
        tx = entry["transaction"]
        ids = [_id(row["id"]) for row in by_tx[tx]]
        if len(ids) != len(set(ids)) or type(entry.get("listingsCollected")) is not int or entry["listingsCollected"] != len(ids):
            raise ValueError("Avison emitted transaction count differs")
        observations = entry.get("retainedObservations")
        if entry.get("truncated") is False and observations is None and entry.get("totalAvailableOnSource") == len(ids):
            continue
        if entry.get("truncated") is not True or not isinstance(observations, list) or len(observations) != 1:
            raise ValueError("Avison partial pass lacks the producer receipt")
        receipt = observations[0]
        total, selected = receipt.get("inventoryRows"), receipt.get("selectedRows")
        held = receipt.get("held")
        ordinals = receipt.get("validatedOrdinals")
        if rate_limited:
            count_valid = isinstance(held, list) and receipt.get("observedPositions") == len(ids) + len(held)
        else:
            count_valid = (type(total) is int and type(selected) is int and 0 <= len(ids) <= selected <= total
                           and bool(held))
        if (receipt.get("schema") != "avison-young-held-inventory-v1" or receipt.get("transaction") != tx
                or receipt.get("generationId") != manifest["run_id"] or receipt.get("validatedIds") != ids
                or not started <= _clock(receipt.get("inventoryObservedAt")) <= finished
                or not count_valid or not isinstance(held, list)):
            raise ValueError("Avison held receipt differs")
        if (not isinstance(ordinals, list) or len(ordinals) != len(ids)
                or any(type(ordinal) is not int or ordinal < 0
                       or (not rate_limited and ordinal >= total) for ordinal in ordinals)
                or len(set(ordinals)) != len(ordinals)):
            raise ValueError("Avison validated source positions differ")
        rows_by_ordinal = dict(zip(ordinals, by_tx[tx], strict=True))
        validated_positions.update({(tx, native): ordinal for native, ordinal in zip(ids, ordinals, strict=True)})
        for hold in held:
            ordinal = hold.get("sourceOrdinal")
            state = hold.get("state")
            proof = hold.get("feedObservation")
            if (type(ordinal) is not int or ordinal < 0 or (not rate_limited and ordinal >= total)
                    or state not in held_states
                    or not isinstance(proof, dict) or proof.get("state") == "retention_failed"
                    or proof.get("sourceKey") != SOURCE or proof.get("qualification") != "unverified"
                    or proof.get("observedAt") != receipt["inventoryObservedAt"]):
                # Without this observation there could be a hidden owner of a
                # peer URL. Keep the original privately and refuse admission.
                raise ValueError("Avison held owner evidence is unavailable")
            original = json.loads(proof["sourceRowJson"])
            if ordinal in rows_by_ordinal and original != rows_by_ordinal[ordinal]["rawSharpLaunch"]:
                raise ValueError("Avison held and validated observations differ at the same source position")
            native = _id(hold.get("id"))
            if isinstance(original, dict):
                original_id = _id(original.get("id"))
                if native is not None and original_id != native:
                    raise ValueError("Avison held identity differs from source")
                if original_id is not None:
                    held_ids.add(original_id)
                held_urls.update(_urls(original))
            held_positions.add((tx, ordinal))
    if not held_positions:
        raise ValueError("Avison producer reported no held positions")
    for url, ids in owners.items():
        if url in held_urls or len(ids) != 1:
            held_ids.update(ids)
    for native, paired in by_id.items():
        if len(paired) == 2 and _urls(paired[0]["rawSharpLaunch"]) != _urls(paired[1]["rawSharpLaunch"]):
            held_ids.add(native)
    surviving = [row for row in rows if _id(row["id"]) not in held_ids]
    # A validated row may already have a same-pass held receipt for ambiguous
    # tenure. Count that source position once and count the other pass separately.
    added_holds = 0
    for row in rows:
        native = _id(row["id"])
        if native in held_ids:
            tx = row["transactionMode"]
            if (tx, validated_positions.get((tx, native))) not in held_positions:
                added_holds += 1
    if not surviving:
        raise ValueError("Avison has no independently owned writable peers")
    qualified_sources = [
        dict(entry, truncated=True, listingsCollected=sum(row["transactionMode"] == tx for row in surviving))
        for entry, tx in zip(entries, TENURES, strict=True)
    ]
    for entry in qualified_sources:
        entry.pop("retainedObservations", None)
        entry.pop("partialCapture", None)
    derived_meta = copy.deepcopy(meta)
    for flag in ("evidenceOnly", "evidencePurpose"):
        derived_meta.pop(flag)
    derived_meta["mode"] = "full"
    capture_binding = ({"sourceRateLimited": True, "sourceSpoolSha256": attempt["avison-young_partial"]["sha256"]}
                       if rate_limited else {})
    return {"schema": SCHEMA, "sourceArtifactSha256": digest,
            **capture_binding,
            "sourceHeldOccurrences": len(held_positions) + added_holds,
            "heldProviderIds": sorted(held_ids), "runMeta": derived_meta,
            "sources": qualified_sources, "listings": surviving, "brokers": data["brokers"],
            "totalListings": len(surviving)}


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def stage(data):
    """Use the ordinary Avison normalizer and exact sale/lease merge."""
    if data.get("schema") != SCHEMA or not data.get("listings"):
        raise ValueError("Avison derived artifact is missing")
    staged = {}
    brokers = dict(enumerate(data["brokers"]))
    for row in data["listings"]:
        mapped = to_row(copy.deepcopy(row), brokers, data["runMeta"]["finishedAt"])
        native = _id(row.get("id"))
        if (not mapped or native is None or mapped.get("slug") != SOURCE or mapped.get("external_id") != native
                or not _owned_url(mapped.get("source_url")) or not _owned_url(mapped.get("canonical_url"))
                or mapped.get("transaction_type") not in {"sale", "lease", "sale_or_lease"}):
            raise ValueError("Avison staging identity changed")
        # jsonb_populate_record requires integer tokens for PostgreSQL integer columns.
        for column in STAGE_VALUE_DOMAINS:
            if column in mapped:
                mapped[column] = stage_json_value(column, mapped[column])
        current = staged.get(native)
        if current is not None:
            if current["source_url"] != mapped["source_url"] or current["canonical_url"] != mapped["canonical_url"]:
                raise ValueError("Avison staged sale and lease URL differs")
            mapped = merge_rows(current, mapped)
        staged[native] = mapped
    return [staged[key] for key in sorted(staged)]
