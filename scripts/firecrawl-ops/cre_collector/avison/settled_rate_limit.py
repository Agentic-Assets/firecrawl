"""Recover only already validated detail observations after a settled HTTP 429."""

import hashlib
import json
from collections import defaultdict

from source_evidence.automatic import _read_private

RATE_LIMIT_EXITS = (74, 100)
RATE_LIMIT_DETAIL_ERROR = "Error: Avison Young detail returned HTTP 429"


def read_capture(run_dir, attempt, *, maximum):
    if attempt.get("rc") not in RATE_LIMIT_EXITS:
        return None
    relative = f"avison-young-partial/attempt-{attempt['number']}.jsonl"
    path = run_dir / relative
    if (attempt.get("avison-young_partial", {}).get("path") != relative or path.parent.is_symlink()
            or path.resolve().parent != run_dir.resolve() / "avison-young-partial"):
        raise ValueError("Avison rate-limited capture path differs")
    return _read_private(path, maximum)


def recover_capture(data, spool, manifest, attempt, *, started, finished):
    from avison.partition import PRIVATE_LIMIT, SOURCE, TENURES, _clock, _id

    receipt = attempt["avison-young_partial"]
    entries = data["sources"]
    if (not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries)
            or [item.get("transaction") for item in entries] != list(TENURES)
            or any(item.get("sourceKey") != SOURCE or item.get("supported") is not True for item in entries)
            or entries[-1].get("error") != RATE_LIMIT_DETAIL_ERROR
            or receipt.get("state") != "sealed_local" or receipt.get("outcome") != "source_error"
            or receipt.get("coverage") != "unverified"
            or receipt.get("main_sha256") != attempt.get("rejected_artifact_sha256")
            or len(spool) > PRIVATE_LIMIT or len(spool) != receipt.get("bytes")
            or hashlib.sha256(spool).hexdigest() != receipt.get("sha256")):
        raise ValueError("Avison settled rate-limit evidence differs")

    lines = iter(spool.splitlines())
    raw_header = next(lines, None)
    if raw_header is None or json.loads(raw_header) != {
        "schema": "avison-young-partial-pages/v1", "sourceKey": SOURCE,
        "generation": manifest["run_id"], "attempt": attempt["number"],
    }:
        raise ValueError("Avison rate-limited capture owner differs")

    pages = defaultdict(dict)
    outcomes = {}
    count = 0
    previous_observed_at = started
    for raw in lines:
        count += 1
        record = json.loads(raw)
        tx, page, kind = record.get("transaction"), record.get("page"), record.get("kind")
        documents = record.get("documents")
        observed_at = _clock(record["observedAt"])
        if (tx not in TENURES or type(page) is not int or page < 1
                or type(record.get("pass")) is not int or record["pass"] != 1
                or tx in outcomes or (tx == "lease" and "sale" not in outcomes)
                or not isinstance(documents, list) or any(not isinstance(item, dict) for item in documents)
                or not previous_observed_at <= observed_at <= finished):
            raise ValueError("Avison rate-limited capture record differs")
        previous_observed_at = observed_at
        if kind == "validated_detail" and len(documents) == 1 and page - 1 not in pages[tx]:
            detail = documents[0]
            if detail.get("transactionMode") != tx or not started <= _clock(detail["detailObservedAt"]) <= observed_at:
                raise ValueError("Avison rate-limited detail scope or time differs")
            pages[tx][page - 1] = detail
        elif kind == "detail_outcomes" and page == 1 and documents:
            outcomes[tx] = documents
        else:
            raise ValueError("Avison rate-limited capture position differs")
    if count != receipt.get("observationRecords") or set(outcomes) != set(TENURES):
        raise ValueError("Avison rate-limited capture coverage differs")

    positions, listings = [], []
    for tx in TENURES:
        indexed = pages[tx]
        observed = outcomes[tx]
        validated = [index for index, entry in enumerate(observed) if entry.get("state") == "validated"]
        ordinals = [entry.get("sourceOrdinal") for entry in observed]
        held = [entry for entry in observed if entry.get("state") != "validated"]
        validated_ordinals = {ordinals[index] for index in validated}
        held_ordinals = {entry.get("sourceOrdinal") for entry in held}
        if (set(validated) != set(indexed) or any(type(ordinal) is not int or ordinal < 0 for ordinal in ordinals)
                or len(validated_ordinals) != len(validated) or len(held_ordinals) != len(held)
                or any(entry["sourceOrdinal"] in validated_ordinals
                       and (entry.get("state") != "failed" or entry.get("reason") not in
                            ("selection_unclassified", "conflicting_inventory_owner")) for entry in held)):
            raise ValueError("Avison validated rate-limited positions differ")
        rows = [indexed[index] for index in validated]
        identifiers = [_id(row.get("id")) for row in rows]
        if identifiers != [_id(observed[index].get("id")) for index in validated]:
            raise ValueError("Avison validated rate-limited identities differ")
        clocks = {row["inventoryObservedAt"] for row in rows}
        clocks.update(entry["feedObservation"]["observedAt"] for entry in held)
        if len(clocks) != 1:
            raise ValueError("Avison rate-limited inventory clock differs")
        capture = {"schema": "avison-young-held-inventory-v1", "transaction": tx,
                   "generationId": manifest["run_id"], "inventoryObservedAt": clocks.pop(),
                   "observedPositions": len(observed), "validatedIds": identifiers,
                   "validatedOrdinals": [ordinals[index] for index in validated], "held": held}
        positions.append({"sourceKey": SOURCE, "transaction": tx, "supported": True,
                          "truncated": True, "listingsCollected": len(rows), "retainedObservations": [capture]})
        listings.extend(rows)
    return {**data, "sources": positions, "listings": listings, "totalListings": len(listings)}
