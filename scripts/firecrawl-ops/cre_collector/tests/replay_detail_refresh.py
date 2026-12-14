"""Offline, aggregate-only comparison of consecutive collector artifacts (AGENTIC-6961).

No queue, HTTP, credentials, or database. CBRE already has the entire detail
in its inventory. Only the cost of projecting that inventory can be saved.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path
from time import process_time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cre_guarded_tier import MAX_MONITOR_ARTIFACT_BYTES, MONITOR_EXCLUDED
from cre_ingest import parse_strict_freshness_timestamp, to_row

# Fixed comparison parameters, not runtime settings.
AGE = timedelta(days=1)
ROTATION = 10
CLOCKS = {"inventoryObservedAt", "detailObservedAt", "freshnessProvenance"}


def reason(key, prior, current, at, cycle, *, complete):
    """Input is only current inventory plus the *previous* refresh state."""
    if not prior:
        return "first"
    if prior.get("absent"):
        return "returning"
    if prior.get("failed"):
        return "retry"
    if prior["identity"] != current["identity"]:
        return "identity_change"
    if prior["signal"] != current["signal"]:
        return "changed"
    if not complete or not current["signal"] or not prior["seen"]:
        return "unproven"
    age = at - prior["seen"]
    if age < timedelta() or age >= AGE:
        return "overdue"
    slot = int.from_bytes(hashlib.sha256(repr(key).encode()).digest()[:4], "big")
    return "audit" if (slot + cycle) % ROTATION == 0 else "reuse"


def capture(path, source):
    if not path.is_file() or path.stat().st_size > MAX_MONITOR_ARTIFACT_BYTES:
        raise ValueError("unsupported artifact file or size")
    data = json.loads(path.read_bytes())
    meta = data["runMeta"]
    start, end = (
        parse_strict_freshness_timestamp(meta[k], field=k) for k in ("startedAt", "finishedAt")
    )
    if start > end or meta["mode"] not in ("monitor", "full"):
        raise ValueError("invalid capture interval or mode")
    sources = [s for s in data["sources"] if s["sourceKey"] == source]
    brokers = dict(enumerate(data["brokers"]))
    rows = {}
    for row in data["listings"]:
        if row["sourceKey"] != source:
            continue
        key = (row["id"], row["transactionMode"])
        if (
            not isinstance(key[0], str)
            or not key[0].strip()
            or key[0].strip() != key[0]
            or not isinstance(row.get("url"), str)
            or not row["url"].startswith(("http://", "https://"))
            or key in rows
            or key[1] not in ("sale", "lease")
        ):
            raise ValueError("missing or ambiguous observation identity")
        rows[key] = row
    counts = Counter(k[1] for k in rows)
    identity_count = len({k[0] for k in rows})
    complete = (
        meta.get("maxItemsPerSource", False) is None
        and type(meta.get("pageCap")) is int
        and meta["pageCap"] >= 0
        and meta.get("transactions") in (["sale", "lease"], ["lease", "sale"])
        and meta.get("evidenceOnly", False) is False
        and data.get("evidenceOnly", False) is False
        and len(sources) == 2
        and {s["transaction"] for s in sources} == {"sale", "lease"}
        and all(
            s.get("supported") is True
            and s.get("truncated") is False
            and not s.get("error")
            and counts[s["transaction"]] == s.get("listingsCollected")
            and s.get("totalAvailableOnSource")
            == (identity_count if source == "colliers-main" else counts[s["transaction"]])
            for s in sources
        )
    )
    if not rows or not sources:
        raise ValueError("no source observations")
    return start, end, rows, brokers, complete, meta


def inventory(row, brokers, meta):
    identity = (row["url"], row.get("canonicalUrl"))
    provenance = row.get("freshnessProvenance") or {}
    # No Matthews detail field or Colliers sitemap clock qualifies as inventory content.
    signal = None
    if (
        row["sourceKey"] == "cbre"
        and meta["mode"] == "full"
        and provenance.get("method") == "cbre_listings_api"
        and provenance.get("cacheDisposition") == "live"
        and provenance.get("detailScope") == "authoritative_inventory_feed"
        and provenance.get("identityMethod") == "Common.PrimaryKey"
        and provenance.get("generationId")
        and provenance["generationId"] == meta.get("freshness", {}).get("generationId")
        and row.get("inventoryObservedAt") == row.get("detailObservedAt")
        and row.get("detailObservedAt")
        and "detailError" not in row
        and not row.get("preserveChildCollections")
        and identity[0] == identity[1]
    ):
        signal = json.dumps(
            [
                {k: v for k, v in row.items() if k not in CLOCKS},
                [brokers[i] for i in row.get("brokerIds", [])],
            ],
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        )
    return {"identity": identity, "signal": signal}


def proven_detail(row, meta, complete):
    proof = row.get("freshnessProvenance") or {}
    run = meta.get("freshness") or {}
    return bool(
        complete
        and meta["mode"] == "full"
        and "detailError" not in row
        and not row.get("preserveChildCollections")
        and row.get("detailObservedAt")
        and proof.get("generationId")
        and proof["generationId"] == run.get("generationId")
        and proof.get("detailScope")
        in {"detail_page", "first_party_detail_api", "authoritative_inventory_feed"}
        and proof.get("cacheDisposition") == "live"
    )


def project(row, brokers, end):
    mapped = to_row(row, brokers, end.isoformat())
    if not mapped:
        raise ValueError("unmappable identity")
    # Every original observation and clock still needs to be saved separately.
    return {k: v for k, v in mapped.items() if k not in {"scraped_at", "raw_data"}}


def replay(paths, source):
    if source in MONITOR_EXCLUDED or source not in {"cbre", "matthews", "colliers-main"}:
        raise ValueError("source outside offline comparison")
    previous, results, last_end = {}, [], None
    disqualified = False
    for cycle, path in enumerate(paths):
        start, end, rows, brokers, complete, meta = capture(path, source)
        uncapped = complete and meta["pageCap"] == 0
        if last_end and start <= last_end:
            raise ValueError("overlapping or unordered captures")
        last_end = end
        clock = process_time()
        view = {k: inventory(v, brokers, meta) for k, v in rows.items()}
        plan = {
            k: reason(k, previous.get(k), v, start, cycle, complete=complete and not disqualified)
            for k, v in view.items()
        }
        planned = process_time() - clock
        # Freeze decisions before scoring against this capture's detail observations.
        clock = process_time()
        expected = {k: project(v, brokers, end) for k, v in rows.items()}
        full_cpu = process_time() - clock
        clock = process_time()
        selected = {
            k: previous[k]["facts"] if plan[k] == "reuse" else project(v, brokers, end)
            for k, v in rows.items()
        }
        candidate_cpu = process_time() - clock + planned
        missed, url_missed, revision_missed, ages = Counter(), Counter(), Counter(), []
        same_revision = comparable = 0
        for k, row in rows.items():
            old = previous.get(k)
            revision = (row.get("freshnessProvenance") or {}).get("sourceRevision")
            proven = proven_detail(row, meta, complete)
            if old and old["proven"] and proven and old["identity"] == view[k]["identity"]:
                comparable += 1
                differences = [f for f in expected[k] if expected[k][f] != old["facts"].get(f)]
                url_missed.update(differences)
                if revision and old.get("revision") == revision:
                    same_revision += 1
                    revision_missed.update(differences)
            missed.update(f for f in expected[k] if expected[k][f] != selected[k].get(f))
            seen = row.get("detailObservedAt")
            if seen:
                seen = parse_strict_freshness_timestamp(seen, field="detail")
                if not start <= seen <= end:
                    raise ValueError("detail outside capture")
                ages.append((end - seen).total_seconds())
            previous[k] = dict(
                view[k],
                facts=expected[k],
                revision=revision,
                seen=seen,
                proven=proven,
                failed="detailError" in row or not complete,
            )
        for k in previous.keys() - rows.keys():
            if uncapped:
                previous[k]["absent"] = True
            else:
                previous[k]["failed"] = True
            previous[k]["proven"] = False
        has_details = meta["mode"] == "full" and len(ages) == len(rows)
        failures = sum("detailError" in row for row in rows.values())
        results.append(
            {
                "start": start.isoformat(),
                "page_cap": meta.get("pageCap"),
                "uncapped_receipts": uncapped,
                "complete_receipts": complete,
                "full_observations": len(expected),
                "candidate_observations": len(selected),
                "identities": len({k[0] for k in rows}),
                "actions": dict(Counter(plan.values())),
                "detail_failures": failures,
                "missed_fields": dict(missed) if has_details else None,
                "comparable_observations": comparable,
                "url_only_missed_fields": dict(url_missed) if comparable else None,
                "same_revision_observations": same_revision,
                "revision_only_missed_fields": dict(revision_missed) if same_revision else None,
                "oldest_detail_seconds": max(ages) if has_details else None,
                "full_projection_cpu_s": round(full_cpu, 4),
                "candidate_projection_cpu_s": round(candidate_cpu, 4),
                "additional_gets_avoided": 0,
                "wire_bytes_avoided": 0,
                "decision": (
                    "study further"
                    if complete
                    and has_details
                    and not failures
                    and not missed
                    and "reuse" in plan.values()
                    and candidate_cpu < full_cpu
                    else "full"
                ),
            }
        )
        if missed:
            # Never seed another selective comparison from a rejected projection.
            disqualified = True
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("artifacts", nargs="+", type=Path)
    args = parser.parse_args()
    if len(args.artifacts) < 2:
        parser.error("supply at least two consecutive artifacts")
    print(json.dumps(replay(args.artifacts, args.source), indent=2))
