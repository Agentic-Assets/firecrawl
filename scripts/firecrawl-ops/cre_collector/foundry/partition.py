"""Derive Foundry positive candidates from exact current WordPress observations."""

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlsplit

SOURCE = "foundry-commercial"
TENURES = ("sale", "lease")
SOURCE_URL = "https://www.foundrycommercial.com/properties/"
SCHEMA = "foundry-existing-active-peers/v1"
SCOPE = "foundry_existing_active_verified_subset"
VERDICT = "ok_additive_verified_subset"
PRIVATE_LIMIT = 64 * 1024 * 1024
PRODUCER_ERROR = f"{SOURCE}/sale reported truncated=true"
PRODUCER_METHOD = (
    "WordPress property sitemap enumeration to same-host HTML details; "
    "stable shortlink identity plus JSON-LD/DOM parsing; explicit status admission"
)
NOTE = re.compile(
    r"(?:([1-9][0-9]*) detail page\(s\) held for unknown or ambiguous status; )?"
    r"(?:([1-9][0-9]*) detail page\(s\) belong only to the other transaction; )?"
    r"(?:([1-9][0-9]*) terminal detail page\(s\) excluded; )?"
    r"(?:([1-9][0-9]*) detail page\(s\) failed identity or structure validation)?"
)
PATH = re.compile(r"/property/[a-z0-9]+(?:[-_][a-z0-9]+)*/?", re.ASCII)
POST_ID = re.compile(r"[1-9][0-9]{0,19}", re.ASCII)


def encode(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _object(pairs):
    result = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate Foundry evidence member")
        result[key] = item
    return result


def _stamp(text):
    if not isinstance(text, str):
        raise TypeError("missing Foundry observation time")
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        raise ValueError("Foundry observation time has no offset")
    return stamp


def _clock(meta, manifest, attempt):
    if (
        meta.get("transactions") != list(TENURES)
        or meta.get("maxItemsPerSource") is not None
        or type(meta.get("pageCap")) is not int
        or meta["pageCap"] != 0
        or meta.get("mode") != "full"
    ):
        raise ValueError("Foundry collection was not full and uncapped")
    freshness = meta["freshness"]
    start, finish = _stamp(meta["startedAt"]), _stamp(meta["finishedAt"])
    generation = manifest["run_id"]
    if (
        freshness.get("generationId") != generation
        or freshness.get("requireFreshDetails") is not True
        or _stamp(freshness["generationStartedAt"]) != _stamp(manifest["started_at"])
        or not _stamp(manifest["started_at"]) <= _stamp(attempt["started_at"]) <= start <= finish <= _stamp(attempt["finished_at"])
    ):
        raise ValueError("Foundry observation clocks are not current")
    return start, finish


def _identity(url, path=None):
    if not isinstance(url, str):
        raise TypeError("missing Foundry source URL")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "www.foundrycommercial.com"
        or not PATH.fullmatch(parts.path)
        or url != f"https://www.foundrycommercial.com{parts.path}"
    ):
        raise ValueError("invalid Foundry official detail URL")
    observed = parts.path.strip("/")
    if path is not None and observed != path:
        raise ValueError("Foundry URL does not witness the listing path")
    return observed


def _native(raw):
    native = raw.get("foundryPostId")
    if not isinstance(native, str) or POST_ID.fullmatch(native) is None:
        raise ValueError("missing positive Foundry WordPress id")
    return native


def _exact_pairs(records):
    by_path, by_id = {}, {}
    for member, post_id, url in records:
        if by_path.setdefault(member, (post_id, url)) != (post_id, url) or by_id.setdefault(post_id, member) != member:
            raise ValueError("Foundry path or WordPress id has competing owners")


def _positive(row, generation, start, finish):
    tx = row.get("transactionMode")
    if (
        row.get("sourceKey") != SOURCE
        or tx not in TENURES
        or row.get("transactionType") != tx.title()
        or row.get("canonicalUrl") != row.get("url")
        or not isinstance(row.get("id"), str)
        or row.get("freshnessProvenance") != {
            "identityMethod": "wordpress_shortlink_id",
            "method": "foundry_wordpress_detail",
            "cacheDisposition": "live",
            "detailScope": "detail_page",
            "generationId": generation,
        }
        or not start <= _stamp(row["inventoryObservedAt"]) <= _stamp(row["detailObservedAt"]) <= finish
    ):
        raise ValueError("Foundry positive record is not a current witnessed detail")
    return _identity(row["url"], row["id"]), _native(row), row["url"]


def _retained(item, tx, start, finish):
    context = item["pageContext"]
    url = context["sourceUrl"]
    path, observed = _identity(url), _stamp(context["detailObservedAt"])
    if not start <= observed <= finish:
        raise ValueError("Foundry retained detail is not current")
    if item.get("schema") == "foundry-rejected-observation-v1":
        if item.get("event") != "foundry_rejected_observation" or not item.get("reason"):
            raise ValueError("Foundry rejected detail has no evidence")
        return path, None, url
    if item.get("schema") != "foundry-held-observation-v1" or item.get("event") != "foundry_held_observation":
        raise ValueError("unknown Foundry detail disposition")
    row = item["observation"]
    if (
        row.get("url") != url or row.get("id") != path or row.get("requestedTransaction") != tx
        or not start <= _stamp(row["inventoryObservedAt"]) <= _stamp(row["detailObservedAt"]) == observed
        or not row.get("reason")
    ):
        raise ValueError("Foundry retained detail cannot be reconciled")
    return path, _native(row), url


