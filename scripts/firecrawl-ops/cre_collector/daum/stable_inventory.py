"""Reprove a partial stable-card cohort from three original duplicate passes."""

import json
from collections import Counter


def stable_members(proof, collect_start, observed):
    """Return only once-per-pass, unchanged cards; never whole-source coverage.

    Every returned URL also has exactly one matching inventory card in the
    final pass, including all parsed fields. Callers must bind the exact
    returned URL set to their detail cohort, including any held details.
    """
    # The V3 caller imports this verifier lazily; keep its owning validators
    # lazy too, so ordinary DAUM admission does not gain an import cycle.
    from cre_current_inventory_admission import _time, require
    from cre_daum_current_inventory import (
        BASE,
        _digest,
        _path_key,
        _tenure,
        validate_inventory_card,
    )

    require(isinstance(proof, dict) and type(proof.get("total")) is int)
    total = proof["total"]
    require(total >= 100 and collect_start <= observed)
    marker = proof.get("stableInventory")
    require(
        isinstance(marker, dict)
        and set(marker) == {"schema", "wholeSourceCoverage", "excludedUrls"}
        and marker["schema"] == "daum-stable-cards-v1"
        and marker["wholeSourceCoverage"] is False
        and isinstance(marker["excludedUrls"], list)
    )
    passes = proof.get("passes")
    require(isinstance(passes, list) and len(passes) == 3)
    expected_pages = (total + 89) // 90
    page_fields = {
        "page",
        "endpoint",
        "method",
        "observedAt",
        "responseTextSha256",
        "reportedTotal",
        "reportedPages",
        "members",
        "inventory",
    }
    previous = collect_start
    paths, union, unique = {}, set(), []
    for index, snapshot in enumerate(passes, 1):
        require(
            isinstance(snapshot, dict)
            and set(snapshot) == {"index", "total", "pages"}
            and type(snapshot["index"]) is int
            and snapshot["index"] == index
            and type(snapshot["total"]) is int
            and snapshot["total"] == total
        )
        pages = snapshot["pages"]
        require(isinstance(pages, list) and len(pages) == expected_pages)
        counts, cards = Counter(), {}
        for number, page in enumerate(pages, 1):
            endpoint = BASE if number == 1 else BASE + f"page/{number}/"
            require(
                isinstance(page, dict)
                and set(page) == page_fields
                and type(page["page"]) is int
                and page["page"] == number
                and page["endpoint"] == endpoint
                and page["method"] == "POST"
                and type(page["reportedTotal"]) is int
                and page["reportedTotal"] == total
                and type(page["reportedPages"]) is int
                and page["reportedPages"] == expected_pages
            )
            _digest(page["responseTextSha256"])
            clock = _time(page["observedAt"])
            require(previous <= clock <= observed)
            previous = clock
            rows, inventory = page["members"], page["inventory"]
            require(
                isinstance(rows, list)
                and isinstance(inventory, list)
                and len(rows) == len(inventory) == min(90, total - (number - 1) * 90)
            )
            page_urls = set()
            for member, card in zip(rows, inventory, strict=True):
                require(isinstance(member, list) and len(member) == 3)
                url, tenure, raw = member
                key = _path_key(url)
                require(url not in page_urls and paths.get(key, url) == url)
                page_urls.add(url)
                paths[key] = url
                require(tenure == _tenure(raw))
                validate_inventory_card(card)
                require(
                    card["url"] == url
                    and card["tenure"] == tenure
                    and card["tenureText"] == raw
                )
                counts[url] += 1
                cards[url] = json.dumps(
                    card,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                union.add(url)
        require(any(count > 1 for count in counts.values()))
        unique.append({url: card for url, card in cards.items() if counts[url] == 1})
    candidates = {
        url
        for url, card in unique[-1].items()
        if all(snapshot.get(url) == card for snapshot in unique[:-1])
    }
    require(len(candidates) >= 100)
    require(marker["excludedUrls"] == sorted(union - candidates))
    # Decode our validated snapshot instead of returning a caller-owned card.
    return {
        url: (card["tenure"], card["tenureText"])
        for url in sorted(candidates)
        for card in [json.loads(unique[-1][url])]
    }
