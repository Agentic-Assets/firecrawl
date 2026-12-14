"""Project saved JLL corporate location-card responses into private review evidence."""

import argparse
import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from buildout_observation_io import read_consistent

ENDPOINT = "https://www.jll.com/api/search/template"
TEMPLATE = "jll_property_search_template_v2"
MAIN_URL = re.compile(r"https://property\.jll\.com/listings/[a-z0-9-]+/?")
OLM_ID = re.compile(r"OLM-Property-([1-9][0-9]{0,15})-en-us-United States")
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
MAX_CAPTURE_PAGES = 32
MAX_ROWS_PER_PAGE = 100
TEXT_FIELDS = (
    "title",
    "addressStreet",
    "addressCity",
    "addressStateProvince",
    "addressPostCode",
)


def _short_text(value):
    if (
        isinstance(value, str)
        and len(value) <= 512
        and not any(ord(c) < 32 for c in value)
    ):
        return value
    return None


def _object(value):
    if not isinstance(value, dict):
        raise TypeError("JLL capture object is missing or malformed")
    return value


def _cards(capture, market):
    if not isinstance(capture, dict) or (
        capture.get("method"),
        capture.get("url"),
        capture.get("status"),
    ) != ("POST", ENDPOINT, 200):
        raise ValueError("capture is not a successful JLL corporate template response")
    request = _object(capture["postData"])
    params = _object(request["params"])
    if (
        request["id"] != TEMPLATE
        or params.get("countries") != ["United States"]
        or params.get("language") != "en-US"
        or params.get("geography") != [market]
        or params.get("locations") != [market]
    ):
        raise ValueError("JLL capture region or template differs")
    offset, size = params["from"], params["size"]
    if (
        type(offset) is not int
        or offset < 0
        or type(size) is not int
        or not 1 <= size <= MAX_ROWS_PER_PAGE
    ):
        raise ValueError("JLL capture pagination is invalid")
    body = _object(capture["responseBody"])
    hits = _object(body["hits"])
    rows = hits["hits"]
    if (
        body.get("timed_out") is not False
        or not isinstance(rows, list)
        or len(rows) > size
    ):
        raise ValueError("JLL capture is incomplete or malformed")
    total = _object(hits.get("total", {}))
    count = total.get("value") if total.get("relation") == "eq" else None
    return offset, size, count if type(count) is int and count >= 0 else None, rows


def project(captures, market, state):
    """Find exact index IDs and Main URLs for review, without listing qualification."""
    if not re.fullmatch(r"[A-Za-z]+(?:[ -][A-Za-z]+)*", market) or not re.fullmatch(
        r"[A-Z]{2}", state
    ):
        raise ValueError("JLL region requires a location name and two-letter state")
    if not 1 <= len(captures) <= MAX_CAPTURE_PAGES:
        raise ValueError("JLL capture count is out of bounds")
    cards, pages = [], []
    urls_by_id, ids_by_url = defaultdict(set), defaultdict(set)
    for page, raw in enumerate(captures, start=1):
        if len(raw) > MAX_CAPTURE_BYTES:
            raise ValueError("JLL capture exceeds byte bound")
        offset, size, total, hits = _cards(json.loads(raw), market)
        pages.append(
            {
                "capture": page,
                "captureSha256": hashlib.sha256(raw).hexdigest(),
                "offset": offset,
                "size": size,
                "reportedTotal": total,
                "returned": len(hits),
            }
        )
        for position, hit in enumerate(hits):
            card = {"capture": page, "position": position}
            cards.append(card)
            if not isinstance(hit, dict) or not isinstance(hit.get("_source"), dict):
                card["holdReasons"] = ["unsupported_card"]
                continue
            source = hit["_source"]
            key = _short_text(hit.get("_id"))
            native = OLM_ID.fullmatch(key or "")
            url = _short_text(source.get("pageUrl"))
            if (
                source.get("dataSource") != "OLM"
                or source.get("country") != "United States"
                or native is None
                or not MAIN_URL.fullmatch(url or "")
            ):
                card["holdReasons"] = ["unsupported_card"]
                continue
            native_id = native[1]
            urls_by_id[native_id].add(url.rstrip("/"))
            ids_by_url[url.rstrip("/")].add(native_id)
            card.update(nativeId=native_id, sourceUrl=url)
            card.update(
                {
                    field: value
                    for field in TEXT_FIELDS
                    if (value := _short_text(source.get(field)))
                }
            )
            for field in ("tenureTypes", "propertyTypes"):
                values = source.get(field)
                if (
                    isinstance(values, list)
                    and len(values) <= 20
                    and all(_short_text(item) for item in values)
                ):
                    card[field] = values
            card["holdReasons"] = (
                []
                if card.get("addressStateProvince") == state
                else ["outside_requested_state"]
            )
    for card in cards:
        if "nativeId" in card and (
            len(urls_by_id[card["nativeId"]]) > 1
            or len(ids_by_url[card["sourceUrl"].rstrip("/")]) > 1
        ):
            card["holdReasons"].append("conflicting_index_identity")
    return {
        "runMeta": {
            "mode": "observe",
            "evidenceOnly": True,
            "evidencePurpose": "jll_corporate_region_discovery",
            "finishedAt": datetime.now(UTC).isoformat(),
        },
        "sources": [
            {
                "sourceKey": "jll",
                "sourceUrl": ENDPOINT,
                "supported": True,
                "listingsCollected": 0,
                "truncated": True,
                "retainedObservations": [
                    {
                        "schema": "jll-corporate-region-observation-v1",
                        "market": market,
                        "requestedState": state,
                        "coverage": "regional_sample_only",
                        "pages": pages,
                        "cardOccurrences": cards,
                        "heldOccurrences": [
                            {
                                "capture": card["capture"],
                                "position": card["position"],
                                "reasons": card["holdReasons"],
                            }
                            for card in cards
                            if card["holdReasons"]
                        ],
                    }
                ],
            }
        ],
        "listings": [],
        "brokers": [],
        "totalListings": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--market", required=True, help="Exact corporate component geography"
    )
    parser.add_argument("--state", required=True, help="Expected two-letter U.S. state")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("captures", type=Path, nargs="+")
    args = parser.parse_args()
    if len(args.captures) > MAX_CAPTURE_PAGES:
        parser.error("too many JLL capture files")
    try:
        captures = [read_consistent(path, MAX_CAPTURE_BYTES) for path in args.captures]
        evidence = json.dumps(
            project(captures, args.market, args.state),
            ensure_ascii=True,
            allow_nan=False,
        )
        fd = os.open(
            args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(fd, "w", encoding="ascii") as output:
            output.write(evidence + "\n")
    except (KeyError, TypeError, ValueError, RuntimeError, OSError):
        parser.error("JLL evidence input refused or private output unavailable")


if __name__ == "__main__":
    main()