def _pass_counts(summary):
    note = summary.get("note")
    # The current producer joins only the nonzero categories with exactly this
    # separator and emits no suffix when one of them is the final category.
    normalized = note if isinstance(note, str) else ""
    if not normalized.endswith("identity or structure validation"):
        normalized += "; "
    match = NOTE.fullmatch(normalized)
    if match is None:
        raise ValueError("Foundry pass contains an unexpected error or disposition")
    return tuple(int(value or "0") for value in match.groups())


def project(raw, manifest, attempt):
    """Read an owned, immutable full-mode attempt. Emit zero coverage authority."""
    digest = hashlib.sha256(raw).hexdigest()
    if (
        len(raw) > PRIVATE_LIMIT or type(attempt.get("rc")) is not int or attempt["rc"] != 0
        or attempt.get("error") != PRODUCER_ERROR or attempt.get("rejected_artifact_sha256") != digest
        or manifest.get("config", {}).get("transactions") != list(TENURES)
        or type(manifest["config"].get("max_items")) is not int or manifest["config"]["max_items"] != 0
    ):
        raise ValueError("Foundry original is not this settled incomplete full attempt")
    data = json.loads(raw, object_pairs_hook=_object)
    if (
        set(data) != {"description", "runMeta", "sources", "listings", "brokers", "totalListings"}
        or data["brokers"] != [] or not data["listings"]
        or type(data["totalListings"]) is not int or data["totalListings"] != len(data["listings"])
    ):
        raise ValueError("Foundry producer envelope differs")
    start, finish = _clock(data["runMeta"], manifest, attempt)
    summaries = data["sources"]
    if len(summaries) != len(TENURES) or [s.get("transaction") for s in summaries] != list(TENURES):
        raise ValueError("Foundry current attempt does not contain both passes")
    by_tx = {tx: [] for tx in TENURES}
    for row in data["listings"]:
        identity = _positive(row, manifest["run_id"], start, finish)
        by_tx[row["transactionMode"]].append(identity)
    all_retained, positive_ids, retained_ids, inventory_totals = [], set(), set(), set()
    for summary in summaries:
        tx = summary["transaction"]
        positive = by_tx[tx]
        positive_paths = {item[0] for item in positive}
        held, other, terminal, rejected = _pass_counts(summary)
        retained = [_retained(item, tx, start, finish) for item in summary["retainedObservations"]]
        retained_paths = {item[0] for item in retained}
        kept_ids = [(path, native, url) for path, native, url in retained if native is not None]
        if (
            summary.get("sourceKey") != SOURCE or summary.get("supported") is not True
            or summary.get("truncated") is not True or summary.get("sourceUrl") != SOURCE_URL
            or summary.get("method") != PRODUCER_METHOD
            or not positive or len(positive_paths) != len(positive) or len(retained_paths) != len(retained)
            or positive_paths & retained_paths or len(kept_ids) != held or len(retained) != held + rejected
            or type(summary.get("listingsCollected")) is not int or summary["listingsCollected"] != len(positive)
            or type(summary.get("totalAvailableOnSource")) is not int
            or summary["totalAvailableOnSource"] != len(positive) + held + other + terminal + rejected
            or summary.get("freshness") != {
                "listings": len(positive), "inventoryObserved": len(positive), "detailObserved": len(positive),
                "authoritativeInventoryFeed": 0, "detailErrors": 0, "childPreservationRows": 0,
                "staleInventoryObservations": 0, "staleDetailObservations": 0,
            }
        ):
            raise ValueError("Foundry pass membership or custody counts differ")
        all_retained.extend(kept_ids)
        positive_ids.update(positive_paths)
        retained_ids.update(retained_paths)
        inventory_totals.add(summary["totalAvailableOnSource"])
    if len(inventory_totals) != 1 or positive_ids & retained_ids or not retained_ids:
        raise ValueError("Foundry independent passes disagree about who was held")
    _exact_pairs(by_tx["sale"] + by_tx["lease"] + all_retained)
    return {
        "schema": SCHEMA, "sourceArtifactSha256": digest, "sourceHeldCount": len(retained_ids),
        "runMeta": data["runMeta"], "listings": data["listings"],
        "sources": [{key: value for key, value in summary.items() if key != "retainedObservations"} for summary in summaries],
        "totalListings": len(data["listings"]), "brokers": [],
    }


def stage(data):
    """Use the ordinary source mapper and group the exact repeated identities."""
    from cre_ingest import merge_rows, to_row

    if data.get("schema") != SCHEMA:
        raise ValueError("Foundry positive artifact schema differs")
    meta = data["runMeta"]
    start, finish = _stamp(meta["startedAt"]), _stamp(meta["finishedAt"])
    grouped = defaultdict(list)
    identities = []
    for raw in data["listings"]:
        identity = _positive(raw, meta["freshness"]["generationId"], start, finish)
        identities.append(identity)
        grouped[raw["id"]].append(raw)
    _exact_pairs(identities)
    staged = []
    for identity, observations in sorted(grouped.items()):
        if len({item["transactionMode"] for item in observations}) != len(observations):
            raise ValueError("duplicate Foundry staged pass")
        row = None
        for raw in observations:
            normalized = to_row(raw, {}, meta["finishedAt"])
            if normalized is None or normalized["slug"] != SOURCE or normalized["external_id"] != identity:
                raise ValueError("Foundry normalized identity changed")
            row = merge_rows(row, normalized) if row is not None else normalized
        staged.append((row, observations))
    if not staged:
        raise ValueError("Foundry stage has no observed peers")
    return staged
